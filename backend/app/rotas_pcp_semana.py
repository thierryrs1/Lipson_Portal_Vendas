"""PCP — PLANO DA SEMANA (programado × produzido × entregas) e PROCESSO DA OP (chão de fábrica de ponta a ponta).

* GET /api/pcp/semana?semana=AAAA-MM-DD&cliente=
  - semana escolhida (segunda-feira): programado (R$, un), produzido até o fim da semana (apontamento de envase), faltou,
    aderência, entregas da semana (no prazo × atrasam — o R$ que deixa de sair na semana), o que saiu da semana
    (reprogramado/retirado), por cliente e linha a linha com o motivo de não ter produzido;
  - série das últimas 5 e próximas 4 semanas (programado × produzido × faltou × entregas atrasadas).
* GET /api/pcp/chao-fabrica/ops?dias=90&etapa=&cliente=&busca= — OPs com tempo de ponta a ponta (1º apontamento → último),
  tempo trabalhado e espera entre etapas, e a média por produto.
* GET /api/pcp/chao-fabrica/processo?op= — o processo da OP etapa a etapa (pesagem → fabricação → envase): início, fim,
  horas trabalhadas, espera antes, eficiência, refugo, operadores, paradas da linha no período e comparação com a média do produto.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from . import db, servico
from .auth import clientes_permitidos, get_db, usuario_atual
from .chao_fabrica import _dt
from .rotas_alertas import carga_global

router = APIRouter()
ETAPAS = ("PESAGEM", "FABRICAÇÃO", "ENVASE")


def _seg(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def _d(v):
    if not v:
        return None
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _br(d):
    d = str(d or "")
    return f"{d[8:10]}/{d[5:7]}" if len(d) >= 10 else d


def _painel(u, s, out, cliente=""):
    todos = u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR") or u.acesso_geral
    nomes = None if todos else {c.nome for c in clientes_permitidos(u, s)}
    return [p for p in out["painel"] if not p.get("op_granel") and (nomes is None or p.get("cliente") in nomes) and (not cliente or p.get("cliente") == cliente)]


def etapa_de(a: dict, grupos: dict) -> str:
    """PESAGEM / FABRICAÇÃO / ENVASE pela operação ou pelo grupo do recurso."""
    t = f"{a.get('operacao') or ''} {grupos.get(a.get('recurso') or '', '')}".upper()
    if "PES" in t:
        return "PESAGEM"
    if "ENVAS" in t or "EMBAL" in t or "ROTUL" in t:
        return "ENVASE"
    if "FAB" in t or "MANIP" in t or "REAT" in t or "FUS" in t:
        return "FABRICAÇÃO"
    return "ENVASE" if str(a.get("posicao") or "") in ("10", "1") else "FABRICAÇÃO"


def _concluido(p):
    return servico.linha_concluida(p)


@router.get("/api/pcp/semana")
def semana(semana: str = "", cliente: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    hoje = dt.date.fromisoformat(out["hoje"])
    s0 = _seg(hoje)
    alvo = _seg(_d(semana) or hoje)
    pnl = _painel(u, s, out, cliente)
    grupos = {r["recurso"]: (r.get("grupo") or "") for r in e.get("recursos") or []}
    nomes_rec = {r["recurso"]: r.get("nome") or r["recurso"] for r in e.get("recursos") or []}
    ap_op = defaultdict(list)
    for a in e.get("apontamentos") or []:
        if etapa_de(a, grupos) == "ENVASE":
            ap_op[str(a["op"])].append(a)
    oper_op = defaultdict(list)
    for o in e.get("operacoes") or []:
        oper_op[str(o["op"])].append(o)
    paradas = e.get("paradas") or []

    def preco(p):
        q = p.get("quantidade") or 0
        return (p.get("valor") or 0) / q if q else 0.0

    def produzido_ate(p, fim: dt.date) -> float:
        lim = dt.datetime.combine(fim, dt.time.max)
        boa = sum(a.get("boa") or 0 for op in p.get("ops") or [] for a in ap_op.get(str(op), []) if (_dt(a["inicio"]) or dt.datetime.max) <= lim)
        if _concluido(p) and fim >= hoje:
            boa = max(boa, p.get("quantidade") or 0)
        return min(boa, p.get("quantidade") or 0)

    def linhas_env(p):
        recs = {o["recurso"] for op in p.get("ops") or [] for o in oper_op.get(str(op), []) if etapa_de(o, grupos) == "ENVASE"}
        recs |= {a["recurso"] for op in p.get("ops") or [] for a in ap_op.get(str(op), [])}
        return recs

    # histórico (o que saiu da semana)
    cids = {c.nome: c.id for c in clientes_permitidos(u, s)}
    nomes_u = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    ident = {(cids.get(p.get("cliente")), p["pa"], p["pedido_cliente"] or "", p.get("entrega_pdv"), p["ocorrencia"]): p for p in pnl}
    saidas = defaultdict(list)
    for h in s.scalars(select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.acao.in_(("REPROGRAMADO", "REMOVIDO")))
                       .order_by(db.ProgramacaoHistorico.quando)):
        if not h.data_anterior:
            continue
        w_ant = _seg(h.data_anterior)
        if h.data_nova and _seg(h.data_nova) == w_ant:
            continue
        p = ident.get((h.cliente_id, h.pa, h.pedido or "", h.entrega_pdv.isoformat() if h.entrega_pdv else None, h.ocorrencia))
        if p is None:
            continue
        saidas[w_ant].append(dict(p=p, acao=h.acao, de=h.data_anterior.isoformat(), para=h.data_nova.isoformat() if h.data_nova else None,
                                  motivo=h.motivo or "", observacao=h.observacao or "", quem=nomes_u.get(h.usuario_id, ""),
                                  quando=h.quando.isoformat(timespec="minutes") if h.quando else None))

    def resumo_semana(w: dt.date, detalhe: bool):
        fim = w + dt.timedelta(days=6)
        passou = fim < hoje
        corrente = w == s0
        prog = [p for p in pnl if _d(p.get("data_programada")) and _seg(_d(p["data_programada"])) == w]
        ent = [p for p in pnl if _d(p.get("entrega_pdv")) and _seg(_d(p["entrega_pdv"])) == w]
        r = dict(semana=w.isoformat(), passou=passou, corrente=corrente,
                 prog_n=len(prog), prog_valor=0.0, prog_un=0.0, prod_valor=0.0, prod_un=0.0, falta_valor=0.0, falta_un=0.0,
                 ent_n=len(ent), ent_valor=0.0, ent_un=0.0, ent_atrasa_n=0, ent_atrasa_valor=0.0, ent_atrasa_un=0.0,
                 ent_ok_valor=0.0, sairam_n=len(saidas.get(w, [])), sairam_valor=round(sum(x["p"].get("valor") or 0 for x in saidas.get(w, [])), 2))
        linhas = []
        for p in prog:
            q, pr = p.get("quantidade") or 0, preco(p)
            feito = produzido_ate(p, min(fim, hoje))
            venceu = passou or (corrente and p["data_programada"] < hoje.isoformat())     # semana atual: só o que já devia estar pronto
            falta = max(0.0, q - feito) if venceu else 0.0
            if venceu:
                r["venc_un"] = r.get("venc_un", 0.0) + q
            r["prog_valor"] += p.get("valor") or 0
            r["prog_un"] += q
            r["prod_un"] += feito
            r["prod_valor"] += feito * pr
            r["falta_un"] += falta
            r["falta_valor"] += falta * pr
            if detalhe:
                motivos = []
                if falta > 1e-9:
                    st = p.get("status_producao") or "sem OP no Beas"
                    if feito <= 0:
                        motivos.append(f"não começou o envase ({st})")
                    else:
                        motivos.append(f"envasou {int(feito):,} de {int(q):,}".replace(",", ".") + f" ({st})")
                    if not p.get("material_em_casa"):
                        motivos.append("material: " + (("PC atrasado" if p.get("material_pc_atrasado") else
                                                        f"completa em {_br(p.get('material_completo_em'))}" if p.get("material_completo_em") else "falta comprar")))
                    recs = linhas_env(p)
                    ini_w, fim_w = dt.datetime.combine(w, dt.time.min), dt.datetime.combine(min(fim, hoje), dt.time.max)
                    pm = defaultdict(float)
                    for pa_ in paradas:
                        if pa_["recurso"] in recs and (_dt(pa_["inicio"]) or dt.datetime.max) <= fim_w and (_dt(pa_.get("fim")) or fim_w) >= ini_w:
                            pm[pa_["motivo"]] += pa_.get("minutos") or 0
                    if pm:
                        m_, v_ = max(pm.items(), key=lambda x: x[1])
                        motivos.append(f"parada na linha: {m_} ({v_ / 60:.1f} h)")
                linhas.append(dict(ordem_pa=p["ordem_pa"], cliente=p.get("cliente") or "", pedido=(p.get("pedido_cliente") or "").split(" · ")[-1], pa=p["pa"],
                                   produto=p.get("descricao_pa") or p.get("produto"), data_programada=p.get("data_programada"), data_inicio=p.get("data_inicio"),
                                   entrega=p.get("entrega_pdv"), quantidade=q, produzido=round(feito, 2), falta=round(falta, 2), valor=round(p.get("valor") or 0, 2),
                                   valor_falta=round(falta * pr, 2), status=p.get("status_producao") or "", ops=p.get("ops") or [],
                                   linhas_producao=sorted(f"{x} {nomes_rec.get(x, '')}".strip() for x in linhas_env(p)),
                                   situacao=("CONCLUÍDO" if feito >= q - 1e-9 and feito > 0 else "PARCIAL" if feito > 0 and falta > 0
                                             else "NÃO PRODUZIDO" if venceu and falta > 0 else "A PRODUZIR"),
                                   motivo="; ".join(motivos)))
        ent_l = []
        for p in ent:
            q = p.get("quantidade") or 0
            conc = _concluido(p)
            atrasa = not conc and ((p.get("atraso") or 0) > 0 or (passou and True))
            r["ent_valor"] += p.get("valor") or 0
            r["ent_un"] += q
            if atrasa:
                r["ent_atrasa_n"] += 1
                r["ent_atrasa_valor"] += p.get("valor") or 0
                r["ent_atrasa_un"] += q
            else:
                r["ent_ok_valor"] += p.get("valor") or 0
            if detalhe:
                ent_l.append(dict(ordem_pa=p["ordem_pa"], cliente=p.get("cliente") or "", pedido=(p.get("pedido_cliente") or "").split(" · ")[-1], pa=p["pa"],
                                  produto=p.get("descricao_pa") or p.get("produto"), entrega=p.get("entrega_pdv"), previsao=p.get("previsao"),
                                  atraso=p.get("atraso") or 0, quantidade=q, valor=round(p.get("valor") or 0, 2), atrasa=atrasa, concluido=conc,
                                  situacao=p.get("situacao") or "", data_programada=p.get("data_programada"), o_que_falta=p.get("o_que_falta") or ""))
        for k in list(r):
            if isinstance(r[k], float):
                r[k] = round(r[k], 2)
        base_ad = r.pop("venc_un", 0.0)
        feito_venc = base_ad - r["falta_un"]
        r["aderencia"] = round(feito_venc / base_ad * 100, 1) if base_ad else None
        if not detalhe:
            return r
        por_cli = defaultdict(lambda: defaultdict(float))
        for l in linhas:
            c = por_cli[l["cliente"]]
            c["prog_valor"] += l["valor"]
            c["prog_un"] += l["quantidade"]
            c["prod_un"] += l["produzido"]
            c["prod_valor"] += l["valor"] - l["valor_falta"] if l["situacao"] != "A PRODUZIR" else 0
            c["falta_un"] += l["falta"]
            c["falta_valor"] += l["valor_falta"]
            c["prog_n"] += 1
        for l in ent_l:
            c = por_cli[l["cliente"]]
            c["ent_valor"] += l["valor"]
            c["ent_un"] += l["quantidade"]
            c["ent_n"] += 1
            if l["atrasa"]:
                c["atrasa_valor"] += l["valor"]
                c["atrasa_un"] += l["quantidade"]
                c["atrasa_n"] += 1
        clientes = [dict(cliente=k, **{a: round(b, 2) for a, b in v.items()}) for k, v in por_cli.items()]
        clientes.sort(key=lambda x: -(x.get("falta_valor", 0) + x.get("atrasa_valor", 0)))
        sai = [dict(cliente=x["p"].get("cliente") or "", pedido=(x["p"].get("pedido_cliente") or "").split(" · ")[-1], pa=x["p"]["pa"],
                    produto=x["p"].get("descricao_pa") or x["p"].get("produto"), valor=round(x["p"].get("valor") or 0, 2), quantidade=x["p"].get("quantidade"),
                    **{k: x[k] for k in ("acao", "de", "para", "motivo", "observacao", "quem", "quando")}) for x in saidas.get(w, [])]
        linhas.sort(key=lambda l: ({"NÃO PRODUZIDO": 0, "PARCIAL": 1, "A PRODUZIR": 2, "CONCLUÍDO": 3}[l["situacao"]], -l["valor_falta"]))
        ent_l.sort(key=lambda l: (not l["atrasa"], -(l["valor"] or 0)))
        return dict(r, linhas=linhas, entregas=ent_l, clientes=clientes, sairam=sai)

    serie = [resumo_semana(s0 + dt.timedelta(weeks=k), False) for k in range(-5, 5)]
    det = resumo_semana(alvo, True)
    clientes_l = sorted({p.get("cliente") for p in _painel(u, s, out) if p.get("cliente")})
    return dict(existe=True, hoje=out["hoje"], semana_atual=s0.isoformat(), semana=alvo.isoformat(), detalhe=det, serie=serie, clientes=clientes_l)


# ------------------------------------------------------------------ PROCESSO DA OP (ponta a ponta)
def _ops_info(e, out, grupos):
    """OP -> etapas (agregado dos apontamentos) e tempos de ponta a ponta."""
    nomes = e.get("itens_producao") or {}
    por_op = defaultdict(list)
    for a in e.get("apontamentos") or []:
        if a.get("op"):
            por_op[str(a["op"])].append(a)
    linha_op = {}
    for p in out["painel"]:
        for op in p.get("ops") or []:
            linha_op.setdefault(str(op), p)
    beas = {str(o["op"]): o for o in e.get("ops_beas") or []}
    res = {}
    for op, aps in por_op.items():
        aps = sorted(aps, key=lambda a: a["inicio"])
        et = {}
        for a in aps:
            k = etapa_de(a, grupos)
            x = et.setdefault(k, dict(etapa=k, recursos=set(), inicio=a["inicio"], fim=None, minutos=0.0, padrao=0.0, boa=0.0, refugo=0.0, n=0,
                                      operadores=set(), aberto=False, fechou=False, motivos_refugo=defaultdict(float)))
            x["recursos"].add(a.get("recurso") or "")
            x["inicio"] = min(x["inicio"], a["inicio"])
            fim_a = a.get("fim")
            if not fim_a:
                x["aberto"] = True
            else:
                x["fim"] = max(x["fim"] or fim_a, fim_a)
            x["minutos"] += a.get("minutos") or 0
            x["padrao"] += a.get("minutos_padrao") or 0
            x["boa"] += a.get("boa") or 0
            x["refugo"] += a.get("refugo") or 0
            if a.get("refugo"):
                x["motivos_refugo"][a.get("motivo_refugo") or "(sem motivo)"] += a["refugo"]
            x["n"] += 1
            if a.get("operador"):
                x["operadores"].add(a["operador"])
            x["fechou"] = x["fechou"] or bool(a.get("fechou"))
        lst = sorted(et.values(), key=lambda x: (ETAPAS.index(x["etapa"]) if x["etapa"] in ETAPAS else 9, x["inicio"]))
        ant_fim = None
        for x in lst:
            ini, fim = _dt(x["inicio"]), _dt(x["fim"])
            x["espera_antes_h"] = round((ini - ant_fim).total_seconds() / 3600, 1) if ant_fim and ini and ini > ant_fim else 0.0
            x["duracao_h"] = round((fim - ini).total_seconds() / 3600, 1) if fim and ini else None
            x["trabalhado_h"] = round(x["minutos"] / 60, 1)
            x["eficiencia"] = round(x["padrao"] / x["minutos"] * 100, 1) if x["minutos"] and x["padrao"] else None
            ant_fim = fim or ant_fim
        item = next((a.get("item") for a in aps if a.get("item")), "") or (beas.get(op) or {}).get("item", "")
        p = linha_op.get(op)
        ini0, fim0 = _dt(lst[0]["inicio"]), max((_dt(x["fim"]) for x in lst if x["fim"]), default=None)
        terminou = any(x["etapa"] == "ENVASE" and x["fechou"] and not x["aberto"] for x in lst)
        trab = sum(x["minutos"] for x in lst) / 60
        tot = (fim0 - ini0).total_seconds() / 3600 if fim0 and ini0 else None
        nm = (nomes.get(item) or {})
        res[op] = dict(op=op, item=item, produto=(p or {}).get("descricao_pa") or nm.get("nome") or item, cliente=(p or {}).get("cliente") or nm.get("cliente") or "",
                       pedido=((p or {}).get("pedido_cliente") or "").split(" · ")[-1], entrega=(p or {}).get("entrega_pdv"),
                       data_programada=(p or {}).get("data_programada"), status=(p or {}).get("status_producao") or ("concluída" if terminou else "em andamento"),
                       inicio=lst[0]["inicio"], fim=max((x["fim"] for x in lst if x["fim"]), default=None), terminou=terminou,
                       ponta_a_ponta_h=round(tot, 1) if tot is not None else None, trabalhado_h=round(trab, 1),
                       espera_h=round(sum(x["espera_antes_h"] for x in lst), 1), etapas=lst, boa=next((x["boa"] for x in lst if x["etapa"] == "ENVASE"), 0.0),
                       refugo=sum(x["refugo"] for x in lst))
    return res


def _json_etapa(x, nomes_rec):
    return dict({k: v for k, v in x.items() if k not in ("recursos", "operadores", "motivos_refugo")},
                recursos=[dict(recurso=r, nome=nomes_rec.get(r, r)) for r in sorted(x["recursos"]) if r], operadores=sorted(x["operadores"]),
                motivos_refugo=sorted(x["motivos_refugo"].items(), key=lambda m: -m[1]))


@router.get("/api/pcp/chao-fabrica/ops")
def ops_lista(dias: int = 90, etapa: str = "", cliente: str = "", busca: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    grupos = {r["recurso"]: (r.get("grupo") or "") for r in e.get("recursos") or []}
    nomes_rec = {r["recurso"]: r.get("nome") or r["recurso"] for r in e.get("recursos") or []}
    vis = None if (u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR") or u.acesso_geral) else {c.nome for c in clientes_permitidos(u, s)}
    desde = dt.datetime.combine(dt.date.fromisoformat(out["hoje"]) - dt.timedelta(days=max(1, dias)), dt.time.min)
    info = _ops_info(e, out, grupos)
    b = busca.strip().upper()
    lst = []
    for x in info.values():
        if (_dt(x["inicio"]) or dt.datetime.min) < desde:
            continue
        if vis is not None and x["cliente"] not in vis:
            continue
        if cliente and x["cliente"] != cliente:
            continue
        if etapa and not any(y["etapa"] == etapa for y in x["etapas"]):
            continue
        if b and b not in f"{x['op']} {x['item']} {x['produto']} {x['cliente']} {x['pedido']}".upper():
            continue
        lst.append(x)
    # média por produto (só OPs que terminaram)
    por_item = defaultdict(list)
    for x in lst:
        if x["terminou"] and x["ponta_a_ponta_h"] is not None:
            por_item[x["item"]].append(x)
    produtos = []
    for it, xs in por_item.items():
        med = lambda k: round(sum(x[k] or 0 for x in xs) / len(xs), 1)            # noqa: E731
        et_med = {}
        for k in ETAPAS:
            vs = [y["trabalhado_h"] for x in xs for y in x["etapas"] if y["etapa"] == k]
            ws = [y["espera_antes_h"] for x in xs for y in x["etapas"] if y["etapa"] == k]
            et_med[k] = dict(trabalhado_h=round(sum(vs) / len(vs), 1) if vs else None, espera_antes_h=round(sum(ws) / len(ws), 1) if ws else None)
        produtos.append(dict(item=it, produto=xs[0]["produto"], cliente=xs[0]["cliente"], ops=len(xs), ponta_a_ponta_h=med("ponta_a_ponta_h"),
                             trabalhado_h=med("trabalhado_h"), espera_h=med("espera_h"), etapas=et_med,
                             maior_h=max(x["ponta_a_ponta_h"] for x in xs), menor_h=min(x["ponta_a_ponta_h"] for x in xs)))
    produtos.sort(key=lambda x: -x["ponta_a_ponta_h"])
    media_item = {p["item"]: p["ponta_a_ponta_h"] for p in produtos}
    for x in lst:
        x["media_produto_h"] = media_item.get(x["item"])
    lst.sort(key=lambda x: x["inicio"], reverse=True)
    terminadas = [x for x in lst if x["terminou"] and x["ponta_a_ponta_h"] is not None]
    kpis = dict(ops=len(lst), terminadas=len(terminadas), em_andamento=len(lst) - len(terminadas),
                ponta_a_ponta_h=round(sum(x["ponta_a_ponta_h"] for x in terminadas) / len(terminadas), 1) if terminadas else None,
                trabalhado_h=round(sum(x["trabalhado_h"] for x in terminadas) / len(terminadas), 1) if terminadas else None,
                espera_h=round(sum(x["espera_h"] for x in terminadas) / len(terminadas), 1) if terminadas else None)
    kpis["pct_espera"] = round(kpis["espera_h"] / kpis["ponta_a_ponta_h"] * 100, 1) if kpis["ponta_a_ponta_h"] else None
    return dict(existe=True, hoje=out["hoje"], kpis=kpis, produtos=produtos,
                ops=[dict({k: v for k, v in x.items() if k != "etapas"}, etapas=[_json_etapa(y, nomes_rec) for y in x["etapas"]]) for x in lst],
                clientes=sorted({x["cliente"] for x in info.values() if x["cliente"] and (vis is None or x["cliente"] in vis)}))


@router.get("/api/pcp/chao-fabrica/processo")
def processo(op: str, u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    grupos = {r["recurso"]: (r.get("grupo") or "") for r in e.get("recursos") or []}
    nomes_rec = {r["recurso"]: r.get("nome") or r["recurso"] for r in e.get("recursos") or []}
    info = _ops_info(e, out, grupos)
    x = info.get(str(op).strip())
    if x is None:
        raise HTTPException(404, f"A OP {op} não tem apontamento na carga (ainda não começou ou não veio na aba APONTAMENTOS).")
    vis = None if (u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR") or u.acesso_geral) else {c.nome for c in clientes_permitidos(u, s)}
    if vis is not None and x["cliente"] and x["cliente"] not in vis:
        raise HTTPException(403, "Você não tem acesso a este cliente.")
    # paradas das linhas usadas, no período de cada etapa
    pars = []
    for y in x["etapas"]:
        ini, fim = _dt(y["inicio"]), _dt(y["fim"]) or _dt(out["hoje"] + "T23:59")
        for p in e.get("paradas") or []:
            if p["recurso"] in y["recursos"] and (_dt(p["inicio"]) or dt.datetime.max) <= fim and (_dt(p.get("fim")) or fim) >= ini:
                pars.append(dict(etapa=y["etapa"], recurso=p["recurso"], nome=nomes_rec.get(p["recurso"], p["recurso"]), inicio=p["inicio"], fim=p.get("fim"),
                                 minutos=p.get("minutos") or 0, motivo=p["motivo"], grupo=p.get("grupo") or ""))
    # outras OPs do mesmo produto (comparação)
    outras = sorted([o for o in info.values() if o["item"] == x["item"] and o["op"] != x["op"] and o["terminou"] and o["ponta_a_ponta_h"] is not None],
                    key=lambda o: o["inicio"], reverse=True)
    media = round(sum(o["ponta_a_ponta_h"] for o in outras) / len(outras), 1) if outras else None
    aps = sorted([dict(a, etapa=etapa_de(a, grupos), nome_recurso=nomes_rec.get(a.get("recurso") or "", "")) for a in e.get("apontamentos") or []
                  if str(a.get("op")) == x["op"]], key=lambda a: a["inicio"])
    return dict(existe=True, hoje=out["hoje"], op=dict({k: v for k, v in x.items() if k != "etapas"}, etapas=[_json_etapa(y, nomes_rec) for y in x["etapas"]]),
                paradas=sorted(pars, key=lambda p: p["inicio"]), apontamentos=aps, media_produto_h=media,
                outras=[dict(op=o["op"], inicio=o["inicio"], fim=o["fim"], ponta_a_ponta_h=o["ponta_a_ponta_h"], trabalhado_h=o["trabalhado_h"], espera_h=o["espera_h"])
                        for o in outras[:10]])
