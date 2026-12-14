"""ESTOQUE DISPONÍVEL e POSSO ATENDER? (R8 — decisão do Guilherme em 02/12/2026).

* Estoque disponível (por insumo — da Lipson e do depósito dos clientes): o estoque, o que já está comprometido (por
  qual cliente, PA, pedido e data) e quanto está LIVRE em cada data. "Livre na data D" é o que dá para usar em D sem
  faltar para nenhum pedido firme depois (o menor saldo projetado de D em diante — o "disponível para prometer").
* Posso atender? O planejador informa PA, quantidade e a entrega que o cliente quer. O portal usa o consumo do PA por
  unidade (de um pedido do mesmo PA na carteira), o livre de cada insumo, os pedidos de compra que chegam e o lead time
  do que falta, e devolve a data possível — e quem seria afetado se a data for forçada antes (as linhas já completas
  são protegidas: só programação do PCP ou prioridade geral passam na frente delas).
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, servico
from .auth import clientes_permitidos, get_db, usuario_atual

router = APIRouter()
TODOS = ("ADMIN", "GESTOR", "PCP", "COMPRADOR", "CONSULTA")


def _d(v):
    if not v:
        return None
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _base(u, s):
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    if g is None:
        raise HTTPException(404, "Ainda não há carga SAP. Importe a carga para ver o estoque disponível.")
    out = servico.calculo_global(g, s)
    vis = None if (u.perfil in TODOS or u.acesso_geral) else {c.nome for c in clientes_permitidos(u, s)}
    return g, out, g.data_base, vis


def _consumos(out) -> dict:
    """Por insumo: as linhas firmes que consomem (cliente, PA, pedido, data em que precisa, quantidade, situação)."""
    por = defaultdict(list)
    for p in out.get("painel") or []:
        if p.get("op_granel") or p.get("ordem_atendimento") is None:
            continue
        for x in p.get("insumos") or []:
            q = float(x.get("necessidade") or 0)
            if q <= 0:
                continue
            por[x["codigo"]].append(dict(cliente=p.get("cliente") or "", pa=p["pa"], produto=p.get("produto") or "", pedido=p.get("pedido_cliente") or "",
                                         entrega=p.get("entrega_pdv"), precisa=p.get("insumos_ate"), quantidade=q, falta=float(x.get("falta") or 0),
                                         completo=bool(p.get("material_completo_em")), protegida=bool(p.get("protegida")),
                                         programada=p.get("data_programada"), posicao=x.get("posicao")))
    return por


def _linha_do_tempo(ins: dict, consumos: list, pcs: list, hoje: dt.date, extra: list | None = None) -> list:
    """Movimentos em ordem de data com o saldo projetado e o LIVRE a partir de cada data (menor saldo daí em diante)."""
    mov = [dict(data=hoje, tipo="ESTOQUE", quem="Estoque de hoje", quantidade=float(ins.get("disponivel") or 0), ref=None)]
    for p in pcs:
        d = max(_d(p.get("data")) or hoje, hoje)
        mov.append(dict(data=d, tipo="PC", quem=f"PC {p['numero']}" + (f" · {p['fornecedor']}" if p.get("fornecedor") else ""), quantidade=float(p.get("quantidade") or 0),
                        ref=dict(numero=p["numero"], atrasado=(_d(p.get("data")) or hoje) < hoje, envio_cliente=bool(p.get("envio_cliente")))))
    for c in consumos + (extra or []):
        d = max(_d(c.get("precisa")) or hoje, hoje)
        mov.append(dict(data=d, tipo="NOVO" if c.get("novo") else "CONSUMO", quem=f"{c['cliente']} · {c['pa']}", quantidade=-float(c["quantidade"]), ref=c))
    ordem = dict(ESTOQUE=0, PC=1, CONSUMO=2, NOVO=2)
    mov.sort(key=lambda m: (m["data"], ordem[m["tipo"]], (m["ref"] or {}).get("posicao") or 0))
    saldo = 0.0
    for m in mov:
        saldo += m["quantidade"]
        m["saldo"] = round(saldo, 6)
    menor = float("inf")
    for m in reversed(mov):
        menor = min(menor, m["saldo"])
        m["livre"] = round(menor, 6)
    return mov


def livre_em(mov: list, d: dt.date) -> float:
    """Quanto dá para usar na data d sem faltar para nenhum pedido firme depois."""
    antes = [m for m in mov if m["data"] <= d]
    depois = [m for m in mov if m["data"] > d]
    s0 = antes[-1]["saldo"] if antes else 0.0
    return min([s0] + [m["saldo"] for m in depois])


def _visivel(i, vis) -> bool:
    return vis is None or (i.get("dono") or "LIPSON") == "LIPSON" or (i.get("dono") in vis) or bool(set(i.get("clientes") or []) & vis)


@router.get("/api/estoque-disponivel")
def estoque_disponivel(data: str | None = None, u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, hoje, vis = _base(u, s)
    alvo = _d(data) or hoje
    cons = _consumos(out)
    pcs = defaultdict(list)
    for p in (out.get("pedidos") or {}).get("todos") or []:
        pcs[p["codigo"]].append(p)
    itens = []
    lotes_por = defaultdict(list)
    for l in _lotes_da_carga(g)[0]:
        lotes_por[l["conta"]].append(l)
    for i in out.get("insumos") or []:
        if i.get("ignorado") or not _visivel(i, vis):
            continue
        c, ps = cons.get(i["codigo"], []), pcs.get(i["codigo"], [])
        if not c and not ps and not (i.get("disponivel") or 0):
            continue
        mov = _linha_do_tempo(i, c, ps, hoje)
        prox = min((m for m in mov if m["tipo"] == "PC"), key=lambda m: m["data"], default=None)
        itens.append(dict(codigo=i["codigo"], descricao=(i.get("descricao") or "").split(" [estoque ")[0], um=i.get("um") or "", dono=i.get("dono") or "LIPSON",
                          estoque=round(float(i.get("disponivel") or 0), 6), comprometido=round(sum(x["quantidade"] for x in c), 6),
                          comprometido_protegido=round(sum(x["quantidade"] for x in c if x["protegida"]), 6),
                          pcs=round(sum(float(p.get("quantidade") or 0) for p in ps), 6), livre_hoje=round(livre_em(mov, hoje), 6),
                          livre_na_data=round(livre_em(mov, alvo), 6), saldo_final=mov[-1]["saldo"], lead_time=i.get("lead_time"),
                          proxima_entrada=prox["data"].isoformat() if prox else None, proxima_qtd=prox["quantidade"] if prox else None,
                          clientes=sorted({x["cliente"] for x in c}), n_linhas=len(c), onde=onde_esta(lotes_por.get(i["codigo"], []))))
    itens.sort(key=lambda x: (x["livre_na_data"] >= 0, x["codigo"]))
    return dict(hoje=hoje.isoformat(), data=alvo.isoformat(), itens=itens)


@router.get("/api/estoque-disponivel/insumo")
def estoque_insumo(codigo: str, u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, hoje, vis = _base(u, s)
    i = next((x for x in out.get("insumos") or [] if x["codigo"] == codigo), None)
    if i is None or not _visivel(i, vis):
        raise HTTPException(404, "Insumo não encontrado.")
    mov = _linha_do_tempo(i, _consumos(out).get(codigo, []), [p for p in (out.get("pedidos") or {}).get("todos") or [] if p["codigo"] == codigo], hoje)
    return dict(hoje=hoje.isoformat(), insumo=dict(codigo=codigo, descricao=(i.get("descricao") or "").split(" [estoque ")[0], um=i.get("um") or "",
                                                     dono=i.get("dono") or "LIPSON", lead_time=i.get("lead_time")),
                movimentos=[dict(m, data=m["data"].isoformat()) for m in mov])


@router.get("/api/posso-atender/pas")
def pas_para_simular(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, hoje, vis = _base(u, s)
    pas = {}
    for p in out.get("painel") or []:
        if p.get("op_granel") or not p.get("insumos") or not (p.get("quantidade") or 0):
            continue
        if vis is not None and p.get("cliente") not in vis:
            continue
        x = pas.setdefault(p["pa"], dict(pa=p["pa"], produto=(p.get("produto") or "").replace("[", "").split("] ")[-1], clientes=set()))
        x["clientes"].add(p.get("cliente") or "")
    return dict(hoje=hoje.isoformat(), pas=[dict(v, clientes=sorted(v["clientes"])) for v in sorted(pas.values(), key=lambda v: v["pa"])])


@router.post("/api/posso-atender")
def posso_atender(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{pa, cliente?, quantidade, entrega (AAAA-MM-DD)}"""
    g, out, hoje, vis = _base(u, s)
    pa, qtd, entrega = (d.get("pa") or "").strip(), float(d.get("quantidade") or 0), _d(d.get("entrega"))
    if not pa or qtd <= 0 or entrega is None:
        raise HTTPException(400, "Informe o PA, a quantidade e a data de entrega que o cliente quer.")
    amostras = [p for p in out.get("painel") or [] if p["pa"] == pa and not p.get("op_granel") and (p.get("quantidade") or 0) > 0 and p.get("insumos")]
    if d.get("cliente"):
        amostras.sort(key=lambda p: p.get("cliente") != d["cliente"])
    if not amostras:
        raise HTTPException(404, f"O PA {pa} não tem pedido na carteira: o portal não tem a estrutura (o consumo de cada insumo). "
                                 "Use um PA parecido ou lance o pedido e confira no Painel.")
    am = amostras[0]
    cliente = d.get("cliente") or am.get("cliente") or ""
    if vis is not None and cliente not in vis:
        raise HTTPException(403, "Esse cliente não está na sua carteira.")
    lt = int(am.get("lt_considerado") or 0)
    precisa = entrega - dt.timedelta(days=lt)
    ins = {i["codigo"]: i for i in out.get("insumos") or []}
    cons = _consumos(out)
    pcs = defaultdict(list)
    for p in (out.get("pedidos") or {}).get("todos") or []:
        pcs[p["codigo"]].append(p)
    linhas, afetados = [], {}
    for x in am["insumos"]:
        cod = x["codigo"]
        i = ins.get(cod)
        if i is None or i.get("ignorado") or not (x.get("necessidade") or 0):
            continue
        q = float(x["necessidade"]) / float(am["quantidade"]) * qtd
        mov = _linha_do_tempo(i, cons.get(cod, []), pcs.get(cod, []), hoje)
        livre_d = livre_em(mov, max(precisa, hoje))
        if livre_d >= q - 1e-9:
            data_ok, como = max(precisa, hoje), "livre no estoque" if livre_em(mov, hoje) >= q - 1e-9 else "livre com pedido de compra"
        else:
            datas = sorted({m["data"] for m in mov if m["data"] >= max(precisa, hoje)})
            cand = next((t for t in datas if livre_em(mov, t) >= q - 1e-9), None)
            if cand is not None:
                data_ok, como = cand, "quando chegar o pedido de compra"
            else:
                ltc = int(i.get("lead_time") or 0)
                data_ok, como = hoje + dt.timedelta(days=ltc), f"comprar agora (lead time {ltc} dia(s))"
        # se forçar a data pedida: quem fica sem (pela data, como a regra R1) — linhas já completas são protegidas
        if livre_d < q - 1e-9:
            novo = dict(novo=True, cliente=cliente, pa=pa, pedido="NOVO", precisa=max(precisa, hoje).isoformat(), quantidade=q)
            m2 = _linha_do_tempo(i, cons.get(cod, []), pcs.get(cod, []), hoje, [novo])
            antes = {id(m["ref"]): m["saldo"] for m in mov if m["tipo"] == "CONSUMO"}
            for m in m2:
                if m["tipo"] == "CONSUMO" and m["saldo"] < -1e-9 and antes.get(id(m["ref"]), 0) >= -1e-9 and m["data"] >= max(precisa, hoje):
                    r = m["ref"]
                    k = (r["cliente"], r["pa"], r["pedido"])
                    a = afetados.setdefault(k, dict(cliente=r["cliente"], pa=r["pa"], produto=r["produto"], pedido=r["pedido"], entrega=r["entrega"],
                                                    protegida=r["protegida"], completo=r["completo"], programada=r["programada"], insumos=[]))
                    a["insumos"].append(cod.split("@")[0])
        linhas.append(dict(codigo=cod, descricao=(i.get("descricao") or "").split(" [estoque ")[0], um=i.get("um") or "", dono=i.get("dono") or "LIPSON",
                           precisa=round(q, 6), livre_na_data=round(livre_d, 6), falta=round(max(0.0, q - max(livre_d, 0.0)), 6),
                           data_ok=data_ok.isoformat(), como=como, lead_time=i.get("lead_time")))
    if not linhas:
        raise HTTPException(404, "Não achei os insumos deste PA na carteira.")
    mat = max(dt.date.fromisoformat(x["data_ok"]) for x in linhas)
    possivel = max(entrega, mat + dt.timedelta(days=lt), hoje + dt.timedelta(days=lt))
    linhas.sort(key=lambda x: x["data_ok"], reverse=True)
    af = sorted(afetados.values(), key=lambda a: (not a["protegida"], a["entrega"] or ""))
    return dict(hoje=hoje.isoformat(), pa=pa, produto=am.get("produto") or "", cliente=cliente, quantidade=qtd, entrega=entrega.isoformat(), lt_producao=lt,
                precisa_material=precisa.isoformat(), material_completo=mat.isoformat(), entrega_possivel=possivel.isoformat(), atende=possivel <= entrega,
                base=f"consumo por unidade do pedido {am.get('pedido_cliente')} ({am.get('cliente')})", insumos=linhas, afetados=af)


# ------------------------------------------------------------------ estoque por lote (Guilherme, 04/12/2026)
# TODO o estoque de insumos — da Lipson e dos clientes —, por lote, com validade, entrada e situação, e quem vai consumir
# cada lote pela regra FEFO e, na mesma validade, FIFO (o que entrou antes). Inclui insumos sem pedido na carteira.
_ORD_SIT = {"DISPONÍVEL": 0, "BLOQUEADO": 1, "VENCIDO": 2, "FORA DA CONTA": 3}


def onde_esta(ls: list) -> list[dict]:
    """WEB48: onde está o estoque do insumo — por depósito (nome) e situação, com as posições e a quantidade."""
    g = {}
    for l in ls:
        k = (l.get("deposito_nome") or "depósito sem nome na carga", l.get("situacao") or "")
        z = g.setdefault(k, dict(local=k[0], situacao=k[1], quantidade=0.0, posicoes=[], lotes=0))
        z["quantidade"] = round(z["quantidade"] + float(l.get("qtd") or 0), 6)
        z["lotes"] += 1
        if l.get("posicao") and l["posicao"] not in z["posicoes"]:
            z["posicoes"].append(l["posicao"])
    ordem = {"DISPONÍVEL": 0, "BLOQUEADO": 1, "VENCIDO": 2, "FORA DA CONTA": 3}
    return sorted(g.values(), key=lambda z: (ordem.get(z["situacao"], 9), -z["quantidade"]))


def _lotes_da_carga(g):
    e = g.get_entradas()
    return e.get("estoque_lotes") or [], e.get("nomes_itens") or {}, int(e.get("dias_alerta_vencimento") or 60)


def _ordem_fefo(l):
    return (l.get("validade") or "9999-12-31", l.get("entrada") or "9999-12-31", l.get("lote") or "")


def _alocar(lotes: list, consumos: list, hoje: dt.date, vis) -> list:
    """Consome os lotes DISPONÍVEIS por FEFO e FIFO, na ordem da data em que cada linha precisa (necessidade vencida = hoje).
    Lote que vence antes da data da linha não é usado por ela."""
    disp = sorted([dict(l, _i=i, saldo=float(l["qtd"]), consumo=[]) for i, l in enumerate(lotes) if l["situacao"] == "DISPONÍVEL"], key=_ordem_fefo)
    for c in sorted(consumos, key=lambda c: (max(_d(c.get("precisa")) or hoje, hoje), c.get("posicao") or 0)):
        quando = max(_d(c.get("precisa")) or hoje, hoje)
        q = float(c["quantidade"])
        for l in disp:
            if q <= 1e-9:
                break
            if l["saldo"] <= 1e-9 or (_d(l.get("validade")) is not None and _d(l["validade"]) < quando):
                continue
            u = min(q, l["saldo"])
            l["saldo"] -= u
            q -= u
            ve = vis is None or c["cliente"] in vis
            if not ve:                       # outro cliente: só o nome, somado num registro por cliente
                x = next((y for y in l["consumo"] if y["cliente"] == c["cliente"] and not y["pa"]), None)
                if x is not None:
                    x["quantidade"] = round(x["quantidade"] + u, 6)
                    x["linhas"] += 1
                    continue
            l["consumo"].append(dict(cliente=c["cliente"], pa=c["pa"] if ve else "", pedido=c["pedido"] if ve else "",
                                     precisa=quando.isoformat(), quantidade=round(u, 6), linhas=1))
    return disp


@router.get("/api/estoque-lotes")
def estoque_lotes(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, hoje, vis = _base(u, s)
    lotes, nomes, dias = _lotes_da_carga(g)
    if not lotes:
        return dict(hoje=hoje.isoformat(), itens=[], aviso="A carga SAP atual não traz o estoque por lote. Importe uma carga nova (a partir desta versão).")
    cons = _consumos(out)
    por = defaultdict(list)
    for l in lotes:
        por[l["conta"]].append(l)
    lim = hoje + dt.timedelta(days=dias)
    itens = []
    for conta, ls in por.items():
        dono = ls[0].get("dono") or "LIPSON"
        if vis is not None and dono != "LIPSON" and dono not in vis:
            continue
        item = ls[0]["item"]
        nome, um = (list(nomes.get(item)) + ["", ""])[:2] if isinstance(nomes.get(item), list) else (nomes.get(item) or "", "")
        soma = lambda sit: round(sum(float(x["qtd"]) for x in ls if x["situacao"] == sit), 6)      # noqa: E731
        c = cons.get(conta, [])
        aloc = _alocar(ls, c, hoje, vis)
        validades = sorted(x["validade"] for x in ls if x["situacao"] == "DISPONÍVEL" and x.get("validade"))
        a_vencer = [x for x in aloc if x.get("validade") and _d(x["validade"]) <= lim]
        itens.append(dict(codigo=conta, item=item, descricao=nome, um=um, dono=dono, disponivel=soma("DISPONÍVEL"), bloqueado=soma("BLOQUEADO"),
                          vencido=soma("VENCIDO"), fora_da_conta=soma("FORA DA CONTA"), n_lotes=len(ls),
                          proxima_validade=validades[0] if validades else None,
                          comprometido=round(sum(float(x["quantidade"]) for x in c), 6), clientes=sorted({x["cliente"] for x in c}),
                          sem_pedido=not c, vence_sem_uso=round(sum(x["saldo"] for x in a_vencer), 6), onde=onde_esta(ls)))
    itens.sort(key=lambda x: (x["dono"] != "LIPSON", x["dono"], x["item"]))
    return dict(hoje=hoje.isoformat(), dias_alerta=dias, itens=itens)


@router.get("/api/estoque-lotes/conta")
def estoque_lotes_conta(codigo: str, u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, hoje, vis = _base(u, s)
    lotes, nomes, dias = _lotes_da_carga(g)
    ls = [l for l in lotes if l["conta"] == codigo]
    if not ls:
        raise HTTPException(404, "Insumo sem estoque na carga atual.")
    dono = ls[0].get("dono") or "LIPSON"
    if vis is not None and dono != "LIPSON" and dono not in vis:
        raise HTTPException(404, "Insumo não encontrado.")
    aloc = {a["_i"]: a for a in _alocar(ls, _consumos(out).get(codigo, []), hoje, vis)}
    lim = hoje + dt.timedelta(days=dias)
    res = []
    for ordem, (i, l) in enumerate(sorted(enumerate(ls), key=lambda x: (_ORD_SIT.get(x[1]["situacao"], 9),) + _ordem_fefo(x[1])), start=1):
        a = aloc.get(i)
        sobra = round(a["saldo"], 6) if a else None
        res.append(dict(ordem_uso=ordem if l["situacao"] == "DISPONÍVEL" else None, lote=l["lote"] or "(sem lote)", validade=l.get("validade"),
                        entrada=l.get("entrada"), situacao=l["situacao"], status=l.get("status") or "", quantidade=round(float(l["qtd"]), 6),
                        local=l.get("deposito_nome") or "", posicao=l.get("posicao") or "",
                        consumo=a["consumo"] if a else [], sobra=sobra,
                        vai_perder=bool(a and sobra and sobra > 1e-6 and l.get("validade") and _d(l["validade"]) <= lim)))
    return dict(hoje=hoje.isoformat(), codigo=codigo, lotes=res)
