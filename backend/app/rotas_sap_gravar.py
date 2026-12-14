"""Gravar no SAP: data de entrega de linha de PEDIDO DE COMPRA (PC) e de PEDIDO DE VENDA (PV), e o histórico.
(A OP do Beas é gravada pela programação do PCP — ver rotas_pcp.programar e sap_gravar.Beas.)"""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Body, Depends, HTTPException

from . import sap_gravar, servico
from .auth import checa_cliente, get_db, usuario_atual
from .rotas_alertas import carga_global
from .rotas_pcp import _ultima

router = APIRouter()


def _data(d) -> dt.date:
    try:
        return dt.date.fromisoformat(str(d)[:10])
    except (TypeError, ValueError):
        raise HTTPException(400, "Informe a nova data.") from None


def _motivo(d) -> tuple[str, str]:
    m = str(d.get("motivo") or "").strip()
    if not m:
        raise HTTPException(400, "Informe o motivo da alteração (fica no histórico).")
    return m[:80], str(d.get("observacao") or "").strip()


@router.get("/api/sap/gravacao")
def status(u=Depends(usuario_atual), s=Depends(get_db)):
    st, op = sap_gravar.status(s), sap_gravar.status_op(s)
    from . import sap_conector
    return dict(st, op_ativo=op["ativo"], op_motivo=op["motivo"], dono_data_op=sap_conector.config(s).get("dono_data_op") or "PORTAL",
                pode={k: u.perfil in v for k, v in sap_gravar.PERFIS.items()})


@router.post("/api/sap/beas/testar")
def testar_beas(u=Depends(usuario_atual), s=Depends(get_db)):
    """Testa a conexão com o Beas Service Layer (login, lê 1 OP, logout). Não grava nada."""
    if u.perfil != "ADMIN":
        raise HTTPException(403, "Só o Administrador testa a conexão com o Beas.")
    return sap_gravar.testar_beas(s)


@router.post("/api/sap/pc-data")
def pc_data(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{codigo: 'ITEM@DEP', numero: 'PC' ou 'PC/linha', data, motivo, observacao}"""
    if u.perfil not in sap_gravar.PERFIS["PC"]:
        raise HTTPException(403, "Só Comprador, Planejador ou Administrador alteram pedido de compra no SAP.")
    data = _data(d.get("data"))
    if data < dt.date.today():
        raise HTTPException(400, "A nova data de entrega não pode ser no passado.")
    motivo, obs = _motivo(d)
    g, out, e = carga_global(s)
    if g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    if u.perfil == "PLANEJADOR":                    # mesma regra do portal: nunca PC da Lipson; só insumo dos clientes dele
        from .auth import clientes_permitidos
        nomes = {c.nome for c in clientes_permitidos(u, s)}
        cod = str(d.get("codigo") or "")
        dono = next((i.get("dono") for i in out["insumos"] if i["codigo"] == cod), None)
        usa = any(x["codigo"] == cod for p in out["painel"] if p.get("cliente") in nomes for x in p.get("insumos") or [])
        if dono == "LIPSON" or not (dono in nomes or usa):
            raise HTTPException(403, "O Planejador só altera no SAP pedido de compra de insumo do estoque dos próprios clientes (PC da Lipson é do Comprador).")
    ref = (e.get("pc_linhas") or {}).get(f"{d.get('codigo')}|{d.get('numero')}")
    if not ref:
        raise HTTPException(404, "Linha do pedido de compra não encontrada na última carga (a carga traz a coluna Linha?).")
    try:
        return sap_gravar.gravar_linha(s, u, "PC", ref["doc"], ref["linha"], data, motivo, obs, item=ref["item"], antes=ref.get("data"), doc_entry=ref.get("doc_entry"))
    except sap_gravar.ErroGravacao as x:
        raise HTTPException(400, str(x)) from None


@router.post("/api/sap/pv-data")
def pv_data(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{cliente_id, ordem_pa, data, motivo, observacao} — data de entrega da linha do pedido de venda no SAP."""
    if u.perfil not in sap_gravar.PERFIS["PV"]:
        raise HTTPException(403, "Só o Planejador (ou o Administrador) altera o pedido de venda no SAP. O PCP mexe na programação (data da OP).")
    data = _data(d.get("data"))
    motivo, obs = _motivo(d)
    cid = int(d.get("cliente_id") or 0)
    checa_cliente(u, cid, s)
    imp = _ultima(cid, s)
    if imp is None:
        raise HTTPException(404, "Cliente sem carteira.")
    lin = next((p for p in servico.resultado(imp, s)["painel"] if p["ordem_pa"] == int(d.get("ordem_pa") or -1)), None)
    if lin is None:
        raise HTTPException(404, "Linha não encontrada na carteira atual.")
    from .gravacao import msg_pv_travado, programacao_da_linha
    prog = programacao_da_linha(s, cid, lin["pa"], lin.get("pedido_cliente") or "", lin.get("entrega_pdv"), lin.get("ocorrencia") or 1)
    if prog is not None:
        raise HTTPException(409, msg_pv_travado(prog))
    if not lin.get("ped_lipson"):
        raise HTTPException(400, "Esta linha não tem pedido de venda do SAP (carteira importada pela planilha?).")
    try:
        return sap_gravar.gravar_linha(s, u, "PV", lin["ped_lipson"], lin.get("linha_ped"), data, motivo, obs, item=lin["pa"],
                                       antes=lin.get("entrega_pdv"), doc_entry=lin.get("ped_doc_entry"))
    except sap_gravar.ErroGravacao as x:
        raise HTTPException(400, str(x)) from None


@router.get("/api/sap/gravacoes")
def gravacoes(objeto: str = "", numero: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil == "CONSULTA":
        raise HTTPException(403, "Sem acesso.")
    r = sap_gravar.historico(s, objeto or None, numero or None)
    from .auth import VEEM_TODOS
    if u.perfil not in VEEM_TODOS and not u.acesso_geral:
        r = [x for x in r if x["usuario"] == u.nome]     # quem não vê todos os clientes vê só as próprias gravações
    return dict(gravacoes=r)
