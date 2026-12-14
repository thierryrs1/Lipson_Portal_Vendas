"""Tela LIPSON — carteira de insumos do estoque da Lipson (todos os clientes juntos) para o comprador e os analistas.

* /api/lipson/analise  — visão geral, mês a mês (meses fechados/abertos, quantidade e R$), o que fazer (comprar,
                          antecipar, cobrar, reduzir/cancelar), onde sobra (e os pedidos que consomem o insumo).
* /api/lipson/extrato/{codigo} — origem da demanda: todas as linhas (de todos os clientes) que consomem o insumo, na
                          ordem da fila, com os pedidos de compra entrando e o saldo andando.
Os dados por insumo (necessidade, estoque, R$ travado, pedidos, fornecedores...) continuam em /api/insumos-lipson.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import alertas, db, servico
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_alertas import carga_global, config_alertas, _es_manual

router = APIRouter()
VE_LIPSON = ("ADMIN", "PCP", "GESTOR", "COMPRADOR", "PLANEJADOR", "COMERCIAL")
ORDEM_ST = {"FECHADO": 0, "FECHA COM PEDIDO DE COMPRA": 1, "PEDIDO DE COMPRA ATRASADO": 2, "ANTECIPAR": 3, "FALTA COMPRAR": 4}
_MES = "jan fev mar abr mai jun jul ago set out nov dez".split()


def _q(v) -> str:
    """Quantidade nos textos com a mesma regra das telas: inteiro a partir de 100; 1 casa de 10 a 100; 2 casas abaixo de 10."""
    from .rotas_alertas import _n
    return _n(v)


def _desc(d):
    return re.sub(r" \[estoque [^\]]*\]$", "", d or "")


def _rot(m):
    return f"{_MES[int(m[5:7]) - 1]}/{m[2:4]}" if m and m[:4].isdigit() else m


def _br(d):
    d = str(d or "")
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 and d[4] == "-" else (d or "—")


def _rs(q, pr):
    return round(q * pr, 2) if pr else None


def _pode(u):
    if u.perfil not in VE_LIPSON:
        raise HTTPException(403, "Tela da Lipson: Comprador, Planejador, Comercial (só leitura), PCP, Gestor e Administrador.")


def _precos(e: dict, contas=()) -> dict:
    """conta -> preço médio dos pedidos de compra em aberto (R$ por unidade de estoque); sem pedido em aberto, o preço do
    último recebimento do item (aba RECEBIMENTOS, coluna PrecoUnitario)."""
    acc = defaultdict(list)
    for k, v in (e.get("precos_pc") or {}).items():
        acc[k.split("|")[0]].append(v)
    res = {k: sum(v) / len(v) for k, v in acc.items()}
    ult = {}
    for r in sorted(e.get("recebimentos") or [], key=lambda r: r.get("recebida") or ""):
        if r.get("preco"):
            ult[r["item"]] = r["preco"]
    for c in contas:
        if c not in res and c.split("@")[0] in ult:
            res[c] = ult[c.split("@")[0]]
    return res


def _estados(out):
    """Situação de cada (linha, conta): FECHADO (o estoque de hoje cobre o consumo acumulado na ordem da fila),
    FECHA COM PEDIDO DE COMPRA, ANTECIPAR, PEDIDO DE COMPRA ATRASADO ou FALTA COMPRAR. Devolve (est, linhas vivas)."""
    # situação de cada linha × insumo: "em casa" = o ESTOQUE de hoje cobre o consumo acumulado até ela (na ordem da data
    # de necessidade/fila); senão depende de pedido de compra (chega a tempo / antecipar) ou falta comprar.
    disp_all = {i["codigo"]: max(0.0, i["disponivel"]) for i in out["insumos"]}
    entradas = defaultdict(list)
    vivos = [p for p in out["painel"] if p["situacao"] not in ("PRODUZIDO", "PRODUZINDO", "REPROVADO")]
    for p in vivos:
        for x in p.get("insumos", []):
            nec = max(0.0, (x.get("saldo_antes") or 0) - (x.get("saldo_apos") or 0))
            if nec > 1e-9:
                oa = x.get("posicao") or p.get("ordem_atendimento")          # fila DESTE insumo (regra R1)
                entradas[x["codigo"]].append((p.get("insumos_ate") or "9999", oa if isinstance(oa, int) else 10**6, p["ordem_pa"], nec, x))
    atrasado_ate = defaultdict(float)             # conta -> quantidade em pedidos de compra atrasados
    for x in out["pedidos"]["atrasados"]:
        atrasado_ate[x["codigo"]] += max(0.0, x["quantidade"] or 0)
    est = {}
    for c, lst in entradas.items():
        acum = 0.0
        for ate_, _oa, o, nec, x in sorted(lst, key=lambda z: (z[1], z[0])):
            acum += nec
            if (x.get("comprar") or 0) > 1e-9:
                st = "FALTA COMPRAR"
            elif acum <= disp_all.get(c, 0.0) + 1e-9:
                st = "FECHADO"
            elif c in atrasado_ate and atrasado_ate[c] >= acum - disp_all.get(c, 0.0) - 1e-9 and atrasado_ate[c] > 1e-9:
                st = "PEDIDO DE COMPRA ATRASADO"       # só fecha se chegar o pedido de compra que já devia ter chegado
            elif x.get("chega_em") and ate_ != "9999" and x["chega_em"] != "sem previsão" and x["chega_em"] > ate_:
                st = "ANTECIPAR"
            else:
                st = "FECHA COM PEDIDO DE COMPRA"
            est[(o, c)] = st
    return est, vivos


def _acoes(out, e, s, ins, preco, so_lipson=True):
    """O que fazer com os insumos de `ins` (conta -> insumo): comprar, antecipar, cobrar, reduzir/cancelar, estoque de segurança."""
    hoje = out["hoje"]
    mes_hoje = hoje[:7]
    cfg = config_alertas(s)
    acoes = []
    for c, i in ins.items():
        item, desc, um = c.split("@")[0], _desc(i["descricao"]), i["um"]
        for p in (i.get("plano") or {}).get("passos", []):
            for a in p["antecipar"]:
                acoes.append(dict(codigo=c, ate=p["ate"], chegada=a.get("chegada"), tipo="ANTECIPAR", data=p["ate"], item=item, descricao=desc, um=um, quantidade=a["antecipar"], mes=p["mes"],
                                  texto=f"Antecipar {_q(a['antecipar'])} {um} do PC {a['numero']} (chega {_br(a['chegada'])}) para até {_br(p['ate'])}",
                                  pc=a["numero"], valor=_rs(a["antecipar"], preco.get(c))))
            for a in p["cobrar"]:
                acoes.append(dict(codigo=c, ate=p["ate"], tipo="COBRAR", data=a["data"], item=item, descricao=desc, um=um, quantidade=a["quantidade"], mes=p["mes"],
                                  texto=(f"Confirmar o recebimento do PC {a['numero']} ({_q(a['quantidade'])} {um}, deve chegar hoje — se não chegar, cobrar o fornecedor)"
                                         if a["data"] == hoje else
                                         f"Cobrar o fornecedor do PC {a['numero']} ({_q(a['quantidade'])} {um}, devia chegar {_br(a['data'])})"),
                                  pc=a["numero"], valor=_rs(a["quantidade"], preco.get(c))))
            if p["comprar"]:
                q = p["comprar"]["quantidade"]
                acoes.append(dict(codigo=c, ate=p["ate"], pedir_ate=p["comprar"].get("pedir_ate"), tipo="COMPRAR", data=p["comprar"].get("pedir_ate") or p["ate"], item=item, descricao=desc, um=um, quantidade=q, mes=p["mes"],
                                  mes_compra=("ATRASADO" if p.get("vencido") else p["mes"]),
                                  urgente=bool(p["comprar"].get("urgente")),
                                  texto=(f"Comprar {_q(q)} {um} para {('a necessidade já vencida' if 'vencid' in str(p['rotulo']).lower() else str(p['rotulo']).lower())} — pedir até {_br(p['comprar'].get('pedir_ate'))}"
                                         + (" (URGENTE: não chega a tempo)" if p["comprar"].get("urgente") else "")),
                                  pc="", valor=_rs(q, preco.get(c))))
    for x in out["pedidos"]["atrasados"]:
        if x["codigo"] in ins and x["quantidade"] > 0 and not any(a["tipo"] == "COBRAR" and a["pc"] == str(x["numero"]) and a["item"] == x["codigo"].split("@")[0] for a in acoes):
            acoes.append(dict(codigo=x["codigo"], tipo="COBRAR", data=x["data"], item=x["codigo"].split("@")[0], descricao=_desc(x["descricao"]), um=ins[x["codigo"]]["um"],
                              quantidade=x["quantidade"], mes=mes_hoje, pc=str(x["numero"]), valor=_rs(x["quantidade"], preco.get(x["codigo"])),
                              texto=f"PC {x['numero']} atrasado {x.get('dias_atraso', '')} dia(s): cobrar nova data do fornecedor"))
    exc = alertas.compras_excesso(out, e.get("precos_pc") or {}, cfg["limite_excesso_pct"], so_lipson=so_lipson, sem_necessidade=e.get("pcs_sem_necessidade"))
    for x in exc:
        if not x["destaque"] or (not so_lipson and x.get("codigo") not in ins):
            continue
        for p in x["pcs"]:
            acoes.append(dict(codigo=x.get("codigo"), tipo="REDUZIR" if p["acao"] == "reduzir" else "CANCELAR", data=p["data"], item=x["item"], descricao=x["descricao"], um=x["um"],
                              quantidade=p["excesso"], mes=(p["data"] or hoje)[:7], pc=p["numero"], valor=p["valor"],
                              texto=(f"{'Reduzir' if p['acao'] == 'reduzir' else 'Cancelar/adiar'} o PC {p['numero']} em {_q(p['excesso'])} {x['um']} — {x['motivo']}")))
    es = alertas.estoque_seguranca(out, e.get("estoque_minimo") or {}, _es_manual(s))
    for c, x in es.items():
        if x["abaixo"] and c in ins:
            acoes.append(dict(codigo=c, tipo="ESTOQUE DE SEGURANÇA", data=None, item=c.split("@")[0], descricao=_desc(ins[c]["descricao"]), um=ins[c]["um"],
                              quantidade=x["falta_es"], mes="", pc="", valor=_rs(x["falta_es"], preco.get(c)),
                              texto=f"Saldo final {_q(x['saldo_final'])} abaixo do estoque de segurança {_q(x['es'])} — repor {_q(x['falta_es'])}"))
    ordem_t = dict(COBRAR=0, COMPRAR=1, ANTECIPAR=2, CANCELAR=3, REDUZIR=4)
    acoes.sort(key=lambda a: (a["data"] or "9999", ordem_t.get(a["tipo"], 9)))
    return acoes, exc, cfg


@router.get("/api/lipson/analise")
def analise(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    hoje = out["hoje"]
    mes_hoje = hoje[:7]
    ins = {i["codigo"]: i for i in out["insumos"] if (i.get("dono") or "") == "LIPSON" and not i.get("ignorado")}
    preco = _precos(e, ins.keys())
    # ---------------------------------------------------------------- por linha × insumo Lipson
    por_ins_mes = defaultdict(lambda: defaultdict(lambda: dict(nec=0.0, comprar=0.0, linhas=0, st="FECHADO")))
    linhas_mes = defaultdict(lambda: dict(valor=0.0, valor_travado=0.0, linhas=0, travadas=0))
    consumo = defaultdict(list)                   # conta -> linhas que consomem
    est, vivos = _estados(out)
    for p in vivos:
        ate = p.get("insumos_ate")
        mes = "sem data" if not ate else max(ate[:7], mes_hoje)
        pior = None
        faltas = []
        for x in p.get("insumos", []):
            st_ = est.get((p["ordem_pa"], x["codigo"]))
            if st_ and st_ != "FECHADO":
                faltas.append(dict(codigo=x["codigo"], item=x["codigo"].split("@")[0], descricao=_desc(x["descricao"]),
                                   falta=x["falta"], comprar=x["comprar"], lipson=x["codigo"] in ins,
                                   estado=("falta comprar" if st_ == "FALTA COMPRAR" else
                                           "pedido de compra chega depois da data (antecipar)" if st_ == "ANTECIPAR" else
                                           "depende de pedido de compra ATRASADO (cobrar)" if st_ == "PEDIDO DE COMPRA ATRASADO" else "aguarda pedido de compra (chega a tempo)")))
        for x in p.get("insumos", []):
            c = x["codigo"]
            if c not in ins:
                continue
            nec = max(0.0, (x.get("saldo_antes") or 0) - (x.get("saldo_apos") or 0))
            if nec <= 1e-9:
                continue
            st = est.get((p["ordem_pa"], c), "FECHADO")
            b = por_ins_mes[c][mes]
            b["nec"] += nec
            b["comprar"] += x.get("comprar") or 0
            b["linhas"] += 1
            if ORDEM_ST[st] > ORDEM_ST[b["st"]]:
                b["st"] = st
            pior = st if pior is None or ORDEM_ST[st] > ORDEM_ST[pior] else pior
            consumo[c].append(dict(ordem_pa=p["ordem_pa"], cliente=p.get("cliente") or "", pedido=p["pedido_cliente"], pa=p["pa"],
                                   produto=re.sub(r"^\[[^\]]*\] ", "", p["produto"] or ""), entrega=p.get("entrega_considerada"), precisa_ate=ate,
                                   quantidade=nec, valor=p.get("valor") or 0.0, situacao_insumo=st, pcp=p.get("pcp") or "",
                                   material_em_casa=bool(p.get("material_em_casa")), data_programada=p.get("data_programada"),
                                   outras_faltas=[f for f in faltas if f["codigo"] != c]))
        if pior is not None:
            lm = linhas_mes[mes]
            lm["valor"] += p.get("valor") or 0.0
            lm["linhas"] += 1
            if pior in ("FALTA COMPRAR", "ANTECIPAR", "PEDIDO DE COMPRA ATRASADO"):
                lm["valor_travado"] += p.get("valor") or 0.0
                lm["travadas"] += 1
    # pedidos de compra por conta e mês de chegada (atrasado = mês atual)
    pcs = defaultdict(lambda: defaultdict(float))
    for x in out["pedidos"]["todos"]:
        if x["codigo"] in ins and x["quantidade"]:
            pcs[x["codigo"]][max((x["data"] or hoje)[:7], mes_hoje)] += x["quantidade"]
    meses = sorted({m for v in por_ins_mes.values() for m in v if m != "sem data"} | {m for v in pcs.values() for m in v})
    if any("sem data" in v for v in por_ins_mes.values()):
        meses.append("sem data")
    # ---------------------------------------------------------------- tabela insumo × mês
    tabela = []
    for c, i in ins.items():
        saldo = max(0.0, i["disponivel"])
        cel = {}
        for m in meses:
            b = por_ins_mes[c].get(m)
            ent = pcs[c].get(m, 0.0)
            ini = saldo
            nec = b["nec"] if b else 0.0
            saldo = saldo + ent - nec
            if b is None and not ent:
                continue
            cel[m] = dict(inicio=round(ini, 4), entra=round(ent, 4), necessidade=round(nec, 4), saldo=round(saldo, 4),
                          comprar=round(b["comprar"], 4) if b else 0.0, linhas=b["linhas"] if b else 0,
                          status=(b["st"] if b else "SÓ ENTRADA"))
        tabela.append(dict(codigo=c, item=c.split("@")[0], descricao=_desc(i["descricao"]), um=i["um"], disponivel=i["disponivel"],
                           saldo_final=i["saldo_final"], comprar=i["comprar_total"], situacao=i["situacao"], preco=preco.get(c),
                           clientes=sorted({x["cliente"] for x in consumo[c] if x["cliente"]}), meses=cel))
    tabela.sort(key=lambda t: (-max([ORDEM_ST.get(v["status"], -1) for v in t["meses"].values()] or [-1]), t["item"]))
    # ---------------------------------------------------------------- resumo por mês
    resumo = []
    for m in meses:
        cont = defaultdict(int)
        comprar_q, comprar_rs = 0, 0.0
        for t in tabela:
            v = t["meses"].get(m)
            if not v or v["status"] == "SÓ ENTRADA":
                continue
            cont[v["status"]] += 1
            if v["comprar"] > 1e-9:
                comprar_q += 1
                comprar_rs += v["comprar"] * (t["preco"] or 0.0)
        lm = linhas_mes.get(m, dict(valor=0.0, valor_travado=0.0, linhas=0, travadas=0))
        st = max(cont, key=lambda k: ORDEM_ST[k]) if cont else "FECHADO"
        resumo.append(dict(mes=m, rotulo=_rot(m), insumos=sum(cont.values()), por_status=dict(cont), status=st, fechado=st in ("FECHADO", "FECHA COM PEDIDO DE COMPRA"),
                           valor_carteira=round(lm["valor"], 2), valor_travado=round(lm["valor_travado"], 2), linhas=lm["linhas"], linhas_travadas=lm["travadas"],
                           insumos_comprar=comprar_q, valor_comprar=round(comprar_rs, 2), vencido=m == mes_hoje))
    # ---------------------------------------------------------------- o que fazer
    acoes, exc, cfg = _acoes(out, e, s, ins, preco, so_lipson=True)
    # ---------------------------------------------------------------- onde sobra
    sobras = []
    exc_por = {x["codigo"]: x for x in exc}
    for c, i in ins.items():
        if i["saldo_final"] <= 1e-9:
            continue
        sobra_estoque = max(0.0, i["disponivel"] - i["necessidade_total"])
        sobras.append(dict(codigo=c, item=c.split("@")[0], descricao=_desc(i["descricao"]), um=i["um"], disponivel=i["disponivel"],
                           necessidade=i["necessidade_total"], pedidos=i["pedidos_abertos"], sobra=i["saldo_final"], sobra_so_estoque=round(sobra_estoque, 4),
                           valor_sobra=_rs(i["saldo_final"], preco.get(c)), pc_a_mais=bool(exc_por.get(c)),
                           linhas=sorted(consumo[c], key=lambda l: l["precisa_ate"] or "9999")))
    for c, x in exc_por.items():                       # insumo com pedido de compra e sem nenhuma necessidade
        if c not in ins and x["necessidade"] == 0 and (x["dono"] == "LIPSON"):
            sobras.append(dict(codigo=c, item=x["item"], descricao=x["descricao"], um=x["um"], disponivel=x["disponivel"], necessidade=0.0,
                               pedidos=x["pedidos"], sobra=x["sobra"] + x["disponivel"], sobra_so_estoque=x["disponivel"], valor_sobra=x["valor"],
                               pc_a_mais=True, linhas=[]))
    sobras.sort(key=lambda x: (-(x["valor_sobra"] or 0), -x["sobra"]))
    kpis = dict(insumos=len(ins), completos=sum(1 for i in ins.values() if i["situacao"] == "OK"),
                comprar=sum(1 for i in ins.values() if i["comprar_total"] > 1e-9),
                antecipar=sum(1 for i in ins.values() if "ANTECIPAR" in (i["situacao"] or "")),
                pcs_atrasados=sum(1 for x in out["pedidos"]["atrasados"] if x["codigo"] in ins and x["quantidade"] > 0),
                valor_comprar=round(sum(a["valor"] or 0 for a in acoes if a["tipo"] == "COMPRAR"), 2),
                comprar_sem_preco=sum(1 for a in acoes if a["tipo"] == "COMPRAR" and a["valor"] is None),
                valor_a_mais=round(sum(x["valor"] for x in exc if x["destaque"]), 2),
                meses_fechados=sum(1 for r in resumo if r["fechado"] and r["mes"] != "sem data"),
                meses_abertos=sum(1 for r in resumo if not r["fechado"] and r["mes"] != "sem data"),
                sobras=len(sobras))
    # ---------------------------------------------------------------- clientes que usam o estoque da Lipson
    pc_ = {}
    for c, lst in consumo.items():
        for l in lst:
            k = l["cliente"] or "—"
            r = pc_.setdefault(k, dict(cliente=k, _lin={}, _trav=set(), insumos={}))
            r["_lin"][l["ordem_pa"]] = l["valor"]
            if l["situacao_insumo"] != "FECHADO":
                r["_trav"].add(l["ordem_pa"])
            it = r["insumos"].setdefault(c, dict(codigo=c, item=c.split("@")[0], descricao=_desc(ins[c]["descricao"]), um=ins[c]["um"],
                                                 quantidade=0.0, linhas=0, status="FECHADO", valor_travado=0.0, meses=set(), pedidos=[]))
            it["quantidade"] += l["quantidade"]
            it["linhas"] += 1
            it["meses"].add((l["precisa_ate"] or "")[:7])
            it["pedidos"].append(dict(pedido=l["pedido"], pa=l["pa"], produto=l["produto"], precisa_ate=l["precisa_ate"], quantidade=l["quantidade"],
                                      valor=l["valor"], situacao=l["situacao_insumo"]))
            if ORDEM_ST.get(l["situacao_insumo"], 0) > ORDEM_ST.get(it["status"], 0):
                it["status"] = l["situacao_insumo"]
            if l["situacao_insumo"] != "FECHADO":
                it["valor_travado"] += l["valor"]
    por_cliente = []
    for r in pc_.values():
        insl = sorted(r["insumos"].values(), key=lambda x: (-ORDEM_ST.get(x["status"], 0), -x["valor_travado"], x["item"]))
        for x in insl:
            x["meses"] = sorted(m for m in x["meses"] if m)
            x["quantidade"] = round(x["quantidade"], 4)
        por_cliente.append(dict(cliente=r["cliente"], linhas=len(r["_lin"]), valor=round(sum(r["_lin"].values()), 2),
                                linhas_travadas=len(r["_trav"]), valor_travado=round(sum(r["_lin"][o] for o in r["_trav"]), 2),
                                insumos_lipson=len(insl), insumos_com_falta=sum(1 for x in insl if x["status"] != "FECHADO"), insumos=insl))
    por_cliente.sort(key=lambda r: (-r["valor_travado"], -r["valor"]))
    r_ = dict(existe=True, hoje=hoje, meses=meses, resumo=resumo, tabela=tabela, acoes=acoes, sobras=sobras, kpis=kpis,
              por_cliente=por_cliente, limite_excesso=cfg["limite_excesso_pct"])
    from .auth import VEEM_TODOS
    if u.perfil not in VEEM_TODOS and not u.acesso_geral:
        nomes = {c.nome for c in clientes_permitidos(u, s)}
        r_["por_cliente"] = [x if x["cliente"] in nomes else dict(cliente=x["cliente"], outro_cliente=True, linhas=0, valor=0, linhas_travadas=0,
                                                                   valor_travado=0, insumos_lipson=x["insumos_lipson"], insumos_com_falta=0, insumos=[])
                             for x in por_cliente]
        r_ = anonimiza_outros(r_, nomes)
    return r_


SENSIVEIS = ("pa", "produto", "descricao_pa", "pedido", "pedido_cliente", "valor", "valor_travado", "ped_lipson", "precisa_ate", "entrega", "quantidade_pa")


def anonimiza_outros(o, nomes: set):
    """Planejador / consulta: em qualquer item que traga a linha de OUTRO cliente, fica só o nome do cliente (sem PA, produto,
    pedido, data e valor) — a regra da casa: outros clientes aparecem só pelo nome."""
    if isinstance(o, list):
        return [anonimiza_outros(x, nomes) for x in o]
    if isinstance(o, dict):
        cli = o.get("cliente")
        if isinstance(cli, str) and cli and cli not in nomes and any(k in o for k in ("pa", "produto", "pedido")):
            return {k: ("" if k in SENSIVEIS and isinstance(v, str) else 0 if k in SENSIVEIS and isinstance(v, (int, float)) else v)
                    for k, v in o.items() if k not in ("linhas", "pedidos")} | dict(outro_cliente=True)
        return {k: anonimiza_outros(v, nomes) for k, v in o.items()}
    return o


@router.get("/api/lipson/extrato/{codigo}")
def extrato(codigo: str, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    g, out, e = carga_global(s)
    if g is None:
        raise HTTPException(404, "Sem carga SAP.")
    ex = servico.extrato_insumo(out, codigo)
    if not ex:
        raise HTTPException(404, "Insumo não está na carteira.")
    pnl = {p["ordem_pa"]: p for p in out["painel"]}
    forn = e.get("fornecedores") or {}
    for m in ex["movimentos"]:
        p = pnl.get(m.get("ordem_pa"))
        m["cliente"] = (p or {}).get("cliente") or ""
        m["data_programada"] = (p or {}).get("data_programada")
        m["origem"] = "OP de granel" if str(m["pedido_cliente"]).startswith("OP ") else ("programado" if m["data_programada"] else "pedido de venda")
        for pc in m["pcs_entram"]:
            pc["fornecedor"] = forn.get(f"{codigo}|{pc['numero']}", "")
    for pc in ex["pedidos"]:
        pc["fornecedor"] = forn.get(f"{codigo}|{pc['numero']}", "")
    ex["insumo"] = {k: ex["insumo"].get(k) for k in ("codigo", "descricao", "um", "disponivel", "necessidade_total", "pedidos_abertos", "saldo_final",
                                                     "comprar_total", "situacao", "lead_time", "pedir_ate", "o_que_fazer")}
    ex["insumo"]["descricao"] = _desc(ex["insumo"]["descricao"])
    return ex


# ====================================================================== AÇÕES DE COMPRA (todos os estoques)
VE_ACOES = ("ADMIN", "PCP", "GESTOR", "COMPRADOR", "PLANEJADOR", "CONSULTA")


DIAS_FEITA_ATRASO = 3          # COBRAR fornecedor / CLIENTE ENVIAR: a marca vale 3 dias; depois, se continua atrasado, volta


def validar_feita(f: dict | None, a: dict, carga_id, agora: dt.datetime | None = None) -> tuple[dict | None, dict | None]:
    """(feita válida, feita vencida). A marca de 'feita' NÃO esconde a ação para sempre:
    * quantidade aumentou → volta;
    * COMPRAR / ANTECIPAR / demais: chegou carga SAP mais nova e a ação continua lá → volta (se comprou, o PC entra no SAP e a ação some);
    * COBRAR / CLIENTE ENVIAR: o atraso continua até o material chegar → volta depois de DIAS_FEITA_ATRASO dias."""
    if not f:
        return None, None
    agora = agora or dt.datetime.now()
    q0, q = f.get("quantidade"), a.get("quantidade")
    if q0 is not None and q is not None and q > q0 * 1.001 + 1e-9:
        return None, dict(f, motivo=f"a quantidade aumentou ({q0:,.0f} → {q:,.0f})".replace(",", "."))
    if a.get("tipo") in ("COBRAR", "CLIENTE ENVIAR"):
        try:
            dias = (agora - dt.datetime.fromisoformat(f["em"])).days
        except (KeyError, ValueError):
            dias = 0
        if dias >= DIAS_FEITA_ATRASO:
            return None, dict(f, motivo=f"marcada há {dias} dias e continua atrasado")
        return f, None
    if carga_id is not None and f.get("carga") != carga_id:       # marca antiga (sem carga) também volta
        return None, dict(f, motivo="na nova carga do SAP, a falta continua")
    return f, None


def chave_acao(a: dict) -> str:
    """Identifica a ação entre cargas: tipo + conta + PC (ou mês da necessidade)."""
    base = f"{a.get('tipo')}|{a.get('codigo') or ''}|{a.get('pc') or a.get('mes') or ''}"
    # o mesmo PC pode ter duas ações (ex.: antecipar 3 KG para o vencido e 44 KG para dezembro): o mês separa as duas
    return base + (f"|{a.get('mes')}" if a.get("pc") and a.get("mes") else "")


def _chave_antiga(a: dict) -> str:
    return f"{a.get('tipo')}|{a.get('codigo') or ''}|{a.get('pc') or a.get('mes') or ''}"


@router.post("/api/compras/acoes/feita")
def marcar_feita(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{chave, feita: true|false, obs} — marca a ação como feita (fica registrado quem e quando)."""
    if u.perfil == "CONSULTA":
        raise HTTPException(403, "Perfil de Consulta não marca ações.")
    chave = str(d.get("chave") or "").strip()
    if not chave or len(chave) > 300:
        raise HTTPException(400, "Informe a ação.")
    if u.perfil not in VE_ACOES:
        raise HTTPException(403, "Sem acesso.")
    lista = acoes_compra(u, s)
    a = next((x for x in lista.get("acoes") or [] if x["chave"] == chave), None)
    feitas = db.ler_config(s, "acoes_feitas", {}) or {}
    if a is None and not (not d.get("feita", True) and chave in feitas and u.perfil in ("ADMIN", "GESTOR", "COMPRADOR", "PCP")):
        raise HTTPException(404, "Esta ação não está na sua lista (a situação pode ter mudado — atualize a tela).")
    if u.perfil == "PLANEJADOR" and a is not None and (a.get("dono") == "LIPSON" or a["tipo"] in ("COMPRAR", "ANTECIPAR", "REDUZIR", "CANCELAR")
                                                       and a.get("dono") not in {c.nome for c in clientes_permitidos(u, s)}):
        raise HTTPException(403, "Ação de compra da Lipson: quem marca é o comprador da Lipson.")
    if d.get("feita", True):
        g, _o, _e = carga_global(s)
        try:
            qtd = float(d.get("quantidade")) if d.get("quantidade") not in (None, "") else None
        except (TypeError, ValueError):
            qtd = None
        # guarda a carga e a quantidade do momento: a marca vale até a próxima carga SAP (ou 3 dias para cobrar/cliente enviar)
        feitas[chave] = dict(por=u.nome, em=dt.datetime.now().isoformat(timespec="minutes"), obs=str(d.get("obs") or "")[:300],
                             carga=g.id if g is not None else None, quantidade=qtd)
    else:
        feitas.pop(chave, None)
    db.gravar_config(s, "acoes_feitas", feitas, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="acao_compra", detalhe=f"{'feita' if d.get('feita', True) else 'reaberta'}: {chave}"))
    s.commit()
    return dict(chave=chave, feita=feitas.get(chave))


MOTIVOS_DECISAO = ("Lote mínimo / múltiplo do fornecedor", "Estoque de segurança", "Previsão do cliente (forecast)", "Já comprado / PC em digitação no SAP",
                   "Pedido do cliente incerto", "Preço ou negociação em andamento", "Material alternativo / substituto", "Preço melhor na embalagem maior",
                   "Demanda futura", "Outro")
MOTIVOS_ACIMA = ("Preço melhor na embalagem maior", "Demanda futura", "Outro")       # comprar ACIMA da sugestão (WEB44), igual ao Portal de Compras
DECISOES = ("COMPRAR COMO SUGERIDO", "COMPRAR OUTRA QUANTIDADE", "ANTECIPADO COMO SUGERIDO", "NÃO COMPRAR AGORA", "JÁ COMPRADO")


def _decisoes(s) -> dict:
    out = {}
    for d in s.scalars(select(db.CompraDecisao).order_by(db.CompraDecisao.quando)):
        uu = s.get(db.Usuario, d.usuario_id) if d.usuario_id else None
        out[d.chave] = dict(id=d.id, decisao=d.decisao, sugerido=d.sugerido, decidido=d.decidido, motivo=d.motivo, observacao=d.observacao,
                            fornecedor=d.fornecedor, pc=d.pc, por=uu.nome if uu else "", quando=d.quando.isoformat(timespec="minutes"), carga=d.carga_id)
    return out


@router.post("/api/compras/acoes/decisao")
def decidir_compra(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Decisão do comprador sobre uma sugestão (COMPRAR / ANTECIPAR): {chave, decisao, quantidade?, motivo?, observacao?,
    fornecedor?, pc?}. Guarda o sugerido, o decidido, o motivo (obrigatório quando diferente da sugestão) e a PROVA DA
    DEMANDA — os pedidos de venda e PAs que geraram a necessidade, como estavam naquele momento. A ação sai da lista até
    a próxima carga (ou volta antes se a quantidade aumentar), como o "feita"."""
    if u.perfil not in ("ADMIN", "COMPRADOR", "PLANEJADOR"):
        raise HTTPException(403, "Quem decide a compra é o comprador (estoque da Lipson) ou o planejador (estoque dos clientes dele). Gestor e PCP consultam.")
    chave, dec = str(d.get("chave") or "").strip(), str(d.get("decisao") or "").strip().upper()
    if dec not in DECISOES:
        raise HTTPException(400, "Escolha a decisão.")
    lista = acoes_compra(u, s)
    a = next((x for x in lista.get("acoes") or [] if x["chave"] == chave), None)
    if a is None:
        raise HTTPException(404, "Essa ação não está mais na lista (a carga mudou). Atualize a tela.")
    dono_ = a.get("dono") or ""
    if u.perfil == "COMPRADOR" and dono_ not in ("LIPSON", "—", ""):
        raise HTTPException(403, "Estoque do cliente: quem decide é o planejador do cliente.")
    if u.perfil == "PLANEJADOR" and (dono_ in ("LIPSON", "—", "") or dono_ not in {c.nome for c in (u.clientes or []) if c.ativo}):
        raise HTTPException(403, "Lipson: quem decide é o comprador da Lipson.")
    sug = a["quantidade_sugerida"] if a.get("quantidade_sugerida") is not None else a.get("quantidade")   # 0 = coberto pela sobra (não é "vazio")
    try:
        q = float(d["quantidade"]) if d.get("quantidade") not in (None, "") else (0.0 if dec in ("NÃO COMPRAR AGORA",) else sug)
    except (TypeError, ValueError):
        raise HTTPException(400, "Quantidade inválida.")
    if q is not None and (q != q or q < 0 or q > 1e10):
        raise HTTPException(400, "Quantidade inválida.")
    diferente = dec in ("COMPRAR OUTRA QUANTIDADE", "NÃO COMPRAR AGORA") or (q is not None and sug is not None and abs(q - sug) > 1e-6 * max(1, sug))
    motivo = str(d.get("motivo") or "").strip()
    if diferente and not motivo:
        raise HTTPException(400, "Informe o motivo: a decisão é diferente da sugestão do portal.")
    if motivo and motivo not in MOTIVOS_DECISAO:
        raise HTTPException(400, "Escolha o motivo da lista.")
    if a.get("negociacao") and dec in ("COMPRAR COMO SUGERIDO", "COMPRAR OUTRA QUANTIDADE") and q is not None and sug is not None and q > sug * (1 + 1e-6) + 1e-9 and motivo not in MOTIVOS_ACIMA:
        raise HTTPException(400, f"Comprar acima da sugestão ({_q(q)} × {_q(sug)}) exige um destes motivos: {', '.join(MOTIVOS_ACIMA)}.")
    if motivo == "Outro" and not str(d.get("observacao") or "").strip():
        raise HTTPException(400, "Motivo 'Outro': escreva a explicação na observação.")
    g, _o, _e = carga_global(s)
    prova = [dict(cliente=l["cliente"], pedido=l["pedido"], pa=l["pa"], produto=l["produto"], entrega=l["entrega"], precisa_ate=l["precisa_ate"],
                  falta=l["falta"], um=l["um"], valor=l["valor"]) for l in a.get("linhas") or []]
    s.add(db.CompraDecisao(usuario_id=u.id, chave=chave, carga_id=g.id if g else None, tipo=a["tipo"], item=a.get("item") or "", conta=a.get("codigo") or "",
                           sugerido=sug, decidido=q, decisao=dec, motivo=motivo[:120], observacao=str(d.get("observacao") or "")[:1000],
                           fornecedor=str(d.get("fornecedor") or a.get("fornecedor") or "")[:200], pc=str(d.get("pc") or "")[:40],
                           demanda=json.dumps(prova, ensure_ascii=False, default=str)))
    feitas = db.ler_config(s, "acoes_feitas", {}) or {}
    feitas[chave] = dict(por=u.nome, em=dt.datetime.now().isoformat(timespec="minutes"), obs=f"{dec}" + (f" — {motivo}" if motivo else ""),
                         carga=g.id if g is not None else None, quantidade=a.get("quantidade"))
    db.gravar_config(s, "acoes_feitas", feitas, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="decisao_compra", detalhe=f"{chave}: {dec} {q} ({motivo})"))
    # WEB44: a decisão das Ações de compra também vai para o histórico imutável de compras, com a foto do momento
    from .portal_compras import evento
    evento(s, u, "ACAO_" + dec.replace(" ", "_"), dict(codigo=a.get("codigo") or "", item=a.get("item") or "", dono=dono_, carga_id=g.id if g else None,
                                                      quantidade=q, sugerido=sug, fornecedor=str(d.get("fornecedor") or a.get("fornecedor") or ""), motivo=motivo,
                                                      observacao=str(d.get("observacao") or ""), pc=str(d.get("pc") or ""), demanda=prova, mes=a.get("mes"),
                                                      negociacao=a.get("negociacao"), regra=a.get("regra_compra")),
           dict(acao=dict(tipo=a["tipo"], texto=a.get("texto"), quantidade_necessidade=a.get("quantidade"), ate=a.get("ate"), status_portal=a.get("status_portal"),
                          sugerido_total=a.get("sugerido_total"), bloqueio=a.get("bloqueio_rfa"))),
           resumo=f"Ações de compra: {dec.lower()} {_q(q or 0)} {a.get('um') or ''} (sugestão {_q(sug or 0)})" + (f" — motivo: {motivo}" if motivo else ""))
    s.commit()
    return dict(ok=True, decisao=_decisoes(s).get(chave))


@router.get("/api/compras/decisoes")
def historico_decisoes(chave: str | None = None, item: str | None = None, u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VE_ACOES:
        raise HTTPException(403, "Sem acesso.")
    q = select(db.CompraDecisao).order_by(db.CompraDecisao.quando.desc()).limit(500)
    if chave:
        q = q.where(db.CompraDecisao.chave == chave)
    if item:
        q = q.where(db.CompraDecisao.item == item)
    out = []
    filtra = u.perfil not in ("ADMIN", "PCP", "GESTOR", "COMPRADOR") and not u.acesso_geral
    if filtra:                                       # planejador/consulta: só decisões de estoque dos clientes dele
        nomes = {c.nome for c in clientes_permitidos(u, s)}
        _g, _o, _e = carga_global(s)
        donos = ((_e or {}).get("donos") or {}) if _g is not None else {}
    for x in s.scalars(q):
        if filtra and (donos.get(x.conta) or "LIPSON") not in nomes:
            continue
        uu = s.get(db.Usuario, x.usuario_id) if x.usuario_id else None
        out.append(dict(id=x.id, quando=x.quando.isoformat(timespec="minutes"), por=uu.nome if uu else "", tipo=x.tipo, item=x.item, conta=x.conta,
                        sugerido=x.sugerido, decidido=x.decidido, decisao=x.decisao, motivo=x.motivo, observacao=x.observacao, fornecedor=x.fornecedor,
                        pc=x.pc, demanda=json.loads(x.demanda or "[]"), chave=x.chave))
    return dict(decisoes=out, motivos=MOTIVOS_DECISAO, opcoes=DECISOES)


@router.get("/api/compras/acoes")
def acoes_compra(u=Depends(usuario_atual), s=Depends(get_db)):
    """Lista única do que fazer com os insumos (comprar, antecipar, cobrar, reduzir/cancelar, estoque de segurança) de
    TODOS os estoques (Lipson e clientes), com o faturamento que cada ação destrava e os clientes/pedidos afetados.
    Planejador e Consulta veem só as ações que afetam os clientes liberados para eles (ou do estoque deles)."""
    from .auth import clientes_permitidos
    if u.perfil not in VE_ACOES:
        raise HTTPException(403, "Sem acesso.")
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    hoje = out["hoje"]
    mes_hoje = hoje[:7]
    ins = {i["codigo"]: i for i in out["insumos"] if not i.get("ignorado")}
    preco = _precos(e, ins.keys())
    acoes, _exc, _cfg = _acoes(out, e, s, ins, preco, so_lipson=False)
    est, vivos = _estados(out)
    forn = e.get("fornecedores") or {}
    # linhas que dependem de cada conta, por mês de necessidade
    imp = defaultdict(list)
    for p in vivos:
        ate = p.get("insumos_ate")
        # o mesmo grupo das ações (textos.py): "0-vencido" quando a data já passou, senão o mês — a prova da decisão
        # de compra fica só com os pedidos daquele mês
        mes = "sem data" if not ate else ("0-vencido" if ate < hoje else ate[:7])
        for x in p.get("insumos", []):
            st = est.get((p["ordem_pa"], x["codigo"]))
            if not st or st == "FECHADO":
                continue
            imp[x["codigo"]].append(dict(mes=mes, estado=st, cliente=p.get("cliente") or "", pedido=_limpa_ped(p.get("pedido_cliente")),
                                         pa=p["pa"], produto=re.sub(r"^\[[^\]]*\] ", "", p.get("produto") or ""),
                                         entrega=p.get("entrega_considerada"), precisa_ate=ate, valor=p.get("valor") or 0.0,
                                         ordem=p["ordem_pa"], falta=x.get("falta") or 0, um=x.get("um") or ""))
    nomes = {c.nome for c in clientes_permitidos(u, s)}
    todos = u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR")
    # último fornecedor de cada item (pedidos de compra e recebimentos) — para COMPRAR, que ainda não tem PC
    ult_forn = {}
    for k, f in forn.items():
        if f:
            ult_forn.setdefault(k.split("|")[0].split("@")[0], f)
    for r in sorted(e.get("recebimentos") or [], key=lambda r: r.get("recebida") or ""):
        if r.get("fornecedor"):
            ult_forn[r["item"]] = r["fornecedor"]
    feitas = db.ler_config(s, "acoes_feitas", {}) or {}
    decs = _decisoes(s)
    try:                                             # lote mínimo / múltiplo de compra do item (aba ITENS, consulta v6 — opcional)
        from . import cenario_dados as _cd
        regras = _cd.dados(g)["compra"] if g.arquivo else {}
    except Exception:                                # noqa: BLE001 — sem o arquivo original: sem arredondamento
        regras = {}
    sug_seq = _compra_portal(u, s)
    res = []
    for a in acoes:
        c = a.get("codigo") or ""
        lst = imp.get(c, [])
        if a["tipo"] in ("COMPRAR", "ANTECIPAR"):
            lst = [l for l in lst if l["mes"] == a.get("mes")] or [l for l in lst if l["estado"] in ("FALTA COMPRAR", "ANTECIPAR")]
        elif a["tipo"] == "COBRAR":
            lst = [l for l in lst if l["estado"] == "PEDIDO DE COMPRA ATRASADO"] or lst
        else:
            lst = []
        vistos, linhas = set(), []
        for l in sorted(lst, key=lambda l: (l["precisa_ate"] or "9999", l["ordem"])):
            if l["ordem"] not in vistos:
                vistos.add(l["ordem"])
                linhas.append(l)
        dono = (ins.get(c) or {}).get("dono") or ""
        clientes = sorted({l["cliente"] for l in linhas if l["cliente"]})
        dep = c.split("@")[1] if "@" in c else ""
        if c.upper().startswith("SEM ESTRUTURA"):
            a = dict(a, tipo="CADASTRAR ESTRUTURA", valor=None, item=c.split()[-1], descricao="PA sem estrutura no SAP",
                     texto=f"Cadastrar a estrutura do {c.split()[-1]} no SAP — sem ela o portal não calcula o material")
        if a["tipo"] == "COMPRAR" and dono and dono != "LIPSON" and dep.split("-")[-1][:1] == "3":
            # estoque de INDUSTRIALIZAÇÃO (depósito -3x no SAP): quem compra é o cliente — cobrar o envio
            a = dict(a, tipo="CLIENTE ENVIAR", industrializacao=True,
                     texto=f"Cobrar de {dono} o envio de {_q(a['quantidade'])} {a['um']} — precisa chegar até {_br(a.get('ate'))} (PC de envio no Portal de Compras)")
        if not todos and not (set(clientes) & nomes or dono in nomes):
            continue
        outros = []
        if not todos:                                # planejador/consulta: linhas de outros clientes ficam só com o nome
            outros = sorted(set(clientes) - nomes)
            linhas = [l for l in linhas if l["cliente"] in nomes]
            clientes = sorted(set(clientes) & nomes)
        if a["tipo"] == "CLIENTE ENVIAR":
            row = sug_seq.get(c)
            qm = ((row or {}).get("por_mes") or {}).get(a.get("mes_compra") or a.get("mes"))
            if row is None or not qm:
                a = dict(a, quantidade_sugerida=0.0, fora_portal=True,
                         texto=f"Verificar se o pedido ainda vale antes de cobrar o envio de {_q(a['quantidade'])} {a['um']} de {dono} "
                               "(necessidade de pedido/OP antigo — fora da sugestão do Portal de Compras)")
            else:
                a = dict(a, quantidade_sugerida=round(qm, 6))
        f_pc = forn.get(f"{c}|{a.get('pc')}", "") if a.get("pc") else ""
        chave = chave_acao(a)
        if a["tipo"] == "COMPRAR":
            # WEB44: a MESMA conta do Portal de Compras — entrega do mês em embalagens fechadas, a sobra do lote cobre o mês seguinte,
            # pedido/OP antigo a verificar fica fora; status (RFA, licença, regra de fornecedor) igual ao do portal
            row = sug_seq.get(c)
            if row is None:
                a = dict(a, quantidade_sugerida=0.0, regra_compra="fora da sugestão do Portal de Compras (pedido/OP antigo a verificar ou fora da sugestão automática)",
                         fora_portal=True)
            else:
                qm = (row.get("por_mes") or {}).get(a.get("mes_compra") or a.get("mes"))
                e_ = (row.get("inteligente") or {}).get("escolhida") or {}
                if not a.get("valor") and row.get("valor_brl") and row.get("sugerido"):
                    # WEB45: sem preço de compra anterior, o valor vem do RFA (o mesmo preço do Portal de Compras)
                    a = dict(a, valor=round(float(a.get("quantidade") or 0) * float(row["valor_brl"]) / float(row["sugerido"]), 2), valor_origem="RFA")
                pp_ = row.get("pedido_portal")
                if pp_:
                    # WEB45: já pedido pelo portal (rascunho ou PC que a carga ainda não traz) e cobre tudo — não comprar de novo
                    a = dict(a, texto=a["texto"] + f" — JÁ PEDIDO pelo portal ({'PC ' + pp_['numero'] if pp_.get('numero') else 'rascunho nº ' + str(pp_['id'])}, "
                                                   f"{_br(str(pp_.get('quando') or '')[:10])}): não comprar de novo", ja_pedido_portal=pp_)
                cob = (row.get("cobre_mes") or {}).get(a.get("mes_compra") or a.get("mes"))
                cob_txt = f" · vai na entrega de {_br(cob)} (embalagem/mínimo ou entregas da mesma semana juntas)" if cob else " · coberto pela sobra do lote do mês anterior"
                if pp_:
                    qm = 0.0
                    cob_txt = " · já pedido pelo portal"
                a = dict(a, quantidade_sugerida=round(qm, 6) if qm is not None else 0.0,
                         regra_compra=(row.get("regra_lote") or "") + ("" if qm else cob_txt), entrega_cobre=cob if not qm else None,
                         coberto_sobra=not qm, status_portal=row["status"], sugerido_total=row["sugerido"],
                         bloqueio_rfa=row.get("bloqueio_rfa") or ((row.get("licenca") or {}).get("texto") if (row.get("licenca") or {}).get("bloqueia") else "") or "",
                         negociacao=(dict(fornecedor=e_.get("nome_forn"), cod=e_.get("cod_forn"), moeda=e_.get("moeda"), preco=e_.get("preco"), um_compra=e_.get("um_compra"),
                                          fator=e_.get("fator"), emb=e_.get("emb"), minimo=e_.get("minimo")) if e_ else None),
                         fornecedor_sugerido=(row.get("fornecedor") or {}).get("nome", ""))
        ult_dec = decs.get(chave) or decs.get(_chave_antiga(a))
        res.append(dict(a, dono=dono or "—", fornecedor=f_pc or ult_forn.get(c.split("@")[0], ""), fornecedor_origem="PC" if f_pc else ("último fornecedor" if ult_forn.get(c.split("@")[0]) else ""),
                        chave=chave, **dict(zip(("feita", "feita_antes"), validar_feita(feitas.get(chave) or feitas.get(_chave_antiga(a)), a, g.id))), decisao=ult_dec,
                        clientes=clientes, outros_clientes=outros, linhas=linhas, valor_destrava=round(sum(l["valor"] for l in linhas), 2),
                        atrasada=bool(a.get("data") and a["data"] < hoje and a["tipo"] in ("COMPRAR", "COBRAR", "ANTECIPAR", "CLIENTE ENVIAR"))))
    kpis = dict(comprar=sum(1 for a in res if a["tipo"] == "COMPRAR"), cliente_enviar=sum(1 for a in res if a["tipo"] == "CLIENTE ENVIAR"), antecipar=sum(1 for a in res if a["tipo"] == "ANTECIPAR"),
                cobrar=sum(1 for a in res if a["tipo"] == "COBRAR"), cancelar=sum(1 for a in res if a["tipo"] in ("CANCELAR", "REDUZIR")),
                valor_comprar=round(sum(a["valor"] or 0 for a in res if a["tipo"] == "COMPRAR"), 2),
                urgentes=sum(1 for a in res if a.get("urgente") or a["atrasada"]),
                valor_destrava=round(sum(l["valor"] for l in {l["ordem"]: l for a in res for l in a["linhas"]}.values()), 2))
    return dict(existe=True, hoje=hoje, acoes=res, kpis=kpis, todos=todos, motivos=MOTIVOS_DECISAO, opcoes=DECISOES,
                tem_regra_compra=bool(regras), pode_decidir=u.perfil in ("ADMIN", "COMPRADOR", "PLANEJADOR"))


def _compra_portal(u, s) -> dict:
    """conta -> linha da sugestão do Portal de Compras (vista de todos os estoques: só as quantidades vão para as Ações)."""
    from .portal_compras import Ctx, montar_sugestoes
    ctx = Ctx(u, s)
    if ctx.g is None:
        return {}
    ctx.todos = True
    return {r["codigo"]: r for r in montar_sugestoes(ctx, s)}


def _compra_sequencial(acoes: list, ins: dict, regras: dict, g, s, hoje: str) -> dict:
    """COMPRAR de cada conta em ordem de mês: a sobra do lote comprado num mês cobre o mês seguinte (antes cada ação
    arredondava sozinha e a soma indicava lotes a mais). Com o RFA na carga usa a negociação sugerida (mínimo e múltiplo da
    embalagem na unidade de compra × itens por unidade); sem RFA, o lote do cadastro do item."""
    from . import cenario_dados as _cd, compra_inteligente as ci, compras_dados as cdd, carga_sap as cs
    try:
        dados = cdd.dados(g) if g is not None and g.arquivo else {}
    except Exception:                                # noqa: BLE001 — sem o arquivo original: lote do item
        dados = {}
    grupo_de = {c.nome: (c.grupo_economico or "") for c in s.scalars(select(db.Cliente))}
    por = defaultdict(list)
    for a in acoes:
        if a.get("tipo") == "COMPRAR" and a.get("codigo"):
            por[a["codigo"]].append(a)
    out = {}
    for c, lst in por.items():
        lst.sort(key=lambda a: (a.get("mes") or "", a.get("data") or ""))
        item = c.split("@")[0]
        dono = (ins.get(c) or {}).get("dono") or ""
        dep = c.split("@")[1] if "@" in c else ""
        if dono and dono != "LIPSON" and dep.split("-")[-1][:1] == "3":
            continue                                 # industrialização: o cliente envia (sem lote)
        neg, bloq = None, ""
        if dados.get("tem_rfa"):
            grupo = cs.LIPSON if dono == "LIPSON" else grupo_de.get(dono, "")
            ng = ci.negociacoes(dados, item, dono, grupo, hoje, (ins.get(c) or {}).get("um") or "")
            ec = ci.escolher(dados, ng["negs"], sum(a["quantidade"] for a in lst), hoje,
                             licenca=lambda cod: cdd.checa_licenca(dados, item, cod, hoje))
            neg = ec["escolhida"]
            if neg is None:
                bloq = ng["sem_rfa"] or ec["motivo"]
        if neg is not None:
            arred = lambda q, n=neg: ci.qtd_negociacao(n, q)["q_est"]
            regra = ci.qtd_negociacao(neg, 0.0)["regra"] or "sem lote"
            regra = f"{neg.get('nome_forn') or neg['cod_forn']}: {regra} ({ci.calcular(neg, 0, dados, hoje)['conversao']})"
        else:
            arred = lambda q, r=regras.get(item): _cd.arredonda_compra(q, r)[0]
            regra = _cd.arredonda_compra(1.0, regras.get(item))[1] if regras.get(item) else ""
        for a, x in zip(lst, ci.arredonda_meses([a["quantidade"] for a in lst], arred)):
            txt = regra
            if x["sobra_antes"] > 1e-9:
                txt = (txt + " · " if txt else "") + f"sobra de {_q(x['sobra_antes'])} do lote do mês anterior"
            out[(c, a.get("mes"), a.get("data"))] = dict(x, regra=txt, bloqueio=bloq,
                                                         neg=(dict(fornecedor=neg.get("nome_forn"), cod=neg["cod_forn"], moeda=neg.get("moeda"), preco=neg.get("preco"),
                                                                   um_compra=neg.get("um_compra"), fator=neg.get("fator"), emb=neg.get("emb"), minimo=neg.get("minimo"))
                                                              if neg is not None else None))
    return out


def _limpa_ped(p):
    return p.split(" · ", 1)[1] if " · " in (p or "") else (p or "")
