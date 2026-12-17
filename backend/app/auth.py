"""Login com usuário e senha próprios do portal + permissões por cliente."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select

from . import db

PERFIS = ("ADMIN", "PLANEJADOR", "CONSULTA", "PCP", "GESTOR", "COMPRADOR", "COMERCIAL", "CUSTOS")
VEEM_TODOS = ("ADMIN", "PCP", "GESTOR", "COMPRADOR")      # enxergam todos os clientes
SO_LEITURA = ("CONSULTA", "COMPRADOR", "COMERCIAL", "CUSTOS")       # não alteram a carteira
# CUSTOS (03/12/2026): informa o preço do PA por estado quando não há nota faturada; vê só a tela de preços.
# COMERCIAL (02/12/2026): só visualização da carteira dele — clientes ligados no cadastro do usuário (como o planejador).
# Vê pedidos, valores em R$, a fila dos insumos da Lipson e exporta Excel; NÃO grava nada (qualquer POST/PUT/DELETE é
# recusado aqui, exceto login/logout, troca da própria senha, marcar aviso como lido e gerar o Excel).
COMERCIAL_PODE_ENVIAR = ("/api/login", "/api/logout", "/api/me/senha", "/api/avisos/lidos", "/api/bi/exportar", "/api/pcp/mudancas/visto",
                         "/api/posso-atender", "/api/cenarios/calcular")       # simular não grava nada


def hash_senha(senha: str) -> str:
    sal = os.urandom(16)
    h = hashlib.scrypt(senha.encode(), salt=sal, n=2**14, r=8, p=1)
    return "scrypt$" + base64.b64encode(sal).decode() + "$" + base64.b64encode(h).decode()


def confere_senha(senha: str, armazenado: str) -> bool:
    try:
        _, s, h = armazenado.split("$")
        calc = hashlib.scrypt(senha.encode(), salt=base64.b64decode(s), n=2**14, r=8, p=1)
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


def chave_sessao() -> str:
    p = os.path.join(db.DATA_DIR, "chave_sessao.txt")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
    return open(p).read().strip()


def get_db():
    s = db.SessionLocal()
    try:
        yield s
    finally:
        s.close()


CUSTOS_PODE = {"/api/me", "/api/me/senha", "/api/logout", "/api/avisos/contagem"}


def usuario_atual(request: Request, s=Depends(get_db)) -> db.Usuario:
    uid = request.session.get("uid")
    u = s.get(db.Usuario, uid) if uid else None
    if not u or not u.ativo or int(request.session.get("sv") or 0) != int(u.sessao_versao or 0):
        raise HTTPException(401, "Faça login para continuar.")
    caminho = request.url.path
    # testes automáticos (TestClient): cliente "testclient" E servidor "testserver" E nenhum cabeçalho de proxy — o uvicorn troca
    # o endereço do cliente pelo X-Forwarded-For; sem esta última condição, alguém forjaria "testclient" por esse cabeçalho
    h = request.headers
    teste = (request.client is not None and request.client.host == "testclient" and request.url.hostname == "testserver"
             and not any(k in h for k in ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")))
    if u.trocar_senha and not teste and caminho not in ("/api/me", "/api/me/senha", "/api/logout"):
        raise HTTPException(403, "Primeiro acesso: troque a senha antes de continuar.")
    if u.perfil == "CUSTOS" and not (caminho.startswith("/api/custos/") or caminho in CUSTOS_PODE):
        raise HTTPException(403, "Perfil Custos: acesso só à tela Preços para Custos.")
    if u.perfil == "COMERCIAL" and request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in COMERCIAL_PODE_ENVIAR:
        raise HTTPException(403, "Perfil Comercial: só visualização (pode ver e exportar Excel, mas não alterar nada).")
    return u


def exige_admin(u: db.Usuario = Depends(usuario_atual)) -> db.Usuario:
    if u.perfil != "ADMIN":
        raise HTTPException(403, "Apenas o Administrador pode fazer isso.")
    return u


def clientes_permitidos(u: db.Usuario, s) -> list[db.Cliente]:
    q = select(db.Cliente).where(db.Cliente.ativo == True).order_by(db.Cliente.nome)  # noqa: E712
    todos = list(s.scalars(q))
    if u.perfil in VEEM_TODOS or u.acesso_geral:      # PCP programa, gestor e comprador veem todos
        return todos
    ids = {c.id for c in u.clientes}
    return [c for c in todos if c.id in ids]


def checa_cliente(u: db.Usuario, cliente_id: int, s, editar: bool = False) -> db.Cliente:
    c = s.get(db.Cliente, cliente_id)
    if not c or not c.ativo or c.id not in {x.id for x in clientes_permitidos(u, s)}:
        raise HTTPException(403, "Você não tem acesso a este cliente.")
    if editar and u.perfil in SO_LEITURA:
        raise HTTPException(403, "Seu perfil é só de consulta: pode ver e exportar, mas não alterar.")
    return c


def garantir_admin_inicial(s):
    if s.scalar(select(db.Usuario).limit(1)) is None:
        s.add(db.Usuario(nome="Administrador", login="admin", senha_hash=hash_senha("admin"),
                         perfil="ADMIN", acesso_geral=True, trocar_senha=True))
        s.commit()
