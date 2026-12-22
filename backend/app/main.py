"""API do Portal Análise de Carteira."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import unicodedata
import zlib
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, select
from starlette.middleware.sessions import SessionMiddleware

from . import db, exportacao as ex, gravacao as gv, impactos, servico, simulacao as sim
from .auth import (PERFIS, checa_cliente, chave_sessao, clientes_permitidos, confere_senha, exige_admin,
                   garantir_admin_inicial, get_db, hash_senha, sincronizar_clientes_sap_usuario, usuario_atual)
from .auth import VEEM_TODOS as VEEM_TODOS_
from .importacao import ErroImportacao, ler_arquivos, ler_lista_codigos

app = FastAPI(title="Portal Análise de Carteira", version="1.0",
              **({} if os.environ.get("PORTAL_DOCS") == "1" else dict(docs_url=None, redoc_url=None, openapi_url=None)))


@app.middleware("http")
async def _cabecalhos_seguranca(request: Request, call_next):
    r = await call_next(request)
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("X-Frame-Options", "DENY")
    r.headers.setdefault("Referrer-Policy", "same-origin")
    r.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    r.headers["Pragma"] = "no-cache"
    return r


@app.exception_handler(ValueError)
async def _valor_invalido(request: Request, exc: ValueError):
    # dado digitado fora do formato (texto em campo de número, data inválida…): 400 com mensagem, nunca erro 500
    import logging
    logging.getLogger(__name__).warning("valor inválido em %s: %s", request.url.path, exc)
    from fastapi.responses import JSONResponse as _J
    return _J(status_code=400, content={"detail": "Valor inválido em um dos campos. Confira números e datas (dd/mm/aaaa)."})


from sqlalchemy.exc import IntegrityError as _IntegrityError, OperationalError as _OperationalError   # noqa: E402


@app.exception_handler(_IntegrityError)
async def _gravou_junto(request: Request, exc: _IntegrityError):
    # WEB52 (robô de carga): duas pessoas gravando a MESMA linha no mesmo instante (ex.: dois PCP programando) — a segunda
    # recebe um aviso claro em vez de erro 500; nada fica pela metade (a gravação dela é desfeita).
    import logging
    logging.getLogger(__name__).warning("gravação simultânea em %s: %s", request.url.path, str(exc)[:200])
    from fastapi.responses import JSONResponse as _J
    return _J(status_code=409, content={"detail": "Outra pessoa acabou de gravar esta mesma linha. Atualize a tela e confira antes de gravar de novo."})


@app.exception_handler(_OperationalError)
async def _banco_ocupado(request: Request, exc: _OperationalError):
    import logging
    logging.getLogger(__name__).error("banco ocupado em %s: %s", request.url.path, str(exc)[:200])
    from fastapi.responses import JSONResponse as _J
    if "locked" in str(exc).lower():
        return _J(status_code=503, content={"detail": "O portal está ocupado gravando outra alteração. Tente de novo em alguns segundos."})
    return _J(status_code=500, content={"detail": "Erro no banco de dados do portal. Avise a TI."})
from . import limpa as _limpa
_limpa.instalar(app)          # tela limpa: sem depósito, sem "[estoque ...]" e sem "CLIENTE · " nos textos
app.add_middleware(SessionMiddleware, secret_key=chave_sessao(), session_cookie="portal_carteira",
                   max_age=60 * 60 * 12, same_site="lax")


@app.on_event("startup")
def _startup():
    db.criar_tabelas()
    with db.SessionLocal() as s:
        garantir_admin_inicial(s)
        gv.normalizar_prioridades(s)        # R2: prioridades repetidas de antes da regra → renumera pela data e avisa o planejador
        _completar_importacoes_antigas(s)
        try:                                 # R4/R8: sem foto do material ainda → foto inicial (as linhas completas passam a proteger a MP)
            if s.scalar(select(db.MaterialEstado).limit(1)) is None:
                tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
                g0 = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
                if g0 is not None:
                    _foto_material(s, g0, "INÍCIO DO HISTÓRICO", None)
        except Exception:                    # noqa: BLE001
            s.rollback()
        try:                                 # WEB44: cliente de apoio "CARGA" (simulação) sem grupo, usuário nem carteira → inativo
            c0 = s.scalar(select(db.Cliente).where(db.Cliente.nome == "CARGA", db.Cliente.ativo == True))  # noqa: E712
            if c0 is not None and not c0.grupo_economico \
                    and s.scalar(select(db.usuario_cliente.c.usuario_id).where(db.usuario_cliente.c.cliente_id == c0.id).limit(1)) is None \
                    and s.scalar(select(db.Importacao.id).where(db.Importacao.cliente_id == c0.id).limit(1)) is None:
                c0.ativo = False
                s.commit()
        except Exception:                    # noqa: BLE001
            s.rollback()
        if s.scalar(select(db.Meta).where(db.Meta.mes == "PADRAO")) is None:     # meta padrão (a diretoria muda na tela)
            s.add(db.Meta(mes="PADRAO", valor=45_000_000.0))
            s.commit()
    from . import sap_conector
    sap_conector.iniciar_agendador()     # busca automática no SAP (só roda quando a TI ativar a conexão)
    import threading
    threading.Thread(target=_aquecer_cache_inicial, daemon=True).start()


def _aquecer_cache_inicial():
    """Pré-calcula a última carga SAP global em background ao iniciar o serviço para a 1ª troca de cliente ser instantânea."""
    try:
        with db.SessionLocal() as s:
            tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
            g0 = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
            if g0 is not None:
                servico.calculo_global(g0, s, None)
    except Exception:                    # noqa: BLE001
        pass


def _completar_importacoes_antigas(s):
    """Importações feitas antes de o portal ler as abas LEAD TIME INSUMOS e IGNORAR não guardaram essas listas.
    Como o Excel original fica guardado, relê o arquivo uma vez e completa (sem precisar reimportar)."""
    for imp in s.scalars(select(db.Importacao).order_by(db.Importacao.id)):
        e = imp.get_entradas()
        if e.get("_abas_verificadas") or not imp.arquivo:
            continue
        try:
            lido = ler_arquivos([(imp.arquivo_nome or "carteira.xlsx", zlib.decompress(imp.arquivo))])
        except Exception:                          # arquivo antigo ilegível: deixa como está
            lido = dict(lead_time=None, ignorar=None)
        mudou = False
        if "lead_time" not in e and lido["lead_time"] is not None:
            e["lead_time"] = lido["lead_time"]; mudou = True
        if "ignorar" not in e and lido["ignorar"] is not None:
            e["ignorar"] = sorted(lido["ignorar"]); mudou = True
        e["_abas_verificadas"] = True
        imp.set_entradas(e)
        if mudou:
            out = servico.resultado(imp, s)
            imp.n_pas, imp.n_insumos = out["kpis"]["pas"], out["kpis"]["insumos"]
            imp.set_resultado(dict(kpis=out["kpis"], painel=[{k: v for k, v in p.items() if k != "insumos"} for p in out["painel"]],
                                   insumos=out["insumos"], pedidos=out["pedidos"]))
        s.commit()
    servico._cache.clear()


def _audit(s, u, acao, cliente_id=None, /, **det):
    s.add(db.Auditoria(usuario_id=u.id, cliente_id=cliente_id, acao=acao,
                       detalhe=json.dumps(det, ensure_ascii=False, default=str)))


def _d(v):
    return gv.d_(v)      # data inválida -> 400 (nunca erro 500)


# Credenciais Service Layer em memória por sessão (uid -> (login_sap, senha_sap)) — nunca persistem no banco em texto puro
_CRED_SL_MEM: dict[int, tuple[str, str]] = {}


def obter_credencial_sl_sessao(uid: int | None) -> tuple[str, str] | None:
    return _CRED_SL_MEM.get(int(uid)) if uid else None


# ------------------------------------------------------------------ login
def _login_service_layer(s, login_orig: str, lg: str, senha: str):
    """Autentica na Service Layer do SAP; se válido, cria/atualiza o usuário local e sincroniza clientes via HANA."""
    from . import sap_conector
    c = sap_conector.config(s)
    if not c.get("url") or not c.get("company_db") or not login_orig or not senha:
        return None
    sl = sap_conector.ServiceLayer(c["url"], c["company_db"], login_orig, senha, c.get("verificar_ssl", True))
    try:
        sl.login()
        sl.logout()
    except sap_conector.ErroSAP:
        return None
    sap_conector.invalidar_cache_clientes_usuario(login_orig)
    info_hana = sap_conector.clientes_do_usuario_hana(s, login_orig, forcar=True)
    eh_super = bool(info_hana.get("superuser")) if (info_hana and info_hana.get("existe_ousr")) else True
    perfil_ini = "ADMIN" if eh_super else "PLANEJADOR"
    nome_ini = (info_hana.get("nome_sap") if info_hana and info_hana.get("nome_sap") else login_orig)[:120]

    u = s.scalar(select(db.Usuario).where(db.Usuario.login == lg))
    if u is None:
        u = db.Usuario(login=lg, nome=nome_ini, perfil=perfil_ini, acesso_geral=eh_super, ativo=True,
                       trocar_senha=False, senha_hash=hash_senha(senha))
        s.add(u)
    elif u.ativo:
        u.senha_hash = hash_senha(senha)
    s.commit()
    s.refresh(u)
    sincronizar_clientes_sap_usuario(u, s, forcar=False)
    return u


@app.post("/api/login")
def login(request: Request, dados: dict = Body(...), s=Depends(get_db)):
    login_orig = str(dados.get("login", "")).strip()[:60]
    lg = login_orig.lower()
    senha = str(dados.get("senha", ""))[:200]
    ip = request.client.host if request.client else ""
    _tentativas_ok(lg, ip)
    u = s.scalar(select(db.Usuario).where(db.Usuario.login == lg))
    if not u or not u.ativo or not confere_senha(senha, u.senha_hash):
        u_sl = _login_service_layer(s, login_orig, lg, senha) if (not u or u.ativo) else None
        if not u_sl:
            _falhou(lg, ip)
            raise HTTPException(401, "Usuário ou senha incorretos.")
        u = u_sl
    _FALHAS.pop(("l", lg), None)
    if login_orig and senha:
        _CRED_SL_MEM[u.id] = (login_orig, senha)
    from . import sap_conector
    sap_conector.invalidar_cache_clientes_usuario(u.login)
    sincronizar_clientes_sap_usuario(u, s, forcar=True)
    request.session["uid"] = u.id
    request.session["sv"] = int(u.sessao_versao or 0)
    return _me(u, s)


# limite de tentativas de senha: 5 erros em 10 min (por usuário ou por computador) bloqueiam por 10 min
_FALHAS: dict = {}


def _tentativas_ok(login_: str, ip: str):
    agora = dt.datetime.now()
    for k in (("l", login_), ("i", ip)):
        xs = [t for t in _FALHAS.get(k, []) if (agora - t).total_seconds() < 600]
        _FALHAS[k] = xs
        if len(xs) >= (5 if k[0] == "l" else 20):
            raise HTTPException(429, "Muitas tentativas de senha erradas. Espere 10 minutos ou peça ao Administrador para redefinir a senha.")


def _falhou(login_: str, ip: str):
    agora = dt.datetime.now()
    for k in (("l", login_), ("i", ip)):
        _FALHAS.setdefault(k, []).append(agora)


@app.post("/api/logout")
def logout(request: Request, s=Depends(get_db)):
    uid = request.session.get("uid")
    if uid:
        _CRED_SL_MEM.pop(int(uid), None)
    u = s.get(db.Usuario, uid) if uid else None
    if u is not None and int(request.session.get("sv") or 0) == int(u.sessao_versao or 0):
        u.sessao_versao = int(u.sessao_versao or 0) + 1      # o cookie copiado antes do "Sair" deixa de valer
        s.commit()
    request.session.clear()
    return {"ok": True}


def _me(u, s):
    from . import sap_conector
    info_h = sap_conector.clientes_do_usuario_hana(s, u.login, forcar=False)
    eh_super = bool(info_h.get("superuser")) if (info_h and info_h.get("existe_ousr")) else (u.perfil == "ADMIN")
    return dict(id=u.id, nome=u.nome, login=u.login, perfil=u.perfil, acesso_geral=u.acesso_geral,
                superuser_sap=eh_super,
                trocar_senha=u.trocar_senha,
                clientes=[dict(id=c.id, nome=c.nome) for c in clientes_permitidos(u, s)])


@app.get("/api/me")
def me(u=Depends(usuario_atual), s=Depends(get_db)):
    return _me(u, s)


@app.post("/api/me/senha")
def trocar_senha(request: Request, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if not confere_senha(dados.get("atual", ""), u.senha_hash):
        raise HTTPException(400, "Senha atual incorreta.")
    nova = dados.get("nova", "")
    if len(nova) < 6:
        raise HTTPException(400, "A nova senha precisa ter pelo menos 6 caracteres.")
    u = s.get(db.Usuario, u.id)
    u.senha_hash, u.trocar_senha = hash_senha(nova), False
    u.sessao_versao = int(u.sessao_versao or 0) + 1       # outras sessões abertas com a senha antiga saem; esta continua
    s.commit()
    request.session["sv"] = u.sessao_versao
    return {"ok": True}


# ------------------------------------------------------------------ administração
@app.get("/api/admin/clientes")
def adm_clientes(u=Depends(exige_admin), s=Depends(get_db)):
    return [dict(id=c.id, nome=c.nome, lt_producao_padrao=c.lt_producao_padrao, ativo=c.ativo, grupo_economico=c.grupo_economico or "")
            for c in s.scalars(select(db.Cliente).order_by(db.Cliente.nome)) if c.nome != servico.CARGA_GLOBAL]


@app.post("/api/admin/clientes")
def adm_cliente_salvar(dados: dict = Body(...), u=Depends(exige_admin), s=Depends(get_db)):
    nome = str(dados.get("nome", "")).strip()
    if not nome:
        raise HTTPException(400, "Informe o nome do cliente.")
    c = s.get(db.Cliente, dados["id"]) if dados.get("id") else db.Cliente()
    dup = s.scalar(select(db.Cliente).where(db.Cliente.nome == nome))
    if dup and dup.id != c.id:
        raise HTTPException(400, "Já existe um cliente com esse nome.")
    c.nome = nome
    c.lt_producao_padrao = int(dados.get("lt_producao_padrao") or 30)
    c.ativo = bool(dados.get("ativo", True))
    if "grupo_economico" in dados:
        g = str(dados.get("grupo_economico") or "").strip()
        dupg = s.scalar(select(db.Cliente).where(db.Cliente.grupo_economico == g)) if g else None
        if dupg and dupg.id != c.id:
            raise HTTPException(400, f"O grupo econômico {g} já está ligado ao cliente {dupg.nome}.")
        c.grupo_economico = g or None
    s.add(c)
    _audit(s, u, "cliente_salvo", None, nome=nome)
    s.commit()
    return dict(id=c.id)


@app.get("/api/admin/usuarios")
def adm_usuarios(u=Depends(exige_admin), s=Depends(get_db)):
    return [dict(id=x.id, nome=x.nome, login=x.login, perfil=x.perfil, acesso_geral=x.acesso_geral, ativo=x.ativo,
                 email=x.email or "", recebe_email=x.recebe_email is not False, codigo_sap=x.codigo_sap or "",
                 clientes=[c.id for c in x.clientes]) for x in s.scalars(select(db.Usuario).order_by(db.Usuario.nome))]


@app.post("/api/admin/usuarios")
def adm_usuario_salvar(dados: dict = Body(...), u=Depends(exige_admin), s=Depends(get_db)):
    login_ = str(dados.get("login", "")).strip().lower()
    if not login_ or not str(dados.get("nome", "")).strip():
        raise HTTPException(400, "Informe nome e login.")
    if dados.get("perfil") not in PERFIS:
        raise HTTPException(400, "Perfil inválido.")
    x = s.get(db.Usuario, dados["id"]) if dados.get("id") else None
    dup = s.scalar(select(db.Usuario).where(db.Usuario.login == login_))
    if dup and (x is None or dup.id != x.id):
        raise HTTPException(400, "Já existe um usuário com esse login.")
    if x is None:
        if len(dados.get("senha") or "") < 6:
            raise HTTPException(400, "Defina uma senha inicial com pelo menos 6 caracteres.")
        x = db.Usuario(senha_hash=hash_senha(dados["senha"]), trocar_senha=True)
    elif dados.get("senha"):
        x.senha_hash, x.trocar_senha = hash_senha(dados["senha"]), True
        x.sessao_versao = int(x.sessao_versao or 0) + 1        # senha redefinida: quem estava logado com a antiga sai
    x.nome, x.login, x.perfil = dados["nome"].strip(), login_, dados["perfil"]
    x.acesso_geral = bool(dados.get("acesso_geral")) and x.perfil != "COMERCIAL"     # Comercial: só os clientes dele
    x.ativo = bool(dados.get("ativo", True))
    if "email" in dados:
        em = (dados.get("email") or "").strip()
        if em and ("@" not in em or " " in em):
            raise HTTPException(400, "E-mail inválido.")
        x.email = em or None
    if "recebe_email" in dados:
        x.recebe_email = bool(dados["recebe_email"])
    if "codigo_sap" in dados:
        cs = str(dados.get("codigo_sap") or "").split(" - ")[0].strip()
        if cs and s.scalar(select(db.Usuario).where(db.Usuario.codigo_sap == cs, db.Usuario.id != (x.id or 0))):
            raise HTTPException(400, f"O código SAP {cs} já está em outro usuário.")
        x.codigo_sap = cs or None
    x.clientes = list(s.scalars(select(db.Cliente).where(db.Cliente.id.in_(dados.get("clientes") or []))))
    s.add(x)
    _audit(s, u, "usuario_salvo", None, login=login_, perfil=x.perfil, acesso_geral=x.acesso_geral,
           clientes=[c.nome for c in x.clientes])
    s.commit()
    return dict(id=x.id)


# ------------------------------------------------------------------ cadastros por cliente
def _lista_codigos(model, cliente_id, s):
    return list(s.scalars(select(model).where(model.cliente_id == cliente_id).order_by(model.codigo)))


@app.get("/api/clientes/{cid}/lead-times")
def lead_times(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    return [dict(codigo=r.codigo, dias=r.dias) for r in _lista_codigos(db.LeadTime, cid, s)]


@app.put("/api/clientes/{cid}/lead-times")
def lead_times_salvar(cid: int, itens: list = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s, editar=True)
    s.execute(delete(db.LeadTime).where(db.LeadTime.cliente_id == cid))
    vistos = set()
    for it in itens:
        cod = str(it.get("codigo", "")).strip()
        if cod and cod not in vistos and it.get("dias") not in (None, ""):
            vistos.add(cod)
            s.add(db.LeadTime(cliente_id=cid, codigo=cod[:80], dias=gv.num(it["dias"], f"o lead time de {cod[:30]}", 0, 720)))
    _audit(s, u, "lead_times", cid, qtd=len(vistos))
    s.commit()
    servico.invalidar(cid)
    return {"ok": True, "qtd": len(vistos)}


@app.post("/api/clientes/{cid}/lead-times/importar")
async def lead_times_importar(cid: int, arquivo: UploadFile = File(...), u=Depends(usuario_atual), s=Depends(get_db)):
    itens = [dict(codigo=str(a).strip(), dias=b) for a, b in ler_lista_codigos(await arquivo.read(), 2) if b not in (None, "")]
    return lead_times_salvar(cid, itens, u, s)


@app.get("/api/clientes/{cid}/ignorar")
def ignorar(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    return [dict(codigo=r.codigo, descricao=r.descricao) for r in _lista_codigos(db.Ignorar, cid, s)]


@app.put("/api/clientes/{cid}/ignorar")
def ignorar_salvar(cid: int, itens: list = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s, editar=True)
    s.execute(delete(db.Ignorar).where(db.Ignorar.cliente_id == cid))
    vistos = set()
    for it in itens:
        cod = str(it.get("codigo", "")).strip()
        if cod and cod not in vistos:
            vistos.add(cod)
            s.add(db.Ignorar(cliente_id=cid, codigo=cod, descricao=it.get("descricao") or ""))
    _audit(s, u, "ignorar", cid, qtd=len(vistos))
    s.commit()
    servico.invalidar(cid)
    return {"ok": True, "qtd": len(vistos)}


@app.get("/api/clientes/{cid}/insumos-config")
def insumos_config(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    imp = _ultima(cid, s)
    e = imp.get_entradas()
    if "ref" in e:                                   # carga SAP: os lead times vêm da aba LEAD_TIME da carga global
        g = s.get(db.Importacao, e["ref"])
        e = g.get_entradas() if g else e
    return dict(importacao=dict(id=imp.id, data_base=imp.data_base.isoformat()),
                lead_time_da_planilha=e.get("lead_time") is not None, ignorar_da_planilha=e.get("ignorar") is not None,
                itens=servico.config_insumos(imp, s, _ops(u, imp, s)))


@app.put("/api/clientes/{cid}/insumos-config")
def insumos_config_salvar(cid: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """dados: {codigo, lead_time?: número|null (null = voltar ao da planilha), ignorar?: true|false|null, observacao?}"""
    n = gv.norm_insumo(dados)
    if sim.ops_de(u, cid, s) is not None:
        checa_cliente(u, cid, s)
        sim.registrar(s, u, cid, dict(tipo="insumo", dados=n))
        return {"ok": True, "simulacao": True}
    checa_cliente(u, cid, s, editar=True)
    gv.grava_insumo(s, u, cid, n)
    s.commit()
    servico.invalidar(cid)
    return {"ok": True}


# ------------------------------------------------------------------ importação
@app.post("/api/clientes/{cid}/importacoes")
async def importar(cid: int, arquivos: list[UploadFile] = File(...), observacao: str = Form(""),
                   data_base: str = Form(""), u=Depends(usuario_atual), s=Depends(get_db)):
    try:
        cli = checa_cliente(u, cid, s, editar=True)
        inativo = False
    except HTTPException:
        # WEB44: o cliente de apoio usado para subir a carga SAP sai da lista (fica inativo); o Administrador continua podendo
        # subir a carga SAP (que vale para todos) por ele — só a carga SAP, nunca a carteira de um cliente inativo
        c0 = s.get(db.Cliente, cid)
        if u.perfil != "ADMIN" or c0 is None or c0.ativo:
            raise
        cli, inativo = c0, True
    conteudos = [(a.filename, await a.read()) for a in arquivos]
    try:
        lido = ler_arquivos(conteudos, _d(data_base) or dt.date.today())
    except ErroImportacao as e:
        return JSONResponse(status_code=400, content=dict(erro="A importação não foi feita. Corrija e tente de novo.", detalhes=e.erros))
    if lido.get("clientes_carga") is not None:
        return _importar_carga_sap(lido, conteudos, data_base, observacao, u, s, host=cli)
    if inativo:
        raise HTTPException(403, "Você não tem acesso a este cliente.")
    imp = db.Importacao(cliente_id=cid, usuario_id=u.id, data_base=_d(data_base) or dt.date.today(),
                        arquivo_nome=" + ".join(n for n, _ in conteudos),
                        arquivo=zlib.compress(conteudos[0][1]) if len(conteudos) == 1 else None,
                        n_geral=len(lido["geral"]), n_pdv=len(lido["pdv"]),
                        avisos="\n".join(lido["avisos"]), observacao=observacao)
    ent_dict = dict(geral=lido["geral"], pdv=lido["pdv"], origem=lido["origem"], _abas_verificadas=True)
    if lido["lead_time"] is not None:
        # lead time vem da planilha: fica guardado na importação (histórico fiel) e atualiza o cadastro do cliente
        ent_dict["lead_time"] = lido["lead_time"]
        s.execute(delete(db.LeadTime).where(db.LeadTime.cliente_id == cid))
        for cod, dias in lido["lead_time"].items():
            s.add(db.LeadTime(cliente_id=cid, codigo=cod, dias=dias))
    if lido.get("codigo_cliente") is not None:
        ent_dict["codigo_cliente"] = lido["codigo_cliente"]
    if lido.get("lt_producao_padrao") is not None:       # carga SAP: prazo padrão da carga (32 dias corridos)
        ent_dict["lt_producao_padrao"] = lido["lt_producao_padrao"]
    for k in ("linhas_info", "donos", "faturados", "lt_por_ordem", "fornecedores", "pc_linhas", "parametros", "lotes_vencer", "precos_pc", "faturados_linhas", "faturados_nf", "operacoes", "recursos", "recebimentos", "ops_beas", "apontamentos", "paradas", "itens_producao", "estoque_minimo", "dias_alerta_vencimento", "pcs_sem_necessidade", "estoque_lotes", "nomes_itens", "validade_entrega", "janela_validade_entrega", "cadastro_pa"):        # carga SAP: cliente/valor por linha, dono da conta, faturados
        if lido.get(k) is not None:
            ent_dict[k] = lido[k]
    if lido["ignorar"] is not None:
        ent_dict["ignorar"] = sorted(lido["ignorar"])
        s.execute(delete(db.Ignorar).where(db.Ignorar.cliente_id == cid))
        for cod, desc in lido["ignorar"].items():
            s.add(db.Ignorar(cliente_id=cid, codigo=cod, descricao=desc))
    imp.set_entradas(ent_dict)
    s.add(imp)
    s.flush()
    out = servico.resultado(imp, s)
    imp.n_pas, imp.n_insumos = out["kpis"]["pas"], out["kpis"]["insumos"]
    imp.set_resultado(dict(kpis=out["kpis"], painel=[{k: v for k, v in p.items() if k != "insumos"} for p in out["painel"]],
                           insumos=out["insumos"], pedidos=out["pedidos"]))
    _audit(s, u, "importacao", cid, importacao=imp.id, arquivo=imp.arquivo_nome, linhas=imp.n_geral)
    s.commit()
    _foto_material(s, imp, "IMPORTAÇÃO DA PLANILHA", u.id, cli.nome)
    return dict(id=imp.id, cliente=cli.nome, kpis=out["kpis"], avisos=lido["avisos"], pendentes=out["pendentes"])


def _foto_material(s, imp, origem, uid, cliente=""):
    """R4: foto do material de toda a carteira depois da carga (eventos com a causa, insumo a insumo)."""
    try:
        from . import material
        ent_ = servico.base_da_carga(imp, s)[1]          # WEB47: os lotes da carga (qual lote venceu / foi bloqueado / baixou)
        material.fotografar(s, servico.calculo_global(imp, s), origem, uid, cliente, entradas=ent_)
        # R8: as linhas que ficaram completas nesta carga passam a proteger a MP — recalcula já com elas (o conjunto de
        # linhas completas não muda; só as incompletas podem esperar mais) e grava a foto final
        material.fotografar(s, servico.calculo_global(imp, s), origem, uid, cliente, entradas=ent_)
    except Exception as ex:                # noqa: BLE001 — a importação já foi gravada; o histórico não pode derrubá-la
        import logging
        logging.getLogger(__name__).exception("foto do material")
        s.rollback()
        _falha_carga(s, imp, "Foto do material (histórico de perdas e porquê dos PCs)", str(ex) or type(ex).__name__, commit=True)
    try:                                   # WEB48: conferência automática da carga (contas que têm de fechar)
        from . import conferencia_carga
        conferencia_carga.rodar(s, imp)
    except Exception as ex:                # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("conferência da carga")
        s.rollback()
        _falha_carga(s, imp, "Conferência automática da carga", str(ex) or type(ex).__name__, commit=True)


def _falha_carga(s, g, parte, erro, impede_compra=False, commit=False):
    """WEB50: parte da carga que não foi lida/calculada — vira aviso e aparece na Validação (antes ficava em silêncio)."""
    from . import saude_carga
    saude_carga.falha(s, parte, erro, impede_compra=impede_compra, carga_id=getattr(g, "id", None), commit=commit)


def _nome_norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9]", "", t)


def _importar_carga_sap(lido, conteudos, data_base, observacao, u, s, host=None):
    """Carga SAP = uma carga só para todos os clientes. Guarda a carga inteira num cliente técnico e cria, para cada
    grupo econômico da carga, uma importação do cliente que aponta para ela (o portal calcula tudo junto e mostra
    a cada cliente só os pedidos dele). Clientes são ligados pelo código do grupo, depois pelo nome; senão, criados."""
    if u.perfil != "ADMIN":
        return JSONResponse(status_code=403, content=dict(erro="A carga SAP vale para todos os clientes: só o Administrador pode importar.",
                                                          detalhes=[]))
    hoje = _d(data_base) or dt.date.today()
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    if tec is None:
        tec = db.Cliente(nome=servico.CARGA_GLOBAL, ativo=False, lt_producao_padrao=lido.get("lt_producao_padrao") or 32)
        s.add(tec)
        s.flush()
    nome_arq = " + ".join(n for n, _ in conteudos)
    g = db.Importacao(cliente_id=tec.id, usuario_id=u.id, data_base=hoje, arquivo_nome=nome_arq,
                      arquivo=zlib.compress(conteudos[0][1]) if conteudos and conteudos[0][1] else None,
                      n_geral=len(lido["geral"]), n_pdv=len(lido["pdv"]),
                      avisos="\n".join(lido["avisos"]), observacao=observacao)
    ent = dict(geral=lido["geral"], pdv=lido["pdv"], origem=lido["origem"], _abas_verificadas=True,
               lead_time=lido["lead_time"], ignorar=sorted(lido["ignorar"] or {}),
               codigo_cliente=lido.get("codigo_cliente") or {}, lt_producao_padrao=lido.get("lt_producao_padrao"))
    for k in ("linhas_info", "donos", "faturados", "lt_por_ordem", "fornecedores", "pc_linhas", "parametros", "conferencia",
              "lotes_vencer", "precos_pc", "faturados_linhas", "faturados_nf", "operacoes", "recursos", "recebimentos", "ops_beas", "apontamentos", "paradas", "itens_producao", "estoque_minimo", "dias_alerta_vencimento", "pcs_sem_necessidade", "estoque_lotes", "nomes_itens", "validade_entrega", "janela_validade_entrega", "cadastro_pa"):
        if lido.get(k) is not None:
            ent[k] = lido[k]
    # liga cada grupo econômico da carga a um cliente do portal
    todos = [c for c in s.scalars(select(db.Cliente)) if c.id != tec.id]
    por_grupo = {c.grupo_economico: c for c in todos if c.grupo_economico}
    por_nome = {_nome_norm(c.nome): c for c in todos}
    ids, ligados, criados = {}, [], []
    for rotulo, grupo in sorted(lido["clientes_carga"].items()):
        c = por_grupo.get(grupo) if grupo else None
        como = "código do grupo"
        if c is None:
            c = por_nome.get(_nome_norm(rotulo))
            como = "nome"
            if c is not None and grupo and not c.grupo_economico:
                c.grupo_economico = grupo
        if c is None:
            c = db.Cliente(nome=rotulo, grupo_economico=grupo or None, lt_producao_padrao=lido.get("lt_producao_padrao") or 32)
            s.add(c)
            s.flush()
            criados.append(f"{rotulo} (grupo {grupo or '—'})")
        else:
            ligados.append(f"{rotulo} → {c.nome} (pelo {como})" + ("" if c.ativo else " — cliente INATIVO no portal: não aparece até ser reativado"))
        ids[rotulo] = c.id
    ent["clientes_ids"] = ids
    apoio = []
    if host is not None and host.ativo and host.id not in ids.values() and not host.grupo_economico:
        # WEB44: cliente usado só para subir a carga (ex.: "CARGA" da simulação) — sem grupo, sem usuário e sem carteira própria:
        # sai da lista de clientes (fica inativo; nada é apagado).
        tem_usuario = s.scalar(select(db.usuario_cliente.c.usuario_id).where(db.usuario_cliente.c.cliente_id == host.id).limit(1))
        tem_carteira = s.scalar(select(db.Importacao.id).where(db.Importacao.cliente_id == host.id).limit(1))
        if tem_usuario is None and tem_carteira is None:
            host.ativo = False
            apoio.append(f"O cliente \"{host.nome}\" foi usado só para subir a carga e saiu da lista de clientes (ficou inativo; nada foi apagado).")
    g.set_entradas(ent)
    s.add(g)
    s.flush()
    from . import saude_carga
    saude_carga.iniciar(s, g)
    # WEB50: a linha do PV não se perde quando a data muda no SAP (programação e material vão para a identidade nova)
    # e a vida de cada linha do PV fica registrada (pv_eventos)
    try:
        from . import historico_pv
        ant_ = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id, db.Importacao.id < g.id)
                        .order_by(db.Importacao.id.desc()).limit(1))
        g._rec_pv = historico_pv.reconciliar(s, g, ant_, ids)
    except Exception:                                # noqa: BLE001 — o histórico não pode derrubar a carga
        import logging
        logging.getLogger(__name__).exception("histórico do PV")
        _falha_carga(s, g, "Histórico do pedido de venda e programação mantida", "não foi possível comparar com a carga anterior")
    resumo_cli, kt = [], {}
    from . import sap_conector as _sc
    total_cli = max(1, len(ids))
    for idx_cli, (rotulo, cid) in enumerate(ids.items(), 1):
        if _sc._progresso.get("rodando"):
            _sc.atualizar_progresso(84 + int(14 * idx_cli / total_cli), f"Calculando MRP: {rotulo} ({idx_cli}/{total_cli})...")
        imp = db.Importacao(cliente_id=cid, usuario_id=u.id, data_base=hoje, arquivo_nome=nome_arq, arquivo=None,
                            n_geral=len(lido["geral"]), n_pdv=len(lido["pdv"]), avisos="\n".join(lido["avisos"]),
                            observacao=(observacao + " | " if observacao else "") + "carga SAP (todos os clientes)")
        imp.set_entradas(dict(ref=g.id, cliente_carga=rotulo, grupo=lido["clientes_carga"][rotulo], _abas_verificadas=True))
        s.add(imp)
        s.flush()
        out = servico.resultado(imp, s)
        imp.n_pas, imp.n_insumos = out["kpis"]["pas"], out["kpis"]["insumos"]
        imp.set_resultado(dict(kpis=out["kpis"], painel=[{k: v for k, v in p.items() if k != "insumos"} for p in out["painel"]],
                               insumos=out["insumos"], pedidos=out["pedidos"]))
        resumo_cli.append(dict(id=cid, nome=s.get(db.Cliente, cid).nome, pas=out["kpis"]["pas"]))
        for k, v in out["kpis"].items():
            kt[k] = kt.get(k, 0) + v
    try:            # insumos e pedidos de compra são da carga inteira: somar por cliente conta o mesmo PC várias vezes
        kg = servico.calculo_global(imp, s)["kpis"]
        for k in ("insumos", "insumos_com_falta", "pcs_atrasados"):
            if k in kg:
                kt[k] = kg[k]
    except Exception as ex:                          # noqa: BLE001
        _falha_carga(s, g, "Totais da carga (insumos e pedidos de compra)", str(ex) or type(ex).__name__)
    for _parte, _erro in (servico.FALHAS_CALCULO.pop(g.id, None) or {}).items():   # WEB50: falhas do cálculo viram aviso
        _falha_carga(s, g, _parte, _erro)
    try:
        _mudancas_da_carga(s, g)
    except Exception as ex:                          # noqa: BLE001 — aviso é extra; a importação vale mesmo assim
        _falha_carga(s, g, "O que mudou na carga (avisos de PV e PC)", str(ex) or type(ex).__name__)
    av_plan = _planejadores_do_sap(s, u, lido.get("planejadores") or {}, ids)
    av_plan += _comprador_lipson_do_sap(s, u, lido.get("comprador_lipson"))
    _audit(s, u, "importacao_carga_sap", None, importacao=g.id, arquivo=nome_arq, clientes=len(ids))
    s.commit()
    _foto_material(s, g, "CARGA SAP", u.id)
    from . import hana_relatorios
    hana_relatorios.disparar_snapshot_async(g.id)
    avisos = list(lido["avisos"]) + av_plan
    avisos.insert(0, f"Clientes da carga: {len(ids)} — ligados {len(ligados)}, criados {len(criados)}.")
    avisos[1:1] = apoio + [f"Ligado: {x}" for x in ligados] + [f"Criado no portal: {x} — confira o nome e libere para os planejadores em Clientes e Usuários." for x in criados]
    return dict(id=g.id, cliente="todos os clientes da carga SAP", kpis=kt, avisos=avisos, pendentes=[], clientes=resumo_cli,
                carga_sap=True)


def _mudancas_da_carga(s, g):
    """Compara a carga nova com a anterior (carga SAP global) e guarda as mudanças que viram aviso na Central de Avisos:
    PV novo, PV que saiu (faturado ou cancelado), data do PV, PC recebido / adiado / antecipado."""
    from . import comparacao
    ant = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == g.cliente_id, db.Importacao.id < g.id).order_by(db.Importacao.id.desc()).limit(1))
    if ant is None:
        return
    r = comparacao.comparar(ant, g, s)
    me = r.get("mudancas_entrada") or {}
    itens = []
    for x in me.get("pdv") or []:
        cli, ped = (x.get("pedido") or " · ").split(" · ", 1) if " · " in (x.get("pedido") or "") else ("", x.get("pedido") or "")
        tit = {"NOVO": f"Pedido novo no SAP: {cli} {ped}", "SAIU": (f"Pedido faturado: {cli} {ped} (NF {x['faturado']['nota']})" if x.get("faturado")
                                                                    else f"Pedido saiu da carteira: {cli} {ped}"),
               "DATA": f"Pedido com data nova: {cli} {ped}", "QUANTIDADE": f"Pedido com quantidade nova: {cli} {ped}"}.get(x.get("mudanca"), f"Pedido mudou: {cli} {ped}")
        itens.append(dict(chave=x.get("id") or "", cliente=cli, titulo=tit, texto=(x.get("texto") or "").replace(f"{cli} · ", ""), tela="historico"))
    for x in me.get("pcs") or []:
        desc = x.get("descricao") or ""
        dono = desc.split(" [estoque ")[-1].rstrip("]").split(":")[0].strip() if " [estoque " in desc else ""
        tit = {"SUMIU": "Pedido de compra recebido" if x.get("recebido") else "Pedido de compra saiu da lista", "DATA": "Pedido de compra com data nova",
               "NOVO": "Pedido de compra novo", "QUANTIDADE": "Pedido de compra com quantidade nova"}.get(x.get("mudanca"), "Pedido de compra mudou")
        itens.append(dict(chave=x.get("id") or "", cliente="", dono=dono if dono.upper() != "LIPSON" else "",
                          titulo=f"{tit}: {x.get('numero')} · {str(x.get('codigo') or '').split('@')[0]}", texto=x.get("texto") or "", tela="pedidos"))
    db.gravar_config(s, "mudancas_carga", dict(carga_id=g.id, data_base=g.data_base.isoformat(), itens=itens))
    s.commit()


def _comprador_lipson_do_sap(s, u, cl: dict | None) -> list[str]:
    """WEB52 (Guilherme, 09/12): quem compra para a Lipson é o "Comprador" do parceiro de negócio da Lipson no SAP (sempre
    um), como os planejadores dos clientes. Gestor e Administrador também têm acesso. Guarda em config `comprador_lipson`."""
    if not cl or not cl.get("codigo"):
        return []
    ant = db.ler_config(s, "comprador_lipson") or {}
    us = s.scalar(select(db.Usuario).where(db.Usuario.codigo_sap == str(cl["codigo"]), db.Usuario.ativo == True))  # noqa: E712
    novo = dict(codigo=str(cl["codigo"]), nome=cl.get("nome") or "", usuario_id=us.id if us else None, usuario=us.nome if us else None)
    db.gravar_config(s, "comprador_lipson", novo)
    if us is None:
        return [f"Comprador da Lipson no SAP sem usuário no portal: {cl['codigo']} - {cl.get('nome') or ''}. Cadastre o código SAP no usuário em Clientes e Usuários."]
    if ant.get("usuario_id") != us.id:
        _audit(s, u, "comprador_lipson_sap", None, usuario=us.login, codigo=str(cl["codigo"]))
        return [f"Comprador da Lipson (SAP {cl['codigo']}): {us.nome}."]
    return []


def _planejadores_do_sap(s, u, plan: dict, ids: dict) -> list[str]:
    """Carteira de cada PLANEJADOR refeita a cada carga: os clientes da carga cujo "Comprador" no parceiro de negócio do SAP
    é o código SAP do usuário. Clientes que não estão na carga (ex.: carteira por planilha) ficam como estão."""
    if not plan:
        return []
    na_carga = set(ids.values())
    por_cod, nomes = {}, {}
    for rotulo, lst in plan.items():
        for x in lst:
            if rotulo in ids:
                por_cod.setdefault(str(x["codigo"]).strip(), set()).add(ids[rotulo])
                nomes[str(x["codigo"]).strip()] = x.get("nome") or ""
    av, usados = [], set()
    for us in s.scalars(select(db.Usuario).where(db.Usuario.perfil == "PLANEJADOR", db.Usuario.ativo == True)):  # noqa: E712
        cod = (us.codigo_sap or "").strip()
        if not cod:
            continue
        usados.add(cod)
        atuais = {c.id for c in us.clientes}
        novos = (atuais - na_carga) | por_cod.get(cod, set())
        if novos != atuais:
            us.clientes = [s.get(db.Cliente, i) for i in sorted(novos)]
            ent_ = sorted(s.get(db.Cliente, i).nome for i in novos - atuais)
            sai_ = sorted(s.get(db.Cliente, i).nome for i in atuais - novos)
            av.append(f"Planejador {us.nome} (SAP {cod}): " + "; ".join(x for x in (f"entrou {', '.join(ent_)}" if ent_ else "", f"saiu {', '.join(sai_)}" if sai_ else "") if x) + ".")
            _audit(s, u, "carteira_planejador_sap", None, usuario=us.login, entrou=ent_, saiu=sai_)
    for cod in sorted(set(por_cod) - usados):
        cl_ = sorted(s.get(db.Cliente, i).nome for i in por_cod[cod])
        av.append(f"Planejador do SAP sem usuário no portal: {cod} - {nomes.get(cod, '')} ({', '.join(cl_)}). Cadastre o código SAP no usuário em Clientes e Usuários.")
    return av or ["Carteira dos planejadores: sem mudança (o planejador de cada cliente no SAP é o mesmo da última carga)."]


@app.get("/api/clientes/{cid}/importacoes")
def importacoes(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    q = select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc())
    return [dict(id=i.id, criado_em=i.criado_em.isoformat(timespec="minutes"), data_base=i.data_base.isoformat(),
                 usuario=i.usuario.nome, arquivo=i.arquivo_nome, n_pas=i.n_pas, n_insumos=i.n_insumos,
                 observacao=i.observacao, avisos=(i.avisos or "").count("\n") + (1 if i.avisos else 0),
                 kpis=(i.get_resultado() or {}).get("kpis")) for i in s.scalars(q)]


class ImportacaoTodos:
    """Importação virtual (id 0) da opção "Todos os meus clientes": a carga SAP global recortada nos clientes que o
    usuário vê. Cada linha leva o cliente_id do portal (para gravar decisões no cliente certo)."""
    def __init__(self, base, nomes, mapa):
        self._b, self._nomes, self.mapa = base, nomes, mapa
        self.id, self.cliente_id, self.data_base, self.criado_em = 0, base.cliente_id, base.data_base, base.criado_em
        self.usuario, self.arquivo_nome, self.avisos, self.observacao = base.usuario, base.arquivo_nome, None, base.observacao

    def get_entradas(self):
        eb = servico._get_entradas_mem(self._b)
        return dict(ref=eb.get("ref") or self._b.id, cliente_carga=sorted(self._nomes), todos=True)


def _todos(u, s) -> ImportacaoTodos:
    """Clientes que o usuário vê, pela última importação de cada um (só os da carga SAP) — em 1 única query sem ler blobs pesados."""
    from sqlalchemy import func
    permitidos = clientes_permitidos(u, s)
    if not permitidos:
        raise HTTPException(404, "Nenhum cliente com carga SAP importada.")
    cids = [c.id for c in permitidos]
    sub = select(func.max(db.Importacao.id)).where(db.Importacao.cliente_id.in_(cids)).group_by(db.Importacao.cliente_id)
    ultimas = list(s.scalars(select(db.Importacao).where(db.Importacao.id.in_(sub))))
    nomes, mapa, base, base_ref = set(), {}, None, -1
    for imp in ultimas:
        e = servico._get_entradas_mem(imp)
        if "ref" not in e:
            continue
        r = e["ref"]
        if base is None or r > base_ref or (r == base_ref and imp.id > base.id):
            base, base_ref = imp, r
        nomes.add(e["cliente_carga"])
        mapa[e["cliente_carga"]] = imp.cliente_id
    if base is None:
        raise HTTPException(404, "Nenhum cliente com carga SAP importada.")
    return ImportacaoTodos(base, nomes, mapa)


def com_cliente_id(out: dict, imp) -> dict:
    """Na opção Todos, cada linha do painel recebe o id do cliente no portal."""
    if isinstance(imp, ImportacaoTodos):
        out = dict(out, painel=[dict(p, cliente_id=imp.mapa.get(p.get("cliente"))) for p in out["painel"]], todos=True)
    return out


def _imp(iid, u, s, editar=False) -> db.Importacao:
    if iid == 0:
        return _todos(u, s)
    imp = s.get(db.Importacao, iid)
    if not imp:
        raise HTTPException(404, "Importação não encontrada.")
    checa_cliente(u, imp.cliente_id, s, editar)
    return imp


def _ultima(cid, s):
    imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc()).limit(1))
    if not imp:
        raise HTTPException(404, "Este cliente ainda não tem carteira importada.")
    return imp


def _carteira_vazia(cli: db.Cliente | None, s) -> dict:
    """Retorno limpo (HTTP 200) para grupos econômicos do @SPS_GRUPOECONOMICO que não possuem pedidos abertos na carga atual."""
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    dt_iso = g.data_base.isoformat() if g else dt.date.today().isoformat()
    criado_iso = g.criado_em.isoformat(timespec="minutes") if g and g.criado_em else dt.datetime.now().isoformat(timespec="minutes")
    return dict(
        hoje=dt_iso,
        sem_pedidos_abertos=True,
        cliente_carga=cli.nome if cli else "",
        kpis=dict(pas=0, no_prazo=0, atrasam_aguardam_pc=0, programacao_vencida=0, falta_comprar=0,
                  produzidos=0, sem_data=0, priorizados=0, insumos=0, insumos_com_falta=0, pcs_atrasados=0),
        painel=[],
        insumos=[],
        pedidos=dict(todos=[], atrasados=[]),
        impacto=dict(resumo=[], linhas=[]),
        pendentes=[],
        importacao=dict(id=0, data_base=dt_iso, criado_em=criado_iso, usuario="", arquivo="", avisos=[]),
    )


@app.get("/api/clientes/{cid}/atual")
def atual(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    if cid == 0:                                   # "Todos os meus clientes"
        try:
            return resultado(0, u, s)
        except HTTPException as ex_http:
            if ex_http.status_code == 404:
                return _carteira_vazia(None, s)
            raise
    c = checa_cliente(u, cid, s)
    imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc()).limit(1))
    if not imp:
        return _carteira_vazia(c, s)
    return resultado(imp.id, u, s)


def _ops(u, imp, s):
    """Rascunho do modo simulação do usuário (só vale para a importação mais recente do cliente)."""
    if isinstance(imp, ImportacaoTodos):
        return None
    ops = sim.ops_de(u, imp.cliente_id, s)
    if ops is None:
        return None
    ult = s.scalar(select(db.Importacao.id).where(db.Importacao.cliente_id == imp.cliente_id).order_by(db.Importacao.id.desc()).limit(1))
    return ops if ult == imp.id else None


@app.get("/api/importacoes/{iid}/resultado")
def resultado(iid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    imp = _imp(iid, u, s)
    ops = _ops(u, imp, s)
    from .rotas_gestor import classe_mes, dia_corte
    corte = dia_corte(s)
    res_raw = servico.resultado(imp, s, ops)
    ve_todos = (u.perfil in VEEM_TODOS_ or bool(u.acesso_geral))

    # Cache de resposta JSON já limpa e mascarada: trocar de cliente (ou ativar simulação ainda sem mudanças) responde em ~1 ms
    ops_vazio = not ops
    if ops_vazio:
        escopo_usr = "ALL" if ve_todos else f"U{u.id}"
        nomes_chave = tuple(getattr(imp, "_nomes", ())) if iid == 0 else ()
        chave_resp = ("json_resp", iid, nomes_chave, res_raw.get("_chave_cache"), corte, escopo_usr)
        with servico._lock:
            pronto = servico._cache.get(chave_resp)
        if pronto is not None:
            return Response(pronto, media_type="application/json", headers={"x-portal-limpo": "1"})

    out = com_cliente_id(servico.publico(res_raw), imp)
    out["dia_corte_risco"] = corte
    out["painel"] = [dict(p, classe_mes=c, risco_motivo=m) for p in out.get("painel") or [] for c, m in [classe_mes(p, corte)]]
    if not ve_todos and isinstance(out.get("impacto"), dict):
        # "Priorizando…" e "Pioraram/Melhoraram" só com as linhas que o planejador vê (não a carteira de todos os clientes)
        from .motor.visoes import resumo_impacto
        meus = {p["ordem_pa"] for p in out.get("painel") or []}
        lin = [l for l in out["impacto"].get("linhas") or [] if l.get("ordem_pa") in meus]
        out["impacto"] = dict(out["impacto"], linhas=lin, resumo=resumo_impacto(lin))
    out["importacao"] = dict(id=imp.id, data_base=imp.data_base.isoformat(), criado_em=imp.criado_em.isoformat(timespec="minutes"),
                             usuario=imp.usuario.nome, arquivo=imp.arquivo_nome, avisos=(imp.avisos or "").split("\n") if imp.avisos else [])

    if ops_vazio:
        from .mascara import de_usuario
        dados_limpos = out
        m_ = de_usuario(u, s)
        if m_ is not None:
            dados_limpos = m_.aplica(dados_limpos)
        corpo_json = json.dumps(_limpa.tudo(dados_limpos, _limpa.re_clientes()), ensure_ascii=False, default=str).encode("utf-8")
        with servico._lock:
            resps = [k for k in servico._cache if k[0] == "json_resp"]
            if len(resps) > 80:
                for k in resps[:40]:
                    servico._cache.pop(k, None)
            servico._cache[chave_resp] = corpo_json
        return Response(corpo_json, media_type="application/json", headers={"x-portal-limpo": "1"})

    # Mesmo em simulação com mudanças, entrega o JSON já limpo com x-portal-limpo=1 para o middleware não reparsear e reserializar 2x
    from .mascara import de_usuario
    dados_limpos = out
    m_ = de_usuario(u, s)
    if m_ is not None:
        dados_limpos = m_.aplica(dados_limpos)
    corpo_sim = json.dumps(_limpa.tudo(dados_limpos, _limpa.re_clientes()), ensure_ascii=False, default=str).encode("utf-8")
    return Response(corpo_sim, media_type="application/json", headers={"x-portal-limpo": "1"})


@app.get("/api/importacoes/{iid}/extrato/{codigo}")
def extrato(iid: int, codigo: str, u=Depends(usuario_atual), s=Depends(get_db)):
    imp = _imp(iid, u, s)
    ex_ = servico.extrato_insumo(servico.resultado(imp, s, _ops(u, imp, s)), codigo)
    if not ex_:
        raise HTTPException(404, "Insumo não está nesta carteira.")
    return ex_


# ------------------------------------------------------------------ decisões e ajustes
# (no modo simulação as mudanças vão para o rascunho do usuário — ver simulacao.py)
@app.put("/api/clientes/{cid}/decisoes")
def salvar_decisao(cid: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    n = gv.norm_decisao(dados)
    return _gravar_decisoes(cid, [n], dados, u, s)


@app.get("/api/info-base")
def info_base(s=Depends(get_db)):
    """Informação pública mínima exibida na tela de login (qual base/schema SAP está conectada)."""
    from . import sap_conector
    c = sap_conector.config(s, com_senha=False)
    schema = (c.get("hana_schema") or c.get("company_db") or os.environ.get("DB_SCHEMA") or "").strip()
    return dict(db_schema=schema)


@app.get("/api/conferencia-carga")
def conferencia_da_carga(u=Depends(usuario_atual), s=Depends(get_db)):
    """WEB48: resultado da conferência automática da última carga (Validação da Carga SAP)."""
    if u.perfil not in ("ADMIN", "PCP", "GESTOR"):
        raise HTTPException(403, "Só Administrador, PCP e Gestor.")
    from . import conferencia_carga
    return conferencia_carga.ultima(s) or {}


@app.put("/api/clientes/{cid}/prioridades")
def ordenar_prioridades(cid: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Arrastar para ordenar: {ordem: [{pa, pedido, entrega_pdv, ocorrencia}, ...], motivo?, observacao_motivo?}
    → prioridades 1, 2, 3… nessa ordem (número único, R2). Mesmo impacto/motivo de uma mudança de prioridade."""
    ops = sim.ops_de(u, cid, s)
    lst = gv.ordem_para_decisoes(s, cid, dados.get("ordem") or [], ops)
    if not lst:
        return {"ok": True, "pioraram": 0, "sem_mudanca": True}
    return _gravar_decisoes(cid, [dict(chave=x["chave"], campos=x["campos"]) for x in lst], dict(dados, confirma_renumerar=True), u, s,
                            descricao="Ordem das prioridades: " + "; ".join(_rot_prio(x) for x in lst)[:900])


def _rot_prio(x: dict) -> str:
    """'pedido BRA0059 (PA00050021, entrega 30/05/2027): 2 → 1' — o mesmo PA pode ter vários pedidos."""
    ch = x["chave"]
    ped = str(ch.get("pedido") or "").split(" · ")[-1] or "sem pedido"
    try:
        ent = dt.date.fromisoformat(str(ch.get("entrega_pdv"))[:10]).strftime("%d/%m/%Y")
    except ValueError:
        ent = "sem data"
    de, para = x.get("de"), x["campos"].get("prioridade")
    mud = (f"{de:g} → {para:g}" if de is not None and para is not None else f"sem → {para:g}" if para is not None
           else f"{de:g} → sem prioridade (saiu da ordem)" if de is not None else "sem prioridade")
    return f"pedido {ped} ({ch['pa']}, entrega {ent}): {mud}"


def _gravar_decisoes(cid: int, lista: list[dict], dados: dict, u, s, descricao: str = ""):
    """Grava (ou registra na simulação) uma ou mais decisões com as regras: PV travado (R3), quem altera cada prioridade
    (R1), número único com renumeração confirmada (R2) e o impacto (motivo obrigatório se piora alguém; prioridade
    GERAL sempre com motivo)."""
    ops = sim.ops_de(u, cid, s)
    checa_cliente(u, cid, s, editar=ops is None)
    if ops is None and len(lista) == 1 and not descricao and gv.sem_efeito(s, cid, lista[0]):
        return {"ok": True, "pioraram": 0, "sem_mudanca": True, "aviso": "Nada mudou: a linha já estava assim (não entra no histórico)."}
    extra = []
    for n in lista:
        gv.checa_linha_do_cliente(s, cid, n["chave"])
        gv.checa_data_pv(s, u, cid, n)
        gv.checa_prioridade(s, u, cid, n)
        if len(lista) == 1:
            extra = gv.renumeracao(s, cid, n, ops)
    if extra and not dados.get("confirma_renumerar"):
        return JSONResponse(status_code=409, content=dict(
            erro="Este número de prioridade já existe neste cliente: os PAs abaixo descem uma posição.", precisa_renumerar=True,
            renumerar=[dict(pa=x["chave"]["pa"], pedido=x["chave"]["pedido"], entrega_pdv=x["chave"]["entrega_pdv"], de=x["de"],
                            para=x["campos"]["prioridade"]) for x in extra]))
    todas = list(lista) + [dict(chave=x["chave"], campos=x["campos"]) for x in extra]
    if ops is not None:
        for n in todas:
            sim.registrar(s, u, cid, dict(tipo="decisao", **n))
        return {"ok": True, "simulacao": True, "renumerados": len(extra)}
    c = s.get(db.Cliente, cid)
    imp = _ultima(cid, s)
    antes = servico.calculo_global(imp, s) if imp else None
    cmp_ = None
    geral = any("prioridade_geral" in n["campos"] and n["campos"]["prioridade_geral"] is not None for n in lista)
    motivo = (dados.get("motivo") or "").strip()[:80]
    if antes is not None:
        depois = servico.calculo_global(imp, s, [dict(tipo="decisao", **n) for n in todas])
        alvos = {(n["chave"]["pa"], n["chave"]["pedido"], n["chave"]["entrega_pdv"], n["chave"]["ocorrencia"]) for n in lista}
        cmp_ = impactos.comparar(antes, depois, alvos)
        # piora outra linha (de qualquer cliente) ou é prioridade GERAL? então o motivo é obrigatório
        if (cmp_["pioraram"] or geral) and not motivo:
            return JSONResponse(status_code=409, content=dict(
                erro=(f"Esta mudança piora {len(cmp_['pioraram'])} outra(s) linha(s). " if cmp_["pioraram"] else "")
                + ("A prioridade GERAL passa na frente de outros clientes: informe o motivo." if geral else "Informe o motivo para gravar."),
                precisa_motivo=True, motivos=list(impactos.MOTIVOS_PRIORIZACAO), perdem_material=impactos.perdem_material(cmp_), **cmp_))
        if motivo == "Outro" and not (dados.get("observacao_motivo") or "").strip():
            raise HTTPException(400, "Motivo 'Outro': escreva o detalhe.")
    for n in todas:
        gv.grava_decisao(s, u, cid, n)
    if cmp_ is not None and any(not set(n["campos"]) <= {"observacao"} for n in lista):      # só observação não mexe na fila
        n0 = lista[0]
        acao, txt = impactos.descreve_decisao(n0["campos"], impactos.linha_antes(antes, n0["chave"]))
        if len(lista) == 1 and not descricao:
            # WEB48: o texto diz em qual pedido foi ("pedido SAL0034 do cliente SALLVE (PA00050012): prioridade geral sem → 1")
            cli_ = (cmp_["alvos"][0]["cliente"] if cmp_["alvos"] and cmp_["alvos"][0]["cliente"] else c.nome)
            txt = f"pedido {str(n0['chave'].get('pedido') or '').split(' · ')[-1] or 'sem pedido'} do cliente {cli_} ({n0['chave']['pa']}): {txt}"
        if extra:
            txt += " · renumerou " + ", ".join(f"{x['chave']['pa']} {x['de']:g}→{x['campos']['prioridade']:g}" for x in extra)
        impactos.registrar(s, u, "PRIORIDADE" if descricao else acao, cmp_,
                           cliente_id=cid, cliente=(cmp_["alvos"][0]["cliente"] if cmp_["alvos"] and cmp_["alvos"][0]["cliente"] else c.nome),
                           pa=n0["chave"]["pa"] if len(lista) == 1 else "", pedido=n0["chave"]["pedido"] if len(lista) == 1 else "",
                           descricao=descricao or txt, motivo=motivo, observacao=(dados.get("observacao_motivo") or "").strip())
    s.commit()
    servico.invalidar(cid)
    return {"ok": True, "pioraram": len(cmp_["pioraram"]) if cmp_ else 0, "renumerados": len(extra)}


@app.post("/api/clientes/{cid}/pedido-venda/data")
def mudar_data_pv(cid: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Botão "mudar data" na linha do PA (Painel de Pedidos): nova data de entrega da linha do PEDIDO DE VENDA.
    1) vale no portal na hora (data do PV usada no cálculo = "Data manual"), com o impacto em todos os clientes;
    2) é gravada no pedido de venda do SAP quando a gravação estiver ligada.
    Só Planejador/Admin; linha programada pelo PCP fica travada; motivo obrigatório (fica no histórico)."""
    nova = gv.data_ok(dados.get("data"), "a nova data do pedido de venda", atras=30)
    if nova is None:
        raise HTTPException(400, "Informe a nova data.")
    motivo = str(dados.get("motivo") or "").strip()[:80]
    obs = str(dados.get("observacao") or "").strip()
    if not motivo or (motivo == "Outro" and not obs):
        raise HTTPException(400, "Informe o motivo da mudança (em 'Outro', escreva qual).")
    n = gv.norm_decisao(dict(pa=dados.get("pa"), pedido=dados.get("pedido"), entrega_pdv=dados.get("entrega_pdv"),
                             ocorrencia=dados.get("ocorrencia"), data_manual=nova.isoformat()))
    if sim.ops_de(u, cid, s) is not None:
        checa_cliente(u, cid, s)
        gv.checa_data_pv(s, u, cid, n)
        sim.registrar(s, u, cid, dict(tipo="decisao", **n))
        return dict(ok=True, simulacao=True, texto=f"Simulação: entrega do PA {n['chave']['pa']} → {nova:%d/%m/%Y}", pioraram=0, melhoraram=0,
                    impacto=dict(pioraram=[], melhoraram=[]), sap=dict(ok=False, mensagem="No modo simulação nada vai para o SAP."))
    c = checa_cliente(u, cid, s, editar=True)
    gv.checa_data_pv(s, u, cid, n)
    if u.perfil not in gv.ALTERA_DATA_PV:          # checa_data_pv só barra quando a data muda; aqui sempre é mudança de data do PV
        raise HTTPException(403, "Só o Planejador (ou o Administrador) altera a data do pedido de venda.")
    imp = _ultima(cid, s)
    if imp is None:
        raise HTTPException(404, "Cliente sem carteira.")
    ch = n["chave"]
    alvo = (ch["pa"], ch["pedido"], ch["entrega_pdv"], ch["ocorrencia"])
    antes = servico.calculo_global(imp, s)
    lin = next((p for p in antes["painel"] if (p["pa"], p["pedido_cliente"] or "", p["entrega_pdv"], p["ocorrencia"]) == alvo), None)
    if lin is None:
        raise HTTPException(404, "Linha não encontrada na carteira atual.")
    atual = lin.get("entrega_considerada") or lin.get("entrega_pdv")
    gv.grava_decisao(s, u, cid, n)
    s.commit()
    servico.invalidar(cid)
    depois = servico.calculo_global(imp, s)
    cmp_ = impactos.comparar(antes, depois, {alvo})
    texto = f"Pedido de venda {lin.get('ped_lipson') or ch['pedido'] or ''} · PA {ch['pa']}: entrega {impactos._br(atual)} → {impactos._br(nova.isoformat())}"
    impactos.registrar(s, u, "PEDIDO DE VENDA", cmp_, cliente_id=cid, cliente=c.nome, pa=ch["pa"], pedido=ch["pedido"], descricao=texto,
                       motivo=motivo, observacao=obs)
    s.commit()
    from . import sap_gravar
    sap = dict(ok=False, mensagem="")
    st = sap_gravar.status(s)
    if not lin.get("ped_lipson"):
        sap["mensagem"] = "Esta linha não tem pedido de venda do SAP (carteira da planilha): a nova data vale no portal."
    elif not st["ativo"]:
        sap["mensagem"] = "Não gravou no SAP: " + st["motivo"] + " A nova data vale no portal."
    else:
        try:
            sap = sap_gravar.gravar_linha(s, u, "PV", lin["ped_lipson"], lin.get("linha_ped"), nova, motivo, obs, item=lin["pa"],
                                          antes=lin.get("entrega_pdv"), doc_entry=lin.get("ped_doc_entry"))
        except sap_gravar.ErroGravacao as x:
            sap = dict(ok=False, mensagem=str(x))
        if not sap["ok"]:
            sap["mensagem"] = "Não gravou no SAP: " + sap["mensagem"] + " A nova data vale no portal."
    return dict(ok=True, texto=texto, pioraram=len(cmp_["pioraram"]), melhoraram=len(cmp_["melhoraram"]),
                impacto=dict(pioraram=cmp_["pioraram"][:20], melhoraram=cmp_["melhoraram"][:20]), sap=sap)


@app.post("/api/clientes/{cid}/decisoes/{did}/resolver")
def resolver_pendente(cid: int, did: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """acao = 'manter' (passa a decisão para a nova data de entrega) ou 'descartar'."""
    checa_cliente(u, cid, s, editar=True)
    if sim.ops_de(u, cid, s) is not None:
        raise HTTPException(400, "Saia do modo simulação (grave ou descarte) para confirmar decisões pendentes.")
    d = s.get(db.DecisaoPA, did)
    if not d or d.cliente_id != cid:
        raise HTTPException(404, "Decisão não encontrada.")
    if dados.get("acao") == "manter":
        nova = _d(dados.get("entrega_nova"))
        conflito = s.scalar(select(db.DecisaoPA).filter_by(cliente_id=cid, pa=d.pa, pedido=d.pedido, entrega_pdv=nova,
                                                         ocorrencia=d.ocorrencia))
        if conflito:
            s.delete(conflito)
            s.flush()
        d.entrega_pdv = nova
    else:
        s.delete(d)
    _audit(s, u, "decisao_pendente", cid, decisao=did, resolucao=dados.get("acao"))
    s.commit()
    servico.invalidar(cid)
    return {"ok": True}


@app.get("/api/clientes/{cid}/ajustes-pc")
def ajustes(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    if cid == 0:
        return []
    checa_cliente(u, cid, s)
    return servico.ajustes_pc(cid, s, sim.ops_de(u, cid, s))


@app.post("/api/clientes/{cid}/ajustes-pc")
def ajuste_salvar(cid: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    n = gv.norm_ajuste_pc(dados)
    if sim.ops_de(u, cid, s) is not None:
        checa_cliente(u, cid, s)
        _bloqueia_pc_lipson(u, _ultima(cid, s), n["codigo"], s, cid)
        op = sim.registrar(s, u, cid, dict(tipo="ajuste_pc", dados=n))
        return dict(id=op["sim_id"], simulacao=True)
    c = checa_cliente(u, cid, s, editar=True)
    imp = _ultima(cid, s)
    _bloqueia_pc_lipson(u, imp, n["codigo"], s, cid)
    antes = servico.calculo_global(imp, s) if imp else None
    de = None
    try:                                             # data que valia antes (SAP ou ajuste anterior) — para o "de → para" do histórico
        de = next((p for p in servico.resultado(imp, s)["pedidos"]["todos"] if p["codigo"] == n["codigo"] and str(p["numero"]) == str(n["numero"])), None)
    except Exception:                                # noqa: BLE001
        de = None
    if antes is not None and u.perfil == "PLANEJADOR" and not (n.get("observacao") or "").strip():
        # mesma regra do Comprador: se a mudança piora linha de alguém, o motivo é obrigatório (fica no histórico e no aviso do PCP)
        prev = impactos.comparar(antes, servico.calculo_global(imp, s, [dict(tipo="ajuste_pc", dados=n, sim_id=-999999)]))
        if prev["pioraram"]:
            raise HTTPException(400, f"Esta mudança piora {len(prev['pioraram'])} linha(s) "
                                     f"({', '.join(sorted({x['cliente'] or '—' for x in prev['pioraram']}))}). Escreva o motivo na observação para gravar.")
    aid = gv.grava_ajuste_pc(s, u, cid, n)
    s.commit()
    servico.invalidar(cid)
    if antes is not None:
        item = n['codigo'].split('@')[0]
        if de and n.get("data"):
            txt = f"PC {n['numero'] or 'manual'} de {item}: entrega {_br_iso(de.get('data'))} → {_br_iso(n['data'])}"
            if n.get("quantidade") not in (None, "") and abs(float(n["quantidade"]) - float(de.get("quantidade") or 0)) > 1e-9:
                txt += f"; quantidade {float(de.get('quantidade') or 0):,.0f} → {float(n['quantidade']):,.0f}".replace(",", ".")
            txt += " (ajuste do planejador — vale até a próxima carga do SAP trazer a data)"
        else:
            txt = f"PC {n['numero'] or 'manual'} de {item}: " + sim._descreve(dict(tipo="ajuste_pc", dados=n)).split(": ", 1)[-1]
        _registra_pc(s, u, imp, c, antes, txt, n.get("observacao") or "")
    return dict(id=aid)


def _br_iso(v) -> str:
    try:
        return dt.date.fromisoformat(str(v)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(v or "—")


def _bloqueia_pc_lipson(u, imp, codigo: str, s, cid: int | None = None):
    """O Planejador vê, mas não altera pedido de compra de insumo do estoque da LIPSON (quem altera é o Comprador), e só mexe em
    PC de insumo do estoque DESTE cliente (cid). Vale no caminho normal, na simulação e no Gravar da simulação."""
    if u.perfil != "PLANEJADOR":
        return
    if not codigo:
        raise HTTPException(400, "Informe o insumo do pedido de compra.")
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    _g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    out = servico.calculo_global(_g, s) if _g is not None else None
    fontes = ([out["insumos"]] if out else []) + ([servico.resultado(imp, s)["insumos"]] if imp is not None else [])
    dono = next((i.get("dono") for ins in fontes for i in ins if i["codigo"] == codigo), None)
    if dono is None and "@" in codigo:          # insumo sem necessidade: o depósito diz o dono (LB/LA = Lipson)
        dono = "LIPSON" if codigo.split("@")[1].upper().startswith(("LB", "LA")) else None
    if dono == "LIPSON":
        raise HTTPException(403, "Pedido de compra da Lipson: o Planejador só consulta — quem altera é o Comprador.")
    if cid is not None:
        c = s.get(db.Cliente, cid)
        usa = bool(out) and any(x["codigo"] == codigo for p in out["painel"] if p.get("cliente") == (c.nome if c else None)
                                for x in p.get("insumos") or [])
        if not usa and imp is not None and c is not None and imp.cliente_id == c.id:     # carteira da planilha do próprio cliente
            usa = any(x["codigo"] == codigo for p in servico.resultado(imp, s)["painel"] for x in p.get("insumos") or [])
        if c is None or (dono != c.nome and not usa):
            raise HTTPException(403, "Este pedido de compra é de insumo do estoque de outro cliente: o Planejador só altera PC dos insumos do próprio cliente.")


def _registra_pc(s, u, imp, c, antes, texto, obs=""):
    depois = servico.calculo_global(imp, s)
    impactos.registrar(s, u, "PEDIDO DE COMPRA", impactos.comparar(antes, depois), cliente_id=c.id, cliente=c.nome, descricao=texto,
                       motivo=(obs or "")[:80], observacao=obs)
    s.commit()


@app.delete("/api/clientes/{cid}/ajustes-pc/{aid}")
def ajuste_excluir(cid: int, aid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    ops = sim.ops_de(u, cid, s)
    if ops is not None:
        checa_cliente(u, cid, s)
        a = next((x for x in servico.ajustes_pc(cid, s, ops) if x["id"] == aid), None)
        if a:
            _bloqueia_pc_lipson(u, _ultima(cid, s), a["codigo"], s, cid)
        rot = f"PC {a['numero'] or 'manual'} de {a['codigo']}" if a else str(aid)
        sim.registrar(s, u, cid, dict(tipo="ajuste_pc_excluir", id=aid, rotulo=rot))
        return {"ok": True, "simulacao": True}
    c = checa_cliente(u, cid, s, editar=True)
    imp = _ultima(cid, s)
    a = next((x for x in servico.ajustes_pc(cid, s) if x["id"] == aid), None)
    if a:
        _bloqueia_pc_lipson(u, imp, a["codigo"], s, cid)
    antes = servico.calculo_global(imp, s) if imp else None
    gv.exclui_ajuste_pc(s, u, cid, aid)
    s.commit()
    servico.invalidar(cid)
    if antes is not None:
        _registra_pc(s, u, imp, c, antes, f"Desfeito o ajuste do PC {(a or {}).get('numero') or 'manual'} de {(a or {}).get('codigo', '').split('@')[0]}")
    return {"ok": True}


# ------------------------------------------------------------------ exportação
TELAS = {
    "painel": ("Painel de Pedidos", ex.PAINEL, ex.PAINEL_LER, lambda o: o["painel"]),
    "insumos": ("Insumos e Compras", ex.INSUMOS, ex.INSUMOS_LER, lambda o: [i for i in o["insumos"] if not i["ignorado"]]),
    "pedidos": ("Pedidos de Compra", ex.PCS, ex.PCS_LER, lambda o: o["pedidos"]["todos"]),
    "atrasados": ("Pedidos de Compra Atrasados", ex.ATRASADOS, ex.ATRASADOS_LER, lambda o: o["pedidos"]["atrasados"]),
    "gerencial": ("Painel Gerencial", ex.GERENCIAL, ex.GERENCIAL_LER,
                  lambda o: [dict(p, material=ex.material(p)) for p in o["painel"]]),
}


@app.get("/api/importacoes/{iid}/exportar/{tela}")
def exportar(iid: int, tela: str, u=Depends(usuario_atual), s=Depends(get_db)):
    if tela not in TELAS:
        raise HTTPException(404, "Tela desconhecida.")
    imp = _imp(iid, u, s)
    cli = s.get(db.Cliente, imp.cliente_id)
    titulo, cols, ler, linhas = TELAS[tela]
    ops = _ops(u, imp, s)
    out = servico.resultado(imp, s, ops)
    if tela == "painel":
        from .rotas_gestor import classe_mes, dia_corte
        corte = dia_corte(s)
        rot = dict(completo="Material completo", aguarda_pc="Aguarda fornecedor", risco="RISCO", comprar="Falta comprar", fora="Produzido / produzindo")
        out = dict(out, painel=[dict(p, classe_txt=rot[c], risco_motivo=m) for p in out["painel"] for c, m in [classe_mes(p, corte)]])
    if ops is not None:
        titulo += " (SIMULAÇÃO - não gravada)"
    from .mascara import de_usuario
    m_ = de_usuario(u, s)                            # planilha segue a mesma regra da tela: de outros clientes, só o nome
    if m_ is not None:
        out = m_.aplica(out)
    cnome = "Todos os clientes" if isinstance(imp, ImportacaoTodos) else cli.nome
    conteudo = ex.planilha(titulo, cnome, imp.data_base.strftime("%d/%m/%Y"), ler, cols, linhas(out))
    nome = f"{titulo.replace(' ', '_')}_{cnome.replace(' ', '_')}_{imp.data_base:%Y-%m-%d}.xlsx"
    return Response(conteudo, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                        unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode(), quote(nome))})


@app.get("/api/importacoes/{iid}/relatorio-cliente")
def relatorio_cliente(iid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    """Excel pronto para enviar ao cliente (sem preço, fornecedor, PC, prioridade ou observações internas)."""
    from . import relatorio_cliente as rc
    if iid == 0:
        raise HTTPException(400, "O relatório é de um cliente: escolha o cliente no menu à esquerda.")
    imp = _imp(iid, u, s)
    if _ops(u, imp, s) is not None:
        raise HTTPException(409, "Você está no modo simulação: grave ou descarte a simulação antes de gerar o relatório para o cliente.")
    cli = s.get(db.Cliente, imp.cliente_id)
    out = servico.resultado(imp, s, None)
    e_ = imp.get_entradas()
    if "ref" in e_:
        g = s.get(db.Importacao, e_["ref"])
        e_ = g.get_entradas() if g else {}
    conteudo = rc.gerar(out, e_, cli.nome, imp.data_base)
    nome = f"Posicao_carteira_{cli.nome.replace(' ', '_')}_{imp.data_base:%Y-%m-%d}.xlsx"
    return Response(conteudo, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                        unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode(), quote(nome))})


# ------------------------------------------------------------------ módulos extras (cada um em seu arquivo)
import importlib as _il
app.include_router(sim.router)
for _mod in ("rotas_sugestoes", "rotas_comparacao", "rotas_gestor", "resumo_mensal", "rotas_sap", "rotas_impactos", "rotas_vencer", "rotas_usuarios_clientes"):
    try:
        app.include_router(_il.import_module(f".{_mod}", __package__).router)
    except ModuleNotFoundError as _e:
        if _mod not in str(_e):
            raise


# ------------------------------------------------------------------ telas (frontend SAP UI5)
_FRONT = os.path.join(os.path.dirname(__file__), "..", "..", "frontend")
if os.path.isdir(_FRONT):
    if os.path.isdir(os.path.join(_FRONT, "assets")):
        app.mount("/assets", StaticFiles(directory=os.path.join(_FRONT, "assets")), name="assets")

    @app.get("/{caminho:path}")
    def spa(caminho: str):
        if caminho.startswith("api/") or caminho == "api":          # rota da API que não existe: 404 (não a tela)
            raise HTTPException(404, "Rota não encontrada.")
        # só arquivos de DENTRO da pasta do site (bloqueia "../" e caminhos absolutos — nunca servir código, base ou chave)
        raiz = os.path.realpath(_FRONT)
        alvo = os.path.realpath(os.path.join(raiz, caminho))
        if caminho and alvo.startswith(raiz + os.sep) and os.path.isfile(alvo):
            return FileResponse(alvo)
        return FileResponse(os.path.join(_FRONT, "index.html"))
