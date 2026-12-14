"""Visões derivadas do resultado do motor: IMPACTO DA PRIORIZAÇÃO, EXTRATO DO INSUMO,
PEDIDOS DE COMPRA (considerados e atrasados)."""
from __future__ import annotations

from . import textos
from .core import (SEM_PREVISAO, Resultado, ddmm, fixed4, serial_to_date)


def _linhas_pa(res: Resultado):
    por_pa = {}
    for c in res.calc:
        por_pa.setdefault(c.pa_linha.ordem, []).append(c)
    return por_pa


def _cli(res, c):
    return res.insumos.get(c.g.codigo, {}).get("codigo_cliente")


def _passou(c, cli=None):
    base = f"• {textos.cod_txt(c.g.codigo, cli)} {(c.g.descricao or '')[:40].strip()}: "
    return base + (f"passa a faltar {textos.br(c.n)} {c.g.um} — comprar" if c.ae > 0 else f"passa a esperar o pedido que chega {textos.dt(c.o)}")


def impacto(res: Resultado) -> dict:
    """Antes (só pela data) × Depois (com a prioridade) — aba IMPACTO PRIORIZAÇÃO."""
    por_pa = _linhas_pa(res)
    linhas = []
    for pl in sorted(res.carteira, key=lambda c: c.rank_com_prio):
        cl = por_pa.get(pl.ordem, [])
        item = dict(ordem_atendimento="—" if pl.fora else pl.rank_com_prio,
                    prioridade=pl.decisao.prioridade, pa=pl.pa, produto=pl.descricao,
                    entrega=pl.entrega, ordem_pa=pl.ordem, ordem_por_data=pl.rank_sem_prio)
        if pl.fora:
            item.update(falta_antes=None, previsao_antes=pl.decisao.situacao,
                        falta_depois=None, previsao_depois=pl.decisao.situacao,
                        efeito="", passaram="", deixaram="", o_que_falta_depois="")
            linhas.append(item)
            continue
        g = sum(1 for c in cl if c.r > 0)
        i = sum(1 for c in cl if c.n > 0)

        def prev(nfalta, campo):
            if pl.entrega is None:
                return "SEM DATA"
            if nfalta == 0:
                return max(pl.entrega, res.hoje + pl.lt)
            mx = max((getattr(c, campo) for c in cl), default=0)
            return "SEM PREVISÃO" if mx >= SEM_PREVISAO else max(pl.entrega, mx + pl.lt, res.hoje + pl.lt)
        h = prev(g, "ah")
        j = prev(i, "af")
        hn, jn = isinstance(h, int), isinstance(j, int)
        if hn and jn:
            if j > h:
                ef = f"PIOROU: +{j - h} dias"
            elif j < h:
                ef = f"MELHOROU: {j - h} dias"
            else:
                ef = None
        elif hn:
            ef = "PIOROU: ficou sem previsão"
        elif jn:
            ef = "MELHOROU: passou a ter previsão"
        else:
            ef = None
        if ef is None:
            ef = (f"PIOROU: +{i - g} insumos em falta" if i > g else
                  f"MELHOROU: {i - g} insumos em falta" if i < g else "SEM MUDANÇA")
        ordenadas = sorted([c for c in cl if c.w is not None], key=lambda c: c.x)[:45]
        item.update(falta_antes=g, previsao_antes=h, falta_depois=i, previsao_depois=j, efeito=ef,
                    passaram="\n".join(c.msg_v for c in ordenadas if c.msg_v),
                    deixaram="\n".join(c.msg_ak for c in ordenadas if c.msg_ak),
                    o_que_falta_depois="\n".join(c.msg_falta for c in ordenadas if c.msg_falta),
                    # versões claras para as telas (as de cima são iguais à planilha e ficam para validação)
                    passaram_txt="\n".join(_passou(c, _cli(res, c)) for c in ordenadas if c.msg_v),
                    deixaram_txt="\n".join(f"• {textos.cod_txt(c.g.codigo, _cli(res, c))} {(c.g.descricao or '')[:40].strip()}: deixa de faltar" for c in ordenadas if c.msg_ak),
                    o_que_falta_depois_txt="\n".join(t for t in (textos.falta_linha(c, res.pcs.get(c.g.codigo, []), res.hoje, _cli(res, c)) for c in ordenadas) if t))
        linhas.append(item)

    return dict(resumo=resumo_impacto(linhas), linhas=linhas)


def resumo_impacto(linhas: list) -> list[str]:
    """Frases do topo de "Mudar prioridades" (recalculadas só com as linhas que o usuário vê)."""
    def rot(it):
        e = it.get("entrega")
        if e is None or e == "":
            return it["pa"]
        return it["pa"] + f" (entrega {ddmm(e) if isinstance(e, (int, float)) else str(e)[8:10] + '/' + str(e)[5:7]})"
    priorizados = [it for it in linhas if it["prioridade"] not in (None, "")]
    sem_insumo = [rot(it) for it in linhas if it["falta_antes"] == 0 and (it["falta_depois"] or 0) > 0]
    pioraram = [rot(it) for it in linhas if it["efeito"].startswith("PIOROU")]
    melhoraram = [rot(it) for it in linhas if it["efeito"].startswith("MELHOROU")]
    if not priorizados:
        resumo = ["Nenhum PA priorizado. Defina a prioridade (1, 2, 3...) no Painel de Pedidos para simular o impacto."]
    else:
        lista = ", ".join(f"{it['pa']} (prior. {_n(it['prioridade'])})" for it in priorizados)
        resumo = [f"Priorizando {lista}: " + ("nenhum PA que estava completo ficou sem insumo." if not sem_insumo else
                  f"ficam SEM INSUMO para produzir {', '.join(sem_insumo)}, que estavam completos antes da priorização."),
                  "Pioraram: " + (", ".join(pioraram) + "  (veja PASSARAM A FALTAR)" if pioraram else "nenhum."),
                  "Melhoraram: " + (", ".join(melhoraram) if melhoraram else "nenhum.")]
    return resumo


def _n(v):
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


def extrato(res: Resultado, codigo: str) -> dict:
    """Conta bancária do insumo, PA a PA, na ordem de atendimento."""
    linhas = sorted([c for c in res.calc if c.g.codigo == codigo],
                    key=lambda c: (c.rank_ins or c.pa_linha.rank_com_prio, c.idx))
    if not linhas:
        return {}
    ins = res.insumos[codigo]
    saldo = ins["disponivel"]
    pcs = res.pcs.get(codigo, [])
    mov = []
    data_ant = 0          # antes do 1º PA: nenhum pedido contado ainda
    for c in linhas:
        pl = c.pa_linha
        entradas = c.m + c.nec - saldo
        d = c.data_nec
        # quais pedidos de compra entram (ou "saem", se a data deste PA é anterior à do PA de cima) nesta linha
        if d >= data_ant:
            entram = [p for p in pcs if data_ant < p.data <= d and p.qtd]
            sinal = 1
        else:
            entram = [p for p in pcs if d < p.data <= data_ant and p.qtd]
            sinal = -1
        mov.append(dict(ordem_pa=pl.ordem, ordem_atendimento="—" if pl.fora else pl.rank_com_prio, prioridade=pl.decisao.prioridade,
                        posicao_insumo="—" if pl.fora else c.rank_ins, por_que_posicao=c.pos_motivo,
                        prioridade_geral=getattr(pl.decisao, "prioridade_geral", None),
                        pa=pl.pa, descricao_pa=pl.descricao, pedido_cliente=pl.pedido_cliente, quantidade_pa=pl.qtde,
                        entrega=pl.entrega, precisa_ate=c.data_nec,
                        saldo_anterior=saldo, entradas_pc=round(entradas, 6),
                        pcs_entram=[dict(numero=p.numero, quantidade=sinal * p.qtd, data=p.data) for p in sorted(entram, key=lambda p: p.data)],
                        saque=c.nec, saldo_apos=c.m,
                        falta=c.n, pc_cobre=c.n - c.ae, pc_chega=c.o if (c.n - c.ae) > 0 else None, comprar=c.ae,
                        insumo_chega=c.af or None, situacao=c.status))
        saldo = c.m
        data_ant = d
    return dict(insumo=ins, saldo_inicial=ins["disponivel"], movimentos=mov, pedidos=res.pcs.get(codigo, []))


def pedidos_compra(res: Resultado, hoje: int) -> dict:
    """Todos os PCs considerados + lista de PCs ATRASADOS (data de entrega já passou)."""
    por_cod_pas = {}
    for c in res.calc:
        if c.nec > 0:
            por_cod_pas.setdefault(c.g.codigo, set()).add(c.pa_linha.pa)
    todos, atrasados = [], []
    for cod, lst in res.pcs.items():
        for p in lst:
            item = dict(codigo=cod, descricao=res.insumos[cod]["descricao"], numero=p.numero, quantidade=p.qtd,
                        data=p.data, data_original=None if p.origem == "MANUAL" else p.data_orig, origem=p.origem,
                        quantidade_original=None if p.origem == "MANUAL" else p.qtd_orig)
            todos.append(item)
            if p.qtd > 0 and p.data < hoje:
                atrasados.append(dict(item, dias_atraso=hoje - p.data,
                                      pas_dependentes=sorted(por_cod_pas.get(cod, set()))))
    atrasados.sort(key=lambda x: -x["dias_atraso"])
    return dict(todos=todos, atrasados=atrasados)
