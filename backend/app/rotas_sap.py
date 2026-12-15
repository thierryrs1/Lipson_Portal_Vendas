"""Rotas de conexão direta com o SAP (HANA / Service Layer) e progresso em tempo real."""
from __future__ import annotations

import json

from fastapi import APIRouter, Body, Depends, HTTPException

from . import db, sap_conector
from .auth import exige_admin, get_db

router = APIRouter()


@router.get("/api/admin/sap")
def sap_ler(u=Depends(exige_admin), s=Depends(get_db)):
    return dict(config=sap_conector.config(s), historico=sap_conector.historico(s), abas=list(sap_conector.CONSULTAS_PADRAO),
                obrigatorias=list(sap_conector.OBRIGATORIAS))


@router.put("/api/admin/sap")
def sap_gravar(d: dict = Body(...), u=Depends(exige_admin), s=Depends(get_db)):
    try:
        c = sap_conector.gravar(s, d, u.id)
    except sap_conector.ErroSAP as e:
        raise HTTPException(400, str(e)) from None
    s.add(db.Auditoria(usuario_id=u.id, acao="conexão SAP", detalhe=f"modo {c['modo']}, ativo {c['ativo']}, a cada {c['intervalo_min']} min"))
    s.commit()
    return c


@router.post("/api/admin/sap/testar")
def sap_testar(u=Depends(exige_admin), s=Depends(get_db)):
    return sap_conector.sincronizar(s, "MANUAL", u.id, so_testar=True)


@router.get("/api/admin/sap/progresso")
def sap_progresso(u=Depends(exige_admin)):
    return sap_conector.progresso()


@router.post("/api/admin/sap/sincronizar")
def sap_sincronizar(d: dict = Body(default={}), u=Depends(exige_admin), s=Depends(get_db)):
    motivo = str((d or {}).get("motivo") or "").strip()[:300]
    if motivo:
        s.add(db.Auditoria(usuario_id=u.id, acao="carga_sap_manual", detalhe=json.dumps(dict(motivo=motivo), ensure_ascii=False)))
        s.commit()
    if bool((d or {}).get("assincrono")):
        return sap_conector.iniciar_sincronizacao_bg("MANUAL", u.id)
    return sap_conector.sincronizar(s, "MANUAL", u.id)
