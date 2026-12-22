"""VISÃO DO GESTOR: todos os clientes que o usuário pode ver, lado a lado (só leitura).

Cada cliente continua calculado SEPARADO (estoque nunca se mistura) — aqui só se somam as contagens.
Usa sempre a carteira oficial (última importação + decisões gravadas), nunca rascunho de simulação."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends
from sqlalchemy import select

from . import db, servico
from .auth import clientes_permitidos, get_db, usuario_atual

router = APIRouter()

GRUPOS = ("completo", "aguarda_pc", "comprar", "fora")


def grupo_pa(p: dict) -> str:
    """Completo = todos os insumos disponíveis; aguarda_pc = falta, mas já tem pedido de compra;
    comprar = falta e precisa comprar (inclui sem previsão); fora = produzido / produzindo / reprovado."""
    sit = p["situacao"] or ""
    if sit in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
        return "fora"
    if not p["insumos_em_falta"]:
        # o cálculo conta o PC atrasado como já chegado; para o faturamento ele é RISCO (o material não está em casa)
        return "aguarda_pc" if p.get("material_pc_atrasado") and not p.get("material_em_casa") else "completo"
    if "COMPRAR" in sit or "SEM PREVISÃO" in sit:
        return "comprar"
    return "aguarda_pc"


CORTE_RISCO_PADRAO = 15


def dia_corte(s) -> int:
    """Dia do mês a partir do qual um PA que só fica completo nesse dia é RISCO (configurável; padrão 15)."""
    try:
        v = int(db.ler_config(s, "dia_corte_risco", CORTE_RISCO_PADRAO) or CORTE_RISCO_PADRAO)
    except (TypeError, ValueError):
        v = CORTE_RISCO_PADRAO
    return min(28, max(1, v))


def classe_mes(p: dict, corte: int = CORTE_RISCO_PADRAO) -> tuple[str, str]:
    """Classe para o faturamento do mês: fora / completo / aguarda_pc / risco / comprar, e o motivo do risco.
    RISCO = aguarda fornecedor, mas o material só fica completo a partir do dia de corte do mês da entrega (ou depois
    do mês), ou o pedido de compra que completa já está atrasado — pode não dar tempo de produzir e cair da carteira."""
    g = grupo_pa(p)
    if g != "aguarda_pc":
        return g, ("falta comprar" if g == "comprar" else "")
    if p.get("material_pc_atrasado"):
        return "risco", "fornecedor atrasado"
    mes = (p.get("entrega_considerada") or "")[:7]
    quando = str(p.get("material_completo_em") or "")[:10]
    if mes and len(quando) == 10:
        if quando[:7] > mes:
            return "risco", "material completa depois do mês"
        if quando[:7] == mes and int(quando[8:10]) >= corte:
            return "risco", f"material completa no dia {int(quando[8:10])} (corte: dia {corte})"
    return "aguarda_pc", ""


def por_mes(painel: list[dict]) -> list[dict]:
    meses: dict[str, dict] = {}
    for p in painel:
        m = (p["entrega_considerada"] or "")[:7] or "sem data"
        r = meses.setdefault(m, dict(mes=m, pas=0, unidades=0, no_prazo=0, atrasam=0,
                                     **{g: 0 for g in GRUPOS}, **{f"un_{g}": 0 for g in GRUPOS}))
        g = grupo_pa(p)
        r[g] += 1
        r[f"un_{g}"] += p["quantidade"] or 0
        r["pas"] += 1
        r["unidades"] += p["quantidade"] or 0
        r["no_prazo"] += p["situacao"] == "NO PRAZO"
        r["atrasam"] += bool(p["atraso"]) or "SEM PREVISÃO" in (p["situacao"] or "")
    return sorted(meses.values(), key=lambda r: (r["mes"] == "sem data", r["mes"]))


@router.get("/api/gestor/resumo")
def resumo(u=Depends(usuario_atual), s=Depends(get_db)):
    from sqlalchemy import func
    hoje = dt.date.today()
    corte = dia_corte(s)
    permitidos = clientes_permitidos(u, s)
    if not permitidos:
        return dict(clientes=[], meses=[], dia_corte_risco=corte)
    cids = [c.id for c in permitidos]
    sub = select(func.max(db.Importacao.id)).where(db.Importacao.cliente_id.in_(cids)).group_by(db.Importacao.cliente_id)
    ultimas = {imp.cliente_id: imp for imp in s.scalars(select(db.Importacao).where(db.Importacao.id.in_(sub)))}
    clientes, total = [], {}
    for c in permitidos:
        imp = ultimas.get(c.id)
        if imp is None:
            continue
        out = servico.resultado(imp, s)
        meses = por_mes(out["painel"])
        for r in meses:
            t = total.setdefault(r["mes"], {k: 0 for k in r if k != "mes"} | dict(mes=r["mes"]))
            for k, v in r.items():
                if k != "mes":
                    t[k] += v
        atrasos = [p["atraso"] for p in out["painel"] if p["atraso"]]
        ins = [i for i in out["insumos"] if not i["ignorado"]]
        clientes.append(dict(
            id=c.id, nome=c.nome, sem_carteira=False, importacao_id=imp.id, data_base=imp.data_base.isoformat(),
            dias_desde_importacao=max(0, (hoje - imp.data_base).days), importada_por=imp.usuario.nome,
            kpis=out["kpis"], meses=meses,
            grupos={g: sum(r[g] for r in meses) for g in GRUPOS},
            unidades={g: sum(r[f"un_{g}"] for r in meses) for g in GRUPOS},
            atraso_medio=round(sum(atrasos) / len(atrasos)) if atrasos else 0, maior_atraso=max(atrasos, default=0),
            insumos_urgentes=sum(1 for i in ins if "URGENTE" in (i["situacao"] or "")),
            insumos_sem_lt=sum(1 for i in ins if i["lead_time"] is None and i["falta_nas_datas"] < 0),
            carga_sap=bool(out.get("carga_sap")),
            valor_total=round(sum(p.get("valor") or 0 for p in out["painel"]), 2) if out.get("carga_sap") else None,
            valores={g: round(sum(p.get("valor") or 0 for p in out["painel"] if classe_mes(p, corte)[0] == g), 2) for g in GRUPOS + ("risco",)} if out.get("carga_sap") else None,
            faturado=round(sum(f["valor"] for f in out.get("faturados") or []), 2) if out.get("carga_sap") else None,
            meses_faturados=len({f["mes"] for f in out.get("faturados") or []})))
    clientes.sort(key=lambda x: -(x["kpis"]["pas"] if x.get("kpis") else 0))
    meses_total = sorted(total.values(), key=lambda r: (r["mes"] == "sem data", r["mes"]))
    return dict(clientes=clientes, meses=meses_total, dia_corte_risco=corte)
