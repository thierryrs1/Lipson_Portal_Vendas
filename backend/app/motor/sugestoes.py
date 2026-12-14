"""SUGESTÕES — o portal analisa a carteira sozinho e propõe ações para liberar produção
e reduzir atrasos.

Regra de ouro: NADA é alterado. Cada sugestão traz o ANTES × DEPOIS (quando dá para
simular, o motor é rodado de novo com a mudança, numa CÓPIA da entrada) e a "ação para
simular" (decisões de PA / ajustes de PC que o planejador aplicaria no portal).

Cenários: produzir_agora, producao_parcial, troca_ordem, pa_travado, falta_pequena,
alavanca_antecipacao, alavanca_compra, completam_juntos, ajuste_quantidade.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import math
import time
from typing import Optional

from .core import (SEM_PREVISAO, AjustePC, CalcLinha, DecisaoPA, Entrada, PALinha, Resultado, calcular,
                   serial_to_date)

INF = 10 ** 9                 # "sem previsão" nas comparações
DIAS_LONGE = 60               # previsão de compra acima disso = "muito longe" (PA travado)
PRIO_FIM = 9999               # prioridade usada para mandar um PA para o fim da fila
FALTA_MINIMA = 0.02           # 2% da necessidade do insumo
REDUCAO_MAX = 0.10            # ajuste de quantidade: até 10% a menos
MAX_COM_CUSTO = 6             # no máximo N "trocas com custo" (as de maior ganho líquido)


# ---------------------------------------------------------------- formatação
def _iso(n) -> Optional[str]:
    if n is None or isinstance(n, str):
        return None
    d = serial_to_date(n)
    return d.isoformat() if d else None


def _dmy(n) -> str:
    if n is None or (isinstance(n, int) and n >= SEM_PREVISAO):
        return "sem previsão"
    d = serial_to_date(n)
    return d.strftime("%d/%m/%Y") if d else "sem previsão"


def _br(v, casas: int = 2) -> str:
    """Número no formato brasileiro: 1.234,5 (sem zeros inúteis)."""
    if v is None:
        return "-"
    s = f"{float(v):,.{casas}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _pct(v) -> str:
    return _br(100 * v, 1) + "%"


def _plural(n, um, varios):
    return f"{_br(n, 0)} {um if n == 1 else varios}"


# ---------------------------------------------------------------- leitura do resultado
def _prev(pl: PALinha) -> int:
    """Previsão numérica (None/sem previsão = INF)."""
    return INF if pl.previsao is None else pl.previsao


def _snap_pa(pl: PALinha) -> dict:
    return dict(previsao=_iso(pl.previsao), atraso=pl.atraso, insumos_em_falta=pl.insumos_em_falta,
                situacao=pl.situacao)


def _ativos(res: Resultado):
    """PAs que entram na conta (não produzidos) e têm data de entrega."""
    return [p for p in res.carteira if not p.fora and p.entrega is not None]


def _snap_carteira(res: Resultado) -> dict:
    at = _ativos(res)
    return dict(pas_completos=sum(1 for p in at if p.insumos_em_falta == 0),
                pas_no_prazo=sum(1 for p in at if (p.atraso or 0) == 0 and p.previsao is not None),
                pas_sem_previsao=sum(1 for p in at if p.previsao is None),
                atraso_total_dias=sum(p.atraso or 0 for p in at if p.previsao is not None))


def _comparar(antes: Resultado, depois: Resultado, tolerancia: int = 0) -> dict:
    """Compara PA a PA. Melhora = previsão menor (ou mesma previsão com menos insumos em falta).
    Piora = previsão maior que a tolerância, ficou sem previsão, ou deixou de estar completo."""
    dep = {p.ordem: p for p in depois.carteira}
    liberados, melhoram, pioram, linhas, ganham_prev, adiantam = [], [], [], [], [], []
    dias_ganhos = dias_perdidos = 0
    for a in _ativos(antes):
        d = dep.get(a.ordem)
        if d is None:
            continue
        pa_, pd_ = _prev(a), _prev(d)
        delta = None if INF in (pa_, pd_) else pa_ - pd_      # >0 = ganhou dias
        if a.insumos_em_falta > 0 and d.insumos_em_falta == 0:
            liberados.append(a.ordem)
        if pa_ == INF and pd_ != INF:
            ganham_prev.append(a.ordem)
        melhorou = pd_ < pa_ or (pd_ == pa_ and d.insumos_em_falta < a.insumos_em_falta)
        piorou = (pd_ > pa_ + tolerancia) or (a.insumos_em_falta == 0 and d.insumos_em_falta > 0)
        if melhorou and not piorou:
            melhoram.append(a.ordem)
        if piorou:
            pioram.append(a.ordem)
        if delta is not None:
            if delta > 0:
                dias_ganhos += delta
                adiantam.append(a.ordem)
            elif delta < 0:
                dias_perdidos += -delta
        if melhorou or piorou or pd_ != pa_:
            linhas.append(dict(ordem_pa=a.ordem, pa=a.pa, descricao=a.descricao,
                               previsao_antes=_iso(a.previsao), previsao_depois=_iso(d.previsao),
                               dias=delta, faltas_antes=a.insumos_em_falta, faltas_depois=d.insumos_em_falta,
                               efeito="MELHORA" if (melhorou and not piorou) else ("PIORA" if piorou else "MUDA")))
    linhas.sort(key=lambda x: (x["efeito"] != "PIORA", -(x["dias"] or 0)))
    return dict(liberados=liberados, melhoram=melhoram, pioram=pioram, dias_ganhos=dias_ganhos, ganham_previsao=ganham_prev, adiantam=adiantam,
                dias_perdidos=dias_perdidos, linhas=linhas[:40])


class _Simulador:
    """Roda o motor numa cópia da Entrada, com orçamento de simulações."""

    def __init__(self, ent: Entrada, limite: int):
        self.ent, self.limite, self.usadas = ent, limite, 0

    def pode(self) -> bool:
        return self.usadas < self.limite

    def rodar(self, prioridades: dict[int, float] | None = None,
              ajustes: list[AjustePC] | None = None) -> Optional[Resultado]:
        if not self.pode():
            return None
        self.usadas += 1
        dec = copy.deepcopy(self.ent.decisoes)
        for ordem, pr in (prioridades or {}).items():
            d = dec.get(ordem) or DecisaoPA()
            d.prioridade = pr
            dec[ordem] = d
        ajs = _mesclar_ajustes(copy.deepcopy(self.ent.ajustes_pc), ajustes or [])
        return calcular(dataclasses.replace(self.ent, decisoes=dec, ajustes_pc=ajs))


def _mesclar_ajustes(base: list[AjustePC], novos: list[AjustePC]) -> list[AjustePC]:
    """Aplica 'novos' sobre os ajustes existentes sem perder uma quantidade já alterada."""
    for n in novos:
        if n.numero not in ("", None):
            atual = next((a for a in base if a.codigo == n.codigo and str(a.numero) == str(n.numero)), None)
            if atual is not None:
                if n.data is not None:
                    atual.data = n.data
                if n.quantidade is not None:
                    atual.quantidade = n.quantidade
                continue
        base.append(n)
    return base


def _ajuste_json(a: AjustePC) -> dict:
    return dict(codigo=a.codigo, numero=a.numero or "", quantidade=a.quantidade, data=_iso(a.data),
                observacao=a.observacao)


# ---------------------------------------------------------------- função principal
def gerar_sugestoes(ent: Entrada, res: Resultado | None = None, limite_simulacoes: int = 80,
                    tolerancia_dias: int = 0, identidades: dict | None = None,
                    info: dict | None = None) -> list[dict]:
    """Analisa a carteira e devolve a lista de sugestões (dicts JSON-serializáveis).

    tolerancia_dias: na troca de ordem, quantos dias de piora em outro PA ainda contam como "sem custo".
    identidades: ordem PA -> (pa, pedido, entrega_pdv(date), ocorrência) — para a ação já trazer a chave
                 que a rota PUT /decisoes espera.
    info: se informado, recebe estatísticas (simulações usadas, tempo).
    """
    t0 = time.time()
    if res is None:
        res = calcular(ent)
    sim = _Simulador(ent, limite_simulacoes)
    ctx = _Contexto(ent, res, identidades or {})
    # orçamento por cenário (os sem simulação vêm primeiro; o resto divide o limite)
    cotas = _cotas(limite_simulacoes)
    sug: list[dict] = []
    sug += _produzir_agora(ctx)
    sug += _ajuste_quantidade(ctx)
    sug += _producao_parcial(ctx, {s["pas"][0]["ordem_pa"] for s in sug if s["tipo"] == "ajuste_quantidade"})
    sug += _completam_juntos(ctx)
    sug += _alavanca_antecipacao(ctx, sim, cotas["antecipacao"])
    sug += _troca_ordem(ctx, sim, cotas["troca"], tolerancia_dias)
    sug += _pa_travado(ctx, sim, cotas["travado"])
    sug += _falta_pequena(ctx, sim, cotas["falta"])
    sug += _alavanca_compra(ctx, sim, cotas["compra"])

    # sem duplicatas
    vistos, unicas = set(), []
    for s in sug:
        chave = (s["tipo"], tuple(p["ordem_pa"] for p in s["pas"]), tuple(s["insumos"]),
                 json.dumps(s["acao"], sort_keys=True, default=str))
        if chave in vistos:
            continue
        vistos.add(chave)
        unicas.append(s)
    unicas.sort(key=lambda s: (s["prioridade_sugestao"], -s["ganho"]["pas_liberados"],
                               -(s["ganho"]["dias_reduzidos"] or 0)))
    for i, s in enumerate(unicas, 1):
        s["id"] = i
    if info is not None:
        info.update(simulacoes=sim.usadas, limite_simulacoes=limite_simulacoes,
                    tempo_s=round(time.time() - t0, 3))
    return unicas


def _cotas(limite: int) -> dict:
    pesos = dict(antecipacao=20, troca=20, travado=10, falta=15, compra=10)
    tot = sum(pesos.values())
    return {k: max(1, int(limite * v / tot)) for k, v in pesos.items()}


class _Contexto:
    def __init__(self, ent: Entrada, res: Resultado, ids: dict):
        self.ent, self.res, self.ids, self.hoje = ent, res, ids, ent.hoje
        self.por_pa: dict[int, list[CalcLinha]] = {}
        self.ranks_falta: dict[str, list[int]] = {}     # insumo -> posições na fila dos PAs com falta dele
        for c in res.calc:
            self.por_pa.setdefault(c.pa_linha.ordem, []).append(c)
            if c.n > 0:
                self.ranks_falta.setdefault(c.g.codigo, []).append(c.pa_linha.rank_com_prio)
        self.pa = {p.ordem: p for p in res.carteira}
        self.carteira = _snap_carteira(res)
        self._prio_topo = None

    # --- PAs com falta que dá para agir
    def com_falta(self):
        return [p for p in _ativos(self.res) if p.insumos_em_falta > 0 and p.qtde > 0]

    def linhas_uso(self, ordem):
        """Linhas do PA que consomem insumo controlado (nec > 0)."""
        return [c for c in self.por_pa.get(ordem, []) if c.nec > 0]

    def pc_ate(self, cod, data):
        return sum(p.qtd for p in self.res.pcs.get(cod, []) if p.data <= data)

    def pa_json(self, pl: PALinha) -> dict:
        d = dict(ordem_pa=pl.ordem, pa=pl.pa, descricao=pl.descricao, quantidade=pl.qtde,
                 pedido_cliente="" if pl.pedido_cliente in (None, "") else str(pl.pedido_cliente),
                 entrega=_iso(pl.entrega))
        return d

    def decisao_json(self, ordem, prioridade) -> dict:
        pl = self.pa[ordem]
        d = dict(ordem_pa=ordem, pa=pl.pa, prioridade=prioridade)
        ident = self.ids.get(ordem)
        if ident:
            d.update(pedido=ident[1], entrega_pdv=ident[2].isoformat() if ident[2] else None, ocorrencia=ident[3])
        else:
            d.update(pedido="" if pl.pedido_cliente in (None, "") else str(pl.pedido_cliente),
                     entrega_pdv=_iso(pl.entrega_pdv), ocorrencia=1)
        return d

    def prio_topo(self) -> float:
        """Prioridade que coloca um PA à frente de todos os já priorizados."""
        if self._prio_topo is None:
            prs = [d.prioridade for d in self.ent.decisoes.values() if d.prioridade not in (None, "")]
            if not prs:
                self._prio_topo = 1
            else:
                m = min(float(x) for x in prs)
                self._prio_topo = m - 1 if m > 1 else m / 2 if m > 0 else m - 1
                if float(self._prio_topo).is_integer():
                    self._prio_topo = int(self._prio_topo)
        return self._prio_topo

    def qtd_produzivel(self, ordem, saldo_fn) -> tuple[int, Optional[str], Optional[float]]:
        """Quantidade máxima de PA com o saldo que sobra para ele na fila.
        saldo_fn(c) -> saldo do insumo disponível para este PA (antes do saque)."""
        pl = self.pa[ordem]
        melhor, lim, sobra_lim = None, None, None
        for c in self.linhas_uso(ordem):
            unit = c.nec / pl.qtde
            if unit <= 0:
                continue
            saldo = max(0.0, saldo_fn(c))
            q = math.floor(saldo / unit + 1e-9)
            if melhor is None or q < melhor:
                melhor, lim, sobra_lim = q, c.g.codigo, saldo
        if melhor is None:
            return int(pl.qtde), None, None
        return int(min(melhor, pl.qtde)), lim, sobra_lim

    def desc_insumo(self, cod) -> str:
        i = self.res.insumos.get(cod, {})
        cli = i.get("codigo_cliente")
        d = (i.get('descricao') or '').split(' [estoque ')[0]
        return f"{cod}{f' (cliente: {cli})' if cli else ''} {d[:30]}".strip()

    def cod(self, cod) -> str:
        cli = self.res.insumos.get(cod, {}).get("codigo_cliente")
        return f"{cod} (cliente: {cli})" if cli else cod


def _sug(tipo, titulo, descricao, prio, pas, insumos, antes, depois, ganho, acao, **extra) -> dict:
    d = dict(tipo=tipo, titulo=titulo, descricao=descricao, prioridade_sugestao=prio, pas=pas,
             insumos=list(insumos), antes=antes, depois=depois,
             ganho=dict(pas_liberados=ganho.get("pas_liberados", 0), dias_reduzidos=ganho.get("dias_reduzidos", 0),
                        **{k: v for k, v in ganho.items() if k not in ("pas_liberados", "dias_reduzidos")}),
             acao=acao)
    d.update(extra)
    return d


def _ganho_sim(cmp: dict) -> dict:
    return dict(pas_liberados=len(cmp["liberados"]), dias_reduzidos=cmp["dias_ganhos"] - cmp["dias_perdidos"],
                pas_melhoram=len(cmp["melhoram"]), pas_pioram=len(cmp["pioram"]),
                dias_perdidos=cmp["dias_perdidos"], pas_ganham_previsao=len(cmp.get("ganham_previsao", [])),
                pas_adiantam=len(cmp.get("adiantam", [])) + len(cmp.get("ganham_previsao", [])))


def _nomes(ctx, ordens, n=4) -> str:
    nomes = [f"{ctx.pa[o].pa} (entrega {_dmy(ctx.pa[o].entrega)[:5]})" for o in ordens[:n]]
    if len(ordens) > n:
        nomes.append(f"e mais {len(ordens) - n}")
    return ", ".join(nomes)


# ================================================================ cenários sem simulação
def _produzir_agora(ctx: _Contexto) -> list[dict]:
    """Quanto dá para produzir HOJE só com o estoque disponível que sobra para o PA na fila
    (PCs em aberto, mesmo com data vencida, ainda não chegaram — não entram)."""
    out = []
    for pl in ctx.com_falta():
        q, lim, _ = ctx.qtd_produzivel(pl.ordem, lambda c: c.disp - (c.l - c.nec))
        if not (0 < q < pl.qtde):
            continue
        frac = q / pl.qtde
        resto = pl.qtde - q
        entrega_p1 = max(pl.entrega, ctx.hoje + pl.lt)
        ganho = None if pl.previsao is None else max(0, pl.previsao - entrega_p1)
        prio = 1 if (frac >= 0.5 and (pl.atraso or 0) > 0) else 2 if frac >= 0.2 else 3
        desc = (f"Com o estoque que já está na fábrica dá para produzir {_br(q, 0)} de {_br(pl.qtde, 0)} unidades "
                f"({_pct(frac)}) do {pl.pa} hoje, respeitando a fila de atendimento. "
                f"O insumo que limita é {ctx.desc_insumo(lim)}. "
                f"Os {_br(resto, 0)} restantes ficam para {_dmy(pl.previsao)} (previsão atual).")
        out.append(_sug("produzir_agora", f"Produzir {_br(q, 0)} un. do {pl.pa} já com o estoque", desc, prio,
                        [ctx.pa_json(pl)], [lim],
                        antes=dict(pa=_snap_pa(pl), quantidade_pronta_na_previsao=pl.qtde),
                        depois=dict(quantidade_produzivel_hoje=q, percentual=round(frac, 4), insumo_limitante=lim,
                                    entrega_parte_1=_iso(entrega_p1), quantidade_restante=resto,
                                    previsao_restante=_iso(pl.previsao)),
                        ganho=dict(pas_liberados=0, dias_reduzidos=ganho or 0, unidades_antecipadas=q),
                        acao=None))
    return out


def _producao_parcial(ctx: _Contexto, pular: set) -> list[dict]:
    """Dividir a entrega: parte coberta numa data intermediária (contando PCs até ela) e o restante
    na previsão atual."""
    out = []
    for pl in ctx.com_falta():
        if pl.ordem in pular:
            continue
        linhas = ctx.linhas_uso(pl.ordem)
        d0 = max(ctx.hoje, pl.data_insumos if pl.data_insumos is not None else ctx.hoje)
        fim = INF if not isinstance(pl.completos_em, int) else pl.completos_em
        datas = sorted({d0} | {p.data for c in linhas if c.n > 0 for p in ctx.res.pcs.get(c.g.codigo, [])
                               if d0 < p.data < fim})
        q_agora, _, _ = ctx.qtd_produzivel(pl.ordem, lambda c: c.disp - (c.l - c.nec))
        escolha = None
        for d in datas:
            q, lim, _ = ctx.qtd_produzivel(pl.ordem, lambda c, d=d: c.disp + ctx.pc_ate(c.g.codigo, d) - (c.l - c.nec))
            if not (0 < q < pl.qtde):
                continue
            if escolha is None or q > escolha[1]:
                escolha = (d, q, lim)
            if q >= 0.5 * pl.qtde:
                break
        if escolha is None:
            continue
        d, q, lim = escolha
        if d == ctx.hoje and q == q_agora:
            continue          # idêntica ao "produzir agora"
        entrega_p1 = max(pl.entrega, d + pl.lt)
        if entrega_p1 >= _prev(pl):
            continue
        frac = q / pl.qtde
        ganho = None if pl.previsao is None else pl.previsao - entrega_p1
        prio = 1 if (frac >= 0.5 and (ganho is None or ganho >= 15)) else 2 if frac >= 0.2 else 3
        desc = (f"Em vez de esperar tudo, entregue o {pl.pa} em duas partes: {_br(q, 0)} un. ({_pct(frac)}) "
                f"com insumos disponíveis em {_dmy(d)} (entrega {_dmy(entrega_p1)}) e {_br(pl.qtde - q, 0)} un. "
                f"em {_dmy(pl.previsao)}. Combine a entrega parcial com o cliente; "
                f"quem limita a 1ª parte é {ctx.desc_insumo(lim)}.")
        out.append(_sug("producao_parcial", f"Entregar o {pl.pa} em 2 partes ({_pct(frac)} antes)", desc, prio,
                        [ctx.pa_json(pl)], [lim],
                        antes=dict(pa=_snap_pa(pl)),
                        depois=dict(parte_1=dict(quantidade=q, insumos_em=_iso(d), entrega=_iso(entrega_p1)),
                                    parte_2=dict(quantidade=pl.qtde - q, entrega=_iso(pl.previsao)),
                                    insumo_limitante=lim),
                        ganho=dict(pas_liberados=0, dias_reduzidos=ganho or 0, unidades_antecipadas=q),
                        acao=None))
    return out


def _ajuste_quantidade(ctx: _Contexto) -> list[dict]:
    """PA que fica completo na data dos insumos se a quantidade for até 10% menor."""
    out = []
    for pl in ctx.com_falta():
        q, lim, _ = ctx.qtd_produzivel(pl.ordem, lambda c: c.m + c.nec)   # saldo do motor na data de necessidade
        if not ((1 - REDUCAO_MAX) * pl.qtde <= q < pl.qtde):
            continue
        reducao = pl.qtde - q
        ganho = pl.atraso or 0
        desc = (f"Se o {pl.pa} for produzido com {_br(q, 0)} un. em vez de {_br(pl.qtde, 0)} "
                f"({_br(reducao, 0)} a menos, {_pct(reducao / pl.qtde)}), todos os insumos estão cobertos em "
                f"{_dmy(pl.data_insumos)} e a entrega de {_dmy(pl.entrega)} é mantida. "
                f"Hoje a previsão é {_dmy(pl.previsao)}. Quem limita é {ctx.desc_insumo(lim)}.")
        out.append(_sug("ajuste_quantidade", f"{pl.pa}: produzir {_br(q, 0)} un. ({_pct(reducao / pl.qtde)} a menos) e entregar no prazo",
                        desc, 1 if ganho > 0 else 2, [ctx.pa_json(pl)], [lim],
                        antes=dict(pa=_snap_pa(pl), quantidade=pl.qtde),
                        depois=dict(quantidade_maxima=q, reducao=reducao, insumos_em=_iso(pl.data_insumos),
                                    previsao=_iso(pl.entrega), insumo_limitante=lim),
                        ganho=dict(pas_liberados=1, dias_reduzidos=ganho), acao=None))
    return out


def _gatilho(ctx: _Contexto, pl: PALinha):
    """Insumo(s)/PC(s) cuja chegada completa o PA (a linha com o maior 'insumo chega em')."""
    if not isinstance(pl.completos_em, int):
        return None
    linhas = [c for c in ctx.por_pa.get(pl.ordem, []) if c.n > 0 and c.af == pl.completos_em]
    if not linhas or any(c.ae > 0 for c in linhas):
        return None       # depende de compra nova, não de um PC existente
    chave = []
    for c in linhas:
        nums = sorted(p.numero for p in ctx.res.pcs.get(c.g.codigo, []) if p.data == c.o and p.qtd > 0)
        chave.append((c.g.codigo, "/".join(nums)))
    return pl.completos_em, tuple(sorted(chave))


def _completam_juntos(ctx: _Contexto) -> list[dict]:
    grupos: dict = {}
    for pl in ctx.com_falta():
        g = _gatilho(ctx, pl)
        if g:
            grupos.setdefault(g, []).append(pl)
    out = []
    for (data, chave), pls in grupos.items():
        if len(pls) < 2:
            continue
        pls.sort(key=lambda p: p.rank_com_prio)
        pcs_txt = "; ".join(f"PC {num or 's/nº'} do {ctx.desc_insumo(cod)}" for cod, num in chave)
        seq = " → ".join(f"{p.pa} ({_dmy(p.entrega)[:5]})" for p in pls[:8]) + (" …" if len(pls) > 8 else "")
        prio = 2 if len(pls) >= 4 else 3       # informativa: não muda a previsão de ninguém
        desc = (f"Quando chegar {pcs_txt} em {_dmy(data)}, {len(pls)} PAs ficam completos ao mesmo tempo. "
                f"Deixe a linha preparada e programe-os em sequência, na ordem de atendimento: {seq}. "
                f"Vale confirmar com o fornecedor que a data se mantém.")
        out.append(_sug("completam_juntos", f"{len(pls)} PAs liberados pela mesma chegada em {_dmy(data)[:5]}", desc, prio,
                        [ctx.pa_json(p) for p in pls], [c for c, _ in chave],
                        antes=dict(pas_aguardando=len(pls), chegada=_iso(data),
                                   pcs=[dict(codigo=c, numero=n) for c, n in chave]),
                        depois=dict(sequencia=[dict(ordem_pa=p.ordem, pa=p.pa, ordem_atendimento=p.rank_com_prio,
                                                    previsao=_iso(p.previsao)) for p in pls]),
                        ganho=dict(pas_liberados=0, dias_reduzidos=0, pas_no_grupo=len(pls)), acao=None))
    return out


# ================================================================ cenários simulados
def _antecipar_pcs(ctx: _Contexto, cod: str, ate: int) -> list[AjustePC]:
    """Ajustes que trazem para hoje os PCs do insumo com data entre amanhã e 'ate'."""
    return [AjustePC(cod, p.numero, None, ctx.hoje, "Simulação: antecipar para hoje")
            for p in ctx.res.pcs.get(cod, []) if p.qtd > 0 and ctx.hoje < p.data <= ate and p.numero != "MANUAL"]


def _alavanca_antecipacao(ctx: _Contexto, sim: _Simulador, cota: int) -> list[dict]:
    cands = {}
    for c in ctx.res.calc:
        if c.n <= 0 or c.n - c.ae <= 0 or c.pa_linha.fora:
            continue                         # só linhas que esperam PC já existente
        for p in ctx.res.pcs.get(c.g.codigo, []):
            if p.qtd > 0 and ctx.hoje < p.data <= c.o and p.numero != "MANUAL":
                k = (c.g.codigo, p.numero)
                v = cands.setdefault(k, dict(pc=p, pas=set(), dias=0))
                v["pas"].add(c.pa_linha.ordem)
                v["dias"] += p.data - ctx.hoje
    ordem = sorted(cands.values(), key=lambda v: (-len(v["pas"]), -v["dias"]))[:cota]
    ranking = []
    for v in ordem:
        p = v["pc"]
        aj = AjustePC(p.codigo, p.numero, None, ctx.hoje, "Simulação: antecipar para hoje")
        r2 = sim.rodar(ajustes=[aj])
        if r2 is None:
            break
        cmp = _comparar(ctx.res, r2)
        # só interessa se muda DATA (dias a menos), libera PA ou dá previsão a quem não tinha;
        # antecipar um insumo de um PA que continua esperando outros insumos não muda nada sozinho
        if not (cmp["liberados"] or cmp["ganham_previsao"] or cmp["dias_ganhos"] - cmp["dias_perdidos"] > 0):
            continue
        ranking.append((p, aj, cmp, r2))
    ranking.sort(key=lambda x: (-len(x[2]["liberados"]), -(x[2]["dias_ganhos"] - x[2]["dias_perdidos"]),
                                -len(x[2]["melhoram"])))
    out = []
    for pos, (p, aj, cmp, r2) in enumerate(ranking[:10], 1):
        g = _ganho_sim(cmp)
        prio = 1 if (g["pas_liberados"] >= 2 or g["dias_reduzidos"] >= 30) else 2
        quem = _nomes(ctx, cmp["liberados"] or cmp["melhoram"])
        desc = (f"Se o fornecedor entregar o PC {p.numero} de {ctx.desc_insumo(p.codigo)} ({_br(p.qtd)} {ctx.res.insumos[p.codigo]['um']}) "
                f"hoje em vez de {_dmy(p.data)}, {_plural(g['pas_liberados'], 'PA fica completo', 'PAs ficam completos')} e "
                f"{_plural(g['pas_melhoram'], 'PA melhora', 'PAs melhoram')} a previsão "
                f"({_br(g['dias_reduzidos'], 0)} dias de atraso a menos no total). Beneficiados: {quem}. "
                f"É o nº {pos} do ranking de antecipações — vale negociar com o fornecedor.")
        out.append(_sug("alavanca_antecipacao", (f"Antecipar o PC {p.numero} ({ctx.cod(p.codigo)}) libera {_plural(g['pas_liberados'], 'PA', 'PAs')}" if g["pas_liberados"] else
                         f"Antecipar o PC {p.numero} ({ctx.cod(p.codigo)}) melhora {_plural(g['pas_melhoram'], 'PA', 'PAs')} (−{_br(g['dias_reduzidos'], 0)} dias)"),
                        desc, prio, [ctx.pa_json(ctx.pa[o]) for o in (cmp["liberados"] + [o for o in cmp["melhoram"] if o not in cmp["liberados"]])[:20]],
                        [p.codigo], antes=dict(carteira=ctx.carteira, pc=dict(numero=p.numero, quantidade=p.qtd, data=_iso(p.data))),
                        depois=dict(carteira=_snap_carteira(r2), pc=dict(numero=p.numero, quantidade=p.qtd, data=_iso(ctx.hoje))),
                        ganho=g, acao=dict(decisoes=[], ajustes_pc=[_ajuste_json(aj)]),
                        posicao_ranking=pos, impacto=cmp["linhas"]))
    return out


def _sozinho(ctx: _Contexto, c: CalcLinha) -> int:
    """Data em que o insumo cobriria esta linha se o PA fosse o 1º da fila."""
    if c.disp + ctx.pc_ate(c.g.codigo, c.data_nec) >= c.nec:
        return 0
    for p in sorted(ctx.res.pcs.get(c.g.codigo, []), key=lambda p: p.data):
        if c.disp + ctx.pc_ate(c.g.codigo, p.data) >= c.nec:
            return p.data
    lt = c.lead_time
    return SEM_PREVISAO if lt in (None, "") else ctx.hoje + int(lt)


def _troca_ordem(ctx: _Contexto, sim: _Simulador, cota: int, tol: int) -> list[dict]:
    topo = ctx.prio_topo()
    cands = []
    for pl in ctx.com_falta():
        if pl.decisao.prioridade not in (None, "") and float(pl.decisao.prioridade) <= topo:
            continue
        falta = [c for c in ctx.por_pa[pl.ordem] if c.n > 0]
        alone = max(_sozinho(ctx, c) for c in falta)
        atual = pl.completos_em if isinstance(pl.completos_em, int) else SEM_PREVISAO
        # só faz sentido se há alguém à frente na fila
        if alone < atual and pl.rank_com_prio > 1:
            cands.append((atual - alone, -pl.insumos_em_falta, pl))
    cands.sort(key=lambda x: (-x[0], -x[1]))
    out, com_custo_lst = [], []
    for _, _, pl in cands[:cota]:
        r2 = sim.rodar(prioridades={pl.ordem: topo})
        if r2 is None:
            break
        novo = next(p for p in r2.carteira if p.ordem == pl.ordem)
        if not (_prev(novo) < _prev(pl) or (_prev(novo) == _prev(pl) and novo.insumos_em_falta < pl.insumos_em_falta)):
            continue
        cmp = _comparar(ctx.res, r2, tol)
        outros_pioram = [o for o in cmp["pioram"] if o != pl.ordem]
        g = _ganho_sim(cmp)
        dias_pa = None if INF in (_prev(pl), _prev(novo)) else _prev(pl) - _prev(novo)
        com_custo = bool(outros_pioram)
        if com_custo and g["dias_reduzidos"] <= 0 and not cmp["liberados"]:
            continue          # troca que piora a carteira no total — não sugerir
        if com_custo and not dias_pa and pl.ordem not in cmp["liberados"]:
            continue          # a data do próprio PA não muda e outro piora — não vale a troca
        passou = [p for p in ctx.res.carteira if not p.fora and p.rank_com_prio < pl.rank_com_prio
                  and p.entrega is not None and pl.entrega is not None and p.entrega <= pl.entrega]
        ganho_pa = ("passa a ter previsão" if pl.previsao is None and novo.previsao is not None else
                    f"{_br(dias_pa, 0)} dias antes" if dias_pa else "com menos insumos em falta")
        desc = (f"Dar prioridade {_br(topo)} ao {pl.pa} (entrega {_dmy(pl.entrega)}, hoje é o {pl.rank_com_prio}º da fila): "
                f"a previsão vai de {_dmy(pl.previsao)} para {_dmy(novo.previsao)} ({ganho_pa}). ")
        if com_custo:
            desc += (f"Custo: {_plural(len(outros_pioram), 'PA piora', 'PAs pioram')} — {_nomes(ctx, outros_pioram)} "
                     f"(+{_br(cmp['dias_perdidos'], 0)} dias somados). Avalie com o comercial antes de aplicar.")
            titulo = f"Troca com custo: adiantar o {pl.pa} ({_plural(len(outros_pioram), 'PA piora', 'PAs pioram')})"
            prio = 3
        else:
            desc += ("Nenhum outro PA piora" + (f" além de {tol} dia(s)" if tol else "") + "." +
                     (f" Ele passa na frente de {len(passou)} PA(s) com entrega igual ou anterior." if passou else ""))
            titulo = f"Adiantar o {pl.pa} na fila ({ganho_pa}, ninguém piora)"
            prio = 1 if (novo.insumos_em_falta == 0 or (dias_pa or 0) >= 7) else 2
        (com_custo_lst if com_custo else out).append(_sug("troca_ordem", titulo, desc, prio, [ctx.pa_json(pl)] + [ctx.pa_json(ctx.pa[o]) for o in outros_pioram[:10]],
                        sorted({c.g.codigo for c in ctx.por_pa[pl.ordem] if c.n > 0}),
                        antes=dict(pa=_snap_pa(pl), ordem_atendimento=pl.rank_com_prio, carteira=ctx.carteira),
                        depois=dict(pa=_snap_pa(novo), ordem_atendimento=novo.rank_com_prio, carteira=_snap_carteira(r2)),
                        ganho=dict(g, dias_pa=dias_pa), acao=dict(decisoes=[ctx.decisao_json(pl.ordem, topo)], ajustes_pc=[]),
                        com_custo=com_custo, pioram=[dict(ctx.pa_json(ctx.pa[o]), **next(
                            (dict(previsao_antes=l["previsao_antes"], previsao_depois=l["previsao_depois"], dias=l["dias"])
                             for l in cmp["linhas"] if l["ordem_pa"] == o), {})) for o in outros_pioram],
                        impacto=cmp["linhas"]))
    # trocas com custo: só as de maior ganho líquido
    com_custo_lst.sort(key=lambda s: (-s["ganho"]["pas_liberados"], -s["ganho"]["dias_reduzidos"]))
    return out + com_custo_lst[:MAX_COM_CUSTO]


def _pa_travado(ctx: _Contexto, sim: _Simulador, cota: int) -> list[dict]:
    cands = []
    for pl in ctx.com_falta():
        linhas = ctx.por_pa[pl.ordem]
        trava = [c for c in linhas if c.ae > 0 and (c.af >= SEM_PREVISAO or c.af > ctx.hoje + DIAS_LONGE)]
        if not trava:
            continue
        if pl.decisao.prioridade not in (None, "") and float(pl.decisao.prioridade) >= PRIO_FIM:
            continue
        # insumos que ele consome e que faltam para PAs depois dele na fila
        bloqueia = 0
        for c in linhas:
            if c.nec <= 0 or c.n >= c.nec:
                continue
            bloqueia += sum(1 for r in ctx.ranks_falta.get(c.g.codigo, ()) if r > pl.rank_com_prio)
        if bloqueia:
            cands.append((bloqueia, pl, trava))
    cands.sort(key=lambda x: -x[0])
    out = []
    for _, pl, trava in cands[:cota]:
        r2 = sim.rodar(prioridades={pl.ordem: PRIO_FIM})
        if r2 is None:
            break
        novo = next(p for p in r2.carteira if p.ordem == pl.ordem)
        if _prev(novo) > _prev(pl):
            continue
        cmp = _comparar(ctx.res, r2)
        outros = [o for o in cmp["melhoram"] if o != pl.ordem]
        if not outros:
            continue
        g = _ganho_sim(cmp)
        motivo = "; ".join(f"{ctx.desc_insumo(c.g.codigo)} (comprar {_br(c.ae)} {c.g.um}, "
                           + ("sem lead time cadastrado" if c.af >= SEM_PREVISAO else f"chega {_dmy(c.af)}") + ")"
                           for c in trava[:3])
        desc = (f"O {pl.pa} (entrega {_dmy(pl.entrega)}) vai atrasar de qualquer jeito: falta {motivo}. "
                f"Enquanto isso ele reserva insumos que completariam outros pedidos. Mandando-o para o fim da fila, "
                f"{_plural(len(outros), 'PA melhora', 'PAs melhoram')} "
                f"({_plural(len([o for o in cmp['liberados'] if o != pl.ordem]), 'fica completo', 'ficam completos')}) "
                f"e a previsão dele continua {_dmy(novo.previsao)}. Beneficiados: {_nomes(ctx, outros)}.")
        prio = 1 if (any(o != pl.ordem for o in cmp["liberados"]) or len(outros) >= 2) else 2
        out.append(_sug("pa_travado", f"{pl.pa} (pedido {pl.pedido_cliente or '-'}) está travado e segura insumos de {_plural(len(outros), 'outro PA', 'outros PAs')}",
                        desc, prio, [ctx.pa_json(pl)] + [ctx.pa_json(ctx.pa[o]) for o in outros[:20]],
                        sorted({c.g.codigo for c in trava}),
                        antes=dict(pa=_snap_pa(pl), carteira=ctx.carteira),
                        depois=dict(pa=_snap_pa(novo), carteira=_snap_carteira(r2)),
                        ganho=g, acao=dict(decisoes=[ctx.decisao_json(pl.ordem, PRIO_FIM)], ajustes_pc=[]),
                        impacto=cmp["linhas"]))
    return out


def _dono(ctx, cod) -> str:
    """Dono do estoque da conta (texto "[estoque DONO]" da descrição): insumo de cliente → cobrar o envio, não comprar."""
    d = (ctx.res.insumos.get(cod, {}).get("descricao") or "")
    return d.split(" [estoque ")[-1].rstrip("]").split(":")[0].strip() if " [estoque " in d else ""


def _falta_pequena(ctx: _Contexto, sim: _Simulador, cota: int) -> list[dict]:
    cands = []
    for pl in ctx.com_falta():
        falta = [c for c in ctx.por_pa[pl.ordem] if round(c.n, 3) > 0]      # "falta 0 KG" (resto de arredondamento) não é falta
        if not falta:
            continue
        frac = max(c.n / c.nec for c in falta if c.nec > 0) if falta else 1
        if pl.insumos_em_falta == 1 or frac < FALTA_MINIMA:
            cands.append((frac >= FALTA_MINIMA, pl.insumos_em_falta, frac, -(pl.atraso or 0), pl, falta))
    cands.sort(key=lambda x: x[:4])
    out = []
    for pos, (_, _, frac, _, pl, falta) in enumerate(cands):
        ajustes, partes = [], []
        for c in falta:
            cod, um = c.g.codigo, c.g.um
            if c.n - c.ae > 0:
                ant = _antecipar_pcs(ctx, cod, c.o)
                ajustes += ant
                if ant:
                    partes.append(f"antecipar {', '.join('PC ' + a.numero for a in ant)} de {ctx.desc_insumo(cod)} "
                                  f"(cobre {_br(c.n - c.ae)} {um}, hoje chega {_dmy(c.o)})")
            if round(c.ae, 3) > 0:
                # para este PA ficar coberto, é preciso cobrir a falta acumulada da fila até ele
                qtd = max(c.ae, c.l - (c.disp + c.ad))
                lt = c.lead_time
                data = ctx.hoje + int(lt) if lt not in (None, "") else None
                if data is not None:
                    ajustes.append(AjustePC(cod, "", qtd, data, "Simulação: compra nova"))
                dono = _dono(ctx, cod)
                verbo = f"cobrar de {dono} o envio de" if dono and dono.upper() != "LIPSON" else "comprar"
                partes.append(f"{verbo} {_br(qtd)} {um} de {ctx.desc_insumo(cod)}"
                              + (f" (o PA precisa de {_br(c.ae)}; o resto é de PAs antes na fila)" if qtd - c.ae > 0.001 else "")
                              + (f", chega {_dmy(data)}" if data else " — cadastre o lead time"))
        r2 = sim.rodar(ajustes=ajustes) if (ajustes and pos < cota) else None
        maior = max(falta, key=lambda c: c.n / c.nec if c.nec else 1)
        txt_falta = f"falta só {_br(maior.n)} {maior.g.um} de {ctx.desc_insumo(maior.g.codigo)} ({_pct(maior.n / maior.nec)} da necessidade)" \
            if pl.insumos_em_falta == 1 else f"faltam {pl.insumos_em_falta} insumos, todos com menos de {_pct(FALTA_MINIMA)} da necessidade"
        desc = f"O {pl.pa} (entrega {_dmy(pl.entrega)}, previsão {_dmy(pl.previsao)}) {txt_falta}. Para liberar: {'; '.join(partes) or 'verificar o insumo'}."
        depois, ganho, impacto = dict(acoes=partes), dict(pas_liberados=0, dias_reduzidos=0), None
        if r2 is not None:
            novo = next(p for p in r2.carteira if p.ordem == pl.ordem)
            cmp = _comparar(ctx.res, r2)
            ganho = _ganho_sim(cmp)
            depois.update(pa=_snap_pa(novo), carteira=_snap_carteira(r2))
            impacto = cmp["linhas"]
            desc += f" Simulado: a previsão do {pl.pa} vai para {_dmy(novo.previsao)}."
            if _prev(novo) >= _prev(pl) and novo.insumos_em_falta >= pl.insumos_em_falta:
                continue      # ação não ajuda (ex.: lead time longo demais)
        prio = 1 if frac < FALTA_MINIMA else 2
        out.append(_sug("falta_pequena", (f"{pl.pa}: falta pouco para liberar ({_pct(frac)} de {ctx.cod(maior.g.codigo)})" if frac < FALTA_MINIMA
                         else f"{pl.pa}: só falta 1 insumo ({ctx.desc_insumo(maior.g.codigo)[:32]})")
                        if pl.insumos_em_falta == 1 else f"{pl.pa}: faltas mínimas em {pl.insumos_em_falta} insumos",
                        desc, prio, [ctx.pa_json(pl)], sorted({c.g.codigo for c in falta}),
                        antes=dict(pa=_snap_pa(pl), faltas=[dict(codigo=c.g.codigo, falta=c.n, necessidade=c.nec,
                                                                 pc_cobre=c.n - c.ae, comprar=c.ae, um=c.g.um) for c in falta]),
                        depois=depois, ganho=ganho,
                        acao=dict(decisoes=[], ajustes_pc=[_ajuste_json(a) for a in ajustes]) if ajustes else None,
                        impacto=impacto))
    return out


def _alavanca_compra(ctx: _Contexto, sim: _Simulador, cota: int) -> list[dict]:
    so_este: dict[str, list] = {}
    for pl in ctx.com_falta():
        compra = {c.g.codigo for c in ctx.por_pa[pl.ordem] if c.ae > 0}
        if len(compra) == 1:
            so_este.setdefault(compra.pop(), []).append(pl)
    rank = sorted(so_este.items(), key=lambda kv: (-len(kv[1]), -ctx.res.insumos[kv[0]]["comprar_total"]))
    out = []
    for pos, (cod, pls) in enumerate(rank[:10], 1):
        ins = ctx.res.insumos[cod]
        qtd, lt, um = ins["comprar_total"], ins["lead_time"], ins["um"]
        if qtd <= 0:
            continue
        completos_so_com_compra = [p.ordem for p in pls if all(c.n - c.ae <= 0 for c in ctx.por_pa[p.ordem] if c.n > 0)]
        ajustes, r2, cmp = [], None, None
        if lt not in (None, "") and len(out) < cota:
            ajustes = [AjustePC(cod, "", qtd, ctx.hoje + int(lt), "Simulação: compra nova")]
            r2 = sim.rodar(ajustes=ajustes)
            cmp = _comparar(ctx.res, r2) if r2 is not None else None
        ganho = _ganho_sim(cmp) if cmp else dict(pas_liberados=len(completos_so_com_compra), dias_reduzidos=0)
        ganho["pas_dependem_so_deste"] = len(pls)
        chega = f"se pedir hoje chega {_dmy(ctx.hoje + int(lt))}" if lt not in (None, "") else "sem lead time cadastrado"
        desc = (f"{_plural(len(pls), 'PA tem', 'PAs têm')} como ÚNICA compra pendente o insumo {ctx.desc_insumo(cod)}: "
                f"{_nomes(ctx, [p.ordem for p in pls])}. Comprando {_br(qtd)} {um} (falta total da carteira; {chega}), " +
                (f"{_plural(len(completos_so_com_compra), 'deles fica', 'deles ficam')} dependendo só de PCs já existentes."
                 if completos_so_com_compra else "mesmo assim ainda há PCs já existentes a aguardar."))
        if cmp:
            desc += (f" Simulado: {_plural(ganho['pas_liberados'], 'PA fica completo', 'PAs ficam completos')} e "
                     f"{_br(ganho['dias_reduzidos'], 0)} dias de atraso a menos na carteira.")
        if cmp and ganho["pas_liberados"] == 0 and not ganho["dias_reduzidos"]:
            continue          # simulado e não muda nada: não é sugestão
        prio = 1 if len(pls) >= 3 else 2
        if cmp and ganho["pas_liberados"] == 0 and ganho["dias_reduzidos"] < 7:
            prio = 3          # simulado: ganho pequeno
        out.append(_sug("alavanca_compra", f"Comprar {cod} destrava {_plural(len(pls), 'PA', 'PAs')} (nº {pos} do ranking)",
                        desc, prio, [ctx.pa_json(p) for p in pls], [cod],
                        antes=dict(carteira=ctx.carteira, comprar_total=qtd, lead_time=lt),
                        depois=dict(carteira=_snap_carteira(r2)) if r2 is not None else dict(observacao="não simulado (sem lead time)"),
                        ganho=ganho, acao=dict(decisoes=[], ajustes_pc=[_ajuste_json(a) for a in ajustes]) if ajustes else None,
                        posicao_ranking=pos, impacto=cmp["linhas"] if cmp else None))
    return out
