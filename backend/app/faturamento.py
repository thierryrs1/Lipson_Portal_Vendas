"""FATURAMENTO E KPIs (pedido do Guilherme em 02/12/2026).

* Apontado a faturar: linhas da carteira com o pedido produzido (APONTADO) ou parte pronta no estoque de PA (APONTADO
  PARCIAL) e ainda sem nota — valor parado, há quantos dias, se a entrega pedida já passou.
* Faturamento: as notas da aba FATURADOS da carga SAP, nota a nota (devolução negativa), com cliente, planejador da
  carteira e família do produto — a tela faz os indicadores, filtros e o drill-down (empresa → cliente → mês → nota).
  Por linha do pedido: OTIF (no prazo e completo) e atraso da última nota × entrega pedida.
* Quem vê o quê: planejador e comercial só os clientes da carteira deles; gestor, diretoria, PCP, compras e admin, tudo.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from . import db, servico, tipos_produto
from .auth import clientes_permitidos, get_db, usuario_atual

router = APIRouter()
TODOS = ("ADMIN", "GESTOR", "PCP", "COMPRADOR", "CONSULTA")


def _notas(e: dict) -> list[dict]:
    """Notas da carga: faturados_nf (cargas novas) ou, nas antigas, reconstruídas de faturados_linhas."""
    if e.get("faturados_nf"):
        return [dict(x) for x in e["faturados_nf"]]
    out = []
    for l in e.get("faturados_linhas") or []:
        for n in l.get("notas") or []:
            dev = (n.get("qtd") or 0) < 0 or (n.get("valor") or 0) < 0
            out.append(dict(data=n["data"], numero=n.get("numero") or "", tipo="DEVOLUÇÃO" if dev else "VENDA", cliente=l.get("cliente") or "", pa=l.get("pa") or "",
                            descricao="", qtd=n.get("qtd") or 0, valor=n.get("valor") or 0, valor_sem=None, pedido=l.get("ped_lipson") or "",
                            linha=str(l.get("linha") or ""), entrega=l.get("entrega"), qtd_pedida=l.get("qtd_pedida")))
    return out


def _metas(s) -> dict:
    return {m.mes: m.valor for m in s.scalars(select(db.Meta))}


@router.get("/api/faturamento")
def faturamento(u=Depends(usuario_atual), s=Depends(get_db)):
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    if g is None:
        raise HTTPException(404, "Ainda não há carga SAP. O faturamento vem da aba FATURADOS da carga.")
    e = g.get_entradas()
    out = servico.calculo_global(g, s)
    hoje = g.data_base
    vis = None if (u.perfil in TODOS or u.acesso_geral) else {c.nome for c in clientes_permitidos(u, s)}
    regras = tipos_produto.regras(s)
    from .rotas_familias import cadastro_e_familias
    cad_pa, fam_pa = cadastro_e_familias(s, g)                 # WEB52: família pelo cadastro do item no SAP
    eq_fam = tipos_produto.equivalencias(s)
    # planejador de cada cliente (cadastro do usuário)
    plan = defaultdict(list)
    for x in s.scalars(select(db.Usuario).where(db.Usuario.perfil == "PLANEJADOR", db.Usuario.ativo.is_(True))):
        for c in x.clientes:
            plan[c.nome].append(x.nome)
    desc_pa, tipo_sap = {}, {}
    for p in out.get("painel") or []:
        desc_pa.setdefault(p["pa"], (p.get("descricao_pa") or p.get("produto") or "").replace("[", "").split("] ")[-1])
        if p.get("tipo_produto_sap"):
            tipo_sap.setdefault(p["pa"], p["tipo_produto_sap"])
    notas = []
    for n in _notas(e):
        if vis is not None and n["cliente"] not in vis:
            continue
        n["descricao"] = n.get("descricao") or desc_pa.get(n["pa"], "")
        f_ = fam_pa.get(n["pa"]) or tipos_produto.familia(cad_pa.get(n["pa"]), n["descricao"], regras, eq_fam)
        n["familia"] = f_["rotulo"] if f_["origem"] == "CADASTRO" else tipos_produto.classificar(n["descricao"], tipo_sap.get(n["pa"], ""), regras)[0]
        n["ref_cliente"] = (cad_pa.get(n["pa"]) or {}).get("ref") or ""
        n["planejador"] = ", ".join(sorted(plan.get(n["cliente"], []))) or "(sem planejador)"
        n["mes"] = n["data"][:7]
        notas.append(n)
    # por linha do pedido: OTIF e atraso (última nota × entrega pedida)
    por_linha = {}
    for n in notas:
        if not n.get("pedido") or n["tipo"] != "VENDA":
            continue
        k = (n["pedido"], n.get("linha") or "")
        x = por_linha.setdefault(k, dict(pedido=n["pedido"], linha=n.get("linha") or "", cliente=n["cliente"], pa=n["pa"], descricao=n["descricao"], familia=n["familia"],
                                         planejador=n["planejador"], entrega=n.get("entrega"), qtd_pedida=n.get("qtd_pedida"), qtd=0.0, valor=0.0, ultima=None, notas=0))
        x["qtd"] += n["qtd"] or 0
        x["valor"] += n["valor"] or 0
        x["notas"] += 1
        x["ultima"] = max(x["ultima"] or "", n["data"])
    linhas = []
    for x in por_linha.values():
        atraso = (dt.date.fromisoformat(x["ultima"]) - dt.date.fromisoformat(x["entrega"])).days if x["entrega"] and x["ultima"] else None
        completa = x["qtd_pedida"] is None or x["qtd"] >= 0.99 * float(x["qtd_pedida"] or 0)
        linhas.append(dict(x, valor=round(x["valor"], 2), mes=(x["ultima"] or "")[:7], atraso=atraso, no_prazo=atraso is not None and atraso <= 0,
                           completa=completa, otif=atraso is not None and atraso <= 0 and completa))
    # apontado a faturar (carteira): pedido produzido ou parte pronta no estoque de PA, ainda sem nota
    apont = []
    previsto_mes = 0.0
    mes_atual = hoje.strftime("%Y-%m")
    for p in out.get("painel") or []:
        if p.get("op_granel") or (vis is not None and p.get("cliente") not in vis):
            continue
        et = p.get("etapa_producao") or ""
        qtd = float(p.get("quantidade") or 0)
        pronto = min(qtd, float(p.get("estoque_pa") or 0)) if et != "APONTADO" else qtd
        val = float(p.get("valor") or 0)
        if et in ("APONTADO", "APONTADO PARCIAL") and pronto > 0:
            dias = (hoje - dt.date.fromisoformat(p["apontado_em"])).days if p.get("apontado_em") else None
            apont.append(dict(cliente=p.get("cliente") or "", planejador=", ".join(sorted(plan.get(p.get("cliente") or "", []))) or "(sem planejador)",
                              pedido=p.get("pedido_cliente") or "", ped_lipson=p.get("ped_lipson") or "", pa=p["pa"], produto=desc_pa.get(p["pa"], p.get("produto") or ""),
                              etapa=et, quantidade=qtd, pronto=pronto, valor_pronto=round(val * (pronto / qtd if qtd else 0), 2), valor=round(val, 2),
                              apontado_em=p.get("apontado_em"), dias_parado=dias, entrega=p.get("entrega_pdv"),
                              entrega_passou=bool(p.get("entrega_pdv") and p["entrega_pdv"] < hoje.isoformat())))
        # previsão do mês: carteira com entrega neste mês — e a ATRASADA, de meses anteriores (Guilherme, 04/12/2026: vai
        # ser faturada neste mês) — com material completo / produzida
        if "" < (p.get("entrega_considerada") or "")[:7] <= mes_atual and ((not p.get("insumos_em_falta") and not (p.get("material_pc_atrasado") and not p.get("material_em_casa")))
                                                                     or (p.get("situacao") or "") in ("PRODUZIDO", "PRODUZINDO") or et.startswith("APONTADO")):
            previsto_mes += val
    apont.sort(key=lambda a: (-(a["dias_parado"] or 0), -a["valor_pronto"]))
    return dict(hoje=hoje.isoformat(), mes_atual=mes_atual, notas=notas, linhas=linhas, apontado=apont, metas=_metas(s),
                previsto_mes_carteira=round(previsto_mes, 2), todos=vis is None,
                clientes=sorted({n["cliente"] for n in notas} | {a["cliente"] for a in apont}),
                planejadores=sorted({n["planejador"] for n in notas} | {a["planejador"] for a in apont}),
                familias=sorted({n["familia"] for n in notas}), fonte="nota a nota" if e.get("faturados_nf") else "por linha do pedido (carga antiga)")
