"""VALIDAÇÃO DA CARGA SAP — ferramentas para conferir o cálculo do portal com o SAP e com a planilha GERAL validada.

* conferir um arquivo de carga SAP SEM gravar (erros que impedem / alertas);
* ver a conferência da última carga gravada;
* balanço de um insumo (conta ITEM@DEPÓSITO) em Excel, lote a lote / OP a OP / pedido a pedido, com fórmulas,
  para bater com o SAP (mesmo método do balanco_real_insumo.sql);
* comparar um cliente da carga SAP com a planilha GERAL (procedure SEPARADO_PA) do mesmo cliente.

Só leitura: nada aqui grava no SAP nem altera a carteira.
"""
from __future__ import annotations

import datetime as dt
import io
import unicodedata
import zlib
from collections import defaultdict
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from sqlalchemy import select

from . import carga_sap, db, servico
from .auth import checa_cliente, get_db, usuario_atual
from .importacao import ErroImportacao, ler_arquivos

router = APIRouter()
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
VINHO = "7E3331"


def _baixar(conteudo: bytes, nome: str) -> Response:
    return Response(conteudo, media_type=XLSX, headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
        unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode(), quote(nome))})


def _global(s):
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    if tec is None:
        return None
    return s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1))


def _so_admin(u):
    if u.perfil not in ("ADMIN", "PCP"):
        raise HTTPException(403, "Só o Administrador (ou o PCP) usa as ferramentas de validação da carga SAP.")


# ------------------------------------------------------------------ conferência
@router.post("/api/carga-sap/conferir")
async def conferir(arquivo: UploadFile = File(...), data_base: str = Form(""), u=Depends(usuario_atual)):
    """Confere um arquivo de carga SAP sem gravar nada."""
    conteudo = await arquivo.read()
    hoje = dt.date.fromisoformat(data_base) if data_base else dt.date.today()
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True)
        if not carga_sap.eh_carga_sap(wb):
            return dict(ok=True, carga_sap=False, erros=[], alertas=["Não é uma carga SAP (é uma planilha GERAL/PDV): a conferência vale só para carga SAP."], abas={})
        r = carga_sap.conferir(conteudo, hoje)
    except Exception as e:                       # noqa: BLE001
        return dict(ok=False, carga_sap=True, erros=[f"Não consegui ler o arquivo ({e})."], alertas=[], abas={})
    return dict(r, carga_sap=True)


@router.get("/api/validacao/carga")
def carga(u=Depends(usuario_atual), s=Depends(get_db)):
    g = _global(s)
    if g is None:
        return dict(existe=False)
    e = g.get_entradas()
    quem = s.get(db.Usuario, g.usuario_id)
    res = servico.calculo_global(g, s)
    contas = sorted({(i["codigo"], i["descricao"]) for i in res["insumos"]})
    ids = e.get("clientes_ids") or {}
    clientes = []
    for nome, cid in sorted(ids.items()):
        c = s.get(db.Cliente, cid)
        if c is not None:
            clientes.append(dict(id=cid, nome=c.nome, grupo=c.grupo_economico or ""))
    return dict(existe=True, importacao_id=g.id, data_base=g.data_base.isoformat(), arquivo=g.arquivo_nome,
                importado_por=quem.nome if quem else "", importado_em=g.criado_em.isoformat() if getattr(g, "criado_em", None) else None,
                conferencia=e.get("conferencia"), avisos=(g.avisos or "").split("\n") if g.avisos else [], parametros=e.get("parametros"),
                contas=[dict(codigo=c, descricao=d) for c, d in contas], clientes=clientes, tem_arquivo=g.arquivo is not None)


# ------------------------------------------------------------------ balanço de um insumo
def _aba_tabela(wb, nome, cab, linhas, larguras=None, formatos=None):
    ws = wb.create_sheet(nome)
    ws.append(cab)
    for l in linhas:
        ws.append(l)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=VINHO)
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for i, h in enumerate(cab, 1):
        ws.column_dimensions[get_column_letter(i)].width = (larguras or {}).get(h, max(12, min(40, len(h) + 4)))
        fmt = (formatos or {}).get(h)
        if fmt:
            for row in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                for c in row:
                    c.number_format = fmt
    if not linhas:
        ws.append([None] * len(cab))
    ref = f"A1:{get_column_letter(len(cab))}{ws.max_row}"
    t = Table(displayName=nome.replace(" ", "_").replace("Ç", "C").replace("Ã", "A"), ref=ref)
    t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium9", showRowStripes=True)
    ws.add_table(t)
    ws.freeze_panes = "A2"
    return ws


@router.get("/api/validacao/balanco")
def balanco(codigo: str = Query(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Balanço de uma conta (ITEM@DEPÓSITO) da última carga SAP, em Excel com fórmulas."""
    g = _global(s)
    if g is None or g.arquivo is None:
        raise HTTPException(404, "Não há carga SAP gravada com o arquivo original.")
    e = g.get_entradas()
    try:
        o = carga_sap.converter(zlib.decompress(g.arquivo), g.data_base, rastro=codigo)
    except Exception as ex:                      # noqa: BLE001
        raise HTTPException(400, f"Não consegui reler a carga ({ex}).")
    R = o["_rastro"]
    res = servico.calculo_global(g, s)
    ins = next((i for i in res["insumos"] if i["codigo"] == codigo), None)
    item = codigo.split("@")[0]
    linhas = R["linhas"]
    wb = Workbook()
    ler = wb.active
    ler.title = "COMO LER"
    textos = [
        ("BALANÇO DO INSUMO " + codigo, ""),
        ("O que é", "Tudo o que o portal usou para calcular esta conta, linha a linha, para conferir com o SAP. Mesmo método do balanco_real_insumo.sql: estoque físico − empenho reservado − lote que vence antes do uso = disponível; necessidade = saldo a baixar das OPs + saldo sem OP explodido pela estrutura."),
        ("Carga", f"{g.arquivo_nome} · data-base {g.data_base:%d/%m/%Y}"),
        ("RESUMO", "Os totais são FÓRMULAS sobre as outras abas (SOMASES). A coluna 'Portal' é o número que o portal mostra; 'Confere?' compara os dois."),
        ("ESTOQUE", "Todos os lotes do item no relatório de estoque, em todos os depósitos. 'Conta no portal' = SIM quando o lote entra (depósito que conta, lote não bloqueado e não vencido). 'Conta' = para qual conta (dono do estoque) o lote vai."),
        ("EMPENHO", "Quantidade empenhada para uma OP que o portal reservou para ela (sai do estoque comum e da necessidade daquela OP)."),
        ("NECESSIDADE", "Cada pedaço de necessidade: de qual linha da carteira, de qual OP ou 'sem OP' (explosão da estrutura) e a data em que o insumo precisa estar na fábrica."),
        ("PEDIDOS DE COMPRA", "Pedidos de compra abertos do item (quantidade na unidade de estoque) e para qual conta vão."),
        ("SEMIACABADO", "Só para granel/EI/PI fabricado: quanto da necessidade foi coberto pelo estoque, por OP de semiacabado e quanto explodiu para os componentes."),
    ]
    for k, (a, b) in enumerate(textos, start=1):
        ler.cell(k, 1, a).font = Font(bold=True, size=14 if k == 1 else 11, color=VINHO if k == 1 else None)
        c = ler.cell(k, 2, b)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    ler.column_dimensions["A"].width = 22
    ler.column_dimensions["B"].width = 120

    _aba_tabela(wb, "ESTOQUE", ["Depósito SAP", "Conta", "Lote", "Validade", "Status do lote", "Quantidade SAP", "Quantidade (portal)", "Conta no portal", "Motivo"],
                [[x["deposito"], x["conta"], x["lote"], x["validade"], x["status"], x["sap_quantidade"], x["quantidade"],
                  "SIM" if x["conta_no_portal"] else "NÃO", x["motivo"]] for x in R["estoque"]],
                formatos={"Validade": "dd/mm/yyyy", "Quantidade SAP": "#,##0.000", "Quantidade (portal)": "#,##0.000"})
    _aba_tabela(wb, "EMPENHO", ["OP", "Conta", "Reservado"], [[x["op"], x["conta"], x["reservado"]] for x in R["empenho"]],
                formatos={"Reservado": "#,##0.000"})
    _aba_tabela(wb, "NECESSIDADE", ["Ordem no painel", "Cliente", "Pedido / OP da linha", "PA", "Entrega", "Origem", "Conta", "Precisa até", "Quantidade"],
                [[linhas[x["linha"]]["ordem"], linhas[x["linha"]]["cliente"], linhas[x["linha"]]["pedido"], linhas[x["linha"]]["pa"],
                  linhas[x["linha"]]["entrega"], x["origem"], x["conta"], x["data_nec"], x["quantidade"]] for x in
                 sorted(R["demanda"], key=lambda x: (x["data_nec"] or dt.date.max, x["linha"]))],
                larguras={"Pedido / OP da linha": 30, "Origem": 34},
                formatos={"Entrega": "dd/mm/yyyy", "Precisa até": "dd/mm/yyyy", "Quantidade": "#,##0.000"})
    _aba_tabela(wb, "PEDIDOS DE COMPRA", ["Pedido", "Linha", "Fornecedor", "Depósito SAP", "Conta", "Entrega", "Quantidade", "Conta no portal", "Motivo"],
                [[x["pedido"], x["linha"], x["fornecedor"], x["deposito"], x["conta"], x["data"], x["quantidade"],
                  "SIM" if x["conta_no_portal"] else "NÃO", x["motivo"]] for x in R["compras"]],
                formatos={"Entrega": "dd/mm/yyyy", "Quantidade": "#,##0.000"})
    if R["semi"]:
        _aba_tabela(wb, "SEMIACABADO", ["Ordem no painel", "Pedido / OP da linha", "Origem", "Precisa até", "Necessidade", "Do estoque", "De OP de semiacabado", "Explodido"],
                    [[linhas[x["linha"]]["ordem"], linhas[x["linha"]]["pedido"], x["origem"], x["data_nec"], x["necessidade"], x["do_estoque"],
                      x["de_op_de_semiacabado"], x["explodido"]] for x in R["semi"]],
                    formatos={"Precisa até": "dd/mm/yyyy", "Necessidade": "#,##0.000", "Do estoque": "#,##0.000",
                              "De OP de semiacabado": "#,##0.000", "Explodido": "#,##0.000"})
    rs = wb.create_sheet("RESUMO", 1)
    rs["A1"] = f"Resumo da conta {codigo}"
    rs["A1"].font = Font(bold=True, size=13, color=VINHO)
    rs["A2"] = "Conta"
    rs["B2"] = codigo
    cab = ["Item", "Cálculo (fórmula)", "Portal", "Confere?"]
    for j, h in enumerate(cab, 1):
        c = rs.cell(4, j, h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=VINHO)
    perda = R["perda"]
    linhas_res = [
        ("Estoque que conta (lotes)", '=SUMIFS(ESTOQUE!G:G,ESTOQUE!B:B,$B$2,ESTOQUE!H:H,"SIM")', None),
        ("(−) Empenho reservado para as próprias OPs", "=SUMIFS(EMPENHO!C:C,EMPENHO!B:B,$B$2)", None),
        ("(−) Lote que vence antes de ser usado", perda, None),
        ("Disponível (estoque − empenho − vencido)", "=B5-B6-B7", ins["disponivel"] if ins else None),
        ("Necessidade (OPs + sem OP)", "=SUMIFS(NECESSIDADE!I:I,NECESSIDADE!G:G,$B$2)", ins["necessidade_total"] if ins else None),
        ("Pedidos de compra abertos", '=SUMIFS(\'PEDIDOS DE COMPRA\'!G:G,\'PEDIDOS DE COMPRA\'!E:E,$B$2,\'PEDIDOS DE COMPRA\'!H:H,"SIM")', ins["pedidos_abertos"] if ins else None),
        ("Saldo final (disponível + pedidos − necessidade)", "=B8+B10-B9", ins["saldo_final"] if ins else None),
        ("Comprar (o que falta no total)", "=MAX(0,-B11)", None),
        ("Situação no portal", "", ins["situacao"] if ins else "conta sem necessidade no portal"),
    ]
    for k, (a, f, p) in enumerate(linhas_res, start=5):
        rs.cell(k, 1, a)
        rs.cell(k, 2, f).number_format = "#,##0.000"
        if p is not None:
            rs.cell(k, 3, p)
            if isinstance(p, (int, float)):
                rs.cell(k, 3).number_format = "#,##0.000"
                rs.cell(k, 4, f'=IF(ABS(B{k}-C{k})<0.001,"OK","DIFERENTE")')
    rs.column_dimensions["A"].width = 48
    rs.column_dimensions["B"].width = 20
    rs.column_dimensions["C"].width = 22
    rs.column_dimensions["D"].width = 14
    rs["A16"] = "Observação: no portal o saldo é calculado data a data (extrato); aqui são os totais. Se algum 'Confere?' der DIFERENTE, mande este arquivo."
    rs["A16"].font = Font(italic=True, color="666666")
    buf = io.BytesIO()
    wb.save(buf)
    return _baixar(buf.getvalue(), f"Balanco_{codigo.replace('@', '_')}_{g.data_base:%Y-%m-%d}.xlsx")


# ------------------------------------------------------------------ comparação com a planilha GERAL
def _comparar(lido: dict, out: dict, ignorados: set | None = None) -> dict:
    """GERAL (procedure SEPARADO_PA) × carga SAP do mesmo cliente, por item (o código sem o depósito) e por PA."""
    g = lido["geral"]
    nec_g = defaultdict(float)
    est_g, disp_g, comp_g = {}, {}, {}
    desc = {}
    pa_qtd_g = {}
    nec_pa_g = defaultdict(float)
    for r in g:
        it = r["codigo"]
        desc[it] = r["descricao"]
        nec_g[it] += r["necessidade"] or 0.0
        chave = (it, r.get("deposito") or "")
        est_g[chave] = r.get("estoque") or 0.0
        disp_g[chave] = r.get("disponivel") or 0.0
        comp_g[chave] = r.get("compras") or 0.0
        pa_qtd_g[(r["pa"], r["ordem_pa"])] = r.get("pa_qtde") or 0.0
        nec_pa_g[(r["pa"], it)] += r["necessidade"] or 0.0
    tot = lambda d, it: sum(v for (i, _w), v in d.items() if i == it)
    nec_s = defaultdict(float)
    nec_pa_s = defaultdict(float)
    pa_qtd_s = defaultdict(float)
    tem_op = {}
    contas_do_item = defaultdict(set)
    for p in out["painel"]:
        pa_qtd_s[p["pa"]] += p.get("quantidade") or 0.0
        if "OP " in (p.get("status_producao") or ""):
            tem_op[p["pa"]] = True
        for x in p["insumos"]:
            it = x["codigo"].split("@")[0]
            q = x.get("necessidade") or 0.0
            nec_s[it] += q
            nec_pa_s[(p["pa"], it)] += q
            contas_do_item[it].add(x["codigo"])
    ins = {i["codigo"]: i for i in out["insumos"]}
    ignorados = set(ignorados or ()) | {i["codigo"].split("@")[0] for i in out["insumos"] if i.get("ignorado")}
    for i in out["insumos"]:
        desc.setdefault(i["codigo"].split("@")[0], i["descricao"])
    itens = []
    for it in sorted(set(nec_g) | set(nec_s)):
        disp_s = sum(ins[c]["disponivel"] for c in contas_do_item.get(it, ()) if c in ins)
        pcs_s = sum(ins[c].get("pedidos_abertos") or 0.0 for c in contas_do_item.get(it, ()) if c in ins)
        dn = nec_s.get(it, 0.0) - nec_g.get(it, 0.0)
        obs = []
        if it in ignorados:
            obs.append("não controlado (aba IGNORAR / ajuste): fica fora do cálculo no portal")
            dn = 0.0
        elif abs(dn) > 1e-3:
            if it not in nec_s:
                obs.append("não aparece na carga SAP: coberto por OP já baixada, estoque de semiacabado/PA ou item não empenhável")
            elif it not in nec_g:
                obs.append("só na carga SAP: vem de OP aberta/avulsa ou de semiacabado explodido (a GERAL não tem)")
            elif dn < 0:
                obs.append("SAP menor: a carga SAP desconta o que a OP já baixou, o PA em estoque, o granel/semiacabado em estoque e o empenho")
            else:
                obs.append("SAP maior: conferir estrutura/OP")
        dd = disp_s - tot(disp_g, it)
        if tot(disp_g, it) and abs(disp_s / tot(disp_g, it) - 1000) < 1e-6:
            obs.append("unidade: a GERAL está em milheiro; o portal calcula em unidades (× 1.000)")
        elif abs(dd) > 1e-3 and it in nec_s:
            obs.append("disponível diferente: a GERAL usa os depósitos do cliente da procedure; a carga SAP separa por dono do estoque, tira lote bloqueado/vencido e reserva empenho")
        itens.append(dict(item=it, descricao=desc.get(it, ""), necessidade_geral=round(nec_g.get(it, 0.0), 4), necessidade_sap=round(nec_s.get(it, 0.0), 4),
                          diferenca=round(dn, 4), estoque_geral=round(tot(est_g, it), 4), disponivel_geral=round(tot(disp_g, it), 4),
                          disponivel_sap=round(disp_s, 4), compras_geral=round(tot(comp_g, it), 4), pedidos_sap=round(pcs_s, 4),
                          contas_sap=", ".join(sorted(contas_do_item.get(it, ()))), observacao="; ".join(obs), confere=abs(dn) <= 1e-3))
    qtd_g = defaultdict(float)
    for (pa, _o), q in pa_qtd_g.items():
        qtd_g[pa] += q
    pas = []
    for pa in sorted(set(qtd_g) | set(pa_qtd_s)):
        difs = sorted({it for (p_, it) in set(nec_pa_g) | set(nec_pa_s) if p_ == pa and it not in ignorados
                       and abs(nec_pa_g.get((pa, it), 0) - nec_pa_s.get((pa, it), 0)) > 1e-3})
        pas.append(dict(pa=pa, quantidade_geral=qtd_g.get(pa, 0.0), quantidade_sap=pa_qtd_s.get(pa, 0.0), tem_op=bool(tem_op.get(pa)),
                        insumos_diferentes=", ".join(difs), confere=not difs and abs(qtd_g.get(pa, 0.0) - pa_qtd_s.get(pa, 0.0)) < 1e-3))
    return dict(itens=itens, pas=pas, resumo=dict(itens=len(itens), itens_iguais=sum(1 for x in itens if x["confere"]),
                                                   pas=len(pas), pas_iguais=sum(1 for x in pas if x["confere"])))


@router.post("/api/validacao/comparar")
async def comparar(cliente_id: int = Form(...), arquivos: list[UploadFile] = File(...), formato: str = Form("json"),
                   u=Depends(usuario_atual), s=Depends(get_db)):
    cli = checa_cliente(u, cliente_id, s)
    imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cliente_id).order_by(db.Importacao.id.desc()).limit(1))
    if imp is None or "ref" not in imp.get_entradas():
        raise HTTPException(400, f"{cli.nome} não tem carteira vinda de carga SAP para comparar.")
    conteudos = [(a.filename, await a.read()) for a in arquivos]
    try:
        lido = ler_arquivos(conteudos, imp.data_base)
    except ErroImportacao as e:
        return JSONResponse(status_code=400, content=dict(erro="Não consegui ler a planilha GERAL.", detalhes=e.erros))
    if lido.get("clientes_carga") is not None:
        raise HTTPException(400, "Este arquivo é uma carga SAP. Para comparar, envie a planilha GERAL (resultado da procedure) do cliente.")
    out = servico.resultado(imp, s)
    g_imp, _e, _ids = servico.base_da_carga(imp, s)
    ign = {i["codigo"].split("@")[0] for i in servico.calculo_global(g_imp, s)["insumos"] if i.get("ignorado")}
    r = _comparar(lido, out, ign)
    if formato != "xlsx":
        return dict(r, cliente=cli.nome, data_base=imp.data_base.isoformat())
    wb = Workbook()
    ler = wb.active
    ler.title = "COMO LER"
    for k, (a, b) in enumerate([
        (f"COMPARAÇÃO GERAL × CARGA SAP — {cli.nome}", ""),
        ("O que é", "Compara a planilha GERAL (procedure SEPARADO_PA, validada) com o cálculo do portal pela carga SAP, para o mesmo cliente."),
        ("ITENS", "Por insumo (código sem o depósito): necessidade, estoque/disponível e pedidos de compra dos dois lados, a diferença e a explicação provável."),
        ("PAS", "Por PA: quantidade em carteira dos dois lados e os insumos em que a necessidade é diferente."),
        ("Diferenças esperadas", "A carga SAP desconta o que as OPs já baixaram e o PA em estoque; separa o estoque por dono; tira lote bloqueado/vencido; reserva o empenho para a própria OP; e conta todos os pedidos de compra (a GERAL só os do recebimento -01/-31)."),
    ], start=1):
        ler.cell(k, 1, a).font = Font(bold=True, size=14 if k == 1 else 11, color=VINHO if k == 1 else None)
        ler.cell(k, 2, b).alignment = Alignment(wrap_text=True)
    ler.column_dimensions["A"].width = 26
    ler.column_dimensions["B"].width = 120
    cab = ["Item", "Descrição", "Necessidade GERAL", "Necessidade SAP", "Diferença", "Estoque GERAL", "Disponível GERAL", "Disponível SAP",
           "Compras GERAL", "Pedidos SAP", "Contas SAP", "Confere?", "Explicação provável"]
    ws = _aba_tabela(wb, "ITENS", cab, [[x["item"], x["descricao"], x["necessidade_geral"], x["necessidade_sap"], None, x["estoque_geral"],
                                         x["disponivel_geral"], x["disponivel_sap"], x["compras_geral"], x["pedidos_sap"], x["contas_sap"], None,
                                         x["observacao"]] for x in r["itens"]],
                     larguras={"Descrição": 36, "Contas SAP": 28, "Explicação provável": 60},
                     formatos={h: "#,##0.000" for h in cab[2:10]})
    for k in range(2, ws.max_row + 1):
        ws.cell(k, 5, f"=D{k}-C{k}").number_format = "#,##0.000"
        ws.cell(k, 12, f'=IF(ABS(E{k})<0.001,"SIM","NÃO")')
    cab2 = ["PA", "Quantidade GERAL", "Quantidade SAP", "Tem OP aberta", "Insumos com necessidade diferente", "Confere?"]
    _aba_tabela(wb, "PAS", cab2, [[x["pa"], x["quantidade_geral"], x["quantidade_sap"], "SIM" if x["tem_op"] else "NÃO", x["insumos_diferentes"],
                                   "SIM" if x["confere"] else "NÃO"] for x in r["pas"]], larguras={"Insumos com necessidade diferente": 60})
    buf = io.BytesIO()
    wb.save(buf)
    return _baixar(buf.getvalue(), f"Comparacao_GERAL_x_SAP_{cli.nome.replace(' ', '_')}_{imp.data_base:%Y-%m-%d}.xlsx")
