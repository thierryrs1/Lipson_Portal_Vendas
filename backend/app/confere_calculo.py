"""CONFERÊNCIA INDEPENDENTE DO CÁLCULO (WEB51 — pedido do Guilherme, 09/12/2026: "erros de cálculo e motor me preocupam").

Refaz por fora, com contas simples e escritas separadas do motor, o que o motor tem de cumprir. Não usa as fórmulas do
motor: usa só as entradas dele (necessidade de cada PA, estoque, PCs, fila) e confere as saídas. Roda:
  * depois de cada carga (junto da conferência automática — regras 9 a 13);
  * no robô do cálculo (`auditoria/robo_calculo.py`), em cada simulação.

Regras
  9. Total do insumo: comprar = necessidade − disponível − PCs (nunca negativo); a soma do que cada PA manda comprar é esse
     total; a soma da necessidade dos PAs é a necessidade do insumo.
 10. Extrato do insumo: refeito unidade a unidade, na ordem da fila (estoque primeiro, depois os PCs pela data de chegada,
     depois a compra), cada PA tem de ter a mesma falta, a mesma compra e a mesma data de chegada que o motor mostra.
     Cliente que trocou a ordem dos PAs dele (prioridade dentro do cliente): confere o total do cliente, que tem de ser o
     mesmo que ele teria pela data (a prioridade de um cliente não tira nem dá material para outro).
 11. Limites de cada PA no insumo: 0 ≤ comprar ≤ falta ≤ necessidade.
 12. Previsão de entrega coerente: sem falta → previsão ≥ hoje + prazo de produção e ≥ entrega; com falta → previsão ≥
     chegada do último insumo + prazo de produção; atraso = previsão − entrega; insumos em falta = quantos têm falta.
 13. Fila pela data: dois PAs que entram na fila só pela data de necessidade não podem estar fora de ordem.
"""
from __future__ import annotations

from collections import defaultdict

TOL = 1e-3          # tolerância para dizer que dois números são diferentes
EPS = 1e-9          # resíduo no extrato (o motor usa 1e-6: aqui menor, para não esconder sobra pequena)
ESTOQUE, COMPRA = -10 ** 9, 10 ** 9


def _rel(a: float, b: float) -> float:
    return max(TOL, 1e-7 * max(abs(a), abs(b)))


def _fifo(qtds: list[float], G: float, pcs: list[tuple[int, float]]) -> list[list[tuple[float, int]]]:
    """Extrato bancário: cada necessidade, na ordem, pega o que houver (estoque → PCs pela data → compra)."""
    fila = ([[G, ESTOQUE]] if G > EPS else []) + [[q, d] for d, q in sorted(pcs) if q > EPS] + [[float("inf"), COMPRA]]
    out, i = [], 0
    for q in qtds:
        meus = []
        while q > EPS:
            u = min(q, fila[i][0])
            meus.append((u, fila[i][1]))
            fila[i][0] -= u
            q -= u
            if fila[i][0] <= EPS:
                i += 1
        out.append(meus)
    return out


def _resumo(meus, data_nec: int) -> tuple[float, float, int]:
    compra = sum(u for u, d in meus if d >= COMPRA)
    falta = sum(u for u, d in meus if d >= COMPRA or d > data_nec)
    atras = [d for u, d in meus if data_nec < d < COMPRA]
    return falta, compra, (max(atras) if atras else 0)


def conferir_motor(res, nome=lambda c: c, limite: int = 200, cliente_de: dict | None = None) -> dict:
    """Regras 10, 11 e 13 sobre o objeto do motor (out['_res']). Devolve conferências e achados.
    cliente_de (ordem do PA → cliente, tirado da tela): com ele, quem trocou a ordem e a ordem da prioridade são
    descobertos aqui, pela prioridade de cada PA — sem usar a marcação do motor."""
    achados, n = [], 0

    def ach(regra, texto):
        if len(achados) < limite:
            achados.append(dict(regra=regra, texto=texto))
    por_cod = defaultdict(list)
    for c in getattr(res, "calc", None) or []:
        por_cod[c.g.codigo].append(c)
    for cod, linhas in por_cod.items():
        if not linhas:
            continue
        G = linhas[0].disp
        pcs = [(p.data, p.qtd) for p in (res.pcs.get(cod) or [])]
        validas = [c for c in linhas if not (c.ignorado or c.pa_linha.fora)]
        for c in validas:
            n += 1
            if c.ae < -TOL or c.n < -TOL or c.ae > c.n + TOL or c.n > c.nec + TOL:
                ach(11, f"{nome(cod)} · {c.pa_linha.pa} (pedido {c.pa_linha.pedido_cliente or '—'}): comprar {c.ae:.3f}, falta {c.n:.3f}, necessidade {c.nec:.3f}")
        if not validas:
            continue
        r1 = any(getattr(c, "l_r1", None) is not None for c in linhas)
        prio_pos = {}                     # idx -> (cliente, posição na prioridade)
        if r1 and cliente_de is not None:
            grupos = defaultdict(list)
            for c in validas:
                mot = getattr(c, "pos_motivo", "") or ""
                if mot.startswith(("programado", "prioridade geral", "fora")):
                    continue
                grupos[cliente_de.get(c.pa_linha.ordem, "")].append(c)
            for k, cs in grupos.items():
                pd_ = sorted(cs, key=lambda c: (c.ord_dat, c.idx))
                pp = sorted(cs, key=lambda c: (1000 if c.pa_linha.decisao.prioridade in (None, "") else c.pa_linha.decisao.prioridade, c.ord_dat, c.idx))
                if [c.idx for c in pd_] != [c.idx for c in pp]:
                    for i_, c in enumerate(pp):
                        prio_pos[c.idx] = (k, i_)
        else:
            prio_pos = {c.idx: c.r1_troca for c in validas if getattr(c, "r1_troca", None) is not None}
        trocou = set(prio_pos)
        # ordem: na carga SAP com R1 o consumo de todos é pela data (ord_dat); na planilha, pela fila (rank_ins)
        chave = (lambda c: (c.ord_dat if c.ord_dat is not None else 10 ** 9, c.idx)) if r1 else (lambda c: (c.rank_ins, c.idx))
        ordem = sorted(linhas, key=chave)
        ext = _fifo([0.0 if (c.ignorado or c.pa_linha.fora) else c.nec for c in ordem], G, pcs)
        esp = {c.idx: _resumo(m, c.data_nec) for c, m in zip(ordem, ext)}
        # cliente que trocou (R1): conta FECHADA, sem laço por unidade (outro caminho que o do motor):
        #   R(t) = o que o cliente recebeu pela data com chegada até t (estoque vale sempre); C_k = necessidade acumulada
        #   dos PAs dele na ordem da prioridade; falta_k = min(nec, max(0, C_k − max(C_k−1, R(data do PA)))) e
        #   comprar_k = min(nec, max(0, C_k − max(C_k−1, R(sem compra))))
        receb = defaultdict(list)
        for c, m in zip(ordem, ext):
            if c.idx in trocou:
                receb[prio_pos[c.idx][0]].extend(m)
        repasse = {}
        for k, unid in receb.items():
            R = lambda t, unid=unid: sum(u for u, d in unid if d <= t and d < COMPRA)      # noqa: E731
            acum = 0.0
            for c in sorted([c for c in validas if c.idx in trocou and prio_pos[c.idx][0] == k], key=lambda c: (prio_pos[c.idx][1], c.idx)):
                ant, acum = acum, acum + c.nec
                f = min(c.nec, max(0.0, acum - max(ant, R(c.data_nec))))
                a = min(c.nec, max(0.0, acum - max(ant, R(COMPRA - 1))))
                repasse[c.idx] = (f, a, None)
        compra_cli = defaultdict(lambda: [0.0, 0.0])
        hoje = getattr(res, "hoje", None)
        ext_de = {x.idx: m for x, m in zip(ordem, ext)}
        for c in validas:
            n += 1
            f, a, o = repasse.get(c.idx) or esp[c.idx]
            if c.idx in trocou:
                compra_cli[prio_pos[c.idx][0]][0] += esp[c.idx][1]
                compra_cli[prio_pos[c.idx][0]][1] += c.ae
            if abs(c.n - f) > _rel(c.n, f) or abs(c.ae - a) > _rel(c.ae, a):
                ach(10, f"{nome(cod)} · {c.pa_linha.pa} (pedido {c.pa_linha.pedido_cliente or '—'}): o extrato dá falta {f:.3f} e comprar {a:.3f}; "
                        f"o motor mostra falta {c.n:.3f} e comprar {c.ae:.3f}")
                continue
            if o is not None and (c.n - c.ae > TOL or o) and o != (c.o if c.n - c.ae > TOL else 0):
                ach(10, f"{nome(cod)} · {c.pa_linha.pa} (pedido {c.pa_linha.pedido_cliente or '—'}): o PC que cobre chega no dia {o}, o motor mostra {c.o}")
            # data em que o material está em casa (PCP): só estoque = hoje; com PC = chegada do último PC (no mínimo amanhã);
            # com compra = sem data
            if hoje is not None and c.idx not in trocou and c.nec > TOL:
                m = ext_de[c.idx]
                n += 1
                if any(d >= COMPRA for u, d in m):
                    lib = None
                else:
                    dpc = [d for u, d in m if ESTOQUE < d < COMPRA]
                    lib = max(hoje + 1, max(dpc)) if dpc else hoje
                if (lib is None and c.lib < 10 ** 6) or (lib is not None and c.lib != lib):
                    ach(10, f"{nome(cod)} · {c.pa_linha.pa} (pedido {c.pa_linha.pedido_cliente or '—'}): material em casa no dia {lib}, o motor mostra {c.lib}")
        for k, (a, am) in compra_cli.items():
            n += 1
            if abs(a - am) > _rel(a, am):
                ach(10, f"{nome(cod)} · cliente {k} (trocou a ordem dos PAs dele): pela data o cliente compra {a:.3f}; somando os PAs dele o motor dá {am:.3f}")
        # 13: só pela data — quem precisa antes vem antes
        so_data = sorted([c for c in validas if (getattr(c, "pos_motivo", "") or "").startswith("data de necessidade")], key=lambda c: c.rank_ins)
        for a_, b_ in zip(so_data, so_data[1:]):
            n += 1
            if a_.data_nec > b_.data_nec and a_.pa_linha.ordem != b_.pa_linha.ordem:
                ach(13, f"{nome(cod)}: {a_.pa_linha.pa} (pedido {a_.pa_linha.pedido_cliente or '—'}) está na frente de {b_.pa_linha.pa} "
                        f"(pedido {b_.pa_linha.pedido_cliente or '—'}) na fila, mas precisa do material depois")
    return dict(conferencias=n, achados=achados)


def conferir_saida(out: dict, limite: int = 200) -> dict:
    """Regras 9 e 12 sobre a saída (o que as telas mostram)."""
    import datetime as dt
    achados, n = [], 0

    def ach(regra, texto):
        if len(achados) < limite:
            achados.append(dict(regra=regra, texto=texto))
    soma = defaultdict(lambda: [0.0, 0.0])
    for p in out.get("painel") or []:
        for x in p.get("insumos") or []:
            soma[x["codigo"]][1] += float(x.get("comprar") or 0)
    for i in out.get("insumos") or []:
        if i.get("ignorado"):
            continue
        n += 2
        c = i["codigo"]
        esp = max(0.0, float(i.get("necessidade_total") or 0) - float(i.get("disponivel") or 0) - float(i.get("pedidos_abertos") or 0))
        tot = float(i.get("comprar_total") or 0)
        if abs(esp - tot) > _rel(esp, tot):
            ach(9, f"{c}: comprar deveria ser {esp:.3f} (necessidade − disponível − PCs), o insumo mostra {tot:.3f}")
        if abs(soma[c][1] - tot) > _rel(soma[c][1], tot):
            ach(9, f"{c}: os PAs mandam comprar {soma[c][1]:.3f}, o total do insumo é {tot:.3f}")
    hoje = str(out.get("hoje") or "")[:10]
    d = lambda s: dt.date.fromisoformat(str(s)[:10])        # noqa: E731
    for p in out.get("painel") or []:
        if p.get("op_granel") or not p.get("entrega_considerada") or (p.get("situacao_pa") or "A PRODUZIR") not in ("A PRODUZIR", "GL FABRICADO"):
            continue
        n += 3
        rot = f"{p.get('pa')} (pedido {p.get('pedido_cliente') or '—'})"
        ins = p.get("insumos") or []
        nf = sum(1 for x in ins if float(x.get("falta") or 0) > 1e-9)
        if nf != (p.get("insumos_em_falta") or 0):
            ach(12, f"{rot}: {nf} insumo(s) com falta, a tela diz {p.get('insumos_em_falta')}")
        prev, ent = p.get("previsao"), p.get("entrega_considerada")
        if prev and p.get("atraso") is not None and (d(prev) - d(ent)).days != p["atraso"] and not p.get("data_programada"):
            ach(12, f"{rot}: atraso {p['atraso']} dia(s), mas previsão − entrega = {(d(prev) - d(ent)).days}")
        if p.get("data_programada") or not prev:
            continue
        lt = int(p.get("lt_considerado") or 0)
        if d(prev) < d(ent):
            ach(12, f"{rot}: previsão {prev} antes da entrega {ent}")
        base = max([d(hoje)] + [d(x["chega_em"]) for x in ins if x.get("chega_em") and x["chega_em"] != "sem previsão"
                                   and float(x.get("falta") or 0) > 1e-9])
        if (d(prev) - base).days < lt:
            ach(12, f"{rot}: previsão {prev} menos de {lt} dia(s) de produção depois do material ({base.isoformat()})")
    return dict(conferencias=n, achados=achados)


def conferir(out: dict) -> dict:
    a = conferir_saida(out)
    cli = {p["ordem_pa"]: p.get("cliente") or "" for p in out.get("painel") or [] if "ordem_pa" in p}
    b = conferir_motor(out.get("_res"), cliente_de=cli or None) if out.get("_res") is not None else dict(conferencias=0, achados=[])
    return dict(conferencias=a["conferencias"] + b["conferencias"], achados=a["achados"] + b["achados"])
