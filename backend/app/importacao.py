"""Leitura e conferência do Excel importado (GERAL da procedure + PDV do cliente).

Aceita: 1 arquivo com as abas GERAL (ou DADOS) e PDV — inclusive a própria planilha
GESTAO_PEDIDOS — ou 2 arquivos separados. As abas são reconhecidas pelo cabeçalho.
"""
from __future__ import annotations

import datetime as dt
import io
import re
import unicodedata

import openpyxl

from . import carga_sap
from .motor.core import parse_detalhes

GERAL_COLS = ["PA", "PA Descrição", "PA Qtde", "Ordem PA", "Grupo Economico", "Código", "Descrição", "UM",
              "Depósito", "Necessidade", "Estoque", "Empenho", "Disponível", "Saldo/Falta", "Compras",
              "Detalhes de Compras", "Usado Em"]
GERAL_CAMPOS = ["pa", "pa_desc", "pa_qtde", "ordem_pa", "grupo", "codigo", "descricao", "um", "deposito",
                "necessidade", "estoque", "empenho", "disponivel", "saldo_falta", "compras", "detalhes_compras",
                "usado_em"]
GERAL_NUM = {"pa_qtde", "necessidade", "estoque", "empenho", "disponivel", "saldo_falta", "compras"}
PDV_COLS = ["Nº Pedido Cliente", "PA (Cód. Lipson)", "Descrição", "Quantidade", "Data de Entrega"]


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


_GERAL_N = [_norm(c) for c in GERAL_COLS]
_PDV_N = ["npedidocliente", "pacodlipson", "descricao", "quantidade", "datadeentrega"]


class ErroImportacao(Exception):
    def __init__(self, erros: list[str]):
        super().__init__("; ".join(erros))
        self.erros = erros


def _num(v, campo, linha, erros):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    try:
        if "," in s:                      # 1.234,56 (pt-BR)
            s = s.replace(".", "").replace(",", ".")
        return float(s)
    except ValueError:
        erros.append(f"Linha {linha}: '{campo}' não é número ({v!r}).")
        return 0.0


def _data(v, linha, erros):
    if v in (None, ""):
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, (int, float)):           # serial do Excel
        return dt.date(1899, 12, 30) + dt.timedelta(days=int(v))
    s = str(v).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    erros.append(f"PDV linha {linha}: data de entrega inválida ({v!r}). Use dd/mm/aaaa.")
    return None


def _acha_abas(arquivos: list[tuple[str, bytes]]):
    geral = pdv = lt = ign = None
    for nome, conteudo in arquivos:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
        except Exception:
            raise ErroImportacao([f"O arquivo '{nome}' não é um Excel (.xlsx) válido."])
        for ws in wb.worksheets:
            hdr = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
            if not hdr:
                continue
            hn = [_norm(h) for h in hdr]
            if geral is None and hn[:16] == _GERAL_N[:16]:
                geral = (nome, ws.title, ws)
            elif pdv is None and len(hn) >= 5 and hn[1] in ("pacodlipson", "pa") and hn[4].startswith("data"):
                pdv = (nome, ws.title, ws)
            elif lt is None and len(hn) >= 2 and hn[0].startswith("codigo") and hn[1].startswith("leadtime"):
                lt = (nome, ws.title, ws)
            elif ign is None and hn and hn[0].startswith("codigonaocontrolado"):
                ign = (nome, ws.title, ws)
    return geral, pdv, lt, ign


def ler_arquivos(arquivos: list[tuple[str, bytes]], hoje: dt.date | None = None) -> dict:
    """Retorna {'geral': [...], 'pdv': [...], 'avisos': [...], 'origem': str}. Levanta ErroImportacao."""
    # Carga SAP (abas das consultas do SAP, todos os clientes juntos): converte para o mesmo formato
    if len(arquivos) == 1:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(arquivos[0][1]), read_only=True)
            sap = carga_sap.eh_carga_sap(wb)
        except Exception:
            sap = False
        if sap:
            try:
                conf = carga_sap.conferir(arquivos[0][1], hoje)
            except Exception as e:                                   # noqa: BLE001
                raise ErroImportacao([f"Carga SAP: não consegui ler o arquivo ({e})."])
            if not conf["ok"]:
                raise ErroImportacao(["A carga SAP NÃO foi importada — corrija a consulta/planilha e suba de novo:"] + conf["erros"])
            try:
                lido = carga_sap.converter(arquivos[0][1], hoje)
            except Exception as e:                                   # noqa: BLE001
                raise ErroImportacao([f"Carga SAP: não consegui ler o arquivo ({e})."])
            lido["avisos"] = [f"CONFERÊNCIA DA CARGA: {a}" for a in conf["alertas"]] + lido["avisos"]
            lido["conferencia"] = conf
            return lido
    geral_ws, pdv_ws, lt_ws, ign_ws = _acha_abas(arquivos)
    erros, avisos = [], []
    if geral_ws is None:
        erros.append("Não encontrei a aba com o resultado da procedure (GERAL). A 1ª linha precisa ter as 17 colunas: "
                     + ", ".join(GERAL_COLS) + ".")
    if pdv_ws is None:
        erros.append("Não encontrei a aba PDV (pedidos do cliente). A 1ª linha precisa ter: " + ", ".join(PDV_COLS) + ".")
    if erros:
        raise ErroImportacao(erros)

    geral = []
    for i, row in enumerate(geral_ws[2].iter_rows(min_row=2, values_only=True), start=2):
        row = list(row[:17]) + [None] * (17 - len(row[:17]))
        if all(v in (None, "") for v in row):
            continue
        reg = {}
        for campo, v in zip(GERAL_CAMPOS, row):
            if campo in GERAL_NUM:
                reg[campo] = _num(v, campo, i, erros)
            elif campo == "ordem_pa":
                n = _num(v, "Ordem PA", i, erros)
                reg[campo] = int(n)
            else:
                reg[campo] = "" if v is None else str(v).strip()
        if not reg["pa"] or not reg["codigo"]:
            erros.append(f"GERAL linha {i}: PA ou Código em branco.")
            continue
        if reg["detalhes_compras"]:
            try:
                det = parse_detalhes(reg["detalhes_compras"])
                soma = sum(q for q, _, _ in det)
                if abs(soma - reg["compras"]) > 0.001:
                    avisos.append(f"GERAL linha {i} ({reg['codigo']}): soma dos Detalhes de Compras ({soma:g}) "
                                  f"diferente da coluna Compras ({reg['compras']:g}).")
            except Exception:
                erros.append(f"GERAL linha {i} ({reg['codigo']}): não consegui ler 'Detalhes de Compras' "
                             f"({reg['detalhes_compras'][:80]!r}). Formato esperado: QTD-NUMPEDIDO-DD/MM/AAAA.")
        geral.append(reg)
    if not geral:
        erros.append("A aba GERAL está vazia.")

    pdv = []
    for i, row in enumerate(pdv_ws[2].iter_rows(min_row=2, values_only=True), start=2):
        row = list(row[:5]) + [None] * (5 - len(row[:5]))
        if all(v in (None, "") for v in row):
            continue
        ped, pa, desc, qtd, data = row
        if pa in (None, ""):
            continue
        d = _data(data, i, erros)
        pdv.append(dict(pedido="" if ped is None else (str(int(ped)) if isinstance(ped, float) and ped.is_integer() else str(ped)),
                        pa=str(pa).strip(), descricao="" if desc is None else str(desc),
                        quantidade=_num(qtd, "Quantidade", i, erros), entrega=d.isoformat() if d else None))
    if erros:
        raise ErroImportacao(erros[:50] + ([f"... e mais {len(erros) - 50} erros."] if len(erros) > 50 else []))

    # conferências (avisos, não bloqueiam)
    pas_geral = {(g["pa"], g["pa_qtde"]) for g in geral}
    pas_pdv = {(p["pa"], p["quantidade"]) for p in pdv}
    for pa, q in sorted(pas_geral - pas_pdv):
        avisos.append(f"{pa} (qtd {q:g}) está na GERAL mas não tem pedido no PDV com a mesma quantidade: ficará SEM DATA.")
    for pa, q in sorted(pas_pdv - pas_geral):
        avisos.append(f"PDV: {pa} (qtd {q:g}) não está na GERAL (a procedure não explodiu este PA/quantidade).")
    # aba LEAD TIME INSUMOS (opcional): código | lead time (dias). Repetido → vale o 1º (igual ao PROCV da planilha)
    lead_time = None
    codigo_cliente = None
    if lt_ws is not None:
        lead_time, repetidos, invalidos = {}, [], []
        # coluna opcional "CÓDIGO DO INSUMO NO CLIENTE" (v14+): procura pelo título
        try:
            lt_ws[2].reset_dimensions()      # a dimensão gravada no arquivo pode não incluir a coluna nova
        except AttributeError:
            pass
        hdr = next(lt_ws[2].iter_rows(min_row=1, max_row=1, values_only=True), ()) or ()
        col_cli = next((i for i, h in enumerate(hdr) if i >= 1 and "cliente" in _norm(h)), None)
        codigo_cliente = {} if col_cli is not None else None
        vistos_cli = set()
        for i, row in enumerate(lt_ws[2].iter_rows(min_row=2, values_only=True), start=2):
            if not row or row[0] in (None, ""):
                continue
            cod = str(row[0]).strip()
            if col_cli is not None and cod not in vistos_cli:      # igual ao CORRESP da planilha: vale a 1ª linha do código
                vistos_cli.add(cod)
                vc = row[col_cli] if len(row) > col_cli else None
                if vc not in (None, ""):
                    codigo_cliente[cod] = (str(int(vc)) if isinstance(vc, float) and vc.is_integer() else str(vc)).strip()
            v = row[1] if len(row) > 1 else None
            if v in (None, ""):
                continue
            try:
                dias = float(str(v).replace(",", ".")) if not isinstance(v, (int, float)) else float(v)
            except ValueError:
                invalidos.append(f"{cod} ({v!r})")
                continue
            if cod in lead_time:
                repetidos.append(cod)
                continue
            lead_time[cod] = dias
        avisos.insert(0, f"Lead time: {len(lead_time)} código(s) lidos da aba '{lt_ws[1]}'."
                      + (f" Código do cliente: {len(codigo_cliente)} insumo(s)." if codigo_cliente else ""))
        if repetidos:
            avisos.append(f"Lead time: código(s) repetido(s) na aba — valeu o 1º valor (igual à planilha): {', '.join(sorted(set(repetidos)))}.")
        if invalidos:
            avisos.append(f"Lead time: valor(es) inválido(s) ignorado(s): {', '.join(invalidos[:20])}.")
    else:
        avisos.insert(0, "Lead time: a aba LEAD TIME INSUMOS não veio no arquivo — usado o cadastro de lead time do cliente no portal.")
    # aba IGNORAR (opcional): códigos não controlados
    ignorar = None
    if ign_ws is not None:
        ignorar = {}
        for row in ign_ws[2].iter_rows(min_row=2, values_only=True):
            if row and row[0] not in (None, ""):
                ignorar.setdefault(str(row[0]).strip(), "" if len(row) < 2 or row[1] is None else str(row[1]))
        avisos.insert(1, f"Ignorar: {len(ignorar)} código(s) não controlado(s) lidos da aba '{ign_ws[1]}'.")
    origem = f"{geral_ws[0]} [{geral_ws[1]}] + {pdv_ws[0]} [{pdv_ws[1]}]" + (f" + {lt_ws[0]} [{lt_ws[1]}]" if lt_ws else "")
    return dict(geral=geral, pdv=pdv, lead_time=lead_time, ignorar=ignorar, codigo_cliente=codigo_cliente, avisos=avisos, origem=origem)


def ler_lista_codigos(conteudo: bytes, colunas: int = 2) -> list[tuple]:
    """Lê uma planilha simples (código + valor) — usada para LEAD TIME e IGNORAR."""
    wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or row[0] in (None, ""):
            continue
        out.append(tuple(list(row[:colunas]) + [None] * (colunas - len(row[:colunas]))))
    return out
