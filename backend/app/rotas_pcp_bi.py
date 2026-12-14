"""INDICADORES DO PCP e MUDANÇAS NA PROGRAMAÇÃO.

* /api/pcp/indicadores — volume, cumprimento, estabilidade, fila/agilidade, integração com o Beas, EXECUÇÃO REAL
  (apontamento), PRODUTIVIDADE (OEE, eficiência, refugo, paradas), CAPACIDADE (carga, gargalos, R$ em semana
  estourada) e QUALIDADE DO DADO (saúde do Beas, data portal × Beas), com farol (metas em /api/pcp/metas), série
  semanal, rankings por linha/cliente/planejador e o PAINEL EXECUTIVO (8 números com seta × foto de 7 dias atrás;
  a foto diária é guardada em config "pcp_fotos" quando Admin/PCP/Gestor abre a visão geral).
* /api/pcp/mudancas — linha do tempo das mudanças de programação (programar, reprogramar, tirar) dos clientes que
  o usuário vê, com o efeito na entrega, "novas desde a sua última visita" e marcar como visto.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_pcp import _linhas, acompanhamento, status_programacao

router = APIRouter()
EDITA_METAS = ("ADMIN", "GESTOR", "PCP")
# meta (bom) e alerta (ruim) — sentido "maior" = quanto maior melhor
METAS_PADRAO = {
    "aderencia": dict(meta=90, alerta=75, sentido="maior", unidade="%"),
    "realizado": dict(meta=90, alerta=75, sentido="maior", unidade="%"),
    "vencidas": dict(meta=0, alerta=3, sentido="menor", unidade="linhas"),
    "depois_entrega": dict(meta=0, alerta=10, sentido="menor", unidade="%"),
    "indice_reprog": dict(meta=10, alerta=25, sentido="menor", unidade="%"),
    "reprog_2mais": dict(meta=0, alerta=3, sentido="menor", unidade="linhas"),
    "ultima_hora": dict(meta=0, alerta=3, sentido="menor", unidade="mudanças"),
    "estabilidade": dict(meta=90, alerta=75, sentido="maior", unidade="%"),
    "deslize": dict(meta=2, alerta=7, sentido="menor", unidade="dias"),
    "completos_sem_prog": dict(meta=0, alerta=5, sentido="menor", unidade="linhas"),
    "dias_ate_programar": dict(meta=2, alerta=5, sentido="menor", unidade="dias"),
    "carteira_mes_programada": dict(meta=80, alerta=50, sentido="maior", unidade="%"),
    "antecedencia": dict(meta=7, alerta=3, sentido="maior", unidade="dias"),
    "beas_erros": dict(meta=0, alerta=1, sentido="menor", unidade="erros"),
    # execução real (apontamento do Beas)
    "exec_inicio_no_dia": dict(meta=85, alerta=70, sentido="maior", unidade="%"),
    "exec_fim_no_prazo": dict(meta=90, alerta=75, sentido="maior", unidade="%"),
    "exec_atrasadas": dict(meta=0, alerta=3, sentido="menor", unidade="linhas"),
    "exec_atraso_medio": dict(meta=1, alerta=3, sentido="menor", unidade="dias"),
    # produtividade
    "oee": dict(meta=65, alerta=50, sentido="maior", unidade="%"),
    "eficiencia": dict(meta=90, alerta=75, sentido="maior", unidade="%"),
    "disponibilidade": dict(meta=90, alerta=80, sentido="maior", unidade="%"),
    "refugo_pct": dict(meta=1, alerta=2.5, sentido="menor", unidade="%"),
    # capacidade
    "carga_4sem": dict(meta=85, alerta=100, sentido="menor", unidade="%"),
    "gargalos": dict(meta=0, alerta=2, sentido="menor", unidade="semanas"),
    # qualidade do dado
    "saude_altas": dict(meta=0, alerta=2, sentido="menor", unidade="itens"),
    "saude_total": dict(meta=0, alerta=10, sentido="menor", unidade="itens"),
    "divergencia_beas": dict(meta=0, alerta=3, sentido="menor", unidade="linhas"),
}
# painel executivo: os números de topo (ordem de exibição) e a foto diária guardada para a tendência
EXECUTIVO = ["completos_sem_prog", "exec_atrasadas", "exec_fim_no_prazo", "indice_reprog", "carteira_mes_programada", "oee", "gargalos", "saude_altas"]
FOTO = EXECUTIVO + ["vencidas", "depois_entrega", "aderencia", "estabilidade", "eficiencia", "refugo_pct", "carga_4sem", "divergencia_beas",
                    "exec_inicio_no_dia", "saude_total", "fat_programado", "reprog_2mais"]
TODOS = ("ADMIN", "PCP", "GESTOR", "COMPRADOR")


def metas(s) -> dict:
    m = db.ler_config(s, "metas_pcp", {}) or {}
    return {k: dict(v, **{kk: m.get(k, {}).get(kk, v[kk]) for kk in ("meta", "alerta")}) for k, v in METAS_PADRAO.items()}


def farol(valor, m) -> str:
    if valor is None:
        return "cinza"
    if m["sentido"] == "maior":
        return "verde" if valor >= m["meta"] else "vermelho" if valor < m["alerta"] else "amarelo"
    return "verde" if valor <= m["meta"] else "vermelho" if valor > m["alerta"] else "amarelo"


def _d(x):
    return dt.date.fromisoformat(str(x)[:10]) if x else None


def _eventos(u, s, cliente: str = ""):
    """Todos os eventos de programação dos clientes que o usuário vê (mais antigo primeiro)."""
    cls = {c.id: c.nome for c in clientes_permitidos(u, s)}
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    out = []
    for h in s.scalars(select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.cliente_id.in_(list(cls)))
                       .order_by(db.ProgramacaoHistorico.quando, db.ProgramacaoHistorico.id)):
        if cliente and cls.get(h.cliente_id) != cliente:
            continue
        out.append(dict(id=h.id, cliente_id=h.cliente_id, cliente=cls.get(h.cliente_id, ""), pa=h.pa, pedido=h.pedido or "",
                        entrega_pdv=h.entrega_pdv.isoformat() if h.entrega_pdv else None, ocorrencia=h.ocorrencia, acao=h.acao,
                        de=h.data_anterior.isoformat() if h.data_anterior else None, para=h.data_nova.isoformat() if h.data_nova else None,
                        motivo=h.motivo or "", observacao=h.observacao or "", usuario=nomes.get(h.usuario_id, ""), usuario_id=h.usuario_id,
                        quando=h.quando.isoformat(timespec="minutes") if h.quando else None, ops=h.ops or "", sap=h.sap or ""))
    return out


def _chave(cid, pa, pedido, entrega_pdv, oc):
    return (cid, pa, pedido or "", str(entrega_pdv or "")[:10], oc)


@router.get("/api/pcp/indicadores")
def indicadores(ini: str = "", fim: str = "", cliente: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    linhas = [l for l in _linhas(u, s) if not cliente or l["cliente_nome"] == cliente]
    hoje = _d(linhas[0]["hoje"]) if linhas else dt.date.today()
    d_ini = _d(ini) or hoje.replace(day=1)
    d_fim = _d(fim) or ((hoje.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1))
    if d_fim < d_ini:
        raise HTTPException(400, "O fim do período é antes do início.")
    no_per = lambda d: d is not None and d_ini <= d <= d_fim          # noqa: E731
    M = metas(s)
    ac = acompanhamento(u, s)
    acl = [l for l in ac["linhas"] if not cliente or l["cliente_nome"] == cliente]
    ev = _eventos(u, s, cliente)
    ev_per = [e for e in ev if no_per(_d(e["quando"]))]
    soma = lambda ls: round(sum(l.get("valor") or 0 for l in ls), 2)      # noqa: E731
    un = lambda ls: sum(l.get("quantidade") or 0 for l in ls)            # noqa: E731
    k = {}

    def put(cod, nome, valor, detalhe, como, grupo, linhas_=None, fmt=None):
        m = M.get(cod)
        k[cod] = dict(codigo=cod, nome=nome, valor=valor, detalhe=detalhe, como=como, grupo=grupo,
                      farol=farol(valor, m) if m else "azul", meta=m, unidade=(m or {}).get("unidade") or fmt or "",
                      linhas=linhas_ or [])

    def ref(l):
        return dict(cliente=l.get("cliente_nome"), pedido=l.get("pedido_cliente"), pa=l.get("pa"), produto=l.get("produto"),
                    valor=l.get("valor"), quantidade=l.get("quantidade"), entrega=l.get("entrega_considerada"),
                    data_programada=l.get("data_programada"), status=l.get("status") or l.get("pcp"), reprogramacoes=l.get("reprogramacoes", 0),
                    ultimo_motivo=l.get("ultimo_motivo", ""), cliente_id=l.get("cliente_id"))

    # ---------- VOLUME
    prog_per = [l for l in acl if no_per(_d(l["data_programada"]))]
    concl = [l for l in prog_per if l["status"] == "CONCLUÍDO"]
    vencidas_per = [l for l in prog_per if l["status"] == "CONCLUÍDO" or _d(l["data_programada"]) < hoje]
    put("programado", "Programado no período", len(prog_per), f"{un(prog_per):,.0f} un · R$ {soma(prog_per):,.0f}".replace(",", "."),
        "Linhas com o PA finalizado (término) programado dentro do período.", "Volume", [ref(l) for l in prog_per], "linhas")
    put("concluido", "Concluído (realizado)", len(concl), f"R$ {soma(concl):,.0f}".replace(",", "."),
        "Linhas programadas no período que já foram produzidas (apontadas no SAP/Beas ou com PA em estoque).", "Volume", [ref(l) for l in concl], "linhas")
    put("realizado", "Realizado ÷ programado vencido", round(len(concl) / len(vencidas_per) * 100, 1) if vencidas_per else None,
        f"{len(concl)} de {len(vencidas_per)} com data já vencida", "Das programações do período cuja data já chegou, quantas foram concluídas.", "Volume")
    mes_ini = hoje.replace(day=1)
    mes_fim = (mes_ini + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    prog_mes = [l for l in acl if l["data_programada"] and mes_ini <= _d(l["data_programada"]) <= mes_fim]
    mt = {x.mes: x.valor for x in s.scalars(select(db.Meta))}
    meta_mes = mt.get(hoje.strftime("%Y-%m")) or mt.get("PADRAO") or 0
    put("fat_programado", "Faturamento programado no mês", soma(prog_mes),
        (f"{soma(prog_mes) / meta_mes * 100:.1f}% da meta de R$ {meta_mes:,.0f}".replace(",", ".") if meta_mes and not cliente else f"{len(prog_mes)} linha(s)"),
        "R$ das linhas com término programado dentro do mês atual (o que o PCP já colocou para produzir).", "Volume", [ref(l) for l in prog_mes], "R$")

    # ---------- CUMPRIMENTO
    venc = [l for l in acl if l["data_programada"] and (l["status"] == "CONCLUÍDO" or _d(l["data_programada"]) < hoje) and no_per(_d(l["data_programada"]))]
    na_data = [l for l in venc if l["status"] == "CONCLUÍDO" and not l["reprogramacoes"]]
    put("aderencia", "Aderência à 1ª data", round(len(na_data) / len(venc) * 100, 1) if venc else None,
        f"{len(na_data)} de {len(venc)} programações vencidas cumpridas sem reprogramar",
        "Das programações do período que já venceram, % concluídas na data, sem reprogramação.", "Cumprimento")
    atr = [l for l in acl if l["status"] == "ATRASADO"]
    put("vencidas", "Programações vencidas não concluídas", len(atr),
        (f"R$ {soma(atr):,.0f} · atraso médio {sum(l['dias_atraso'] for l in atr) / len(atr):.0f} d · maior {max(l['dias_atraso'] for l in atr)} d".replace(",", ".") if atr else "nenhuma"),
        "A data programada já passou e o PA não foi finalizado — confirmar com a produção e reprogramar.", "Cumprimento", [ref(l) for l in atr])
    ativos = [l for l in acl if l["data_programada"] and l["status"] not in ("CONCLUÍDO",)]
    dep = [l for l in ativos if l.get("entrega_considerada") and l["data_programada"] > l["entrega_considerada"]]
    put("depois_entrega", "Programado depois da entrega pedida", round(len(dep) / len(ativos) * 100, 1) if ativos else None,
        f"{len(dep)} de {len(ativos)} programações ativas · R$ {soma(dep):,.0f}".replace(",", "."),
        "Programações cujo término fica depois da data de entrega do pedido (vai atrasar o cliente).", "Cumprimento", [ref(l) for l in dep])

    # ---------- ESTABILIDADE
    n_prog = sum(1 for e in ev_per if e["acao"] == "PROGRAMADO")
    n_rep = sum(1 for e in ev_per if e["acao"] == "REPROGRAMADO")
    n_rem = sum(1 for e in ev_per if e["acao"] == "REMOVIDO")
    base_ = n_prog or len(prog_per)
    put("reprogramacoes", "Reprogramações no período", n_rep, f"{n_prog} programação(ões) feitas · {n_rem} retirada(s)",
        "Quantas vezes uma data programada foi mudada dentro do período.", "Estabilidade", None, "mudanças")
    put("indice_reprog", "Índice de reprogramação", round(n_rep / base_ * 100, 1) if base_ else None,
        f"{n_rep} reprogramação(ões) ÷ {base_} programação(ões)", "Reprogramações ÷ programações do período (quanto menor, mais firme o plano).", "Estabilidade")
    r2 = [l for l in acl if l["reprogramacoes"] >= 2]
    put("reprog_2mais", "Linhas reprogramadas 2 vezes ou mais", len(r2), f"R$ {soma(r2):,.0f}".replace(",", "."),
        "Pedidos que já mudaram de data mais de uma vez — sinal de problema recorrente (material, máquina, prioridade).", "Estabilidade", [ref(l) for l in r2])
    uh = [e for e in ev_per if e["acao"] in ("REPROGRAMADO", "REMOVIDO") and e["de"] and (_d(e["de"]) - _d(e["quando"])).days < 7]
    put("ultima_hora", "Mudanças de última hora", len(uh), "alteradas a menos de 7 dias da data programada",
        "Reprogramações ou retiradas feitas quando faltavam menos de 7 dias para a data (dentro da janela congelada).", "Estabilidade", None, "mudanças")
    from .rotas_alertas import estabilidade as _est
    est = _est(u, s)["semanas"]
    est_ok = [w for w in est if w["estabilidade"] is not None and _d(w["semana"]) <= hoje]
    put("estabilidade", "Estabilidade do plano", round(sum(w["estabilidade"] for w in est_ok[-4:]) / len(est_ok[-4:]) * 100, 1) if est_ok else None,
        "média das últimas 4 semanas", "% das programações de cada semana que NÃO foram mudadas nem tiradas.", "Estabilidade")
    desl = [(_d(l["data_programada"]) - _d(l["primeira_data"])).days for l in acl if l["data_programada"] and l.get("primeira_data") and l["reprogramacoes"]]
    put("deslize", "Deslize médio da data", round(sum(desl) / len(desl), 1) if desl else None,
        f"{len(desl)} linha(s) reprogramada(s)", "Dias entre a 1ª data programada e a data atual (positivo = foi empurrada para frente).", "Estabilidade")
    mot, por_cli, por_pa = defaultdict(int), defaultdict(int), defaultdict(int)
    for e in ev_per:
        if e["acao"] in ("REPROGRAMADO", "REMOVIDO"):
            mot[e["motivo"] or "(sem motivo)"] += 1
            por_cli[e["cliente"]] += 1
            por_pa[f"{e['pa']}|{e['cliente']}"] += 1

    # ---------- FILA E AGILIDADE
    todas = linhas
    csp = [l for l in todas if l.get("pcp") == "COMPLETO — A PROGRAMAR"]
    idade = [(hoje - _d(l["material_completo_em"])).days for l in csp if l.get("material_completo_em") and _d(l["material_completo_em"]) < hoje]
    urg = [l for l in csp if l.get("entrega_considerada") and (_d(l["entrega_considerada"]) - hoje).days <= 14]
    put("completos_sem_prog", "Completos sem programação", len(csp),
        f"R$ {soma(csp):,.0f} · {len(urg)} com entrega em até 14 dias".replace(",", ".") + (f" · parados há {max(idade)} d" if idade else ""),
        "Material completo em casa e ainda sem data de produção — faturamento parado esperando o PCP.", "Fila e agilidade",
        [dict(ref(l), material_completo_em=l.get("material_completo_em")) for l in csp])
    por_ch = {_chave(l["cliente_id"], l["pa"], l["pedido_cliente"], l["entrega_pdv"], l["ocorrencia"]): l for l in todas}
    dias_p, antec = [], []
    for e in ev_per:
        if e["acao"] != "PROGRAMADO":
            continue
        q = _d(e["quando"])
        if e["para"]:
            antec.append((_d(e["para"]) - q).days)
        l = por_ch.get(_chave(e["cliente_id"], e["pa"], e["pedido"], e["entrega_pdv"], e["ocorrencia"]))
        mc = _d(l.get("material_completo_em")) if l else None
        if mc and mc <= q:
            dias_p.append((q - mc).days)
    put("dias_ate_programar", "Dias do material completo até programar", round(sum(dias_p) / len(dias_p), 1) if dias_p else None,
        f"{len(dias_p)} programação(ões) medidas", "Quanto tempo a linha ficou completa esperando o PCP programar.", "Fila e agilidade")
    put("antecedencia", "Antecedência da programação", round(sum(antec) / len(antec), 1) if antec else None,
        f"{len(antec)} programação(ões)", "Dias entre o dia em que o PCP programou e a data programada (planejar com antecedência dá estabilidade).", "Fila e agilidade")
    cart_mes = [l for l in todas if l.get("entrega_considerada") and mes_ini <= _d(l["entrega_considerada"]) <= mes_fim and l.get("pcp") != "PRODUZIDO"]
    cart_prog = [l for l in cart_mes if l.get("data_programada")]
    put("carteira_mes_programada", "Carteira do mês já programada", round(soma(cart_prog) / soma(cart_mes) * 100, 1) if soma(cart_mes) else None,
        f"R$ {soma(cart_prog):,.0f} de R$ {soma(cart_mes):,.0f} com entrega em {hoje:%m/%Y}".replace(",", "."),
        "R$ da carteira com entrega no mês (ainda não produzida) que já tem data de produção.", "Fila e agilidade")

    # ---------- INTEGRAÇÃO BEAS
    g = [x for x in s.scalars(select(db.GravacaoSAP).where(db.GravacaoSAP.objeto == "OP")) if no_per(x.quando.date())]
    put("beas_ok", "OPs gravadas no Beas", sum(1 for x in g if x.ok), f"{len(g)} tentativa(s) no período", "Início/término enviados à OP do Beas com sucesso.", "Integração", None, "OPs")
    put("beas_erros", "Erros ao gravar no Beas", sum(1 for x in g if not x.ok), (g and next((x.mensagem for x in reversed(g) if not x.ok), "")) or "nenhum",
        "Tentativas de gravar na OP do Beas que falharam (inclui gravação desligada).", "Integração")

    # ---------- EXECUÇÃO REAL, PRODUTIVIDADE, CAPACIDADE E QUALIDADE DO DADO (carga SAP global: apontamentos do Beas)
    from . import alertas as _al, chao_fabrica, sap_conector
    from .rotas_alertas import carga_global
    g_, out_, e_ = carga_global(s)
    por_linha, sem_prod = [], {}
    cap = None
    if g_ is not None:
        nomes = {c.nome for c in clientes_permitidos(u, s)}
        painel = [p for p in out_["painel"] if not p.get("op_granel") and (u.perfil in TODOS or p.get("cliente") in nomes) and (not cliente or p.get("cliente") == cliente)]
        ap_, pr_, rc_ = e_.get("apontamentos") or [], e_.get("paradas") or [], e_.get("recursos") or []
        beas = {str(o["op"]): o for o in e_.get("ops_beas") or []}
        tem_ap = bool(ap_)
        ref_p = lambda p, **x: dict(cliente=p.get("cliente"), pedido=p.get("pedido_cliente"), pa=p.get("pa"), produto=p.get("produto"), valor=p.get("valor"),   # noqa: E731
                                    quantidade=p.get("quantidade"), entrega=p.get("entrega_considerada"), data_programada=p.get("data_programada"),
                                    status=x.get("status", p.get("situacao")), reprogramacoes=p.get("n_alteracoes") or 0, ultimo_motivo=x.get("motivo", ""))
        # execução real
        ad = chao_fabrica.aderencia(ap_, painel, beas, hoje, cliente)["linhas"]
        ad_per = [x for x in ad if no_per(_d(x["fim_programado"]))]
        com = [x for x in ad_per if x["inicio_real"]]
        ter = [x for x in ad_per if x["fim_real"]]
        no_dia = [x for x in com if abs(x["atraso_inicio"] or 0) <= 1]
        no_prazo = [x for x in ter if x["situacao"] == "TERMINOU NO PRAZO"]
        atrs = [x for x in ad if x["situacao"] in ("NÃO COMEÇOU — ATRASADA", "EM PRODUÇÃO — ATRASADA")]
        atr_ini = [x["atraso_inicio"] for x in com if (x["atraso_inicio"] or 0) > 0]
        sem = "sem apontamento na carga (blocos 19/20)"
        po = {p["ordem_pa"]: p for p in painel}
        put("exec_inicio_no_dia", "Começou no dia programado", round(len(no_dia) / len(com) * 100, 1) if com and tem_ap else None,
            f"{len(no_dia)} de {len(com)} que começaram (±1 dia)" if tem_ap else sem,
            "Das linhas programadas no período que já começaram, % cujo 1º apontamento no Beas foi no dia programado (±1 dia).", "Execução real")
        put("exec_fim_no_prazo", "Terminou até a data programada", round(len(no_prazo) / len(ter) * 100, 1) if ter and tem_ap else None,
            f"{len(no_prazo)} de {len(ter)} que terminaram" if tem_ap else sem,
            "Das linhas programadas no período que já terminaram (apontamento final), % que terminaram até a data programada.", "Execução real")
        put("exec_atrasadas", "Atrasadas na fábrica (real)", len(atrs) if tem_ap else None,
            (f"{sum(1 for x in atrs if x['situacao'].startswith('NÃO'))} não começaram · {sum(1 for x in atrs if x['situacao'].startswith('EM'))} em produção · "
             f"R$ {sum(x['valor'] for x in atrs):,.0f}".replace(",", ".")) if tem_ap else sem,
            "Linhas programadas cujo início já passou sem apontamento, ou cujo término passou com a OP ainda em produção.", "Execução real",
            [ref_p(po[x["ordem_pa"]], status=x["situacao"]) for x in atrs if x["ordem_pa"] in po])
        put("exec_atraso_medio", "Atraso médio para começar", round(sum(atr_ini) / len(atr_ini), 1) if atr_ini else (0 if com else None),
            f"{len(atr_ini)} linha(s) começaram depois do dia" if tem_ap else sem,
            "Dias entre o início programado e o 1º apontamento, nas linhas que começaram atrasadas.", "Execução real")
        # produtividade
        ate = min(d_fim, hoje)
        ini_p = d_ini if (ate - d_ini).days >= 6 else ate - dt.timedelta(days=6)
        R = chao_fabrica.resumo(ap_, pr_, rc_, painel, [], ate.isoformat(), (ate - ini_p).days + 1, "", cliente)
        kk = R["kpis"]
        jan = f"{ini_p:%d/%m} a {ate:%d/%m}" + (" (últimos 7 dias)" if ini_p != d_ini else "")
        pc = lambda v: round(v * 100, 1) if v is not None else None      # noqa: E731
        put("oee", "OEE aproximado", pc(kk["oee"]) if tem_ap else None, f"{jan}" if tem_ap else sem,
            "Disponibilidade × eficiência × qualidade das linhas com apontamento (≥ 65% bom; < 50% ruim).", "Produtividade")
        put("eficiencia", "Eficiência (padrão ÷ apontado)", pc(kk["eficiencia"]) if tem_ap else None,
            f"{kk['horas_padrao']:,.0f} h padrão ÷ {kk['horas_apontadas']:,.0f} h apontadas".replace(",", ".") if tem_ap else sem,
            "Horas que o roteiro prevê para o que foi produzido ÷ horas apontadas. 100% = no tempo padrão.", "Produtividade")
        put("disponibilidade", "Disponibilidade das linhas", pc(kk["disponibilidade"]) if tem_ap else None,
            f"{kk['horas_parada']:,.1f} h paradas em {kk['n_paradas']} parada(s)".replace(",", "X").replace(".", ",").replace("X", ".") if tem_ap else sem,
            "1 − horas paradas ÷ horas disponíveis das linhas no período.", "Produtividade")
        put("refugo_pct", "Refugo", pc(kk["refugo_pct"]) if tem_ap else None,
            f"{kk['refugo']:,.0f} un de {kk['boa'] + kk['refugo']:,.0f} produzidas".replace(",", ".") if tem_ap else sem,
            "Quantidade refugada ÷ total produzido (boa + refugo) no apontamento.", "Produtividade")
        top = R["pareto_paradas"][0] if R["pareto_paradas"] else None
        put("horas_parada", "Horas paradas", kk["horas_parada"] if tem_ap else None,
            (f"maior motivo: {top['motivo']} ({top['horas']:g} h)" if top else "nenhuma parada") if tem_ap else sem,
            "Soma das paradas de linha apontadas no Beas no período.", "Produtividade", None, "h")
        put("producao_boa", "Produzido (peças boas)", kk["boa"] if tem_ap else None, f"{kk['n_apontamentos']} apontamento(s) · {jan}" if tem_ap else sem,
            "Soma das quantidades boas apontadas no período.", "Produtividade", None, "un")
        por_linha = R["recursos"]
        # capacidade (próximas 4 semanas)
        cap = _al.capacidade(e_.get("operacoes") or [], rc_, out_["painel"], out_["hoje"], 4)
        if cap["tem_dados"]:
            hs = sum(w["horas"] for r_ in cap["recursos"] for w in r_["semanas"])
            cp_ = sum(w["capacidade"] for r_ in cap["recursos"] for w in r_["semanas"])
            est_ = [(r_, w) for r_ in cap["recursos"] for w in r_["semanas"] if (w["pct"] or 0) > 1]
            ords = {o["ordem"] for _r, w in est_ for o in w["ops"] if o.get("ordem") is not None}
            ls_est = [po[o] for o in ords if o in po]
            put("carga_4sem", "Carga das linhas (4 semanas)", round(hs / cp_ * 100, 1) if cp_ else None,
                f"{hs:,.0f} h de OP para {cp_:,.0f} h disponíveis".replace(",", "."),
                "Horas das operações em aberto ÷ horas disponíveis das linhas nas próximas 4 semanas (acima de 85% sobra pouca folga).", "Capacidade")
            put("gargalos", "Semanas acima da capacidade", len(est_),
                (" · ".join(f"{r_['nome'] or r_['recurso']} {_d(w['semana']):%d/%m} {w['pct'] * 100:.0f}%" for r_, w in est_[:3]) or "nenhuma linha passa de 100%"),
                "Pares linha × semana (próximas 4) em que as horas das OPs passam da capacidade — gargalo.", "Capacidade", [ref_p(p) for p in ls_est])
            put("valor_estourado", "R$ em semana estourada", round(sum(p.get("valor") or 0 for p in ls_est), 2),
                f"{len(ls_est)} linha(s) de pedido nas semanas acima da capacidade",
                "Valor dos pedidos cujas OPs caem em linha × semana acima de 100% — risco de não produzir a tempo.", "Capacidade", [ref_p(p) for p in ls_est], "R$")
        # qualidade do dado
        dono = sap_conector.config(s).get("dono_data_op") or "PORTAL"
        sd = chao_fabrica.saude(e_.get("ops_beas") or [], e_.get("operacoes") or [], rc_, ap_, painel, out_["hoje"], dono)
        put("saude_altas", "Saúde do Beas — gravidade alta", sd["altas"], f"{sd['total']} item(ns) no total",
            "Itens de gravidade alta na aba Saúde do Beas (OP produzida e não encerrada, apontamento esquecido...). Zerar toda semana.", "Qualidade do dado")
        put("saude_total", "Saúde do Beas — todos os itens", sd["total"],
            " · ".join(f"{k_.lower()} {v}" for k_, v in list(sd["contagem"].items())[:3]) or "nada a corrigir",
            "Tudo o que nos dados do Beas atrapalha o MRP, a capacidade e o APS.", "Qualidade do dado")
        dl = [dict(l) for l in painel if l.get("ops") and l.get("data_programada")]
        chao_fabrica.datas_beas(dl, e_.get("ops_beas") or [])
        dv = [l for l in dl if l.get("divergencia_beas")]
        put("divergencia_beas", "Data do portal × data do Beas", len(dv),
            f"{sum(1 for l in dv if l['divergencia_beas'] > 0)} com o Beas mais tarde · dono da data: {'APS' if dono == 'APS' else 'Portal'}",
            "Linhas programadas cuja OP no Beas termina em outra data (mais de 1 dia de diferença).", "Qualidade do dado",
            [ref_p(l, status=f"{l['divergencia_beas']:+d} dia(s) no Beas") for l in dv])
        # produtividade por semana (série)
        w0_ = hoje - dt.timedelta(days=hoje.weekday())
        for i_ in range(-5, 1):
            w = w0_ + dt.timedelta(weeks=i_)
            fim_w = min(w + dt.timedelta(days=6), hoje)
            if not tem_ap:
                break
            rw = chao_fabrica.resumo(ap_, pr_, rc_, painel, [], fim_w.isoformat(), (fim_w - w).days + 1, "", cliente)["kpis"]
            sem_prod[w.isoformat()] = dict(oee=rw["oee"], eficiencia=rw["eficiencia"], refugo_pct=rw["refugo_pct"], boa=rw["boa"], horas_parada=rw["horas_parada"])

    # ---------- SÉRIE SEMANAL (8 semanas: 5 para trás, a atual e 2 para frente)
    w0 = hoje - dt.timedelta(days=hoje.weekday())
    sems = [w0 + dt.timedelta(weeks=i) for i in range(-5, 3)]
    serie = []
    for w in sems:
        we = w + dt.timedelta(days=6)
        pw = [l for l in acl if l["data_programada"] and w <= _d(l["data_programada"]) <= we]
        serie.append(dict(semana=w.isoformat(), programado=len(pw), valor_programado=soma(pw),
                          concluido=sum(1 for l in pw if l["status"] == "CONCLUÍDO"), atrasado=sum(1 for l in pw if l["status"] == "ATRASADO"),
                          reprogramacoes=sum(1 for e in ev if e["acao"] == "REPROGRAMADO" and w <= _d(e["quando"]) <= we),
                          estabilidade=next((x["estabilidade"] for x in est if x["semana"] == w.isoformat()), None),
                          carga=next((round(sum(x["horas"] for r_ in cap["recursos"] for x in r_["semanas"] if x["semana"] == w.isoformat())
                                            / (sum(x["capacidade"] for r_ in cap["recursos"] for x in r_["semanas"] if x["semana"] == w.isoformat()) or 1), 4)
                                      for _ in [0] if cap and cap["tem_dados"] and w.isoformat() in cap["semanas"]), None),
                          **(sem_prod.get(w.isoformat()) or {})))
    # ---------- RANKINGS POR CLIENTE E POR PLANEJADOR
    rk = defaultdict(lambda: dict(carteira=0.0, programadas=0, atrasadas=0, completos_sem_prog=0, valor_parado=0.0, reprogramacoes=0, mes=0.0, mes_prog=0.0))
    for l in todas:
        x = rk[l["cliente_nome"]]
        if l.get("pcp") != "PRODUZIDO":
            x["carteira"] += l.get("valor") or 0
        if l.get("pcp") == "COMPLETO — A PROGRAMAR":
            x["completos_sem_prog"] += 1
            x["valor_parado"] += l.get("valor") or 0
        ent = _d(l.get("entrega_considerada"))
        if ent and mes_ini <= ent <= mes_fim and l.get("pcp") != "PRODUZIDO":
            x["mes"] += l.get("valor") or 0
            x["mes_prog"] += (l.get("valor") or 0) if l.get("data_programada") else 0
    for l in acl:
        rk[l["cliente_nome"]]["programadas"] += 1
        rk[l["cliente_nome"]]["atrasadas"] += 1 if l["status"] == "ATRASADO" else 0
    for e in ev_per:
        if e["acao"] in ("REPROGRAMADO", "REMOVIDO"):
            rk[e["cliente"]]["reprogramacoes"] += 1
    rank_cli = [dict(cliente=c, **{k_: (round(v, 2) if isinstance(v, float) else v) for k_, v in x.items()},
                     pct_mes=round(x["mes_prog"] / x["mes"] * 100, 1) if x["mes"] else None) for c, x in rk.items() if c]
    rank_cli.sort(key=lambda x: (-x["atrasadas"], -x["completos_sem_prog"], -x["reprogramacoes"]))
    rank_plan = []
    if u.perfil in TODOS and not cliente:
        for p_ in s.scalars(select(db.Usuario).where(db.Usuario.perfil == "PLANEJADOR")):
            cs = [x for x in rank_cli if x["cliente"] in {c.nome for c in p_.clientes}]
            if not cs:
                continue
            agg = {k_: round(sum(x[k_] for x in cs), 2) for k_ in ("carteira", "programadas", "atrasadas", "completos_sem_prog", "valor_parado", "reprogramacoes", "mes", "mes_prog")}
            rank_plan.append(dict(planejador=p_.nome, clientes=len(cs), **agg, pct_mes=round(agg["mes_prog"] / agg["mes"] * 100, 1) if agg["mes"] else None))
        rank_plan.sort(key=lambda x: (-x["atrasadas"], -x["completos_sem_prog"]))
    # ---------- FOTO DIÁRIA (tendência) e PAINEL EXECUTIVO
    fotos = db.ler_config(s, "pcp_fotos", {}) or {}
    if u.perfil in ("ADMIN", "PCP", "GESTOR") and not cliente and not ini and not fim:
        hj = dt.date.today().isoformat()
        fotos[hj] = {c_: k[c_]["valor"] for c_ in FOTO if c_ in k}
        fotos = dict(sorted(fotos.items())[-400:])
        db.gravar_config(s, "pcp_fotos", fotos, u.id)
        s.commit()
    datas_f = sorted(fotos)
    ref7 = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    ant_d = max((d_ for d_ in datas_f if d_ <= ref7), default=next((d_ for d_ in datas_f if d_ < dt.date.today().isoformat()), None))
    executivo = []
    for c_ in EXECUTIVO:
        if c_ not in k:
            continue
        x = k[c_]
        anterior = fotos.get(ant_d, {}).get(c_) if ant_d and not cliente else None
        m = x["meta"]
        melhorou = None
        if anterior is not None and x["valor"] is not None and anterior != x["valor"] and m:
            melhorou = (x["valor"] > anterior) == (m["sentido"] == "maior")
        executivo.append(dict(x, linhas=x["linhas"][:200], anterior=anterior, data_anterior=ant_d, melhorou=melhorou,
                              tendencia=[dict(dia=d_, valor=fotos[d_].get(c_)) for d_ in datas_f[-30:]] if not cliente else []))
    return dict(hoje=hoje.isoformat(), ini=d_ini.isoformat(), fim=d_fim.isoformat(), cliente=cliente,
                clientes=sorted({l["cliente_nome"] for l in _linhas(u, s)}), indicadores=list(k.values()), serie=serie,
                motivos=sorted(mot.items(), key=lambda x: -x[1]), por_cliente=sorted(por_cli.items(), key=lambda x: -x[1]),
                por_pa=[dict(pa=k_.split("|")[0], cliente=k_.split("|")[1], n=v) for k_, v in sorted(por_pa.items(), key=lambda x: -x[1])[:15]],
                edita_metas=u.perfil in EDITA_METAS, executivo=executivo, fotos=len(datas_f), por_linha=por_linha,
                ranking_clientes=rank_cli, ranking_planejadores=rank_plan)


@router.put("/api/pcp/metas")
def gravar_metas(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{codigo: {meta, alerta}} — faróis dos indicadores do PCP."""
    if u.perfil not in EDITA_METAS:
        raise HTTPException(403, "Só Administrador, Gestor ou PCP alteram as metas do PCP.")
    m = db.ler_config(s, "metas_pcp", {}) or {}
    for cod, v in (d or {}).items():
        if cod in METAS_PADRAO:
            try:
                m[cod] = dict(meta=float(v["meta"]), alerta=float(v["alerta"]))
            except (KeyError, TypeError, ValueError):
                raise HTTPException(400, f"Meta inválida para {cod}.") from None
    db.gravar_config(s, "metas_pcp", m, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="metas_pcp", detalhe=", ".join(m)))
    s.commit()
    return metas(s)


# ------------------------------------------------------------------ MUDANÇAS NA PROGRAMAÇÃO
def _visto(u, s):
    return db.ler_config(s, f"pcp_mudancas_visto:{u.id}", None)


def _impactos_programacao(u, s) -> list[dict]:
    """Impactos gravados das mudanças do PCP (quem piorou / melhorou), já com o recorte de clientes do usuário: de outro
    cliente só o nome (regra da casa)."""
    from .auth import VEEM_TODOS
    from . import impactos as _imp
    vis = {c.nome for c in clientes_permitidos(u, s)}
    todos = u.perfil in VEEM_TODOS or u.acesso_geral
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    out = []
    for h in s.scalars(select(db.ImpactoHistorico).where(db.ImpactoHistorico.acao.in_(("PROGRAMADO", "REPROGRAMADO", "REMOVIDO")))):
        x = _imp.json_hist(h, nomes)
        lst = []
        for z in x.get("pioraram") or []:
            if todos or z.get("cliente") in vis:
                lst.append(dict(cliente=z.get("cliente"), pedido=z.get("pedido"), pa=z.get("pa"), produto=z.get("produto"),
                                motivo=z.get("motivo") or "", causa=z.get("causa") or ""))
        mel = [dict(cliente=z.get("cliente"), pedido=z.get("pedido"), pa=z.get("pa"), motivo=z.get("motivo") or "")
               for z in x.get("melhoraram") or [] if todos or z.get("cliente") in vis]
        out.append(dict(id=x["id"], quando=x["quando"], acao=x["acao"], pa=x["pa"], pedido=x["pedido"], descricao=x["descricao"],
                        n_pioraram=x["n_pioraram"], n_melhoraram=x["n_melhoraram"], clientes_afetados=x["clientes_afetados"],
                        pioraram=lst[:30], melhoraram=mel[:30], ocultos=max(0, x["n_pioraram"] - len(lst))))
    return out


def _casa_impacto(imps: list[dict], e: dict) -> dict | None:
    """O impacto gravado da mesma mudança: mesmo pedido/PA/ação e a mesma data nova no texto; o mais perto no tempo."""
    para = _d(e.get("para"))
    cand = [x for x in imps if x["acao"] == e["acao"] and x["pa"] == e["pa"] and (x["pedido"] or "") == (e["pedido"] or "")
            and (not para or para.strftime("%d/%m/%Y") in (x["descricao"] or "") or e["acao"] == "REMOVIDO")]
    if not cand:
        return None
    q = e.get("quando") or ""
    return min(cand, key=lambda x: abs((dt.datetime.fromisoformat(x["quando"]) - dt.datetime.fromisoformat(q)).total_seconds()) if q and x["quando"] else 0)


@router.get("/api/pcp/mudancas")
def mudancas(dias: int = 30, cliente: str = "", tipo: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    linhas = _linhas(u, s)
    hoje = _d(linhas[0]["hoje"]) if linhas else dt.date.today()
    por_ch = {_chave(l["cliente_id"], l["pa"], l["pedido_cliente"], l["entrega_pdv"], l["ocorrencia"]): l for l in linhas}
    visto = _visto(u, s)
    lim = (dt.datetime.now() - dt.timedelta(days=max(1, dias))).isoformat(timespec="minutes")
    ev = [e for e in _eventos(u, s, cliente) if (e["quando"] or "") >= lim and (not tipo or e["acao"] == tipo)]
    cont = defaultdict(int)
    for e in _eventos(u, s, cliente):
        if e["acao"] in ("REPROGRAMADO", "REMOVIDO"):
            cont[_chave(e["cliente_id"], e["pa"], e["pedido"], e["entrega_pdv"], e["ocorrencia"])] += 1
    imps = _impactos_programacao(u, s)
    out = []
    for e in reversed(ev):
        ch = _chave(e["cliente_id"], e["pa"], e["pedido"], e["entrega_pdv"], e["ocorrencia"])
        l = por_ch.get(ch) or {}
        entrega = _d(l.get("entrega_considerada") or e["entrega_pdv"])
        de, para = _d(e["de"]), _d(e["para"])
        efeito, dias_ = "", None
        if e["acao"] == "REPROGRAMADO" and de and para:
            dias_ = (para - de).days
            efeito = (f"produção {dias_} dia(s) depois" if dias_ > 0 else f"produção {-dias_} dia(s) antes" if dias_ < 0
                      else "mesmo término (mudou o início)")
        elif e["acao"] == "REMOVIDO":
            efeito = "saiu da programação — volta para a fila"
        elif e["acao"] == "PROGRAMADO":
            efeito = "entrou na programação"
        elif e["acao"] == "ENTREGA MUDOU":           # WEB50: a entrega do PV mudou no SAP; a data de produção ficou
            efeito = (f"a entrega do pedido mudou no SAP ({de.strftime('%d/%m/%Y') if de else '—'} → "
                      f"{para.strftime('%d/%m/%Y') if para else '—'}) — a programação foi mantida")
            para = _d(l.get("data_programada")) if l else None
        passa = bool(para and entrega and para > entrega)
        # WEB45: efeito na ENTREGA (não só na data de produção): quantos dias antes da entrega pedida fica pronto
        if para and entrega and e["acao"] != "REMOVIDO":
            folga = (entrega - para).days
            ef_entrega = (f"passa da entrega pedida ({entrega.strftime('%d/%m/%Y')}) em {-folga} dia(s)" if folga < 0 else
                          f"fica pronto {folga} dia(s) antes da entrega pedida ({entrega.strftime('%d/%m/%Y')}) — a entrega não atrasa" if folga > 0 else
                          f"pronto no dia da entrega pedida ({entrega.strftime('%d/%m/%Y')})")
        elif e["acao"] == "REMOVIDO":
            ef_entrega = "sem data de produção — depende da fila e do material"
        else:
            ef_entrega = ""
        # o motivo combina com a mudança?
        txt = f"{e['motivo']} {e['observacao']}".lower()
        aviso_motivo = ""
        if dias_ and dias_ > 0 and "antecip" in txt:
            aviso_motivo = "o motivo fala em antecipar, mas a produção foi para DEPOIS — confira com quem mudou"
        elif dias_ and dias_ < 0 and any(w in txt for w in ("adiou", "adiar", "postergar", "atras")):
            aviso_motivo = "o motivo fala em adiar, mas a produção foi para ANTES — confira com quem mudou"
        st = status_programacao(l, hoje)[0] if l else ""
        agora = None
        if l:
            prev = _d(l.get("previsao"))
            dp = _d(l.get("data_programada"))
            problemas = []
            if prev and entrega and prev > entrega:
                problemas.append(f"previsão de entrega {prev.strftime('%d/%m/%Y')} — {(prev - entrega).days} dia(s) depois da entrega pedida")
            if dp and dp < hoje and st == "ATRASADO" and not str(l.get("programacao_alerta") or "").startswith("PROGRAMAÇÃO VENCIDA"):
                problemas.append(f"a data de produção ({dp.strftime('%d/%m/%Y')}) já passou e o PA não foi finalizado")
            if l.get("material_em_casa") is False and (l.get("insumos_em_falta") or 0) > 0:
                problemas.append(f"falta material ({int(l['insumos_em_falta'])} insumo(s))" + (f" — completa em {_d(l['completos_em']).strftime('%d/%m/%Y')}"
                                                                                           if _d(l.get("completos_em")) and l["completos_em"] < "2099" else ""))
            if l.get("programacao_alerta"):
                problemas.append(l["programacao_alerta"])
            agora = dict(data_programada=l.get("data_programada"), previsao=l.get("previsao"), atraso=l.get("atraso") or 0,
                         situacao=l.get("situacao_tela") or l.get("situacao") or "", problemas=problemas,
                         entrega_ok=bool(prev and entrega and prev <= entrega))
        imp = _casa_impacto(imps, e)
        out.append(dict(e, produto=(l.get("produto") or "").split("] ")[-1], valor=l.get("valor"), quantidade=l.get("quantidade"),
                        entrega=entrega.isoformat() if entrega else None, efeito=efeito, efeito_entrega=ef_entrega, dias=dias_, passa_entrega=passa,
                        aviso_motivo=aviso_motivo, agora=agora, impacto=imp, linha="|".join(str(x) for x in ch),
                        alteracoes_linha=cont.get(ch, 0), status=st or ("fora da carteira" if not l else ""), na_carteira=bool(l),
                        nova=bool(visto is None or (e["quando"] or "") > visto) and e["usuario_id"] != u.id))
    resumo = dict(total=len(out), reprogramadas=sum(1 for x in out if x["acao"] == "REPROGRAMADO"), retiradas=sum(1 for x in out if x["acao"] == "REMOVIDO"),
                  programadas=sum(1 for x in out if x["acao"] == "PROGRAMADO"),
                  entregas_mudaram=sum(1 for x in out if x["acao"] == "ENTREGA MUDOU"), atrasaram=sum(1 for x in out if (x["dias"] or 0) > 0),
                  passam_entrega=sum(1 for x in out if x["passa_entrega"]), novas=sum(1 for x in out if x["nova"]),
                  linhas=len({x["linha"] for x in out}),
                  pioraram_outros=sum(1 for x in out if (x["impacto"] or {}).get("n_pioraram")),
                  com_problema_agora=len({x["linha"] for x in out if (x["agora"] or {}).get("problemas")}),
                  valor_afetado=round(sum(x["valor"] or 0 for x in out if x["acao"] != "PROGRAMADO"), 2))
    return dict(hoje=hoje.isoformat(), dias=dias, cliente=cliente, mudancas=out, resumo=resumo, visto=visto,
                clientes=sorted({l["cliente_nome"] for l in linhas}))


@router.post("/api/pcp/mudancas/visto")
def marcar_visto(u=Depends(usuario_atual), s=Depends(get_db)):
    agora = dt.datetime.now().isoformat(timespec="minutes")
    db.gravar_config(s, f"pcp_mudancas_visto:{u.id}", agora, u.id)
    s.commit()
    return dict(visto=agora)


def novas_para(u, s) -> list[dict]:
    """Mudanças (reprogramar/tirar) feitas por outra pessoa desde a última visita — para a Central de Avisos."""
    visto = _visto(u, s) or (dt.datetime.now() - dt.timedelta(days=7)).isoformat(timespec="minutes")
    return [e for e in _eventos(u, s) if e["acao"] in ("REPROGRAMADO", "REMOVIDO") and (e["quando"] or "") > visto and e["usuario_id"] != u.id]
