"""Carga SAP — todos os clientes juntos (motor v2, etapa 1).

Lê o Excel com as abas das consultas `CONSULTAS_SAP_PORTAL_v2.sql` (PEDIDOS, OP_POSICOES, OP_COMPONENTES,
ESTRUTURA, COMPRAS, ITENS, LEAD_TIME, DEPOSITOS, ESTOQUE, EMPENHO, ITEM_DEPOSITO) e monta a mesma entrada
que o motor validado já usa (linhas "GERAL" + "PDV" + lead time), só que:

* com TODOS os clientes numa carga só (cálculo global);
* com uma conta por insumo + dono do estoque (código exibido como ``ITEM@DEPÓSITO``);
* com a necessidade já líquida dos semiacabados (GL, EI, PI): o estoque do semiacabado e as OPs avulsas
  que ficam prontas a tempo abatem primeiro, e só o resto explode para as matérias-primas (MRP em níveis);
* demanda = saldo a baixar de TODAS as OPs abertas + saldo sem OP das linhas de pedido.

Regras: docs/MOTOR_V2_SAP.md. Cada linha de pedido (e cada OP avulsa) vira um "PA" do painel.
"""
from __future__ import annotations

import datetime as dt
import io
import re
import unicodedata
from collections import defaultdict

import openpyxl

LIPSON = "00000073"
# Depósitos que contam como estoque de INSUMO (Guilherme, 04/12/2026: "só aqueles do motor de MRP" — SP_SPS_MRP_MOTOR_CARTEIRA):
# recebimento -01/-31, armazém -03/-33, separação -04/-34, produção -05/-35. Ficam fora: -08 Insp Produção, -37 Sobra Ind,
# -02/-32 reprovado, -06/-38 rejeito, -07/-40 teste, -36 material utilizado, -39 falta, -41 insp, -09/-42 expedição, etc.
SUFIXOS_DISPONIVEIS = {"01", "31", "03", "33", "04", "34", "05", "35"}
ABAS_OBRIGATORIAS = ("pedidos", "opposicoes", "opcomponentes", "estrutura", "compras", "itens", "depositos", "estoque")


def _n(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


def eh_carga_sap(wb) -> bool:
    nomes = {_n(ws.title) for ws in wb.worksheets}
    return "pedidos" in nomes and "opcomponentes" in nomes


class _WsMemoria:
    def __init__(self, title: str, dados: list[dict], colunas: list[str] | None = None):
        self.title = title
        self.dados = dados or []
        self.colunas = list(colunas or (list(self.dados[0].keys()) if self.dados else []))


class _WbMemoria:
    def __init__(self, dados: dict, colunas: dict | None = None):
        cols = colunas or {}
        self.worksheets = [_WsMemoria(aba, linhas, cols.get(aba)) for aba, linhas in (dados or {}).items()]


def _abrir_wb(conteudo):
    if isinstance(conteudo, dict) and "_dados_memoria" in conteudo:
        return _WbMemoria(conteudo["_dados_memoria"], conteudo.get("_colunas"))
    return openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)


# --------------------------------------------------------------------------- leitura
def _tabela(wb, nome_norm, obrig=True):
    for ws in wb.worksheets:
        if _n(ws.title) == nome_norm:
            if isinstance(ws, _WsMemoria):
                if not ws.dados:
                    return []
                mapa = {k: _n(k) for k in (ws.colunas or list(ws.dados[0].keys())) if _n(k)}
                out = []
                for r in ws.dados:
                    if not r or all(v in (None, "") for v in r.values()):
                        continue
                    out.append({nk: r.get(k) for k, nk in mapa.items()})
                return out
            linhas = list(ws.iter_rows(values_only=True))
            if not linhas:
                return []
            hdr = [_n(h) for h in linhas[0]]
            out = []
            for r in linhas[1:]:
                if r is None or all(v in (None, "") for v in r):
                    continue
                out.append({h: v for h, v in zip(hdr, r) if h})
            return out
    if obrig:
        raise ValueError(f"Falta a aba {nome_norm.upper()}")
    return []


def _get(reg, *nomes, padrao=None):
    for n in nomes:
        v = reg.get(_n(n))
        if v not in (None, ""):
            return v
    return padrao


def _txt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _num(v) -> float:
    if v in (None, ""):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    return float(s)


def _data(v):
    if v in (None, ""):
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, (int, float)):
        return dt.date(1899, 12, 30) + dt.timedelta(days=int(v))
    s = str(v).strip()[:10]
    for f in ("%d/%m/%Y", "%Y-%m-%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


# --------------------------------------------------------------------------- depósitos
_TROCA = {"01": "03", "31": "33", "04": "03", "34": "33", "05": "03", "35": "33", "08": "03", "37": "33"}


def norm_dep(w: str) -> str:
    """Mesma regra das consultas validadas: sufixos de recebimento/separação/produção -> estoque; empresa A -> B."""
    w = (w or "").strip().upper()
    if "-" in w:
        pre, suf = w.rsplit("-", 1)
        w = f"{pre}-{_TROCA.get(suf, suf)}"
    if w.startswith("LA"):
        w = "LB" + w[2:]
    elif w.startswith("A"):
        w = "B" + w[1:]
    return w


def _sufixo(w: str) -> str:
    return (w or "").rsplit("-", 1)[-1] if "-" in (w or "") else ""


# --------------------------------------------------------------------------- conversão
def converter(conteudo: bytes, hoje: dt.date | None = None, lt_producao: int = 32, rastro: str | None = None, extra_pedidos: list | None = None) -> dict:
    """rastro = "ITEM@DEPÓSITO": guarda passo a passo como a conta foi montada (balanço para conferir no SAP).
    extra_pedidos = linhas de pedido de venda HIPOTÉTICAS (simulação de pedidos novos — "Posso atender?"): entram como se
    estivessem na aba PEDIDOS, sem OP, e são explodidas pela estrutura vigente do PA, como qualquer linha sem OP.
    Cada uma: {pa, quantidade, entrega (date), cod_cli, pedido, po?, filial? ('A'/'B' — fábrica da Lipson), descricao?}."""
    hoje = hoje or dt.date.today()
    r_item = (rastro or "").split("@")[0]
    R = dict(estoque=[], compras=[], empenho=[], demanda=[], semi=[], perda=0.0)
    wb = _abrir_wb(conteudo)
    avisos: list[str] = []
    T = {k: _tabela(wb, k) for k in ABAS_OBRIGATORIAS}
    T["leadtime"] = _tabela(wb, "leadtime", obrig=False)
    T["empenho"] = _tabela(wb, "empenho", obrig=False)
    T["itemdeposito"] = _tabela(wb, "itemdeposito", obrig=False)
    if not any(_n(ws.title) == "itemdeposito" for ws in wb.worksheets):     # WEB44: sem o vínculo item × depósito não dá para separar Lipson × cliente
        raise ValueError("Falta a aba ITEM_DEPOSITO (vínculo item × depósito). Sem ela o portal não sabe o que é estoque da Lipson e o que é "
                         "do cliente. Rode a consulta completa do SAP de novo.")

    # ---- parâmetros (aba PARAMETROS, mantida pela Lipson; tudo opcional)
    par = {}
    for r in _tabela(wb, "parametros", obrig=False):
        k = _n(_get(r, "Parametro", "Parâmetro"))
        if k:
            par[k] = _get(r, "Valor")
    if par.get("prazopadraodias") not in (None, ""):
        lt_producao = int(_num(par["prazopadraodias"]))
    sufixos = set(SUFIXOS_DISPONIVEIS)
    if par.get("sufixosdisponiveis") not in (None, ""):
        sufixos = {x.strip().lstrip("-").zfill(2) for x in str(par["sufixosdisponiveis"]).replace(";", ",").split(",") if x.strip()}
    if _txt(par.get("recebimentoconta")).upper().startswith("N"):
        sufixos -= {"01", "31"}
    lt_padrao = _num(par.get("leadtimepadraodias")) or 30.0
    sufixos_exped = {x.strip().lstrip("-").zfill(2) for x in str(par.get("sufixosexpedicao") or "09,42").replace(";", ",").split(",") if x.strip()}
    # PA já produzido, ainda na inspeção de produção (-08 full / -41 ind): conta como produzido ligado ao pedido
    sufixos_pa_insp = {x.strip().lstrip("-").zfill(2) for x in str(par.get("sufixospainspecao") or "08,41").replace(";", ",").split(",") if x.strip()}
    # depósito de terceiro (BF..., Santos Brasil, TQUIN, DSL): o motor de MRP não conta — só se o parâmetro mandar
    conta_terceiro = _txt(par.get("depositoterceiroconta")).upper().startswith("S")
    status_fora = {_n(x) for x in str(par.get("statuslotefora") or "BLOQUEADO").replace(";", ",").split(",") if x.strip()}
    milheiro = {_n(x) for x in str(par.get("unidadesmilheiro") or "MI,MH,ML,MIL").replace(";", ",").split(",") if x.strip()}
    dias_vencer = int(_num(par.get("diasalertavencimento") or 30))
    # validade das linhas de lead time (RFA): VAZIO_OU_FUTURO (regra herdada da v1) | VIGENTE (ValidFrom até hoje) | TODAS
    regra_lt = _n(par.get("leadtimevalidade") or "VAZIO_OU_FUTURO")
    if regra_lt not in ("vaziooufuturo", "vigente", "todas"):
        avisos.append(f"PARAMETROS: LEAD_TIME_VALIDADE '{par.get('leadtimevalidade')}' não reconhecido — usado VAZIO_OU_FUTURO.")
        regra_lt = "vaziooufuturo"
    # status da posição da OP no BEAS -> texto (os códigos ainda não confirmados entram por aqui, sem programação)
    STATUS_OP = {"C": "Produção", "S": "Separação", "P": "Pesagem", "": "Pendente"}
    for par_ in str(par.get("statusop") or "").replace(";", ",").split(","):
        if "=" in par_:
            k, v = par_.split("=", 1)
            STATUS_OP[k.strip().upper()] = v.strip()
    prazo_cli = {}
    for r in _tabela(wb, "prazocliente", obrig=False):
        c = _txt(_get(r, "CodCliente"))
        if c and _get(r, "PrazoDias") not in (None, ""):
            prazo_cli[c] = int(_num(_get(r, "PrazoDias")))
    ignorar_tab = {}
    for r in _tabela(wb, "ignorar", obrig=False):
        c = _txt(_get(r, "Codigonaocontrolado", "ItemCode", "Codigo"))
        if c:
            ignorar_tab[c] = _txt(_get(r, "Descricao", padrao=""))
    cod_cli_tab = {}
    for r in _tabela(wb, "codigocliente", obrig=False):
        cod_cli_tab[(_txt(_get(r, "ItemCode")), _txt(_get(r, "CodCliente")))] = _txt(_get(r, "CodigoNoCliente"))

    # ---- cadastros
    itens = {}
    for r in T["itens"]:
        cod = _txt(_get(r, "ItemCode"))
        itens[cod] = dict(nome=_txt(_get(r, "ItemName", padrao=cod)), tipo=_txt(_get(r, "TipoCompra", padrao="B")),
                          nao_emp=_txt(_get(r, "NaoEmpenhar")).upper() == "S",
                          dispo=_txt(_get(r, "DisposicaoBeas")).upper(),
                          um=_txt(_get(r, "UMEstoque", "UMConsumo", padrao="")),
                          tipo_produto=_txt(_get(r, "TipoProduto", padrao="")).upper(),
                          estoque_minimo=_num(_get(r, "EstoqueMinimo", padrao=0)),
                          # WEB52: código do PA no cliente (OITM.U_SPS_Referencia) e campos da família (Descrição A–F, Livre,
                          # SubGrupo e Grupo de itens do cadastro do item)
                          ref=_txt(_get(r, "RefCliente", padrao="")),
                          fam=dict(a=_txt(_get(r, "DescA", padrao="")), b=_txt(_get(r, "DescB", padrao="")), c=_txt(_get(r, "DescC", padrao="")),
                                   d=_txt(_get(r, "DescD", padrao="")), e=_txt(_get(r, "DescE", padrao="")), f=_txt(_get(r, "DescF", padrao="")),
                                   livre=_txt(_get(r, "DescLivre", padrao="")), subgrupo=_txt(_get(r, "SubGrupo", padrao="")),
                                   subgrupo_nome=_txt(_get(r, "SubGrupoNome", padrao="")), grupo=_txt(_get(r, "GrupoItem", padrao=""))))
    for c in itens:              # item com unidade de estoque em milheiro: o portal calcula em unidades (× 1.000)
        if _n(itens[c]["um"]) in milheiro:
            itens[c]["mil"] = True
            itens[c]["um"] = f"UN (SAP em {itens[c]['um']})"

    def fator_mil(item):
        return 1000.0 if itens.get(item, {}).get("mil") else 1.0
    n_mil = sum(1 for c in itens if itens[c].get("mil"))
    dep_info = {}
    for r in T["depositos"]:
        w = _txt(_get(r, "Deposito")).upper()
        dep_info[w] = dict(parceiro=_txt(_get(r, "CodParceiro")), grupo=_txt(_get(r, "GrupoEconomico", padrao=LIPSON)) or LIPSON,
                           nome_grupo=_txt(_get(r, "NomeGrupo")), nome=_txt(_get(r, "NomeDeposito", "Nome Depósito", "WhsName")))
    bf_para = {}
    for w, d in dep_info.items():
        if w.startswith("BF") and d["parceiro"] and "-" in w:
            fam = "35" if _sufixo(w).startswith("3") else "05"
            alvo = sorted(x for x, dx in dep_info.items() if dx["parceiro"] == d["parceiro"] and x.startswith("B")
                          and "F" not in x and _sufixo(x) == fam)
            if alvo:
                bf_para[w] = alvo[0]
            else:
                avisos.append(f"Depósito {w}: não achei o depósito B-{fam} do mesmo parceiro ({d['parceiro']}) — fica como conta própria.")

    def nd(w):                    # normalização completa: BF -> B do parceiro; depois a cadeia de REPLACE
        w = (w or "").strip().upper()
        return norm_dep(bf_para.get(w, w))
    nome_grupo = {d["grupo"]: d["nome_grupo"] for d in dep_info.values() if d["nome_grupo"]}
    nome_grupo.setdefault(LIPSON, "LIPSON")
    dono_norm = {}                              # depósito normalizado -> (grupo, nome)
    parceiro_norm = {}
    for w, d in sorted(dep_info.items()):
        nw = nd(w)
        dono_norm.setdefault(nw, (d["grupo"], d["nome_grupo"] or ("LIPSON" if d["grupo"] == LIPSON else d["grupo"])))
        if d["parceiro"]:
            parceiro_norm.setdefault(nw, d["parceiro"])

    def dono(nw):
        g, nome = dono_norm.get(nw, (LIPSON if nw.startswith("L") else "?", "LIPSON" if nw.startswith("L") else nw))
        return g, ("LIPSON" if g == LIPSON else nome)

    item_dep = {}
    for r in T["itemdeposito"]:
        item_dep[(_txt(_get(r, "ItemCode")), _txt(_get(r, "Deposito")).upper())] = _txt(_get(r, "Bloqueado", padrao="N")).upper() != "Y"
    usa_item_dep = bool(item_dep)

    def deposito_componente(item, dep_raiz, fi):
        """fn_SPS_BEAS_RetornaWH_item (versão por cliente): -05 FULLSERVICE / -35 INDUSTRIALIZACAO no prefixo do
        depósito de partida; se o item não está cadastrado/liberado lá, cai para LA-/LB- (Lipson)."""
        pre = (dep_raiz or "LB-05").split("-")[0]
        suf = "35" if (fi or "").upper() == "INDUSTRIALIZACAO" else "05"
        alvo = f"{pre}-{suf}"
        if not usa_item_dep or item_dep.get((item, alvo)):
            return alvo
        pre2 = "LA" if pre.startswith("A") else "LB"
        alvo = f"{pre2}-{suf}"
        if not item_dep.get((item, alvo)) and suf == "35":
            alvo = f"{pre2}-05"
        return alvo

    estrutura = defaultdict(list)
    for r in T["estrutura"]:
        pai = _txt(_get(r, "Pai"))
        comp = _txt(_get(r, "Componente"))
        q = _get(r, "QtdPorUnidadePai")
        if q in (None, ""):
            q = _num(_get(r, "QtdEntrada")) * (1 + _num(_get(r, "PerdaPct")) / 100) / (_num(_get(r, "FatorEntrada")) or 1) / (_num(_get(r, "LoteReceita")) or 1)
        if _n(_get(r, "UMEntrada")) in milheiro:
            q = _num(q) * 1000.0
        estrutura[pai].append(dict(comp=comp, q=_num(q), udf2=_txt(_get(r, "UDF2")),
                                   tipo=_txt(_get(r, "TipoCompraEfetivo", "TipoCompraCadastro", padrao=itens.get(comp, {}).get("tipo", "B"))),
                                   nao_emp=_txt(_get(r, "NaoEmpenhar")).upper() == "S"))

    def e_semi(item):        # fabricado com estrutura própria (GL, EI, PI fabricado); PI com disposição B = comprado
        it = itens.get(item, {})
        if item.startswith("PI") and it.get("dispo") == "B":
            return False
        return it.get("tipo", "B") == "M" and item in estrutura and not item.startswith("PA")

    def ignorado(item):
        return itens.get(item, {}).get("nao_emp", False)

    # ---- estoque disponível (por depósito normalizado), lotes vencidos fora; estoque de PA ligado a pedido
    estoque = defaultdict(float)
    estoque_gl = defaultdict(float)                       # GL: pool de todos os depósitos Lipson
    estoque_pa = []                                       # (PA, PO/pedido, OP, qtd)
    fora = defaultdict(float)
    lotes_val = defaultdict(list)                         # conta -> [(validade, qtd, lote, depósito, entrada)] para lotes que vencem no futuro
    lotes_gl = []                                         # granel que vence em breve (pool Lipson)
    estoque_lotes = []                                    # 04/12/2026: TODO o estoque de insumos por lote (Lipson e clientes)
    _sit_lote = {"depósito não disponível": "FORA DA CONTA", "depósito de terceiro": "FORA DA CONTA",
                 "lote bloqueado pela qualidade": "BLOQUEADO", "lote vencido": "VENCIDO"}
    for r in T["estoque"]:
        item = _txt(_get(r, "ItemCode", "Item"))
        w = _txt(_get(r, "Deposito", "CodigoDeposito", "Codigo Depósito")).upper()
        q = _num(_get(r, "Quantidade")) * fator_mil(item)
        val = _data(_get(r, "Validade"))
        if not item or q <= 0:
            continue
        motivo = ""
        # 04/12/2026: EXPEDIÇÃO = PA apontado e liberado, aguarda faturar — -09 (full service) e -42 (industrialização)
        exped = item.startswith("PA") and _sufixo(w) in sufixos_exped
        if exped or (item.startswith("PA") and _sufixo(w) in sufixos_pa_insp):
            pass                                  # PA pronto (expedição) ou na inspeção: conta como produzido, ligado ao pedido
        elif _sufixo(w) not in sufixos:
            motivo = "depósito não disponível"
        elif w.startswith("BF") and not conta_terceiro:
            motivo = "depósito de terceiro"
        elif _n(_get(r, "StatusLote", "Status Lote")) in status_fora:
            motivo = "lote bloqueado pela qualidade"
        elif val is not None and val < hoje:
            motivo = "lote vencido"
        if rastro and item == r_item:
            R["estoque"].append(dict(deposito=w, conta=f"{item}@{nd(w)}", lote=_txt(_get(r, "Lote")), validade=val,
                                     status=_txt(_get(r, "StatusLote", "Status Lote")), quantidade=q, conta_no_portal=not motivo, motivo=motivo,
                                     sap_quantidade=_num(_get(r, "Quantidade"))))
        if not item.startswith("PA"):
            _ent = _data(_get(r, "DataEntrada", "Data Entrada", "Data de Entrada", "Data Admissao", "Data Admissão"))
            estoque_lotes.append(dict(item=item, conta=f"{item}@{nd(w)}", dono=dono(nd(w))[1], lote=_txt(_get(r, "Lote")),
                                      # WEB48: onde está (nome do depósito e posição; o código fica só na Validação)
                                      deposito=w, deposito_nome=_txt(_get(r, "NomeDeposito", "Nome Depósito")) or (dep_info.get(w) or {}).get("nome") or "",
                                      posicao=_txt(_get(r, "Posicao", "Posição", "BinCode")),
                                      validade=val.isoformat() if val else None, entrada=_ent.isoformat() if _ent else None,
                                      status=_txt(_get(r, "StatusLote", "Status Lote")), qtd=q, situacao=_sit_lote.get(motivo, "DISPONÍVEL")))
        if motivo:
            fora[motivo] += 1
            continue
        if val is not None and not item.startswith(("PA", "GL")):
            lotes_val[(item, nd(w))].append((val, q, _txt(_get(r, "Lote")), w,
                                             _data(_get(r, "DataEntrada", "Data Entrada", "Data de Entrada", "Data Admissao", "Data Admissão"))))
        if val is not None and item.startswith("GL") and val <= hoje + dt.timedelta(days=dias_vencer):
            lotes_gl.append(dict(item=item, lote=_txt(_get(r, "Lote")), deposito=w, validade=val, qtd=q))
        if item.startswith("PA"):
            estoque_pa.append(dict(pa=item, po=_txt(_get(r, "PO")), op=_txt(_get(r, "OrdemdeFabricacao", "Ordem de Fabricação")), qtd=q,
                                   expedicao=exped))
            continue
        if item.startswith("GL") and dono(nd(w))[0] == LIPSON:
            estoque_gl[item] += q
        else:
            estoque[(item, nd(w))] += q
    if fora:
        avisos.append("Estoque fora da conta: " + ", ".join(f"{v:g} lote(s) em {k}" for k, v in fora.items()) + ".")

    # ---- compras (crédito por conta, na data da linha)
    compras = defaultdict(list)
    precos_pc = {}
    docentry_pc = {}                       # (nº do PC, linha) -> DocEntry (gravação no SAP pela chave interna, não pelo nº)
    vistos_pc = set()
    origem_pc = {}
    for r in T["compras"]:
        item = _txt(_get(r, "ItemCode"))
        ch_pc = (_txt(_get(r, "PedCompra")), _txt(_get(r, "Linha")), item, _txt(_get(r, "Deposito")), str(_get(r, "DataEntrega")))
        if ch_pc[0] and ch_pc[1] and ch_pc in vistos_pc:
            avisos.append(f"Linha de pedido de compra repetida ignorada: {ch_pc[0]}/{ch_pc[1]} ({item}).")
            continue
        vistos_pc.add(ch_pc)
        if _txt(_get(r, "DocEntryPC", "DocEntry", padrao="")):
            docentry_pc[(ch_pc[0], ch_pc[1])] = _txt(_get(r, "DocEntryPC", "DocEntry"))
        if _txt(_get(r, "OrigemPC", padrao="")):             # WEB50: MRP SPS (portal da SPS) × SAP (lançado direto no SAP)
            origem_pc[ch_pc[0]] = _txt(_get(r, "OrigemPC"))
        q = _num(_get(r, "QtdAbertaUMEstoque", "QtdAbertaUMCompra")) * fator_mil(item)
        d = _data(_get(r, "DataEntrega"))
        if rastro and item == r_item:
            R["compras"].append(dict(pedido=_txt(_get(r, "PedCompra")), linha=_txt(_get(r, "Linha")), fornecedor=_txt(_get(r, "Fornecedor")),
                                     deposito=_txt(_get(r, "Deposito")), conta=f"{item}@{nd(_txt(_get(r, 'Deposito')))}", data=d, quantidade=q,
                                     conta_no_portal=bool(q > 0 and d is not None), motivo="" if (q > 0 and d) else "sem saldo ou sem data"))
        if not item or q <= 0 or d is None:
            continue
        compras[(item, nd(_txt(_get(r, "Deposito"))))].append(
            (q, _txt(_get(r, "PedCompra")), _txt(_get(r, "Linha")), d, _txt(_get(r, "Fornecedor"))))
        pr = _num(_get(r, "PrecoUnitario", padrao=0))
        if pr:
            qc = _num(_get(r, "QtdAbertaUMCompra", padrao=0)) or q
            precos_pc[(item, nd(_txt(_get(r, "Deposito"))), _txt(_get(r, "PedCompra")), _txt(_get(r, "Linha")))] = pr * qc / q if q else pr

    # ---- lead time de compra (cliente pelo dono da conta; Lipson pela tabela Lipson). Validade vazia ou futura.
    lt_tab = defaultdict(list)
    for r in T["leadtime"]:
        vf = _data(_get(r, "ValidFrom"))
        if regra_lt.startswith("vazio") and vf is not None and vf <= hoje:
            continue
        if regra_lt == "vigente" and vf is not None and vf > hoje:
            continue
        lt_tab[(_txt(_get(r, "GrupoEconomico")) or LIPSON, _txt(_get(r, "ItemCode")))].append(lead_time_rfa(r))

    # ---- OPs
    posicoes = {}
    for r in T["opposicoes"]:
        if _txt(_get(r, "UDF2Posicao")).upper() == "A":
            continue
        op, pos = _txt(_get(r, "OP")), int(_num(_get(r, "Posicao")))
        posicoes[(op, pos)] = dict(op=op, pos=pos, item_op=_txt(_get(r, "ItemDaOP")), link=_txt(_get(r, "LinkPedido")),
                                   item=_txt(_get(r, "ItemDaPosicao")), plan=_num(_get(r, "QtdPlanejada")),
                                   prod=_num(_get(r, "QtdProduzida")), data=_data(_get(r, "DataEntregaOP")),
                                   dep=_txt(_get(r, "Deposito")).upper(), status=_txt(_get(r, "StatusPosicao")).upper())
    ops = defaultdict(dict)
    for (op, pos), p in posicoes.items():
        ops[op][pos] = p
    # WEB50: o saldo a produzir do Beas (MENGE − GEL_MENGE) tem de bater com planejado − produzido — senão a OP está estranha
    dif_saldo = []
    for r in T["opposicoes"]:
        sap_ = _get(r, "SaldoAProduzir")
        if sap_ in (None, "") or _txt(_get(r, "UDF2Posicao")).upper() == "A":
            continue
        pl_, pr_ = _num(_get(r, "QtdPlanejada")), _num(_get(r, "QtdProduzida"))
        if abs(_num(sap_) - (pl_ - pr_)) > 0.5:
            dif_saldo.append(f"OP {_txt(_get(r, 'OP'))}/{int(_num(_get(r, 'Posicao')))}")
    if dif_saldo:
        avisos.append(f"{len(dif_saldo)} posição(ões) de OP com saldo a produzir do Beas diferente de planejado − produzido "
                      f"(ex.: {', '.join(dif_saldo[:5])}): o portal usou planejado − produzido. Confira a OP no Beas.")
    # datas da OP no Beas (cabeçalho: ANFZEIT/ENDZEIT/APSSTATUS) — colunas opcionais do BLOCO 2 (v5)
    ops_beas = {}
    for r in T["opposicoes"]:
        op = _txt(_get(r, "OP"))
        if not op:
            continue
        x = ops_beas.setdefault(op, dict(op=op, item=_txt(_get(r, "ItemDaOP")), inicio=None, fim=None, aps=False, bloqueada=False,
                                         plan=0.0, prod=0.0, entrega=None, link=_txt(_get(r, "LinkPedido"))))
        di, df = _data(_get(r, "InicioBeas")), _data(_get(r, "FimBeas"))
        if di:
            x["inicio"] = min(x["inicio"] or di.isoformat(), di.isoformat())
        if df:
            x["fim"] = max(x["fim"] or df.isoformat(), df.isoformat())
        x["aps"] = x["aps"] or _txt(_get(r, "ApsStatus")).upper() in ("1", "J", "Y", "TRUE")
        x["bloqueada"] = x["bloqueada"] or _txt(_get(r, "Bloqueada")).upper() in ("J", "Y", "1", "TRUE")
        if int(_num(_get(r, "Posicao"))) == 10 or not x["plan"]:
            x["plan"], x["prod"] = _num(_get(r, "QtdPlanejada")), _num(_get(r, "QtdProduzida"))
            d = _data(_get(r, "DataEntregaOP"))
            x["entrega"] = d.isoformat() if d else x["entrega"]
    componentes = defaultdict(list)
    um_dif = set()                          # componente com UM de consumo (Beas) em milheiro e UM de estoque não (ou o contrário)
    for r in T["opcomponentes"]:
        if _txt(_get(r, "UDF2Posicao")).upper() == "A":
            continue
        op, pos = _txt(_get(r, "OP")), int(_num(_get(r, "Posicao")))
        saldo = _get(r, "SaldoABaixar")
        saldo = _num(saldo) if saldo not in (None, "") else max(0.0, _num(_get(r, "QtdTotal")) - _num(_get(r, "BaixadoSaida")))
        comp = _txt(_get(r, "Componente"))
        # a quantidade vem em UNIDADE DE ESTOQUE (TOTALQUANTITY_WHUNIT / IGE1): o milheiro segue a UM de estoque do item.
        # A UM de consumo do Beas só vale quando o item não está no cadastro (revisão SAP/Beas, 03/12/2026).
        um_l = _get(r, "UMConsumo", "UM")
        if comp in itens:
            f = fator_mil(comp)
            if um_l not in (None, "") and (_n(um_l) in milheiro) != bool(itens[comp].get("mil")):
                um_dif.add(comp)
        else:
            f = (1000.0 if _n(um_l) in milheiro else 1.0) if um_l not in (None, "") else 1.0
        componentes[op].append(dict(pos=pos, comp=comp, dep=_txt(_get(r, "Deposito")).upper(), saldo=max(0.0, saldo) * f))
    if um_dif:
        avisos.append(f"{len(um_dif)} componente(s) de OP com unidade de consumo do Beas diferente da unidade de estoque no milheiro "
                      f"(ex.: {', '.join(sorted(um_dif)[:5])}): o portal usou a unidade de estoque (a quantidade da OP vem nela). Confira no Balanço do insumo.")

    # ---- pedidos de venda (linhas)
    pedidos = []
    vistos_ped = set()
    for r in T["pedidos"]:
        pa = _txt(_get(r, "PA"))
        d = _data(_get(r, "DataEntregaLinha", "DataEntregaCabecalho"))
        if not pa or _num(_get(r, "QtdAberta", "Quantidade")) <= 0:
            continue
        ch_ = (_txt(_get(r, "PedLipson")), _txt(_get(r, "Linha")))
        if ch_[0] and ch_ in vistos_ped:
            avisos.append(f"Linha de pedido repetida ignorada: {ch_[0]}/{ch_[1]}.")
            continue
        vistos_ped.add(ch_)
        pedidos.append(dict(pa=pa, desc=_txt(_get(r, "Descricao", padrao=itens.get(pa, {}).get("nome", pa))),
                            aberta=_num(_get(r, "QtdAberta", "Quantidade")), data=d,
                            ped_cli=_txt(_get(r, "PedCliente")), po=_txt(_get(r, "POCliente")),
                            ped_lip=_txt(_get(r, "PedLipson")), linha=_txt(_get(r, "Linha")), doc_entry=_txt(_get(r, "DocEntry", padrao="")),
                            cliente=nome_grupo.get(_txt(_get(r, "GrupoEconomico"))) or _txt(_get(r, "NomeCliente")),
                            cod_cli=_txt(_get(r, "CodCliente")),
                            grupo=_txt(_get(r, "GrupoEconomico")), link=_txt(_get(r, "LinkOP")),
                            dep=_txt(_get(r, "Deposito")).upper(),
                            valor=_num(_get(r, "TotalComIPI", "TotalComST", padrao=0)),
                            qtd_total=_num(_get(r, "Quantidade", "QtdAberta")),
                            preco_pv=_get(r, "Preco", padrao=None),
                            data_pedido=_data(_get(r, "DataPedido", padrao=None))))
    cod_grupo = {}
    uf_cli = {}
    for r in _tabela(wb, "clientes", obrig=False):
        cod_grupo[_txt(_get(r, "CardCode", "CodCliente"))] = (_txt(_get(r, "GrupoEconomico")), _txt(_get(r, "NomeCliente")))
        uf_cli[_txt(_get(r, "CardCode", "CodCliente"))] = _txt(_get(r, "UF", "UFEntrega", padrao="")).upper()[:2]
    pv_sem_preco = estimar_valor_pv_simbolico(pedidos, _tabela(wb, "faturados", obrig=False), uf_cli)
    if pv_sem_preco["estimados"] or pv_sem_preco["sem_nota"]:
        ex_ = ", ".join(pv_sem_preco["exemplos"][:6])
        avisos.append(f"Pedido de venda com preço de R$ 1 ou menos: {pv_sem_preco['estimados'] + pv_sem_preco['sem_nota']} linha(s) "
                      f"(ex.: {ex_}). O preço do pedido tem de ser o da última nota — corrija no SAP. Enquanto isso o portal estimou o valor "
                      f"de {pv_sem_preco['estimados']} linha(s) pelo último preço da nota (sem IPI); {pv_sem_preco['sem_nota']} sem nota ficaram sem valor.")
    for i_, x in enumerate(extra_pedidos or [], start=1):
        g_, nome_ = cod_grupo.get(x["cod_cli"], ("", x["cod_cli"]))
        pedidos.append(dict(pa=x["pa"], desc=x.get("descricao") or itens.get(x["pa"], {}).get("nome", x["pa"]), aberta=float(x["quantidade"]), data=x["entrega"],
                            ped_cli=x.get("pedido") or f"NOVO-{i_}", po=x.get("po") or "", ped_lip=f"SIM{i_:03d}", linha=str(i_),
                            cliente=nome_grupo.get(g_) or nome_, cod_cli=x["cod_cli"], grupo=g_, link="", dep="", valor=float(x.get("valor") or 0),
                            qtd_total=float(x["quantidade"]), data_pedido=hoje, simulado=True, filial=(x.get("filial") or "").upper()[:1]))
    pedidos.sort(key=lambda p: (p["data"] or dt.date.max, p["ped_lip"], p["linha"]))

    # depósito de partida da explosão = menor depósito do cliente do pedido (regra validada "por CNPJ")
    deps_cliente = defaultdict(list)
    for w, d in dep_info.items():
        if d["parceiro"]:
            deps_cliente[d["parceiro"]].append(w)

    def dep_raiz_cliente(cod_cli, filial=""):
        lst = sorted(deps_cliente.get(cod_cli, []))
        if filial:                     # pedido simulado: a fábrica escolhida pelo planejador (A ou B) decide o depósito de partida
            lst_f = [w for w in lst if w.startswith(filial)]
            return lst_f[0] if lst_f else f"L{filial}-05"
        return lst[0] if lst else "LB-05"

    # ---------------------------------------------------------------- linhas de demanda (viram "PA" no painel)
    linhas = []          # dict(id, pa, desc, qtde, pedido, data, cliente, raiz)
    dem_compra = defaultdict(float)        # (linha_id, item, dep_norm) -> qtd
    dem_semi = []                          # dict(linha, item, qtd, data, conta, raiz, origem)

    def data_nec(d, lt=None):
        return (d - dt.timedelta(days=lt_producao if lt is None else lt)) if d else None

    def status_op(st):
        return STATUS_OP.get(st, f"Status {st}")

    def andamento_op(op, poss) -> list[dict]:
        """WEB50 (Guilherme, 09/12): onde está cada parte da OP — PA (posição 10), EI (embalagem intermediária, 20) e granel
        (30+): planejado, feito, % e situação (FEITO quando a quantidade da posição foi toda apontada)."""
        out = []
        for pos in sorted(poss):
            pp = poss[pos]
            it = pp["item"] or ""
            tipo = "PA" if pos == 10 else "EI" if (it.startswith("EI") or pos == 20) else "GRANEL" if (it.startswith("GL") or pos >= 30) else "SEMIACABADO"
            pct = min(100, round(100 * pp["prod"] / pp["plan"])) if pp["plan"] else 0
            feito = bool(pp["plan"]) and pp["prod"] >= pp["plan"] - 1e-6
            out.append(dict(op=op, posicao=pos, tipo=tipo, item=it, nome=itens.get(it, {}).get("nome", ""), planejado=pp["plan"],
                            feito=pp["prod"], pct=pct, situacao="FEITO" if feito else ("EM ANDAMENTO" if pp["prod"] > 0 else status_op(pp["status"])),
                            status_beas=status_op(pp["status"])))
        return out

    def resumo_sub(poss) -> str:
        """texto curto das posições de granel/EI (sem as palavras que viram etapa: apontado/produção/separação/pesagem)"""
        partes = []
        for a in andamento_op("", poss):
            if a["tipo"] == "PA":
                continue
            partes.append(f"{'granel' if a['tipo'] == 'GRANEL' else a['tipo']} {a['item']} {a['pct']}% feito")
        return f" ({'; '.join(partes)})" if partes else ""

    def add_comp(lid, item, qtd, dep_raw_or_norm, data, raiz, origem, ja_norm=False):
        if qtd <= 0 or ignorado(item):
            return
        if e_semi(item):
            if item.startswith("GL"):
                conta = ("GL", item)
            else:
                conta = (item, dep_raw_or_norm if ja_norm else nd(dep_raw_or_norm))
            dem_semi.append(dict(linha=lid, item=item, qtd=qtd, data=data, conta=conta, raiz=raiz, origem=origem))
        else:
            w_ = dep_raw_or_norm if ja_norm else nd(dep_raw_or_norm)
            dem_compra[(lid, item, w_)] += qtd
            if rastro and item == r_item:
                R["demanda"].append(dict(linha=lid, origem=origem, conta=f"{item}@{w_}", quantidade=qtd, data_nec=data))

    def explode(lid, pai, qtd, data, raiz, origem):
        for c in estrutura.get(pai, []):
            if c["nao_emp"] or ignorado(c["comp"]):
                continue
            q = c["q"] * qtd
            dep = deposito_componente(c["comp"], raiz, c["udf2"])
            if c["tipo"] == "B" and not c["comp"].startswith("GL"):
                dem_compra[(lid, c["comp"], nd(dep))] += q
                if rastro and c["comp"] == r_item:
                    R["demanda"].append(dict(linha=lid, origem=f"{origem} (estrutura de {pai})", conta=f"{c['comp']}@{nd(dep)}", quantidade=q, data_nec=data))
            else:
                add_comp(lid, c["comp"], q, dep, data, raiz, origem)

    # empenho (aba EMPENHO): quantidade reservada por OP + componente. O que está empenhado e existe no estoque
    # da conta sai do disponível dos outros E da demanda daquela OP (nunca só de um lado — erro da v50).
    emp_op = defaultdict(float)
    for r in T["empenho"]:
        q = _num(_get(r, "QtdEmpenhada", "Quantidade")) * fator_mil(_txt(_get(r, "ItemCode")))
        if q > 0:
            emp_op[(_txt(_get(r, "OP")), _txt(_get(r, "ItemCode")))] += q
    emp_usado = {}

    def conta_de(item, dep):
        return ("GL", item) if item.startswith("GL") and e_semi(item) else (item, nd(dep))

    def reserva_empenho(op, comp, dep, saldo):
        """Abate da demanda da OP o que já está empenhado para ela e existe no estoque (e tira do estoque comum)."""
        q = min(saldo, emp_op.get((op, comp), 0.0) - emp_usado.get((op, comp), 0.0))
        if q <= 0:
            return saldo
        conta = conta_de(comp, dep)
        pool = estoque_gl if conta[0] == "GL" else estoque
        chave = comp if conta[0] == "GL" else conta
        q = min(q, max(0.0, pool.get(chave, 0.0)))
        if q <= 0:
            return saldo
        pool[chave] -= q
        emp_usado[(op, comp)] = emp_usado.get((op, comp), 0.0) + q
        if rastro and comp == r_item:
            R["empenho"].append(dict(op=op, conta=f"{conta[0] if conta[0] != 'GL' else comp}@{conta[1] if conta[0] != 'GL' else 'GL (pool Lipson)'}",
                                     reservado=q))
        return saldo - q

    # PA em estoque ligado ao pedido: pela OP que o produziu (link da OP = link da linha) ou pelo PO do cliente
    pa_estoque = defaultdict(float)
    pa_exped = defaultdict(float)                 # parte que está na expedição (-42): pronta, aguarda faturar
    link_op = {op: (poss.get(10) or poss[min(poss)])["link"] for op, poss in ops.items()}
    sem_dono_pa = 0.0
    for e in estoque_pa:
        if e["op"] and link_op.get(e["op"]):
            ch_ = (e["pa"], "LINK:" + link_op[e["op"]])
        elif e["po"]:
            ch_ = (e["pa"], "PO:" + e["po"])
        else:
            sem_dono_pa += e["qtd"]
            continue
        pa_estoque[ch_] += e["qtd"]
        if e.get("expedicao"):
            pa_exped[ch_] += e["qtd"]

    usadas_op = set()
    op_linha, ops_da_linha = {}, {}
    n_sem_op = 0
    sem_estrutura = []
    for idx, p in enumerate(pedidos, start=1):
        lid = len(linhas) + 1
        raiz = dep_raiz_cliente(p["cod_cli"], p.get("filial") or "")
        lt_l = prazo_cli.get(p["cod_cli"], lt_producao)
        dn = data_nec(p["data"], lt_l)
        linhas.append(dict(id=lid, pa=p["pa"], desc=f"[{p['cliente']}] {p['desc']}", qtde=p["aberta"],
                           pedido=f"{p['cliente']} · {p['ped_cli'] or p['ped_lip']}", data=p["data"],
                           cliente=p["cliente"], grupo=p["grupo"], ped_lipson=p["ped_lip"], linha_ped=p["linha"], ped_doc_entry=p.get("doc_entry") or "", tipo_produto=itens.get(p["pa"], {}).get("tipo_produto", ""),
                           desc_pa=p["desc"], data_pedido=p.get("data_pedido"),
                           valor=p["valor"] * (p["aberta"] / p["qtd_total"] if p["qtd_total"] else 1.0),
                           valor_estimado=p.get("valor_estimado"),
                           lt=lt_l, nec=dn, simulado=bool(p.get("simulado")), po=p.get("po") or "", cod_cli=p["cod_cli"]))
        sts = []
        andamento_l = []
        # OPs abertas ligadas a esta linha (mesmo link + mesmo PA)
        restante_op = 0.0
        for op, poss in ops.items():
            p10 = poss.get(10) or poss[min(poss)]
            if op in usadas_op or p10["link"] != p["link"] or p10["item_op"] != p["pa"] or not p["link"]:
                continue
            usadas_op.add(op)
            op_linha[op] = lid
            ops_da_linha.setdefault(lid, []).append(op)
            restante_op += max(0.0, p10["plan"] - p10["prod"])
            sts.append(f"OP {op}: {status_op(p10['status'])}{resumo_sub(poss)}")
            andamento_l.extend(andamento_op(op, poss))
            sub_ops = {pp["item"] for pos, pp in poss.items() if pos > 10}
            for c in componentes.get(op, []):
                if c["pos"] == 10 and c["comp"] in sub_ops:
                    continue           # semiacabado feito pela sub-OP da própria OP: não consome estoque
                add_comp(lid, c["comp"], reserva_empenho(op, c["comp"], c["dep"], c["saldo"]), c["dep"], dn, p10["dep"] or raiz, f"OP {op}")
        # estoque de PA ligado a este pedido (primeiro o produzido pela OP do pedido, depois o do PO do cliente)
        usa_pa = usa_exp = 0.0
        for chave in ((p["pa"], "LINK:" + p["link"]) if p["link"] else None, (p["pa"], "PO:" + p["po"]) if p["po"] else None):
            if chave is None:
                continue
            u = min(pa_estoque.get(chave, 0.0), max(0.0, p["aberta"] - restante_op - usa_pa))
            if u > 0:
                pa_estoque[chave] -= u
                usa_pa += u
                ue = min(u, pa_exped.get(chave, 0.0))          # a expedição é a primeira a ser faturada
                pa_exped[chave] = pa_exped.get(chave, 0.0) - ue
                usa_exp += ue
        saldo_sem_op = max(0.0, p["aberta"] - restante_op - usa_pa)
        if saldo_sem_op > 0:
            n_sem_op += 1
            if p["pa"] not in estrutura:
                sem_estrutura.append(p["pa"])
                dem_compra[(lid, "SEM ESTRUTURA " + p["pa"], "?")] += saldo_sem_op
            else:
                explode(lid, p["pa"], saldo_sem_op, dn, raiz, "sem OP")
        if saldo_sem_op > 0:
            sts.append("Sem OP" if not sts else f"Sem OP ({saldo_sem_op:,.0f})".replace(",", "."))
        if usa_exp:
            sts.append(f"Na expedição — aguarda faturar ({usa_exp:,.0f})".replace(",", "."))
        if usa_pa - usa_exp > 1e-9:
            sts.append(f"Produzido em estoque ({usa_pa - usa_exp:,.0f})".replace(",", "."))
        linhas[-1].update(restante_op=restante_op, estoque_pa=usa_pa, pa_expedicao=usa_exp, saldo_sem_op=saldo_sem_op,
                          status_producao=" · ".join(sts), andamento=andamento_l)

    # OPs avulsas (não ligadas a pedido): viram linhas próprias; a saída delas abastece o semiacabado
    _memo_usa = {}

    def _usa(pai, item, d=0):
        """O item entra na estrutura do pai (em qualquer nível)?"""
        k = (pai, item)
        if k not in _memo_usa:
            _memo_usa[k] = False
            if d < 12:
                _memo_usa[k] = any(c["comp"] == item or _usa(c["comp"], item, d + 1) for c in estrutura.get(pai, []))
        return _memo_usa[k]

    cli_por_link = {p["link"]: p for p in pedidos if p["link"]}
    oferta_op = defaultdict(list)          # conta do semiacabado -> [(data, qtd, op)]
    for op, poss in sorted(ops.items()):
        if op in usadas_op:
            continue
        p10 = poss.get(10) or poss[min(poss)]
        lid = len(linhas) + 1
        rest = max(0.0, p10["plan"] - p10["prod"])
        op_linha[op] = lid
        ops_da_linha[lid] = [op]
        ped_l = cli_por_link.get(p10["link"]) if p10["link"] else None
        usam = [pp for pp in pedidos if pp.get("pa") and pp["pa"] != p10["item_op"] and _usa(pp["pa"], p10["item_op"])]
        if ped_l is None:                  # OP de granel sem pedido: vai para o cliente cujo PA usa esse granel (o 1º a precisar)
            ped_l = min(usam, key=lambda pp: (pp.get("data") or dt.date.max)) if usam else None
        cli_l, gr_l = (ped_l["cliente"], ped_l["grupo"]) if ped_l else ("LIPSON", LIPSON)
        rot_op = f"OP de granel {op}" + (f" — para {ped_l['cliente']}" if ped_l else " — granel Lipson sem pedido")
        linhas.append(dict(id=lid, pa=p10["item_op"], desc=f"[{rot_op}] {itens.get(p10['item_op'], {}).get('nome', '')}",
                           qtde=rest, pedido=f"OP {op}", data=p10["data"], cliente=cli_l, grupo=gr_l,
                           restante_op=rest, estoque_pa=0.0, saldo_sem_op=0.0, ped_lipson="", valor=0.0,
                           lt=lt_producao, nec=data_nec(p10["data"]), status_producao=f"OP {op}: {status_op(p10['status'])}{resumo_sub(poss)}",
                           andamento=andamento_op(op, poss),
                           # ordem de fabricação de semiacabado (granel) sem pedido: não é pedido de cliente — aparece dentro dos PAs que o usam
                           op_granel=e_semi(p10["item_op"]) and not (p10["link"] and p10["link"] in cli_por_link),
                           op_num=op, op_plan=p10["plan"], op_prod=p10["prod"], desc_pa=itens.get(p10["item_op"], {}).get("nome", ""),
                           granel_para=[f"{pp['cliente']} · {pp['ped_cli'] or pp['ped_lip']}|{pp['pa']}" for pp in usam]))
        sub_ops = {pp["item"] for pos, pp in poss.items() if pos > 10}
        for c in componentes.get(op, []):
            if c["pos"] == 10 and c["comp"] in sub_ops:
                continue
            add_comp(lid, c["comp"], reserva_empenho(op, c["comp"], c["dep"], c["saldo"]), c["dep"], data_nec(p10["data"]),
                     p10["dep"] or "LB-05", f"OP {op}")
        item = p10["item_op"]
        if e_semi(item) and rest > 0 and p10["data"]:
            conta = ("GL", item) if item.startswith("GL") else (item, nd(p10["dep"]))
            oferta_op[conta].append((p10["data"], rest, op))

    # ---------------------------------------------------------------- MRP em níveis para semiacabados
    nivel = {}

    def llc(item, d=0):
        if d > 30:
            return d
        nivel[item] = max(nivel.get(item, 0), d)
        for c in estrutura.get(item, []):
            llc(c["comp"], d + 1)
    for p in {p["pa"] for p in pedidos} | {pp["item_op"] for poss in ops.values() for pp in poss.values()}:
        llc(p)

    saldo_semi = {}
    for (item, w), q in estoque.items():
        if e_semi(item):
            saldo_semi[(item, w)] = saldo_semi.get((item, w), 0.0) + q
    for item, q in estoque_gl.items():
        saldo_semi[("GL", item)] = saldo_semi.get(("GL", item), 0.0) + q
    oferta = {k: sorted(v) for k, v in oferta_op.items()}
    log_semi = []
    import heapq
    fila, seq, lidos = [], 0, 0

    def alimenta():
        nonlocal seq, lidos
        while lidos < len(dem_semi):
            d = dem_semi[lidos]
            heapq.heappush(fila, (nivel.get(d["item"], 0), d["data"] or dt.date.max, d["linha"], seq, d))
            seq += 1
            lidos += 1
    alimenta()
    while fila:
        if True:
            d = heapq.heappop(fila)[-1]
            conta = d["conta"]
            falta = d["qtd"]
            usa_est = min(falta, max(0.0, saldo_semi.get(conta, 0.0)))
            saldo_semi[conta] = saldo_semi.get(conta, 0.0) - usa_est
            falta -= usa_est
            usa_op = 0.0
            if falta > 0:
                lst = oferta.get(conta, [])
                for i, (dop, q, op) in enumerate(lst):
                    if q <= 0 or (d["data"] is not None and dop > d["data"]):
                        continue        # OP do semiacabado precisa ficar pronta até a data de necessidade
                    u = min(q, falta)
                    lst[i] = (dop, q - u, op)
                    falta -= u
                    usa_op += u
                    if falta <= 0:
                        break
            log_semi.append(dict(linha=d["linha"], item=d["item"], qtd=d["qtd"], estoque=usa_est, op=usa_op, explode=falta))
            if rastro and d["item"] == r_item:
                R["semi"].append(dict(linha=d["linha"], origem=d["origem"], data_nec=d["data"], necessidade=d["qtd"], do_estoque=usa_est,
                                      de_op_de_semiacabado=usa_op, explodido=falta))
            if falta > 1e-9:
                raiz = d["raiz"]
                explode(d["linha"], d["item"], falta, d["data"], raiz, d["origem"])
                alimenta()

    # ---------------------------------------------------------------- lote que vence antes de ser usado
    # FEFO e depois FIFO (Guilherme, 04/12/2026): consome primeiro o lote que vence antes; na mesma validade, o que entrou
    # antes (data de entrada do lote; sem ela, o nº do lote). O que sobrar de um lote na data de validade se perde.
    nec_linha = {l["id"]: l.get("nec") for l in linhas}
    entrega_linha = {l["id"]: l.get("data") for l in linhas}
    janela_val = int(par.get("diasvalidadeentrega") or 30)    # 04/12/2026: lote que vence até N dias depois da entrega
    perdido = {}
    lotes_vencer = []
    validade_entrega = []                                     # (linha, conta, lote, validade, quantidade usada)
    for conta, lots in lotes_val.items():
        lots = sorted(lots, key=lambda x: (x[0], x[4] or dt.date.max, x[2]))
        # a produção não acontece no passado: necessidade já vencida consome a partir de hoje
        dems = sorted((max(nec_linha.get(lid) or hoje, hoje), lid, q) for (lid, item, w), q in dem_compra.items() if (item, w) == conta)
        resto = [[x[0], x[1], x[2], x[3], 0.0] for x in lots]      # [validade, saldo, lote, depósito, perdido]
        sem_val = estoque.get(conta, 0.0) - sum(x[1] for x in lots)      # lotes sem validade
        perda = 0.0
        for dnec, lid, q in dems:
            for lt_ in resto:                     # vencidos até a data: perdem o que sobrou
                if lt_[0] < dnec and lt_[1] > 0:
                    perda += lt_[1]
                    lt_[4] += lt_[1]
                    lt_[1] = 0.0
            ent_l = entrega_linha.get(lid)
            for lt_ in resto:                     # FEFO
                u = min(q, lt_[1])
                lt_[1] -= u
                q -= u
                if u > 1e-9 and ent_l is not None and lt_[0] < ent_l + dt.timedelta(days=janela_val):
                    validade_entrega.append(dict(linha=lid, conta=f"{conta[0]}@{conta[1]}", item=conta[0], lote=lt_[2],
                                                 validade=lt_[0].isoformat(), qtd=u, entrega=ent_l.isoformat()))
                if q <= 0:
                    break
            if q > 0:
                u = min(q, max(0.0, sem_val))
                sem_val -= u
        usa = sorted({lid for (lid, item, w) in dem_compra if (item, w) == conta})
        for orig, lt_ in zip(lots, resto):
            if orig[0] <= hoje + dt.timedelta(days=dias_vencer):
                perde = lt_[4] + lt_[1]            # cortado na validade + o que sobra sem uso
                lotes_vencer.append(dict(conta=f"{conta[0]}@{conta[1]}", item=conta[0], lote=orig[2], deposito=orig[3], validade=orig[0],
                                         qtd=orig[1], consumido=orig[1] - perde, perde=perde, linhas=usa))
        if perda > 1e-9:
            perdido[conta] = perda
            if rastro and f"{conta[0]}@{conta[1]}" == rastro:
                R["perda"] = perda
            estoque[conta] = estoque.get(conta, 0.0) - perda

    # ---------------------------------------------------------------- saída no formato do motor (GERAL + PDV)
    linhas.sort(key=lambda l: (l["data"] or dt.date.max, l["id"]))
    ordem_de = {l["id"]: i for i, l in enumerate(linhas, start=1)}
    geral, pdv = [], []
    contas_usadas = set()
    por_linha = defaultdict(list)
    for (lid, item, w), q in dem_compra.items():
        por_linha[lid].append((item, w, q))
    sem_insumo = 0
    for l in linhas:
        o = ordem_de[l["id"]]
        regs = sorted(por_linha.get(l["id"], []))
        pdv.append(dict(pedido=l["pedido"], pa=l["pa"], descricao=l["desc"], quantidade=l["qtde"],
                        entrega=l["data"].isoformat() if l["data"] else None))
        if not regs:
            sem_insumo += 1
            regs = [(l["pa"], "—", 0.0)]           # linha sem necessidade de compra: aparece no painel como completa
        for item, w, q in regs:
            cod = f"{item}@{w}" if w not in ("—", "?") else item
            if w == "?":                          # PA sem estrutura: insumo fictício, sempre em falta
                geral.append(dict(pa=l["pa"], pa_desc=l["desc"], pa_qtde=l["qtde"], ordem_pa=o, grupo=l["cliente"], codigo=cod,
                                  descricao="⚠ PA SEM ESTRUTURA NO SAP — cadastrar a estrutura (não dá para calcular o material)",
                                  um="UN", deposito="", necessidade=round(q, 6), estoque=0.0, empenho=0.0, disponivel=0.0,
                                  saldo_falta=-q, compras=0.0, detalhes_compras="", usado_em=l["pa"]))
                continue
            contas_usadas.add((item, w))
            g, nome_dono = dono(w) if w != "—" else (LIPSON, "")
            disp = estoque.get((item, w), 0.0) if w != "—" else 0.0
            det = ", ".join(f"{qq:.3f}-{num if sum(1 for x in compras[(item, w)] if x[1] == num) == 1 else num + '/' + lin}-{d.strftime('%d/%m/%Y')}"
                            for qq, num, lin, d, _f in sorted(compras.get((item, w), []), key=lambda x: x[3])) if w != "—" else ""
            tot_c = sum(x[0] for x in compras.get((item, w), [])) if w != "—" else 0.0
            nome = itens.get(item, {}).get("nome", item)
            geral.append(dict(pa=l["pa"], pa_desc=l["desc"], pa_qtde=l["qtde"], ordem_pa=o, grupo=l["cliente"],
                              codigo=cod, descricao=(f"{nome} [estoque {nome_dono}]" if w != "—" else "sem necessidade de compra"),
                              um=itens.get(item, {}).get("um", ""), deposito=w, necessidade=round(q, 6),
                              estoque=disp, empenho=0.0, disponivel=disp, saldo_falta=disp - q, compras=tot_c,
                              detalhes_compras=det, usado_em=l["pa"]))

    # lead time por conta
    lead_time = {}
    sem_lt = 0
    for item, w in contas_usadas:
        if w == "—":
            continue
        g, _ = dono(w)
        vals = lt_tab.get((g, item)) or (lt_tab.get((LIPSON, item)) if g == LIPSON else None)
        if vals:
            lead_time[f"{item}@{w}"] = min(vals)
        else:
            lead_time[f"{item}@{w}"] = lt_padrao
            sem_lt += 1

    donos = {f"{item}@{w}": dono(w)[1] for item, w in contas_usadas if w != "—"}
    linhas_info = {str(ordem_de[l["id"]]): dict(cliente=l["cliente"], valor=round(l.get("valor", 0.0), 2), linha_ped=l.get("linha_ped", ""),
                                                 valor_estimado=l.get("valor_estimado"),
                                                 ops=ops_da_linha.get(l["id"], []), data_entrega=l["data"].isoformat() if l.get("data") else None,
                                                 ped_lipson=l.get("ped_lipson", ""), ped_doc_entry=l.get("ped_doc_entry", ""),
                                                 data_pedido=l["data_pedido"].isoformat() if l.get("data_pedido") else None,
                                                 **(dict(op_granel=True, op=l["op_num"], op_plan=l["op_plan"], op_prod=l["op_prod"],
                                                         granel_para=l["granel_para"]) if l.get("op_granel") else {}),
                                                 op_aberta=l.get("restante_op", 0.0), estoque_pa=l.get("estoque_pa", 0.0),
                                                 pa_expedicao=l.get("pa_expedicao", 0.0),
                                                 saldo_sem_op=l.get("saldo_sem_op", 0.0),
                                                 status_producao=l.get("status_producao", ""),
                                                 **(dict(andamento=l["andamento"]) if l.get("andamento") else {}),
                                                 tipo_produto=l.get("tipo_produto", ""), descricao=l.get("desc_pa") or itens.get(l["pa"], {}).get("nome", ""),
                                                 **(dict(simulado=True, po=l.get("po", ""), cod_cli=l.get("cod_cli", "")) if l.get("simulado") else {}))
                   for l in linhas}
    lt_por_ordem = {str(ordem_de[l["id"]]): l["lt"] for l in linhas if l.get("lt") not in (None, lt_producao)}
    ignorar = {f"{item}@{w}": ignorar_tab[item] or itens.get(item, {}).get("nome", "")
               for item, w in contas_usadas if w != "—" and item in ignorar_tab}
    codigo_cliente = {}
    for item, w in contas_usadas:
        cc = parceiro_norm.get(w)
        if w != "—" and cc and cod_cli_tab.get((item, cc)):
            codigo_cliente[f"{item}@{w}"] = cod_cli_tab[(item, cc)]
    fornecedores, precos_n2, pc_linhas = {}, {}, {}
    for (item, w), lst in compras.items():
        for qq, num, lin, d, forn in lst:
            n2 = num if sum(1 for x in lst if x[1] == num) == 1 else num + "/" + lin
            fornecedores[f"{item}@{w}|{n2}"] = forn
            pc_linhas[f"{item}@{w}|{n2}"] = dict(doc=num, linha=lin, item=item, data=d.isoformat() if d else None,
                                                 doc_entry=docentry_pc.get((num, lin), ""), origem=origem_pc.get(num, ""))
            if (item, w, num, lin) in precos_pc:
                precos_n2[f"{item}@{w}|{n2}"] = round(precos_pc[(item, w, num, lin)], 6)
    # histórico de faturados (aba FATURADOS, opcional): valor com IPI por mês e cliente (devolução entra negativa)
    faturados = defaultdict(float)
    for r in _tabela(wb, "faturados", obrig=False):
        d = _data(_get(r, "DataNF", "Data"))
        if d is None:
            continue
        v = _num(_get(r, "ValorComIPI", "TotalComIPI", "Valor"))
        if _txt(_get(r, "Tipo")).upper().startswith("DEV") and v > 0:
            v = -v
        faturados[(d.strftime("%Y-%m"), nome_grupo.get(_txt(_get(r, "GrupoEconomico"))) or _txt(_get(r, "NomeCliente", "Cliente")))] += v
    faturados_lst = [dict(mes=m, cliente=c, valor=round(v, 2)) for (m, c), v in sorted(faturados.items())]
    # nota a nota (tela Faturamento e KPIs — 02/12/2026): devolução entra negativa
    faturados_nf = []
    for r in _tabela(wb, "faturados", obrig=False):
        d = _data(_get(r, "DataNF", "Data"))
        if d is None:
            continue
        dev = _txt(_get(r, "Tipo")).upper().startswith("DEV")
        sg = lambda v: -abs(v) if dev else v          # noqa: E731
        de = _data(_get(r, "DataEntregaPedido"))
        faturados_nf.append(dict(data=d.isoformat(), numero=_txt(_get(r, "NumeroNF")), tipo="DEVOLUÇÃO" if dev else "VENDA",
                                 cliente=nome_grupo.get(_txt(_get(r, "GrupoEconomico"))) or _txt(_get(r, "NomeCliente", "Cliente")),
                                 pa=_txt(_get(r, "PA")), descricao=_txt(_get(r, "Descricao")), qtd=sg(_num(_get(r, "Quantidade"))),
                                 valor=round(sg(_num(_get(r, "ValorComIPI", "TotalComIPI", "Valor"))), 2),
                                 valor_sem=round(sg(_num(_get(r, "ValorSemImpostos"))), 2) if _get(r, "ValorSemImpostos") not in (None, "") else None,
                                 pedido=_txt(_get(r, "PedLipson")), linha=_txt(_get(r, "LinhaPedido")), entrega=de.isoformat() if de else None,
                                 qtd_pedida=_num(_get(r, "QtdPedida")) if _get(r, "QtdPedida") not in (None, "") else None))
    # faturado por LINHA do pedido (entrega no prazo / trilha pedido -> nota)
    fat_linha = {}
    for r in _tabela(wb, "faturados", obrig=False):
        ped, lin = _txt(_get(r, "PedLipson")), _txt(_get(r, "LinhaPedido"))
        d = _data(_get(r, "DataNF", "Data"))
        if not ped or lin == "" or d is None:
            continue
        k = f"{ped}/{lin}"
        x = fat_linha.setdefault(k, dict(ped_lipson=ped, linha=lin, pa=_txt(_get(r, "PA")),
                                         cliente=nome_grupo.get(_txt(_get(r, "GrupoEconomico"))) or _txt(_get(r, "NomeCliente", "Cliente")),
                                         entrega=None, qtd_pedida=0.0, notas=[]))
        de = _data(_get(r, "DataEntregaPedido"))
        if de:
            x["entrega"] = de.isoformat()
        if _get(r, "QtdPedida") not in (None, ""):
            x["qtd_pedida"] = _num(_get(r, "QtdPedida"))
        q = _num(_get(r, "Quantidade"))
        if _txt(_get(r, "Tipo")).upper().startswith("DEV") and q > 0:
            q = -q
        x["notas"].append(dict(data=d.isoformat(), numero=_txt(_get(r, "NumeroNF")), qtd=q, valor=_num(_get(r, "ValorComIPI", "Valor"))))
    # operações das OPs (Beas) e recursos — capacidade
    ordem_op = {op: ordem_de[lid] for op, lid in op_linha.items() if lid in ordem_de}
    operacoes = []
    for r in _tabela(wb, "opoperacoes", obrig=False):
        op = _txt(_get(r, "OP"))
        operacoes.append(dict(op=op, posicao=_txt(_get(r, "Posicao")), operacao=_txt(_get(r, "Operacao")), recurso=_txt(_get(r, "Recurso")),
                              horas_previstas=_num(_get(r, "HorasPrevistas")), horas_apontadas=_num(_get(r, "HorasApontadas")),
                              inicio=(_data(_get(r, "DataInicio")) or None) and _data(_get(r, "DataInicio")).isoformat(),
                              fim=(_data(_get(r, "DataFim")) or None) and _data(_get(r, "DataFim")).isoformat(),
                              status=_txt(_get(r, "Status")), ordem=ordem_op.get(op)))
    recursos = [dict(recurso=_txt(_get(r, "Recurso")), nome=_txt(_get(r, "NomeRecurso", padrao="")), horas_dia=_num(_get(r, "HorasPorDia", padrao=8)) or 8.0,
                     dias_semana=_num(_get(r, "DiasPorSemana", padrao=5)) or 5.0, grupo=_txt(_get(r, "Grupo", padrao="")))
                for r in _tabela(wb, "recursos", obrig=False) if _txt(_get(r, "Recurso"))]
    # apontamentos do chão de fábrica (BEAS_ARBZEIT) e paradas de recurso (BEAS_APLATZ_STILLSTAND) — abas opcionais (v5)
    def _dh(v):
        if isinstance(v, dt.datetime):
            return v.isoformat(timespec="minutes")
        d = _data(v)
        return d.isoformat() if d else None
    cli_item = {}
    for p_ in pedidos:
        cli_item.setdefault(p_["pa"], p_["cliente"])
    apontamentos = []
    for r in _tabela(wb, "apontamentos", obrig=False):
        ini = _dh(_get(r, "Inicio", "DataInicio"))
        if not ini:
            continue
        op = _txt(_get(r, "OP"))
        apontamentos.append(dict(op=op, posicao=_txt(_get(r, "Posicao")), operacao=_txt(_get(r, "Operacao")), recurso=_txt(_get(r, "Recurso")),
                                 inicio=ini, fim=_dh(_get(r, "Fim", "DataFim")), minutos=_num(_get(r, "Minutos", padrao=0)),
                                 minutos_padrao=_num(_get(r, "MinutosPadrao", padrao=0)), boa=_num(_get(r, "QtdBoa", padrao=0)),
                                 refugo=_num(_get(r, "QtdRefugo", padrao=0)), motivo_refugo=_txt(_get(r, "MotivoRefugo", padrao="")),
                                 operador=_txt(_get(r, "Operador", padrao="")), tipo=_txt(_get(r, "TipoTempo", padrao="")),
                                 fechou=_txt(_get(r, "Fechou", padrao="")).upper() in ("J", "Y", "1", "TRUE"),
                                 item=_txt(_get(r, "ItemDaOP", padrao="")), ordem=ordem_op.get(op)))
    paradas = []
    for r in _tabela(wb, "paradas", obrig=False):
        ini = _dh(_get(r, "Inicio", "DataInicio"))
        if not ini:
            continue
        fim = _dh(_get(r, "Fim", "DataFim"))
        if fim and fim[:4] >= "2049":            # parada em aberto: o Beas grava 01/01/2050
            fim = None
        paradas.append(dict(recurso=_txt(_get(r, "Recurso")), inicio=ini, fim=fim, minutos=_num(_get(r, "Minutos", padrao=0)),
                            motivo=_txt(_get(r, "Motivo", padrao="")) or "(sem motivo)", grupo=_txt(_get(r, "GrupoMotivo", padrao="")),
                            operador=_txt(_get(r, "Operador", padrao=""))))
    recebimentos = []
    for r in _tabela(wb, "recebimentos", obrig=False):
        dp, dr = _data(_get(r, "DataPrevista")), _data(_get(r, "DataRecebimento"))
        if dr is None:
            continue
        recebimentos.append(dict(pedido=_txt(_get(r, "PedCompra")), fornecedor=_txt(_get(r, "Fornecedor")), cod_fornecedor=_txt(_get(r, "CodFornecedor")),
                                 item=_txt(_get(r, "ItemCode")), prevista=dp.isoformat() if dp else None, recebida=dr.isoformat(),
                                 qtd=_num(_get(r, "Quantidade")), preco=_num(_get(r, "PrecoUnitario", padrao=0)) or None))
    # pedidos de compra em aberto de insumos que NENHUMA linha da carteira usa (comprado a mais = 100%)
    pcs_sem_nec = []
    for (item, w), lst in compras.items():
        if (item, w) in contas_usadas:
            continue
        for qq, num, lin, d, forn in lst:
            n2 = num if sum(1 for x in lst if x[1] == num) == 1 else num + "/" + lin
            pcs_sem_nec.append(dict(conta=f"{item}@{w}", item=item, descricao=itens.get(item, {}).get("nome", item), um=itens.get(item, {}).get("um", ""),
                                    dono=dono(w)[1] if w != "—" else "", numero=n2, fornecedor=forn, data=d.isoformat() if d else None,
                                    quantidade=round(qq, 4), preco=precos_pc.get((item, w, num, lin)),
                                    estoque=round(estoque.get((item, w), 0.0), 4)))
    estoque_minimo = {c: v["estoque_minimo"] * (1000.0 if v.get("mil") else 1.0) for c, v in itens.items() if v.get("estoque_minimo")}
    for g_ in lotes_gl:
        lotes_vencer.append(dict(conta=g_["item"], item=g_["item"], lote=g_["lote"], deposito=g_["deposito"], validade=g_["validade"], qtd=g_["qtd"],
                                 consumido=None, perde=None, linhas=sorted({d["linha"] for d in dem_semi if d["item"] == g_["item"]})))
    for v in validade_entrega:
        v["ordem"] = ordem_de.get(v.pop("linha"))
        v["descricao"] = itens.get(v["item"], {}).get("nome", "")
    validade_entrega = [v for v in validade_entrega if v["ordem"] is not None]
    for lv in lotes_vencer:
        lv["validade"] = lv["validade"].isoformat()
        lv["ordens"] = sorted(ordem_de[x] for x in lv.pop("linhas") if x in ordem_de)
        lv["descricao"] = itens.get(lv["item"], {}).get("nome", "")
    clientes_carga = {}
    for l in linhas:
        clientes_carga.setdefault(l["cliente"], l.get("grupo") or "")
    # planejador de cada cliente (aba CLIENTES, opcional): campo "Comprador" do parceiro de negócio no SAP
    plan_card, plan_grupo = {}, {}
    for r in _tabela(wb, "clientes", obrig=False):
        cod = _txt(_get(r, "CodPlanejador"))
        if not cod or cod in ("-1", "0"):
            continue
        cod = cod.split(" - ")[0].strip()
        nome_p = _txt(_get(r, "NomePlanejador", padrao="")) or (_txt(_get(r, "CodPlanejador")).split(" - ", 1)[1] if " - " in _txt(_get(r, "CodPlanejador")) else "")
        if _txt(_get(r, "CardCode", "CodCliente", padrao="")):
            plan_card[_txt(_get(r, "CardCode", "CodCliente"))] = (cod, nome_p)
        if _txt(_get(r, "GrupoEconomico", padrao="")):
            plan_grupo.setdefault(_txt(_get(r, "GrupoEconomico")), (cod, nome_p))
    planejadores = {}
    if plan_card or plan_grupo:
        for p in pedidos:
            x = plan_card.get(p.get("cod_cli") or "") or plan_grupo.get(p.get("grupo") or "")
            if x:
                planejadores.setdefault(p["cliente"], {})[x[0]] = x[1]
        planejadores = {k: [dict(codigo=c, nome=n) for c, n in sorted(v.items())] for k, v in planejadores.items()}
    # WEB52: comprador da Lipson = campo "Comprador" do parceiro de negócio da própria Lipson (grupo 00000073)
    comprador_lipson = dict(codigo=plan_grupo[LIPSON][0], nome=plan_grupo[LIPSON][1]) if LIPSON in plan_grupo else None
    n_cli = len({p["cliente"] for p in pedidos})
    avisos[:0] = [
        f"Carga SAP: {len(pedidos)} linha(s) de pedido de {n_cli} cliente(s), {len(ops)} OP(s) aberta(s) "
        f"({len(ops) - len(usadas_op)} avulsa(s)), {len(contas_usadas)} conta(s) de insumo (insumo@depósito).",
        f"Prazo antes da entrega: {lt_producao} dias corridos. Data de entrega = data da linha do pedido.",
        "Semiacabados (GL/EI/PI): " + (f"{sum(1 for x in log_semi if x['estoque'] > 0)} abatido(s) pelo estoque, "
                                       f"{sum(1 for x in log_semi if x['op'] > 0)} por OP de semiacabado, "
                                       f"{sum(1 for x in log_semi if x['explode'] > 1e-9)} explodido(s) para os componentes."),
    ]
    if sem_lt:
        avisos.append(f"Lead time: {sem_lt} conta(s) sem lead time válido nas tabelas de RFA — usado o padrão de {lt_padrao:g} dias.")
    if prazo_cli:
        avisos.append("Prazo por cliente (aba PRAZO_CLIENTE): " + ", ".join(f"{k} {v} dias" for k, v in sorted(prazo_cli.items())) + ".")
    if perdido:
        avisos.append("Lote que vence antes de ser usado (sai do disponível): " + ", ".join(f"{k[0]}@{k[1]} {v:g}" for k, v in perdido.items()) + ".")
    if n_mil:
        avisos.append(f"Milheiro: {n_mil} item(ns) com unidade de estoque em milheiro — o portal calcula em unidades (× 1.000).")
    if ignorar:
        avisos.append(f"Não controlados (aba IGNORAR): {len(ignorar)} conta(s) aparecem como NÃO CONTROLADO.")
    if codigo_cliente:
        avisos.append(f"Código do insumo no cliente: {len(codigo_cliente)} conta(s).")
    if sem_insumo:
        avisos.append(f"{sem_insumo} linha(s) sem nenhuma necessidade de compra (tudo coberto por OP/estoque de semiacabado/PA).")
    if sem_estrutura:
        avisos.append("ATENÇÃO — PA sem estrutura no SAP (aparecem com o insumo 'SEM ESTRUTURA' em falta): " + ", ".join(sorted(set(sem_estrutura))) + ".")
    m_sem_est = sorted({c["comp"] for lst in estrutura.values() for c in lst
                        if itens.get(c["comp"], {}).get("tipo") == "M" and c["comp"] not in estrutura and not c["comp"].startswith("PA")
                        and not (c["comp"].startswith("PI") and itens.get(c["comp"], {}).get("dispo") == "B")})
    if m_sem_est:
        avisos.append("ATENÇÃO — item fabricado (M) sem estrutura no SAP, tratado como comprado: " + ", ".join(m_sem_est) + ".")
    sem_cad = sorted({i for i, _w in contas_usadas if i not in itens})
    if sem_cad:
        avisos.append("ATENÇÃO — insumo sem cadastro na aba ITENS (descrição/UM em branco): " + ", ".join(sem_cad[:20]) + ("…" if len(sem_cad) > 20 else "") + ".")
    if emp_usado:
        avisos.append(f"Empenho: {sum(emp_usado.values()):,.0f} unidade(s) empenhada(s) reservada(s) para as próprias OPs "
                      f"({len(emp_usado)} OP×insumo) — saem do estoque comum e da necessidade da OP.".replace(",", "."))
    if sem_dono_pa:
        avisos.append(f"Estoque de PA sem OP nem PO ({sem_dono_pa:g}) não foi ligado a nenhum pedido.")
    sobra_pa = {k: v for k, v in pa_estoque.items() if v > 0}
    if sobra_pa:
        avisos.append("Estoque de PA sem pedido correspondente (não usado): " + ", ".join(f"{k[0]} ({v:g})" for k, v in sobra_pa.items()) + ".")
    avisos.append("Regras configuráveis: lead time = " + {"vigente": "linhas VIGENTES (ValidFrom até hoje)", "todas": "todas as linhas"}.get(
        regra_lt, "ValidFrom vazio ou futuro") + "; status da OP: " + ", ".join(f"{k or '(vazio)'}={v}" for k, v in STATUS_OP.items()) + ".")
    if faturados_lst:
        avisos.append(f"Faturados: {len(faturados_lst)} mês×cliente lidos da aba FATURADOS (histórico para o dashboard gerencial).")
    return dict(geral=geral, pdv=pdv, lead_time=lead_time, ignorar=ignorar, codigo_cliente=codigo_cliente or None, avisos=avisos,
                origem="Carga SAP (todos os clientes)", lt_producao_padrao=lt_producao,
                linhas_info=linhas_info, donos=donos, faturados=faturados_lst, lt_por_ordem=lt_por_ordem,
                lotes_vencer=lotes_vencer, validade_entrega=validade_entrega, janela_validade_entrega=janela_val,
                precos_pc=precos_n2, estoque_lotes=estoque_lotes,
                nomes_itens={k: [itens.get(k, {}).get("nome", ""), itens.get(k, {}).get("um", "")] for k in {x["item"] for x in estoque_lotes}},
                faturados_linhas=list(fat_linha.values()), faturados_nf=faturados_nf, operacoes=operacoes, recursos=recursos, recebimentos=recebimentos,
                ops_beas=list(ops_beas.values()), apontamentos=apontamentos, paradas=paradas,
                itens_producao={k: dict(nome=itens.get(k, {}).get("nome", ""), cliente=cli_item.get(k, ""))
                                for k in {a["item"] for a in apontamentos if a.get("item")} | {o["item"] for o in ops_beas.values() if o.get("item")}},
                estoque_minimo=estoque_minimo, dias_alerta_vencimento=dias_vencer, pcs_sem_necessidade=pcs_sem_nec,
                clientes_carga=clientes_carga, planejadores=planejadores, comprador_lipson=comprador_lipson,
                cadastro_pa={k: dict(nome=v['nome'], ref=v.get('ref') or '', **v.get('fam', {})) for k, v in itens.items() if k.startswith('PA')},
                fornecedores=fornecedores, pc_linhas=pc_linhas, parametros=dict(prazo=lt_producao, sufixos=sorted(sufixos), lead_time_padrao=lt_padrao,
                                                          status_lote_fora=sorted(status_fora), prazo_cliente=prazo_cli),
                _detalhe=dict(linhas=linhas, semis=log_semi),
                _rastro=dict(R, linhas={l["id"]: dict(ordem=ordem_de[l["id"]], pedido=l["pedido"], pa=l["pa"], entrega=l["data"], cliente=l["cliente"])
                                        for l in linhas}) if rastro else None)


# --------------------------------------------------------------------------- conferência da carga (antes de gravar)
# coluna obrigatória: tupla de nomes aceitos (qualquer um serve). Campo "q" = número; "d" = data.
_CONTRATO = {
    "pedidos": dict(nome="PEDIDOS", obrig=[("PA",), ("QtdAberta", "Quantidade"), ("DataEntregaLinha", "DataEntregaCabecalho"),
                                          ("GrupoEconomico",), ("CodCliente",), ("PedLipson",), ("Linha",), ("LinkOP",)],
                    rec=[("TotalComIPI", "TotalComST"), ("PedCliente",), ("POCliente",), ("NomeCliente",)],
                    num=["QtdAberta", "Quantidade", "TotalComIPI"], data=["DataEntregaLinha", "DataEntregaCabecalho"]),
    "opposicoes": dict(nome="OP_POSICOES", obrig=[("OP",), ("Posicao",), ("ItemDaOP",), ("ItemDaPosicao",), ("QtdPlanejada",),
                                                  ("QtdProduzida",), ("DataEntregaOP",), ("Deposito",), ("LinkPedido",)],
                       rec=[("StatusPosicao",), ("UDF2Posicao",), ("InicioBeas",), ("FimBeas",), ("ApsStatus",)], num=["Posicao", "QtdPlanejada", "QtdProduzida"], data=["DataEntregaOP"]),
    "opcomponentes": dict(nome="OP_COMPONENTES", obrig=[("OP",), ("Posicao",), ("Componente",), ("Deposito",), ("SaldoABaixar", "QtdTotal")],
                          rec=[("UMConsumo",), ("UDF2Posicao",)], num=["Posicao", "SaldoABaixar", "QtdTotal", "BaixadoSaida"], data=[]),
    "estrutura": dict(nome="ESTRUTURA", obrig=[("Pai",), ("Componente",), ("QtdPorUnidadePai", "QtdEntrada")],
                      rec=[("UDF2",), ("TipoCompraEfetivo", "TipoCompraCadastro"), ("UMEntrada",)],
                      num=["QtdPorUnidadePai", "QtdEntrada", "LoteReceita", "FatorEntrada", "PerdaPct"], data=[]),
    "compras": dict(nome="COMPRAS", obrig=[("PedCompra",), ("ItemCode",), ("Deposito",), ("DataEntrega",), ("QtdAbertaUMEstoque", "QtdAbertaUMCompra")],
                    rec=[("Fornecedor",), ("Linha",), ("PrecoUnitario",)], num=["QtdAbertaUMEstoque", "QtdAbertaUMCompra", "PrecoUnitario"], data=["DataEntrega"]),
    "itens": dict(nome="ITENS", obrig=[("ItemCode",), ("ItemName",), ("TipoCompra",), ("UMEstoque", "UMConsumo")],
                  rec=[("NaoEmpenhar",), ("DisposicaoBeas",), ("TipoProduto",), ("EstoqueMinimo",)], num=["EstoqueMinimo"], data=[]),
    "depositos": dict(nome="DEPOSITOS", obrig=[("Deposito",), ("CodParceiro",), ("GrupoEconomico",), ("NomeGrupo",)], rec=[], num=[], data=[]),
    "estoque": dict(nome="ESTOQUE", obrig=[("Item", "ItemCode"), ("Codigo Depósito", "Deposito", "CodigoDeposito"), ("Quantidade",)],
                    rec=[("Validade",), ("Status Lote", "StatusLote"), ("Ordem de Fabricação", "OrdemdeFabricacao"), ("PO",), ("Lote",)],
                    num=["Quantidade"], data=["Validade", "DataEntrada", "Data Entrada"]),
    "leadtime": dict(nome="LEAD_TIME", obrig=[("GrupoEconomico",), ("ItemCode",), ("LeadTimeTeorico", "LeadTime")], rec=[("ValidFrom",)], num=["LeadTime", "LeadTimeTeorico"],
                     data=["ValidFrom"], opcional=True),
    "empenho": dict(nome="EMPENHO", obrig=[("ItemCode",), ("OP",), ("QtdEmpenhada", "Quantidade")], rec=[], num=["QtdEmpenhada"], data=[], opcional=True),
    "itemdeposito": dict(nome="ITEM_DEPOSITO", obrig=[("ItemCode",), ("Deposito",)], rec=[("Bloqueado",)], num=[], data=[]),
    "faturados": dict(nome="FATURADOS", obrig=[("DataNF", "Data"), ("ValorComIPI", "TotalComIPI", "Valor")],
                      rec=[("GrupoEconomico",), ("Tipo",), ("PedLipson",), ("LinhaPedido",), ("DataEntregaPedido",), ("QtdPedida",), ("Quantidade",)],
                      num=["ValorComIPI", "Quantidade", "QtdPedida"], data=["DataNF", "DataEntregaPedido"], opcional=True),
    "opoperacoes": dict(nome="OP_OPERACOES", obrig=[("OP",), ("Recurso",), ("HorasPrevistas",)],
                        rec=[("Posicao",), ("Operacao",), ("HorasApontadas",), ("DataInicio",), ("DataFim",), ("Status",)],
                        num=["HorasPrevistas", "HorasApontadas"], data=["DataInicio", "DataFim"], opcional=True),
    "recursos": dict(nome="RECURSOS", obrig=[("Recurso",)], rec=[("NomeRecurso",), ("HorasPorDia",), ("DiasPorSemana",)],
                     num=["HorasPorDia", "DiasPorSemana"], data=[], opcional=True),
    "apontamentos": dict(nome="APONTAMENTOS", obrig=[("OP",), ("Recurso",), ("Inicio", "DataInicio"), ("Minutos",)],
                         rec=[("QtdBoa",), ("QtdRefugo",), ("MinutosPadrao",), ("Fim", "DataFim"), ("Operador",)],
                         num=["Minutos", "QtdBoa", "QtdRefugo", "MinutosPadrao"], data=[], opcional=True),
    "paradas": dict(nome="PARADAS", obrig=[("Recurso",), ("Inicio", "DataInicio")], rec=[("Fim", "DataFim"), ("Motivo",), ("Minutos",)],
                    num=["Minutos"], data=[], opcional=True),
    "clientes": dict(nome="CLIENTES", obrig=[("CardCode", "CodCliente"), ("CodPlanejador",)], rec=[("NomeCliente",), ("GrupoEconomico",), ("NomePlanejador",)],
                     num=[], data=[], opcional=True),
    "usocliente": dict(nome="USO_CLIENTE", obrig=[("CardCode", "CodCliente"), ("UsoPrincipal",)], rec=[("NomeUsoPrincipal",)],
                       num=[], data=[], opcional=True),
    "fornecedores": dict(nome="FORNECEDORES", obrig=[("CodFornecedor", "CardCode"), ("NomeFornecedor", "CardName")],
                         rec=[("Email",), ("LicencaPF",), ("LicencaPC",), ("LicencaEX",), ("Ativo",)], num=[], data=["LicencaPF", "LicencaPC", "LicencaEX"], opcional=True),
    "mphomologada": dict(nome="MP_HOMOLOGADA", obrig=[("CodFornecedor",), ("Licenca",), ("ItemCode",)], rec=[], num=[], data=[], opcional=True),
    "recebimentos": dict(nome="RECEBIMENTOS", obrig=[("PedCompra",), ("ItemCode",), ("DataRecebimento",), ("Quantidade",)],
                         rec=[("Fornecedor",), ("DataPrevista",), ("PrecoUnitario",)], num=["Quantidade", "PrecoUnitario"], data=["DataPrevista", "DataRecebimento"], opcional=True),
    # WEB44 (consulta v11) — Portal de Compras pelo RFA. Valor ruim numa linha do RFA NÃO barra a carga: a linha fica bloqueada
    # e aparece na aba "Validação do RFA" para o responsável corrigir no SAP.
    "rfa": dict(nome="RFA", obrig=[("Tabela",), ("Code",), ("ItemCode",), ("CodFornecedor",)],
                rec=[("GrupoEconomico",), ("ClienteAtivo",), ("ClienteDesde",), ("Preco",), ("Moeda",), ("TamanhoEmbalagem",), ("QtdMinima",),
                     ("ItensPorUnidade",), ("UMCompra",), ("UMEstoque",), ("RefFornecedor",), ("TipoTaxa",), ("ValidadeNegociacao",)],
                num=[], data=[], opcional=True),
    "taxas": dict(nome="TAXAS", obrig=[("Moeda",), ("Data",), ("Taxa",)], rec=[], num=["Taxa"], data=["Data"], opcional=True),
    "consumo": dict(nome="CONSUMO", obrig=[("ItemCode",), ("Deposito",), ("Mes",), ("Quantidade",)], rec=[], num=["Quantidade"], data=[], opcional=True),
    "mrpbeas": dict(nome="MRP_BEAS", obrig=[("ItemCode",), ("Data",)], rec=[("Deposito",), ("Necessidade",), ("Comprar",)],
                    num=["Necessidade", "Comprar"], data=["Data"], opcional=True),
}


def lead_time_rfa(r) -> float:
    """Regra do Guilherme (04/12/2026): vale o Lead Time teórico do RFA (U_LeadTime1). Vazio ou 0 -> Lead Time (U_LeadTime)."""
    t = _num(_get(r, "LeadTimeTeorico", padrao=0))
    return t if t > 0 else _num(_get(r, "LeadTime", padrao=0))


PRECO_SIMBOLICO = 1.0 + 1e-9      # regra do Guilherme (04/12/2026): PV não pode ter R$ 1 — o preço é o da última nota


def estimar_valor_pv_simbolico(pedidos: list, faturados: list, uf_cli: dict) -> dict:
    """Linha de PV com preço unitário de R$ 1 ou menos: o valor da carteira passa a ser quantidade × último preço da nota
    (mesmo PA e mesmo CNPJ; senão o grupo no mesmo estado), marcado como estimado. Não mexe no cálculo de falta."""
    ult_cnpj, ult_grupo = {}, {}
    regs = []
    for r in faturados:
        d = _data(_get(r, "DataNF", "Data"))
        if d is None or _txt(_get(r, "Tipo")).upper().startswith("DEV"):
            continue
        q = _num(_get(r, "Quantidade", padrao=0))
        pr = _get(r, "PrecoUnitario", "Preco")
        v = _get(r, "ValorSemImpostos")
        preco = _num(pr) if pr not in (None, "") else (_num(v) / q if v not in (None, "") and q else 0.0)
        if preco <= PRECO_SIMBOLICO:
            continue
        cod = _txt(_get(r, "CodCliente"))
        regs.append((d, _txt(_get(r, "NumeroNF")), _txt(_get(r, "PA")), cod, _txt(_get(r, "GrupoEconomico")),
                     _txt(_get(r, "UF", "UFEntrega", padrao="")).upper()[:2] or uf_cli.get(cod, ""), preco))
    for d, nf, pa, cod, g, uf, preco in sorted(regs, key=lambda x: (x[0], x[1])):
        ult_cnpj[(pa, cod)] = (preco, nf, d)
        if g and uf:
            ult_grupo[(pa, g, uf)] = (preco, nf, d, cod)
    res = dict(estimados=0, sem_nota=0, exemplos=[])
    for p in pedidos:
        q = p.get("qtd_total") or 0.0
        if p.get("simulado") or q <= 0:
            continue
        pv = p.get("preco_pv")
        unit = _num(pv) if pv not in (None, "") else (p["valor"] / q if p.get("valor") else None)
        if unit is None or unit > PRECO_SIMBOLICO:
            continue
        uf = uf_cli.get(p["cod_cli"], "")
        x = ult_cnpj.get((p["pa"], p["cod_cli"]))
        origem = "última nota do mesmo CNPJ"
        if x is None and p.get("grupo") and uf:
            x = ult_grupo.get((p["pa"], p["grupo"], uf))
            origem = f"última nota do grupo em {uf}"
        res["exemplos"].append(f"{p['ped_lip']}/{p['linha']}")
        if x is None:
            p["valor_estimado"] = dict(preco=None, origem="sem nota do PA para este cliente", nota="")
            res["sem_nota"] += 1
            continue
        p["valor"] = round(x[0] * q, 2)
        p["valor_estimado"] = dict(preco=round(x[0], 6), origem=origem, nota=x[1], data=x[2].isoformat())
        res["estimados"] += 1
    return res


def conferir(conteudo: bytes, hoje: dt.date | None = None) -> dict:
    """Confere a carga SAP antes de gravar. Devolve {ok, erros, alertas, abas}: ERROS impedem a importação (aba ou
    coluna obrigatória faltando, número/data que não dá para ler); ALERTAS não impedem, mas mostram o que pode
    distorcer o cálculo (item sem cadastro, depósito desconhecido, pedido sem data, linha repetida...)."""
    hoje = hoje or dt.date.today()
    wb = _abrir_wb(conteudo)
    abas = {}
    for ws in wb.worksheets:
        if isinstance(ws, _WsMemoria):
            hdr = [_n(h) for h in ws.colunas]
            if not hdr and not ws.dados:
                abas[_n(ws.title)] = ([], [])
                continue
            mapa = {k: _n(k) for k in (ws.colunas or (list(ws.dados[0].keys()) if ws.dados else [])) if _n(k)}
            regs = [(i, {nk: r.get(k) for k, nk in mapa.items()}) for i, r in enumerate(ws.dados, start=2)
                    if r and not all(v in (None, "") for v in r.values())]
            abas[_n(ws.title)] = (hdr, regs)
            continue
        linhas = list(ws.iter_rows(values_only=True))
        if not linhas:
            abas[_n(ws.title)] = ([], [])
            continue
        hdr = [_n(h) for h in linhas[0]]
        regs = [(i, {h: v for h, v in zip(hdr, r) if h}) for i, r in enumerate(linhas[1:], start=2)
                if r is not None and not all(v in (None, "") for v in r)]
        abas[_n(ws.title)] = (hdr, regs)
    erros, alertas, resumo = [], [], {}

    def ex(lst, n=8):
        return ", ".join(str(x) for x in lst[:n]) + (f" … (+{len(lst) - n})" if len(lst) > n else "")

    for k, c in _CONTRATO.items():
        if k not in abas:
            if not c.get("opcional"):
                erros.append(f"Falta a aba {c['nome']}." + (" É o vínculo item × depósito: sem ela o portal não separa o que é estoque da "
                                                            "Lipson e o que é do cliente." if k == "itemdeposito" else ""))
            continue
        hdr, regs = abas[k]
        resumo[c["nome"]] = len(regs)
        if not regs and k in ("pedidos", "itens", "depositos", "estoque"):
            erros.append(f"A aba {c['nome']} está vazia.")
        for grupo in c["obrig"]:
            if not any(_n(x) in hdr for x in grupo):
                erros.append(f"Aba {c['nome']}: falta a coluna {' ou '.join(grupo)}.")
        for grupo in c["rec"]:
            if not any(_n(x) in hdr for x in grupo):
                alertas.append(f"Aba {c['nome']}: não veio a coluna {' ou '.join(grupo)} (o portal usa o padrão).")
        for col in c["num"]:
            ruins = []
            for i, r in regs:
                v = r.get(_n(col))
                if v in (None, ""):
                    continue
                try:
                    _num(v)
                except (TypeError, ValueError):
                    ruins.append(f"linha {i} ('{v}')")
            if ruins:
                erros.append(f"Aba {c['nome']}, coluna {col}: valor que não é número em {ex(ruins)}.")
        for col in c["data"]:
            ruins = [f"linha {i} ('{r.get(_n(col))}')" for i, r in regs if r.get(_n(col)) not in (None, "") and _data(r.get(_n(col))) is None]
            if ruins:
                erros.append(f"Aba {c['nome']}, coluna {col}: data que não dá para ler em {ex(ruins)}.")
    if erros:
        return dict(ok=False, erros=erros, alertas=alertas, abas=resumo)

    R = {k: [r for _, r in abas.get(k, ([], []))[1]] for k in _CONTRATO}
    N = {k: abas.get(k, ([], []))[1] for k in _CONTRATO}
    itens = {_txt(_get(r, "ItemCode")) for r in R["itens"]}
    deps = {_txt(_get(r, "Deposito")).upper() for r in R["depositos"]}
    grupos = {_txt(_get(r, "GrupoEconomico")) for r in R["depositos"]}
    estr = {_txt(_get(r, "Pai")) for r in R["estrutura"]}

    def sem_cad(lista, rotulo):
        falta = sorted({x for x in lista if x and x not in itens})
        if falta:
            alertas.append(f"{rotulo}: {len(falta)} código(s) sem cadastro na aba ITENS (sem descrição/UM/tipo): {ex(falta)}.")
    sem_cad([_txt(_get(r, "PA")) for r in R["pedidos"]], "PEDIDOS")
    sem_cad([_txt(_get(r, "Componente")) for r in R["estrutura"]], "ESTRUTURA")
    sem_cad([_txt(_get(r, "Componente")) for r in R["opcomponentes"]], "OP_COMPONENTES")
    sem_cad([_txt(_get(r, "ItemCode")) for r in R["compras"]], "COMPRAS")

    def dep_desc(lista, rotulo):
        falta = sorted({x for x in lista if x and x not in deps})
        if falta:
            alertas.append(f"{rotulo}: depósito(s) que não estão na aba DEPOSITOS (dono do estoque desconhecido): {ex(falta)}.")
    dep_desc([_txt(_get(r, "Codigo Depósito", "Deposito", "CodigoDeposito")).upper() for r in R["estoque"]
              if _sufixo(_txt(_get(r, "Codigo Depósito", "Deposito", "CodigoDeposito"))) in SUFIXOS_DISPONIVEIS], "ESTOQUE")
    dep_desc([_txt(_get(r, "Deposito")).upper() for r in R["compras"]], "COMPRAS")
    dep_desc([_txt(_get(r, "Deposito")).upper() for r in R["opcomponentes"]], "OP_COMPONENTES")

    g_ped = sorted({_txt(_get(r, "GrupoEconomico")) for r in R["pedidos"]} - grupos - {""})
    if g_ped:
        alertas.append(f"PEDIDOS: grupo(s) econômico(s) sem depósito na aba DEPOSITOS (nome do cliente vem de NomeCliente): {ex(g_ped)}.")
    sem_data = [f"{_txt(_get(r, 'PedLipson'))}/{_txt(_get(r, 'Linha'))} (linha {i})" for i, r in N["pedidos"]
                if _data(_get(r, "DataEntregaLinha", "DataEntregaCabecalho")) is None]
    if sem_data:
        alertas.append(f"PEDIDOS: {len(sem_data)} linha(s) sem data de entrega (ficam sem data de necessidade): {ex(sem_data)}.")
    vistos, rep = set(), []
    for i, r in N["pedidos"]:
        ch = (_txt(_get(r, "PedLipson")), _txt(_get(r, "Linha")))
        if ch in vistos:
            rep.append(f"{ch[0]}/{ch[1]} (linha {i})")
        vistos.add(ch)
    if rep:
        alertas.append(f"PEDIDOS: linha de pedido repetida (o portal usa só a primeira): {ex(rep)}.")
    vistos, rep = set(), []
    for i, r in N["opposicoes"]:
        ch = (_txt(_get(r, "OP")), _txt(_get(r, "Posicao")))
        if ch in vistos:
            rep.append(f"OP {ch[0]} pos. {ch[1]} (linha {i})")
        vistos.add(ch)
    if rep:
        alertas.append(f"OP_POSICOES: posição repetida: {ex(rep)}.")
    ops = {_txt(_get(r, "OP")) for r in R["opposicoes"]}
    orf = sorted({_txt(_get(r, "OP")) for r in R["opcomponentes"]} - ops)
    if orf:
        alertas.append(f"OP_COMPONENTES: OP(s) sem posição na aba OP_POSICOES (componentes ignorados): {ex(orf)}.")
    links_op = {_txt(_get(r, "LinkPedido")) for r in R["opposicoes"] if _txt(_get(r, "LinkPedido"))}
    pa_sem = sorted({_txt(_get(r, "PA")) for r in R["pedidos"] if _txt(_get(r, "PA")) not in estr
                     and _txt(_get(r, "LinkOP")) not in links_op})
    if pa_sem:
        alertas.append(f"PEDIDOS: PA sem estrutura e sem OP (não dá para calcular o material): {ex(pa_sem)}.")
    neg = [f"linha {i}" for i, r in N["estoque"] if _num(_get(r, "Quantidade")) < 0]
    if neg:
        alertas.append(f"ESTOQUE: quantidade negativa (ignorada) em {ex(neg)}.")
    pc_venc = [f"{_txt(_get(r, 'PedCompra'))} {_txt(_get(r, 'ItemCode'))}" for r in R["compras"]
               if (_data(_get(r, "DataEntrega")) or hoje) < hoje and _num(_get(r, "QtdAbertaUMEstoque", "QtdAbertaUMCompra")) > 0]
    if pc_venc:
        alertas.append(f"COMPRAS: {len(pc_venc)} linha(s) de pedido de compra no SAP com data de entrega já vencida e saldo em aberto — conta "
                       "todas as linhas do SAP, inclusive de insumos sem necessidade na carteira (a tela Pedidos de compra mostra só os que afetam pedidos) "
                       f"(o portal conta na data do SAP; a Programação não deixa programar contando com eles): {ex(pc_venc)}.")
    sem_lt_tab = "leadtime" not in abas
    if sem_lt_tab:
        alertas.append("Aba LEAD_TIME não veio: todos os insumos usam o lead time padrão.")
    return dict(ok=True, erros=[], alertas=alertas, abas=resumo)
