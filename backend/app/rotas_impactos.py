"""Tela IMPACTOS: impacto da fila atual em TODOS os clientes (antes = só pela data × depois = com prioridades e
programação, com a causa de cada piora) e o HISTÓRICO de impacto de cada mudança gravada."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends
from sqlalchemy import select

from . import db, impactos, servico
from .auth import VEEM_TODOS, clientes_permitidos, get_db, usuario_atual

router = APIRouter()


def _iso(v):
    return v if v is None or isinstance(v, str) else (dt.date(1899, 12, 30) + dt.timedelta(days=int(v))).isoformat()


def _posicao(p: dict, l: dict) -> str:
    """Por que a linha está nesta posição da fila (a coluna Ordem atual)."""
    if p.get("data_programada"):
        return f"programada pelo PCP para {_br(p['data_programada'])} — vai antes de qualquer prioridade"
    if p.get("prioridade_geral") not in (None, ""):
        return f"prioridade geral {p['prioridade_geral']:g} (PCP/Gestor) — passa na frente de outros clientes"
    if l.get("prioridade") not in (None, ""):
        return f"prioridade {l['prioridade']:g} do planejador — troca a vez só com pedidos do próprio cliente"
    if p.get("protecao_usada"):
        return "protegida: já estava com o material completo (pedido que entrou depois não passa na frente)"
    if p.get("protegida"):
        return "já estava com o material completo"
    if p.get("situacao") in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
        return "já produzida / em produção: não disputa material"

    def n(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0
    return "pela data de necessidade" + (" (outras linhas priorizadas ou programadas passaram na frente)" if n(l.get("ordem_atendimento")) > n(l.get("ordem_por_data")) else "")


def _rot_outro(acao: str, cliente: str) -> str:
    from . import material
    return f"{material.ROT_ORIGEM.get((acao or '').upper(), acao)} em um pedido do cliente {cliente}"


def _br(v) -> str:
    try:
        return dt.date.fromisoformat(str(v)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(v or "")


@router.get("/api/impactos/global")
def global_(u=Depends(usuario_atual), s=Depends(get_db)):
    vis = {c.nome for c in clientes_permitidos(u, s)}
    saidas, vistos = [], set()
    for c in clientes_permitidos(u, s):
        imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == c.id).order_by(db.Importacao.id.desc()).limit(1))
        if imp is None:
            continue
        g, _e, _c = servico.base_da_carga(imp, s)
        if g.id in vistos:
            continue
        vistos.add(g.id)
        saidas.append((servico.calculo_global(imp, s), c.nome))
    linhas, hoje = [], None
    for out, nome in saidas:
        hoje = out["hoje"]
        pnl = {p["ordem_pa"]: p for p in out["painel"]}
        cs = impactos.causas(out)
        for l in out["impacto"]["linhas"]:
            p = pnl.get(l["ordem_pa"])
            if p is None:
                continue
            cli = p.get("cliente") or nome
            if cli not in vis:
                continue
            linhas.append(dict(ordem_pa=l["ordem_pa"], cliente=cli, pedido=p["pedido_cliente"], pa=l["pa"], produto=l["produto"],
                               entrega=_iso(l["entrega"]), valor=p.get("valor"), prioridade=l["prioridade"], data_programada=p.get("data_programada"),
                               ordem_por_data=l.get("ordem_por_data"), ordem_atendimento=l["ordem_atendimento"],
                               falta_antes=l["falta_antes"], previsao_antes=_iso(l["previsao_antes"]),
                               falta_depois=l["falta_depois"], previsao_depois=_iso(l["previsao_depois"]), efeito=l["efeito"] or "",
                               passaram=l.get("passaram") or "", deixaram=l.get("deixaram") or "", o_que_falta_depois=l.get("o_que_falta_depois") or "",
                               causas=[x for x in cs.get(l["ordem_pa"], [])], posicao=_posicao(p, l)))
    return dict(hoje=hoje, linhas=linhas, pioraram=sum(1 for l in linhas if l["efeito"].startswith("PIOROU")),
                melhoraram=sum(1 for l in linhas if l["efeito"].startswith("MELHOROU")),
                priorizados=sum(1 for l in linhas if l["prioridade"] not in (None, "")), programados=sum(1 for l in linhas if l["data_programada"]))


@router.get("/api/impactos/historico")
def historico(dias: int = 90, u=Depends(usuario_atual), s=Depends(get_db)):
    vis = {c.nome for c in clientes_permitidos(u, s)}
    todos = u.perfil in VEEM_TODOS or u.acesso_geral
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    desde = dt.datetime.now() - dt.timedelta(days=max(1, min(730, dias)))
    out = []
    for h in s.scalars(select(db.ImpactoHistorico).where(db.ImpactoHistorico.quando >= desde).order_by(db.ImpactoHistorico.id.desc())):
        x = impactos.json_hist(h, nomes)
        if not todos:
            if x["cliente"] not in vis and not (set(x["clientes_afetados"]) & vis):
                continue
            alvo_cli = x["cliente"]
            for k in ("pioraram", "melhoraram"):
                x[k] = [impactos.mascarar_linha(l, vis, x["acao"], alvo_cli) for l in x.get(k, []) if l["cliente"] in vis]
            x["outros_clientes"] = sorted(set(x["clientes_afetados"]) - vis)
            if x["cliente"] not in vis and x["acao"] != "PEDIDO DE COMPRA":
                # WEB48: mudança feita em pedido de OUTRO cliente — dele, só o nome
                x.update(pa="", pedido="", descricao=_rot_outro(x["acao"], x["cliente"]),
                         alvos=[dict(a, pedido="", pa="", produto="um pedido do cliente " + (a.get("cliente") or x["cliente"]), insumos=[],
                                     motivo="", causa="", valor=None) for a in x.get("alvos") or []][:1])
        x["meu"] = bool(set(l["cliente"] for l in x.get("pioraram", [])) & vis) and h.usuario_id != u.id
        out.append(x)
    return dict(itens=out, clientes=sorted(vis - {servico.CARGA_GLOBAL}), motivos=list(impactos.MOTIVOS_PRIORIZACAO))


def avisos_impacto(u, s, dias: int = 14) -> list[dict]:
    """Aviso quando uma mudança de OUTRA pessoa piorou pedidos: planejador do cliente afetado, PCP (todas) e
    gestor/administrador (quando atinge outro cliente que não o da mudança)."""
    vis = {c.nome for c in clientes_permitidos(u, s)}
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    desde = dt.datetime.now() - dt.timedelta(days=dias)
    av = []
    for h in s.scalars(select(db.ImpactoHistorico).where(db.ImpactoHistorico.quando >= desde, db.ImpactoHistorico.n_pioraram > 0)
                       .order_by(db.ImpactoHistorico.id.desc())):
        if h.usuario_id == u.id:
            continue
        afet = [c for c in (h.clientes_afetados or "").split("; ") if c]
        if u.perfil == "PCP":
            ok = True
        elif u.perfil in ("GESTOR", "ADMIN"):
            ok = bool(h.afeta_outro_cliente)
        elif u.perfil == "PLANEJADOR":
            ok = bool(set(afet) & vis)
        else:
            ok = False
        if not ok:
            continue
        meus = [c for c in afet if c in vis] if u.perfil == "PLANEJADOR" else afet
        outro_ = u.perfil == "PLANEJADOR" and h.cliente not in vis and h.acao != "PEDIDO DE COMPRA"     # WEB48: de outro cliente, só o nome
        av.append(dict(tipo="IMPACTO", gravidade="alta" if h.afeta_outro_cliente else "media",
                       titulo=(f"Mudança de {nomes.get(h.usuario_id, '?')} piorou {h.n_pioraram} pedido(s): "
                               + (_rot_outro(h.acao, h.cliente).lower().replace(f" {h.cliente.lower()}", f" {h.cliente}") if outro_
                                  else f"{h.acao.lower()} {h.pa} ({h.cliente})")),
                       detalhe=f"{_rot_outro(h.acao, h.cliente) if outro_ else h.descricao}. Motivo: {h.motivo or '—'}. Clientes afetados: {', '.join(meus)}. "
                               f"Em {h.quando:%d/%m/%Y %H:%M}. Veja o detalhe em Simular e ver impacto → Histórico de mudanças.",
                       chave=f"IMPACTO|{h.id}", tela="impactos", cliente=", ".join(meus)))
    return av
