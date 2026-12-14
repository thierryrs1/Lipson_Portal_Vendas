"""CHÃO DE FÁBRICA E SAÚDE DO BEAS — o que o apontamento (Terminal / WEB APPS do Beas) mostra, lido da carga SAP.

* resumo()      — produzido (boa/refugo), horas apontadas × padrão (eficiência), paradas por motivo (Pareto),
                  disponibilidade e OEE aproximado por linha (recurso), série por dia, apontamentos/paradas em aberto e
                  PROGRAMADO × REALIZADO: a linha programada no portal começou e terminou no dia combinado?
* saude()       — higiene dos dados do Beas que estraga o planejamento: OP produzida e não encerrada, OP vencida sem
                  produção, OP bloqueada, roteiro sem tempo, operação sem recurso, recurso sem capacidade, apontamento
                  esquecido aberto, data do portal × data do Beas (APS) divergentes.
* datas_beas()  — põe nas linhas da programação a data que está na OP do Beas (e se o APS planejou).

Fontes na carga (abas opcionais, CONSULTAS_SAP_PORTAL_v5): APONTAMENTOS (BEAS_ARBZEIT), PARADAS
(BEAS_APLATZ_STILLSTAND), OP_POSICOES com InicioBeas/FimBeas/ApsStatus (BEAS_FTHAUPT), OP_OPERACOES, RECURSOS.
Nada é gravado no Beas.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict


def _dt(v) -> dt.datetime | None:
    if not v:
        return None
    try:
        s = str(v)
        return dt.datetime.fromisoformat(s if "T" in s or len(s) > 10 else s + "T00:00")
    except ValueError:
        return None


def _d(v) -> dt.date | None:
    x = _dt(v)
    return x.date() if x else None


def _agora(h: dt.date) -> dt.datetime:
    """Momento atual para paradas/apontamentos em aberto (se a data-base da carga for antiga, o fim dela)."""
    n = dt.datetime.now()
    return n if n.date() >= h else dt.datetime.combine(h, dt.time(23, 59))


def _br(v) -> str:
    d = _d(v)
    return d.strftime("%d/%m/%Y") if d else ""


def _pct(a, b):
    return round(a / b, 4) if b else None


def _min_parada(p, agora: dt.datetime, ini_p: dt.datetime, fim_p: dt.datetime) -> float:
    """Minutos da parada dentro do período (parada aberta conta até agora)."""
    a, b = _dt(p["inicio"]), _dt(p["fim"]) or agora
    if a is None:
        return 0.0
    if p.get("minutos") and p.get("fim"):
        tot = p["minutos"]
        if a >= ini_p and b <= fim_p:
            return tot
    a2, b2 = max(a, ini_p), min(b, fim_p)
    return max(0.0, (b2 - a2).total_seconds() / 60)


def _linhas_por_op(painel: list[dict]) -> dict:
    m = {}
    for p in painel:
        for op in p.get("ops") or []:
            m.setdefault(str(op), p)
    return m


def resumo(apontamentos: list[dict], paradas: list[dict], recursos: list[dict], painel: list[dict], ops_beas: list[dict],
           hoje: str, dias: int = 30, recurso: str = "", cliente: str = "", agora: dt.datetime | None = None) -> dict:
    h = _d(hoje) or dt.date.today()
    agora = agora or _agora(h)
    ini_p = dt.datetime.combine(h - dt.timedelta(days=max(1, dias) - 1), dt.time.min)
    fim_p = dt.datetime.combine(h, dt.time.max)
    rec = {r["recurso"]: r for r in recursos}
    por_op = _linhas_por_op(painel)
    beas = {str(o["op"]): o for o in ops_beas}

    def cli_de(a):
        p = por_op.get(str(a.get("op")))
        return (p or {}).get("cliente") or ""

    aps = [a for a in apontamentos if ini_p <= (_dt(a["inicio"]) or dt.datetime.min) <= fim_p
           and (not recurso or a["recurso"] == recurso) and (not cliente or cli_de(a) == cliente)]
    pars = [p for p in paradas if (not recurso or p["recurso"] == recurso)
            and (_dt(p["inicio"]) or dt.datetime.max) <= fim_p and (_dt(p["fim"]) or agora) >= ini_p]

    R = defaultdict(lambda: dict(min=0.0, padrao=0.0, min_com_padrao=0.0, boa=0.0, refugo=0.0, parada=0.0, n_paradas=0, ops=set()))
    D = defaultdict(lambda: dict(boa=0.0, refugo=0.0, horas=0.0, parada=0.0))
    ref_mot = defaultdict(float)
    for a in aps:
        r = R[a["recurso"] or "(sem recurso)"]
        r["min"] += a["minutos"] or 0
        if a.get("minutos_padrao"):
            r["padrao"] += a["minutos_padrao"]
            r["min_com_padrao"] += a["minutos"] or 0
        r["boa"] += a["boa"] or 0
        r["refugo"] += a["refugo"] or 0
        r["ops"].add(a["op"])
        d = D[a["inicio"][:10]]
        d["boa"] += a["boa"] or 0
        d["refugo"] += a["refugo"] or 0
        d["horas"] += (a["minutos"] or 0) / 60
        if a.get("refugo"):
            ref_mot[a.get("motivo_refugo") or "(sem motivo)"] += a["refugo"]
    pareto = defaultdict(lambda: dict(min=0.0, n=0, grupo=""))
    abertas = []
    for p in pars:
        m = _min_parada(p, agora, ini_p, fim_p)
        r = R[p["recurso"] or "(sem recurso)"]
        r["parada"] += m
        r["n_paradas"] += 1
        D[max(p["inicio"][:10], ini_p.date().isoformat())]["parada"] += m / 60
        x = pareto[p["motivo"]]
        x["min"] += m
        x["n"] += 1
        x["grupo"] = x["grupo"] or p.get("grupo") or ""
        if not p.get("fim"):
            abertas.append(dict(recurso=p["recurso"], nome=(rec.get(p["recurso"]) or {}).get("nome", ""), motivo=p["motivo"], inicio=p["inicio"],
                                horas=round(max(0.0, (agora - _dt(p["inicio"])).total_seconds() / 3600) if _dt(p["inicio"]) else 0, 1)))

    linhas = []
    for rid, r in sorted(R.items()):
        info = rec.get(rid) or dict(nome="(recurso sem cadastro)", horas_dia=8.0, dias_semana=5.0, grupo="")
        cap = info["horas_dia"] * info["dias_semana"] / 7 * max(1, dias)          # horas disponíveis no período
        horas, parada = r["min"] / 60, r["parada"] / 60
        efic = _pct(r["padrao"], r["min_com_padrao"])
        qual = _pct(r["boa"], r["boa"] + r["refugo"])
        disp = max(0.0, 1 - parada / cap) if cap else None
        oee = round(disp * min(efic, 1.5) * qual, 4) if (disp is not None and efic is not None and qual is not None) else None
        linhas.append(dict(recurso=rid, nome=info.get("nome", ""), grupo=info.get("grupo", ""), horas_apontadas=round(horas, 1),
                           horas_padrao=round(r["padrao"] / 60, 1), eficiencia=efic, boa=r["boa"], refugo=r["refugo"],
                           refugo_pct=_pct(r["refugo"], r["boa"] + r["refugo"]), horas_parada=round(parada, 1), n_paradas=r["n_paradas"],
                           capacidade=round(cap, 1), utilizacao=_pct(horas, cap), disponibilidade=round(disp, 4) if disp is not None else None,
                           oee=oee, n_ops=len(r["ops"])))
    linhas.sort(key=lambda x: (x["oee"] is None, x["oee"] or 0))

    tot_min = sum(r["min"] for r in R.values())
    tot_pad, tot_mcp = sum(r["padrao"] for r in R.values()), sum(r["min_com_padrao"] for r in R.values())
    boa, refugo = sum(r["boa"] for r in R.values()), sum(r["refugo"] for r in R.values())
    parada = sum(r["parada"] for r in R.values()) / 60
    cap_tot = sum(l["capacidade"] for l in linhas)
    efic, qual = _pct(tot_pad, tot_mcp), _pct(boa, boa + refugo)
    disp = max(0.0, 1 - parada / cap_tot) if cap_tot else None
    tot_par = sum(x["min"] for x in pareto.values()) or 1
    acum = 0.0
    par_l = []
    for mot, x in sorted(pareto.items(), key=lambda kv: -kv[1]["min"]):
        acum += x["min"]
        par_l.append(dict(motivo=mot, grupo=x["grupo"], horas=round(x["min"] / 60, 1), n=x["n"], pct=round(x["min"] / tot_par, 4), acumulado=round(acum / tot_par, 4)))

    em_andamento = []
    for a in apontamentos:
        if not a.get("fim") and _dt(a["inicio"]) and (not recurso or a["recurso"] == recurso):
            hrs = (agora - _dt(a["inicio"])).total_seconds() / 3600
            p = por_op.get(str(a["op"])) or {}
            em_andamento.append(dict(op=a["op"], recurso=a["recurso"], operador=a.get("operador", ""), inicio=a["inicio"], horas=round(hrs, 1),
                                     esquecido=hrs > 12, pa=p.get("pa") or a.get("item") or "", cliente=p.get("cliente") or ""))

    return dict(tem_dados=bool(apontamentos or paradas), periodo=dict(de=ini_p.date().isoformat(), ate=h.isoformat(), dias=dias),
                kpis=dict(horas_apontadas=round(tot_min / 60, 1), horas_padrao=round(tot_pad / 60, 1), eficiencia=efic, boa=boa, refugo=refugo,
                          qualidade=qual, refugo_pct=_pct(refugo, boa + refugo), horas_parada=round(parada, 1), disponibilidade=round(disp, 4) if disp is not None else None,
                          oee=round(disp * min(efic, 1.5) * qual, 4) if (disp is not None and efic is not None and qual is not None) else None,
                          n_apontamentos=len(aps), n_paradas=len(pars), paradas_abertas=len(abertas), em_andamento=len(em_andamento)),
                recursos=linhas, dias=[dict(dia=k, **{kk: round(v, 1) for kk, v in x.items()}) for k, x in sorted(D.items())],
                pareto_paradas=par_l, refugo_motivos=[dict(motivo=k, qtd=v) for k, v in sorted(ref_mot.items(), key=lambda kv: -kv[1])],
                paradas_abertas=abertas, em_andamento=sorted(em_andamento, key=lambda x: -x["horas"]),
                aderencia=aderencia(apontamentos, painel, beas, h, cliente),
                recursos_lista=sorted({a["recurso"] for a in apontamentos} | {p["recurso"] for p in paradas} | set(rec)),
                clientes_lista=sorted({p.get("cliente") for p in painel if p.get("cliente") and p.get("ops")}))


def aderencia(apontamentos: list[dict], painel: list[dict], beas: dict, hoje: dt.date, cliente: str = "") -> dict:
    """PROGRAMADO (portal) × REALIZADO (apontamento): começou no dia programado? terminou até a data programada?"""
    por_op = defaultdict(list)
    for a in apontamentos:
        por_op[str(a["op"])].append(a)
    out = []
    for p in painel:
        if not p.get("data_programada") or not p.get("ops") or (cliente and p.get("cliente") != cliente):
            continue
        aps = [a for op in p["ops"] for a in por_op.get(str(op), [])]
        ini_prog = _d(p.get("data_inicio")) or _d(p["data_programada"])
        fim_prog = _d(p["data_programada"])
        ini_real = min((_d(a["inicio"]) for a in aps if _d(a["inicio"])), default=None)
        from .rotas_pcp_semana import etapa_de
        fechou = any(a.get("fechou") and etapa_de(a, {}) == "ENVASE" for a in aps) or any((beas.get(str(op)) or {}).get("plan") and
                                                          (beas[str(op)]["prod"] or 0) >= beas[str(op)]["plan"] - 1e-9 for op in p["ops"] if str(op) in beas)
        fim_real = max((_d(a.get("fim") or a["inicio"]) for a in aps if _d(a.get("fim") or a["inicio"])), default=None) if fechou else None
        if not aps:
            sit = "NÃO COMEÇOU — ATRASADA" if ini_prog and ini_prog < hoje else "AGUARDANDO INÍCIO"
        elif fechou:
            sit = "TERMINOU NO PRAZO" if fim_real and fim_real <= fim_prog else "TERMINOU ATRASADA"
        else:
            sit = "EM PRODUÇÃO — ATRASADA" if fim_prog < hoje else "EM PRODUÇÃO"
        out.append(dict(ordem_pa=p["ordem_pa"], cliente=p.get("cliente") or "", pa=p["pa"], produto=p.get("produto") or "",
                        pedido=(p.get("pedido_cliente") or "").split(" · ")[-1], ops=p["ops"], inicio_programado=ini_prog.isoformat() if ini_prog else None,
                        fim_programado=fim_prog.isoformat() if fim_prog else None, inicio_real=ini_real.isoformat() if ini_real else None,
                        fim_real=fim_real.isoformat() if fim_real else None, situacao=sit,
                        atraso_inicio=(ini_real - ini_prog).days if ini_real and ini_prog else ((hoje - ini_prog).days if ini_prog and ini_prog < hoje and not aps else None),
                        boa=sum(a["boa"] or 0 for a in aps), refugo=sum(a["refugo"] or 0 for a in aps), valor=p.get("valor") or 0))
    comecaram = [x for x in out if x["inicio_real"]]
    no_dia = [x for x in comecaram if abs(x["atraso_inicio"] or 0) <= 1]
    terminaram = [x for x in out if x["fim_real"]]
    no_prazo = [x for x in terminaram if x["situacao"] == "TERMINOU NO PRAZO"]
    ordem = {"NÃO COMEÇOU — ATRASADA": 0, "EM PRODUÇÃO — ATRASADA": 1, "TERMINOU ATRASADA": 2, "EM PRODUÇÃO": 3, "AGUARDANDO INÍCIO": 4, "TERMINOU NO PRAZO": 5}
    out.sort(key=lambda x: (ordem.get(x["situacao"], 9), x["inicio_programado"] or ""))
    cont = defaultdict(int)
    for x in out:
        cont[x["situacao"]] += 1
    return dict(linhas=out, contagem=dict(cont), inicio_no_dia=_pct(len(no_dia), len(comecaram)), fim_no_prazo=_pct(len(no_prazo), len(terminaram)),
                n_programadas=len(out))


def datas_beas(linhas: list[dict], ops_beas: list[dict], tolerancia: int = 1) -> None:
    """Linha da programação ganha beas_inicio/beas_fim (OP no Beas), beas_aps e divergencia_beas (dias, portal × Beas)."""
    b = {str(o["op"]): o for o in ops_beas}
    for l in linhas:
        os_ = [b[str(op)] for op in (l.get("ops") or []) if str(op) in b]
        ini = min((o["inicio"] for o in os_ if o.get("inicio")), default=None)
        fim = max((o["fim"] for o in os_ if o.get("fim")), default=None)
        l["beas_inicio"], l["beas_fim"], l["beas_aps"] = ini, fim, any(o.get("aps") for o in os_)
        l["beas_bloqueada"] = any(o.get("bloqueada") for o in os_)
        dif = None
        if l.get("data_programada") and fim:
            dif = (dt.date.fromisoformat(fim[:10]) - dt.date.fromisoformat(l["data_programada"][:10])).days
        l["divergencia_beas"] = dif if dif is not None and abs(dif) > tolerancia else None


# ------------------------------------------------------------------------------------------------ saúde do Beas
def saude(ops_beas: list[dict], operacoes: list[dict], recursos: list[dict], apontamentos: list[dict], painel: list[dict],
          hoje: str, dono: str = "PORTAL", agora: dt.datetime | None = None) -> dict:
    h = _d(hoje) or dt.date.today()
    agora = agora or _agora(h)
    por_op = _linhas_por_op(painel)
    rec = {r["recurso"]: r for r in recursos}
    itens = []

    def add(tipo, gravidade, texto, fazer, op="", item="", recurso="", extra=None):
        p = por_op.get(str(op)) or {}
        itens.append(dict(tipo=tipo, gravidade=gravidade, texto=texto, fazer=fazer, op=str(op), item=item or p.get("pa") or "",
                          cliente=p.get("cliente") or "", recurso=recurso, **(extra or {})))

    for o in ops_beas:
        plan, prod = o.get("plan") or 0, o.get("prod") or 0
        fim = _d(o.get("fim")) or _d(o.get("entrega"))
        if plan > 0 and prod >= plan - 1e-9:
            add("OP PRODUZIDA E NÃO ENCERRADA", "ALTA", f"OP {o['op']} ({o.get('item')}): produziu {prod:g} de {plan:g} e continua aberta no Beas.",
                "Dar o apontamento final (Final posting / Completion) ou encerrar a OP — aberta, ela segura material e polui o MRP.", o["op"], o.get("item"))
        elif fim and fim < h - dt.timedelta(days=7) and prod <= 0:
            add("OP VENCIDA SEM PRODUÇÃO", "MÉDIA", f"OP {o['op']} ({o.get('item')}): término {fim:%d/%m/%Y} já passou e nada foi produzido.",
                "Reprogramar a OP ou encerrar (Closed without work) se não vai mais ser produzida — o MRP continua reservando material.", o["op"], o.get("item"),
                extra=dict(dias=(h - fim).days))
        if o.get("bloqueada"):
            add("OP BLOQUEADA", "MÉDIA", f"OP {o['op']} ({o.get('item')}) está bloqueada no Beas: não aparece no terminal e o portal não grava a data.",
                "Ver com o PCP o motivo do bloqueio e liberar ou encerrar.", o["op"], o.get("item"))
        if not o.get("link") and str(o["op"]) not in por_op and not str(o.get("item") or "").startswith(("GL", "PI")):
            add("OP SEM PEDIDO DE VENDA", "BAIXA", f"OP {o['op']} ({o.get('item')}) não está ligada a nenhum pedido em carteira.",
                "Confirmar se é produção para estoque; se não, ligar ao pedido ou encerrar.", o["op"], o.get("item"))

    horas_op = defaultdict(float)
    for x in operacoes:
        horas_op[x["op"]] += x.get("horas_previstas") or 0
        if not x.get("recurso"):
            add("OPERAÇÃO SEM RECURSO", "MÉDIA", f"OP {x['op']}: operação '{x.get('operacao') or '?'}' sem recurso (linha).",
                "Corrigir o roteiro do item no Beas (recurso da operação) — sem recurso não entra na capacidade nem no APS.", x["op"])
        elif x["recurso"] not in rec and recursos:
            add("RECURSO SEM CADASTRO", "BAIXA", f"Recurso {x['recurso']} usado na OP {x['op']} não veio na aba RECURSOS.",
                "Conferir o cadastro do recurso no Beas (capacidade em horas/dia).", x["op"], recurso=x["recurso"])
    for op, hrs in horas_op.items():
        if hrs <= 0:
            add("ROTEIRO SEM TEMPO", "MÉDIA", f"OP {op}: as operações não têm tempo previsto (setup/processamento).",
                "Cadastrar os tempos no roteiro do item — sem tempo a capacidade e o APS ficam falsos.", op)
    for r in recursos:
        if (r.get("horas_dia") or 0) <= 0:
            add("RECURSO SEM CAPACIDADE", "MÉDIA", f"Recurso {r['recurso']} ({r.get('nome', '')}) sem horas por dia.",
                "Cadastrar capacidade (horas/dia) e calendário no Beas.", recurso=r["recurso"])
    for a in apontamentos:
        if not a.get("fim") and _dt(a["inicio"]) and (agora - _dt(a["inicio"])).total_seconds() > 12 * 3600:
            add("APONTAMENTO ESQUECIDO ABERTO", "ALTA", f"OP {a['op']} no recurso {a['recurso']}: iniciado em {_dt(a['inicio']):%d/%m %H:%M} e não parado"
                + (f" ({a['operador']})" if a.get("operador") else "") + ".",
                "Parar o apontamento no terminal (WO Stop) — senão as horas e a eficiência ficam erradas.", a["op"], recurso=a["recurso"])
    linhas = [dict(l) for l in painel if l.get("ops")]
    datas_beas(linhas, ops_beas)
    for l in linhas:
        if l.get("divergencia_beas"):
            d = l["divergencia_beas"]
            add("DATA DO PORTAL × DATA DO BEAS", "ALTA" if dono == "APS" and d > 0 else "MÉDIA",
                f"{l.get('cliente', '')} · {l['pa']}: programado no portal para {_br(l['data_programada'])}, no Beas termina em {_br(l['beas_fim'])} "
                f"({'+' if d > 0 else ''}{d} dia(s))" + (" — planejada pelo APS" if l.get("beas_aps") else "") + ".",
                ("O APS é o dono da data: avaliar se a data do Beas atende a entrega; se não, mudar a prioridade ou fixar no Gantt."
                 if dono == "APS" else "Regravar a programação (o portal grava na OP) ou conferir quem alterou a data no Beas."),
                (l.get("ops") or [""])[0], l["pa"], extra=dict(dias=d))
    g = {"ALTA": 0, "MÉDIA": 1, "BAIXA": 2}
    itens.sort(key=lambda x: (g.get(x["gravidade"], 9), x["tipo"], x["op"]))
    cont = defaultdict(int)
    for x in itens:
        cont[x["tipo"]] += 1
    return dict(itens=itens, contagem=dict(cont), total=len(itens), altas=sum(1 for x in itens if x["gravidade"] == "ALTA"),
                tem_dados=bool(ops_beas or operacoes))
