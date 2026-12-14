"""Exportação para Excel (cada tela). Cabeçalho com título, data, cliente e 'como ler'."""
from __future__ import annotations

import datetime as dt
import io

from . import limpa
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

AZUL = PatternFill("solid", fgColor="7E3331")
CINZA = PatternFill("solid", fgColor="F3ECE8")


def _val(v):
    if isinstance(v, str) and len(v) == 10 and v[4] == "-" and v[7] == "-":
        try:
            return dt.date.fromisoformat(v)
        except ValueError:
            return v
    return v


def planilha(titulo: str, cliente: str, data_base: str, como_ler: str, colunas: list[tuple[str, str, int]],
             linhas: list[dict]) -> bytes:
    """colunas: (chave, título, largura)."""
    wb = Workbook()
    ws = wb.active
    ws.title = titulo[:31]
    ws["A1"] = titulo
    ws["A1"].font = Font(size=14, bold=True, color="7E3331")
    ws["A2"] = f"Cliente: {cliente}   |   Data-base do cálculo: {data_base}   |   Exportado em: {dt.datetime.now():%d/%m/%Y %H:%M}"
    ws["A3"] = "Como ler: " + como_ler
    ws["A3"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=max(6, len(colunas)))
    ws.row_dimensions[3].height = 45
    hdr = 5
    rcli = limpa.re_clientes()
    for j, (_, t, w) in enumerate(colunas, start=1):
        c = ws.cell(row=hdr, column=j, value=t)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = AZUL
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.row_dimensions[hdr].height = 32
    for i, r in enumerate(linhas, start=hdr + 1):
        for j, (k, _, _) in enumerate(colunas, start=1):
            v = _val(r.get(k))
            if isinstance(v, (list, tuple)):
                v = ", ".join(map(str, v))
            if isinstance(v, str):                      # o que aparece no Excel: sem depósito e sem "CLIENTE · "
                v = limpa.item(v) if k == "codigo" else v.split(" · ")[-1] if k == "pedido_cliente" else limpa.texto(v, rcli)
            c = ws.cell(row=i, column=j, value=v)
            if isinstance(v, dt.date):
                c.number_format = "DD/MM/YYYY"
            elif isinstance(v, float):
                c.number_format = "#,##0.####"
            if isinstance(v, str) and "\n" in v:
                c.alignment = Alignment(wrap_text=True, vertical="top")
            else:
                c.alignment = Alignment(vertical="top")
    ws.freeze_panes = ws.cell(row=hdr + 1, column=3)
    ws.auto_filter.ref = f"A{hdr}:{get_column_letter(len(colunas))}{hdr + max(1, len(linhas))}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ----- definição das colunas de cada tela
PAINEL = [("ordem_atendimento", "Ordem de atendimento", 12), ("pa", "PA", 13), ("produto", "Produto", 42),
          ("quantidade", "Quantidade", 11), ("pedido_cliente", "Pedido do cliente", 11), ("entrega_pdv", "Entrega do pedido de venda", 12),
          ("data_manual", "Data manual", 12), ("prioridade", "Prioridade", 10), ("situacao_pa", "Situação do PA", 14),
          ("lt_considerado", "LT de produção (dias)", 11), ("observacao", "Observação", 25),
          ("entrega_considerada", "Entrega considerada", 12), ("insumos_ate", "Insumos precisam estar até", 12),
          ("insumos_em_falta", "Insumos em falta", 10), ("completos_em", "Insumos completos em", 13), ("classe_txt", "Material no mês", 16), ("risco_motivo", "Motivo do risco", 30),
          ("previsao", "Previsão de entrega", 12), ("atraso", "Atraso (dias)", 9), ("situacao", "Situação", 26),
          ("o_que_falta", "O que falta (um insumo por linha)", 70), ("mensagem", "Mensagem para o cliente", 70),
          ("cliente", "Cliente (carga SAP)", 20), ("valor", "Valor com IPI (R$)", 14),
          ("status_producao", "Status de produção (carga SAP)", 22)]
PAINEL_LER = ("uma linha por PA, na ordem da data de entrega do pedido. Entrega considerada → insumos precisam estar até "
              "(entrega − LT de produção) → insumos completos em (chegada do último insumo) → previsão de entrega (nunca antes "
              "da entrega pedida nem antes de hoje + LT de produção) → atraso. A ordem de atendimento mostra quem pega os insumos primeiro. "
              "RISCO = aguarda fornecedor, mas o material só fica completo a partir do dia de corte do mês (padrão 15) ou o pedido de compra "
              "está atrasado: pode não dar tempo de produzir no mês.")
INSUMOS = [("codigo", "Código", 13), ("codigo_cliente", "Código do cliente", 14), ("descricao", "Descrição", 40), ("um", "UM", 5),
           ("necessidade_total", "Necessidade total", 13), ("disponivel", "Disponível hoje", 13),
           ("pedidos_abertos", "Pedidos em aberto", 13), ("saldo_final", "Saldo final", 13),
           ("falta_nas_datas", "Falta nas datas", 13), ("comprar_total", "Comprar (total)", 13),
           ("precisa_ate", "Precisa estar até (1ª falta)", 12), ("lead_time", "Lead time (dias)", 9),
           ("pedir_ate", "Pedir até (1ª compra)", 12), ("situacao", "Situação", 22),
           ("alerta_excesso", "Alerta de excesso", 50), ("o_que_fazer", "O que fazer", 80),
           ("comprar_por_mes", "Comprar por mês", 40), ("pas_com_falta", "PAs com falta", 80),
           ("pedidos_do_insumo", "Pedidos de compra do insumo", 60),
           ("dono", "Dono do estoque (carga SAP)", 18), ("clientes", "Clientes que usam (carga SAP)", 30)]
INSUMOS_LER = ("uma linha por insumo, maior falta no topo. Saldo final negativo = falta comprar. O que fazer detalha a "
               "antecipação em parcelas (de cada pedido, quanto trazer para cada data) e a compra por mês.")
PCS = [("codigo", "Código", 13), ("codigo_cliente", "Código do cliente", 14), ("descricao", "Descrição", 40), ("numero", "Nº pedido", 10), ("quantidade", "Quantidade considerada", 12),
       ("quantidade_original", "Quantidade original (SAP)", 12), ("data", "Data considerada", 12), ("data_original", "Data original (SAP)", 12), ("origem", "Origem", 14),
       ("fornecedor", "Fornecedor (carga SAP)", 24)]
PCS_LER = "pedidos de compra em aberto considerados no cálculo (SAP, SAP - ALTERADO pelo planejador, ou MANUAL)."
ATRASADOS = PCS + [("dias_atraso", "Dias de atraso", 10), ("pas_dependentes", "PAs que dependem do insumo", 50)]
ATRASADOS_LER = ("pedidos com data de entrega já vencida e ainda em aberto no SAP — cobrar o fornecedor ou corrigir a data. "
                 "No cálculo eles contam como se já tivessem chegado (regra da planilha).")

GERENCIAL = [("cliente", "Cliente", 20), ("pedido_cliente", "Pedido", 22), ("pa", "PA", 13), ("produto", "Produto", 40),
             ("quantidade", "Quantidade", 11), ("entrega_considerada", "Entrega considerada", 12), ("valor", "Valor com IPI (R$)", 15),
             ("material", "Material", 22), ("situacao", "Situação", 26), ("previsao", "Previsão de entrega", 12),
             ("insumos_em_falta", "Insumos em falta", 10), ("o_que_falta", "O que falta", 70)]
GERENCIAL_LER = ("valor da carteira (total com IPI) separado em MATERIAL COMPLETO (todos os insumos cobertos por estoque ou pedido "
                 "de compra a tempo) e MATERIAL INCOMPLETO (valor parado por falta de material: aguardando pedido de compra ou falta comprar).")


def material(p: dict) -> str:
    s = p.get("situacao") or ""
    if s in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
        return "PRODUZIDO / PRODUZINDO"
    if not p.get("insumos_em_falta"):
        return "COMPLETO"
    if "COMPRAR" in s or "SEM PREVISÃO" in s:
        return "INCOMPLETO - FALTA COMPRAR"
    return "INCOMPLETO - AGUARDA PC"
