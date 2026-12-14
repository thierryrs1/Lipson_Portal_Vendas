"""WEB50 (Guilherme, 09/12/2026) — "ter um histórico das mudanças dos pedidos de venda e também dos de compra, assim o
histórico de mudança de ordem que tiver impacto sobre pedido de compra de insumo ou alteração do pedido de venda é fácil
rastrear".

Tela "Histórico de mudanças" (rota /api/rastreio): uma linha do tempo única, procurando por pedido (do cliente ou o número
do PV no SAP), PA, insumo ou número do pedido de compra, juntando:
  PEDIDO DE VENDA (SAP)  — pv_eventos: entrou, data mudou, quantidade mudou, saiu, faturado, programação mantida;
  PROGRAMAÇÃO DO PCP     — programacoes_historico: programou, reprogramou, tirou, entrega mudou no SAP;
  ORDEM E PRIORIDADE     — impactos_historico: prioridade, prioridade geral, data manual, situação, simulação gravada,
                           ajuste de PC — a mudança feita NO pedido e as mudanças em OUTROS pedidos que o afetaram;
  MATERIAL               — material_eventos: ficou completo, perdeu o material (com a causa), mudou a previsão;
  PEDIDO DE COMPRA       — pc_eventos: entrou, data mudou, quantidade mudou, saiu/recebido, ajuste no portal.
Visibilidade: quem não vê todos os clientes vê de outro cliente só o nome (sem pedido, PA, produto ou valor).
"""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Depends
from sqlalchemy import or_, select

from . import db, material
from .auth import VEEM_TODOS, clientes_permitidos, get_db, usuario_atual

router = APIRouter()

TIPOS = ("PEDIDO DE VENDA (SAP)", "PROGRAMAÇÃO DO PCP", "ORDEM E PRIORIDADE", "MATERIAL", "PEDIDO DE COMPRA")
ROT_PROG = {"PROGRAMADO": "programou", "REPROGRAMADO": "reprogramou", "REMOVIDO": "tirou da programação",
            "ENTREGA MUDOU": "a entrega mudou no SAP — programação mantida"}


def _br(d) -> str:
    if d is None or d == "":
        return ""
    if isinstance(d, (dt.date, dt.datetime)):
        return d.strftime("%d/%m/%Y")
    t = str(d)
    return f"{t[8:10]}/{t[5:7]}/{t[:4]}" if len(t) >= 10 and t[4] == "-" else t


def _q(d) -> str | None:
    return d.isoformat(timespec="minutes") if isinstance(d, dt.datetime) else None


def _curto(p: str) -> str:
    return (p or "").split(" · ")[-1]


def _donos(s) -> dict:
    from .rotas_alertas import carga_global
    try:
        e = carga_global(s)[2] or {}
    except Exception:                                   # noqa: BLE001
        e = {}
    return e.get("donos") or {}


@router.get("/api/rastreio")
def rastreio(q: str = "", dias: int = 365, tipo: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    """Linha do tempo de mudanças (PV, programação, ordem/prioridade, material e PC) — por pedido, PA, insumo ou PC."""
    q = (q or "").strip()
    qu = q.upper()
    ve_todos = u.perfil in VEEM_TODOS or bool(u.acesso_geral)
    perm = {c.id: c.nome for c in clientes_permitidos(u, s)}
    nomes_perm = set(perm.values())
    nomes_u = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    desde = dt.datetime.now() - dt.timedelta(days=max(1, min(int(dias or 365), 3650)))
    lim = 400
    out = []

    def add(quando, tp, cliente, pedido, ref, o_que, de="", para="", quem="", motivo="", detalhe="", papel=""):
        out.append(dict(quando=quando, tipo=tp, cliente=cliente or "", pedido=_curto(pedido), ref=ref or "", o_que=o_que,
                        de=de or "", para=para or "", quem=quem or "", motivo=motivo or "", detalhe=(detalhe or "")[:600], papel=papel))

    # pedido de venda (SAP)
    st = select(db.PVEvento).where(db.PVEvento.quando >= desde)
    if q:
        st = st.where(or_(db.PVEvento.pa == qu, db.PVEvento.pedido.like(f"%{q}%"), db.PVEvento.ped_lipson == q))
    for x in s.scalars(st.order_by(db.PVEvento.id.desc()).limit(lim)):
        if not ve_todos and x.cliente not in nomes_perm:
            continue
        add(_q(x.quando), "PEDIDO DE VENDA (SAP)", x.cliente, x.pedido, x.pa,
            {"ENTROU": "linha nova do pedido de venda", "DATA MUDOU": "a data de entrega mudou no SAP", "QUANTIDADE MUDOU": "a quantidade mudou no SAP",
             "SAIU": "saiu da carteira (cancelada ou fechada)", "FATURADO": "faturada", "PROGRAMAÇÃO MANTIDA": "programação do PCP mantida na linha"}
            .get(x.evento, x.evento.lower()), x.de, x.para, "carga SAP", "",
            (f"PV {x.ped_lipson} linha {x.linha} · " if x.ped_lipson else "") + (x.detalhe or ""))
    # programação do PCP
    st = select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.quando >= desde)
    if q:
        st = st.where(or_(db.ProgramacaoHistorico.pa == qu, db.ProgramacaoHistorico.pedido.like(f"%{q}%"), db.ProgramacaoHistorico.ops.like(f"%{q}%")))
    if not ve_todos:
        st = st.where(db.ProgramacaoHistorico.cliente_id.in_(list(perm)))
    nomes_c = {c.id: c.nome for c in s.scalars(select(db.Cliente))}
    for h in s.scalars(st.order_by(db.ProgramacaoHistorico.id.desc()).limit(lim)):
        add(_q(h.quando), "PROGRAMAÇÃO DO PCP", nomes_c.get(h.cliente_id, ""), h.pedido, h.pa, ROT_PROG.get(h.acao, h.acao.lower()),
            _br(h.data_anterior), _br(h.data_nova), nomes_u.get(h.usuario_id, "") or ("carga SAP" if h.acao == "ENTREGA MUDOU" else ""),
            h.motivo, (h.observacao or "") + (f" · OP {h.ops}" if h.ops else ""))
    # ordem e prioridade (mudança feita no pedido e mudanças de outros pedidos que o afetaram)
    st = select(db.ImpactoHistorico).where(db.ImpactoHistorico.quando >= desde)
    if q:
        st = st.where(or_(db.ImpactoHistorico.pa == qu, db.ImpactoHistorico.pedido.like(f"%{q}%"), db.ImpactoHistorico.descricao.like(f"%{q}%"),
                          db.ImpactoHistorico.dados.like(f"%{q}%")))
    for x in s.scalars(st.order_by(db.ImpactoHistorico.id.desc()).limit(lim)):
        d = json.loads(x.dados or "{}")
        proprio = ve_todos or (x.cliente or "") in nomes_perm
        papel = "MUDANÇA NESTE PEDIDO"
        alvo_txt = ""
        if q and not (x.pa == qu or q in (x.pedido or "")):
            papel = ""
            for chave_, rot in (("pioraram", "PIOROU POR ESTA MUDANÇA"), ("melhoraram", "MELHOROU POR ESTA MUDANÇA"), ("alvos", "MUDANÇA NESTE PEDIDO")):
                for l in d.get(chave_) or []:
                    if l.get("pa") == qu or q in (l.get("pedido") or "") or q in json.dumps(l.get("insumos") or [], ensure_ascii=False):
                        if not ve_todos and (l.get("cliente") or x.cliente or "") not in nomes_perm:
                            continue
                        papel, alvo_txt = rot, l.get("motivo") or l.get("causa") or ""
                        break
                if papel:
                    break
            if not papel:
                if not ("PEDIDO DE COMPRA" in (x.acao or "") and q in (x.descricao or "") and ve_todos):
                    continue
                papel = "PEDIDO DE COMPRA CITADO"
        if not proprio and papel == "MUDANÇA NESTE PEDIDO":
            continue
        desc = x.descricao or ""
        ped, pa = x.pedido, x.pa
        if not proprio:
            desc = f"{material.ROT_ORIGEM.get((x.acao or '').upper(), x.acao)} em um pedido do cliente {x.cliente}"
            ped, pa = "", ""
        efeito = f"{x.n_pioraram or 0} pedido(s) pioraram, {x.n_melhoraram or 0} melhoraram"
        add(_q(x.quando), "ORDEM E PRIORIDADE", x.cliente, ped, pa, (x.acao or "").lower() + (f" — {papel.lower()}" if papel else ""), "", "",
            nomes_u.get(x.usuario_id, ""), x.motivo, f"{desc}. {efeito}" + (f". Neste pedido: {alvo_txt}" if alvo_txt else ""), papel)
    # material
    st = select(db.MaterialEvento).where(db.MaterialEvento.quando >= desde)
    if q:
        st = st.where(or_(db.MaterialEvento.pa == qu, db.MaterialEvento.pedido.like(f"%{q}%"), db.MaterialEvento.dados.like(f"%{q}%")))
    nomes_todos = set(nomes_c.values())
    for ev in s.scalars(st.order_by(db.MaterialEvento.id.desc()).limit(lim)):
        if not ve_todos and ev.cliente not in nomes_perm:
            continue
        e = dict(causa=ev.causa or "", dados=json.loads(ev.dados) if ev.dados else {})
        e = material.evento_para(e, ev.cliente, ve_todos, nomes_todos)
        add(_q(ev.quando), "MATERIAL", ev.cliente, ev.pedido, ev.pa, ev.evento.lower(), ev.situacao_de, ev.situacao_para,
            nomes_u.get(ev.usuario_id, "") or ("carga SAP" if (ev.origem or "").upper().startswith("CARGA") else ""), ev.categoria or "",
            e.get("causa") or "")
    # pedido de compra
    donos = _donos(s)
    st = select(db.PCEvento).where(db.PCEvento.quando >= desde)
    if q:
        st = st.where(or_(db.PCEvento.numero == q, db.PCEvento.conta.like(f"{qu}@%"), db.PCEvento.detalhe.like(f"%{q}%")))
    for x in s.scalars(st.order_by(db.PCEvento.id.desc()).limit(lim)):
        dono = donos.get(x.conta, "")
        if not ve_todos and dono and dono != "LIPSON" and dono not in nomes_perm:
            continue
        add(_q(x.quando), "PEDIDO DE COMPRA", dono, "", f"PC {x.numero} · {x.conta.split('@')[0]}",
            {"ENTROU": "pedido de compra novo", "DATA MUDOU": "a data de entrega mudou", "QUANTIDADE MUDOU": "a quantidade mudou",
             "SAIU": "saiu (recebido, cancelado ou fechado)", "AJUSTE NO PORTAL": "ajuste feito no portal"}.get(x.evento, x.evento.lower()),
            x.de, x.para, nomes_u.get(x.usuario_id, "") or "carga SAP", "", x.detalhe or "")
    if tipo:
        out = [x for x in out if x["tipo"] == tipo]
    out.sort(key=lambda x: x["quando"] or "", reverse=True)
    cont = {t: sum(1 for x in out if x["tipo"] == t) for t in TIPOS}
    return dict(q=q, dias=dias, itens=out[:600], total=len(out), por_tipo=cont, tipos=list(TIPOS))


@router.get("/api/saude-carga")
def saude(u=Depends(usuario_atual), s=Depends(get_db)):
    """WEB50: situação da última carga SAP (o que não foi lido) e se a compra está liberada."""
    from . import saude_carga
    return saude_carga.estado(s)


@router.put("/api/saude-carga/exigir-carga-do-dia")
def exigir(d: dict, u=Depends(usuario_atual), s=Depends(get_db)):
    """Só o Administrador: liga/desliga a regra "sem a carga do SAP de hoje não compra" (desligar só em base de treino)."""
    from fastapi import HTTPException
    if u.perfil != "ADMIN":
        raise HTTPException(403, "Só o Administrador muda esta regra.")
    db.gravar_config(s, "compra_exige_carga_do_dia", bool(d.get("ativo")), u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="compra_exige_carga_do_dia", detalhe=json.dumps(dict(ativo=bool(d.get("ativo"))))))
    s.commit()
    from . import saude_carga
    return saude_carga.estado(s)
