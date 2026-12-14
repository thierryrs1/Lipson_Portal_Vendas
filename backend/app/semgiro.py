"""WEB52 — ESTOQUE SEM GIRO E DOSSIÊ PARA A DIRETORIA (pedido do Guilherme, 09/12/2026).

"Sobrou uma MP no estoque e não tem consumo: a diretoria precisa entender por que está sobrando — foi compra errada? lote
mínimo? tinha pedido de venda e foi cancelado? mudou o pedido? o pedido que gerou a demanda era de qual quantidade?"

Regra (a mesma validada no relatório do SAP, projeto SEM GIRO — SP_SPS_RELATORIO_ESTOQUE_SEM_GIRO_POR_LOTE):
* por conta (insumo × dono do estoque), os lotes em fila FEFO: validade → entrada → lote → depósito;
* a necessidade = o que os pedidos de venda em aberto com material necessário ATÉ A DATA escolhida consomem do insumo;
* cada lote abate a necessidade na ordem; o que sobra do lote = SEM GIRO até a data;
* status do lote: "Sem necessidade", "Consumido totalmente", "Parcialmente consumido", "Sobra — necessidade já coberta";
* dias parado = hoje − data de entrada do lote; valor = saldo × último preço de compra conhecido.
Causa de cada item (o porquê), com as evidências que o portal guarda:
* COMPRA PELO LOTE MÍNIMO / EMBALAGEM — a sugestão do portal já era maior que a demanda (mínimo / embalagem do fornecedor);
* COMPRA ACIMA DA SUGESTÃO — o comprador comprou mais que o sugerido (com o motivo que escolheu);
* PEDIDO DE VENDA CANCELADO — o pedido que gerou a compra saiu da carteira sem faturar;
* PEDIDO DE VENDA REDUZIDO — a quantidade do pedido que gerou a compra diminuiu depois da compra;
* PEDIDO DE VENDA ADIADO — a entrega foi para depois da data escolhida (ainda vai consumir);
* SEM DEMANDA — nenhum pedido em aberto usa o insumo;
* DEMANDA DEPOIS DA DATA — há pedidos que vão usar, mas precisam do material depois da data escolhida;
* COMPRA ANTERIOR AO PORTAL — não há registro do porquê da compra (compra feita antes do portal ou direto no SAP).
"""
from __future__ import annotations

import datetime as dt
import io
import json
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select

from . import db
from .auth import clientes_permitidos, get_db, usuario_atual

router = APIRouter()
VEEM = ("ADMIN", "GESTOR", "PCP", "COMPRADOR", "PLANEJADOR")
CAUSAS = ["PEDIDO DE VENDA CANCELADO", "PEDIDO DE VENDA REDUZIDO", "PEDIDO DE VENDA ADIADO", "COMPRA PELO LOTE MÍNIMO / EMBALAGEM",
          "COMPRA ACIMA DA SUGESTÃO", "SEM DEMANDA", "DEMANDA DEPOIS DA DATA", "COMPRA ANTERIOR AO PORTAL", "OUTRA"]


def _d(v):
    """Data em aaaa-mm-dd ou dd/mm/aaaa (os eventos do pedido de venda guardam a data como aparece na tela)."""
    if not v:
        return None
    t = str(v).strip()[:10]
    try:
        return dt.datetime.strptime(t, "%d/%m/%Y").date() if "/" in t else dt.date.fromisoformat(t)
    except ValueError:
        return None


def _qbr(v) -> str:
    """Quantidade no padrão brasileiro, sem casas sobrando: 15.000 · 358,389 · 0,5."""
    try:
        x = float(v or 0)
    except (TypeError, ValueError):
        return "—"
    t = f"{x:,.3f}".rstrip("0").rstrip(".")
    return t.replace(",", "X").replace(".", ",").replace("X", ".")


def _num_br(v):
    """Quantidade gravada no evento (\"10.000\", \"10.500,5\" ou \"8000\") → número; None se não der para ler."""
    t = str(v or "").strip()
    if not t or t == "—":
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif t.count(".") >= 1 and all(len(x) == 3 for x in t.split(".")[1:]):
        t = t.replace(".", "")                       # ponto de milhar
    try:
        return float(t)
    except ValueError:
        return None


def calcular(s, u, ate: dt.date | None = None, dono: str = "") -> dict:
    from . import compras_dados as cdd, servico
    from .rotas_familias import _carga
    g = _carga(s)
    if g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    e = g.get_entradas() or {}
    out = servico.calculo_global(g, s)
    hoje = g.data_base
    ate = ate or hoje
    todos = u.perfil in ("ADMIN", "GESTOR", "PCP", "COMPRADOR") or getattr(u, "acesso_geral", False)
    vis = None if todos else {c.nome for c in clientes_permitidos(u, s)}
    cdados = cdd.dados(g)
    ins = {i["codigo"]: i for i in out.get("insumos") or [] if not i.get("ignorado")}
    # necessidade de cada conta até a data (pedidos em aberto, pelo que a linha consome do insumo)
    nec = defaultdict(float)
    nec_depois = defaultdict(float)
    usado_por = defaultdict(list)
    for p in out.get("painel") or []:
        if p.get("situacao") in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
            continue
        quando = _d(p.get("insumos_ate")) or _d(p.get("entrega_considerada"))
        for x in p.get("insumos") or []:
            q = max(0.0, (x.get("saldo_antes") or 0) - (x.get("saldo_apos") or 0))
            if q <= 1e-9:
                continue
            if quando is None or quando <= ate:
                nec[x["codigo"]] += q
            else:
                nec_depois[x["codigo"]] += q
            usado_por[x["codigo"]].append(dict(cliente=p.get("cliente") or "", pedido=(p.get("pedido_cliente") or "").split(" · ")[-1], pa=p["pa"],
                                               precisa_ate=quando.isoformat() if quando else None, quantidade=round(q, 4)))
    # lotes
    lotes = defaultdict(list)
    for l in e.get("estoque_lotes") or []:
        if l.get("situacao") != "DISPONÍVEL" or float(l.get("qtd") or 0) <= 1e-9:
            continue
        lotes[l["conta"]].append(l)
    # preço: último preço de compra conhecido do item
    preco = {}
    for it in {c.split("@")[0] for c in lotes}:
        for h in cdd.historico_item(cdados, it):
            if h.get("preco"):
                preco[it] = float(h["preco"])
                break
    compras = defaultdict(list)
    for c in s.scalars(select(db.CompraDecisao).where(db.CompraDecisao.tipo == "COMPRAR").order_by(db.CompraDecisao.quando)):
        compras[c.conta].append(c)
    pv_ev = defaultdict(list)
    for ev in s.scalars(select(db.PVEvento).order_by(db.PVEvento.quando)):
        pv_ev[(ev.cliente, ev.pedido.split(" · ")[-1] if ev.pedido else "", ev.pa)].append(ev)
    itens = []
    for conta, ls in lotes.items():
        i = ins.get(conta) or {}
        dono_ = i.get("dono") or ls[0].get("dono") or ""
        if dono and dono_ != dono:
            continue
        if vis is not None and dono_ not in vis:
            continue
        fila = sorted(ls, key=lambda l: (l.get("validade") or "9999", l.get("entrada") or "9999", str(l.get("lote") or ""), str(l.get("deposito") or "")))
        resta = nec.get(conta, 0.0)
        lots_out, sobra_total = [], 0.0
        for l in fila:
            q = float(l["qtd"])
            ab = min(q, max(0.0, resta))
            resta -= ab
            saldo = q - ab
            sobra_total += saldo
            ent = _d(l.get("entrada"))
            lots_out.append(dict(lote=l.get("lote") or "", onde=" · ".join(x for x in (l.get("deposito_nome") or "", l.get("posicao") or "") if x),
                                 validade=l.get("validade"), entrada=l.get("entrada"), dias_parado=(hoje - ent).days if ent else None,
                                 estoque=round(q, 4), abatido=round(ab, 4), sem_giro=round(saldo, 4),
                                 status=("Sem necessidade" if nec.get(conta, 0) <= 1e-9 else "Consumido totalmente" if saldo <= 1e-9 else
                                         "Parcialmente consumido" if ab > 1e-9 else "Sobra — necessidade já coberta")))
        if sobra_total <= 1e-6:
            continue
        item = conta.split("@")[0]
        pr = preco.get(item)
        # ------- o porquê
        causas, evid = [], []
        cmp_ = compras.get(conta, [])
        for c in cmp_:
            try:
                dem = json.loads(c.demanda or "[]")
            except ValueError:
                dem = []
            dem_q = sum(float(x.get("quantidade") or 0) for x in dem)
            evid.append(dict(tipo="COMPRA", data=c.quando.date().isoformat() if c.quando else None, texto=(
                f"Comprado {_qbr(c.decidido)} (sugerido {_qbr(c.sugerido)}) de {c.fornecedor or '—'}{(' · PC ' + c.pc) if c.pc else ''}"
                f"{(' · motivo: ' + c.motivo) if c.motivo else ''}. Pedidos que justificaram: "
                + ("; ".join(f"{x.get('cliente')} {str(x.get('pedido') or '').split(' · ')[-1]} ({x.get('pa')}) {_qbr(x.get('quantidade'))}" for x in dem[:8]) or "—"))))
            if c.decidido and c.sugerido and c.decidido > c.sugerido * 1.0001:
                causas.append("COMPRA ACIMA DA SUGESTÃO")
            if (c.sugerido or 0) and dem_q and c.sugerido > dem_q * 1.0001:
                causas.append("COMPRA PELO LOTE MÍNIMO / EMBALAGEM")      # a sugestão já subiu pelo mínimo / embalagem do fornecedor
            for x in dem:
                for ev in pv_ev.get((x.get("cliente") or "", str(x.get("pedido") or "").split(" · ")[-1], x.get("pa") or ""), []):
                    if c.quando and ev.quando and ev.quando < c.quando:
                        continue
                    if ev.evento == "SAIU":
                        causas.append("PEDIDO DE VENDA CANCELADO")
                    elif ev.evento == "QUANTIDADE MUDOU":
                        q_de, q_para = _num_br(ev.de), _num_br(ev.para)
                        if q_de is not None and q_para is not None and q_para < q_de:
                            causas.append("PEDIDO DE VENDA REDUZIDO")
                    elif ev.evento == "DATA MUDOU" and _d(ev.para) and _d(ev.para) > ate:
                        causas.append("PEDIDO DE VENDA ADIADO")
                    evid.append(dict(tipo="PEDIDO DE VENDA", data=ev.quando.date().isoformat() if ev.quando else None,
                                     texto=f"{ev.cliente} {ev.pedido.split(' · ')[-1]} ({ev.pa}): "
                                     + {"SAIU": "saiu da carteira sem faturar (cancelado)", "FATURADO": "faturado"}.get(ev.evento, ev.evento.lower())
                                     + (f" de {ev.de} para {ev.para}" if ev.de or ev.para else "")))
        if nec.get(conta, 0) <= 1e-9 and nec_depois.get(conta, 0) <= 1e-9:
            causas.append("SEM DEMANDA")
        elif nec_depois.get(conta, 0) > 1e-9:
            causas.append("DEMANDA DEPOIS DA DATA")          # ainda vai consumir: os pedidos precisam do material depois da data
        if not cmp_:
            causas.append("COMPRA ANTERIOR AO PORTAL")
        causas = [c for c in CAUSAS if c in causas] or ["OUTRA"]
        for r_ in (cdados.get("recebimentos") or []):
            if r_["item"] == item:
                evid.append(dict(tipo="RECEBIMENTO", data=r_.get("recebida"), texto=f"Recebido {_qbr(r_.get('qtd'))} do PC {r_.get('numero') or '—'} ({r_.get('fornecedor') or '—'})"))
        evid.sort(key=lambda x: x.get("data") or "")
        dias = [l["dias_parado"] for l in lots_out if l["sem_giro"] > 1e-9 and l["dias_parado"] is not None]
        itens.append(dict(conta=conta, item=item, descricao=(i.get("descricao") or "").split(" [estoque ")[0], um=i.get("um") or "", dono=dono_,
                          estoque=round(sum(l["estoque"] for l in lots_out), 4), necessidade_ate=round(nec.get(conta, 0.0), 4),
                          necessidade_depois=round(nec_depois.get(conta, 0.0), 4), sem_giro=round(sobra_total, 4), preco=pr,
                          valor=round(sobra_total * pr, 2) if pr else None, dias_parado=max(dias) if dias else None,
                          causa=causas[0], causas=causas, evidencias=evid[-40:], lotes=lots_out, usado_por=usado_por.get(conta, [])[:30],
                          acao=("Usar nos pedidos que vêm depois da data" if nec_depois.get(conta, 0) > 1e-9 else
                                "Negociar com o cliente (cobrar ou devolver)" if dono_ not in ("", "LIPSON") else
                                "Usar em outro PA / cliente, devolver ao fornecedor ou descartar pela validade")))
    itens.sort(key=lambda x: (-(x["valor"] or 0), -x["sem_giro"]))
    por_causa = defaultdict(lambda: dict(itens=0, valor=0.0))
    for x in itens:
        por_causa[x["causa"]]["itens"] += 1
        por_causa[x["causa"]]["valor"] += x["valor"] or 0
    donos = sorted({(ins.get(c) or {}).get("dono") or "" for c in lotes} - {""})
    if vis is not None:
        donos = [d_ for d_ in donos if d_ in vis]
    return dict(hoje=hoje.isoformat(), ate=ate.isoformat(), dono=dono, donos=donos, itens=itens,
                resumo=dict(itens=len(itens), valor=round(sum(x["valor"] or 0 for x in itens), 2), sem_preco=sum(1 for x in itens if x["valor"] is None),
                            por_causa=[dict(causa=k, **v) for k, v in sorted(por_causa.items(), key=lambda kv: -kv[1]["valor"])]),
                tem_vida_lote=bool(e.get("vida_lote")))


@router.get("/api/sem-giro")
def sem_giro(ate: str = "", dono: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VEEM:
        raise HTTPException(403, "Estoque sem giro: Administrador, Gestor, PCP, Comprador e Planejador.")
    return calcular(s, u, _d(ate), dono)


@router.get("/api/sem-giro/excel")
def excel(ate: str = "", dono: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VEEM:
        raise HTTPException(403, "Estoque sem giro: Administrador, Gestor, PCP, Comprador e Planejador.")
    import openpyxl
    from openpyxl.worksheet.table import Table, TableStyleInfo
    r = calcular(s, u, _d(ate), dono)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Por item"
    ws.append(["Insumo", "Descrição", "UM", "Dono", "Estoque", "Necessidade até a data", "Necessidade depois", "Sem giro", "Preço", "Valor sem giro",
               "Dias parado", "Causa", "Todas as causas", "Ação sugerida", "Histórico (por quê)"])
    for x in r["itens"]:
        ws.append([x["item"], x["descricao"], x["um"], x["dono"], x["estoque"], x["necessidade_ate"], x["necessidade_depois"], x["sem_giro"], x["preco"],
                   x["valor"], x["dias_parado"], x["causa"], ", ".join(x["causas"]), x["acao"],
                   "\n".join(f"{e_['data'] or ''} {e_['tipo']}: {e_['texto']}" for e_ in x["evidencias"])[:32000]])
    if ws.max_row > 1:
        t = Table(displayName="SemGiro", ref=f"A1:O{ws.max_row}")
        t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        ws.add_table(t)
    wl = wb.create_sheet("Por lote")
    wl.append(["Insumo", "Dono", "Lote", "Onde está", "Validade", "Entrada", "Dias parado", "Estoque", "Abatido pela necessidade", "Sem giro", "Status"])
    for x in r["itens"]:
        for l in x["lotes"]:
            wl.append([x["item"], x["dono"], l["lote"], l["onde"], _d(l["validade"]), _d(l["entrada"]), l["dias_parado"], l["estoque"], l["abatido"], l["sem_giro"], l["status"]])
    if wl.max_row > 1:
        t = Table(displayName="SemGiroLotes", ref=f"A1:K{wl.max_row}")
        t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        wl.add_table(t)
        for col in ("E", "F"):
            for cel in wl[col][1:]:
                cel.number_format = "dd/mm/yyyy"
    wr = wb.create_sheet("Resumo por causa")
    wr.append(["Causa", "Itens", "Valor sem giro"])
    for c in r["resumo"]["por_causa"]:
        wr.append([c["causa"], c["itens"], round(c["valor"], 2)])
    lr = wb.create_sheet("Como ler")
    for t in [f"Estoque sem giro até {_d(r['ate']).strftime('%d/%m/%Y')} — data-base {_d(r['hoje']).strftime('%d/%m/%Y')}",
              "Sem giro = o que sobra do estoque depois de abater, lote a lote (validade → entrada → lote), a necessidade dos pedidos de venda em aberto que precisam do material até a data.",
              "Causa = o porquê da sobra, pelas evidências do portal: compra (quantidade, sugerido, motivo e os pedidos que justificaram) e o que aconteceu depois com esses pedidos (cancelado, reduzido, adiado).",
              "COMPRA ANTERIOR AO PORTAL = não há registro do porquê da compra no portal (compra antiga ou feita direto no SAP)."]:
        lr.append([t])
    b = io.BytesIO()
    wb.save(b)
    return Response(b.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="estoque_sem_giro_{r["ate"]}.xlsx"'})


@router.get("/api/sem-giro/dossie")
def dossie(ate: str = "", dono: str = "", itens: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    """PDF para a diretoria: resumo por causa e uma página por item (estoque, lotes, o porquê, linha do tempo, ação sugerida)."""
    if u.perfil not in VEEM:
        raise HTTPException(403, "Estoque sem giro: Administrador, Gestor, PCP, Comprador e Planejador.")
    from . import pdf_simples as P
    r = calcular(s, u, _d(ate), dono)
    sel = {x.strip() for x in itens.split(",") if x.strip()}
    lst = [x for x in r["itens"] if not sel or x["item"] in sel or x["conta"] in sel][:60]
    pdf = P.Pdf()
    W, H = P.A4
    br = lambda v: (f"{v:,.2f}" if isinstance(v, (int, float)) else str(v or "—")).replace(",", "X").replace(".", ",").replace("X", ".")   # noqa: E731
    dbr = lambda v: _d(v).strftime("%d/%m/%Y") if _d(v) else "—"      # noqa: E731
    pag = [0]

    def topo(titulo):
        pag[0] += 1
        if pag[0] > 1:
            pdf.nova_pagina()
        pdf.retangulo(0, H - 8, W, 8, P.VINHO)
        pdf.logo(40, H - 66, 130)
        pdf.texto(W - 40, H - 40, "ESTOQUE SEM GIRO", 14, True, P.VINHO, fonte="F3", alinhar="dir")
        pdf.texto(W - 40, H - 56, titulo, 9, True, P.CINZA, alinhar="dir")
        pdf.linha(40, H - 72, W - 40, H - 72, P.VINHO, 1)
        pdf.texto(40, 28, f"Lipson Indústria Cosmética · sem giro até {dbr(r['ate'])} · data-base {dbr(r['hoje'])}", 7.5, cor=P.CLARO)
        pdf.texto(W - 40, 28, f"página {pag[0]}", 7.5, cor=P.CLARO, alinhar="dir")

    def bloco(y, texto, tam=8.5, largura=95, negrito=False, cor=None):
        for linha in P.quebra(texto, tam, W - 80, negrito):
            if y < 60:
                topo("continuação")
                y = H - 92
            pdf.texto(40, y, linha, tam, negrito, cor or P.TEXTO)
            y -= tam + 3.5
        return y

    topo("Resumo para a diretoria")
    y = H - 96
    y = bloco(y, f"{r['resumo']['itens']} insumo(s) com estoque sem giro até {dbr(r['ate'])} · valor R$ {br(r['resumo']['valor'])}"
                 + (f" ({r['resumo']['sem_preco']} sem preço de compra conhecido)" if r['resumo']['sem_preco'] else "") + (f" · estoque: {dono}" if dono else ""), 11, 80, True, P.VINHO)
    y -= 6
    y = bloco(y, "Sem giro = o que sobra do estoque depois de abater, lote a lote (validade → entrada → lote), a necessidade dos pedidos de venda em aberto até a data. "
                 "A causa vem das evidências do portal: a compra (quantidade, sugerido, motivo e os pedidos que a justificaram) e o que aconteceu depois com esses pedidos.", 8.5, 110)
    y -= 8
    for c in r["resumo"]["por_causa"]:
        y = bloco(y, f"• {c['causa']}: {c['itens']} item(ns) · R$ {br(c['valor'])}", 9.5, 100)
    y -= 8
    y = bloco(y, "Maiores valores", 10, 100, True, P.VINHO)
    for x in r["itens"][:25]:
        y = bloco(y, f"{x['item']} {x['descricao'][:48]} · {x['dono']} · sem giro {br(x['sem_giro'])} {x['um']} · R$ {br(x['valor'])} · {x['causa']}", 8, 120)
    for x in lst:
        topo(f"{x['item']} · {x['dono']}")
        y = H - 96
        y = bloco(y, f"{x['item']} — {x['descricao']}", 11, 80, True, P.VINHO)
        y = bloco(y, f"Estoque {br(x['estoque'])} {x['um']} · necessidade até {dbr(r['ate'])}: {br(x['necessidade_ate'])} · depois: {br(x['necessidade_depois'])} · "
                     f"SEM GIRO {br(x['sem_giro'])} {x['um']} · R$ {br(x['valor'])} · parado há {x['dias_parado'] if x['dias_parado'] is not None else '—'} dia(s)", 9, 105, True)
        y = bloco(y, f"Causa: {', '.join(x['causas'])}", 9.5, 100, True, P.VINHO)
        y = bloco(y, f"Ação sugerida: {x['acao']}", 9, 105)
        y -= 6
        y = bloco(y, "Lotes", 9.5, 100, True)
        for l in x["lotes"]:
            y = bloco(y, f"lote {l['lote'] or '—'} · {l['onde'] or '—'} · validade {dbr(l['validade'])} · entrada {dbr(l['entrada'])} · estoque {br(l['estoque'])} · "
                         f"abatido {br(l['abatido'])} · sem giro {br(l['sem_giro'])} · {l['status']}", 8, 120)
        y -= 6
        y = bloco(y, "Linha do tempo (por quê)", 9.5, 100, True)
        for e_ in x["evidencias"] or [dict(data=None, tipo="—", texto="Sem registro no portal: compra anterior ao portal ou feita direto no SAP.")]:
            y = bloco(y, f"{dbr(e_['data'])} · {e_['tipo']}: {e_['texto']}", 8, 120)
        if x["usado_por"]:
            y -= 6
            y = bloco(y, "Pedidos que ainda usam este insumo", 9.5, 100, True)
            for p in x["usado_por"][:15]:
                y = bloco(y, f"{p['cliente']} {p['pedido']} ({p['pa']}) · precisa até {dbr(p['precisa_ate'])} · {br(p['quantidade'])}", 8, 120)
    return Response(pdf.gerar(), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="dossie_estoque_sem_giro_{r["ate"]}.pdf"'})
