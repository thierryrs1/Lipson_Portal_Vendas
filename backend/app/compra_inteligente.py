"""WEB44 — Sugestão de compra inteligente (Portal de Compras e Ações de compra usam a MESMA conta).

Regras do Guilherme (05–08/12/2026):
* A negociação vem do RFA: estoque da Lipson → RFA da Lipson ("Regra de Preço" do item, @ASPS_PLS); estoque do cliente
  (FULL) → RFA do cliente, o do cadastro MAIS ANTIGO ATIVO do grupo econômico (@ASPS_PLC). Industrialização (IND) não
  compra: é o PC de envio do cliente.
* Item sem negociação válida no RFA não pode ser comprado. Negociação sem preço, sem referência do fornecedor, com mínimo
  que não é múltiplo da embalagem, embalagem/mínimo/itens por unidade vazios ou moeda estrangeira sem tipo de taxa fica
  BLOQUEADA (aparece na Validação do RFA para o responsável corrigir).
* Quanto comprar: sobe até a quantidade mínima e arredonda para cima pelo múltiplo da embalagem, na UNIDADE DE COMPRA;
  converte para a unidade de estoque pelos "itens por unidade" da negociação escolhida (é ali que está a densidade).
* A sobra do lote de um mês cobre o mês seguinte (Ações de compra mês a mês com a sobra levada adiante).
* Preço na moeda do RFA + estimativa em R$ pela taxa da negociação (0 = real, 1 = PTAX do dia anterior, 2 = média do mês
  anterior) — só para comparar; o PC vai na moeda do RFA com o tipo de taxa (POR1.U_SPS_PTAX).
* Dois cenários: o NECESSÁRIO (menor custo para a demanda firme, menor sobra) e, quando compensa, COMPRAR PARA MAIS MESES
  (negociação melhor numa embalagem maior, com consumo médio que garante o uso). Quem decide é o comprador/planejador.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict

from . import carga_sap as cs

REAL = {"R$", "BRL", "REAL", "REAIS", ""}
ALIAS = {"US$": "USD", "DOLAR": "USD", "DÓLAR": "USD", "€": "EUR", "EURO": "EUR"}
NOME_TAXA = {"0": "em real", "1": "PTAX do dia anterior", "2": "média mensal PTAX do mês anterior"}
TOL = 1e-6


def moeda_norm(m: str) -> str:
    m = (m or "").strip().upper()
    return ALIAS.get(m, m)


def eh_real(m: str) -> bool:
    return moeda_norm(m) in REAL


def _q(v) -> str:
    return f"{v:,.3f}".rstrip("0").rstrip(".").replace(",", "X").replace(".", ",").replace("X", ".") if isinstance(v, (int, float)) else str(v)


def _q2(v) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") if isinstance(v, (int, float)) else str(v)


def _br(iso) -> str:
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else "—"


def _um(x) -> str:
    x = (x or "").strip().upper()
    return {"MIL": "MI", "MH": "MI", "MILHEIRO": "MI", "UND": "UN", "UNID": "UN", "PC": "UN", "KGS": "KG", "LT": "L", "LITRO": "L"}.get(x, x)


# ------------------------------------------------------------------ qual RFA vale
def rfa_cliente_valido(cd: dict, grupo: str):
    """(registro escolhido | None, outros registros do grupo, motivo). Regra: o do cadastro mais antigo ATIVO do grupo."""
    recs = list(((cd.get("rfa_cliente") or {}).get(grupo or "") or {}).values())
    ativos = [r for r in recs if r.get("ativo")]
    if not ativos:
        return None, recs, ("o grupo não tem RFA de cliente ativo" if recs else "o cliente não tem RFA cadastrado")
    ativos.sort(key=lambda r: (r.get("desde") or "9999-12-31", str(r.get("code") or "")))
    return ativos[0], [r for r in recs if r is not ativos[0]], ""


def validar(n: dict, hoje: str, um_item: str = "") -> dict:
    """Erros (bloqueiam a negociação) e avisos de uma linha do RFA."""
    erros, avisos = [], []
    if not n.get("cod_forn"):
        erros.append("sem fornecedor")
    if n.get("preco") is None or (n.get("preco") or 0) <= 0:
        erros.append("sem preço")
    if not (n.get("ref_forn") or "").strip():
        erros.append("sem referência do fornecedor")
    emb, mn, fat = n.get("emb"), n.get("minimo"), n.get("fator")
    if emb is None or emb <= 0:
        erros.append("tamanho da embalagem vazio ou zero")
    if mn is None or mn <= 0:
        erros.append("quantidade mínima vazia ou zero")
    if fat is None or fat <= 0:
        erros.append("itens por unidade vazio ou zero")
    if emb and mn and emb > 0 and mn > 0:
        k = mn / emb
        if abs(k - round(k)) > 1e-6:
            erros.append(f"mínimo {_q(mn)} não é múltiplo da embalagem {_q(emb)} (cadastro errado: o mínimo tem de ser múltiplo da embalagem)")
    real = eh_real(n.get("moeda"))
    tt = str(n.get("tipo_taxa") or "").strip()
    if not real and tt in ("", "0"):
        erros.append(f"moeda {n.get('moeda')} sem tipo de taxa (0 = real)")
    uc, ue = _um(n.get("um_compra")), _um(n.get("um_estoque"))
    if uc and ue and uc != ue and fat == 1:
        avisos.append(f"unidade de compra ({uc}) diferente da de estoque ({ue}) com 1 por unidade: conferir densidade/conversão")
    if um_item and ue and _um(um_item) != ue:
        avisos.append(f"UM de estoque do RFA ({ue}) diferente do cadastro do item ({_um(um_item)})")
    if not n.get("validade"):
        avisos.append("validade da negociação vazia")
    elif n["validade"] < hoje:
        avisos.append(f"negociação vencida em {_br(n['validade'])}")
    if not n.get("lt") and not n.get("lt_teo"):
        avisos.append("lead time vazio")
    if real and tt in ("1", "2"):
        avisos.append("tipo de taxa ignorado: a negociação é em real")
    return dict(erros=erros, avisos=avisos, bloqueada=bool(erros))


def negociacoes(cd: dict, item: str, dono: str, grupo: str, hoje: str, um_item: str = "") -> dict:
    """{origem, rfa (registro), negs:[...], sem_rfa: motivo}. dono == 'LIPSON' → RFA da Lipson; senão RFA do cliente."""
    if dono == "LIPSON":
        lst = list((cd.get("rfa_lipson") or {}).get(item) or [])
        origem, rec, motivo = "RFA da Lipson (Regra de Preço do item)", None, ("" if lst else "o item não tem negociação no RFA da Lipson")
    else:
        rec, _outros, motivo = rfa_cliente_valido(cd, grupo)
        lst = list((rec or {}).get("linhas", {}).get(item) or []) if rec else []
        origem = f"RFA do cliente (cadastro {rec['cod_cliente']}, RFA {rec['code']})" if rec else "RFA do cliente"
        if rec and not lst:
            motivo = f"o item não tem negociação no RFA do cliente (cadastro {rec['cod_cliente']})"
    out = []
    for n in lst:
        x = dict(n)
        x.update(validar(x, hoje, um_item))
        x["origem"] = origem
        x["chave"] = f"{x.get('tabela')}|{x.get('code') or item}|{x.get('linha')}"
        out.append(x)
    return dict(origem=origem, rfa=({k: v for k, v in rec.items() if k != "linhas"} if rec else None), negs=out, sem_rfa=motivo if not out else "")


# ------------------------------------------------------------------ câmbio
def taxa(cd: dict, moeda: str, tipo: str, hoje: str):
    """(taxa, texto). Real = 1. Tipo 1: PTAX do dia anterior (a mais recente antes de hoje). Tipo 2: média do mês anterior."""
    if eh_real(moeda):
        return 1.0, "em real"
    m = moeda_norm(moeda)
    lst = (cd.get("taxas") or {}).get(m) or (cd.get("taxas") or {}).get(moeda) or []
    if not lst:
        return None, f"sem câmbio de {m} na carga do SAP"
    if str(tipo or "").strip() == "2":
        d0 = dt.date.fromisoformat(hoje).replace(day=1) - dt.timedelta(days=1)
        mes = d0.isoformat()[:7]
        vs = [v for d, v in lst if d[:7] == mes]
        if vs:
            return sum(vs) / len(vs), f"média de {mes[5:7]}/{mes[:4]} ({_q(round(sum(vs) / len(vs), 4))})"
        return lst[-1][1], f"sem câmbio do mês anterior: usada a última ({_br(lst[-1][0])})"
    ant = [x for x in lst if x[0] < hoje] or lst
    return ant[-1][1], f"PTAX de {_br(ant[-1][0])} ({_q(round(ant[-1][1], 4))})"


# ------------------------------------------------------------------ quanto comprar
def qtd_negociacao(n: dict, nec_est: float) -> dict:
    """Necessidade (unidade de estoque) → quantidade de compra: mínimo, depois múltiplo da embalagem (unidade de compra)."""
    fat = n.get("fator") or 1.0
    emb, mn = (n.get("emb") or 0.0), (n.get("minimo") or 0.0)
    need = max(0.0, nec_est) / fat
    q = max(mn, need)
    if emb > 0:
        q = math.ceil(q / emb - 1e-9) * emb
    q = round(q, 6)
    q_est = round(q * fat, 6)
    regra = []
    if mn and q <= mn + TOL and need < mn - TOL:
        regra.append(f"mínimo {_q(mn)} {n.get('um_compra') or ''}".strip())
    if emb and (emb != 1 or fat != 1):
        regra.append(f"embalagem de {_q(emb)} {n.get('um_compra') or ''}".strip()
                     + (f" (= {_q(emb * fat)} {n.get('um_estoque') or ''})".rstrip() if fat != 1 else ""))
    return dict(q_compra=q, q_est=q_est, sobra=round(max(0.0, q_est - nec_est), 6), regra=" · ".join(regra))


def calcular(n: dict, nec_est: float, cd: dict, hoje: str) -> dict:
    c = qtd_negociacao(n, nec_est)
    tx, txt = taxa(cd, n.get("moeda"), n.get("tipo_taxa"), hoje)
    preco = n.get("preco") or 0.0
    fat = n.get("fator") or 1.0
    tot = round(c["q_compra"] * preco, 2)
    c.update(moeda=("R$" if eh_real(n.get("moeda")) else moeda_norm(n.get("moeda"))), preco=preco, total_moeda=tot, taxa=tx, taxa_txt=txt,
             total_brl=(round(tot * tx, 2) if tx else None), preco_est_moeda=round(preco / fat, 6),
             preco_est_brl=(round(preco / fat * tx, 6) if tx else None),
             conversao=(f"1 {n.get('um_compra') or '?'} = {_q(fat)} {n.get('um_estoque') or '?'}" if fat else ""))
    return c


def escolher(cd: dict, negs: list[dict], nec_est: float, hoje: str, licenca=None, preferido: str = "", um: str = "") -> dict:
    """Calcula todas as negociações e escolhe a sugerida: regra SEMPRE (preferido) > MENOR SOBRA do insumo > menor total
    estimado em R$ > menor lead time (WEB45). Devolve também a mais barata quando não é a sugerida (alerta ao comprador). licenca(cod_forn) → dict(bloqueia, texto, exige) (insumo controlado)."""
    for n in negs:
        n["calc"] = calcular(n, nec_est, cd, hoje) if not n.get("bloqueada") else None
        if licenca and not n.get("bloqueada"):
            lic = licenca(n["cod_forn"])
            n["licenca"] = lic
            if lic.get("bloqueia"):
                n["bloqueada_licenca"] = True
    ok = [n for n in negs if not n.get("bloqueada") and not n.get("bloqueada_licenca")]
    so_lic = [n for n in negs if not n.get("bloqueada") and n.get("bloqueada_licenca")]
    if not ok and so_lic:
        # cadastro certo, mas a licença do fornecedor bloqueia: mostra a negociação (com o fornecedor) e a trava da licença
        ok = so_lic
    if not ok:
        det = "; ".join(f"{n.get('nome_forn') or n.get('cod_forn') or 'sem fornecedor'}: "
                        + (", ".join(n.get("erros") or []) or (n.get("licenca") or {}).get("texto", "licença"))
                        for n in negs)
        motivo = ("todas as negociações estão bloqueadas pela licença do fornecedor" if all(n.get("bloqueada_licenca") or not n.get("bloqueada") for n in negs)
                  else "negociação do RFA com erro de cadastro") + (f" — {det}" if det else "") + " (corrigir no RFA; ver a Validação do RFA)"
        return dict(escolhida=None, motivo=motivo, validas=0)

    def chave(n):
        # WEB45 (decisão do Guilherme, 08/12): a sugerida é a de MENOR SOBRA do insumo (comprar muito só porque é mais
        # barato aumenta o risco de perder por validade); empate na sobra → a mais barata; depois o menor prazo.
        c = n["calc"]
        return (0 if preferido and n["cod_forn"] == preferido else 1, round(c["sobra"], 6), c["total_brl"] is None, c["total_brl"] or 0.0,
                n.get("lt_teo") or n.get("lt") or 999)
    ok.sort(key=chave)
    best = ok[0]
    mais_barata = None
    precos = [n for n in ok if n["calc"]["total_brl"] is not None]
    if best["calc"]["total_brl"] is not None and precos:
        mb = min(precos, key=lambda n: (n["calc"]["total_brl"], n["calc"]["sobra"]))
        eco = round(best["calc"]["total_brl"] - mb["calc"]["total_brl"], 2)
        if mb is not best and eco > 0.005:
            mais_barata = dict(chave=mb.get("chave"), nome=mb.get("nome_forn") or mb.get("cod_forn"), total_brl=mb["calc"]["total_brl"],
                               q_est=mb["calc"]["q_est"], sobra=mb["calc"]["sobra"], economia=eco,
                               sobra_a_mais=round(mb["calc"]["sobra"] - best["calc"]["sobra"], 6))
    if preferido and best["cod_forn"] == preferido:
        motivo = "regra de fornecedor da tela de Regras"
    elif len(ok) == 1:
        motivo = "única negociação válida no RFA"
    else:
        motivo = f"menor sobra: {_q(best['calc']['sobra'])}{(' ' + um) if um else ''}" if best["calc"]["sobra"] > 1e-9 else "sem sobra"
        seg = ok[1]["calc"]
        if abs(seg["sobra"] - best["calc"]["sobra"]) <= 1e-6:
            motivo += " (empate na sobra: a mais barata)"
        if best["calc"]["total_brl"] is not None:
            motivo += f" — total estimado R$ {_q2(best['calc']['total_brl'])}"
    for k, n in enumerate(ok):
        n["rank"] = k + 1
    return dict(escolhida=best, motivo=motivo, validas=len(ok), mais_barata=mais_barata)


# ------------------------------------------------------------------ consumo e cenário "mais meses"
def consumo_medio(cd: dict, item: str, grupo: str, hoje: str) -> dict:
    """Baixa nas OPs (aba CONSUMO): média dos últimos 6 e 12 meses fechados, tendência (3 meses × 12 meses) e a série."""
    ser = (cd.get("consumo") or {}).get(f"{item}|{grupo or ''}") or {}
    d0 = dt.date.fromisoformat(hoje).replace(day=1)
    meses = []
    for k in range(1, 13):
        y, m = d0.year, d0.month - k
        while m <= 0:
            y, m = y - 1, m + 12
        meses.append(f"{y:04d}-{m:02d}")
    v = [float(ser.get(m, 0.0)) for m in meses]
    m3, m6, m12 = sum(v[:3]) / 3, sum(v[:6]) / 6, sum(v) / 12
    tend = "sem consumo" if m12 <= 0 else ("subindo" if m3 > m12 * 1.2 else "caindo" if m3 < m12 * 0.8 else "estável")
    return dict(media_6=round(m6, 6), media_12=round(m12, 6), media_3=round(m3, 6), tendencia=tend,
                serie=[dict(mes=m, quantidade=round(x, 6)) for m, x in zip(reversed(meses), reversed(v))], tem=bool(ser))


def cenario_mais_meses(cd: dict, negs: list[dict], best: dict, nec_est: float, consumo: dict, futura: float, hoje: str,
                       p: dict) -> dict | None:
    """Comprar para mais meses quando uma negociação (embalagem maior / preço melhor) baixa o custo por unidade de estoque.
    Só quando: há consumo médio (6 meses), a quantidade a mais é usada em até `meses_max_cobertura` meses e a economia passa
    do mínimo (valor e %). futura = demanda firme além da necessidade (pedidos lançados à frente)."""
    if not best or best.get("calc") is None or best["calc"].get("preco_est_brl") is None:
        return None
    base_un = best["calc"]["preco_est_brl"]
    med = max(consumo.get("media_6") or 0.0, 0.0)
    if med <= 0 and futura <= 0:
        return None
    meses_max = float(p.get("meses_max_cobertura") or 6)
    lim_extra = med * meses_max + max(0.0, futura)
    eco_min, pct_min = float(p.get("economia_min_valor") or 500), float(p.get("economia_min_pct") or 5)
    melhor = None
    for n in negs:
        if n.get("bloqueada") or n.get("bloqueada_licenca") or not n.get("calc") or n["calc"].get("preco_est_brl") is None:
            continue
        un = n["calc"]["preco_est_brl"]
        if un >= base_un - 1e-9:
            continue
        for k in range(1, int(meses_max) + 1):
            alvo = nec_est + min(lim_extra, max(futura, 0.0) + med * k)
            c = calcular(n, alvo, cd, hoje)
            extra = c["q_est"] - nec_est
            if extra > lim_extra + 1e-6:
                break
            eco = (base_un - un) * c["q_est"]
            pct = 100.0 * (base_un - un) / base_un if base_un else 0
            if eco >= eco_min and pct >= pct_min and (melhor is None or eco > melhor["economia"]):
                cobertura = (extra / med) if med > 0 else None
                melhor = dict(neg=n.get("chave") or f"{n.get('tabela')}|{n.get('code')}|{n.get('linha')}", cod_forn=n["cod_forn"], fornecedor=n.get("nome_forn"), calc=c, extra=round(extra, 6),
                              meses_cobertura=round(cobertura, 1) if cobertura else None, economia=round(eco, 2), economia_pct=round(pct, 1))
    if not melhor:
        return None
    c = melhor["calc"]
    melhor["texto"] = (f"Comprando {_q(c['q_compra'])} (embalagem/mínimo de {melhor['fornecedor']}) em vez do necessário, o preço cai de "
                       f"R$ {_q(round(base_un, 4))} para R$ {_q(round(c['preco_est_brl'], 4))} por unidade de estoque: economia estimada de "
                       f"R$ {_q(melhor['economia'])} ({_q(melhor['economia_pct'])}%). Sobra {_q(melhor['extra'])}"
                       + (f" ≈ {_q(melhor['meses_cobertura'])} mês(es) de consumo médio" if melhor.get("meses_cobertura") else "")
                       + (f"; demanda firme à frente {_q(futura)}" if futura > 0 else "") + ".")
    return melhor


# ------------------------------------------------------------------ mês a mês com a sobra levada adiante (Ações de compra)
def arredonda_meses(qtds: list[float], arred) -> list[dict]:
    """qtds = falta de cada mês (em ordem). arred(q) → quantidade comprada (já arredondada). A sobra cobre o mês seguinte."""
    out, saldo = [], 0.0
    for q in qtds:
        antes = saldo
        falta = max(0.0, q - saldo)
        compra = arred(falta) if falta > 1e-9 else 0.0
        saldo = round(saldo + compra - q, 6)
        out.append(dict(falta=round(q, 6), sobra_antes=round(antes, 6), compra=round(compra, 6), sobra_depois=round(max(0.0, saldo), 6)))
        saldo = max(0.0, saldo)
    return out


# ------------------------------------------------------------------ Validação do RFA
def validacao(cd: dict, hoje: str, alvos: list[dict], itens_um: dict) -> list[dict]:
    """alvos = [{dono, grupo, lipson: bool, contas: [(conta, item, tem_demanda)]}] → por dono: registros do RFA, linhas com erro/aviso,
    itens com demanda e sem negociação, registros ignorados (inativos / mais novos)."""
    out = []
    for a in alvos:
        if a["lipson"]:
            itens = sorted((cd.get("rfa_lipson") or {}).items())
            rec, outros, motivo = None, [], ""
            linhas = [n for _i, lst in itens for n in lst]
        else:
            rec, outros, motivo = rfa_cliente_valido(cd, a["grupo"])
            linhas = [n for lst in ((rec or {}).get("linhas") or {}).values() for n in lst]
        problemas = []
        for n in linhas:
            v = validar(n, hoje, itens_um.get(n.get("item") or "", ""))
            if v["erros"] or v["avisos"]:
                problemas.append(dict(n, **v, chave=f"{n.get('tabela')}|{n.get('code') or n.get('item')}|{n.get('linha')}"))
        tem = {n.get("item") for n in linhas if not validar(n, hoje)["bloqueada"]}
        com_neg = {n.get("item") for n in linhas}
        falta = [dict(conta=c, item=i, motivo=("sem negociação válida (todas bloqueadas)" if i in com_neg else "sem negociação no RFA"))
                 for c, i, dem in a["contas"] if dem and i not in tem]
        out.append(dict(dono=a["dono"], grupo=a["grupo"], lipson=a["lipson"],
                        rfa=({k: v for k, v in rec.items() if k != "linhas"} if rec else None), motivo_sem_rfa=motivo,
                        ignorados=[dict(code=r.get("code"), cod_cliente=r.get("cod_cliente"), ativo=r.get("ativo"), desde=r.get("desde"),
                                        linhas=sum(len(v) for v in (r.get("linhas") or {}).values()),
                                        porque=("cadastro inativo" if not r.get("ativo") else "não é o cadastro mais antigo ativo do grupo"))
                                   for r in outros],
                        n_linhas=len(linhas), problemas=problemas, falta_cadastro=falta,
                        n_erros=sum(1 for x in problemas if x["erros"]), n_avisos=sum(1 for x in problemas if not x["erros"])))
    return out


CAMPOS_RFA = {   # campo do portal -> (campo técnico da linha do RFA, tipo, rótulo)
    "preco": ("U_Price", "num", "Preço"), "moeda": ("U_Currency", "txt", "Moeda"), "emb": ("U_OrderMulti", "num", "Tamanho da embalagem"),
    "minimo": ("U_MinOrder", "num", "Quantidade mínima"), "um_compra": ("U_PurUoM", "txt", "UM de compra"),
    "um_estoque": ("U_InvUoM", "txt", "UM de estoque"), "fator": ("U_NumPerUoM", "num", "Itens por unidade"),
    "ref_forn": ("U_Substitute", "txt", "Referência do fornecedor"), "lt": ("U_LeadTime", "num", "Lead time"),
    "lt_teo": ("U_LeadTime1", "num", "Lead time teórico"), "tipo_taxa": ("U_TpTaxa", "txt", "Tipo de taxa"),
    "validade": ("U_ValidFrom", "data", "Validade da negociação"),
}


# ------------------------------------------------------------------ prazo do RFA para o planejamento (WEB45)
def lt_rfa_contas(cd: dict, geral: list[dict], donos: dict, grupo_de: dict, hoje: str, erros: list | None = None) -> dict:
    """conta -> (lead time da negociação que o portal sugere no RFA, fornecedor). Decisão do Guilherme (08/12): no
    'pedir até' vale o prazo do RFA. A negociação é a de menor sobra para a falta da conta (estoque + PCs − necessidade
    da carga); industrialização (o cliente envia) e conta sem negociação válida ficam com o prazo de antes."""
    if not cd.get("tem_rfa"):
        return {}
    nec, disp, pcs, um = defaultdict(float), {}, {}, {}
    for g in geral:
        c = g.get("codigo") or ""
        if "@" not in c:
            continue
        nec[c] += float(g.get("necessidade") or 0.0)
        disp[c] = float(g.get("disponivel") or 0.0)
        pcs[c] = float(g.get("compras") or 0.0)
        um[c] = g.get("um") or ""
    out = {}
    for c, q in nec.items():
        dono = donos.get(c) or ""
        dep = c.split("@", 1)[1]
        if not dono or (dono != "LIPSON" and dep.rsplit("-", 1)[-1][:1] in ("3", "4")):
            continue
        grupo = cs.LIPSON if dono == "LIPSON" else (grupo_de.get(dono) or "")
        try:
            ng = negociacoes(cd, c.split("@")[0], dono, grupo, hoje, um.get(c, ""))
            if not ng["negs"]:
                continue
            ec = escolher(cd, ng["negs"], max(0.0, q - disp.get(c, 0.0) - pcs.get(c, 0.0)), hoje)
        except Exception:                      # cadastro do RFA ruim não derruba o cálculo — mas é avisado (WEB50)
            if erros is not None:
                erros.append(c.split("@")[0])
            continue
        e = ec.get("escolhida")
        lt = e and (e.get("lt") or e.get("lt_teo"))
        if lt and not e.get("bloqueada"):
            out[c] = (int(lt), e.get("nome_forn") or e.get("cod_forn") or "")
    return out
