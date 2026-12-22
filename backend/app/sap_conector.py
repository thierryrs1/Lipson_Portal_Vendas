"""CONEXÃO DIRETA COM O SAP (leitura) — pronta para a TI ligar. A gravação de datas (PC/PV/OP) fica em sap_gravar.py.

Modos de leitura:
* SERVICE_LAYER + leitura "SQLQUERIES": o portal faz login no Service Layer do SAP B1 com um usuário de integração e
  executa as consultas do arquivo CONSULTAS_SAP_PORTAL (blocos) registradas como SQL Queries
  (GET /b1s/v1/SQLQueries('<código>')/List, com paginação). Nada é gravado no SAP. ATENÇÃO: o SQLQueries aceita só um SQL
  simples (poucas funções; UNION/CASE/CAST/subconsultas e tabelas do Beas costumam ser recusados) — a v12 não roda assim.
* SERVICE_LAYER + leitura "VIEWS" (WEB50): a TI cria no schema da empresa uma view por bloco com nome PORTALnn_B1SLQuery
  (script gerado por: python registrar_consultas_sap.py --gerar-views), expõe com POST /b1s/v1/SQLViews('<view>')/Expose
  (superusuário; script: --expor-views) e o portal lê GET /b1s/v1/view.svc/<view> (com paginação). Aceita o SQL completo.
* HANA: o portal lê direto do banco HANA com um usuário só de leitura (precisa do pacote hdbcli instalado);
  o texto de cada consulta vem da pasta sap/consultas/<ABA>.sql.

O resultado de cada consulta vira uma aba da planilha da carga SAP (mesmo formato da importação manual) e passa
pela mesma conferência e pelo mesmo cálculo. As abas mantidas pela Lipson (PARAMETROS, PRAZO_CLIENTE, IGNORAR)
vêm da última carga importada. A importação manual da planilha continua funcionando como contingência.
"""
from __future__ import annotations

import datetime as dt
import http.cookiejar
import io
import json
import logging
import re
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

import openpyxl
from sqlalchemy import select

from . import db

log = logging.getLogger("portal.sap")

# aba da carga -> código da SQL Query registrada no Service Layer (o script registrar_consultas_sap.py usa os mesmos códigos)
CONSULTAS_PADRAO = {
    "PEDIDOS": "PORTAL_01_PEDIDOS", "OP_POSICOES": "PORTAL_02_OP_POSICOES", "OP_COMPONENTES": "PORTAL_03_OP_COMPONENTES",
    "ESTRUTURA": "PORTAL_04_ESTRUTURA", "COMPRAS": "PORTAL_05_COMPRAS", "ITENS": "PORTAL_06_ITENS", "LEAD_TIME": "PORTAL_07_LEAD_TIME",
    "DEPOSITOS": "PORTAL_08_DEPOSITOS", "ESTOQUE": "PORTAL_09_ESTOQUE", "EMPENHO": "PORTAL_10_EMPENHO",
    "ITEM_DEPOSITO": "PORTAL_12_ITEM_DEPOSITO", "CODIGO_CLIENTE": "PORTAL_14_CODIGO_CLIENTE", "CLIENTES": "PORTAL_18_CLIENTES",
}
NAO_LIGADAS: tuple[str, ...] = ()
AFETAM_COMPRA = ("COMPRAS", "ESTOQUE", "ITENS", "LEAD_TIME", "ITEM_DEPOSITO")


def nome_view(codigo: str) -> str:
    """Código da consulta (PORTAL_09_ESTOQUE) -> nome da view exposta no Service Layer (PORTAL09_B1SLQuery).
    Nome curto de propósito: há relato de view com nome longo que o Service Layer não lê."""
    if codigo.endswith("B1SLQuery"):
        return codigo
    m = re.match(r"PORTAL_(\d+)_", codigo or "")
    return f"PORTAL{m.group(1)}_B1SLQuery" if m else f"{codigo}_B1SLQuery"
OBRIGATORIAS = ("PEDIDOS", "OP_POSICOES", "OP_COMPONENTES", "ESTRUTURA", "COMPRAS", "ITENS", "DEPOSITOS", "ESTOQUE", "ITEM_DEPOSITO")
ABAS_LIPSON = ("PARAMETROS", "PRAZO_CLIENTE", "IGNORAR")
PADRAO = dict(ativo=False, modo="SERVICE_LAYER", url="", company_db="", usuario="", senha="", verificar_ssl=True,
              intervalo_min=60, inicio="06:00", fim="20:00", pagina=500, consultas=CONSULTAS_PADRAO,
              leitura_sl="VIEWS",           # WEB50: VIEWS (view.svc, recomendado) ou SQLQUERIES (só SQL simples)
              hana_host="", hana_porta=30015, hana_usuario="", hana_senha="", hana_schema="", usuario_portal_id=None,
              gravar_ativo=False,   # permitir gravar datas de PC/PV/OP no SAP (ver sap_gravar.py)
              # 05/12/2026 — criar PC (Portal de Compras) e PV ("Posso atender?") pelo Service Layer: também desligado por padrão
              criar_pc_ativo=False, criar_pv_ativo=False, filiais_bpl={"A": 1, "B": 3}, campo_ref_portal="Comments",
              pc_titular_usuario=True,      # Titular do PC = código SAP do usuário do portal (cadastro do usuário), quando numérico
              pc_campos_mrp=False,          # também preencher U_SPS_DATUM / U_SPS_QtdNecess na linha (campos do MRP da SPS)
              # 08/12/2026 (WEB44) — corrigir linha do RFA pelo portal (PATCH no UDO pelo Service Layer): desligado por padrão
              rfa_gravar_ativo=False, rfa_udo_lipson="ASPS_PLS", rfa_udo_cliente="ASPS_PLC",
              # OP do BEAS (a OP da Lipson é do Beas): Beas Service Layer (BSL, OData) — ver sap_gravar.Beas
              dono_data_op="PORTAL",        # sempre PORTAL (02/12/2026): o portal é o dono da data da OP; o APS do Beas é só referência
              beas_url="", beas_auth="BSL", beas_usuario="", beas_senha="", beas_senha_servico="", beas_metodo="PUT",
              beas_caminho_op="Workorder({op})",
              beas_corpo_op='{"StartDate": "{inicio} {hora_inicio}", "EndDate": "{fim} {hora_fim}"}',
              beas_formato_data="%Y/%m/%d", beas_hora_inicio="06:00", beas_hora_fim="22:00", beas_conferir=True,
              beas_caminho_recalculo="")
SEGREDOS = ("senha", "hana_senha", "beas_senha", "beas_senha_servico")
# padrões antigos (palpite de antes da pesquisa no help do Beas) — trocados pelos novos ao ler a configuração
_BEAS_ANTIGO = dict(beas_metodo="PATCH", beas_caminho_op="WorkOrder({op})", beas_corpo_op='{"StartDate": "{inicio}", "DueDate": "{fim}"}')
_iniciado = False
_trava = threading.Lock()
_progresso: dict = dict(rodando=False, percentual=0, etapa="", aba_atual="", abas_lidas=0, total_abas=0,
                        inicio_ts=None, segundos=0, ok=None, mensagem="")


def atualizar_progresso(percentual: int, etapa: str, **extra) -> None:
    _progresso["percentual"] = max(0, min(100, int(percentual)))
    _progresso["etapa"] = etapa
    _progresso.update(extra)


def progresso() -> dict:
    d = dict(_progresso)
    ini = d.pop("inicio_ts", None)
    d["segundos"] = int(time.time() - ini) if ini and d.get("rodando") else d.get("segundos", 0)
    return d


class ErroSAP(Exception):
    pass


def _carregar_env(c: dict) -> None:
    """Sobrescreve dados do HANA e Service Layer a partir do .env, se definidos."""
    try:
        from dotenv import load_dotenv          # noqa: PLC0415 — opcional
        raiz = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        for pasta in (raiz, os.getcwd()):
            arq = os.path.join(pasta, ".env")
            if os.path.isfile(arq):
                load_dotenv(arq, override=False)
                break
    except ImportError:
        pass

    host = (os.getenv("DB_IP") or "").strip()
    if host:
        c["modo"] = "HANA"
        c["hana_host"] = host
        if os.getenv("DB_PORT"):
            c["hana_porta"] = int(os.getenv("DB_PORT"))
        if os.getenv("DB_USER"):
            c["hana_usuario"] = os.getenv("DB_USER").strip()
        if os.getenv("DB_PASS"):
            c["hana_senha"] = os.getenv("DB_PASS")
        if os.getenv("DB_SCHEMA"):
            c["hana_schema"] = os.getenv("DB_SCHEMA").strip()

    sl_url = (os.getenv("SL_URL") or "").strip()
    if sl_url:
        c["url"] = sl_url
        c["company_db"] = (os.getenv("SL_COMPANY_DB") or os.getenv("DB_SCHEMA") or c.get("company_db") or "").strip()
        if os.getenv("SL_USER"):
            c["usuario"] = os.getenv("SL_USER").strip()
        if os.getenv("SL_PASS"):
            c["senha"] = os.getenv("SL_PASS")
        if os.getenv("SL_VERIFY_SSL") is not None:
            c["verificar_ssl"] = os.getenv("SL_VERIFY_SSL").strip().lower() not in ("0", "false", "nao", "no")
        else:
            c["verificar_ssl"] = False


def config(s, com_senha=False) -> dict:
    c = dict(PADRAO, **(db.ler_config(s, "sap", {}) or {}))
    c["consultas"] = dict(CONSULTAS_PADRAO, **(c.get("consultas") or {}))
    _carregar_env(c)
    if not c.get("beas_v5") and all(c.get(k) == v for k, v in _BEAS_ANTIGO.items()):
        for k in _BEAS_ANTIGO:
            c[k] = PADRAO[k]
        if c.get("beas_auth") == "B1SESSION":
            c["beas_auth"] = "BSL"
    if not com_senha:
        for k in SEGREDOS:
            c[k + "_cadastrada"] = bool(c.pop(k, ""))
    c["dono_data_op"] = "PORTAL"        # o portal é o único dono da data da OP (a opção "APS do Beas" saiu)
    return c


def gravar(s, d: dict, usuario_id: int) -> dict:
    c = config(s, com_senha=True)
    for k in PADRAO:
        if k in SEGREDOS:
            if d.get(k):                       # senha só é trocada quando vem preenchida (nunca volta para a tela)
                c[k] = d[k]
            continue
        if k in d and k != "usuario_portal_id":
            c[k] = d[k]
    if c["modo"] not in ("SERVICE_LAYER", "HANA"):
        raise ErroSAP("Modo deve ser SERVICE_LAYER ou HANA.")
    if c.get("leitura_sl") not in ("VIEWS", "SQLQUERIES"):
        raise ErroSAP("Leitura pelo Service Layer deve ser VIEWS ou SQLQUERIES.")
    for k in ("rfa_udo_lipson", "rfa_udo_cliente"):     # vai no endereço do Service Layer: só letras, números e _
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,49}", str(c.get(k) or "")):
            raise ErroSAP("Objeto do RFA: use só letras, números e _ (ex.: ASPS_PLC).")
    c["intervalo_min"] = max(15, int(c.get("intervalo_min") or 60))
    c["pagina"] = max(20, min(5000, int(c.get("pagina") or 500)))
    c["usuario_portal_id"] = usuario_id          # a carga automática fica registrada em nome de quem ativou
    c["dono_data_op"] = "PORTAL"                 # não existe mais "APS do Beas é o dono" (configuração antiga volta para Portal)
    c["beas_v5"] = True                          # configuração do Beas já no padrão do BSL (não migrar de novo)
    db.gravar_config(s, "sap", c, usuario_id)
    s.commit()
    return config(s)


# ----------------------------------------------------------------------------- Service Layer
class ServiceLayer:
    """Cliente mínimo do Service Layer (só leitura): Login, SQLQueries(...)/List paginado, Logout."""

    def __init__(self, url: str, company_db: str, usuario: str, senha: str, verificar_ssl=True, pagina=500, timeout=120):
        self.base = url.rstrip("/")
        if not self.base.endswith(("/b1s/v1", "/b1s/v2")):
            self.base += "/b1s/v1"
        self.cred = dict(CompanyDB=company_db, UserName=usuario, Password=senha)
        ctx = ssl.create_default_context()
        if not verificar_ssl:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), urllib.request.HTTPCookieProcessor(self.jar))
        self.pagina, self.timeout = pagina, timeout

    def _req(self, metodo, caminho, corpo=None, extra=None):
        return self._req_h(metodo, caminho, corpo, extra)[0]

    def _req_h(self, metodo, caminho, corpo=None, extra=None, _tentativa=0):
        """Chamada com os cabeçalhos da resposta (ETag). Uma nova tentativa em 502/503/504 (balanceador) e, em 401 fora do
        Login, um novo login (sessão expirou: o Service Layer derruba a sessão parada há 30 min)."""
        import time as _t
        url = caminho if caminho.startswith("http") else self.base + "/" + caminho.lstrip("/")
        dados = json.dumps(corpo).encode() if corpo is not None else None
        r = urllib.request.Request(url, data=dados, method=metodo, headers={"Content-Type": "application/json", **(extra or {})})
        try:
            with self.op.open(r, timeout=self.timeout) as resp:
                txt = resp.read().decode("utf-8") or "{}"
                return (json.loads(txt) if txt.strip() else {}), dict(resp.headers.items())
        except urllib.error.HTTPError as e:
            if _tentativa == 0 and e.code in (502, 503, 504):
                _t.sleep(2)
                return self._req_h(metodo, caminho, corpo, extra, 1)
            if _tentativa == 0 and e.code == 401 and not caminho.rstrip("/").endswith(("Login", "Logout")) and self.cred.get("UserName"):
                try:
                    self.login()
                except ErroSAP:
                    pass
                else:
                    return self._req_h(metodo, caminho, corpo, extra, 1)
            try:
                det = json.loads(e.read().decode("utf-8")).get("error", {})
                msg = det.get("message", {}).get("value") if isinstance(det.get("message"), dict) else det.get("message")
            except Exception:                  # noqa: BLE001
                msg = ""
            raise ErroSAP(f"Service Layer respondeu {e.code} em {caminho.split('?')[0]}: {msg or e.reason}") from None
        except urllib.error.URLError as e:
            raise ErroSAP(f"Não consegui falar com o Service Layer ({self.base}): {e.reason}") from None

    def login(self):
        r = self._req("POST", "Login", self.cred)
        if not r.get("SessionId"):
            raise ErroSAP("Login no Service Layer não devolveu a sessão.")
        return r

    def logout(self):
        try:
            self._req("POST", "Logout", {})
        except ErroSAP:
            pass

    def consulta(self, codigo: str, view: bool = False) -> list[dict]:
        """Executa a SQL Query registrada (ou lê a view exposta em view.svc) e junta todas as páginas (odata.nextLink)."""
        if view:
            nome = nome_view(codigo)
            linhas, prox = [], f"view.svc/{urllib.parse.quote(nome)}"
        else:
            linhas, prox = [], f"SQLQueries('{urllib.parse.quote(codigo)}')/List"
        n = 0
        while prox:
            r = self._req("GET", prox, None, {"Prefer": f"odata.maxpagesize={self.pagina}"})
            linhas.extend(r.get("value") or [])
            prox = r.get("odata.nextLink") or r.get("@odata.nextLink")
            if prox and not prox.startswith("http"):
                prox = prox.split("/b1s/v1/")[-1].split("/b1s/v2/")[-1]
                if view and not prox.startswith("view.svc/"):
                    prox = "view.svc/" + prox
                elif not view and not prox.startswith("SQLQueries"):
                    prox = f"SQLQueries('{urllib.parse.quote(codigo)}')/List" + (prox[prox.index("?"):] if "?" in prox else "")
            n += 1
            if n > 2000:
                raise ErroSAP(f"Consulta {codigo}: páginas demais (mais de 2000).")
        return linhas


def _ler_hana(c: dict, abas: list[str], reportar: bool = True) -> dict:
    try:
        from hdbcli import dbapi                # noqa: PLC0415 — opcional
    except ImportError:
        raise ErroSAP("Modo HANA: falta instalar o pacote hdbcli no servidor do portal (pip install hdbcli).") from None
    from concurrent.futures import ThreadPoolExecutor, as_completed
    pasta = os.path.join(os.path.dirname(__file__), "..", "..", "sap", "consultas")
    out = {}
    colunas = c.setdefault("_colunas", {})
    lock_res = threading.Lock()
    concluidas = [0]

    def _exec_aba(aba: str):
        arq = os.path.join(pasta, f"{aba}.sql")
        if not os.path.isfile(arq):
            if aba in OBRIGATORIAS:
                raise ErroSAP(f"Modo HANA: falta o arquivo sap/consultas/{aba}.sql.")
            with lock_res:
                c.setdefault("_faltaram", {})[aba] = f"falta o arquivo sap/consultas/{aba}.sql"
            return
        sql = open(arq, encoding="utf-8").read().strip().rstrip(";")
        con = dbapi.connect(address=c["hana_host"], port=int(c["hana_porta"]), user=c["hana_usuario"], password=c["hana_senha"])
        try:
            cur = con.cursor()
            if c.get("hana_schema"):
                cur.execute(f'SET SCHEMA "{c["hana_schema"]}"')
            try:
                cur.execute(sql)
            except Exception as e:             # noqa: BLE001
                if aba in OBRIGATORIAS:
                    raise ErroSAP(f"Modo HANA: a consulta {aba} deu erro: {e}") from None
                with lock_res:
                    c.setdefault("_faltaram", {})[aba] = f"a consulta deu erro no HANA: {str(e)[:200]}"
                return
            cols = [d[0] for d in (cur.description or [])]
            linhas = [dict(zip(cols, r)) for r in cur.fetchall()]
            with lock_res:
                colunas[aba] = cols
                out[aba] = linhas
        finally:
            con.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_exec_aba, aba): aba for aba in abas}
        for fut in as_completed(futs):
            aba = futs[fut]
            fut.result()
            concluidas[0] += 1
            if reportar:
                atualizar_progresso(max(2, int(65 * concluidas[0] / max(1, len(abas)))),
                                    f"Lendo HANA: {aba} ({concluidas[0]}/{len(abas)})...",
                                    aba_atual=aba, abas_lidas=concluidas[0], total_abas=len(abas))
    if reportar:
        atualizar_progresso(65, f"Consultas HANA concluídas ({len(abas)}/{len(abas)}).",
                            aba_atual="", abas_lidas=len(abas), total_abas=len(abas))
    return out


_cache_clientes_usr: dict[str, tuple[float, dict]] = {}


def invalidar_cache_clientes_usuario(login_sap: str | None = None) -> None:
    if login_sap:
        _cache_clientes_usr.pop(login_sap.strip().lower(), None)
    else:
        _cache_clientes_usr.clear()


def clientes_do_usuario_hana(s, login_sap: str, forcar: bool = False) -> dict | None:
    """Executa sap/consultas/CLIENTES_USUARIO.sql no schema do SAP B1 (OUSR / @SPS_GRUPOECONOMICO / @SPS_MATPLAN_CLIENTE).
    Devolve dict(superuser=bool, existe_ousr=bool, grupos=[(code, name), ...]) ou None se HANA não estiver configurado."""
    lg_key = (login_sap or "").strip().lower()
    if not lg_key:
        return None
    agora_ts = time.time()
    if not forcar and lg_key in _cache_clientes_usr:
        ts_ant, val_ant = _cache_clientes_usr[lg_key]
        if agora_ts - ts_ant < 120:
            return val_ant

    c = config(s, com_senha=True)
    if not c.get("hana_host") or not c.get("hana_usuario") or not c.get("hana_schema"):
        return None
    pasta = os.path.join(os.path.dirname(__file__), "..", "..", "sap", "consultas")
    arq = os.path.join(pasta, "CLIENTES_USUARIO.sql")
    if not os.path.isfile(arq):
        return None

    try:
        from hdbcli import dbapi                # noqa: PLC0415
    except ImportError:
        return None

    sql = open(arq, encoding="utf-8").read().strip()
    con = dbapi.connect(address=c["hana_host"], port=int(c["hana_porta"]), user=c["hana_usuario"], password=c["hana_senha"])
    try:
        cur = con.cursor()
        cur.execute(f'SET SCHEMA "{c["hana_schema"]}"')
        cur.execute(
            'SELECT "USER_CODE", "U_NAME", "SUPERUSER", COALESCE("U_SPS_PerfilMatPlan", \'\') FROM "OUSR" WHERE UPPER("USER_CODE") = UPPER(?)',
            (login_sap.strip(),),
        )
        row_u = cur.fetchone()
        if not row_u:
            res_vazio = dict(existe_ousr=False, superuser=False, user_code=login_sap.strip(), nome_sap="", perfil_sap="", grupos=[])
            _cache_clientes_usr[lg_key] = (agora_ts, res_vazio)
            return res_vazio

        cur.execute(sql, (row_u[0],))
        grupos = [(str(r[0] or "").strip(), str(r[1] or "").strip()) for r in cur.fetchall() if (r[0] or r[1])]
        res = dict(
            existe_ousr=True,
            superuser=str(row_u[2] or "").upper() == "Y",
            user_code=str(row_u[0]),
            nome_sap=str(row_u[1] or row_u[0]).strip(),
            perfil_sap=str(row_u[3] or "").strip().upper(),
            grupos=grupos,
        )
        _cache_clientes_usr[lg_key] = (agora_ts, res)
        cur.close()
        return res
    except Exception:                           # noqa: BLE001
        return None
    finally:
        con.close()


def buscar(c: dict, so_testar=False) -> dict:
    """{aba: [linhas]} lidas do SAP. so_testar = só faz o login e lê 1 página da 1ª consulta."""
    abas = [a for a in c["consultas"] if c["consultas"][a] and not (a in NAO_LIGADAS and c["consultas"][a] == CONSULTAS_PADRAO.get(a))]
    c["_faltaram"] = {}
    c["_colunas"] = {}
    if c["modo"] == "HANA":
        return _ler_hana(c, abas[:1] if so_testar else abas, reportar=not so_testar)
    if not c.get("url") or not c.get("company_db") or not c.get("usuario"):
        raise ErroSAP("Preencha o endereço do Service Layer, a base (CompanyDB) e o usuário.")
    sl = ServiceLayer(c["url"], c["company_db"], c["usuario"], c.get("senha") or "", c.get("verificar_ssl", True),
                      5 if so_testar else c.get("pagina", 500))
    sl.login()
    try:
        out = {}
        for idx, aba in enumerate(abas):
            if not so_testar:
                atualizar_progresso(max(2, int(65 * idx / max(1, len(abas)))),
                                    f"Lendo Service Layer: {aba} ({idx + 1}/{len(abas)})...",
                                    aba_atual=aba, abas_lidas=idx, total_abas=len(abas))
            try:
                out[aba] = sl.consulta(c["consultas"][aba], view=c.get("leitura_sl") == "VIEWS")
            except ErroSAP as e:
                if aba in OBRIGATORIAS or so_testar:
                    raise ErroSAP(f"Aba {aba} (consulta {c['consultas'][aba]}): {e}") from None
                log.warning("aba opcional %s não veio: %s", aba, e)
                c["_faltaram"][aba] = str(e)[:300]      # WEB50: vira falha da carga (aviso + Validação), não fica em silêncio
            if so_testar:
                break
        return out
    finally:
        sl.logout()


def _valor(v):
    if isinstance(v, str) and len(v) >= 10 and v[4] == "-" and v[7] == "-":
        try:
            return dt.datetime.fromisoformat(v.replace("Z", "")[:19]) if "T" in v else dt.datetime.fromisoformat(v[:10])
        except ValueError:
            return v
    return v


def montar_planilha(dados: dict, ultima_carga: bytes | None, colunas: dict | None = None) -> bytes:
    """Planilha no formato da carga SAP: uma aba por consulta + as abas mantidas pela Lipson da última carga."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    colunas = colunas or {}
    for aba, linhas in dados.items():
        if not linhas:
            cols_vazias = list(colunas.get(aba) or [])
            if not cols_vazias and aba not in OBRIGATORIAS:
                continue
            ws = wb.create_sheet(aba[:31])
            if cols_vazias:
                ws.append(cols_vazias)
            continue
        ws = wb.create_sheet(aba[:31])
        cols = list(linhas[0].keys())
        for l in linhas[1:]:
            for k in l:
                if k not in cols:
                    cols.append(k)
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        ws.append(cols)
        for l in linhas:
            ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v := _valor(l.get(k)), str) else v for k in cols])
    if ultima_carga:
        ant = openpyxl.load_workbook(io.BytesIO(ultima_carga), read_only=True, data_only=True)
        for nome in ant.sheetnames:
            if nome.upper() in ABAS_LIPSON and nome not in wb.sheetnames:
                ws = wb.create_sheet(nome)
                for r in ant[nome].iter_rows(values_only=True):
                    ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _ultima_carga(s):
    from . import servico
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    return zlib.decompress(g.arquivo) if g is not None and g.arquivo else None


def sincronizar(s, origem="MANUAL", usuario_id=None, so_testar=False) -> dict:
    """Busca no SAP, monta a planilha, confere e importa (igual à importação manual). Registra no histórico."""
    if not _trava.acquire(blocking=False):
        return dict(ok=False, em_andamento=True, mensagem="Já tem uma busca no SAP rodando. Aguarde terminar.", progresso=progresso())
    reg = db.SincronizacaoSAP(origem="TESTE" if so_testar else origem, usuario_id=usuario_id)
    s.add(reg)
    s.commit()
    try:
        if not so_testar:
            _progresso.update(rodando=True, percentual=1, etapa="Conectando ao SAP...", aba_atual="",
                              abas_lidas=0, total_abas=0, inicio_ts=time.time(), segundos=0, ok=None, mensagem="")
        c = config(s, com_senha=True)
        t0 = time.time()
        dados = buscar(c, so_testar=so_testar)
        cont = {k: len(v) for k, v in dados.items()}
        reg.linhas = json.dumps(cont)
        if so_testar:
            reg.status, reg.mensagem = "OK", f"Conexão OK ({c['modo']}). Leu {sum(cont.values())} linha(s) de {', '.join(cont)} em {time.time() - t0:.1f}s."
            return dict(ok=True, mensagem=reg.mensagem, linhas=cont)
        falta = [a for a in OBRIGATORIAS if a not in dados]
        if falta:
            raise ErroSAP(f"Não vieram as abas obrigatórias: {', '.join(falta)}.")
        from . import carga_sap
        from .main import _importar_carga_sap
        u = s.get(db.Usuario, usuario_id or c.get("usuario_portal_id")) or \
            s.scalar(select(db.Usuario).where(db.Usuario.perfil == "ADMIN", db.Usuario.ativo == True).limit(1))  # noqa: E712
        hoje = dt.date.today()
        nome = f"SAP_{c['modo']}_{dt.datetime.now():%Y-%m-%d_%H%M}"
        pacote_mem = {"_dados_memoria": dados, "_colunas": c.get("_colunas") or {}}
        atualizar_progresso(70, "Validando estrutura das consultas SAP em memória...")
        conf = carga_sap.conferir(pacote_mem, hoje)
        if not conf["ok"]:
            raise ErroSAP("Validação das consultas SAP falhou: " + " | ".join(conf["erros"]))
        atualizar_progresso(77, "Convertendo estruturas, estoques, OPs e pedidos em memória...")
        lido = carga_sap.converter(pacote_mem, hoje)
        lido["avisos"] = [f"CONFERÊNCIA DA CARGA: {a}" for a in conf["alertas"]] + lido["avisos"]
        lido["conferencia"] = conf
        atualizar_progresso(84, "Calculando MRP e atualizando clientes...")
        r = _importar_carga_sap(lido, [(nome, b"")], hoje.isoformat(), f"busca automática no SAP ({reg.origem.lower()})", u, s)
        if not isinstance(r, dict):
            raise ErroSAP("A importação recusou a carga (usuário sem perfil de Administrador?).")
        reg.importacao_id = r["id"]
        if c.get("_faltaram"):                   # WEB50: abas opcionais que não vieram viram falha da carga (aviso)
            from . import saude_carga
            for aba, erro in c["_faltaram"].items():
                saude_carga.falha(s, f"Aba {aba} do SAP não veio", erro, impede_compra=aba in AFETAM_COMPRA, carga_id=r["id"])
        reg.status = "OK"
        reg.mensagem = (f"Importada: {len(r.get('clientes', []))} cliente(s), {sum(cont.values())} linhas lidas em {time.time() - t0:.0f}s."
                        + (f" ATENÇÃO: não vieram {', '.join(c['_faltaram'])} — veja Validação da Carga SAP." if c.get("_faltaram") else ""))
        atualizar_progresso(100, "Sincronização SAP concluída!", rodando=False, ok=True, mensagem=reg.mensagem, segundos=int(time.time() - t0))
        return dict(ok=True, mensagem=reg.mensagem, linhas=cont, importacao=r["id"])
    except Exception as e:                     # noqa: BLE001
        s.rollback()
        reg = s.get(db.SincronizacaoSAP, reg.id)
        reg.status, reg.mensagem = "ERRO", str(e)[:2000]
        if not so_testar:
            atualizar_progresso(_progresso.get("percentual") or 0, "Erro na sincronização SAP", rodando=False, ok=False, mensagem=reg.mensagem)
        log.warning("busca no SAP falhou: %s", e)
        return dict(ok=False, mensagem=reg.mensagem)
    finally:
        if not so_testar:
            _progresso["rodando"] = False
        reg.fim = dt.datetime.now()
        s.commit()
        _trava.release()


def iniciar_sincronizacao_bg(origem="MANUAL", usuario_id=None) -> dict:
    if _trava.locked():
        return dict(ok=False, em_andamento=True, mensagem="Já tem uma busca no SAP rodando. Aguarde terminar.", progresso=progresso())

    def _worker():
        with db.SessionLocal() as s_bg:
            sincronizar(s_bg, origem=origem, usuario_id=usuario_id, so_testar=False)

    _progresso.update(rodando=True, percentual=1, etapa="Iniciando busca no SAP...", aba_atual="",
                      abas_lidas=0, total_abas=0, inicio_ts=time.time(), segundos=0, ok=None, mensagem="")
    threading.Thread(target=_worker, name="sap-manual-bg", daemon=True).start()
    return dict(ok=True, iniciado=True, em_andamento=True, mensagem="Sincronização com o SAP iniciada.", progresso=progresso())


def historico(s, n=30) -> list[dict]:
    q = select(db.SincronizacaoSAP).order_by(db.SincronizacaoSAP.id.desc()).limit(n)
    return [dict(id=x.id, inicio=x.inicio.isoformat(timespec="seconds") if x.inicio else None,
                 fim=x.fim.isoformat(timespec="seconds") if x.fim else None, origem=x.origem, status=x.status, mensagem=x.mensagem or "",
                 linhas=json.loads(x.linhas) if x.linhas else {}, importacao_id=x.importacao_id) for x in s.scalars(q)]


def _laco():
    while True:
        time.sleep(60)
        try:
            with db.SessionLocal() as s:
                c = config(s)
                if not c["ativo"]:
                    continue
                agora = dt.datetime.now()
                hm = agora.strftime("%H:%M")
                if not (c["inicio"] <= hm <= c["fim"]):
                    continue
                ult = s.scalar(select(db.SincronizacaoSAP).where(db.SincronizacaoSAP.origem == "AGENDADA")
                               .order_by(db.SincronizacaoSAP.id.desc()).limit(1))
                if ult and ult.inicio and (agora - ult.inicio).total_seconds() < c["intervalo_min"] * 60:
                    continue
                sincronizar(s, "AGENDADA")
        except Exception:                      # noqa: BLE001
            log.exception("falha na busca agendada no SAP")


def iniciar_agendador():
    global _iniciado
    if _iniciado:
        return
    _iniciado = True
    threading.Thread(target=_laco, name="sap-agendado", daemon=True).start()
