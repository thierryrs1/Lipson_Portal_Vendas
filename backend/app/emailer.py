"""E-MAIL DIÁRIO DOS AVISOS.

A central de avisos funciona dentro do portal desde já. O e-mail fica PRONTO e desligado: quando a TI cadastrar a
conta de envio (servidor SMTP, usuário, senha) na tela Conexão SAP / E-mail e marcar "ativo", o portal manda,
uma vez por dia no horário escolhido, a cada usuário com e-mail cadastrado, os avisos dele que ainda não foram lidos.
"""
from __future__ import annotations

import datetime as dt
import html
import logging
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage

from sqlalchemy import select

from . import db

log = logging.getLogger("portal.email")
PADRAO = dict(ativo=False, servidor="", porta=587, seguranca="STARTTLS", usuario="", senha="", remetente="", hora="07:00",
              link_portal="", assunto="Portal Análise de Carteira — avisos de hoje")
_iniciado = False


def config(s, com_senha=False) -> dict:
    c = dict(PADRAO, **(db.ler_config(s, "email", {}) or {}))
    if not com_senha:
        c["senha_cadastrada"] = bool(c.pop("senha", ""))
    return c


def gravar(s, d: dict, usuario_id: int) -> dict:
    c = config(s, com_senha=True)
    for k in PADRAO:
        if k == "senha":
            if d.get("senha"):                 # senha só é trocada quando vem preenchida (nunca volta para a tela)
                c["senha"] = d["senha"]
            continue
        if k in d:
            c[k] = d[k]
    c["porta"] = int(c.get("porta") or 587)
    if c["seguranca"] not in ("STARTTLS", "SSL", "NENHUMA"):
        c["seguranca"] = "STARTTLS"
    db.gravar_config(s, "email", c, usuario_id)
    s.commit()
    return config(s)


def enviar(c: dict, para: list[str], assunto: str, corpo_html: str, corpo_txt: str, copia: list[str] | None = None,
           anexos: list[tuple[str, bytes, str]] | None = None, responder_para: str | None = None):
    """anexos = [(nome do arquivo, conteúdo, tipo MIME 'application/pdf')]."""
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = assunto, c.get("remetente") or c.get("usuario"), ", ".join(para)
    if copia:
        msg["Cc"] = ", ".join(copia)
    if responder_para:
        msg["Reply-To"] = responder_para
    msg.set_content(corpo_txt)
    msg.add_alternative(corpo_html, subtype="html")
    for nome, conteudo, tipo in anexos or []:
        principal, _, sub = (tipo or "application/octet-stream").partition("/")
        msg.add_attachment(conteudo, maintype=principal, subtype=sub or "octet-stream", filename=nome)
    ctx = ssl.create_default_context()
    if c["seguranca"] == "SSL":
        srv = smtplib.SMTP_SSL(c["servidor"], int(c["porta"]), context=ctx, timeout=30)
    else:
        srv = smtplib.SMTP(c["servidor"], int(c["porta"]), timeout=30)
        if c["seguranca"] == "STARTTLS":
            srv.starttls(context=ctx)
    try:
        if c.get("usuario"):
            srv.login(c["usuario"], c.get("senha") or "")
        srv.send_message(msg)
    finally:
        try:
            srv.quit()
        except Exception:                      # noqa: BLE001
            pass


def montar(u, av: list[dict], link: str) -> tuple[str, str]:
    cor = dict(alta="#B03A2E", media="#A65A50")
    linhas = "".join(
        f'<tr><td style="padding:6px 8px;border-bottom:1px solid #E8D6D1;color:{cor.get(a["gravidade"], "#4F4C4D")};font-weight:bold">'
        f'{"ALTA" if a["gravidade"] == "alta" else "média"}</td><td style="padding:6px 8px;border-bottom:1px solid #E8D6D1">'
        f'<b>{html.escape(a["titulo"])}</b><br><span style="color:#4F4C4D">{html.escape(a["detalhe"])}</span></td></tr>' for a in av)
    corpo = (f'<div style="font-family:Arial,sans-serif;color:#2E2A2A;max-width:760px">'
             f'<div style="background:#7E3331;color:#FFF8F5;padding:12px 16px;font-size:18px">Lipson · Análise de Carteira</div>'
             f'<p>Olá, {html.escape(u.nome.split()[0])}. Você tem <b>{len(av)}</b> aviso(s) não lido(s) hoje:</p>'
             f'<table style="border-collapse:collapse;width:100%;font-size:13px">{linhas}</table>'
             + (f'<p><a href="{html.escape(link)}" style="color:#7E3331">Abrir a central de avisos no portal</a></p>' if link else "")
             + '<p style="color:#7A7476;font-size:11px">E-mail automático do portal. Os avisos marcados como lidos no portal não voltam no e-mail.</p></div>')
    txt = f"Olá, {u.nome}. Avisos não lidos hoje ({len(av)}):\n\n" + "\n".join(
        f"[{a['gravidade'].upper()}] {a['titulo']}\n    {a['detalhe']}" for a in av) + (f"\n\nPortal: {link}" if link else "")
    return corpo, txt


def envio_diario(s, forcar=False, so_usuario=None) -> dict:
    """Manda a cada usuário ativo com e-mail os avisos não lidos. Devolve o resumo (enviados, sem avisos, erros)."""
    from .rotas_alertas import gerar_avisos
    c = config(s, com_senha=True)
    if not c["ativo"] and not forcar:
        return dict(ok=False, motivo="envio de e-mail desligado")
    res = dict(ok=True, enviados=[], sem_avisos=[], erros=[])
    q = select(db.Usuario).where(db.Usuario.ativo.is_(True))
    for u in s.scalars(q):
        if so_usuario and u.id != so_usuario:
            continue
        if not u.email or u.recebe_email is False:
            continue
        lidos = {x.chave for x in s.scalars(select(db.AvisoLido).where(db.AvisoLido.usuario_id == u.id))}
        try:
            av = [a for a in gerar_avisos(u, s) if a["chave"] not in lidos]
        except Exception as e:                 # noqa: BLE001
            res["erros"].append(f"{u.login}: não consegui montar os avisos ({e})")
            continue
        if not av:
            res["sem_avisos"].append(u.login)
            continue
        h, t = montar(u, av, (c.get("link_portal") or "").rstrip("/") + "/avisos" if c.get("link_portal") else "")
        try:
            enviar(c, [u.email], c["assunto"], h, t)
            res["enviados"].append(f"{u.login} ({len(av)})")
        except Exception as e:                 # noqa: BLE001
            res["erros"].append(f"{u.login}: {e}")
    s.add(db.Auditoria(acao="email diário", detalhe=f"enviados {len(res['enviados'])}, erros {len(res['erros'])}"))
    s.commit()
    return res


def _laco():
    while True:
        time.sleep(60)
        try:
            with db.SessionLocal() as s:
                c = config(s)
                if not c["ativo"]:
                    continue
                agora = dt.datetime.now()
                ult = db.ler_config(s, "email_ultimo_envio", "")
                if ult == agora.date().isoformat() or agora.strftime("%H:%M") < (c.get("hora") or "07:00"):
                    continue
                db.gravar_config(s, "email_ultimo_envio", agora.date().isoformat())
                s.commit()
                r = envio_diario(s)
                log.info("e-mail diário: %s", r)
        except Exception:                      # noqa: BLE001
            log.exception("falha no envio diário de e-mail")


def iniciar_agendador():
    global _iniciado
    if _iniciado:
        return
    _iniciado = True
    threading.Thread(target=_laco, name="email-diario", daemon=True).start()
