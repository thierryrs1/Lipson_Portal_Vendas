"""ALERTAS E ANÁLISES que usam as abas novas da carga SAP.

* anexar_carga        — insumo a vencer por linha do painel e por insumo, trilha pedido → OP → nota fiscal.
* compras_excesso     — pedidos de compra em aberto muito acima da necessidade de toda a carteira (quanto sobra, R$).
* estoque_seguranca   — saldo final do insumo abaixo do estoque de segurança.
* otif                — entrega no prazo e na quantidade ao cliente (aba FATURADOS por linha do pedido).
* desempenho_fornecedor — recebimentos no prazo por fornecedor (aba RECEBIMENTOS) + PCs atrasados hoje.
* capacidade          — horas previstas por recurso e semana × horas disponíveis (abas OP_OPERACOES e RECURSOS).

Tudo é só leitura: nada é gravado no SAP.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict

LIMITE_EXCESSO_PADRAO = 20.0      # % acima da necessidade total que acende o alerta de compra em excesso


def _d(x):
    if not x:
        return None
    try:
        return dt.date.fromisoformat(str(x)[:10])
    except ValueError:
        return None


def _desc(d: str) -> str:
    return re.sub(r" \[estoque [^\]]*\]$", "", d or "")


# --------------------------------------------------------------------------- insumo a vencer + trilha
def anexar_carga(out: dict, e: dict):
    hoje = _d(out.get("hoje")) or dt.date.today()
    lotes = e.get("lotes_vencer") or []
    out["lotes_vencer"] = []
    por_ordem, por_conta = defaultdict(list), defaultdict(list)
    for lv in lotes:
        val = _d(lv["validade"])
        x = dict(lv, dias=(val - hoje).days if val else None,
                 situacao=("GRANEL" if lv.get("perde") is None else
                           "VAI PERDER" if (lv.get("perde") or 0) > 1e-9 else "USAR ESTE LOTE PRIMEIRO"))
        out["lotes_vencer"].append(x)
        por_conta[lv["conta"]].append(x)
        for o in lv.get("ordens", []):
            por_ordem[o].append(x)
    ums = {}
    for p in out["painel"]:
        for i in p.get("insumos", []):
            ums.setdefault(i["codigo"].split("@")[0], i.get("um") or "")
    for x in out["lotes_vencer"]:
        x.setdefault("um", ums.get(x.get("item"), ""))
    for p in out["painel"]:
        cods = {x["codigo"] for x in p.get("insumos", [])} | {x["codigo"].split("@")[0] for x in p.get("insumos", [])}
        p["insumos_vencer"] = [dict(item=x["item"], descricao=x["descricao"], lote=x["lote"], validade=x["validade"], dias=x["dias"],
                                    qtd=x["qtd"], perde=x["perde"], consumido=x["consumido"], situacao=x["situacao"], um=x.get("um") or "")
                               for x in por_ordem.get(p["ordem_pa"], []) if x["conta"] in cods or x["item"] in cods or x["situacao"] == "GRANEL"]
        p["alerta_vencimento"] = ("PERDA" if any(x["situacao"] == "VAI PERDER" for x in p["insumos_vencer"]) else
                                  "VENCE" if p["insumos_vencer"] else "")
        # programado para começar DEPOIS que um lote que esta linha usa vence → o lote não poderá ser usado
        ini = p.get("data_inicio") or p.get("data_programada")
        if ini and p.get("pcp") != "PRODUZIDO":
            venc = [x for x in p["insumos_vencer"] if x.get("validade") and x["validade"] < ini and x["situacao"] != "GRANEL"]
            if venc and not p.get("programacao_alerta"):
                v0 = min(venc, key=lambda x: x["validade"])
                p["programacao_alerta"] = (f"PROGRAMADO DEPOIS DO VENCIMENTO DO LOTE — lote {v0['lote']} ({v0['item']}) vence "
                                           f"{v0['validade'][8:10]}/{v0['validade'][5:7]}/{v0['validade'][:4]}, antes do início")
                p["pcp"] = "PROGRAMADO COM ALERTA"
    # 04/12/2026: lote que a linha vai usar (FEFO/FIFO) e que vence até N dias depois da entrega do PA — o produto sai
    # com insumo de validade curta. Não muda a conta; é um alerta para o planejador e o PCP.
    janela = int(e.get("janela_validade_entrega") or 30)
    ve = defaultdict(list)
    for v in e.get("validade_entrega") or []:
        ve[v["ordem"]].append(v)
    for p in out["painel"]:
        lst = []
        for v in ve.get(p["ordem_pa"], []):
            x = next((y for y in lst if y["item"] == v["item"] and y["lote"] == v["lote"]), None)
            if x is None:
                lst.append(dict(item=v["item"], descricao=v.get("descricao") or "", lote=v["lote"], validade=v["validade"],
                                qtd=v["qtd"], entrega=v["entrega"], um=ums.get(v["item"], "")))
            else:
                x["qtd"] += v["qtd"]
        p["lotes_validade_entrega"] = lst
        p["alerta_validade_entrega"] = (
            f"LOTE VENCE ATÉ {janela} DIAS DEPOIS DA ENTREGA — " + "; ".join(
                f"{x['item']} lote {x['lote']} vence {x['validade'][8:10]}/{x['validade'][5:7]}/{x['validade'][:4]}" for x in lst[:3])
            + (f" (+{len(lst) - 3})" if len(lst) > 3 else "")) if lst and p.get("pcp") != "PRODUZIDO" else ""
    for i in out["insumos"]:
        i["lotes_vencer"] = por_conta.get(i["codigo"], [])
    # trilha pedido -> OP -> nota fiscal
    info = e.get("linhas_info") or {}
    ops = defaultdict(list)
    for o in e.get("operacoes") or []:
        ops[o["op"]].append(o)
    fat = {f"{f['ped_lipson']}/{f['linha']}": f for f in e.get("faturados_linhas") or []}
    for p in out["painel"]:
        li = info.get(str(p["ordem_pa"])) or {}
        f = fat.get(f"{li.get('ped_lipson', '')}/{li.get('linha_ped', '')}")
        p["linha_ped"] = li.get("linha_ped", "")
        p["trilha"] = dict(pedido=li.get("ped_lipson", ""), linha=li.get("linha_ped", ""), entrega=li.get("data_entrega"),
                           ops=[dict(op=op, operacoes=ops.get(op, [])) for op in li.get("ops", [])],
                           notas=(f or {}).get("notas", []))


def filtrar(out: dict, ordens: set) -> list:
    return [x for x in out.get("lotes_vencer", []) if set(x.get("ordens", [])) & ordens]


# --------------------------------------------------------------------------- compras em excesso
def compras_excesso(out: dict, precos: dict, limite_pct: float = LIMITE_EXCESSO_PADRAO, so_lipson: bool = False,
                    sem_necessidade: list | None = None) -> list[dict]:
    """Para cada insumo: sobra = disponível + pedidos de compra em aberto − necessidade de TODA a carteira.
    Os pedidos que chegam por último são os que sobram (são os que dá para cancelar/adiar). Alerta (destaque) quando a
    sobra passa de limite_pct % da necessidade ou quando o estoque sozinho já cobre tudo (todos os pedidos sobram)."""
    pcs = defaultdict(list)
    for x in out["pedidos"]["todos"]:
        pcs[x["codigo"]].append(x)
    res = []
    for i in out["insumos"]:
        if i.get("ignorado") or not i.get("pedidos_abertos"):
            continue
        if so_lipson and (i.get("dono") or "") != "LIPSON":
            continue
        nec, disp, abertos = i["necessidade_total"], max(0.0, i["disponivel"]), i["pedidos_abertos"]
        sobra = min(abertos, disp + abertos - nec)
        if sobra < 1e-3:          # menos de 1 g / 0,001 UN: arredondamento, não é sobra
            continue
        pct = (sobra / nec * 100.0) if nec > 1e-9 else None
        restante, lst, valor = sobra, [], 0.0
        for p in sorted(pcs.get(i["codigo"], []), key=lambda p: (p["data"] or "", str(p["numero"])), reverse=True):
            if restante <= 1e-9:
                break
            exc = min(p["quantidade"], restante)
            restante -= exc
            pr = precos.get(f"{i['codigo']}|{p['numero']}")
            v = exc * pr if pr else None
            valor += v or 0.0
            lst.append(dict(numero=str(p["numero"]), fornecedor=p.get("fornecedor", ""), data=p["data"], quantidade=p["quantidade"],
                            excesso=round(exc, 4), preco=pr, valor=round(v, 2) if v is not None else None,
                            acao="cancelar" if exc >= p["quantidade"] - 1e-9 else "reduzir"))
        destaque = pct is None or pct > limite_pct or disp >= nec - 1e-9
        res.append(dict(codigo=i["codigo"], item=i["codigo"].split("@")[0], descricao=_desc(i["descricao"]), um=i["um"], dono=i.get("dono") or "",
                        necessidade=round(nec, 4), disponivel=round(disp, 4), pedidos=round(abertos, 4), sobra=round(sobra, 4),
                        pct=round(pct, 1) if pct is not None else None, valor=round(valor, 2), sem_preco=any(x["preco"] is None for x in lst),
                        destaque=destaque, estoque_cobre=disp >= nec - 1e-9, pcs=list(reversed(lst)),
                        motivo=("sem necessidade na carteira" if nec <= 1e-9 else
                                "o estoque sozinho já cobre toda a carteira" if disp >= nec - 1e-9 else
                                f"sobra {pct:.0f}% da necessidade (limite {limite_pct:.0f}%)" if pct > limite_pct else
                                f"sobra {pct:.0f}% (abaixo do limite de {limite_pct:.0f}%)")))
    # insumos com pedido de compra aberto e SEM nenhuma necessidade na carteira (o pedido inteiro sobra)
    grupos = defaultdict(list)
    for p in sem_necessidade or []:
        if not so_lipson or p.get("dono") == "LIPSON":
            grupos[p["conta"]].append(p)
    for conta, lst in grupos.items():
        tot = sum(p["quantidade"] for p in lst)
        pcs_ = [dict(numero=p["numero"], fornecedor=p.get("fornecedor", ""), data=p["data"], quantidade=p["quantidade"], excesso=p["quantidade"],
                     preco=p.get("preco"), valor=round(p["quantidade"] * p["preco"], 2) if p.get("preco") else None, acao="cancelar")
                for p in sorted(lst, key=lambda p: p["data"] or "")]
        p0 = lst[0]
        res.append(dict(codigo=conta, item=p0["item"], descricao=p0["descricao"], um=p0["um"], dono=p0.get("dono") or "", necessidade=0.0,
                        disponivel=p0.get("estoque", 0.0), pedidos=round(tot, 4), sobra=round(tot, 4), pct=None,
                        valor=round(sum(x["valor"] or 0 for x in pcs_), 2), sem_preco=any(x["preco"] is None for x in pcs_), destaque=True,
                        estoque_cobre=True, pcs=pcs_, motivo="nenhum pedido de venda da carteira usa este insumo (item descontinuado ou fora da estrutura?)"))
    res.sort(key=lambda x: (not x["destaque"], -(x["valor"] or 0), -(x["pct"] or 1e9)))
    return res


# --------------------------------------------------------------------------- estoque de segurança
def estoque_seguranca(out: dict, sap: dict, manual: dict) -> dict:
    """codigo (conta) -> dict(es, origem, saldo_final, abaixo). Vale para estoque da Lipson. manual = {item: quantidade}."""
    res = {}
    for i in out["insumos"]:
        if i.get("ignorado") or (i.get("dono") or "LIPSON") != "LIPSON":
            continue
        item = i["codigo"].split("@")[0]
        if item in manual:
            es, orig = manual[item], "PORTAL"
        elif item in sap:
            es, orig = sap[item], "SAP"
        else:
            continue
        sf = i.get("saldo_final", 0.0)
        res[i["codigo"]] = dict(es=es, origem=orig, saldo_final=sf, abaixo=es > 0 and sf < es - 1e-9, falta_es=round(max(0.0, es - sf), 4))
    return res


# --------------------------------------------------------------------------- OTIF (entrega no prazo ao cliente)
def otif(linhas_fat: list[dict], tolerancia_dias: int = 0, tolerancia_qtd: float = 0.0) -> dict:
    """Por linha do pedido: NO PRAZO = última nota até a data pedida (+ tolerância); COMPLETA = quantidade faturada ≥
    quantidade pedida (− tolerância %). OTIF = no prazo E completa. Agrupado pelo mês da data pedida e por cliente."""
    out_l = []
    for f in linhas_fat:
        if not f.get("entrega") or not f.get("notas"):
            continue
        notas = [n for n in f["notas"] if n["qtd"] > 0]
        if not notas:
            continue
        ult = max(n["data"] for n in notas)
        fatq = sum(n["qtd"] for n in f["notas"])
        ped = f.get("qtd_pedida") or fatq
        dias = (_d(ult) - _d(f["entrega"])).days
        no_prazo = dias <= tolerancia_dias
        completa = fatq >= ped * (1 - tolerancia_qtd / 100.0) - 1e-9
        out_l.append(dict(ped_lipson=f["ped_lipson"], linha=f["linha"], pa=f.get("pa", ""), cliente=f.get("cliente", ""), entrega=f["entrega"],
                          ultima_nota=ult, dias_atraso=max(0, dias), qtd_pedida=ped, qtd_faturada=fatq, no_prazo=no_prazo, completa=completa,
                          otif=no_prazo and completa, valor=round(sum(n["valor"] for n in f["notas"]), 2)))

    def agrega(chave):
        g = defaultdict(lambda: dict(linhas=0, no_prazo=0, completa=0, otif=0, valor=0.0, valor_otif=0.0))
        for l in out_l:
            x = g[chave(l)]
            x["linhas"] += 1
            x["no_prazo"] += l["no_prazo"]
            x["completa"] += l["completa"]
            x["otif"] += l["otif"]
            x["valor"] += l["valor"]
            x["valor_otif"] += l["valor"] if l["otif"] else 0.0
        return [dict(chave=k, **v, pct_otif=v["otif"] / v["linhas"] if v["linhas"] else None) for k, v in sorted(g.items())]
    tot = len(out_l)
    return dict(linhas=sorted(out_l, key=lambda l: l["entrega"], reverse=True), por_mes=agrega(lambda l: l["entrega"][:7]),
                por_cliente=agrega(lambda l: l["cliente"]), total=tot,
                pct_otif=sum(l["otif"] for l in out_l) / tot if tot else None,
                pct_no_prazo=sum(l["no_prazo"] for l in out_l) / tot if tot else None,
                pct_completa=sum(l["completa"] for l in out_l) / tot if tot else None)


# --------------------------------------------------------------------------- fornecedor
def desempenho_fornecedor(recebimentos: list[dict], pcs_todos: list[dict], hoje: str, tolerancia_dias: int = 0) -> list[dict]:
    g = defaultdict(lambda: dict(recebimentos=0, no_prazo=0, dias_atraso=0, pcs_abertos=0, pcs_atrasados=0, ultimo=None))
    for r in recebimentos:
        if not r.get("prevista"):
            continue
        x = g[r["fornecedor"] or r.get("cod_fornecedor") or "(sem fornecedor)"]
        d = (_d(r["recebida"]) - _d(r["prevista"])).days
        x["recebimentos"] += 1
        x["no_prazo"] += d <= tolerancia_dias
        x["dias_atraso"] += max(0, d)
        x["ultimo"] = max(x["ultimo"] or "", r["recebida"])
    for p in pcs_todos:
        x = g[p.get("fornecedor") or "(sem fornecedor)"]
        x["pcs_abertos"] += 1
        x["pcs_atrasados"] += bool(p.get("data") and p["data"] < hoje)
    out = []
    for k, v in g.items():
        n = v["recebimentos"]
        out.append(dict(fornecedor=k, **v, pct_no_prazo=v["no_prazo"] / n if n else None,
                        atraso_medio=round(v["dias_atraso"] / (n - v["no_prazo"]), 1) if n - v["no_prazo"] else 0.0))
    out.sort(key=lambda x: (x["pct_no_prazo"] if x["pct_no_prazo"] is not None else 2, -x["pcs_atrasados"]))
    return out


# --------------------------------------------------------------------------- capacidade
def _semana(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def capacidade(operacoes: list[dict], recursos: list[dict], painel: list[dict], hoje: str, semanas: int = 12) -> dict:
    """Carga (horas previstas − apontadas) por recurso e semana. Se a linha do painel está PROGRAMADA, as operações
    da OP vão para a semana da data programada (o envase na semana, a fabricação/pesagem na semana anterior se
    começavam antes); senão, ficam na data de início da operação no Beas."""
    h0 = _semana(_d(hoje) or dt.date.today())
    lim = [h0 + dt.timedelta(weeks=k) for k in range(semanas)]
    prog = {p["ordem_pa"]: p for p in painel}
    rec = {r["recurso"]: r for r in recursos}
    carga = defaultdict(lambda: defaultdict(float))
    detalhe = defaultdict(list)
    for o in operacoes:
        horas = max(0.0, (o.get("horas_previstas") or 0) - (o.get("horas_apontadas") or 0))
        if horas <= 0:
            continue
        ini = _d(o.get("inicio")) or _d(o.get("fim"))
        p = prog.get(o.get("ordem"))
        if p and p.get("data_programada"):
            dp = _d(p["data_programada"])
            fim = _d(o.get("fim")) or ini
            if ini and fim:
                ini = dp - (fim - ini) if o.get("operacao", "").upper().startswith("ENVASE") else dp - dt.timedelta(days=max(1, (fim - ini).days + 1))
            else:
                ini = dp
        if ini is None:
            continue
        sem = max(_semana(ini), h0)            # o que estava para trás e não foi apontado entra na semana atual
        if sem > lim[-1]:
            continue
        r = o.get("recurso") or "(sem recurso)"
        carga[r][sem] += horas
        detalhe[(r, sem)].append(dict(op=o["op"], operacao=o.get("operacao", ""), horas=round(horas, 2), ordem=o.get("ordem"),
                                      cliente=(p or {}).get("cliente", ""), pa=(p or {}).get("pa", ""), programada=bool(p and p.get("data_programada")),
                                      atrasada=_semana(_d(o.get("inicio")) or h0) < h0))
    out = []
    for r in sorted(set(rec) | set(carga)):
        info = rec.get(r, dict(recurso=r, nome="(recurso sem cadastro)", horas_dia=8.0, dias_semana=5.0, grupo=""))
        cap = info["horas_dia"] * info["dias_semana"]
        out.append(dict(recurso=r, nome=info["nome"], grupo=info.get("grupo", ""), capacidade_semana=cap,
                        semanas=[dict(semana=s.isoformat(), horas=round(carga[r].get(s, 0.0), 2), capacidade=cap,
                                      pct=(carga[r].get(s, 0.0) / cap) if cap else None, ops=detalhe.get((r, s), [])) for s in lim]))
    return dict(semanas=[s.isoformat() for s in lim], recursos=out, tem_dados=bool(operacoes))
