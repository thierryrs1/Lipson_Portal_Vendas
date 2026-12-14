"""Relatório da carteira para enviar ao CLIENTE (Excel pronto, identidade Lipson).

Mostra só o que interessa ao cliente: situação de cada item, previsão de entrega, o que falta, o que depende dele e o
que foi faturado nos últimos 30 dias. NÃO mostra preço, fornecedor, nº de pedido de compra, outros clientes,
prioridade, ordem de atendimento nem observações internas."""
from __future__ import annotations

import datetime as dt
import io
import os
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

VINHO, VINHO_ESC, CINZA, TEXTO, APOIO = "7E3331", "5E2423", "4F4C4D", "2E2A2A", "7A7476"
FUNDO, ZEBRA, BRANCO = "F7F3F0", "F3ECE8", "FFFFFF"
F_TIT, F_TXT = "Garamond", "Calibri"
LOGO = os.path.join(os.path.dirname(__file__), "static", "logo_lipson.png")

# situação para o cliente → (cor de fundo, cor do texto)
SIT = {
    "APONTADO – AGUARDANDO FATURAMENTO": ("D5E8DC", "1E5C38"),
    "EM PRODUÇÃO": ("D5E8DC", "1E5C38"),
    "MATERIAL COMPLETO – AGUARDANDO PRODUÇÃO": ("E3F0E6", "2E7D4F"),
    "AGUARDANDO INSUMOS JÁ COMPRADOS": ("FBEBD0", "8A5A00"),
    "AGUARDANDO COMPRA DE INSUMOS": ("F6D9D5", "B03A2E"),
    "DEPENDE DE INSUMO DO CLIENTE": ("E8D6D1", VINHO_ESC),
}
SIT_EXPLICA = {
    "APONTADO – AGUARDANDO FATURAMENTO": "A produção foi concluída (OP apontada) e o produto está pronto, aguardando a nota fiscal — veja a data em 'Apontado em'.",
    "EM PRODUÇÃO": "A ordem de produção está em andamento (pesagem, fabricação, envase ou embalagem).",
    "MATERIAL COMPLETO – AGUARDANDO PRODUÇÃO": "Todos os insumos já estão na fábrica; o item aguarda a vez na programação de produção.",
    "AGUARDANDO INSUMOS JÁ COMPRADOS": "Faltam insumos, mas todos já foram comprados; a previsão considera a data de chegada deles.",
    "AGUARDANDO COMPRA DE INSUMOS": "Há insumo que ainda será comprado; a previsão considera a compra imediata e o prazo do fornecedor.",
    "DEPENDE DE INSUMO DO CLIENTE": "Falta insumo de responsabilidade do cliente (estoque do cliente) sem chegada garantida — veja a aba Pendências do cliente.",
}

LINHA = Side(style="thin", color="E2D6D1")
BORDA = Border(left=LINHA, right=LINHA, top=LINHA, bottom=LINHA)


def _d(v):
    if isinstance(v, dt.date):
        return v
    if isinstance(v, str) and len(v) >= 10 and v[4] == "-":
        try:
            return dt.date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def _br(d):
    d = _d(d)
    return d.strftime("%d/%m/%Y") if d else ""


def _ped_cliente(p):
    t = p.get("pedido_cliente") or ""
    return t.split(" · ", 1)[1] if " · " in t else t


def _produto(p):
    t = p.get("descricao_pa") or p.get("produto") or ""
    return re.sub(r"^\[[^\]]*\]\s*", "", t)


def _desc(t):
    return re.sub(r"\s*\[estoque [^\]]*\]\s*$", "", t or "")


def _dono(cod, donos, cliente):
    """'Cliente' quando o insumo está na conta (estoque) do próprio cliente; senão 'Lipson'."""
    d = (donos or {}).get(cod)
    if d is None and "@" in cod:
        return "Lipson" if cod.split("@", 1)[1].upper().startswith("LB") else "Cliente"
    return "Cliente" if d and cliente and d.strip().upper() == cliente.strip().upper() else "Lipson"


def _situacao_insumo(i, hoje):
    falta, pc, comprar = i.get("falta") or 0, i.get("pc_cobre") or 0, i.get("comprar") or 0
    chega = _d(i.get("chega_em"))
    if comprar > 1e-9 and pc > 1e-9:
        return "Parte já comprada, parte a comprar", chega
    if comprar > 1e-9:
        return "A comprar", chega
    if chega and chega < hoje:
        return "Comprado – entrega do fornecedor atrasada (data a confirmar)", None
    return "Comprado – a caminho", chega


def _situacao_linha(p, faltas):
    qtd = p.get("quantidade") or 0
    if p.get("etapa_producao") == "APONTADO" or ((p.get("estoque_pa") or 0) >= qtd - 1e-6 and qtd > 0):
        return "APONTADO – AGUARDANDO FATURAMENTO"
    st = p.get("status_producao") or ""
    if (p.get("op_aberta") or 0) > 1e-9 and any(x in st for x in ("Produção", "Pesagem", "Separação", "Apontado", "Faturamento")):
        return "EM PRODUÇÃO"
    if "SEM PREVISÃO" in (p.get("situacao") or "") and not faltas:
        return "AGUARDANDO COMPRA DE INSUMOS"
    if not faltas or p.get("material_em_casa"):
        return "MATERIAL COMPLETO – AGUARDANDO PRODUÇÃO"
    if any(f["dono"] == "Cliente" and (f["i"].get("comprar") or 0) > 1e-9 for f in faltas):
        return "DEPENDE DE INSUMO DO CLIENTE"
    if any((f["i"].get("comprar") or 0) > 1e-9 for f in faltas):
        return "AGUARDANDO COMPRA DE INSUMOS"
    return "AGUARDANDO INSUMOS JÁ COMPRADOS"


def _msg(p):
    """Mensagem sem o prefixo 'PA - [cliente] produto:' (já está nas colunas)."""
    m = p.get("mensagem") or ""
    return m.split(": ", 1)[1].strip() if ": " in m[:160] else m


def _motivo(p, sit):
    s = p.get("situacao") or ""
    if (p.get("atraso") or 0) <= 0:
        return "No prazo"
    if "PRAZO DE PRODUÇÃO" in s:
        return "O prazo de produção não cabe até a data pedida"
    if "SEM PREVISÃO" in s:
        return "Insumo ainda sem prazo de entrega definido"
    if sit == "DEPENDE DE INSUMO DO CLIENTE":
        return "Aguardando insumo de responsabilidade do cliente"
    if "COMPRAR" in s:
        return "Aguardando compra de insumos"
    return "Aguardando chegada de insumos já comprados"


def _txt_envio(pcs, um, hoje) -> str:
    """'aguardando o envio de X, pedido nº Y, previsto para dd/mm' (industrialização)."""
    if not pcs:
        return "Sem pedido de envio — aguardando o cliente programar o envio"
    out = []
    for pc in sorted(pcs, key=lambda x: x.get("data") or "")[:3]:
        d = _d(pc.get("data"))
        q = f"{pc.get('quantidade') or 0:,.0f}".replace(",", ".")
        out.append(f"aguardando o envio de {q} {um}, pedido nº {pc['numero']}, previsto para {_br(d)}" + (" (atrasado)" if d and d < hoje else ""))
    return "; ".join(out)


# --------------------------------------------------------------------------- montagem dos dados
def montar(out: dict, entradas: dict, cliente: str, hoje: dt.date) -> dict:
    donos = (entradas or {}).get("donos") or {}
    cli_carga = out.get("cliente_carga") or cliente
    itens, faltas_all = [], []
    envio = {}                                   # R7: pedidos de envio do cliente (PC para o cadastro do cliente como fornecedor)
    for pc in (out.get("pedidos") or {}).get("todos") or []:
        if pc.get("envio_cliente") and (pc.get("quantidade") or 0) > 0:
            envio.setdefault(pc["codigo"], []).append(pc)
    for p in out["painel"]:
        if _ped_cliente(p).upper().startswith("OP "):          # OP avulsa (sem pedido do cliente): uso interno
            continue
        faltas = [dict(i=i, dono=_dono(i["codigo"], donos, cli_carga)) for i in p.get("insumos", [])
                  if (i.get("falta") or 0) > 1e-9 and not str(i.get("codigo", "")).upper().startswith("SEM ESTRUTURA")]
        sit = _situacao_linha(p, faltas)
        sem_prev = "SEM PREVISÃO" in (p.get("situacao") or "")
        atraso = max(0, p.get("atraso") or 0)
        itens.append(dict(pedido=_ped_cliente(p), pa=p.get("pa"), produto=_produto(p), quantidade=p.get("quantidade") or 0,
                          entrega=_d(p.get("entrega_pdv") or p.get("entrega_considerada")),
                          previsao=None if sem_prev else _d(p.get("previsao")), sem_previsao=sem_prev,
                          atraso=None if sem_prev else atraso, situacao=sit,
                          motivo="Insumo ainda sem prazo de entrega definido" if sem_prev else _motivo(p, sit), mensagem=_msg(p),
                          apontado_em=_d(p.get("apontado_em")) if sit == "APONTADO – AGUARDANDO FATURAMENTO" else None))
        if sit in ("APONTADO – AGUARDANDO FATURAMENTO", "EM PRODUÇÃO"):
            continue
        for f in faltas:
            i = f["i"]
            txt, chega = _situacao_insumo(i, hoje)
            faltas_all.append(dict(pedido=_ped_cliente(p), pa=p.get("pa"), produto=_produto(p), entrega=itens[-1]["entrega"],
                                   codigo=i["codigo"].split("@")[0], codigo_cliente=i.get("codigo_cliente") or "",
                                   descricao=_desc(i.get("descricao")), um=i.get("um") or "", falta=i.get("falta") or 0,
                                   ate=_d(p.get("insumos_ate")), chega=chega, situacao=txt, dono=f["dono"],
                                   envio=_txt_envio(envio.get(i["codigo"]), i.get("um") or "", hoje) if f["dono"] == "Cliente" else ""))
    itens.sort(key=lambda x: (x["entrega"] or dt.date.max, x["pedido"], x["pa"] or ""))
    faltas_all.sort(key=lambda x: (x["entrega"] or dt.date.max, x["pedido"], x["codigo"]))
    # faturados nos últimos 30 dias (carga SAP)
    desc_pa = {}
    for p in out["painel"]:
        desc_pa[p.get("pa")] = _produto(p)
    entregues = []
    ini = hoje - dt.timedelta(days=30)
    for f in (entradas or {}).get("faturados_linhas") or []:
        if f.get("cliente") != cli_carga:
            continue
        for n in f.get("notas", []):
            d = _d(n.get("data"))
            if d and ini < d <= hoje and (n.get("qtd") or 0) > 0:
                ent = _d(f.get("entrega"))
                pont = "" if not ent else ("No prazo" if d <= ent else f"{(d - ent).days} dia(s) após a data pedida")
                entregues.append(dict(data=d, nf=n.get("numero"), pedido=f.get("ped_lipson"), pa=f.get("pa"),
                                      produto=desc_pa.get(f.get("pa"), ""), pedida=f.get("qtd_pedida") or None,
                                      faturada=n.get("qtd"), entrega=ent, pontualidade=pont))
    entregues.sort(key=lambda x: x["data"], reverse=True)
    return dict(itens=itens, faltas=faltas_all, cliente_faltas=[f for f in faltas_all if f["dono"] == "Cliente"], entregues=entregues)


# --------------------------------------------------------------------------- Excel
def _cab(ws, titulo, cliente, data_base, ultima_col, sub=None, col_t=3):
    ws.sheet_view.showGridLines = False
    for c in range(1, ultima_col + 1):
        for r in range(1, 5):
            ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=BRANCO)
    try:
        from openpyxl.drawing.image import Image as XLImage
        img = XLImage(LOGO)
        img.width, img.height = 150, 44
        ws.add_image(img, "A1")
    except Exception:  # sem Pillow/logo: usa o nome
        ws["A1"] = "LIPSON"
        ws["A1"].font = Font(name=F_TIT, size=20, bold=True, color=VINHO)
    ws.cell(row=1, column=col_t, value=titulo).font = Font(name=F_TIT, size=18, bold=True, color=VINHO)
    ws.cell(row=2, column=col_t, value=f"Cliente: {cliente}").font = Font(name=F_TXT, size=11, bold=True, color=TEXTO)
    ws.cell(row=3, column=col_t, value=sub or f"Posição da carteira em {data_base}").font = Font(name=F_TXT, size=10, color=CINZA)
    for c in range(1, ultima_col + 1):
        ws.cell(row=4, column=c).border = Border(bottom=Side(style="medium", color=VINHO))
    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 17
    ws.row_dimensions[3].height = 15


def _impressao(ws, linha_titulos):
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.6
    if linha_titulos:
        ws.print_title_rows = f"{linha_titulos}:{linha_titulos}"
    ws.oddFooter.left.text = "Lipson Indústria Cosmética"
    ws.oddFooter.left.size = 8
    ws.oddFooter.right.text = "Página &P de &N"
    ws.oddFooter.right.size = 8


def _tabela(ws, nome, hdr, colunas, linhas, cor_sit=None):
    """colunas: (título, chave, largura, formato). Cria uma Tabela do Excel com filtro, cabeçalho vinho e zebra."""
    for j, (t, _, w, _) in enumerate(colunas, start=1):
        c = ws.cell(row=hdr, column=j, value=t)
        c.font = Font(name=F_TXT, bold=True, color=BRANCO, size=10)
        c.fill = PatternFill("solid", fgColor=VINHO)
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        c.border = BORDA
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.row_dimensions[hdr].height = 34
    if not linhas:
        linhas = [{colunas[0][1]: "Nada a mostrar."}]
    for i, r in enumerate(linhas):
        lin = hdr + 1 + i
        zebra = PatternFill("solid", fgColor=ZEBRA if i % 2 else BRANCO)
        for j, (_, k, _, fmt) in enumerate(colunas, start=1):
            v = r.get(k)
            c = ws.cell(row=lin, column=j, value=v)
            c.font = Font(name=F_TXT, size=10, color=TEXTO)
            c.fill = zebra
            c.border = BORDA
            c.alignment = Alignment(vertical="top", wrap_text=isinstance(v, str) and len(v) > 25,
                                    horizontal="center" if fmt in ("data", "int") else None)
            if fmt == "data":
                c.number_format = "DD/MM/YYYY"
            elif fmt == "qtd":
                c.number_format = "#,##0.###"
            elif fmt == "int":
                c.number_format = "0"
        n = 1
        for _, k, w, _ in colunas:
            v = r.get(k)
            if isinstance(v, str):
                n = max(n, sum(-(-max(1, len(parte)) // max(1, int(w * 1.15))) for parte in v.split("\n")))
        ws.row_dimensions[lin].height = max(16, 13.5 * n + 3)
        if cor_sit:
            j, chave = cor_sit
            fundo, txt = SIT.get(r.get(chave), (None, None))
            if fundo:
                c = ws.cell(row=lin, column=j)
                c.fill = PatternFill("solid", fgColor=fundo)
                c.font = Font(name=F_TXT, size=10, bold=True, color=txt)
    ult = hdr + len(linhas)
    ref = f"A{hdr}:{get_column_letter(len(colunas))}{ult}"
    t = Table(displayName=nome, ref=ref)
    t.tableStyleInfo = TableStyleInfo(name="TableStyleLight15", showRowStripes=False)
    ws.add_table(t)
    ws.freeze_panes = ws.cell(row=hdr + 1, column=3)
    return ult


def _resumo(wb, dados, cliente, data_base, n_itens, hoje):
    ws = wb.active
    ws.title = "Resumo"
    _cab(ws, "Posição da carteira de pedidos", cliente, data_base, 8)
    for j, w in enumerate([22, 16, 16, 16, 16, 16, 18, 4], start=1):
        ws.column_dimensions[get_column_letter(j)].width = w
    P = "Pedidos"
    fim = 6 + max(1, n_itens)
    rng = lambda col: f"{P}!${col}$7:${col}${fim}"      # noqa: E731
    sit, atr = rng("I"), rng("H")
    cards = [
        ("Itens em carteira", f"=COUNTA({rng('B')})", "0"),
        ("Quantidade total", f"=SUM({rng('D')})", "#,##0"),
        ("No prazo", f'=COUNTIFS({atr},0)', "0"),
        ("Com atraso previsto", f'=COUNTIFS({atr},">0")', "0"),
        ("Produzidos / em produção", f'=COUNTIFS({sit},"PRODUZIDO*")+COUNTIFS({sit},"EM PRODUÇÃO")', "0"),
        ("Material completo", f'=COUNTIFS({sit},"MATERIAL COMPLETO*")', "0"),
        ("Aguardando insumos", f'=COUNTIFS({sit},"AGUARDANDO*")', "0"),
        ("Dependem do cliente", f'=COUNTIFS({sit},"DEPENDE*")', "0"),
    ]
    r0 = 6
    ws.cell(row=r0, column=1, value="Visão geral").font = Font(name=F_TIT, size=14, bold=True, color=VINHO)
    for n, (rot, f, fmt) in enumerate(cards):
        lin = r0 + 1 + (n // 4) * 3
        col = 1 + (n % 4) * 2
        ws.merge_cells(start_row=lin, start_column=col, end_row=lin, end_column=col + 1)
        ws.merge_cells(start_row=lin + 1, start_column=col, end_row=lin + 1, end_column=col + 1)
        a = ws.cell(row=lin, column=col, value=rot)
        a.font = Font(name=F_TXT, size=9, bold=True, color=CINZA)
        b = ws.cell(row=lin + 1, column=col, value=f)
        b.font = Font(name=F_TIT, size=22, bold=True, color=VINHO if n in (3, 7) else TEXTO)
        b.number_format = fmt
        for rr in (lin, lin + 1):
            for cc in (col, col + 1):
                ws.cell(row=rr, column=cc).fill = PatternFill("solid", fgColor=FUNDO)
            ws.cell(row=rr, column=col).border = Border(left=Side(style="thick", color=VINHO))
            ws.cell(row=rr, column=col).alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[lin + 1].height = 32
    # quadro por mês de entrega
    r = r0 + 8
    ws.cell(row=r, column=1, value="Por mês de entrega solicitada").font = Font(name=F_TIT, size=14, bold=True, color=VINHO)
    hdr = r + 1
    tit = ["Mês de entrega", "Itens", "Quantidade", "No prazo", "Com atraso", "Maior atraso (dias)", "Última previsão"]
    for j, t in enumerate(tit, start=1):
        c = ws.cell(row=hdr, column=j, value=t)
        c.font = Font(name=F_TXT, bold=True, color=BRANCO, size=10)
        c.fill = PatternFill("solid", fgColor=VINHO)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[hdr].height = 30
    meses = sorted({dt.date(x["entrega"].year, x["entrega"].month, 1) for x in dados["itens"] if x["entrega"]})
    ent, qtd, prev = rng("E"), rng("D"), rng("F")
    for k, m in enumerate(meses):
        lin = hdr + 1 + k
        a = f"$A{lin}"
        cond = f'{ent},">="&{a},{ent},"<="&EOMONTH({a},0)'
        vals = [m, f"=COUNTIFS({cond})", f"=SUMIFS({qtd},{cond})", f"=COUNTIFS({cond},{atr},0)", f'=COUNTIFS({cond},{atr},">0")',
                f"=_xlfn.MAXIFS({atr},{cond})", f"=_xlfn.MAXIFS({prev},{cond})"]
        fmts = ["mmm/yyyy", "0", "#,##0", "0", "0", "0", "DD/MM/YYYY"]
        for j, (v, fm) in enumerate(zip(vals, fmts), start=1):
            c = ws.cell(row=lin, column=j, value=v)
            c.number_format = fm
            c.font = Font(name=F_TXT, size=10, color=TEXTO, bold=(j == 1))
            c.fill = PatternFill("solid", fgColor=ZEBRA if k % 2 else BRANCO)
            c.alignment = Alignment(horizontal="center")
            c.border = BORDA
    lin = hdr + 1 + len(meses)
    tot = [("Total", None), (f"=SUM(B{hdr + 1}:B{lin - 1})", "0"), (f"=SUM(C{hdr + 1}:C{lin - 1})", "#,##0"),
           (f"=SUM(D{hdr + 1}:D{lin - 1})", "0"), (f"=SUM(E{hdr + 1}:E{lin - 1})", "0"), (f"=MAX(F{hdr + 1}:F{lin - 1})", "0"),
           (f"=MAX(G{hdr + 1}:G{lin - 1})", "DD/MM/YYYY")]
    for j, (v, fm) in enumerate(tot, start=1):
        c = ws.cell(row=lin, column=j, value=v)
        c.font = Font(name=F_TXT, size=10, bold=True, color=BRANCO)
        c.fill = PatternFill("solid", fgColor=CINZA)
        c.alignment = Alignment(horizontal="center")
        if fm:
            c.number_format = fm
    r = lin + 2
    ws.cell(row=r, column=1, value="Abas deste arquivo").font = Font(name=F_TIT, size=14, bold=True, color=VINHO)
    abas = [("Pedidos", "um item por linha: situação, previsão de entrega, atraso e mensagem."),
            ("O que falta", "insumo a insumo do que ainda falta para cada item, com a previsão de chegada."),
            ("Pendências do cliente", f"insumos do estoque do cliente que estão faltando ({len(dados['cliente_faltas'])})."),
            ("Entregues (30 dias)", f"notas fiscais emitidas nos últimos 30 dias ({len(dados['entregues'])})."),
            ("Como ler", "explicação de cada coluna e de cada situação.")]
    for k, (a, t) in enumerate(abas, start=1):
        ws.cell(row=r + k, column=1, value=a).font = Font(name=F_TXT, size=10, bold=True, color=VINHO)
        ws.cell(row=r + k, column=2, value=t).font = Font(name=F_TXT, size=10, color=TEXTO)
    ws.cell(row=r + len(abas) + 2, column=1,
            value=f"Previsões calculadas com a posição de {data_base}; podem mudar conforme chegada de insumos e programação de produção.").font = \
        Font(name=F_TXT, size=9, italic=True, color=APOIO)
    _impressao(ws, None)
    ws.page_setup.orientation = "portrait"


def gerar(out: dict, entradas: dict, cliente: str, data_base: dt.date, hoje: dt.date | None = None) -> bytes:
    hoje = hoje or data_base
    dados = montar(out, entradas, cliente, hoje)
    db_txt = data_base.strftime("%d/%m/%Y")
    wb = Workbook()
    _resumo(wb, dados, cliente, db_txt, len(dados["itens"]), hoje)

    ws = wb.create_sheet("Pedidos")
    cols = [("Pedido do cliente", "pedido", 14, None), ("Código Lipson", "pa", 13, None), ("Produto", "produto", 40, None), ("Quantidade", "quantidade", 12, "qtd"), ("Entrega solicitada", "entrega", 12, "data"),
            ("Previsão de entrega Lipson", "previsao", 13, "data"), ("Prazo", "prazo", 15, None), ("Atraso (dias)", "atraso", 9, "int"),
            ("Situação", "situacao", 30, None), ("Apontado em", "apontado_em", 12, "data"), ("Motivo", "motivo", 30, None), ("Mensagem", "mensagem", 62, None)]
    lin = [dict(x, previsao=x["previsao"] or ("Sem previsão" if x["sem_previsao"] else None),
                prazo="Sem previsão" if x["sem_previsao"] else ("No prazo" if x["atraso"] <= 0 else "Com atraso")) for x in dados["itens"]]
    _cab(ws, "Pedidos em carteira", cliente, db_txt, len(cols))
    ws.cell(row=5, column=1, value="Um item por linha, na ordem da entrega solicitada. Use os filtros do cabeçalho para ver um pedido ou uma situação.") \
        .font = Font(name=F_TXT, size=9, italic=True, color=APOIO)
    _tabela(ws, "Pedidos", 6, cols, lin, cor_sit=(9, "situacao"))
    for i, x in enumerate(lin):
        if x["sem_previsao"] or x["atraso"] > 0:
            ws.cell(row=7 + i, column=7).font = Font(name=F_TXT, size=10, bold=True, color="B03A2E")
            ws.cell(row=7 + i, column=8).font = Font(name=F_TXT, size=10, bold=True, color="B03A2E")
        else:
            ws.cell(row=7 + i, column=7).font = Font(name=F_TXT, size=10, bold=True, color="2E7D4F")
    _impressao(ws, 6)

    ws = wb.create_sheet("O que falta")
    cols = [("Pedido do cliente", "pedido", 14, None), ("Código do produto", "pa", 13, None), ("Produto", "produto", 32, None),
            ("Entrega solicitada", "entrega", 12, "data"), ("Código Lipson do insumo", "codigo", 14, None),
            ("Código do cliente do insumo", "codigo_cliente", 14, None), ("Insumo", "descricao", 34, None), ("UM", "um", 6, None),
            ("Quantidade em falta", "falta", 12, "qtd"), ("Precisa chegar até", "ate", 12, "data"),
            ("Previsão de chegada", "chega", 12, "data"), ("Situação do insumo", "situacao", 30, None), ("Responsável", "dono", 12, None)]
    _cab(ws, "O que falta para completar cada item", cliente, db_txt, len(cols))
    ws.cell(row=5, column=1, value="Um insumo por linha. Itens já produzidos ou em produção não aparecem. Responsável = de quem é o estoque do insumo.") \
        .font = Font(name=F_TXT, size=9, italic=True, color=APOIO)
    _tabela(ws, "OQueFalta", 6, cols, dados["faltas"])
    _impressao(ws, 6)

    ws = wb.create_sheet("Pendências do cliente")
    cols = [("Código Lipson do insumo", "codigo", 14, None), ("Código do cliente do insumo", "codigo_cliente", 14, None),
            ("Insumo", "descricao", 36, None), ("UM", "um", 6, None), ("Quantidade em falta", "falta", 12, "qtd"),
            ("Precisa chegar até", "ate", 12, "data"), ("Previsão de chegada", "chega", 12, "data"), ("Situação", "situacao", 30, None),
            ("Pedido de envio / previsão", "envio", 46, None), ("Para o pedido", "pedido", 14, None), ("Produto", "produto", 32, None)]
    _cab(ws, "Pendências do cliente", cliente, db_txt, len(cols),
         sub="Insumos do estoque do cliente que faltam para os pedidos — ordenados pela data em que precisam chegar")
    ws.cell(row=5, column=1, value="Sem esses insumos na data indicada, a entrega do pedido fica atrasada.").font = \
        Font(name=F_TXT, size=9, italic=True, color=APOIO)
    _tabela(ws, "PendenciasCliente", 6, cols, sorted(dados["cliente_faltas"], key=lambda x: (x["ate"] or dt.date.max, x["codigo"])))
    _impressao(ws, 6)

    ws = wb.create_sheet("Entregues (30 dias)")
    cols = [("Data da nota fiscal", "data", 12, "data"), ("Nota fiscal", "nf", 11, None), ("Pedido Lipson", "pedido", 11, None),
            ("Código Lipson", "pa", 13, None), ("Produto", "produto", 36, None), ("Quantidade pedida", "pedida", 12, "qtd"),
            ("Quantidade faturada", "faturada", 12, "qtd"), ("Entrega solicitada", "entrega", 12, "data"), ("Pontualidade", "pontualidade", 22, None)]
    _cab(ws, "Entregues nos últimos 30 dias", cliente, db_txt, len(cols),
         sub=f"Notas fiscais de {_br(hoje - dt.timedelta(days=29))} a {db_txt}")
    _tabela(ws, "Entregues", 6, cols, dados["entregues"])
    _impressao(ws, 6)

    ws = wb.create_sheet("Como ler")
    _cab(ws, "Como ler este relatório", cliente, db_txt, 2, col_t=2)
    ws.column_dimensions["A"].width = 40
    ws.column_dimensions["B"].width = 95
    r = 6
    blocos = [("Situação do item", [(k, SIT_EXPLICA[k]) for k in SIT]),
              ("Colunas da aba Pedidos", [
                  ("Entrega solicitada", "Data de entrega do pedido do cliente."),
                  ("Previsão de entrega Lipson", "Data em que prevemos entregar, considerando a chegada dos insumos e o prazo de produção."),
                  ("Prazo / Atraso (dias)", "No prazo quando a previsão é igual ou anterior à entrega solicitada; senão, os dias de atraso previstos."),
                  ("Motivo", "Principal razão do atraso, quando houver."),
                  ("Mensagem", "Resumo do item em uma frase.")]),
              ("Aba O que falta", [
                  ("Precisa chegar até", "Data em que o insumo precisa estar na fábrica para manter a previsão (entrega menos o prazo de produção)."),
                  ("Previsão de chegada", "Data prevista de chegada do insumo. Em insumos a comprar, considera a compra imediata e o prazo do fornecedor."),
                  ("Responsável", "Lipson = insumo comprado pela Lipson; Cliente = insumo do estoque do cliente.")]),
              ("Observação", [("Data-base", f"Todas as previsões foram calculadas com a posição de {db_txt} e podem mudar conforme a "
                                             "chegada dos insumos e a programação de produção.")])]
    for titulo, itens in blocos:
        ws.cell(row=r, column=1, value=titulo).font = Font(name=F_TIT, size=14, bold=True, color=VINHO)
        r += 1
        for k, (a, b) in enumerate(itens):
            ca = ws.cell(row=r, column=1, value=a)
            cb = ws.cell(row=r, column=2, value=b)
            fundo, txt = SIT.get(a, (FUNDO if k % 2 == 0 else BRANCO, VINHO))
            ca.fill = PatternFill("solid", fgColor=fundo)
            ca.font = Font(name=F_TXT, size=10, bold=True, color=txt)
            cb.font = Font(name=F_TXT, size=10, color=TEXTO)
            cb.alignment = ca.alignment = Alignment(wrap_text=True, vertical="center")
            ca.border = cb.border = BORDA
            ws.row_dimensions[r].height = 30
            r += 1
        r += 1
    _impressao(ws, None)
    ws.page_setup.orientation = "portrait"

    wb.calculation.fullCalcOnLoad = True
    wb.active = 0
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
