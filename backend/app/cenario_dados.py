"""Dados da carga SAP que os cenários de pedidos novos precisam e que o cálculo da carteira não guarda (03/12/2026):

* catálogo de PAs: todo PA com estrutura vigente no Beas (aba ESTRUTURA traz TODOS os itens, não só os da carteira);
* cadastro dos clientes: CNPJs (CardCode) de cada grupo econômico, planejador, estado (UF — coluna opcional da aba
  CLIENTES, vem na consulta v6) e as fábricas da Lipson em que o cliente tem depósito;
* preços faturados por PA × CNPJ (aba FATURADOS: valor sem impostos ÷ quantidade; UF da nota — coluna opcional);
* POs do cliente nos pedidos de venda abertos e faturados (aba PEDIDOS / FATURADOS);
* compra: lote mínimo e múltiplo por item (colunas opcionais da aba ITENS, consulta v6).

Lido do Excel original da carga (guardado compactado na importação) e guardado em memória por carga.
"""
from __future__ import annotations

import datetime as dt
import io
import threading
import zlib
from collections import defaultdict

import openpyxl

from . import carga_sap as cs

_cache: dict = {}
_lock = threading.Lock()
FABRICAS = {"A": "Fábrica A (depósitos A… / LA-)", "B": "Fábrica B (depósitos B… / LB-)"}


def arquivo(g) -> bytes:
    b = g.arquivo or b""
    try:
        return zlib.decompress(b)
    except zlib.error:
        return b


def dados(g) -> dict:
    with _lock:
        x = _cache.get(g.id)
    if x is not None:
        return x
    x = _ler(arquivo(g), g.data_base)
    with _lock:
        for k in [k for k in _cache if k != g.id][:-3]:
            _cache.pop(k, None)
        _cache[g.id] = x
    return x


def tipo_operacao(v) -> str:
    """OITM.U_SPS_TpOp: 1/3/4/5 = Full Service, 2/6/7/8 = Industrialização (valores da descoberta D02, 04/12/2026)."""
    t = cs._txt(v).strip()
    if t in ("1", "3", "4", "5") or t.upper().startswith("FULL"):
        return "FULL"
    if t in ("2", "6", "7", "8") or t.upper().startswith("INDUSTRIALIZA"):
        return "IND"
    return ""


def deposito_expedicao(d: dict, cod: str, filial: str, pa: str) -> tuple[str | None, str]:
    """Depósito da linha do PV (regra do Guilherme, 04/12/2026): o depósito de EXPEDIÇÃO do próprio cliente na fábrica
    escolhida — -09 para Full Service, -42 para Industrialização. Devolve (depósito, motivo se não achou)."""
    cands = [w for w in (d.get("depositos_cli") or {}).get(cod, []) if w[:1] == (filial or "")[:1] and w[-3:] in ("-09", "-42")]
    op = (d.get("itens", {}).get(pa) or {}).get("operacao", "")
    if op:
        suf = "-09" if op == "FULL" else "-42"
        w = [x for x in cands if x.endswith(suf)]
        if w:
            return w[0], ""
        return None, f"{cod} não tem depósito {suf} na fábrica {filial or '?'} ({'Full Service' if op == 'FULL' else 'Industrialização'})."
    if len(cands) == 1:
        return cands[0], ""
    if not cands:
        return None, f"{cod} não tem depósito de expedição (-09/-42) na fábrica {filial or '?'}."
    return None, f"{pa} sem tipo de operação no cadastro e {cod} tem -09 e -42 na fábrica {filial}: falta a coluna TipoOperacao (consulta v9)."


def _uf(v) -> str:
    t = cs._txt(v).upper()
    return t[:2] if len(t) >= 2 and t[:2].isalpha() else ""


def _ler(conteudo: bytes, hoje: dt.date) -> dict:
    wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    T = lambda n: cs._tabela(wb, n, obrig=False)          # noqa: E731
    itens = {}
    compra = {}
    for r in T("itens"):
        c = cs._txt(cs._get(r, "ItemCode"))
        if not c:
            continue
        itens[c] = dict(nome=cs._txt(cs._get(r, "ItemName", padrao=c)), tipo_produto=cs._txt(cs._get(r, "TipoProduto", padrao="")).upper(),
                        um=cs._txt(cs._get(r, "UMEstoque", padrao="")), operacao=tipo_operacao(cs._get(r, "TipoOperacao", padrao="")),
                        ref=cs._txt(cs._get(r, "RefCliente", padrao="")))
        lm, mu = cs._get(r, "LoteMinimoCompra", "MinOrdrQty"), cs._get(r, "MultiploCompra", "OrdrMulti")
        fc = cs._num(cs._get(r, "FatorCompra", "NumInBuy", padrao=1)) or 1.0     # unidade de compra -> unidade de estoque
        if cs._n(cs._get(r, "UMEstoque", padrao="")) in ("mi", "mh", "ml", "mil"):
            fc *= 1000.0                     # o portal calcula itens em milheiro em unidades
        lm, mu = (cs._num(lm) * fc if lm not in (None, "") else 0), (cs._num(mu) * fc if mu not in (None, "") else 0)
        if lm > 0 or mu > 0:
            compra[c] = dict(lote_minimo=lm or None, multiplo=mu or None)
    estr = defaultdict(int)
    for r in T("estrutura"):
        estr[cs._txt(cs._get(r, "Pai"))] += 1
    # depósitos de cada cliente (CardCode) e fábrica (A/B) — o cliente pode ter depósito numa fábrica só
    deps = defaultdict(set)
    dep_cods = defaultdict(set)          # depósitos de cada CNPJ (ex.: B0673-09) — depósito de expedição da linha do PV
    grupo_nome = {}
    for r in T("depositos"):
        w, p = cs._txt(cs._get(r, "Deposito")).upper(), cs._txt(cs._get(r, "CodParceiro"))
        if p and w:
            dep_cods[p].add(w)
        g, ng = cs._txt(cs._get(r, "GrupoEconomico")), cs._txt(cs._get(r, "NomeGrupo"))
        if g and ng:
            grupo_nome[g] = ng
        if p and w[:1] in FABRICAS:
            deps[p].add(w[:1])
    clientes = []
    for r in T("clientes"):
        cc = cs._txt(cs._get(r, "CardCode", "CodCliente"))
        if not cc:
            continue
        g = cs._txt(cs._get(r, "GrupoEconomico"))
        if g == cs.LIPSON:                       # WEB52: o cadastro da própria Lipson (comprador da Lipson) não é cliente
            continue
        clientes.append(dict(cod=cc, nome=cs._txt(cs._get(r, "NomeCliente", padrao=cc)), grupo=g, nome_grupo=grupo_nome.get(g) or cs._txt(cs._get(r, "NomeCliente")),
                             cnpj=cs._txt(cs._get(r, "CNPJ", "TaxId0", padrao="")), uf=_uf(cs._get(r, "UF", "UFEntrega", "Estado", padrao="")),
                             uf_cobranca=_uf(cs._get(r, "UFCobranca", padrao="")), planejador=cs._txt(cs._get(r, "NomePlanejador", padrao="")),
                             fabricas=sorted(deps.get(cc, set()))))
    # CNPJs que não estão na aba CLIENTES (a v5 só trazia quem tem planejador): os que aparecem nos pedidos, nas notas e
    # nos depósitos de parceiro também são do grupo — todos entram na divisão da PO
    vistos = {c["cod"] for c in clientes}
    nome_g = {c["grupo"]: c["nome_grupo"] for c in clientes if c["grupo"]}
    for aba in ("pedidos", "faturados"):
        for r in T(aba):
            cc, g = cs._txt(cs._get(r, "CodCliente")), cs._txt(cs._get(r, "GrupoEconomico"))
            if cc and cc not in vistos and g:
                vistos.add(cc)
                clientes.append(dict(cod=cc, nome=cs._txt(cs._get(r, "NomeCliente", padrao=cc)), grupo=g, nome_grupo=grupo_nome.get(g) or nome_g.get(g) or cs._txt(cs._get(r, "NomeCliente")),
                                     cnpj="", uf=_uf(cs._get(r, "UF", padrao="")), uf_cobranca="", planejador="", fabricas=sorted(deps.get(cc, set())), origem=aba.upper()))
    for r in T("depositos"):
        cc, g = cs._txt(cs._get(r, "CodParceiro")), cs._txt(cs._get(r, "GrupoEconomico"))
        if cc and cc not in vistos and g and g in nome_g:
            vistos.add(cc)
            clientes.append(dict(cod=cc, nome=nome_g[g] + f" ({cc})", grupo=g, nome_grupo=nome_g[g], cnpj="", uf="", uf_cobranca="", planejador="",
                                 fabricas=sorted(deps.get(cc, set())), origem="DEPOSITOS"))
    # utilização do PV = "Uso principal" do cadastro do cliente (regra do Guilherme, 04/12/2026) — aba USO_CLIENTE (opcional)
    uso = {}
    for r in T("usocliente"):
        cc = cs._txt(cs._get(r, "CardCode", "CodCliente"))
        if cc:
            uso[cc] = (cs._txt(cs._get(r, "UsoPrincipal")), cs._txt(cs._get(r, "NomeUsoPrincipal", padrao="")))
    for c in clientes:
        c["uso"], c["uso_nome"] = uso.get(c["cod"], ("", ""))
    clientes.sort(key=lambda c: (c["nome_grupo"] or "", c["cod"]))
    por_cod = {c["cod"]: c for c in clientes}
    # notas faturadas (vendas) — base do preço travado e do faturado por PO
    notas = []
    for r in T("faturados"):
        d = cs._data(cs._get(r, "DataNF", "Data"))
        if d is None or cs._txt(cs._get(r, "Tipo")).upper().startswith("DEV"):
            continue
        q = cs._num(cs._get(r, "Quantidade"))
        v = cs._get(r, "ValorSemImpostos")
        pr = cs._get(r, "PrecoUnitario", "Preco")
        preco = cs._num(pr) if pr not in (None, "") else (cs._num(v) / q if v not in (None, "") and q else None)
        cod = cs._txt(cs._get(r, "CodCliente"))
        notas.append(dict(data=d.isoformat(), numero=cs._txt(cs._get(r, "NumeroNF")), cod=cod, grupo=cs._txt(cs._get(r, "GrupoEconomico")) or (por_cod.get(cod) or {}).get("grupo", ""),
                          pa=cs._txt(cs._get(r, "PA")), qtd=q, preco=round(preco, 6) if preco else None,
                          uf=_uf(cs._get(r, "UF", "UFEntrega", padrao="")) or (por_cod.get(cod) or {}).get("uf", ""),
                          pedido=cs._txt(cs._get(r, "PedLipson")), linha=cs._txt(cs._get(r, "LinhaPedido")), po=cs._txt(cs._get(r, "POCliente", padrao=""))))
    notas.sort(key=lambda n: (n["data"], n["numero"]))
    # pedidos de venda abertos (com a PO do cliente)
    pedidos = []
    ped_po = {}
    for r in T("pedidos"):
        pa = cs._txt(cs._get(r, "PA"))
        if not pa:
            continue
        cod = cs._txt(cs._get(r, "CodCliente"))
        d = cs._data(cs._get(r, "DataEntregaLinha", "DataEntregaCabecalho"))
        x = dict(pedido=cs._txt(cs._get(r, "PedLipson")), linha=cs._txt(cs._get(r, "Linha")), ped_cli=cs._txt(cs._get(r, "PedCliente")),
                 po=cs._txt(cs._get(r, "POCliente")), cod=cod, grupo=cs._txt(cs._get(r, "GrupoEconomico")) or (por_cod.get(cod) or {}).get("grupo", ""),
                 pa=pa, descricao=cs._txt(cs._get(r, "Descricao")), quantidade=cs._num(cs._get(r, "Quantidade", "QtdAberta")),
                 aberta=cs._num(cs._get(r, "QtdAberta", "Quantidade")), entrega=d.isoformat() if d else None,
                 preco=cs._num(cs._get(r, "Preco", padrao=0)) or None,
                 volume_po=cs._num(cs._get(r, "VolumePO", "QtdPO", padrao=0)) or None, saldo_po=cs._get(r, "SaldoPO", "VolumePendentePO", padrao=None),
                 lote_minimo=cs._num(cs._get(r, "LoteMinimo", "LoteMinimoCliente", padrao=0)) or None)
        pedidos.append(x)
        ped_po[(x["pedido"], x["linha"])] = x["po"]
    for n in notas:                     # nota sem PO na aba: herda a PO da linha do pedido (quando o pedido ainda está aberto)
        if not n["po"]:
            n["po"] = ped_po.get((n["pedido"], n["linha"]), "")
    # WEB52: lote mínimo do PA por cliente — cadastrado e controlado pelo time de Custos no SAP (aba LOTE_MINIMO, bloco 28)
    lote_pa = {}
    for r in T("loteminimo"):
        pa_, gr_ = cs._txt(cs._get(r, "PA", "ItemCode")), cs._txt(cs._get(r, "GrupoEconomico", "Name"))
        v_ = cs._num(cs._get(r, "LoteMinimo", "Volume", padrao=0))
        if pa_ and gr_ and v_ > 0:
            lote_pa[f"{gr_}|{pa_}"] = v_
            if grupo_nome.get(gr_):
                lote_pa[f"{grupo_nome[gr_]}|{pa_}"] = v_
    for k_, ng_ in list(grupo_nome.items()):          # o "Name" do cabeçalho pode ser o nome do grupo: liga ao código
        for kk in [x for x in list(lote_pa) if x.split("|")[0] == ng_]:
            lote_pa.setdefault(f"{k_}|{kk.split('|')[1]}", lote_pa[kk])
    # WEB52: PAs de cada cliente (carteira e notas) — a lista do Posso atender começa por eles
    pas_grupo = defaultdict(set)
    for x_ in pedidos:
        if x_.get("grupo") and x_.get("pa"):
            pas_grupo[x_["grupo"]].add(x_["pa"])
    for n_ in notas:
        if n_.get("grupo") and n_.get("pa"):
            pas_grupo[n_["grupo"]].add(n_["pa"])
    pas = []
    for p, n in estr.items():
        if p.startswith("PA"):
            it = itens.get(p, {})
            pas.append(dict(pa=p, descricao=it.get("nome") or p, tipo_produto=it.get("tipo_produto", ""), componentes=n, ref=it.get("ref", "")))
    pas.sort(key=lambda x: x["pa"])
    tem_uf = any(c["uf"] for c in clientes)
    return dict(pas=pas, itens=itens, compra=compra, clientes=clientes, notas=notas, pedidos=pedidos, tem_uf=tem_uf,
                lote_minimo_pa=lote_pa, tem_lote_minimo_sap=bool(lote_pa), pas_grupo={k: sorted(v) for k, v in pas_grupo.items()},
                depositos_cli={k: sorted(v) for k, v in dep_cods.items()},
                tem_lote_compra=bool(compra), tem_volume_po=any(p["volume_po"] for p in pedidos), hoje=hoje.isoformat())


# ------------------------------------------------------------------ PO do cliente × PA
def pos_por_pa(d: dict, manuais: dict) -> dict:
    """{(grupo, po, pa): {...}} — volume da PO para o PA (da carga quando o campo existir; senão o informado pelo
    planejador), lote mínimo, o que já está em pedido de venda (aberto) e faturado de linhas que não estão mais abertas,
    e as linhas. manuais = {(grupo, po, pa) -> PoCliente}; uma PO informada sem PA vale para (grupo, po, "")."""
    out = {}
    abertas = set()
    for p in d["pedidos"]:
        if not p["po"]:
            continue
        k = (p["grupo"], p["po"], p["pa"])
        x = out.setdefault(k, dict(grupo=p["grupo"], po=p["po"], pa=p["pa"], descricao=p["descricao"], em_pedido=0.0, aberto=0.0, faturado=0.0, cnpjs=set(),
                                   pedidos=[], volume_carga=None, saldo_carga=None, lote_minimo_carga=None, ultima_entrega=None))
        x["em_pedido"] += p["quantidade"]
        x["aberto"] += p["aberta"]
        x["cnpjs"].add(p["cod"])
        x["pedidos"].append(dict(pedido=p["pedido"], linha=p["linha"], cod=p["cod"], quantidade=p["quantidade"], aberta=p["aberta"], entrega=p["entrega"]))
        x["volume_carga"] = p["volume_po"] or x["volume_carga"]
        x["saldo_carga"] = float(p["saldo_po"]) if p["saldo_po"] not in (None, "") else x["saldo_carga"]
        x["lote_minimo_carga"] = p["lote_minimo"] or x["lote_minimo_carga"]
        x["ultima_entrega"] = max(x["ultima_entrega"] or "", p["entrega"] or "") or None
        abertas.add((p["pedido"], p["linha"]))
    for n in d["notas"]:
        if n["po"] and (n["pedido"], n["linha"]) not in abertas:
            x = out.setdefault((n["grupo"], n["po"], n["pa"]), dict(grupo=n["grupo"], po=n["po"], pa=n["pa"], descricao="", em_pedido=0.0, aberto=0.0, faturado=0.0,
                                                                    cnpjs=set(), pedidos=[], volume_carga=None, saldo_carga=None, lote_minimo_carga=None, ultima_entrega=None))
            x["faturado"] += n["qtd"]
            x["cnpjs"].add(n["cod"])
    for (g, po, pa), m in manuais.items():
        if pa and (g, po, pa) not in out:
            out[(g, po, pa)] = dict(grupo=g, po=po, pa=pa, descricao="", em_pedido=0.0, aberto=0.0, faturado=0.0, cnpjs=set(), pedidos=[], volume_carga=None,
                                    saldo_carga=None, lote_minimo_carga=None, ultima_entrega=None)
    for k, x in out.items():
        m = manuais.get(k) or manuais.get((k[0], k[1], ""))
        x["volume"] = x["volume_carga"] or (m.volume if m else None)
        x["origem_volume"] = "SAP" if x["volume_carga"] else ("informado pelo planejador" if m and m.volume else "")
        lm_sap = (d.get("lote_minimo_pa") or {}).get(f"{k[0]}|{k[2]}")
        x["lote_minimo"] = lm_sap or x["lote_minimo_carga"]          # WEB52: só do SAP (o informado à mão não vale mais)
        x["origem_lote"] = "SAP (Custos)" if lm_sap else ("pedido do SAP" if x["lote_minimo_carga"] else "")
        x["lancado"] = round(x["em_pedido"] + x["faturado"], 6)
        x["saldo"] = x["saldo_carga"] if x["saldo_carga"] is not None else (round(x["volume"] - x["lancado"], 6) if x["volume"] else None)
        x["observacao"] = m.observacao if m else ""
        x["cnpjs"] = sorted(x["cnpjs"])
    return out


# ------------------------------------------------------------------ preço travado
def preco(d: dict, pa: str, cod: str, precos_custos: dict) -> dict:
    """Regra confirmada pelo Guilherme (03/12/2026):
    1) última nota do mesmo PA para o MESMO CNPJ;
    2) senão, última nota do PA para outro CNPJ do grupo NO MESMO ESTADO;
    3) senão, Custos define o preço daquele estado (tabela precos_custos).
    R$ 0 e R$ 1 nunca valem. Com histórico o planejador não digita preço.
    precos_custos = {(pa, uf, grupo) -> {preco, quando, por}} (grupo "" = qualquer cliente)."""
    cli = next((c for c in d["clientes"] if c["cod"] == cod), None) or dict(cod=cod, grupo="", uf="", nome=cod)
    uf = cli.get("uf") or ""
    validas = [n for n in d["notas"] if n["pa"] == pa and n["preco"] and n["preco"] > 1]
    mesmo = [n for n in validas if n["cod"] == cod]
    if mesmo:
        n = mesmo[-1]
        return dict(preco=n["preco"], origem="ÚLTIMA NOTA DO MESMO CNPJ", nota=n["numero"], data=n["data"], uf=uf, travado=True, pendente=False)
    grupo = [n for n in validas if n["grupo"] and n["grupo"] == cli.get("grupo")]
    if grupo and uf:
        mesmo_uf = [n for n in grupo if n["uf"] == uf]
        if mesmo_uf:
            n = mesmo_uf[-1]
            return dict(preco=n["preco"], origem=f"ÚLTIMA NOTA DO GRUPO EM {uf} ({n['cod']})", nota=n["numero"], data=n["data"], uf=uf, travado=True, pendente=False)
    c = precos_custos.get((pa, uf, cli.get("grupo") or "")) or precos_custos.get((pa, uf, ""))
    if c and uf:
        return dict(preco=c["preco"], origem=f"CUSTOS ({uf})", nota="", data=c["quando"], uf=uf, travado=True, pendente=False, por=c.get("por", ""))
    if not uf:      # PROVISÓRIO enquanto a carga não traz a UF do CNPJ: vale o último preço de Custos do PA para o cliente (com o estado que Custos escolheu)
        cands = [(v["quando"], k[1], v) for k, v in precos_custos.items() if k[0] == pa and k[2] in (cli.get("grupo") or "", "")]
        if cands:
            _q, uf_c, v = max(cands, key=lambda x: x[0])
            return dict(preco=v["preco"], origem=f"CUSTOS ({uf_c} — estado do CNPJ a confirmar)", nota="", data=v["quando"], uf=uf_c, travado=True, pendente=False, por=v.get("por", ""))
    ref = grupo[-1] if grupo else None          # referência só do próprio grupo (o planejador não vê preço de outro cliente)
    if not uf:
        motivo = "Estado (UF) do CNPJ ainda não vem na carga — falta a consulta v6 da TI. Preço a confirmar."
    elif grupo:
        motivo = f"O grupo nunca faturou este PA em {uf}: Custos precisa informar o preço deste estado."
    else:
        motivo = "PA sem nota faturada para este cliente: Custos precisa informar o preço."
    return dict(preco=None, origem="AGUARDANDO CUSTOS", nota="", data=None, uf=uf, travado=False, pendente=True, motivo=motivo,
                referencia=dict(preco=ref["preco"], cod=ref["cod"], uf=ref["uf"], nota=ref["numero"], data=ref["data"]) if ref else None)


def preco_valido(v) -> bool:
    import math
    try:
        f = float(v)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f) and 1.0 + 1e-9 < f <= 1e6


# ------------------------------------------------------------------ compra: lote mínimo e múltiplo
def arredonda_compra(q: float, regra: dict | None) -> tuple[float, str]:
    if not regra or q <= 0:
        return q, ""
    lm, mu = regra.get("lote_minimo") or 0, regra.get("multiplo") or 0
    r, txt = q, []
    if mu and mu > 0:
        import math
        r = math.ceil(r / mu - 1e-9) * mu
        txt.append(f"múltiplo de {mu:,.0f}".replace(",", "."))
    if lm and r < lm:
        r = lm
        txt.append(f"lote mínimo {lm:,.0f}".replace(",", "."))
    return r, (" · ".join(txt) if r != q else "")
