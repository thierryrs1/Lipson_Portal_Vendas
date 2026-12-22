"""Administração de Clientes por Usuário do SAP (`@SPS_MATPLAN_CLIENTE` via Service Layer `SPS_MATPLAN_CLIENTE`).

Exclusivo para usuários com `SUPERUSER = 'Y'` na `OUSR` do SAP Business One:
- Lista todos os usuários ativos da `OUSR`, todos os grupos econômicos de `@SPS_GRUPOECONOMICO` e todos os vínculos de `@SPS_MATPLAN_CLIENTE`;
- Cria novos vínculos via Service Layer (`POST /b1s/v1/SPS_MATPLAN_CLIENTE`);
- Remove vínculos via Service Layer (`DELETE /b1s/v1/SPS_MATPLAN_CLIENTE('{Code}')`);
- Registra auditoria no portal e limpa o cache do dropdown do usuário alterado na hora.
"""
from __future__ import annotations

import json
import threading

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, sap_conector
from .auth import PERFIS, get_db, usuario_atual

router = APIRouter()
_lock_code = threading.Lock()


def _con_hana_sap(s):
    c = sap_conector.config(s, com_senha=True)
    if not c.get("hana_host") or not c.get("hana_usuario") or not c.get("hana_schema"):
        raise HTTPException(500, "Conexão SAP HANA não configurada no .env.")
    from hdbcli import dbapi
    con = dbapi.connect(
        address=c["hana_host"],
        port=int(c["hana_porta"]),
        user=c["hana_usuario"],
        password=c["hana_senha"],
    )
    cur = con.cursor()
    cur.execute(f'SET SCHEMA "{c["hana_schema"]}"')
    return con, cur


def _exigir_superuser_sap(u: db.Usuario, s) -> None:
    info = sap_conector.clientes_do_usuario_hana(s, u.login, forcar=False)
    if info and info.get("existe_ousr"):
        if not info.get("superuser"):
            raise HTTPException(403, "Apenas superusuários do SAP (SUPERUSER = 'Y' na OUSR) podem gerenciar vínculos de clientes por usuário.")
        return
    if u.perfil != "ADMIN":
        raise HTTPException(403, "Apenas superusuários do SAP podem acessar esta funcionalidade.")


def _exigir_superuser_ou_gestor(u: db.Usuario, s) -> None:
    if u.perfil in ("ADMIN", "GESTOR"):
        return
    info = sap_conector.clientes_do_usuario_hana(s, u.login, forcar=False)
    if info and info.get("existe_ousr") and info.get("superuser"):
        return
    raise HTTPException(403, "Apenas superusuários do SAP (SUPERUSER = 'Y') ou usuários com perfil GESTOR podem gerenciar perfis de usuários.")


def _abrir_service_layer(u: db.Usuario, s) -> sap_conector.ServiceLayer:
    from .main import obter_credencial_sl_sessao
    c = sap_conector.config(s, com_senha=True)
    if not c.get("url") or not c.get("company_db"):
        raise HTTPException(400, "SL_URL / DB_SCHEMA não configurados no .env para conectar na Service Layer.")

    cred = obter_credencial_sl_sessao(u.id)
    usr_sl = cred[0] if cred else (c.get("usuario") or "").strip()
    pwd_sl = cred[1] if cred else (c.get("senha") or "")
    if not usr_sl or not pwd_sl:
        raise HTTPException(
            401,
            "Sessão da Service Layer expirada em memória (o serviço foi reiniciado). Saia e faça login novamente no portal com seu usuário SAP (SUPERUSER = 'Y'), ou configure SL_USER e SL_PASS no .env."
        )

    sl = sap_conector.ServiceLayer(c["url"], c["company_db"], usr_sl, pwd_sl, c.get("verificar_ssl", False))
    try:
        sl.login()
    except sap_conector.ErroSAP as ex:
        raise HTTPException(502, f"Falha ao autenticar na Service Layer para gravar o vínculo: {ex}") from None
    return sl


@router.get("/api/admin/matplan-clientes")
def listar_matplan_clientes(u=Depends(usuario_atual), s=Depends(get_db)):
    _exigir_superuser_ou_gestor(u, s)
    con, cur = _con_hana_sap(s)
    try:
        cur.execute("""
            SELECT "USERID", "USER_CODE", COALESCE("U_NAME", "USER_CODE") AS "NOME",
                   IFNULL("SUPERUSER", 'N') AS "SUPERUSER",
                   COALESCE(NULLIF(TRIM("U_SPS_PerfilMatPlan"), ''), 'CONSULTA') AS "PERFIL"
            FROM "OUSR"
            WHERE IFNULL("Locked", 'N') <> 'Y'
            ORDER BY UPPER("USER_CODE")
        """)
        usuarios = [
            dict(
                userid=int(r[0]),
                user_code=str(r[1] or "").strip(),
                nome=str(r[2] or r[1] or "").strip(),
                superuser=str(r[3] or "N").upper() == "Y",
                perfil="ADMIN" if str(r[3] or "N").upper() == "Y" else (str(r[4] or "CONSULTA").strip().upper()),
            )
            for r in cur.fetchall()
        ]

        cur.execute('SELECT "Code", "Name" FROM "@SPS_GRUPOECONOMICO" ORDER BY "Name"')
        grupos = [
            dict(code=str(r[0] or "").strip(), name=str(r[1] or "").strip())
            for r in cur.fetchall()
            if (r[0] or r[1])
        ]

        cur.execute("""
            SELECT
                T1."Code",
                T1."DocEntry",
                T1."U_SPS_Usuario",
                COALESCE(T0."USER_CODE", '') AS "USER_CODE",
                COALESCE(T0."U_NAME", T0."USER_CODE", '') AS "USER_NOME",
                T1."U_SPS_GrpEcon",
                COALESCE(T2."Name", T1."U_SPS_GrpEcon") AS "GRUPO_NOME"
            FROM "@SPS_MATPLAN_CLIENTE" T1
            LEFT JOIN "OUSR" T0 ON T0."USERID" = T1."U_SPS_Usuario"
            LEFT JOIN "@SPS_GRUPOECONOMICO" T2 ON T2."Code" = T1."U_SPS_GrpEcon"
            WHERE IFNULL(T1."Canceled", 'N') <> 'Y'
            ORDER BY UPPER(COALESCE(T0."USER_CODE", '')), COALESCE(T2."Name", T1."U_SPS_GrpEcon")
        """)
        vinculos = [
            dict(
                code=str(r[0] or "").strip(),
                doc_entry=int(r[1] or 0),
                userid=int(r[2]) if r[2] is not None else None,
                user_code=str(r[3] or "").strip(),
                user_nome=str(r[4] or "").strip(),
                grupo_code=str(r[5] or "").strip(),
                grupo_nome=str(r[6] or "").strip(),
            )
            for r in cur.fetchall()
        ]

        return dict(usuarios=usuarios, grupos=grupos, vinculos=vinculos, perfis=list(PERFIS))
    finally:
        cur.close()
        con.close()


@router.post("/api/admin/matplan-clientes")
def adicionar_matplan_clientes(dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Cria 1 ou vários vínculos no UDO `SPS_MATPLAN_CLIENTE` via Service Layer (`POST /b1s/v1/SPS_MATPLAN_CLIENTE`).
    Aceita {userid: 179, grupos: ["00000057", "00000105"]}."""
    _exigir_superuser_ou_gestor(u, s)
    try:
        userid = int(dados.get("userid"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Selecione um usuário do SAP válido.") from None

    grupos_req = dados.get("grupos")
    if isinstance(grupos_req, str):
        grupos_req = [grupos_req]
    cods_grupos = [str(g or "").strip() for g in (grupos_req or []) if str(g or "").strip()]
    if not cods_grupos:
        raise HTTPException(400, "Selecione pelo menos um cliente (Grupo Econômico) para vincular.")

    with _lock_code:
        con, cur = _con_hana_sap(s)
        try:
            cur.execute('SELECT "USER_CODE", "SUPERUSER" FROM "OUSR" WHERE "USERID" = ?', (userid,))
            row_u = cur.fetchone()
            if not row_u:
                raise HTTPException(404, f"Usuário SAP USERID={userid} não encontrado na OUSR.")
            user_code_alvo = str(row_u[0] or "").strip()

            cur.execute(
                'SELECT "U_SPS_GrpEcon" FROM "@SPS_MATPLAN_CLIENTE" WHERE "U_SPS_Usuario" = ? AND IFNULL("Canceled", \'N\') <> \'Y\'',
                (userid,),
            )
            ja_existem = {str(r[0] or "").strip() for r in cur.fetchall()}

            cur.execute('SELECT "Code" FROM "@SPS_MATPLAN_CLIENTE"')
            max_num = 0
            for (c_str,) in cur.fetchall():
                s_dig = str(c_str or "").strip()
                if s_dig.isdigit():
                    max_num = max(max_num, int(s_dig))
        finally:
            cur.close()
            con.close()

        novos = []
        ignorados = []
        for g_cod in cods_grupos:
            if g_cod in ja_existem:
                ignorados.append(g_cod)
            elif g_cod not in novos:
                novos.append(g_cod)

        if not novos:
            return dict(ok=True, criados=[], ignorados=ignorados, mensagem="Todos os clientes selecionados já estavam vinculados a este usuário.")

        sl = _abrir_service_layer(u, s)
        criados = []
        try:
            prox = max_num
            for g_cod in novos:
                prox += 1
                novo_code = f"{prox:09d}"
                payload = {
                    "Code": novo_code,
                    "U_SPS_GrpEcon": g_cod,
                    "U_SPS_Usuario": userid,
                }
                try:
                    r_sl = sl._req("POST", "SPS_MATPLAN_CLIENTE", payload) or {}
                except sap_conector.ErroSAP as ex:
                    raise HTTPException(502, f"Service Layer recusou vincular grupo {g_cod}: {ex}") from None
                criados.append(dict(code=r_sl.get("Code") or novo_code, doc_entry=r_sl.get("DocEntry"), grupo_code=g_cod))
        finally:
            sl.logout()

    # Invalida o cache do usuário alvo para o dropdown dele refletir na hora
    sap_conector.invalidar_cache_clientes_usuario(user_code_alvo)
    u_portal = s.scalar(select(db.Usuario).where(db.Usuario.login == user_code_alvo.lower()))
    if u_portal:
        from .auth import sincronizar_clientes_sap_usuario
        sincronizar_clientes_sap_usuario(u_portal, s, forcar=True)

    s.add(db.Auditoria(
        usuario_id=u.id,
        cliente_id=None,
        acao="matplan_vincular_sl",
        detalhe=json.dumps(dict(user_code=user_code_alvo, userid=userid, criados=criados, ignorados=ignorados), ensure_ascii=False),
    ))
    s.commit()

    return dict(
        ok=True,
        criados=criados,
        ignorados=ignorados,
        mensagem=f"{len(criados)} cliente(s) vinculado(s) via Service Layer para {user_code_alvo}."
        + (f" ({len(ignorados)} já existiam)" if ignorados else ""),
    )


@router.delete("/api/admin/matplan-clientes/{code}")
def remover_matplan_cliente(code: str, u=Depends(usuario_atual), s=Depends(get_db)):
    """Remove um vínculo do UDO `SPS_MATPLAN_CLIENTE` via Service Layer (`DELETE /b1s/v1/SPS_MATPLAN_CLIENTE('{code}')`)."""
    _exigir_superuser_ou_gestor(u, s)
    code_limpo = str(code or "").strip()
    if not code_limpo:
        raise HTTPException(400, "Código do vínculo inválido.")

    con, cur = _con_hana_sap(s)
    try:
        cur.execute("""
            SELECT T1."Code", T1."U_SPS_Usuario", COALESCE(T0."USER_CODE", ''), T1."U_SPS_GrpEcon"
            FROM "@SPS_MATPLAN_CLIENTE" T1
            LEFT JOIN "OUSR" T0 ON T0."USERID" = T1."U_SPS_Usuario"
            WHERE T1."Code" = ?
        """, (code_limpo,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"Vínculo {code_limpo} não encontrado em @SPS_MATPLAN_CLIENTE.")
        userid_alvo = row[1]
        user_code_alvo = str(row[2] or "").strip()
        grupo_alvo = str(row[3] or "").strip()
    finally:
        cur.close()
        con.close()

    sl = _abrir_service_layer(u, s)
    try:
        sl._req("DELETE", f"SPS_MATPLAN_CLIENTE('{code_limpo}')")
    except sap_conector.ErroSAP as ex:
        raise HTTPException(502, f"Service Layer recusou remover o vínculo {code_limpo}: {ex}") from None
    finally:
        sl.logout()

    if user_code_alvo:
        sap_conector.invalidar_cache_clientes_usuario(user_code_alvo)
        u_portal = s.scalar(select(db.Usuario).where(db.Usuario.login == user_code_alvo.lower()))
        if u_portal:
            from .auth import sincronizar_clientes_sap_usuario
            sincronizar_clientes_sap_usuario(u_portal, s, forcar=True)

    s.add(db.Auditoria(
        usuario_id=u.id,
        cliente_id=None,
        acao="matplan_remover_sl",
        detalhe=json.dumps(dict(code=code_limpo, user_code=user_code_alvo, userid=userid_alvo, grupo_code=grupo_alvo), ensure_ascii=False),
    ))
    s.commit()

    return dict(ok=True, mensagem=f"Vínculo {code_limpo} removido via Service Layer.")


@router.get("/api/admin/usuarios-perfis")
def listar_usuarios_perfis(u=Depends(usuario_atual), s=Depends(get_db)):
    """Lista todos os usuários ativos da OUSR com seu perfil U_SPS_PerfilMatPlan (SUPERUSER ou GESTOR)."""
    _exigir_superuser_ou_gestor(u, s)
    con, cur = _con_hana_sap(s)
    try:
        cur.execute("""
            SELECT "USERID", "USER_CODE", COALESCE("U_NAME", "USER_CODE") AS "NOME",
                   IFNULL("SUPERUSER", 'N') AS "SUPERUSER",
                   COALESCE(NULLIF(TRIM("U_SPS_PerfilMatPlan"), ''), 'CONSULTA') AS "PERFIL"
            FROM "OUSR"
            WHERE IFNULL("Locked", 'N') <> 'Y'
            ORDER BY UPPER("USER_CODE")
        """)
        usuarios = [
            dict(
                userid=int(r[0]),
                user_code=str(r[1] or "").strip(),
                nome=str(r[2] or r[1] or "").strip(),
                superuser=str(r[3] or "N").upper() == "Y",
                perfil="ADMIN" if str(r[3] or "N").upper() == "Y" else (str(r[4] or "CONSULTA").strip().upper()),
            )
            for r in cur.fetchall()
        ]
        return dict(usuarios=usuarios, perfis=list(PERFIS))
    finally:
        cur.close()
        con.close()


@router.put("/api/admin/matplan-clientes/usuario/{userid}/perfil")
def atualizar_perfil_usuario_sap(userid: int, dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Atualiza o campo U_SPS_PerfilMatPlan na OUSR via SAP Service Layer (PATCH /b1s/v1/Users({userid}))."""
    _exigir_superuser_ou_gestor(u, s)
    novo_perfil = str(dados.get("perfil") or "").strip().upper()
    if novo_perfil not in PERFIS:
        raise HTTPException(400, f"Perfil inválido: {novo_perfil}. Valores permitidos: {', '.join(PERFIS)}.")

    con, cur = _con_hana_sap(s)
    try:
        cur.execute('SELECT "USER_CODE", IFNULL("SUPERUSER", \'N\') FROM "OUSR" WHERE "USERID" = ?', (int(userid),))
        row_u = cur.fetchone()
        if not row_u:
            raise HTTPException(404, f"Usuário SAP USERID={userid} não encontrado na OUSR.")
        user_code_alvo = str(row_u[0] or "").strip()
        if str(row_u[1] or "N").upper() == "Y":
            raise HTTPException(400, "Superusuários do SAP (SUPERUSER = 'Y') sempre possuem perfil ADMIN.")
    finally:
        cur.close()
        con.close()

    sl = _abrir_service_layer(u, s)
    try:
        sl._req("PATCH", f"Users({int(userid)})", {"U_SPS_PerfilMatPlan": novo_perfil})
    except sap_conector.ErroSAP as ex:
        raise HTTPException(502, f"Service Layer recusou atualizar o perfil do usuário {user_code_alvo}: {ex}") from None
    finally:
        sl.logout()

    sap_conector.invalidar_cache_clientes_usuario(user_code_alvo)
    u_portal = s.scalar(select(db.Usuario).where(db.Usuario.login == user_code_alvo.lower()))
    if u_portal:
        from .auth import sincronizar_clientes_sap_usuario
        sincronizar_clientes_sap_usuario(u_portal, s, forcar=True)

    s.add(db.Auditoria(
        usuario_id=u.id,
        cliente_id=None,
        acao="ousr_perfil_sl",
        detalhe=json.dumps(dict(user_code=user_code_alvo, userid=int(userid), perfil=novo_perfil), ensure_ascii=False),
    ))
    s.commit()

    return dict(ok=True, perfil=novo_perfil, mensagem=f"Perfil de {user_code_alvo} atualizado para {novo_perfil} no SAP via Service Layer.")
