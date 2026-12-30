"""GRAVAÇÃO NO SAP / BEAS — só três coisas, sempre com motivo e registro:

* PC: data de entrega de uma linha de pedido de compra  → SAP Service Layer: PATCH PurchaseOrders(DocEntry) {DocumentLines: [{LineNum, ShipDate}]}
* PV: data de entrega de uma linha de pedido de venda   → SAP Service Layer: PATCH Orders(DocEntry)         {DocumentLines: [{LineNum, ShipDate}]}
* OP: início e término da OP do BEAS (a OP da Lipson é do Beas) → Beas Service Layer (BSL, OData do Beas):
  PUT Workorder(DocEntry) {"StartDate", "EndDate"} (DocEntry = BELNR_ID = coluna "OP" da carga), login próprio do
  BSL (POST /odata4/Login). Método, caminho e corpo continuam configuráveis em Conexão SAP. O PORTAL é o único dono
  da data da OP (decisão de 02/12/2026): o APS do Beas fica só como data de referência (lida na carga).
  Nunca grava direto nas tabelas do Beas por SQL (não é suportado e deixaria o cálculo do Beas inconsistente).

Tudo o mais continua só leitura. No SAP o DocEntry é achado pelo número do documento (DocNum); só documentos
ABERTOS são alterados. Nas linhas omitidas do PATCH o Service Layer mantém o que já existe.

Liga em Conexão SAP e E-mail → "Permitir gravar datas no SAP" (o usuário de integração precisa ter permissão de
alteração nesses documentos). Cada tentativa (com sucesso ou erro) fica na tabela gravacoes_sap.
"""
from __future__ import annotations

import base64
import datetime as dt
import json

from . import db, sap_conector

OBJ = {
    "PC": dict(ent="PurchaseOrders", chave="DocEntry", num="DocNum", status="DocumentStatus", aberto=("bost_Open",), nome="pedido de compra"),
    "PV": dict(ent="Orders", chave="DocEntry", num="DocNum", status="DocumentStatus", aberto=("bost_Open",), nome="pedido de venda"),
}
# quem pode gravar o quê (02/12/2026: o PCP NÃO altera pedido de venda — só a programação/OP)
PERFIS = {"PC": ("ADMIN", "COMPRADOR", "PLANEJADOR"), "PV": ("ADMIN", "PLANEJADOR"), "OP": ("ADMIN", "PCP")}
PADRAO_CORPO = '{"StartDate": "{inicio} {hora_inicio}", "EndDate": "{fim} {hora_fim}"}'


class ErroGravacao(Exception):
    pass


def status(s) -> dict:
    c = sap_conector.config(s)
    if not c.get("gravar_ativo"):
        return dict(ativo=False, motivo="A gravação no SAP está desligada (Conexão SAP e E-mail → Permitir gravar datas no SAP).")
    if not c.get("url"):
        return dict(ativo=False, motivo="A gravação no SAP precisa da URL da Service Layer (SL_URL) configurada no .env.")
    return dict(ativo=True, motivo="")


def status_op(s) -> dict:
    """OP do Beas: além da gravação ligada, precisa do endereço do BSL. O portal é sempre o dono da data da OP."""
    st = status(s)
    if not st["ativo"]:
        return st
    c = sap_conector.config(s)
    if not c.get("beas_url"):
        return dict(ativo=False, motivo="Falta o endereço do Beas Service Layer (Conexão SAP e E-mail → OP do Beas). A programação fica só no portal.")
    return dict(ativo=True, motivo="")


MOTIVOS_ORDR = {
    "Pedido do cliente (nova data solicitada)": "1",
    "Falta de matéria-prima / embalagem": "2",
    "Atraso do fornecedor (pedido de compra)": "3",
    "Atraso no envio de insumo pelo cliente": "4",
    "Capacidade / reprogramação da produção": "5",
    "Alinhamento comercial com o cliente": "6",
    "Outro": "7",
}


def _codigo_motivo_pv(motivo: str) -> str:
    m = str(motivo or "").strip()
    if m in MOTIVOS_ORDR:
        return MOTIVOS_ORDR[m]
    if m in MOTIVOS_ORDR.values():
        return m
    m_low = m.lower()
    for rotulo, cod in MOTIVOS_ORDR.items():
        if rotulo.lower() == m_low or rotulo.lower().startswith(m_low):
            return cod
    return "7"


def _sl(s, u=None):
    st = status(s)
    if not st["ativo"]:
        raise ErroGravacao(st["motivo"])
    c = sap_conector.config(s, com_senha=True)
    usr_sl = (c.get("usuario") or "").strip()
    pwd_sl = c.get("senha") or ""
    if (not usr_sl or not pwd_sl) and u is not None:
        from .main import obter_credencial_sl_sessao
        cred = obter_credencial_sl_sessao(u.id)
        if cred:
            usr_sl, pwd_sl = cred[0], cred[1]
    if not usr_sl or not pwd_sl:
        raise ErroGravacao("Sessão da Service Layer expirada em memória. Saia e faça login novamente no portal, ou configure SL_USER e SL_PASS no .env.")
    sl = sap_conector.ServiceLayer(c["url"], c["company_db"], usr_sl, pwd_sl, c.get("verificar_ssl", False))
    sl.login()
    return sl


def _sim(v) -> bool:
    """Campos J/N, Y/N, true/false, 1/0 do Beas."""
    return str(v).strip().upper() in ("J", "Y", "TRUE", "1", "TYES", "YES")


class Beas:
    """Cliente do BEAS SERVICE LAYER (BSL, OData do Beas — help.beascloud.com/script…/bslworkorder.htm).

    * Autenticação BSL (padrão): POST {beas_url}/Login {"User","Pwd"[,"ServicePwd"]} → sessão em cookie; Logout no fim.
      B1SESSION = reaproveita a sessão do Service Layer do SAP; BASIC = usuário/senha no cabeçalho; NENHUMA = BSL com
      "Disable Authorization".
    * OP = entidade "Workorder", chave DocEntry = BELNR_ID (a coluna "OP" da carga já é o BELNR_ID).
      Campos: StartDate (ANFZEIT), EndDate (ENDZEIT), DeliveryDate (LFGDAT), Closed, Locked/Lock, ApsStatus.
    * Alteração: PUT Workorder(DocEntry) {"StartDate":"aaaa/mm/dd hh:mm","EndDate":...} (método, caminho e corpo
      configuráveis). Antes, confere se a OP está fechada/bloqueada; depois, relê as datas gravadas.
    """

    def __init__(self, s):
        c = sap_conector.config(s, com_senha=True)
        self.c, self.base, self.extra = c, c["beas_url"].rstrip("/"), {}
        self.auth = (c.get("beas_auth") or "BSL").upper()
        self.sl = sap_conector.ServiceLayer(self.base, "", "", "", c.get("verificar_ssl", True))
        self.sb1 = None
        self.logado = False
        if self.auth == "B1SESSION":
            self.sb1 = sap_conector.ServiceLayer(c["url"], c["company_db"], c["usuario"], c["senha"], c.get("verificar_ssl", True))
            self.sb1.login()
            self.sl = self.sb1
        elif self.auth == "BASIC":
            tok = base64.b64encode(f"{c.get('beas_usuario') or ''}:{c.get('beas_senha') or ''}".encode()).decode()
            self.extra = {"Authorization": "Basic " + tok}
        elif self.auth == "BSL":
            corpo = {"User": c.get("beas_usuario") or "", "Pwd": c.get("beas_senha") or ""}
            if c.get("beas_senha_servico"):
                corpo["ServicePwd"] = c["beas_senha_servico"]
            try:
                r = self.req("POST", "Login", corpo)
            except ErroGravacao as e:
                if " 401 " in str(e) or " 403 " in str(e) or "401 em" in str(e) or "403 em" in str(e):
                    _trava_login(s, str(e))     # 3 senhas erradas bloqueiam o usuário do Beas por 2 h: não tenta de novo sozinho
                raise
            self.logado = True
            tok = (r or {}).get("SessionId") or (r or {}).get("Token") or (r or {}).get("token") if isinstance(r, dict) else None
            if tok and not any(True for _ in self.sl.jar):
                self.extra = {"Authorization": "Bearer " + str(tok)}

    def req(self, metodo, caminho, corpo=None):
        try:
            return self.sl._req(metodo, self.base + "/" + caminho.lstrip("/"), corpo, self.extra)
        except sap_conector.ErroSAP as e:
            raise ErroGravacao(str(e).replace("Service Layer respondeu", "O Beas (BSL) respondeu")
                               .replace("Não consegui falar com o Service Layer", "Não consegui falar com o Beas (BSL)")) from None

    def _data(self, d: dt.date) -> str:
        return d.strftime(self.c.get("beas_formato_data") or "%Y/%m/%d")

    def ler_op(self, op: str) -> dict:
        r = self.req("GET", (self.c.get("beas_caminho_op") or "Workorder({op})").replace("{op}", str(op)))
        if isinstance(r, dict) and isinstance(r.get("value"), list):
            r = r["value"][0] if r["value"] else {}
        return r or {}

    def gravar_op(self, op: str, inicio: dt.date, fim: dt.date) -> dict:
        caminho = (self.c.get("beas_caminho_op") or "Workorder({op})").replace("{op}", str(op))
        corpo = (self.c.get("beas_corpo_op") or PADRAO_CORPO) \
            .replace("{inicio}", self._data(inicio)).replace("{fim}", self._data(fim)) \
            .replace("{hora_inicio}", self.c.get("beas_hora_inicio") or "06:00").replace("{hora_fim}", self.c.get("beas_hora_fim") or "22:00") \
            .replace("{op}", str(op))
        try:
            corpo_json = json.loads(corpo)
        except ValueError:
            raise ErroGravacao("O corpo da chamada da OP do Beas (Conexão SAP) não é um JSON válido.") from None
        conferir = self.c.get("beas_conferir", True)
        antes, aviso = {}, ""
        if conferir:
            antes = self.ler_op(op)
            if not antes:
                raise ErroGravacao(f"OP {op} não encontrada no Beas.")
            if _sim(antes.get("Closed")):
                raise ErroGravacao(f"OP {op} está fechada no Beas: não dá para mudar a data.")
            if _sim(antes.get("Locked", antes.get("Lock"))):
                raise ErroGravacao(f"OP {op} está bloqueada no Beas.")
            if _sim(antes.get("ApsStatus")):
                aviso = " Atenção: esta OP está planejada pelo APS — o próximo cálculo do APS pode mudar a data (fixe no Gantt se precisar)."
        self.req(self.c.get("beas_metodo") or "PUT", caminho, corpo_json)
        rec = (self.c.get("beas_caminho_recalculo") or "").strip()
        if rec:
            self.req("GET", rec.replace("{op}", str(op)))
        depois = {}
        if conferir:
            try:
                depois = self.ler_op(op)
            except ErroGravacao as e:      # a OP JÁ foi alterada: não é erro de gravação, é falta de conferência
                aviso += f" Gravado, mas não consegui reler a OP para conferir ({str(e)[:80]})."
        return dict(antes=antes, depois=depois, aviso=aviso)

    def testar(self) -> dict:
        r = self.req("GET", "Workorder?$top=1&$select=DocEntry,StartDate,EndDate")
        v = r.get("value") if isinstance(r, dict) else None
        return dict(ok=True, mensagem="Conectou no Beas Service Layer" + (f" (OP de exemplo: {v[0].get('DocEntry')})." if v else "."))

    def fechar(self):
        if self.sb1:
            self.sb1.logout()
        elif self.logado:
            try:
                self.req("POST", "Logout", {})
            except ErroGravacao:
                pass


def _documento(sl, obj: str, numero: str, doc_entry=None) -> dict:
    """Acha o documento ABERTO. Pela chave interna (DocEntry) quando a carga traz; pelo número (DocNum) só se ele for único —
    com mais de uma série (ex.: uma por filial) o mesmo número existe em documentos diferentes e o portal recusa."""
    o = OBJ[obj]
    if str(doc_entry or "").strip().isdigit():
        d = sl._req("GET", f"{o['ent']}({int(doc_entry)})?$select={o['chave']},{o['num']},{o['status']}")
        if str(d.get(o["num"])) != str(numero).split("/")[0].strip():
            raise ErroGravacao(f"O {o['nome']} {numero} não confere com a chave interna da carga (no SAP é o nº {d.get(o['num'])}). Atualize a carga.")
    else:
        n = str(numero).split("/")[0].strip()
        if not n.isdigit():
            raise ErroGravacao(f"Número de {o['nome']} inválido: {numero}")
        q = f"{o['ent']}?$filter={o['num']} eq {n}&$select={o['chave']},{o['num']},{o['status']}"
        v = sl._req("GET", q.replace(" ", "%20")).get("value") or []
        if not v:
            raise ErroGravacao(f"{o['nome'].capitalize()} {n} não encontrado no SAP.")
        if len(v) > 1:
            raise ErroGravacao(f"Há {len(v)} documentos com o nº {n} no SAP (séries diferentes). Para gravar com segurança, a carga precisa "
                               "trazer a chave interna (DocEntry) — consultas v7.")
        d = v[0]
    if d.get(o["status"]) not in o["aberto"]:
        raise ErroGravacao(f"{o['nome'].capitalize()} {numero} não está aberto no SAP ({d.get(o['status'])}): não dá para alterar.")
    return d


def _linha_ao_vivo(sl, obj: str, doc_entry: int, linha: int, item: str, antes) -> tuple[dict, str]:
    """Lê a linha no SAP agora (com o ETag do documento) e confere: existe, é do item certo, está aberta e a data é a da carga."""
    o = OBJ[obj]
    doc, hdr = sl._req_h("GET", f"{o['ent']}({doc_entry})?$select={o['chave']},{o['num']},{o['status']},DocumentLines")
    etag = hdr.get("ETag") or hdr.get("etag") or ""
    lin = next((x for x in doc.get("DocumentLines") or [] if int(x.get("LineNum", -1)) == int(linha)), None)
    if lin is None:
        raise ErroGravacao(f"A linha {linha} não existe mais no {o['nome']} {doc.get(o['num'])}. Atualize a carga.")
    if item and lin.get("ItemCode") is not None and str(lin.get("ItemCode") or "").strip() != str(item).strip():
        raise ErroGravacao(f"A linha {linha} do {o['nome']} {doc.get(o['num'])} é do item {lin.get('ItemCode')}, não do {item}. Atualize a carga.")
    if lin.get("LineStatus") not in (None, "bost_Open"):
        raise ErroGravacao(f"A linha {linha} do {o['nome']} {doc.get(o['num'])} está fechada no SAP: não dá para mudar a data.")
    atual = str(lin.get("ShipDate") or "")[:10]
    if antes and atual and atual != str(antes)[:10]:
        raise ErroGravacao(f"A data dessa linha mudou no SAP depois da carga: está {atual[8:10]}/{atual[5:7]}/{atual[:4]} (a carga dizia "
                           f"{str(antes)[8:10]}/{str(antes)[5:7]}/{str(antes)[:4]}). Atualize a carga antes de gravar.")
    return lin, etag


def _registrar(s, u, obj, numero, linha, item, campo, antes, depois, motivo, obs, ok, msg):
    s.add(db.GravacaoSAP(usuario_id=u.id, objeto=obj, numero=str(numero), linha=str(linha or ""), item=item or "", campo=campo,
                         antes=str(antes or ""), depois=str(depois or ""), motivo=motivo or "", observacao=obs or "", ok=ok, mensagem=msg))
    s.add(db.Auditoria(usuario_id=u.id, acao=f"sap_{obj.lower()}",
                       detalhe=f"{'OK' if ok else 'ERRO'} {obj} {numero}{('/' + str(linha)) if linha not in (None, '') else ''} {campo}: {antes} → {depois} ({motivo}) {'' if ok else msg}"))


def gravar_linha(s, u, obj: str, numero: str, linha, data: dt.date, motivo: str, obs: str = "", item: str = "", antes=None,
                 doc_entry=None) -> dict:
    """Data de entrega (ShipDate) de uma linha de PC ou PV no SAP: documento pela chave interna, linha conferida ao vivo
    (item, aberta, data igual à da carga), PATCH só da linha com If-Match (ETag — se outra pessoa mudou o documento no meio,
    o SAP recusa) e releitura do que ficou gravado."""
    if obj not in OBJ:
        raise ErroGravacao("Objeto inválido.")
    if u.perfil not in PERFIS[obj]:
        raise ErroGravacao(f"Seu perfil não altera {OBJ[obj]['nome']} no SAP.")
    if not motivo:
        raise ErroGravacao("Informe o motivo da alteração.")
    if linha in (None, ""):
        raise ErroGravacao("Linha do documento não informada na carga (coluna Linha).")
    sl = None
    try:
        sl = _sl(s, u)
        d = _documento(sl, obj, numero, doc_entry)
        de = d[OBJ[obj]["chave"]]
        lin, etag = _linha_ao_vivo(sl, obj, de, int(linha), item, antes)
        if str(lin.get("ShipDate") or "")[:10] == data.isoformat():
            _registrar(s, u, obj, numero, linha, item, "ShipDate", antes, data.isoformat(), motivo, obs, True, "já estava com esta data no SAP")
            s.commit()
            return dict(ok=True, mensagem=f"O SAP já estava com {data:%d/%m/%Y} nessa linha.")
        # nunca usar B1S-ReplaceCollectionsOnPatch aqui: ele APAGA as linhas que não vierem no corpo
        payload = dict(DocumentLines=[dict(LineNum=int(linha), ShipDate=data.isoformat())])
        if obj == "PV":
            payload["DocDueDate"] = data.isoformat()
            payload["U_SPS_Motivo"] = _codigo_motivo_pv(motivo)
            payload["U_SPS_Obs"] = str(obs or "")
        sl._req_h("PATCH", f"{OBJ[obj]['ent']}({de})", payload,
                  {"If-Match": etag} if etag else None)
        lin2, _e = _linha_ao_vivo(sl, obj, de, int(linha), item, None)
        gravada = str(lin2.get("ShipDate") or "")[:10]
        ok = gravada == data.isoformat()
        msg = "gravado e conferido" if ok else f"o SAP aceitou, mas a linha ficou com {gravada}"
        _registrar(s, u, obj, numero, linha, item, "ShipDate", antes, gravada or data.isoformat(), motivo, obs, ok, msg)
        s.commit()
        return dict(ok=ok, mensagem=(f"Data gravada no SAP e conferida: {OBJ[obj]['nome']} {numero}, linha {linha} → {data:%d/%m/%Y}." if ok
                                     else f"Atenção: o SAP aceitou a alteração, mas a linha ficou com {gravada}. Confira no SAP."))
    except (ErroGravacao, sap_conector.ErroSAP, ValueError) as e:
        m = str(e)
        if " 412 " in m or "412 em" in m:
            m = "Outra pessoa alterou esse documento no SAP enquanto o portal gravava. Atualize a carga e tente de novo."
        _registrar(s, u, obj, numero, linha, item, "ShipDate", antes, data.isoformat(), motivo, obs, False, m)
        s.commit()
        return dict(ok=False, mensagem=m)
    finally:
        if sl:
            sl.logout()


def _curta(d: dict) -> str:
    v = [str(x)[:16] for x in ((d or {}).get("StartDate"), (d or {}).get("EndDate")) if x]
    return " a ".join(v)


def _trava_login(s, msg: str):
    """Login recusado no Beas: marca a configuração e para de tentar (o Beas bloqueia o usuário por 2 h depois de 3 senhas
    erradas — e cada tentativa ocupa licença). Volta a valer quando o Administrador testa a conexão com sucesso."""
    try:
        c = db.ler_config(s, "sap", {}) or {}
        c["beas_login_travado"] = dt.datetime.now().isoformat(timespec="minutes")
        c["beas_login_erro"] = msg[:200]
        db.gravar_config(s, "sap", c, None)
        s.commit()
    except Exception:                      # noqa: BLE001
        s.rollback()


def _destrava_login(s):
    c = db.ler_config(s, "sap", {}) or {}
    if c.pop("beas_login_travado", None):
        c.pop("beas_login_erro", None)
        db.gravar_config(s, "sap", c, None)
        s.commit()


def gravar_op(s, u, op: str, inicio: dt.date, fim: dt.date, motivo: str, obs: str = "", item: str = "", antes=None) -> dict:
    """Início e término da OP do BEAS pelo Beas Service Layer (PUT Workorder(DocEntry))."""
    if u.perfil not in PERFIS["OP"]:
        raise ErroGravacao("Só o PCP (ou o Administrador) altera OP no Beas.")
    if inicio > fim:
        raise ErroGravacao("O início da produção não pode ser depois do término.")
    depois = f"{inicio.isoformat()} a {fim.isoformat()}"
    st = status_op(s)
    trav = (db.ler_config(s, "sap", {}) or {}).get("beas_login_travado")
    if st["ativo"] and trav:
        st = dict(ativo=False, motivo=f"O login no Beas foi recusado em {trav[8:10]}/{trav[5:7]} {trav[11:16]}: o portal parou de tentar para não "
                                      "bloquear o usuário de integração. O Administrador confere a senha e clica em Testar conexão (OP do Beas).")
    if not st["ativo"]:
        _registrar(s, u, "OP", op, "", item, "Beas início+término", antes, depois, motivo, obs, False, st["motivo"])
        return dict(ok=False, mensagem=st["motivo"])
    b = None
    try:
        b = Beas(s)
        r = b.gravar_op(op, inicio, fim)
        no_beas = _curta(r["depois"])
        msg = (f"OP {op} no Beas: início {inicio:%d/%m/%Y}, término {fim:%d/%m/%Y}."
               + (f" Conferido no Beas: {no_beas}." if no_beas else "") + r["aviso"])
        _registrar(s, u, "OP", op, "", item, "Beas início+término", antes or _curta(r["antes"]), depois, motivo, obs, True, msg[:250])
        return dict(ok=True, mensagem=msg, aviso=r["aviso"])
    except (ErroGravacao, sap_conector.ErroSAP, ValueError) as e:
        msg = str(e).replace("Service Layer respondeu", "O Beas (BSL) respondeu")
        _registrar(s, u, "OP", op, "", item, "Beas início+término", antes, depois, motivo, obs, False, msg)
        return dict(ok=False, mensagem=msg)
    finally:
        if b:
            b.fechar()


def testar_beas(s) -> dict:
    """Teste de conexão com o Beas Service Layer (login + leitura de 1 OP + logout). Não grava nada."""
    c = sap_conector.config(s)
    if not c.get("beas_url"):
        return dict(ok=False, mensagem="Informe o endereço do Beas Service Layer (ex.: http://servidor-beas:8013/odata4).")
    b = None
    try:
        b = Beas(s)
        r = b.testar()
        _destrava_login(s)
        return r
    except (ErroGravacao, sap_conector.ErroSAP, ValueError) as e:
        return dict(ok=False, mensagem=str(e))
    finally:
        if b:
            b.fechar()


# ------------------------------------------------------------------ CRIAR documentos (Portal de Compras e "Posso atender?")
# 05/12/2026 — decisões do Guilherme:
# * PC: um por fornecedor × fábrica. O item que o SAP recusar (travas de banco da SPS/TransactionNotification) aparece
#   como "erro ao adicionar este item" e os outros itens SÃO adicionados. Quando a mensagem do SAP não diz qual item
#   barrou, o PC daquele fornecedor NÃO é gravado e a mensagem aparece com a lista de itens (os outros fornecedores seguem).
# * PV: sempre é adicionado (limite de crédito, licença vencida do cliente e lead time só AVISAM, antes, no portal).
# Antes de criar, o portal procura no SAP um documento com a mesma referência do portal (não cria em dobro se a rede cair).
CRIA = {"PC": dict(ent="PurchaseOrders", nome="pedido de compra", perfis=("ADMIN", "COMPRADOR", "PLANEJADOR")),
        "PV": dict(ent="Orders", nome="pedido de venda", perfis=("ADMIN", "PLANEJADOR"))}


def status_criar(s, obj: str) -> dict:
    """Criar PC/PV exige a gravação ligada E a chave própria do documento (Conexão SAP → Criar pedidos de compra / de venda)."""
    st = status(s)
    if not st["ativo"]:
        nome = "pedidos de compra" if obj == "PC" else "pedidos de venda"
        return dict(ativo=False, motivo=st["motivo"].replace("A gravação no SAP está desligada (Conexão SAP e E-mail → Permitir gravar datas no SAP).",
                                                             f"A gravação no SAP está desligada (Conexão SAP e E-mail → Permitir gravar no SAP e Criar {nome})."))
    c = sap_conector.config(s)
    if obj == "PC" and not c.get("criar_pc_ativo"):
        return dict(ativo=False, motivo="A criação de pedidos de compra no SAP está desligada (Conexão SAP e E-mail → Criar pedidos de compra).")
    if obj == "PV" and not c.get("criar_pv_ativo"):
        return dict(ativo=False, motivo="A criação de pedidos de venda no SAP está desligada (Conexão SAP e E-mail → Criar pedidos de venda).")
    return dict(ativo=True, motivo="")


def campo_ref(s) -> str:
    """Campo onde vai a referência do portal (evita documento em dobro). Padrão: Comments (Observações); a TI pode trocar por
    um campo de usuário (ex.: U_PORTAL_REF) em Conexão SAP → Referência do portal."""
    return (sap_conector.config(s).get("campo_ref_portal") or "Comments").strip() or "Comments"


def _ja_existe(sl, ent: str, campo: str, ref: str):
    if campo.startswith("U_"):
        filtro = f"{campo} eq '{ref}'"
    else:
        filtro = f"contains({campo},'[{ref}]')"
    q = f"{ent}?$filter={filtro}&$select=DocEntry,DocNum&$top=1"
    try:
        v = (sl._req("GET", q.replace(" ", "%20")) or {}).get("value") or []
    except (sap_conector.ErroSAP, ErroGravacao) as e:
        # sem conferir, não cria (evita documento em dobro se a rede caiu no meio da 1ª tentativa)
        raise ErroGravacao(f"Não consegui conferir no SAP se o documento já existe ({str(e)[:120]}): nada foi criado. Tente de novo.") from None
    return v[0] if v else None


def _linha_da_msg(msg: str, linhas: list[dict]) -> list[int] | None:
    """Linhas do ITEM que o SAP recusou, quando a mensagem diz (código do item, 'line: N', 'linha N'). Um item pode ter
    várias linhas (uma por entrega): todas saem juntas. Senão None."""
    import re as _re
    cods = {str(l.get("ItemCode")) for l in linhas if l.get("ItemCode")}
    citados = [c for c in cods if c and _re.search(r"(?<![A-Za-z0-9])" + _re.escape(c) + r"(?![A-Za-z0-9])", msg)]
    cod = citados[0] if len(citados) == 1 else None
    if cod is None:
        m = _re.search(r"(?:line|linha)\s*:?\s*(\d+)", msg, _re.I)
        if m:
            n = int(m.group(1))
            if 1 <= n <= len(linhas):
                cod = str(linhas[n - 1].get("ItemCode"))
            elif n == 0 and linhas:
                cod = str(linhas[0].get("ItemCode"))
    if cod is None:
        return None
    return [i for i, l in enumerate(linhas) if str(l.get("ItemCode")) == cod]


def criar_documento(s, u, obj: str, corpo: dict, ref: str, por_item: bool = True) -> dict:
    """POST de um documento novo (PC ou PV) pelo Service Layer, com a referência do portal. Devolve
    {ok, numero, doc_entry, recusados: [{indice, item, mensagem}], mensagem, ja_existia}.
    por_item=True (PC): tira do documento a linha que o SAP disse que barrou e tenta de novo com as outras."""
    if obj not in CRIA:
        raise ErroGravacao("Documento inválido.")
    if u.perfil not in CRIA[obj]["perfis"]:
        raise ErroGravacao(f"Seu perfil não cria {CRIA[obj]['nome']} no SAP.")
    ent, campo = CRIA[obj]["ent"], campo_ref(s)
    corpo = json.loads(json.dumps(corpo, default=str))
    linhas = list(corpo.get("DocumentLines") or [])
    if not linhas:
        raise ErroGravacao("Documento sem linhas.")
    if campo.startswith("U_"):
        corpo[campo] = ref
    else:
        corpo[campo] = (f"{corpo.get(campo) or ''} [{ref}]").strip()[:254]
    recusados, sl = [], None
    resumo = f"{ent} {corpo.get('CardCode', '')} ({len(linhas)} linha(s)) ref {ref}"
    st = status_criar(s, obj)
    if not st["ativo"]:
        return dict(ok=False, numero="", doc_entry="", recusados=[], mensagem=st["motivo"], ja_existia=False, desligado=True)
    try:
        sl = _sl(s)
        ex = _ja_existe(sl, ent, campo, ref)
        if ex:
            msg = f"Já existia no SAP o {CRIA[obj]['nome']} nº {ex.get('DocNum')} com a referência {ref} (não foi criado de novo)."
            _registrar(s, u, obj, ex.get("DocNum"), "", "", "criar", "", ref, "criação pelo portal", resumo, True, msg)
            s.commit()
            return dict(ok=True, numero=str(ex.get("DocNum")), doc_entry=str(ex.get("DocEntry")), recusados=[], mensagem=msg, ja_existia=True)
        restantes = list(range(len(linhas)))
        while restantes:
            corpo["DocumentLines"] = [linhas[i] for i in restantes]
            try:
                r = sl._req("POST", ent, corpo) or {}
            except (sap_conector.ErroSAP, ErroGravacao) as e:
                m = str(e)
                idx = _linha_da_msg(m, corpo["DocumentLines"]) if por_item else None
                if idx is not None and len(idx) == len(restantes):          # era o único item do pedido
                    for k in idx:
                        recusados.append(dict(indice=restantes[k], item=linhas[restantes[k]].get("ItemCode"), mensagem=m))
                    _registrar(s, u, obj, "", "", linhas[restantes[idx[0]]].get("ItemCode"), "criar", "", ref, "item recusado pelo SAP", resumo, False, m[:900])
                    s.commit()
                    return dict(ok=False, numero="", doc_entry="", recusados=recusados, mensagem="O SAP recusou: " + m, ja_existia=False)
                if idx is None:
                    if por_item and len({str(linhas[i].get("ItemCode")) for i in restantes}) == 1:
                        recusados += [dict(indice=i, item=linhas[i].get("ItemCode"), mensagem=m) for i in restantes]
                        _registrar(s, u, obj, "", "", linhas[restantes[0]].get("ItemCode"), "criar", "", ref, "criação pelo portal", resumo, False, m)
                        s.commit()
                        return dict(ok=False, numero="", doc_entry="", recusados=recusados, mensagem="O SAP recusou: " + m, ja_existia=False)
                    itens = ", ".join(str(linhas[i].get("ItemCode")) for i in restantes)
                    msg = (f"O SAP recusou o {CRIA[obj]['nome']} e a mensagem não diz qual item barrou — nada foi gravado para "
                           f"{corpo.get('CardCode', '')}. Itens: {itens}. Mensagem do SAP: {m}")
                    _registrar(s, u, obj, "", "", "", "criar", "", ref, "criação pelo portal", resumo, False, msg[:900])
                    s.commit()
                    return dict(ok=False, numero="", doc_entry="", recusados=[dict(indice=i, item=linhas[i].get("ItemCode"), mensagem=m) for i in restantes] if por_item else [],
                                mensagem=msg, ja_existia=False, sem_item=True)
                fora = [restantes[k] for k in idx]
                restantes = [i for i in restantes if i not in fora]
                recusados += [dict(indice=i, item=linhas[i].get("ItemCode"), mensagem=m) for i in fora]
                _registrar(s, u, obj, "", "", linhas[fora[0]].get("ItemCode"), "criar", "", ref, "item recusado pelo SAP", resumo, False, m[:900])
                continue
            num, de = str(r.get("DocNum") or ""), str(r.get("DocEntry") or "")
            msg = f"{CRIA[obj]['nome'].capitalize()} nº {num} criado no SAP ({len({str(linhas[i].get('ItemCode')) for i in restantes})} item(ns), {len(restantes)} linha(s))." + (
                f" {len({r_['item'] for r_ in recusados})} item(ns) recusado(s) pelo SAP." if recusados else "")
            _registrar(s, u, obj, num, "", "", "criar", "", ref, "criação pelo portal", resumo, True, msg)
            s.commit()
            return dict(ok=True, numero=num, doc_entry=de, recusados=recusados, mensagem=msg, ja_existia=False, gravadas=restantes)
        msg = "O SAP recusou todos os itens."
        s.commit()
        return dict(ok=False, numero="", doc_entry="", recusados=recusados, mensagem=msg, ja_existia=False)
    except (ErroGravacao, sap_conector.ErroSAP, ValueError) as e:
        m = str(e)
        _registrar(s, u, obj, "", "", "", "criar", "", ref, "criação pelo portal", resumo, False, m[:900])
        s.commit()
        return dict(ok=False, numero="", doc_entry="", recusados=[], mensagem=m, ja_existia=False)
    finally:
        if sl:
            sl.logout()


def historico(s, obj: str | None = None, numero: str | None = None, n=300) -> list[dict]:
    from sqlalchemy import select
    q = select(db.GravacaoSAP).order_by(db.GravacaoSAP.id.desc()).limit(n)
    if obj:
        q = q.where(db.GravacaoSAP.objeto == obj)
    if numero:
        q = q.where(db.GravacaoSAP.numero == str(numero))
    us = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    return [dict(quando=g.quando.isoformat(timespec="minutes"), usuario=us.get(g.usuario_id, ""), objeto=g.objeto, numero=g.numero, linha=g.linha,
                 item=g.item, campo=g.campo, antes=g.antes, depois=g.depois, motivo=g.motivo, observacao=g.observacao, ok=g.ok, mensagem=g.mensagem)
            for g in s.scalars(q)]


# ------------------------------------------------------------------ RFA (WEB44): corrigir linha existente pelo Service Layer
def status_rfa(s) -> dict:
    """Corrigir linha do RFA no SAP exige a gravação ligada E a chave própria (Conexão SAP → Corrigir RFA no SAP)."""
    st = status(s)
    if not st["ativo"]:
        return dict(ativo=False, motivo="A gravação no SAP está desligada: a correção fica registrada no portal para alguém fazer no SAP "
                                        "(Conexão SAP e E-mail → Permitir gravar no SAP e Corrigir RFA no SAP).")
    if not sap_conector.config(s).get("rfa_gravar_ativo"):
        return dict(ativo=False, motivo="A correção do RFA no SAP está desligada (Conexão SAP e E-mail → Corrigir RFA no SAP): a correção fica "
                                        "registrada no portal para alguém fazer no SAP.")
    return dict(ativo=True, motivo="")


def gravar_rfa(s, tabela: str, code: str, linha: str, campos: dict) -> dict:
    """PATCH na linha do UDO do RFA (Lipson: ASPS_PLS, chave = item; cliente: ASPS_PLC, chave = Code do RFA). Só altera a linha
    LineId informada (as outras ficam). Relê a linha e confere. A TI confirma o nome do UDO/coleção (Conexão SAP → RFA)."""
    c = sap_conector.config(s)
    udo = c.get("rfa_udo_lipson") if tabela.upper().startswith("LIP") else c.get("rfa_udo_cliente")
    if not udo or not str(linha).strip().isdigit():
        raise ErroGravacao("Linha do RFA sem identificação (LineId) na carga: atualize a carga (consulta v11).")
    sl = _sl(s)
    try:
        cam = f"{udo}('{code}')"
        col = f"{udo}_LINCollection"
        sl._req("PATCH", cam, {col: [dict(LineId=int(linha), **campos)]})
        d = sl._req("GET", cam)
        lin = next((x for x in d.get(col) or [] if str(x.get("LineId")) == str(linha)), None)
        if lin is None:
            raise ErroGravacao("O SAP não devolveu a linha depois de gravar: confira no SAP.")
        dif = {k: (v, lin.get(k)) for k, v in campos.items() if str(lin.get(k)) != str(v) and not
               (isinstance(v, (int, float)) and isinstance(lin.get(k), (int, float)) and abs(float(v) - float(lin.get(k))) < 1e-9)}
        if dif:
            raise ErroGravacao("O SAP aceitou mas não ficou igual: " + ", ".join(f"{k} = {b} (pedido {a})" for k, (a, b) in dif.items()))
        return dict(ok=True, mensagem="Gravado no SAP e conferido.")
    finally:
        try:
            sl.logout()
        except Exception:                            # noqa: BLE001
            pass
