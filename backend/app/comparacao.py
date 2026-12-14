"""Comparação entre duas importações do MESMO cliente (tela HISTÓRICO / COMPARAÇÃO).

Ideia: as duas importações são recalculadas com as MESMAS decisões e ajustes de PC
atuais do cliente (servico.montar em cada uma). Assim, toda diferença no resultado
vem dos DADOS importados (PCs, disponível, necessidade, PDV) e da data base.

Saída (dict):
  de / para              -> cabeçalho de cada importação
  mudancas_entrada       -> o que mudou nos dados (pcs, disponivel, pdv, necessidade, pas, data_base)
  mudancas_resultado     -> por PA: situação, previsão, atraso, insumos em falta (antes x depois) + classificação
  causas                 -> por PA que mudou: insumos que mudaram + mudanças de entrada ligadas + frases
  impactados_por_mudanca -> o inverso: cada mudança de entrada e os PAs que ela afetou
  resumo                 -> contagens e frases principais
"""
from __future__ import annotations

import copy
import datetime as _dt

from .motor.core import SEM_PREVISAO, Entrada, Resultado, calcular, ddmmaaaa, parse_detalhes, serial_to_date

TOL = 1e-6

# gravidade da situação do PA (maior = pior); PAs fora da conta ficam neutros (0)
GRAVIDADE = {
    "NO PRAZO": 0, "PRODUZIDO": 0, "PRODUZINDO": 0, "REPROVADO": 0,
    "COMPRAR - AINDA DÁ TEMPO": 1, "ATRASA - AGUARDA PC": 2, "FALTA COMPRAR - ATRASA": 3,
    "FALTA COMPRAR - SEM PREVISÃO": 4, "SEM DATA": 5,
}


# ordem em que as causas aparecem na frase (mais diretas primeiro)
PRIORIDADE_CAUSA = {"PC": 0, "DISPONIVEL": 1, "NECESSIDADE": 2, "PA_ENTROU": 3, "PA_SAIU": 3, "PDV": 4}


# ================================================================ formatação (pt-BR)
def br(v, casas: int = 4) -> str:
    """Número no formato brasileiro, sem zeros inúteis: 1234.5 -> '1.234,5'; 20000 -> '20.000'."""
    if v is None:
        return "—"
    v = round(float(v), casas)
    s = f"{v:,.{casas}f}".rstrip("0").rstrip(".")
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def dt_br(n) -> str:
    """Serial Excel -> dd/mm/aaaa (ou textos para os casos especiais)."""
    if n is None or n == 0:
        return "sem data"
    if isinstance(n, str):
        return n.lower()
    if n >= SEM_PREVISAO:
        return "sem previsão"
    return ddmmaaaa(n)


def _iso(n):
    from .motor.core import serial_to_date
    if n is None or isinstance(n, str):
        return n
    d = serial_to_date(n)
    return d.isoformat() if d else None


def _desc(txt, n=30):
    txt = (txt or "").strip()
    if " [estoque " in txt:                          # tira o "[estoque DONO]" ANTES de cortar (cortado no meio, a limpeza da tela comia o resto da frase)
        txt = txt[:txt.find(" [estoque ")].strip()
    return txt if len(txt) <= n else txt[:n].rstrip() + "…"


def _dias(n) -> str:
    return f"{n} dia" + ("" if abs(n) == 1 else "s")


# ================================================================ extração dos dados de entrada
def _pcs_sap(ent: Entrada) -> dict[tuple, dict]:
    """PCs como vieram do SAP (antes dos ajustes do portal), por (código, número).
    Mesma regra do motor: 1 texto por código|depósito, até 10 PCs por código."""
    textos: dict[str, list[str]] = {}
    vistos = set()
    for g in ent.geral:
        textos.setdefault(g.codigo, [])
        if (g.codigo, g.deposito) in vistos:
            continue
        vistos.add((g.codigo, g.deposito))
        if g.detalhes_compras:
            textos[g.codigo].append(str(g.detalhes_compras))
    out: dict[tuple, dict] = {}
    for cod, lst in textos.items():
        for qtd, num, data in parse_detalhes(", ".join(lst))[:10]:
            k = (cod, num)
            if k in out:            # mesmo PC em dois depósitos: soma e fica com a 1ª data
                out[k]["qtd"] += qtd
                out[k]["data"] = min(out[k]["data"], data)
            else:
                out[k] = dict(qtd=qtd, data=data)
    return out


def _info_insumos(ent: Entrada) -> dict[str, dict]:
    """código -> descrição, UM e disponível (somado por depósito, como no motor)."""
    out, vistos = {}, set()
    for g in ent.geral:
        d = out.setdefault(g.codigo, dict(descricao=g.descricao, um=g.um, disponivel=0.0))
        if (g.codigo, g.deposito) not in vistos:
            vistos.add((g.codigo, g.deposito))
            d["disponivel"] += float(g.disponivel or 0)
    return out


def _chave_pedido(p) -> str:
    return "" if p in (None, "") else str(p)


def _pdv_por_chave(ent: Entrada) -> dict[tuple, list]:
    """(pa, pedido) -> linhas do PDV em ordem de entrega."""
    out: dict[tuple, list] = {}
    for p in ent.pdv:
        out.setdefault((p.pa, _chave_pedido(p.pedido)), []).append(p)
    for v in out.values():
        v.sort(key=lambda p: (p.entrega or 0, p.quantidade))
    return out


# ================================================================ casamento de PAs entre A e B
def _casar_pas(res_a: Resultado, res_b: Resultado, ids_a, ids_b) -> tuple[list, list, list]:
    """Casa os PAs da carteira A com os da B.
    1º por (PA, pedido do cliente), ocorrências na ordem; 2º os que sobraram só pelo PA
    (ex.: 'antes tinha pedido e agora não tem'). Devolve (pares, só_em_A, só_em_B)."""
    def grupos(res, chave):
        g: dict = {}
        for c in sorted(res.carteira, key=lambda c: c.ordem):
            g.setdefault(chave(c), []).append(c)
        return g

    k1 = lambda c: (c.pa, _chave_pedido(c.pedido_cliente))
    ga, gb = grupos(res_a, k1), grupos(res_b, k1)
    pares, sobra_a, sobra_b = [], [], []
    for k in list(ga) + [k for k in gb if k not in ga]:
        la, lb = ga.get(k, []), gb.get(k, [])
        n = min(len(la), len(lb))
        pares += list(zip(la[:n], lb[:n]))
        sobra_a += la[n:]
        sobra_b += lb[n:]
    # 2ª rodada: só pelo código do PA
    so_a, so_b = [], list(sobra_b)
    for ca in sobra_a:
        cb = next((x for x in so_b if x.pa == ca.pa), None)
        if cb is None:
            so_a.append(ca)
        else:
            so_b.remove(cb)
            pares.append((ca, cb))
    return pares, so_a, so_b


def _rotulo(c) -> str:
    ped = _chave_pedido(c.pedido_cliente)
    return f"{c.pa} (pedido {ped})" if ped else f"{c.pa} (sem pedido)"


def _chave_pa(c) -> str:
    """Identificador estável do PA na comparação (para o JSON)."""
    return f"{c.pa}|{_chave_pedido(c.pedido_cliente)}|{c.ordem}"


# ================================================================ visão por PA × insumo
def _insumos_do_pa(res: Resultado) -> dict[int, dict[str, dict]]:
    """ordem PA -> código -> {necessidade, falta, comprar, chega, status} (agregado por código)."""
    out: dict[int, dict[str, dict]] = {}
    for c in res.calc:
        d = out.setdefault(c.pa_linha.ordem, {}).setdefault(
            c.g.codigo, dict(necessidade=0.0, falta=0.0, comprar=0.0, chega=0, status=[]))
        d["necessidade"] += float(c.g.necessidade or 0)
        d["falta"] += c.n
        d["comprar"] += c.ae
        d["chega"] = max(d["chega"], c.af)
        if c.status not in d["status"]:
            d["status"].append(c.status)
    for m in out.values():
        for d in m.values():
            d["status"] = " / ".join(d["status"])
    return out


def _estado_pa(c) -> dict:
    return dict(situacao=c.situacao, previsao=c.previsao, atraso=c.atraso, insumos_em_falta=c.insumos_em_falta,
                entrega=c.entrega, entrega_pdv=c.entrega_pdv, quantidade=c.qtde,
                pedido=_chave_pedido(c.pedido_cliente),
                decisao=dict(data_manual=c.decisao.data_manual, prioridade=c.decisao.prioridade,
                             situacao=c.decisao.situacao, lt_producao=c.decisao.lt_producao))


def _gravidade(e: dict) -> tuple:
    sev = GRAVIDADE.get(e["situacao"], 0)
    atraso = e["atraso"] if e["atraso"] is not None else (10 ** 6 if sev >= 4 else 0)
    return (atraso, sev, e["insumos_em_falta"])


def _classifica(ea: dict, eb: dict) -> str:
    ga, gb = _gravidade(ea), _gravidade(eb)
    if gb > ga:
        return "PIOROU"
    if gb < ga:
        return "MELHOROU"
    if (ea["previsao"], ea["situacao"]) != (eb["previsao"], eb["situacao"]):
        return "MUDOU"     # ex.: previsão e entrega andaram juntas (mesmo atraso)
    return "SEM MUDANÇA"


# ================================================================ simulação "uma mudança por vez"
MAX_SIMULACOES = 200   # acima disso, as mudanças restantes usam só a ligação por insumo (heurística)


def _peca_pc(qtd: float, num: str, data: int) -> str:
    """Monta a peça no formato da procedure: 'QTD-NUM-DD/MM/AAAA' (ponto decimal)."""
    d = serial_to_date(data)
    return f"{qtd:.3f}-{num}-{d.strftime('%d/%m/')}{d.year}"


def _aplicar(ent_a: Entrada, ent_b: Entrada, spec: tuple) -> Entrada:
    """Cópia de A com UMA mudança de B aplicada (as demais ficam como em A)."""
    tipo = spec[0]
    novo = copy.copy(ent_a)
    if tipo == "DATA_BASE":
        novo.hoje = ent_b.hoje
        return novo
    if tipo == "PDV":
        _, pa, ped, i = spec
        def lista(ent):
            return sorted([p for p in ent.pdv if p.pa == pa and _chave_pedido(p.pedido) == ped],
                          key=lambda p: (p.entrega or 0, p.quantidade))
        la, lb = lista(ent_a), lista(ent_b)
        pdv = [p for p in ent_a.pdv if not (i < len(la) and p is la[i])]
        if i < len(lb):
            pdv.append(lb[i])
        novo.pdv = pdv
        return novo
    cod = spec[1]
    linhas = [g for g in ent_a.geral if g.codigo == cod]
    if not linhas:
        return novo
    dep0 = linhas[0].deposito
    geral = []
    if tipo == "PC":
        _, _, num, depois = spec      # depois = (qtd, data) em B, ou None se sumiu
        vistos, pecas = set(), []
        for g in linhas:
            if (g.codigo, g.deposito) not in vistos:
                vistos.add((g.codigo, g.deposito))
                if g.detalhes_compras:
                    pecas += [x.strip() for x in str(g.detalhes_compras).replace(", ", "|").split("|") if x.strip()]
        alvo = [k for k, x in enumerate(pecas) if x.split("-")[1:2] == [num]]
        if depois is None:
            pecas = [x for k, x in enumerate(pecas) if k not in alvo]
        elif alvo:
            pecas[alvo[0]] = _peca_pc(depois[0], num, depois[1])
            pecas = [x for k, x in enumerate(pecas) if k not in alvo[1:]]
        else:
            pecas.append(_peca_pc(depois[0], num, depois[1]))
        texto = ", ".join(pecas)
        for g in ent_a.geral:
            if g.codigo == cod:
                g = copy.copy(g)
                g.detalhes_compras = texto if g.deposito == dep0 else ""
            geral.append(g)
    elif tipo == "DISPONIVEL":
        total = spec[2]
        for g in ent_a.geral:
            if g.codigo == cod:
                g = copy.copy(g)
                g.disponivel = total if g.deposito == dep0 else 0.0
            geral.append(g)
    else:
        return novo
    novo.geral = geral
    return novo


def _simular(ent_a: Entrada, res_a: Resultado, ent_b: Entrada, specs: dict) -> dict[str, dict[int, str]]:
    """Para cada mudança: recalcula A com SÓ ela aplicada e devolve {id: {ordem_A: PIOROU/MELHOROU/MUDOU}}."""
    base = {c.ordem: _estado_pa(c) for c in res_a.carteira}
    out = {}
    for mid, spec in list(specs.items())[:MAX_SIMULACOES]:
        try:
            res = calcular(_aplicar(ent_a, ent_b, spec))
        except Exception:        # simulação é auxiliar: se falhar, fica a heurística
            continue
        efeitos = {}
        for c in res.carteira:
            ea, ex = base.get(c.ordem), _estado_pa(c)
            if ea is None:
                continue
            if (ea["situacao"], ea["previsao"], ea["insumos_em_falta"]) != (ex["situacao"], ex["previsao"], ex["insumos_em_falta"]):
                efeitos[c.ordem] = _classifica(ea, ex)
        out[mid] = efeitos
    return out


# ================================================================ comparação principal (pura)
def comparar_entradas(ent_a: Entrada, res_a: Resultado, ids_a: dict,
                      ent_b: Entrada, res_b: Resultado, ids_b: dict) -> dict:
    """Compara duas carteiras já calculadas. Função pura (sem banco) — testável."""
    info_a, info_b = _info_insumos(ent_a), _info_insumos(ent_b)
    info = {**info_a, **info_b}

    def nome_ins(cod):
        i = info.get(cod, {})
        return f"{cod} ({_desc(i.get('descricao'))})"

    def um(cod):
        return info.get(cod, {}).get("um", "")

    specs: dict[str, tuple] = {}       # id -> como aplicar a mudança sozinha sobre A (simulação)
    mudancas: list[dict] = []          # todas as mudanças de entrada (com id)
    por_insumo: dict[str, list] = {}   # código -> ids de mudança de entrada nesse insumo
    por_id: dict[str, dict] = {}

    def add(m: dict, cod: str | None = None):
        mudancas.append(m)
        por_id[m["id"]] = m
        if cod:
            por_insumo.setdefault(cod, []).append(m["id"])

    # ---------------------------------------------------------- data base
    data_base = None
    if ent_a.hoje != ent_b.hoje:
        data_base = dict(de=_iso(ent_a.hoje), para=_iso(ent_b.hoje),
                         texto=f"A data base passou de {dt_br(ent_a.hoje)} para {dt_br(ent_b.hoje)}.")

    delta_base = ent_b.hoje - ent_a.hoje
    if data_base:
        data_base["id"] = "DATA_BASE"
        data_base["tipo"] = "DATA_BASE"
        add(dict(data_base, texto=f"a data base passou de {dt_br(ent_a.hoje)} para {dt_br(ent_b.hoje)} "
                                  f"(compra pedida hoje pelo lead time chega {_dias(abs(delta_base))} "
                                  f"{'depois' if delta_base > 0 else 'antes'})"))
        specs["DATA_BASE"] = ("DATA_BASE",)

    # ---------------------------------------------------------- PCs (como vieram do SAP)
    pa_, pb_ = _pcs_sap(ent_a), _pcs_sap(ent_b)
    pcs = []
    for k in sorted(set(pa_) | set(pb_)):
        cod, num = k
        a, b = pa_.get(k), pb_.get(k)
        base = dict(codigo=cod, descricao=info.get(cod, {}).get("descricao", ""), um=um(cod), numero=num)
        if a and not b:
            m = dict(base, id=f"PC|{cod}|{num}", tipo="PC", mudanca="SUMIU", qtd_de=a["qtd"], qtd_para=None,
                     data_de=_iso(a["data"]), data_para=None,
                     texto=f"o PC {num} do insumo {nome_ins(cod)} ({br(a['qtd'])} {um(cod)} para {dt_br(a['data'])}) "
                           f"saiu da lista: pode ter sido recebido ou cancelado")
        elif b and not a:
            m = dict(base, id=f"PC|{cod}|{num}", tipo="PC", mudanca="NOVO", qtd_de=None, qtd_para=b["qtd"],
                     data_de=None, data_para=_iso(b["data"]),
                     texto=f"entrou o PC {num} do insumo {nome_ins(cod)}: {br(b['qtd'])} {um(cod)} para {dt_br(b['data'])}")
        else:
            partes = []
            if abs(a["qtd"] - b["qtd"]) > TOL:
                verbo = "caiu" if b["qtd"] < a["qtd"] else "subiu"
                partes.append(("QUANTIDADE", f"{verbo} de {br(a['qtd'])} para {br(b['qtd'])} {um(cod)}"))
            if a["data"] != b["data"]:
                verbo = "foi adiado" if b["data"] > a["data"] else "foi antecipado"
                partes.append(("DATA", f"{verbo} de {dt_br(a['data'])} para {dt_br(b['data'])}"))
            if not partes:
                continue
            m = dict(base, id=f"PC|{cod}|{num}", tipo="PC", mudanca=" + ".join(p[0] for p in partes),
                     qtd_de=a["qtd"], qtd_para=b["qtd"], data_de=_iso(a["data"]), data_para=_iso(b["data"]),
                     texto=f"o PC {num} do insumo {nome_ins(cod)} " + " e ".join(p[1] for p in partes))
        pcs.append(m)
        add(m, cod)
        specs[m["id"]] = ("PC", cod, num, (b["qtd"], b["data"]) if b else None)

    # ---------------------------------------------------------- disponível
    disponivel = []
    for cod in sorted(set(info_a) | set(info_b)):
        da = info_a.get(cod, {}).get("disponivel")
        db_ = info_b.get(cod, {}).get("disponivel")
        if da is None or db_ is None or abs(da - db_) <= TOL:
            continue      # insumo que entrou/saiu é tratado em "necessidade"
        verbo = "caiu" if db_ < da else "subiu"
        m = dict(id=f"DISP|{cod}", tipo="DISPONIVEL", codigo=cod, descricao=info[cod]["descricao"], um=um(cod),
                 de=da, para=db_, diferenca=db_ - da,
                 texto=f"o disponível do insumo {nome_ins(cod)} {verbo} de {br(da)} para {br(db_)} {um(cod)}")
        disponivel.append(m)
        add(m, cod)
        specs[m["id"]] = ("DISPONIVEL", cod, db_)

    # PC que saiu da lista e o disponível do mesmo insumo subiu (≥ metade do PC): foi RECEBIDO
    sub = {m["codigo"]: m["diferenca"] for m in disponivel if (m.get("diferenca") or 0) > 0}
    for m in pcs:
        if m.get("mudanca") == "SUMIU" and m.get("qtd_de") and sub.get(m["codigo"], 0) >= 0.5 * m["qtd_de"]:
            m["recebido"] = True
            m["texto"] = m["texto"].replace("saiu da lista: pode ter sido recebido ou cancelado",
                                            f"foi recebido (o disponível do insumo subiu {br(sub[m['codigo']])} {um(m['codigo'])})")

    # ---------------------------------------------------------- PDV
    pdv = []
    pdv_a, pdv_b = _pdv_por_chave(ent_a), _pdv_por_chave(ent_b)
    pdv_por_pa: dict[str, list] = {}      # pa -> ids de mudança do PDV
    for k in sorted(set(pdv_a) | set(pdv_b)):
        pa, ped = k
        la, lb = pdv_a.get(k, []), pdv_b.get(k, [])
        rot = f"{pa} (pedido {ped})" if ped else f"{pa} (sem pedido)"
        for i in range(max(len(la), len(lb))):
            a = la[i] if i < len(la) else None
            b = lb[i] if i < len(lb) else None
            mid = f"PDV|{pa}|{ped}|{i + 1}"
            base = dict(id=mid, tipo="PDV", pa=pa, pedido=ped, descricao=(a or b).descricao)
            if a and not b:
                m = dict(base, mudanca="SAIU", entrega_de=_iso(a.entrega), entrega_para=None,
                         qtd_de=a.quantidade, qtd_para=None,
                         texto=f"o pedido do {rot} ({br(a.quantidade)} un. para {dt_br(a.entrega)}) saiu da carteira de pedidos de venda")
            elif b and not a:
                m = dict(base, mudanca="NOVO", entrega_de=None, entrega_para=_iso(b.entrega),
                         qtd_de=None, qtd_para=b.quantidade,
                         texto=f"entrou na carteira (pedido de venda) o pedido do {rot}: {br(b.quantidade)} un. para {dt_br(b.entrega)}")
            else:
                partes = []
                if (a.entrega or 0) != (b.entrega or 0):
                    verbo = "foi adiada" if (b.entrega or 0) > (a.entrega or 0) else "foi antecipada"
                    partes.append(("DATA", f"a entrega {verbo} de {dt_br(a.entrega)} para {dt_br(b.entrega)}"))
                if abs(a.quantidade - b.quantidade) > TOL:
                    partes.append(("QUANTIDADE", f"a quantidade mudou de {br(a.quantidade)} para {br(b.quantidade)}"))
                if not partes:
                    continue
                m = dict(base, mudanca=" + ".join(p[0] for p in partes), entrega_de=_iso(a.entrega),
                         entrega_para=_iso(b.entrega), qtd_de=a.quantidade, qtd_para=b.quantidade,
                         texto=f"no pedido de venda do {rot}, " + " e ".join(p[1] for p in partes))
            pdv.append(m)
            add(m)
            specs[mid] = ("PDV", pa, ped, i)
            pdv_por_pa.setdefault(pa, []).append(mid)

    # ---------------------------------------------------------- casamento de PAs
    pares, so_a, so_b = _casar_pas(res_a, res_b, ids_a, ids_b)
    ins_a, ins_b = _insumos_do_pa(res_a), _insumos_do_pa(res_b)

    # ---------------------------------------------------------- necessidade (PAs na GERAL e PA × insumo)
    pas_entraram = [dict(pa=c.pa, pedido=_chave_pedido(c.pedido_cliente), descricao=c.descricao, quantidade=c.qtde,
                         entrega=_iso(c.entrega_pdv)) for c in so_b]
    pas_sairam = [dict(pa=c.pa, pedido=_chave_pedido(c.pedido_cliente), descricao=c.descricao, quantidade=c.qtde,
                       entrega=_iso(c.entrega_pdv)) for c in so_a]
    for c in so_b:
        m = dict(id=f"PA_NOVO|{_chave_pa(c)}", tipo="PA_ENTROU", pa=c.pa, pedido=_chave_pedido(c.pedido_cliente),
                 texto=f"o PA {_rotulo(c)} entrou na carteira ({br(c.qtde)} un., entrega {dt_br(c.entrega)}) "
                       f"e passou a consumir os mesmos insumos")
        add(m)
        for cod in ins_b.get(c.ordem, {}):
            por_insumo.setdefault(cod, []).append(m["id"])
    for c in so_a:
        m = dict(id=f"PA_SAIU|{_chave_pa(c)}", tipo="PA_SAIU", pa=c.pa, pedido=_chave_pedido(c.pedido_cliente),
                 texto=f"o PA {_rotulo(c)} saiu da carteira e liberou os insumos que usava")
        add(m)
        for cod in ins_a.get(c.ordem, {}):
            por_insumo.setdefault(cod, []).append(m["id"])

    # PDV de OUTROS PAs que usam o insumo também explica (concorrência pelo mesmo saldo)
    usa: dict[str, set] = {}
    for mapa, res in ((ins_a, res_a), (ins_b, res_b)):
        for c in res.carteira:
            for cod in mapa.get(c.ordem, {}):
                usa.setdefault(c.pa, set()).add(cod)
    for m in pdv:
        for cod in usa.get(m["pa"], ()):
            por_insumo.setdefault(cod, []).append(m["id"])

    nec_por_pa = []
    for ca, cb in pares:
        ma, mb = ins_a.get(ca.ordem, {}), ins_b.get(cb.ordem, {})
        itens = []
        for cod in sorted(set(ma) | set(mb)):
            na = ma.get(cod, {}).get("necessidade", 0.0)
            nb = mb.get(cod, {}).get("necessidade", 0.0)
            if abs(na - nb) > TOL:
                itens.append(dict(codigo=cod, descricao=info.get(cod, {}).get("descricao", ""), um=um(cod), de=na, para=nb,
                                  mudanca="NOVO INSUMO" if cod not in ma else ("SAIU INSUMO" if cod not in mb else "QUANTIDADE")))
        if itens:
            nec_por_pa.append(dict(pa=cb.pa, pedido=_chave_pedido(cb.pedido_cliente), chave=_chave_pa(cb), itens=itens))
    # necessidade total por insumo (todas as linhas da GERAL) — mostra a "concorrência"
    tot_a, tot_b = {}, {}
    for g in ent_a.geral:
        tot_a[g.codigo] = tot_a.get(g.codigo, 0.0) + float(g.necessidade or 0)
    for g in ent_b.geral:
        tot_b[g.codigo] = tot_b.get(g.codigo, 0.0) + float(g.necessidade or 0)
    nec_insumo = []
    for cod in sorted(set(tot_a) | set(tot_b)):
        a, b = tot_a.get(cod, 0.0), tot_b.get(cod, 0.0)
        if abs(a - b) <= TOL:
            continue
        verbo = "subiu" if b > a else "caiu"
        m = dict(id=f"NEC|{cod}", tipo="NECESSIDADE", codigo=cod, descricao=info.get(cod, {}).get("descricao", ""),
                 um=um(cod), de=a, para=b,
                 texto=f"a necessidade total da carteira para o insumo {nome_ins(cod)} {verbo} de {br(a)} para {br(b)} {um(cod)}")
        nec_insumo.append(m)
        add(m, cod)

    # ---------------------------------------------------------- simulação (uma mudança por vez sobre A)
    simul = _simular(ent_a, res_a, ent_b, specs)

    # ---------------------------------------------------------- resultado por PA
    resultado = []
    causas = []
    afetados: dict[str, list] = {}     # id de mudança -> PAs afetados

    def liga(mid, pa_txt):
        lst = afetados.setdefault(mid, [])
        if pa_txt not in lst:
            lst.append(pa_txt)

    for ca, cb in pares:
        ea, eb = _estado_pa(ca), _estado_pa(cb)
        cls = _classifica(ea, eb)
        ma, mb = ins_a.get(ca.ordem, {}), ins_b.get(cb.ordem, {})
        # insumos cujo status/falta/data de chegada mudou para este PA
        ins_mud = []
        for cod in sorted(set(ma) | set(mb)):
            a, b = ma.get(cod), mb.get(cod)
            if a and b and abs(a["falta"] - b["falta"]) <= TOL and a["status"] == b["status"] and a["chega"] == b["chega"]:
                continue
            # mudou só a data de chegada da compra, no mesmo tanto que andou a data base -> efeito da data base
            so_data_base = bool(a and b and delta_base and abs(a["falta"] - b["falta"]) <= TOL
                                and abs(a["comprar"] - b["comprar"]) <= TOL and a["status"] == b["status"]
                                and a["chega"] < SEM_PREVISAO and b["chega"] - a["chega"] == delta_base)
            ins_mud.append(dict(codigo=cod, descricao=info.get(cod, {}).get("descricao", ""), um=um(cod),
                                status_de=a["status"] if a else None, status_para=b["status"] if b else None,
                                falta_de=a["falta"] if a else None, falta_para=b["falta"] if b else None,
                                chega_de=_iso(a["chega"]) if a and a["chega"] else None,
                                chega_para=_iso(b["chega"]) if b and b["chega"] else None,
                                so_data_base=so_data_base))
        item = dict(pa=cb.pa, descricao=cb.descricao, chave=_chave_pa(cb), pedido_de=ea["pedido"], pedido_para=eb["pedido"],
                    classificacao=cls,
                    situacao_de=ea["situacao"], situacao_para=eb["situacao"],
                    previsao_de=_iso(ea["previsao"]), previsao_para=_iso(eb["previsao"]),
                    atraso_de=ea["atraso"], atraso_para=eb["atraso"],
                    entrega_de=_iso(ea["entrega"]), entrega_para=_iso(eb["entrega"]),
                    insumos_em_falta_de=ea["insumos_em_falta"], insumos_em_falta_para=eb["insumos_em_falta"],
                    insumos_mudaram=len(ins_mud))
        resultado.append(item)
        if cls == "SEM MUDANÇA":
            continue

        # ---- causas (1º): simulação — mudanças que, SOZINHAS, alteram o resultado deste PA
        sim = [(mid, ef[ca.ordem]) for mid, ef in simul.items() if ca.ordem in ef]
        if sim:
            mesma = [m for m, e in sim if e == cls or cls == "MUDOU"]
            contra = [m for m, e in sim if m not in mesma]
            chave_ord = lambda m: PRIORIDADE_CAUSA.get(por_id[m]["tipo"], 9)
            mesma.sort(key=chave_ord)
            contra.sort(key=chave_ord)
            extras = []
            if ea["decisao"] != eb["decisao"]:
                extras.append("a decisão do planejador para este PA não é a mesma nas duas importações "
                              "(ela está gravada para a data de entrega anterior do pedido; confira as decisões pendentes)")
            motivos = [por_id[m]["texto"] for m in mesma] + extras
            if not motivos:
                motivos = ["a combinação das mudanças abaixo"]
            frase = _frase_pa(cb, ea, eb, cls, motivos)
            if contra:
                frase = frase[:-1] + "; em compensação " + "; ".join(por_id[m]["texto"] for m in contra[:2]) + \
                    (" ajudou" if len(contra) == 1 else " ajudaram") + "."
            for mid in mesma + contra:
                liga(mid, cb.pa if not eb["pedido"] else f"{cb.pa} (pedido {eb['pedido']})")
            causas.append(dict(pa=cb.pa, descricao=cb.descricao, chave=_chave_pa(cb), classificacao=cls, metodo="SIMULADO",
                               insumos=ins_mud, mudancas=mesma, compensacoes=contra, outras=extras, frase=frase))
            continue

        # ---- causas (2º, se a simulação não isolou): mudanças ligadas aos insumos que mudaram (provável)
        ligadas: list[str] = []
        for im in ins_mud:
            if im["so_data_base"]:
                continue
            for mid in por_insumo.get(im["codigo"], []):
                if mid not in ligadas and mid in simul and mid != "DATA_BASE":
                    continue     # já simulada sozinha e não mexeu neste PA: não é causa isolada
                if mid not in ligadas:
                    ligadas.append(mid)
        # mudanças de PDV deste PA/pedido (ou do pedido antigo, se mudou) são causa "própria"
        proprias = [m for m in pdv_por_pa.get(cb.pa, []) if por_id[m]["pedido"] in (ea["pedido"], eb["pedido"])]
        ligadas = [m for m in ligadas if m not in proprias]
        ligadas.sort(key=lambda m: PRIORIDADE_CAUSA.get(por_id[m]["tipo"], 9))   # estável: mantém ordem dentro do tipo
        extras = []
        if ea["pedido"] != eb["pedido"]:
            extras.append(f"o pedido do cliente mudou de {ea['pedido'] or 'sem pedido'} para {eb['pedido'] or 'sem pedido'}")
        if ea["decisao"] != eb["decisao"]:
            extras.append("a decisão do planejador para este PA não é a mesma nas duas importações "
                          "(ela está gravada para a data de entrega anterior do pedido; confira as decisões pendentes)")
        if abs(ea["quantidade"] - eb["quantidade"]) > TOL:
            extras.append(f"a quantidade do PA mudou de {br(ea['quantidade'])} para {br(eb['quantidade'])}")
        if ea["entrega"] != eb["entrega"] and not proprias:
            extras.append(f"a entrega considerada mudou de {dt_br(ea['entrega'])} para {dt_br(eb['entrega'])}")
        if not ligadas and not proprias and not extras and ins_mud:
            extras.append("a combinação de mudanças nos insumos que este PA disputa com outros PAs "
                          "(nenhuma delas, sozinha, explica a diferença)")

        frase = _frase_pa(cb, ea, eb, cls, [por_id[m]["texto"] for m in proprias + ligadas] + extras)
        for mid in proprias + ligadas:
            liga(mid, cb.pa if not eb["pedido"] else f"{cb.pa} (pedido {eb['pedido']})")
        causas.append(dict(pa=cb.pa, descricao=cb.descricao, chave=_chave_pa(cb), classificacao=cls, metodo="PROVAVEL",
                           insumos=ins_mud, mudancas=proprias + ligadas, compensacoes=[], outras=extras, frase=frase))

    for c in so_b:
        e = _estado_pa(c)
        resultado.append(dict(pa=c.pa, descricao=c.descricao, chave=_chave_pa(c), pedido_de=None, pedido_para=e["pedido"],
                              classificacao="NOVO", situacao_de=None, situacao_para=e["situacao"],
                              previsao_de=None, previsao_para=_iso(e["previsao"]), atraso_de=None, atraso_para=e["atraso"],
                              entrega_de=None, entrega_para=_iso(e["entrega"]),
                              insumos_em_falta_de=None, insumos_em_falta_para=e["insumos_em_falta"], insumos_mudaram=0))
        causas.append(dict(pa=c.pa, descricao=c.descricao, chave=_chave_pa(c), classificacao="NOVO", metodo="DIRETO", insumos=[], compensacoes=[],
                           mudancas=[f"PA_NOVO|{_chave_pa(c)}"], outras=[],
                           frase=f"{_rotulo(c)}: entrou na carteira — situação {e['situacao']}"
                                 + (f", previsão {dt_br(e['previsao'])}." if e["previsao"] else ".")))
    for c in so_a:
        e = _estado_pa(c)
        resultado.append(dict(pa=c.pa, descricao=c.descricao, chave=_chave_pa(c), pedido_de=e["pedido"], pedido_para=None,
                              classificacao="SAIU", situacao_de=e["situacao"], situacao_para=None,
                              previsao_de=_iso(e["previsao"]), previsao_para=None, atraso_de=e["atraso"], atraso_para=None,
                              entrega_de=_iso(e["entrega"]), entrega_para=None,
                              insumos_em_falta_de=e["insumos_em_falta"], insumos_em_falta_para=None, insumos_mudaram=0))
        causas.append(dict(pa=c.pa, descricao=c.descricao, chave=_chave_pa(c), classificacao="SAIU", metodo="DIRETO", insumos=[], compensacoes=[],
                           mudancas=[f"PA_SAIU|{_chave_pa(c)}"], outras=[],
                           frase=f"{_rotulo(c)}: saiu da carteira (não veio na GERAL da nova importação)."))

    ordem_cls = {"PIOROU": 0, "NOVO": 1, "MELHOROU": 2, "MUDOU": 3, "SAIU": 4, "SEM MUDANÇA": 5}
    resultado.sort(key=lambda r: (ordem_cls[r["classificacao"]], -(r["atraso_para"] or 0), r["pa"]))
    causas.sort(key=lambda r: (ordem_cls[r["classificacao"]], r["pa"]))

    # ---------------------------------------------------------- impactados por mudança (o inverso)
    impactados = []
    for m in mudancas:
        pas = afetados.get(m["id"], [])
        if not pas and m["tipo"] in ("PA_ENTROU", "PA_SAIU"):
            continue
        impactados.append(dict(id=m["id"], tipo=m["tipo"], texto=m["texto"], pas=pas, qtd_pas=len(pas)))
    impactados.sort(key=lambda x: -x["qtd_pas"])

    # ---------------------------------------------------------- resumo
    cont = {k: sum(1 for r in resultado if r["classificacao"] == k) for k in ordem_cls}
    frases = []
    if data_base:
        frases.append(data_base["texto"])
    frases.append(f"{cont['PIOROU']} PA(s) pioraram, {cont['MELHOROU']} melhoraram, {cont['NOVO']} entraram e "
                  f"{cont['SAIU']} saíram da carteira; {cont['SEM MUDANÇA']} sem mudança.")
    n_pc = {t: sum(1 for p in pcs if t in p["mudanca"]) for t in ("NOVO", "SUMIU", "QUANTIDADE", "DATA")}
    if pcs:
        n_rec = sum(1 for m in pcs if m.get("recebido"))
        frases.append(f"Pedidos de compra: {n_pc['NOVO']} novo(s), {n_pc['SUMIU']} saíram da lista ({n_rec} recebido(s); "
                      f"{n_pc['SUMIU'] - n_rec} cancelado(s) ou sem entrada no estoque), "
                      f"{n_pc['QUANTIDADE']} com quantidade alterada e {n_pc['DATA']} com data alterada.")
    for x in [i for i in impactados if i["qtd_pas"]][:2]:
        frases.append(f"Maior impacto: {x['texto']} — afetou {x['qtd_pas']} PA(s).")
    piores = [c for c in causas if c["classificacao"] == "PIOROU"]
    if piores:
        frases.append(piores[0]["frase"])

    return dict(
        mudancas_entrada=dict(data_base=data_base, pcs=pcs, disponivel=disponivel, pdv=pdv,
                              necessidade=dict(pas_entraram=pas_entraram, pas_sairam=pas_sairam,
                                               por_pa=nec_por_pa, por_insumo=nec_insumo)),
        mudancas_resultado=resultado,
        causas=causas,
        impactados_por_mudanca=impactados,
        resumo=dict(pas=cont, pcs=n_pc, pcs_total=len(pcs), disponivel=len(disponivel), pdv=len(pdv),
                    necessidade_insumos=len(nec_insumo), pas_entraram=len(so_b), pas_sairam=len(so_a),
                    frases=frases[:5]),
    )


def _frase_pa(cb, ea, eb, cls, motivos: list[str]) -> str:
    """Frase em português simples: o que mudou no PA + porquê."""
    o_que = []
    if ea["previsao"] != eb["previsao"]:
        o_que.append(f"previsão passou de {dt_br(ea['previsao'])} para {dt_br(eb['previsao'])}")
    if ea["situacao"] != eb["situacao"]:
        o_que.append(f"situação passou de {ea['situacao']} para {eb['situacao']}")
    if not o_que and ea["atraso"] != eb["atraso"]:
        o_que.append(f"atraso passou de {_dias(ea['atraso'] or 0)} para {_dias(eb['atraso'] or 0)}")
    if ea["insumos_em_falta"] != eb["insumos_em_falta"]:
        o_que.append(f"insumos em falta passaram de {ea['insumos_em_falta']} para {eb['insumos_em_falta']}")
    rot = cb.pa if not eb["pedido"] else f"{cb.pa} (pedido {eb['pedido']})"
    txt = f"{rot}: " + "; ".join(o_que or ["resultado mudou"])
    if motivos:
        mostra = motivos[:4]
        txt += " porque " + "; ".join(mostra)
        if len(motivos) > 4:
            txt += f" (e mais {len(motivos) - 4} mudança(s))"
    return txt + "."


# ================================================================ com banco
def _ser_iso(t):
    import datetime as _d
    from .motor.core import date_to_serial
    return date_to_serial(_d.date.fromisoformat(str(t)[:10]))


def comparar(imp_antiga, imp_nova, s) -> dict:
    """Recalcula as duas importações com as decisões/ajustes ATUAIS do cliente e compara."""
    from . import servico
    ent_a, ids_a, _ = servico.montar(imp_antiga, s)
    ent_b, ids_b, _ = servico.montar(imp_nova, s)
    out = comparar_entradas(ent_a, calcular(ent_a), ids_a, ent_b, calcular(ent_b), ids_b)
    try:                                             # PV que saiu do PDV e tem nota na carga nova: FATURADO
        _g, e_b, _c = servico.base_da_carga(imp_nova, s)
        notas = e_b.get("faturados_nf") or []
        for m in (out.get("mudancas_entrada") or {}).get("pdv") or []:
            if m.get("mudanca") != "SAIU":
                continue
            cli = (m.get("pedido") or "").split(" · ")[0] if " · " in (m.get("pedido") or "") else ""
            cand = [n for n in notas if n.get("tipo") == "VENDA" and n.get("pa") == m.get("pa") and (not cli or n.get("cliente") == cli)
                    and (n.get("data") or "") >= (imp_antiga.data_base - _dt.timedelta(days=3)).isoformat()]
            # 1º a nota da mesma entrega; senão (nota sem a data de entrega do pedido) a nota do PA/cliente depois da carga anterior
            nf = next((n for n in cand if (n.get("entrega") or "")[:10] == (m.get("entrega_de") or "")[:10]), None) or \
                next((n for n in cand if not n.get("entrega")), None)
            if nf:
                m["faturado"] = dict(nota=nf.get("numero"), data=nf.get("data"))
                m["texto"] = m["texto"].replace("saiu da carteira de pedidos de venda", f"foi FATURADO na NF {nf.get('numero')} de {dt_br(_ser_iso(nf.get('data')))}")
    except Exception:                                # noqa: BLE001
        pass
    cab = lambda i: dict(id=i.id, data_base=i.data_base.isoformat(), criado_em=i.criado_em.isoformat(timespec="minutes"),
                         usuario=i.usuario.nome if i.usuario else None, arquivo=i.arquivo_nome)
    return dict(de=cab(imp_antiga), para=cab(imp_nova), **out)
