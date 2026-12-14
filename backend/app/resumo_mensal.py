"""RESUMO DE INSUMOS POR MÊS — quanto cada insumo precisa (ou falta, ou falta comprar) em cada mês.

base="necessidade": mês da data em que o insumo precisa estar disponível (entrega − prazo de produção) — igual à
                    aba RESUMO POR MÊS da planilha v13.
base="entrega":     mês da entrega considerada do PA.
valor: "necessidade" (padrão — consumo do mês, todos os insumos; laranja = mês com falta) ou "falta_estoque" (igual à aba da planilha v13: necessidade do mês menos o estoque de hoje, usado primeiro
       nos meses mais antigos; pedidos em aberto NÃO entram), "necessidade" (consumo bruto), "falta" (falta nas datas,
       contando pedidos que chegam a tempo) ou "comprar" (falta sem nenhum pedido de compra)."""
from __future__ import annotations

import datetime as dt
import io

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import limpa
from . import db, servico
from .auth import checa_cliente, get_db, usuario_atual
from .motor.core import SEM_PREVISAO, serial_to_date

router = APIRouter()
VALORES = {"necessidade": ("Necessidade do mês (todos os insumos)", "nec"), "falta_estoque": ("Falta (necessidade − estoque)", "nec"),
           "falta": ("Falta contando pedidos que chegam a tempo", "n"), "comprar": ("Falta comprar (sem nenhum pedido)", "ae")}
BASES = {"necessidade": "mês em que o insumo precisa estar disponível (entrega − prazo de produção)",
         "entrega": "mês da entrega do PA"}
MESES = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]


def _mes(n) -> str | None:
    if n is None or n >= SEM_PREVISAO:
        return None
    d = serial_to_date(n)
    return f"{d.year:04d}-{d.month:02d}"


def rotulo_mes(m: str) -> str:
    return f"{MESES[int(m[5:7]) - 1]}/{m[2:4]}"


def _desconta_estoque(d: dict, estoque: float) -> dict:
    """Falta de cada mês = necessidade acumulada − estoque (o estoque cobre primeiro os meses mais antigos; 'sem data' por último).
    Estoque negativo (SAP) aumenta a falta do 1º mês — igual à planilha."""
    acum, ant, meses = 0.0, 0.0, {}
    for m in sorted(d["meses"]):
        acum += d["meses"][m]
        f = max(0.0, acum - estoque)
        if f - ant > 1e-9:
            meses[m] = f - ant
        ant = f
    acum += d["sem_data"]
    return {"meses": meses, "sem_data": max(0.0, max(0.0, acum - estoque) - ant)}


def calcular(out: dict, base: str = "necessidade", valor: str = "falta_estoque") -> dict:
    res = out["_res"]
    campo = VALORES[valor][1]
    por_cod: dict[str, dict] = {}
    meses = set()
    # visão de UM cliente (carga SAP global): necessidade e falta só das linhas DELE (revisão de cálculos 03/12/2026: antes
    # apareciam as faltas de todos os clientes). A "falta descontando estoque" continua sobre o estoque e a necessidade de
    # todos os que usam o insumo (estoque Lipson compartilhado) — e a tela diz isso.
    ordens = out.get("_ordens")
    so_cli = bool(ordens) and valor != "falta_estoque"
    for c in res.calc:
        q = getattr(c, campo)
        if not q or c.ignorado or c.pa_linha.fora:
            continue
        if so_cli and c.pa_linha.ordem not in ordens:
            continue
        m = _mes(c.data_nec) if base == "necessidade" else _mes(c.pa_linha.entrega)
        d = por_cod.setdefault(c.g.codigo, {"meses": {}, "sem_data": 0.0})
        if m is None:
            d["sem_data"] += q
        else:
            d["meses"][m] = d["meses"].get(m, 0.0) + q
            meses.add(m)
    meses = sorted(meses)
    linhas = []
    for i in out["insumos"]:
        if i["ignorado"]:
            continue
        d = por_cod.get(i["codigo"], {"meses": {}, "sem_data": 0.0})
        fe = _desconta_estoque(d, i["disponivel"])          # falta descontando estoque (marca os meses com falta)
        if valor == "falta_estoque":
            d = fe
        tot = sum(d["meses"].values()) + d["sem_data"]
        linhas.append(dict(codigo=i["codigo"], codigo_cliente=i.get("codigo_cliente") or "", descricao=i["descricao"], um=i["um"],
                           situacao=(i["situacao"].replace("COMPRAR", "CLIENTE ENVIAR") if i.get("envio_cliente") else i["situacao"]),
                           disponivel=i["disponivel"], pedidos=i["pedidos_abertos"], necessidade_total=i["necessidade_total"],
                           saldo_final=i["saldo_final"], comprar_total=i["comprar_total"], lead_time=i["lead_time"],
                           meses={m: round(v, 6) for m, v in d["meses"].items()}, sem_data=round(d["sem_data"], 6), total=round(tot, 6),
                           meses_falta=sorted(m for m, v in fe["meses"].items() if v > 1e-9), sem_data_falta=fe["sem_data"] > 1e-9))
    if so_cli:
        linhas = [l for l in linhas if l["total"] > 1e-9]
    return dict(base=base, valor=valor, meses=meses, linhas=linhas,
                escopo=("só os pedidos deste cliente" if so_cli else
                        "estoque e necessidade de todos os clientes que usam o insumo (estoque compartilhado)" if ordens else "toda a carteira"),
                insumos_por_mes={m: sum(1 for l in linhas if l["meses"].get(m)) for m in meses})


def _resumo(iid, u, s, base, valor):
    if base not in BASES or valor not in VALORES:
        raise HTTPException(400, "Parâmetro inválido.")
    if iid == 0:                                    # "Todos os meus clientes"
        from .main import _todos
        imp = _todos(u, s)
        return imp, servico.resultado(imp, s, None), None
    imp = s.get(db.Importacao, iid)
    if not imp:
        raise HTTPException(404, "Importação não encontrada.")
    checa_cliente(u, imp.cliente_id, s)
    from .simulacao import ops_de
    ult = s.query(db.Importacao.id).filter(db.Importacao.cliente_id == imp.cliente_id).order_by(db.Importacao.id.desc()).first()
    ops = ops_de(u, imp.cliente_id, s) if ult and ult[0] == imp.id else None
    out = servico.resultado(imp, s, ops)
    return imp, out, ops


@router.get("/api/importacoes/{iid}/resumo-mensal")
def resumo(iid: int, base: str = Query("necessidade"), valor: str = Query("necessidade"),
           u=Depends(usuario_atual), s=Depends(get_db)):
    _, out, _ = _resumo(iid, u, s, base, valor)
    return calcular(out, base, valor)


# ------------------------------------------------------------------ Excel formatado
AZUL = PatternFill("solid", fgColor="7E3331")
LARANJA = PatternFill("solid", fgColor="FCE4D6")
VERMELHO = PatternFill("solid", fgColor="FFC7CE")
ZEBRA = PatternFill("solid", fgColor="F3ECE8")
FINO = Side(style="thin", color="D9D9D9")
BORDA = Border(left=FINO, right=FINO, top=FINO, bottom=FINO)
NUM = '#,##0;-#,##0;""'
NUM3 = '#,##0.000;-#,##0.000;""'


def _aba(wb, titulo, cliente, data_base, base, valor, dados, primeira=False):
    ws = wb.active if primeira else wb.create_sheet()
    ws.title = titulo[:31]
    ws.sheet_view.showGridLines = False
    meses = dados["meses"]
    fixos = [("Código", 13), ("Código do cliente", 14), ("Descrição", 40), ("UM", 6), ("Situação", 26), ("Disponível hoje", 13), ("Pedidos em aberto", 13),
             ("Necessidade total", 13), ("Saldo final", 13), ("Comprar (total)", 13)]
    ncol = len(fixos) + len(meses) + 2
    ws["B2"] = f"RESUMO DE INSUMOS POR MÊS — {VALORES[valor][0].upper()}"
    ws["B2"].font = Font(size=15, bold=True, color="7E3331")
    ws["B3"] = (f"Cliente: {cliente}   |   Carteira de {data_base}   |   Mês = {BASES[base]}   |   "
                f"Exportado em {dt.datetime.now():%d/%m/%Y %H:%M}")
    ws["B3"].font = Font(size=9, color="595959")
    expl = {"falta_estoque": "quanto FALTA do insumo em cada mês: necessidade do mês menos o estoque de hoje (o estoque cobre primeiro os meses mais antigos). Os pedidos em aberto NÃO entram na conta — estão nas colunas ao lado só como informação.",
            "necessidade": "quanto os PAs da carteira consomem do insumo em cada mês — todos os insumos (sem descontar estoque nem pedidos).",
            "falta": "quanto falta em cada mês descontando o estoque E os pedidos que chegam até a data (pedido que chega depois não conta).",
            "comprar": "quanto falta em cada mês SEM pedido de compra que cubra — é o que precisa ser comprado."}[valor]
    ws["B4"] = ("Como ler: uma linha por insumo (maior falta primeiro); cada coluna de mês mostra " + expl +
                (" Células laranja = mês com FALTA (necessidade acumulada maior que o estoque de hoje)." if valor == "necessidade" else " Células laranja = mês com quantidade.") +
                " Saldo final = disponível + pedidos − necessidade (negativo em vermelho = falta comprar).")
    ws["B4"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=4, start_column=2, end_row=4, end_column=1 + ncol)
    ws.row_dimensions[4].height = 32
    ws.column_dimensions["A"].width = 2
    H = 6
    cab = [t for t, _ in fixos] + [rotulo_mes(m) for m in meses] + ["Sem data de entrega", "Total"]
    for j, t in enumerate(cab, start=2):
        c = ws.cell(row=H, column=j, value=t)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = AZUL
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDA
        ws.column_dimensions[get_column_letter(j)].width = fixos[j - 2][1] if j - 2 < len(fixos) else 11
    ws.row_dimensions[H].height = 34
    # linha de contagem acima do cabeçalho
    ws.cell(row=H - 1, column=len(fixos) + 1, value="Insumos no mês →").font = Font(size=9, italic=True, color="595959")
    for k, m in enumerate(meses):
        c = ws.cell(row=H - 1, column=len(fixos) + 2 + k, value=dados["insumos_por_mes"].get(m, 0))
        c.font = Font(size=9, bold=True, color="7E3331")
        c.alignment = Alignment(horizontal="center")
    r = H
    for r, l in enumerate(dados["linhas"], start=H + 1):
        vals = [limpa.item(l["codigo"]), l["codigo_cliente"] or None, limpa.texto(l["descricao"]), l["um"], l["situacao"], l["disponivel"], l["pedidos"], l["necessidade_total"],
                l["saldo_final"], l["comprar_total"]] + [l["meses"].get(m) for m in meses] + [l["sem_data"] or None, l["total"] or None]
        for j, v in enumerate(vals, start=2):
            c = ws.cell(row=r, column=j, value=v)
            c.border = BORDA
            if (r - H) % 2 == 0:
                c.fill = ZEBRA
            if isinstance(v, (int, float)):
                c.number_format = NUM3 if abs(v - round(v)) > 1e-9 else NUM
                c.alignment = Alignment(horizontal="right", vertical="center")
            else:
                c.alignment = Alignment(vertical="center", wrap_text=(j == 4))
        ws.cell(row=r, column=2).font = Font(name="Consolas", size=10)
        ws.cell(row=r, column=10).font = Font(bold=True, color="C00000" if (l["saldo_final"] or 0) < 0 else "000000")
        ws.cell(row=r, column=11).font = Font(bold=True, color="C00000")
        ws.cell(row=r, column=2 + len(cab) - 1).font = Font(bold=True)
        if valor == "necessidade":                         # laranja = mês com falta (igual à planilha)
            for k, m in enumerate(meses):
                if m in l["meses_falta"]:
                    ws.cell(row=r, column=2 + len(fixos) + k).fill = LARANJA
            if l["sem_data_falta"]:
                ws.cell(row=r, column=2 + len(fixos) + len(meses)).fill = LARANJA
    if dados["linhas"] and valor != "necessidade":
        p1, p2 = get_column_letter(2 + len(fixos)), get_column_letter(1 + len(cab) - 1)
        rng = f"{p1}{H + 1}:{p2}{r}"
        ws.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], fill=LARANJA if valor in ("necessidade", "falta_estoque") else VERMELHO))
    ws.freeze_panes = ws.cell(row=H + 1, column=5)
    ws.auto_filter.ref = f"B{H}:{get_column_letter(1 + len(cab))}{max(r, H + 1)}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = f"{H}:{H}"


@router.get("/api/importacoes/{iid}/exportar-resumo-mensal")
def exportar(iid: int, base: str = Query("necessidade"), u=Depends(usuario_atual), s=Depends(get_db)):
    imp, out, ops = _resumo(iid, u, s, base, "falta_estoque")
    cli = s.get(db.Cliente, imp.cliente_id)
    wb = Workbook()
    data_base = imp.data_base.strftime("%d/%m/%Y")
    for k, (v, nome) in enumerate((("necessidade", "Necessidade por mês"), ("falta_estoque", "Falta por mês"),
                                   ("falta", "Falta contando pedidos"), ("comprar", "Comprar por mês"))):
        _aba(wb, nome + (" (SIMULAÇÃO)" if ops is not None else ""), cli.nome, data_base, base, v, calcular(out, base, v), primeira=k == 0)
    buf = io.BytesIO()
    wb.save(buf)
    from urllib.parse import quote
    import unicodedata
    nome = f"Resumo_insumos_por_mes_{cli.nome.replace(' ', '_')}_{imp.data_base:%Y-%m-%d}.xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                        unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode(), quote(nome))})
