"""Rotas da tela HISTÓRICO / COMPARAÇÃO (incluídas automaticamente pelo main.py)."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from . import db
from .auth import VEEM_TODOS, checa_cliente, clientes_permitidos, get_db, usuario_atual
from .comparacao import comparar

router = APIRouter()


def _imp_do_cliente(iid: int, cid: int, s) -> db.Importacao:
    imp = s.get(db.Importacao, iid)
    if not imp or imp.cliente_id != cid:
        raise HTTPException(404, f"Importação {iid} não encontrada para este cliente.")
    return imp


@router.get("/api/clientes/{cid}/historico")
def historico(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    """Lista de importações do cliente (mais nova primeiro) com os KPIs gravados na importação."""
    checa_cliente(u, cid, s)
    q = select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc())
    out = []
    for i in s.scalars(q):
        res = i.get_resultado() or {}
        out.append(dict(id=i.id, criado_em=i.criado_em.isoformat(timespec="minutes"), data_base=i.data_base.isoformat(),
                        usuario=i.usuario.nome if i.usuario else None, arquivo=i.arquivo_nome,
                        n_geral=i.n_geral, n_pdv=i.n_pdv, n_pas=i.n_pas, n_insumos=i.n_insumos,
                        observacao=i.observacao, kpis=res.get("kpis")))
    return out


@router.get("/api/clientes/{cid}/comparar")
def comparar_importacoes(cid: int, de: Optional[int] = None, para: Optional[int] = None,
                         u=Depends(usuario_atual), s=Depends(get_db)):
    """Compara duas importações do cliente. Sem parâmetros: penúltima (de) x última (para)."""
    checa_cliente(u, cid, s)
    if de is None or para is None:
        ids = list(s.scalars(select(db.Importacao.id).where(db.Importacao.cliente_id == cid)
                             .order_by(db.Importacao.id.desc()).limit(2)))
        if len(ids) < 2:
            raise HTTPException(400, "É preciso ter pelo menos duas importações deste cliente para comparar.")
        para = para if para is not None else ids[0]
        de = de if de is not None else (ids[1] if ids[0] == para else ids[0])
    if de == para:
        raise HTTPException(400, "Escolha duas importações diferentes.")
    a, b = _imp_do_cliente(de, cid, s), _imp_do_cliente(para, cid, s)
    out = comparar(a, b, s)
    if u.perfil in VEEM_TODOS or u.acesso_geral:
        return out
    return _so_meus(out, {c.nome for c in clientes_permitidos(u, s)})


def _so_meus(out: dict, vis: set) -> dict:
    """Planejador / consulta / comercial: só as mudanças das linhas dos SEUS clientes (de outros, nem o pedido)."""
    def cli_de(txt):
        return str(txt or "").split(" · ")[0] if " · " in str(txt or "") else ""
    meus_ped = set()
    for x in out.get("mudancas_resultado") or []:
        ch = str(x.get("chave") or "").split("|")
        if len(ch) > 1 and cli_de(ch[1]) in vis:
            meus_ped.add(ch[1].split(" · ", 1)[1])
    def meu(x):
        ch = str(x.get("chave") or "").split("|")
        return len(ch) > 1 and cli_de(ch[1]) in vis
    mr = [x for x in out.get("mudancas_resultado") or [] if meu(x)]
    ca = [x for x in out.get("causas") or [] if meu(x)]
    import re as _re
    rx = _re.compile(r"\(pedidos? (?:([^()·]+?) · )?([^()]+)\)")

    def pa_meu(txt):
        for m in rx.finditer(str(txt)):
            if (m.group(1) or "").strip() in vis or (not m.group(1) and m.group(2).strip() in meus_ped):
                return True
        return False
    imp = []
    for x in out.get("impactados_por_mudanca") or []:
        pas = [p for p in x.get("pas") or [] if pa_meu(p)]
        if not pas:
            continue          # mudança que não mexe em nenhuma linha dos seus clientes (ou de outro cliente): não aparece
        imp.append(dict(x, pas=pas, qtd_pas=len(pas)) if "qtd_pas" in x else dict(x, pas=pas))
    me = dict(out.get("mudancas_entrada") or {})
    me["pdv"] = [x for x in me.get("pdv") or [] if cli_de(x.get("pedido")) in vis]
    # PCs, disponível e necessidade: só as mudanças que mexeram em linhas dos seus clientes
    ids_meus = {x.get("id") for x in imp}
    for k in ("pcs", "disponivel", "necessidade"):
        if isinstance(me.get(k), list):
            me[k] = [x for x in me[k] if x.get("id") in ids_meus]
    cont = {}
    for x in mr:
        cont[x.get("classificacao")] = cont.get(x.get("classificacao"), 0) + 1
    r = dict(out.get("resumo") or {})
    r["pas"] = cont
    r["pdv"] = len(me["pdv"])
    r["pcs_total"] = len(me.get("pcs") or [])
    r["disponivel"] = len(me.get("disponivel") or [])
    r["necessidade_insumos"] = len(me.get("necessidade") or []) if isinstance(me.get("necessidade"), list) else r.get("necessidade_insumos")
    r["frases"] = [f for f in r.get("frases") or [] if f.startswith("A data base")]
    if me.get("pcs"):
        r["frases"].append(f"Pedidos de compra que mexeram nos seus pedidos: {len(me['pcs'])} "
                           f"({sum(1 for x in me['pcs'] if x.get('recebido'))} recebido(s)).")
    r["frases"].insert(1 if r["frases"] and r["frases"][0].startswith("A data base") else 0,
                       f"Nos seus clientes: {cont.get('PIOROU', 0)} linha(s) pioraram, {cont.get('MELHOROU', 0)} melhoraram, "
                       f"{cont.get('NOVO', 0)} entraram e {cont.get('SAIU', 0)} saíram.")
    return dict(out, mudancas_resultado=mr, causas=ca, impactados_por_mudanca=imp, mudancas_entrada=me, resumo=r)
