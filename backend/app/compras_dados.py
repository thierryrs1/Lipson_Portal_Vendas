"""PORTAL DE COMPRAS — dados de compra lidos da carga SAP (abas opcionais; nada disso mexe no cálculo do motor).

* FORNECEDORES  — CodFornecedor, NomeFornecedor, Email, EmailCopia, LicencaPF/PC/EX (vencimento), GrupoEconomico, Ativo.
                  (consulta v10, BLOCO 22: OCRD CardType 'S', U_SPS_ContPF/PC/EX, E_Mail, U_SPS_GrpEcon, frozenFor)
* MP_HOMOLOGADA — CodFornecedor, Licenca (PF/PC/EX), ItemCode — MP autorizada por licença do fornecedor
                  (botão "MP Homologada" do cadastro do PN; nomes das tabelas a confirmar com a TI — BLOCO 23).
* ITENS         — MPControlada (U_SPS_MP_CONT), FornecedorPadrao (OITM.CardCode), LoteMinimoCompra (MinOrdrQty),
                  MultiploCompra (OrdrMulti), FatorCompra (NumInBuy), UMCompra (BuyUnitMsr).
* COMPRAS       — PCs em aberto com código do fornecedor, preço e DataPedido (lançamento).
* RECEBIMENTOS  — histórico de recebimento (prevista × recebida, preço) → pontualidade e último preço.
* CLIENTES      — CodPlanejador (Titular do PV), LimiteCredito, SaldoAberto, LicencaPF/PC/EX (só avisos do PV).
* RFA           — (v11) negociações de compra: RFA da Lipson (@ASPS_PLS, botão "Regra de Preço" do item) e RFA de cada cliente
                  (@ASPS_PLC, botão RFA do cadastro do cliente). Vale o RFA do cadastro MAIS ANTIGO ATIVO do grupo econômico.
* TAXAS         — (v11) câmbio que o SAP já guarda (ORTT): Moeda, Data, Taxa.
* CONSUMO       — (v11) baixa dos insumos nas OPs por mês e depósito (consumo médio).
* MRP_BEAS      — (v11, a confirmar com a SPS) o que o MRP do Beas / portal da SPS manda comprar — tela de comparação.
* ITENS         — (v11) UMVenda / ItensPorUnidadeVenda (aviso de unidade no pedido de venda).

Sem a aba, o portal segue: sem licença cadastrada = "conferir no SAP" (a trava do SAP continua valendo na gravação).
"""
from __future__ import annotations

import datetime as dt
import io
import threading
from collections import defaultdict

import openpyxl

from . import carga_sap as cs
from . import cenario_dados as cd

_cache: dict = {}
_lock = threading.Lock()
LICENCAS = ("PF", "PC", "EX")
NOME_LIC = dict(PF="Polícia Federal", PC="Polícia Civil", EX="Exército")


def _d(v):
    d = cs._data(v)
    return d.isoformat() if d else None


def _numv(v):
    """Número do RFA: vazio = None (diferente de zero — 'sem preço' é erro de cadastro)."""
    if v in (None, ""):
        return None
    try:
        return cs._num(v)
    except Exception:                                  # noqa: BLE001
        return None


def licencas_item(v) -> list[str]:
    """OITM.U_SPS_MP_CONT: Nenhum, PF, PC, EX, PF+PC, PF+EX, PC+EX, Todos (um insumo pode exigir mais de uma licença)."""
    t = cs._txt(v).upper().replace(" ", "")
    if not t or t in ("NENHUM", "N", "NAO", "NÃO", "0", "NONE"):
        return []
    if t in ("TODOS", "TODAS", "T"):
        return list(LICENCAS)
    return [x for x in LICENCAS if x in t]


def dados(g) -> dict:
    with _lock:
        x = _cache.get(g.id)
    if x is not None:
        return x
    x = _ler(cd.arquivo(g))
    with _lock:
        for k in [k for k in _cache if k != g.id][:-3]:
            _cache.pop(k, None)
        _cache[g.id] = x
    return x


def _ler(conteudo: bytes) -> dict:
    if not conteudo:
        return dict(fornecedores={}, homologada={}, tem_homologada=False, tem_fornecedores=False, itens={}, pcs=[], recebimentos=[], clientes={},
                    rfa_lipson={}, rfa_cliente={}, tem_rfa=False, taxas={}, tem_taxas=False, consumo={}, tem_consumo=False, mrp_beas=[],
                    tem_mrp_beas=False, dep_grupo={})
    wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    T = lambda n: cs._tabela(wb, n, obrig=False)          # noqa: E731
    forn = {}
    abas = {cs._n(n) for n in wb.sheetnames}
    for r in T("fornecedores"):
        c = cs._txt(cs._get(r, "CodFornecedor", "CardCode"))
        if not c:
            continue
        at = cs._txt(cs._get(r, "Ativo", padrao="S")).upper()
        forn[c] = dict(cod=c, nome=cs._txt(cs._get(r, "NomeFornecedor", "CardName", padrao=c)),
                       email=cs._txt(cs._get(r, "Email", "E_Mail", padrao="")), email_copia=cs._txt(cs._get(r, "EmailCopia", padrao="")),
                       licencas={l: _d(cs._get(r, f"Licenca{l}", f"U_SPS_Cont{l}")) for l in LICENCAS},
                       grupo=cs._txt(cs._get(r, "GrupoEconomico", padrao="")), ativo=not at.startswith("N"))
    homolog = defaultdict(set)
    for r in T("mphomologada"):
        c, l, i = cs._txt(cs._get(r, "CodFornecedor")), cs._txt(cs._get(r, "Licenca")).upper(), cs._txt(cs._get(r, "ItemCode"))
        if c and l and i:
            homolog[(c, l[:2])].add(i)
    itens = {}
    for r in T("itens"):
        c = cs._txt(cs._get(r, "ItemCode"))
        if not c:
            continue
        mil = cs._n(cs._get(r, "UMEstoque", padrao="")) in ("mi", "mh", "ml", "mil")
        itens[c] = dict(nome=cs._txt(cs._get(r, "ItemName", padrao=c)), licencas=licencas_item(cs._get(r, "MPControlada", "U_SPS_MP_CONT", padrao="")),
                        controlada_txt=cs._txt(cs._get(r, "MPControlada", padrao="")),
                        forn_padrao=cs._txt(cs._get(r, "FornecedorPadrao", "CardCode", padrao="")),
                        fator=(cs._num(cs._get(r, "FatorCompra", "NumInBuy", padrao=1)) or 1.0), mil=mil,
                        um_compra=cs._txt(cs._get(r, "UMCompra", "BuyUnitMsr", padrao="")), um=cs._txt(cs._get(r, "UMEstoque", padrao="")))
    pcs = []
    for r in T("compras"):
        item = cs._txt(cs._get(r, "ItemCode"))
        if not item:
            continue
        pcs.append(dict(numero=cs._txt(cs._get(r, "PedCompra")), linha=cs._txt(cs._get(r, "Linha")), item=item,
                        cod_fornecedor=cs._txt(cs._get(r, "CodFornecedor", padrao="")), fornecedor=cs._txt(cs._get(r, "Fornecedor", padrao="")),
                        deposito=cs._txt(cs._get(r, "Deposito")).upper(), entrega=_d(cs._get(r, "DataEntrega")),
                        data_pedido=_d(cs._get(r, "DataPedido", "DocDate", padrao=None)),
                        preco=cs._num(cs._get(r, "PrecoUnitario", padrao=0)) or None, origem=cs._txt(cs._get(r, "Origem", padrao="")),
                        # WEB52 (contratos): quantidade pedida e em aberto na unidade de estoque
                        qtd_aberta=cs._num(cs._get(r, "QtdAbertaUMEstoque", padrao=0)),
                        qtd_pedida=(cs._num(cs._get(r, "QtdPedidaUMEstoque", padrao=0)) or
                                    cs._num(cs._get(r, "QtdPedidaUMCompra", padrao=0)) * ((itens.get(item) or {}).get("fator") or 1.0) or
                                    cs._num(cs._get(r, "QtdAbertaUMEstoque", padrao=0)))))
    rec = []
    for r in T("recebimentos"):
        dr = _d(cs._get(r, "DataRecebimento"))
        if not dr:
            continue
        rec.append(dict(numero=cs._txt(cs._get(r, "PedCompra")), item=cs._txt(cs._get(r, "ItemCode")),
                        cod_fornecedor=cs._txt(cs._get(r, "CodFornecedor", padrao="")), fornecedor=cs._txt(cs._get(r, "Fornecedor", padrao="")),
                        prevista=_d(cs._get(r, "DataPrevista")), recebida=dr, qtd=cs._num(cs._get(r, "Quantidade")),
                        preco=cs._num(cs._get(r, "PrecoUnitario", padrao=0)) or None))
    # ---- WEB44: RFA (negociações), câmbio, consumo, MRP do Beas, unidades de venda e dono de cada depósito
    for r in T("itens"):
        c = cs._txt(cs._get(r, "ItemCode"))
        if c in itens:
            fv = cs._get(r, "ItensPorUnidadeVenda", "NumInSale", padrao=None)
            itens[c].update(um_venda=cs._txt(cs._get(r, "UMVenda", "SalUnitMsr", padrao="")),
                            fator_venda=(cs._num(fv) if fv not in (None, "") else None))
    rfa_l, rfa_c = defaultdict(list), {}
    for r in T("rfa"):
        item = cs._txt(cs._get(r, "ItemCode", "U_ItemCode", padrao=""))
        tab = cs._txt(cs._get(r, "Tabela", padrao="")).upper()
        code = cs._txt(cs._get(r, "Code", padrao=""))
        if not tab:
            continue
        neg = dict(tabela=tab, code=code, linha=cs._txt(cs._get(r, "Linha", "LineId", padrao="")), item=item,
                   ref_cliente=cs._txt(cs._get(r, "RefCliente", padrao="")),
                   cod_forn=cs._txt(cs._get(r, "CodFornecedor", padrao="")), nome_forn=cs._txt(cs._get(r, "NomeFornecedor", padrao="")),
                   ref_forn=cs._txt(cs._get(r, "RefFornecedor", padrao="")), desc_forn=cs._txt(cs._get(r, "DescFornecedor", padrao="")),
                   fabricante=cs._txt(cs._get(r, "Fabricante", padrao="")), moeda=(cs._txt(cs._get(r, "Moeda", padrao="R$")) or "R$").upper(),
                   preco=_numv(cs._get(r, "Preco", padrao=None)), emb=_numv(cs._get(r, "TamanhoEmbalagem", padrao=None)),
                   minimo=_numv(cs._get(r, "QtdMinima", padrao=None)), um_compra=cs._txt(cs._get(r, "UMCompra", padrao="")).upper(),
                   um_estoque=cs._txt(cs._get(r, "UMEstoque", padrao="")).upper(), fator=_numv(cs._get(r, "ItensPorUnidade", padrao=None)),
                   lt=_numv(cs._get(r, "LeadTime", padrao=None)), lt_teo=_numv(cs._get(r, "LeadTimeTeorico", padrao=None)),
                   cond=cs._txt(cs._get(r, "CondPagamento", padrao="")), frete=cs._txt(cs._get(r, "Frete", padrao="")),
                   contato=cs._txt(cs._get(r, "Contato", padrao="")), validade=_d(cs._get(r, "ValidadeNegociacao", padrao=None)),
                   tipo_taxa=cs._txt(cs._get(r, "TipoTaxa", padrao="")))
        if tab.startswith("LIP"):
            if item:
                rfa_l[item].append(neg)
        else:
            g = cs._txt(cs._get(r, "GrupoEconomico", padrao=""))
            reg = rfa_c.setdefault(g, {}).setdefault(code, dict(code=code, cod_cliente=cs._txt(cs._get(r, "CodCliente", padrao="")),
                                                                 ativo=not cs._txt(cs._get(r, "ClienteAtivo", padrao="Y")).upper().startswith("N"),
                                                                 desde=_d(cs._get(r, "ClienteDesde", padrao=None)), grupo=g,
                                                                 valido_de=_d(cs._get(r, "ValidoDe", padrao=None)),
                                                                 valido_ate=_d(cs._get(r, "ValidoAte", padrao=None)), linhas=defaultdict(list)))
            if item:
                reg["linhas"][item].append(neg)
    taxas = defaultdict(list)
    for r in T("taxas"):
        m, d_, v = cs._txt(cs._get(r, "Moeda", padrao="")).upper(), _d(cs._get(r, "Data", padrao=None)), _numv(cs._get(r, "Taxa", padrao=None))
        if m and d_ and v:
            taxas[m].append((d_, v))
    for m in taxas:
        taxas[m].sort()
    dep_grupo = {}
    for r in T("depositos"):
        w = cs._txt(cs._get(r, "Deposito", padrao="")).upper()
        if w:
            dep_grupo[w] = (cs._txt(cs._get(r, "GrupoEconomico", padrao="")), cs._txt(cs._get(r, "NomeGrupo", padrao="")))
    consumo = defaultdict(lambda: defaultdict(float))
    for r in T("consumo"):
        it, w = cs._txt(cs._get(r, "ItemCode", padrao="")), cs._txt(cs._get(r, "Deposito", padrao="")).upper()
        mes = str(cs._get(r, "Mes", padrao="") or "")[:7]
        q = _numv(cs._get(r, "Quantidade", padrao=None)) or 0.0
        if not it or not mes or abs(q) <= 1e-12:      # v12: linha negativa = cancelamento/devolução da OP (desconta)
            continue
        g = (dep_grupo.get(w) or ("", ""))[0] or (cs.LIPSON if w.startswith("L") else "")
        consumo[f"{it}|{g}"][mes] += q
    mrp_beas = []
    for r in T("mrpbeas"):
        it = cs._txt(cs._get(r, "ItemCode", padrao=""))
        if it:
            mrp_beas.append(dict(item=it, deposito=cs._txt(cs._get(r, "Deposito", padrao="")).upper(), data=_d(cs._get(r, "Data", padrao=None)),
                                 necessidade=_numv(cs._get(r, "Necessidade", padrao=None)) or 0.0, comprar=_numv(cs._get(r, "Comprar", padrao=None)) or 0.0))
    extra = dict(rfa_lipson=dict(rfa_l), rfa_cliente={g: {k: dict(r_, linhas=dict(r_["linhas"])) for k, r_ in v.items()} for g, v in rfa_c.items()}, tem_rfa="rfa" in abas, taxas=dict(taxas),
                 tem_taxas="taxas" in abas, consumo={k: {m: max(0.0, q) for m, q in v.items()} for k, v in consumo.items()}, tem_consumo="consumo" in abas,
                 mrp_beas=mrp_beas, tem_mrp_beas="mrpbeas" in abas, dep_grupo=dep_grupo)
    clientes = {}
    for r in T("clientes"):
        c = cs._txt(cs._get(r, "CardCode", "CodCliente"))
        if not c:
            continue
        lim, sal = cs._get(r, "LimiteCredito", "CreditLine", padrao=None), cs._get(r, "SaldoAberto", "Balance", padrao=None)
        clientes[c] = dict(cod=c, nome=cs._txt(cs._get(r, "NomeCliente", padrao=c)), planejador_cod=cs._txt(cs._get(r, "CodPlanejador", padrao="")),
                           planejador=cs._txt(cs._get(r, "NomePlanejador", padrao="")),
                           limite=cs._num(lim) if lim not in (None, "") else None, saldo=cs._num(sal) if sal not in (None, "") else None,
                           licencas={l: _d(cs._get(r, f"Licenca{l}", padrao=None)) for l in LICENCAS})
    # nomes de fornecedor vistos nos PCs/recebimentos que não estão na aba FORNECEDORES (cadastro mínimo, sem e-mail)
    for x in pcs + rec:
        c = x["cod_fornecedor"]
        if c and len(c) > 1 and c not in forn:
            forn[c] = dict(cod=c, nome=x["fornecedor"] or c, email="", email_copia="", licencas={l: None for l in LICENCAS}, grupo="", ativo=True,
                           sem_cadastro=True)
    return dict(fornecedores=forn, homologada={f"{k[0]}|{k[1]}": sorted(v) for k, v in homolog.items()}, tem_homologada="mphomologada" in abas,
                tem_fornecedores="fornecedores" in abas, itens=itens, pcs=pcs, recebimentos=rec, clientes=clientes, **extra)


def checa_licenca(d: dict, item: str, cod_forn: str, hoje: str) -> dict:
    """Regra do Guilherme (05/12/2026): insumo controlado só sai no PC se o fornecedor tiver CADA licença que o insumo exige
    em dia e o insumo estiver na MP homologada daquela licença. Devolve {ok, bloqueia, exige, texto, detalhes}."""
    it = (d.get("itens") or {}).get(item) or {}
    exige = it.get("licencas") or []
    if not exige:
        return dict(ok=True, bloqueia=False, exige=[], texto="Não é controlado.", detalhes=[])
    f = (d.get("fornecedores") or {}).get(cod_forn) or {}
    det, bloq = [], False
    for l in exige:
        venc = (f.get("licencas") or {}).get(l)
        nome = f"{l} ({NOME_LIC[l]})"
        if not venc:
            det.append(f"{nome}: o fornecedor não tem a licença cadastrada")
            bloq = True
        elif venc < hoje:
            det.append(f"{nome}: licença vencida em {venc[8:10]}/{venc[5:7]}/{venc[:4]}")
            bloq = True
        elif d.get("tem_homologada") and item not in (d.get("homologada") or {}).get(f"{cod_forn}|{l}", []):
            det.append(f"{nome}: o insumo não está na lista de MP homologada do fornecedor")
            bloq = True
        elif not d.get("tem_homologada"):
            det.append(f"{nome}: licença em dia até {venc[8:10]}/{venc[5:7]}/{venc[:4]} — a lista de MP homologada não veio na carga (o SAP confere ao gravar)")
        else:
            det.append(f"{nome}: em dia até {venc[8:10]}/{venc[5:7]}/{venc[:4]} e homologado")
    txt = ("BLOQUEADO — " if bloq else "Liberado — ") + "; ".join(det)
    return dict(ok=not bloq, bloqueia=bloq, exige=exige, texto=txt, detalhes=det)


def pontualidade(d: dict) -> dict:
    """Por fornecedor: recebimentos, % no prazo (até 2 dias de atraso), atraso médio e último recebimento."""
    acc = defaultdict(list)
    for r in d.get("recebimentos") or []:
        if r.get("prevista") and r.get("recebida"):
            acc[r["cod_fornecedor"] or r["fornecedor"]].append((dt.date.fromisoformat(r["recebida"]) - dt.date.fromisoformat(r["prevista"])).days)
    out = {}
    for k, v in acc.items():
        no_prazo = sum(1 for x in v if x <= 2)
        out[k] = dict(recebimentos=len(v), no_prazo_pct=round(100.0 * no_prazo / len(v), 1), atraso_medio=round(sum(max(0, x) for x in v) / len(v), 1))
    return out


def historico_item(d: dict, item: str) -> list[dict]:
    """Compras do item (PCs em aberto + recebidos), mais recentes primeiro — base do 'último fornecedor' e do preço."""
    h = []
    for p in d.get("pcs") or []:
        if p["item"] == item:
            h.append(dict(tipo="PC em aberto", numero=p["numero"], cod_fornecedor=p["cod_fornecedor"], fornecedor=p["fornecedor"],
                          data=p.get("data_pedido") or p.get("entrega"), entrega=p.get("entrega"), preco=p.get("preco")))
    for r in d.get("recebimentos") or []:
        if r["item"] == item:
            h.append(dict(tipo="Recebido", numero=r["numero"], cod_fornecedor=r["cod_fornecedor"], fornecedor=r["fornecedor"],
                          data=r["recebida"], entrega=r["recebida"], preco=r.get("preco")))
    h.sort(key=lambda x: x.get("data") or "", reverse=True)
    return h
