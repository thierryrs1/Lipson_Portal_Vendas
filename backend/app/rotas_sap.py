"""Tela CONEXÃO SAP / E-MAIL (só Administrador): configura a busca automática no SAP (Service Layer ou HANA, só
leitura) e o e-mail diário dos avisos. As senhas nunca voltam para a tela (só dá para trocar)."""
from __future__ import annotations

import json

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, emailer, sap_conector
from .auth import exige_admin, get_db, usuario_atual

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
    """Busca a carga do SAP agora, fora do horário programado (WEB52: botão em Cadastros e dados, com motivo)."""
    motivo = str((d or {}).get("motivo") or "").strip()[:300]
    if motivo:
        s.add(db.Auditoria(usuario_id=u.id, acao="carga_sap_manual", detalhe=json.dumps(dict(motivo=motivo), ensure_ascii=False)))
        s.commit()
    if bool((d or {}).get("assincrono")):
        return sap_conector.iniciar_sincronizacao_bg("MANUAL", u.id)
    return sap_conector.sincronizar(s, "MANUAL", u.id)


@router.get("/api/admin/email")
def email_ler(u=Depends(exige_admin), s=Depends(get_db)):
    us = [dict(id=x.id, nome=x.nome, login=x.login, perfil=x.perfil, email=x.email or "", recebe_email=x.recebe_email is not False)
          for x in s.scalars(select(db.Usuario).where(db.Usuario.ativo.is_(True)).order_by(db.Usuario.nome))]
    return dict(config=emailer.config(s), usuarios=us, ultimo_envio=db.ler_config(s, "email_ultimo_envio", ""))


@router.put("/api/admin/email")
def email_gravar(d: dict = Body(...), u=Depends(exige_admin), s=Depends(get_db)):
    c = emailer.gravar(s, d, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="config e-mail", detalhe=f"servidor {c['servidor']}, ativo {c['ativo']}"))
    s.commit()
    return c


@router.put("/api/admin/usuarios/{uid}/email")
def usuario_email(uid: int, d: dict = Body(...), u=Depends(exige_admin), s=Depends(get_db)):
    x = s.get(db.Usuario, uid)
    if x is None:
        raise HTTPException(404, "Usuário não encontrado.")
    em = (d.get("email") or "").strip()
    if em and ("@" not in em or " " in em):
        raise HTTPException(400, "E-mail inválido.")
    x.email = em or None
    if "recebe_email" in d:
        x.recebe_email = bool(d["recebe_email"])
    s.commit()
    return dict(ok=True)


@router.post("/api/admin/email/testar")
def email_testar(d: dict = Body(default={}), u=Depends(exige_admin), s=Depends(get_db)):
    """Manda um e-mail de teste para o endereço informado (ou o do administrador)."""
    c = emailer.config(s, com_senha=True)
    para = (d.get("para") or u.email or "").strip()
    if not para:
        raise HTTPException(400, "Informe o e-mail de destino do teste.")
    if not c.get("servidor"):
        raise HTTPException(400, "Preencha o servidor SMTP antes de testar.")
    try:
        emailer.enviar(c, [para], "Teste — Portal Análise de Carteira", "<p>E-mail de teste do portal. A configuração está funcionando.</p>",
                       "E-mail de teste do portal. A configuração está funcionando.")
    except Exception as e:                    # noqa: BLE001
        return dict(ok=False, mensagem=f"Falhou: {e}")
    return dict(ok=True, mensagem=f"E-mail de teste enviado para {para}.")


@router.post("/api/admin/email/enviar-agora")
def email_agora(u=Depends(exige_admin), s=Depends(get_db)):
    """Manda agora o e-mail dos avisos (mesmo com o envio diário desligado) — para conferir o conteúdo."""
    c = emailer.config(s)
    if not c.get("servidor"):
        raise HTTPException(400, "Preencha o servidor SMTP antes de enviar.")
    return emailer.envio_diario(s, forcar=True)


@router.get("/api/meu-email")
def meu_email(u=Depends(usuario_atual)):
    return dict(email=u.email or "", recebe_email=u.recebe_email is not False)
