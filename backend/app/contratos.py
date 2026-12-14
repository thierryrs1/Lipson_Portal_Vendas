"""WEB52 — CONTRATOS DE FORNECEDOR (pedido do Guilherme, 09/12/2026).

"Eu tenho contrato com a BASF e alguns códigos só posso comprar da BASF, e tenho um volume específico para comprar
dentro de um período" — o Acordo global do SAP não é usado, então o contrato é cadastrado no portal:
* fornecedor, dono (Lipson ou cliente), número, início e fim (validade), exclusivo, itens com volume (e preço), PDF anexado;
* item de contrato vigente: a sugestão de compra sai do fornecedor do contrato (vira regra SEMPRE);
* contrato EXCLUSIVO vigente: comprar o item de outro fornecedor é BLOQUEADO;
* relatório: contratado × comprado (PCs do período, abertos e recebidos) × recebido, saldo ou excedido, ritmo (% do
  período que passou × % comprado) e projeção até o fim pela necessidade do MRP.
Quem cadastra: Administrador, Gestor e Comprador (Lipson). Todos os perfis do Portal de Compras consultam.
"""
from __future__ import annotations

import datetime as dt
import io
import json
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select

from . import db
from .auth import get_db, usuario_atual

router = APIRouter()
EDITAM = ("ADMIN", "GESTOR", "COMPRADOR")
VEEM = ("ADMIN", "GESTOR", "COMPRADOR", "PCP", "PLANEJADOR")


def _d(v) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def vigentes(s, hoje: dt.date) -> list:
    return [c for c in s.scalars(select(db.Contrato).where(db.Contrato.ativo.is_(True))) if c.inicio <= hoje <= c.fim]


def regras(s, hoje) -> list[dict]:
    """Contratos vigentes viram regra SEMPRE na escolha do fornecedor (antes das regras da tela)."""
    h = hoje if isinstance(hoje, dt.date) else (_d(hoje) or dt.date.today())
    out = []
    for c in vigentes(s, h):
        out.append(dict(nome=f"contrato {c.numero} ({c.nome_fornecedor or c.cod_fornecedor}, até {c.fim.strftime('%d/%m/%Y')})",
                        tipo="SEMPRE", itens=[x.item for x in c.itens], fornecedor=c.cod_fornecedor, ativo=True, contrato_id=c.id))
    return out


def exclusivo_do_item(s, item: str, hoje: dt.date):
    for c in vigentes(s, hoje):
        if c.exclusivo and any(x.item == item for x in c.itens):
            return c
    return None


def checar_compra(s, item: str, cod_fornecedor: str, hoje) -> None:
    """Compra fora do contrato exclusivo vigente: bloqueia (decisão do Guilherme, 09/12)."""
    h = hoje if isinstance(hoje, dt.date) else (_d(hoje) or dt.date.today())
    c = exclusivo_do_item(s, item, h)
    if c is not None and cod_fornecedor and str(cod_fornecedor) != c.cod_fornecedor:
        raise HTTPException(409, f"{item} tem contrato EXCLUSIVO com {c.nome_fornecedor or c.cod_fornecedor} (contrato {c.numero}, "
                                 f"até {c.fim.strftime('%d/%m/%Y')}): a compra de outro fornecedor está bloqueada.")


def _json(c, s=None, com_rel=None) -> dict:
    return dict(id=c.id, numero=c.numero, cod_fornecedor=c.cod_fornecedor, nome_fornecedor=c.nome_fornecedor or "", dono=c.dono,
                inicio=c.inicio.isoformat(), fim=c.fim.isoformat(), exclusivo=c.exclusivo, observacao=c.observacao or "", ativo=c.ativo,
                anexo=c.anexo_nome or None, itens=[dict(item=x.item, volume=x.volume, preco=x.preco, moeda=x.moeda or "") for x in c.itens],
                **({"relatorio": com_rel} if com_rel is not None else {}))


def relatorio(c, cdados: dict, nec_por_item: dict, hoje: dt.date) -> dict:
    """Contratado × comprado × recebido por item, com ritmo e projeção. cdados = compras_dados.dados(carga);
    nec_por_item = item -> [(data, quantidade)] da necessidade futura do MRP (para a projeção até o fim)."""
    dur = max(1, (c.fim - c.inicio).days)
    passou = min(1.0, max(0.0, (min(hoje, c.fim) - c.inicio).days / dur))
    itens = []
    abertos = {(p["numero"], p.get("linha")) for p in cdados.get("pcs") or []}
    for x in c.itens:
        comprado = recebido = aberto = 0.0
        pcs = []
        for p in cdados.get("pcs") or []:
            if p["item"] != x.item or p.get("cod_fornecedor") != c.cod_fornecedor:
                continue
            dp = _d(p.get("data_pedido")) or _d(p.get("entrega"))
            if dp and c.inicio <= dp <= c.fim:
                comprado += float(p.get("qtd_pedida") or 0)
                aberto += float(p.get("qtd_aberta") or 0)
                pcs.append(dict(pc=p["numero"], data=dp.isoformat(), quantidade=round(float(p.get("qtd_pedida") or 0), 4), situacao="em aberto"))
        for r in cdados.get("recebimentos") or []:
            if r["item"] != x.item or r.get("cod_fornecedor") != c.cod_fornecedor:
                continue
            dr = _d(r.get("recebida"))
            if dr and c.inicio <= dr <= c.fim:
                recebido += float(r.get("qtd") or 0)
                if not any(k[0] == r.get("numero") for k in abertos):        # PC já todo recebido: não está mais em aberto
                    comprado += float(r.get("qtd") or 0)
                    pcs.append(dict(pc=r.get("numero"), data=dr.isoformat(), quantidade=round(float(r.get("qtd") or 0), 4), situacao="recebido"))
        nec_ate_fim = sum(q for d_, q in nec_por_item.get(x.item, []) if d_ and hoje <= d_ <= c.fim)
        proj = comprado + nec_ate_fim
        saldo = x.volume - comprado
        itens.append(dict(item=x.item, volume=x.volume, comprado=round(comprado, 4), recebido=round(recebido, 4), em_aberto=round(aberto, 4),
                          saldo=round(max(0.0, saldo), 4), excedido=round(max(0.0, -saldo), 4),
                          pct_comprado=round(100 * comprado / x.volume, 1) if x.volume else None, pct_periodo=round(100 * passou, 1),
                          ritmo=("ADIANTADO" if x.volume and comprado / x.volume > passou + 0.1 else
                                 "ATRASADO" if x.volume and comprado / x.volume < passou - 0.1 else "NO RITMO"),
                          necessidade_ate_fim=round(nec_ate_fim, 4), projecao_fim=round(proj, 4),
                          projecao=("VAI PASSAR DO VOLUME" if proj > x.volume * 1.0001 else "VAI FALTAR COMPRAR PARA CUMPRIR" if proj < x.volume * 0.9999 else "FECHA NO VOLUME"),
                          falta_para_cumprir=round(max(0.0, x.volume - proj), 4), passa=round(max(0.0, proj - x.volume), 4), pcs=pcs))
    return dict(pct_periodo=round(100 * passou, 1), dias_para_vencer=(c.fim - hoje).days, vencido=hoje > c.fim, itens=itens)


def _base(s):
    from . import compras_dados as cdd, servico
    from .rotas_familias import _carga
    g = _carga(s)
    if g is None:
        return None, {}, {}, dt.date.today()
    cdados = cdd.dados(g)
    out = servico.calculo_global(g, s)
    nec = defaultdict(list)
    for p in out.get("painel") or []:
        ate = _d(p.get("insumos_ate"))
        for i in p.get("insumos") or []:
            q = max(0.0, (i.get("saldo_antes") or 0) - (i.get("saldo_apos") or 0))
            if q > 0:
                nec[i["codigo"].split("@")[0]].append((ate, q))
    return g, cdados, nec, g.data_base


@router.get("/api/contratos")
def listar(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VEEM:
        raise HTTPException(403, "Contratos de fornecedor: perfis do Portal de Compras.")
    g, cdados, nec, hoje = _base(s)
    cs_ = list(s.scalars(select(db.Contrato).order_by(db.Contrato.fim.desc(), db.Contrato.numero)))
    return dict(hoje=hoje.isoformat(), pode_editar=u.perfil in EDITAM, contratos=[_json(c, s, relatorio(c, cdados, nec, hoje)) for c in cs_],
                fornecedores=sorted([dict(cod=k, nome=v.get("nome") or k) for k, v in (cdados.get("fornecedores") or {}).items()], key=lambda x: x["nome"]))


def _valida(d: dict) -> dict:
    ini, fim = _d(d.get("inicio")), _d(d.get("fim"))
    num, forn = str(d.get("numero") or "").strip()[:60], str(d.get("cod_fornecedor") or "").strip()[:30]
    if not num or not forn or not ini or not fim:
        raise HTTPException(400, "Informe número, fornecedor, início e fim do contrato.")
    if fim < ini:
        raise HTTPException(400, "O fim do contrato é antes do início.")
    itens = []
    for x in d.get("itens") or []:
        it = str(x.get("item") or "").strip().upper()[:50]
        try:
            vol = float(str(x.get("volume") or "0").replace(".", "").replace(",", ".")) if isinstance(x.get("volume"), str) else float(x.get("volume") or 0)
        except ValueError:
            raise HTTPException(400, f"Volume inválido no item {it}.")
        if not it:
            continue
        if vol <= 0 or vol > 1e10:
            raise HTTPException(400, f"Informe o volume contratado do item {it} (maior que zero).")
        pr = x.get("preco")
        itens.append(dict(item=it, volume=vol, preco=float(pr) if pr not in (None, "") else None, moeda=str(x.get("moeda") or "")[:5]))
    if not itens:
        raise HTTPException(400, "Coloque pelo menos um item com o volume contratado.")
    if len({x["item"] for x in itens}) < len(itens):
        raise HTTPException(400, "Item repetido no contrato.")
    return dict(numero=num, cod_fornecedor=forn, nome_fornecedor=str(d.get("nome_fornecedor") or "")[:200], dono=str(d.get("dono") or "LIPSON")[:120],
                inicio=ini, fim=fim, exclusivo=bool(d.get("exclusivo", True)), observacao=str(d.get("observacao") or "")[:2000], ativo=bool(d.get("ativo", True)), itens=itens)


@router.post("/api/contratos")
def salvar(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in EDITAM:
        raise HTTPException(403, "Só Administrador, Gestor e Comprador cadastram contratos.")
    v = _valida(d)
    c = s.get(db.Contrato, int(d["id"])) if d.get("id") else None
    antes = _json(c) if c else None
    if c is None:
        c = db.Contrato(criado_por=u.id)
        s.add(c)
    for k in ("numero", "cod_fornecedor", "nome_fornecedor", "dono", "inicio", "fim", "exclusivo", "observacao", "ativo"):
        setattr(c, k, v[k])
    c.itens = [db.ContratoItem(**x) for x in v["itens"]]
    # dois contratos EXCLUSIVOS vigentes ao mesmo tempo para o mesmo item com fornecedores diferentes não podem existir
    s.flush()
    for o in s.scalars(select(db.Contrato).where(db.Contrato.ativo.is_(True), db.Contrato.id != c.id, db.Contrato.exclusivo.is_(True))):
        if c.exclusivo and c.ativo and o.cod_fornecedor != c.cod_fornecedor and o.inicio <= c.fim and c.inicio <= o.fim:
            com = {x.item for x in o.itens} & {x["item"] for x in v["itens"]}
            if com:
                s.rollback()
                raise HTTPException(409, f"O item {sorted(com)[0]} já tem contrato exclusivo com {o.nome_fornecedor or o.cod_fornecedor} (contrato {o.numero}) no mesmo período.")
    s.add(db.Auditoria(usuario_id=u.id, acao="contrato_fornecedor", detalhe=json.dumps(dict(antes=antes, depois=dict(v, inicio=v["inicio"].isoformat(), fim=v["fim"].isoformat())), ensure_ascii=False, default=str)))
    s.commit()
    return dict(ok=True, id=c.id)


@router.post("/api/contratos/{cid}/anexo")
async def anexar(cid: int, arquivo: UploadFile = File(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in EDITAM:
        raise HTTPException(403, "Só Administrador, Gestor e Comprador anexam o contrato.")
    c = s.get(db.Contrato, cid)
    if c is None:
        raise HTTPException(404, "Contrato não encontrado.")
    b = await arquivo.read(25 * 1024 * 1024 + 1)
    if len(b) > 25 * 1024 * 1024:
        raise HTTPException(400, "Arquivo maior que 25 MB.")
    if not b.startswith(b"%PDF"):
        raise HTTPException(400, "Anexe o contrato em PDF.")
    c.anexo, c.anexo_nome = b, (arquivo.filename or f"contrato_{c.numero}.pdf")[:200]
    s.add(db.Auditoria(usuario_id=u.id, acao="contrato_anexo", detalhe=json.dumps(dict(contrato=c.numero, arquivo=c.anexo_nome), ensure_ascii=False)))
    s.commit()
    return dict(ok=True)


@router.get("/api/contratos/{cid}/anexo")
def baixar_anexo(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VEEM:
        raise HTTPException(403, "Contratos de fornecedor: perfis do Portal de Compras.")
    c = s.get(db.Contrato, cid)
    if c is None or not c.anexo:
        raise HTTPException(404, "Contrato sem anexo.")
    return Response(c.anexo, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="contrato_{c.numero}.pdf"'})


@router.get("/api/contratos/excel")
def excel(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VEEM:
        raise HTTPException(403, "Contratos de fornecedor: perfis do Portal de Compras.")
    import openpyxl
    from openpyxl.worksheet.table import Table, TableStyleInfo
    g, cdados, nec, hoje = _base(s)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Contratos"
    cab = ["Contrato", "Fornecedor", "Dono", "Início", "Fim", "Exclusivo", "Item", "Volume contratado", "Comprado no período", "Recebido",
           "Em aberto", "Saldo a comprar", "Passou do volume", "% comprado", "% do período", "Ritmo", "Necessidade até o fim", "Projeção no fim", "Projeção"]
    ws.append(cab)
    for c in s.scalars(select(db.Contrato).order_by(db.Contrato.numero)):
        r = relatorio(c, cdados, nec, hoje)
        for x in r["itens"]:
            ws.append([c.numero, c.nome_fornecedor or c.cod_fornecedor, c.dono, c.inicio, c.fim, "SIM" if c.exclusivo else "NÃO", x["item"], x["volume"],
                       x["comprado"], x["recebido"], x["em_aberto"], x["saldo"], x["excedido"], (x["pct_comprado"] or 0) / 100, x["pct_periodo"] / 100,
                       x["ritmo"], x["necessidade_ate_fim"], x["projecao_fim"], x["projecao"]])
    n = ws.max_row
    if n > 1:
        t = Table(displayName="Contratos", ref=f"A1:S{n}")
        t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        ws.add_table(t)
    for col in ("D", "E"):
        for cel in ws[col][1:]:
            cel.number_format = "dd/mm/yyyy"     # código do formato (o Excel em português mostra dd/mm/aaaa)
    for col in ("N", "O"):
        for cel in ws[col][1:]:
            cel.number_format = "0.0%"
    lr = wb.create_sheet("Como ler")
    for t in ["Contratos de fornecedor — contratado × comprado", "Comprado no período = pedidos de compra do fornecedor do contrato, com data dentro da validade (em aberto e já recebidos).",
              "Saldo a comprar = volume contratado − comprado. Passou do volume = o que foi comprado além do contratado.",
              "Ritmo: compara o % comprado com o % do período que já passou (mais de 10 pontos acima = ADIANTADO; abaixo = ATRASADO).",
              "Projeção no fim = comprado + necessidade do MRP até o fim do contrato."]:
        lr.append([t])
    b = io.BytesIO()
    wb.save(b)
    return Response(b.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="contratos_fornecedor_{hoje.isoformat()}.xlsx"'})
