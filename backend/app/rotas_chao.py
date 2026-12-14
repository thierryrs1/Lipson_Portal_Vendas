"""CHÃO DE FÁBRICA (apontamentos do Beas) e SAÚDE DO BEAS — só leitura (ver chao_fabrica.py).

* GET /api/pcp/chao-fabrica?dias=30&recurso=&cliente= — produzido, refugo, paradas (Pareto), eficiência/OEE por linha,
  série por dia, em andamento e programado × realizado.
* GET /api/pcp/saude-beas — OPs esquecidas, produzidas e não encerradas, roteiros sem tempo, divergência de datas...
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from . import chao_fabrica, sap_conector
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_alertas import carga_global

router = APIRouter()


def _painel(u, s, out):
    if u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR"):
        return [p for p in out["painel"] if not p.get("op_granel")]
    nomes = {c.nome for c in clientes_permitidos(u, s)}
    return [p for p in out["painel"] if p.get("cliente") in nomes and not p.get("op_granel")]


@router.get("/api/pcp/chao-fabrica")
def chao(dias: int = 30, recurso: str = "", cliente: str = "", etapa: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    """etapa = PESAGEM / FABRICAÇÃO / ENVASE: só os apontamentos, paradas e linhas dessa etapa."""
    from .rotas_pcp_semana import etapa_de
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    aps, pars, recs = e.get("apontamentos") or [], e.get("paradas") or [], e.get("recursos") or []
    if etapa:
        grupos = {r["recurso"]: (r.get("grupo") or "") for r in recs}
        aps = [a for a in aps if etapa_de(a, grupos) == etapa]
        rs = {a.get("recurso") for a in aps} | {r["recurso"] for r in recs if etapa_de(dict(recurso=r["recurso"]), grupos) == etapa}
        recs = [r for r in recs if r["recurso"] in rs]
        pars = [p for p in pars if p["recurso"] in rs]
    r = chao_fabrica.resumo(aps, pars, recs, _painel(u, s, out), e.get("ops_beas") or [], out["hoje"], max(1, min(365, dias)), recurso, cliente)
    return dict(existe=True, hoje=out["hoje"], etapa=etapa, **r)


@router.get("/api/pcp/saude-beas")
def saude(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    dono = sap_conector.config(s).get("dono_data_op") or "PORTAL"
    r = chao_fabrica.saude(e.get("ops_beas") or [], e.get("operacoes") or [], e.get("recursos") or [], e.get("apontamentos") or [],
                           _painel(u, s, out), out["hoje"], dono)
    return dict(existe=True, hoje=out["hoje"], dono_data_op=dono, **r)
