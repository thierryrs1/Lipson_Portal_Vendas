"""Aba Insumos a Vencer — lotes que vencem nos próximos N dias (regra FEFO) e pedidos/PAs que os utilizam."""
from __future__ import annotations

import io
import unicodedata
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import select

from . import db, servico
from .auth import VEEM_TODOS, clientes_permitidos, get_db, usuario_atual

router = APIRouter()


def _coletar_insumos_vencer(u, s, cliente_id: int | None = None) -> dict:
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    if g is None:
        return dict(itens=[], dias=30, perda_total=0.0)

    out = servico.calculo_global(g, s, None)
    e = servico._get_entradas_mem(g)
    dias = int((e or {}).get("dias_alerta_vencimento") or 30)

    permitidos = clientes_permitidos(u, s)
    mapa_cli = {c.nome: c.id for c in permitidos}
    if cliente_id and cliente_id > 0:
        cli_alvo = s.get(db.Cliente, cliente_id)
        nomes_vis = {cli_alvo.nome} if cli_alvo and cli_alvo.nome in mapa_cli else set()
    else:
        nomes_vis = set(mapa_cli.keys())

    por_lote: dict[tuple, dict] = {}
    for p in out.get("painel") or []:
        if p.get("op_granel"):
            continue
        cnome = p.get("cliente") or ""
        if cnome not in nomes_vis:
            continue
        for x in p.get("insumos_vencer") or []:
            k = (x.get("item") or "", x.get("lote") or "", x.get("validade") or "")
            a = por_lote.get(k)
            if a is None:
                a = dict(x, linhas=[])
                por_lote[k] = a
            a["linhas"].append(dict(
                cliente=cnome,
                cliente_id=mapa_cli.get(cnome),
                pedido=p.get("pedido_cliente") or "",
                pa=p.get("pa") or "",
                produto=p.get("produto") or "",
                entrega=p.get("entrega_considerada"),
                pcp=p.get("pcp") or "",
                material_em_casa=bool(p.get("material_em_casa")),
                data_programada=p.get("data_programada"),
                ordem_pa=p.get("ordem_pa"),
            ))

    # Completa depósito / conta a partir de out["lotes_vencer"]
    meta_lote = {}
    for lv in out.get("lotes_vencer") or []:
        meta_lote[(lv.get("item") or "", lv.get("lote") or "")] = lv

    for (it_cod, lt_cod, _val), obj in por_lote.items():
        lv = meta_lote.get((it_cod, lt_cod))
        if lv:
            obj.setdefault("deposito", lv.get("deposito") or (lv.get("conta", "").split("@")[1] if "@" in str(lv.get("conta") or "") else ""))
            obj.setdefault("conta", lv.get("conta") or "")

    sem_linha = []
    ve_todos = (u.perfil in VEEM_TODOS or bool(u.acesso_geral)) and not (cliente_id and cliente_id > 0)
    if ve_todos and u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR"):
        vistos = {(k[0], k[1]) for k in por_lote}
        for lv in out.get("lotes_vencer") or []:
            if (lv.get("item") or "", lv.get("lote") or "") not in vistos:
                dep = lv.get("deposito") or (lv.get("conta", "").split("@")[1] if "@" in str(lv.get("conta") or "") else "")
                sem_linha.append(dict(lv, deposito=dep, linhas=[]))

    lst = sorted(
        list(por_lote.values()) + sem_linha,
        key=lambda x: (x.get("situacao") != "VAI PERDER", x.get("validade") or "9999-99-99", x.get("item") or "")
    )
    perda_total = sum(float(x.get("perde") or 0.0) for x in lst if x.get("situacao") == "VAI PERDER")
    return dict(itens=lst, dias=dias, perda_total=round(perda_total, 4), data_base=g.data_base.isoformat())


@router.get("/api/insumos-vencer")
def listar_insumos_vencer(
    cliente_id: int | None = Query(default=None),
    u=Depends(usuario_atual),
    s=Depends(get_db),
):
    return _coletar_insumos_vencer(u, s, cliente_id)


@router.get("/api/insumos-vencer/exportar")
def exportar_insumos_vencer(
    cliente_id: int | None = Query(default=None),
    situacao: str = Query(default=""),
    u=Depends(usuario_atual),
    s=Depends(get_db),
):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    dados = _coletar_insumos_vencer(u, s, cliente_id)
    lista = [x for x in dados["itens"] if not situacao or x.get("situacao") == situacao]

    wb = openpyxl.Workbook()
    ws_lotes = wb.active
    ws_lotes.title = "LOTES"

    fill_hdr = PatternFill("solid", fgColor="1D2D3E")
    font_hdr = Font(color="FFFFFF", bold=True)

    cols_lotes = [
        "Situação", "Código Item", "Depósito", "Descrição", "Lote", "Validade",
        "Dias p/ vencer", "Qtd no lote", "UM", "Perde", "Consome antes de vencer", "Pedidos que usam"
    ]
    ws_lotes.append(cols_lotes)
    for col_idx in range(1, len(cols_lotes) + 1):
        c = ws_lotes.cell(row=1, column=col_idx)
        c.fill = fill_hdr
        c.font = font_hdr
        c.alignment = Alignment(horizontal="center")

    for x in lista:
        ws_lotes.append([
            x.get("situacao") or "",
            x.get("item") or "",
            x.get("deposito") or "",
            x.get("descricao") or "",
            x.get("lote") or "",
            x.get("validade") or "",
            x.get("dias"),
            x.get("qtd") or 0,
            x.get("um") or "",
            x.get("perde") if x.get("perde") is not None else 0,
            x.get("consumido") if x.get("consumido") is not None else 0,
            len(x.get("linhas") or []),
        ])

    ws_peds = wb.create_sheet("PEDIDOS")
    cols_peds = [
        "Situação Lote", "Código Item", "Depósito", "Lote", "Validade",
        "Cliente", "Pedido", "PA", "Produto", "Entrega", "Programação", "Programado para"
    ]
    ws_peds.append(cols_peds)
    for col_idx in range(1, len(cols_peds) + 1):
        c = ws_peds.cell(row=1, column=col_idx)
        c.fill = fill_hdr
        c.font = font_hdr
        c.alignment = Alignment(horizontal="center")

    for x in lista:
        for l in x.get("linhas") or []:
            ped_curto = str(l.get("pedido") or "").split(" · ")[-1]
            prod_limpo = str(l.get("produto") or "")
            if prod_limpo.startswith("[") and "] " in prod_limpo:
                prod_limpo = prod_limpo.split("] ", 1)[1]
            ws_peds.append([
                x.get("situacao") or "",
                x.get("item") or "",
                x.get("deposito") or "",
                x.get("lote") or "",
                x.get("validade") or "",
                l.get("cliente") or "",
                ped_curto,
                l.get("pa") or "",
                prod_limpo,
                l.get("entrega") or "",
                l.get("pcp") or "",
                l.get("data_programada") or "",
            ])

    buf = io.BytesIO()
    wb.save(buf)
    nome = f"Insumos_a_vencer_{dados.get('data_base') or 'atual'}.xlsx"
    return Response(
        buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode(), quote(nome)
            )
        },
    )
