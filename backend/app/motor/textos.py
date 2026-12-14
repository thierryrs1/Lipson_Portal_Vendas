"""Textos CLAROS do portal (o que o planejador e o cliente leem).

Os números continuam vindo do motor validado contra a planilha (core.py). Aqui só se monta a
explicação em português simples, sem casas decimais inúteis e sem datas no passado:

- plano_insumo(): o "O QUE FAZER" do insumo, organizado POR MÊS. Para cada mês com falta: quanto
  precisa receber e até quando (a data da primeira falta do mês; necessidades que já venceram passam
  para HOJE), quais pedidos antecipar e quanto de cada (com o saldo que sobra do pedido) e, se os
  pedidos não bastam, quanto comprar e até quando pedir.
- falta_linha(): o "O QUE FALTA" de um insumo dentro de um PA.
- mensagem_cliente(): a mensagem pronta para o cliente.
- alerta_excesso(): aviso de compra acima do necessário.
"""
from __future__ import annotations

import re

import datetime as _dt
from typing import Optional

from .core import SEM_DATA, SEM_PREVISAO, serial_to_date

MESES = ["JANEIRO", "FEVEREIRO", "MARÇO", "ABRIL", "MAIO", "JUNHO", "JULHO", "AGOSTO", "SETEMBRO",
         "OUTUBRO", "NOVEMBRO", "DEZEMBRO"]
EPS = 0.0001


# ------------------------------------------------------------------ formatação
def br(v, casas: int = 2) -> str:
    """1234.5 -> '1.234,5' ; 5150.0 -> '5.150' (sem casas inúteis)."""
    if v is None:
        return ""
    v = float(v)
    if abs(v - round(v)) < 0.005:
        return f"{round(v):,}".replace(",", ".")
    s = f"{v:,.{casas}f}".rstrip("0").rstrip(",.")
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def dt(n: Optional[int]) -> str:
    d = serial_to_date(n) if n else None
    return d.strftime("%d/%m/%Y") if d else ""


def dm(n: Optional[int]) -> str:
    d = serial_to_date(n) if n else None
    return d.strftime("%d/%m") if d else ""


def _mes(n: int) -> str:
    d = serial_to_date(n)
    return f"{d.year:04d}-{d.month:02d}"


def _rot_mes(chave: str) -> str:
    a, m = chave.split("-")
    return f"{MESES[int(m) - 1]}/{a}"


def _dias(n: int) -> str:
    return "1 dia" if n == 1 else f"{n} dias"


# ------------------------------------------------------------------ plano do insumo (O QUE FAZER)
def plano_insumo(cod: str, linhas, pcs, disponivel: float, lead_time, hoje: int, um: str) -> dict:
    """linhas = CalcLinha do insumo; pcs = pedidos de compra (já com ajustes do planejador).

    Segue a mesma 'conta bancária' do motor: os PAs consomem na ORDEM DE ATENDIMENTO; cada um precisa
    que o estoque + pedidos que chegaram até a data dele cubra o consumo acumulado até ele."""
    lt = None if lead_time in (None, "") else int(lead_time)
    # consumos com data (os sem data de entrega ficam fora do plano e são avisados)
    uso = sorted([c for c in linhas if c.nec > 0 and c.data_nec < SEM_PREVISAO], key=lambda c: (c.rank_ins or c.pa_linha.rank_com_prio))
    sem_data = sum(c.nec for c in linhas if c.nec > 0 and c.data_nec >= SEM_PREVISAO)
    acum, req = 0.0, []                       # (data efetiva, data original, consumo acumulado, linha)
    for c in uso:
        acum += c.nec
        req.append((max(c.data_nec, hoje), c.data_nec, acum, c))
    # chegadas: estoque hoje + pedidos (pedido atrasado conta como já chegado, igual ao motor).
    # Linhas do mesmo pedido com a mesma data viram uma só.
    agrup: dict[tuple, dict] = {}
    for p in pcs:
        if p.qtd <= 0:
            continue
        k = (p.numero, p.data)
        a = agrup.setdefault(k, dict(numero=p.numero, data=p.data, qtd=0.0, origem=p.origem))
        a["qtd"] += float(p.qtd)
    ped = sorted(agrup.values(), key=lambda p: (p["origem"] == "MANUAL", p["data"]))
    for p in ped:
        p["resto"] = p["qtd"]
    extra: list[tuple[int, float]] = []       # antecipações e compras já planejadas: (data, qtd)

    def oferta(ate: int) -> float:
        return disponivel + sum(p["resto"] for p in ped if p["data"] <= ate) + sum(q for d, q in extra if d <= ate)

    # grupos: primeiro o que JÁ VENCEU (data antes de hoje → precisa o quanto antes), depois mês a mês
    grupos: dict[str, list] = {}
    for r in req:
        grupos.setdefault("0-vencido" if r[1] < hoje else _mes(r[0]), []).append(r)

    passos, avisados = [], set()
    for chave in sorted(grupos):
        rs = grupos[chave]
        faltando = [r for r in rs if oferta(r[0]) + EPS < r[2]]
        vencido = chave == "0-vencido"
        falta_motor = sum(r[3].n for r in rs)          # o que o motor mostra como falta nessas datas
        if not faltando and not (vencido and falta_motor > EPS):
            continue
        alvo = min(r[0] for r in faltando) if faltando else hoje   # 1ª falta do grupo (nunca antes de hoje)
        # regra confirmada pelo Guilherme (04/12/2026): a necessidade do MÊS INTEIRO tem de estar em casa na 1ª data de
        # falta do mês. O consumo segue a fila do motor (as linhas que estão na frente também consomem), senão a ação
        # não resolve a falta que a tela mostra.
        precisa = max(0.0, max(r[2] for r in rs) - oferta(alvo))   # tudo o que o grupo consome, até a 1ª falta
        passo = dict(mes=chave, vencido=vencido, rotulo="JÁ VENCIDO" if vencido else _rot_mes(chave),
                     receber=precisa, falta_nas_datas=falta_motor, ate=alvo, ate_e_hoje=alvo == hoje,
                     de=min(r[1] for r in rs), ate_original=max(r[1] for r in rs),
                     necessidade=sum(r[3].nec for r in rs), cobrar=[], antecipar=[], comprar=None)
        # pedidos que chegaram (ou chegam hoje) DEPOIS da necessidade e com que o plano conta: cobrar / confirmar
        for p in ped:
            k = (p["numero"], p["data"])
            if p["data"] <= hoje and p["data"] > passo["de"] and p["resto"] > EPS and k not in avisados:
                avisados.add(k)
                passo["cobrar"].append(dict(numero=p["numero"], quantidade=p["resto"], data=p["data"], hoje=p["data"] == hoje))
        if precisa <= EPS and not passo["cobrar"]:
            continue
        falta = precisa
        for p in ped:                                   # 1º: antecipar pedidos que chegam depois
            if falta <= EPS:
                break
            if p["data"] <= alvo or p["resto"] <= EPS:
                continue
            q = min(p["resto"], falta)
            parcial = p["resto"] < p["qtd"] - EPS       # este pedido já foi antecipado em parte antes
            p["resto"] -= q
            extra.append((alvo, q))
            falta -= q
            passo["antecipar"].append(dict(numero=p["numero"], quantidade_pc=p["qtd"], chegada=p["data"], antecipar=q,
                                           saldo_que_fica=p["resto"], era_saldo=parcial, origem=p["origem"]))
        if falta > EPS:                                 # 2º: comprar o que os pedidos não cobrem
            c = dict(quantidade=falta, lead_time=lt)
            if lt is not None:
                c.update(pedir_ate=alvo - lt, urgente=alvo - lt < hoje, chega_se_pedir_hoje=hoje + lt,
                         dias_depois=0 if vencido else max(0, hoje + lt - alvo))
            passo["comprar"] = c
            extra.append((alvo, falta))
        passos.append(passo)

    tot_ant = sum(a["antecipar"] for p in passos for a in p["antecipar"])
    compras = [p["comprar"] for p in passos if p["comprar"]]
    n_ped = len({(a["numero"], a["chegada"]) for p in passos for a in p["antecipar"]})
    resumo = dict(antecipar=tot_ant, pedidos_antecipar=n_ped, comprar=sum(c["quantidade"] for c in compras),
                  comprar_hoje=sum(c["quantidade"] for c in compras if c.get("urgente")),
                  primeira_data=passos[0]["ate"] if passos else None, sem_data=sem_data)
    return dict(passos=passos, resumo=resumo, texto=_texto_plano(passos, resumo, um, hoje),
                proxima_acao=_proxima(passos, um, hoje))


def _txt_pc(a: dict, um: str) -> str:
    nome = f"PC {a['numero']}" if a["numero"] and a["numero"] != "MANUAL" else "pedido manual"
    if a["era_saldo"]:
        base = f"Antecipar o saldo do {nome}: {br(a['antecipar'])} {um} (chegada atual {dt(a['chegada'])})"
    elif a["antecipar"] >= a["quantidade_pc"] - EPS:
        base = f"Antecipar o {nome} inteiro: {br(a['antecipar'])} {um} (chegada atual {dt(a['chegada'])})"
    else:
        base = f"Antecipar {br(a['antecipar'])} {um} do {nome} de {br(a['quantidade_pc'])} (chegada atual {dt(a['chegada'])})"
    if a["saldo_que_fica"] > EPS:
        base += f" → o saldo de {br(a['saldo_que_fica'])} {um} pode continuar para {dt(a['chegada'])}"
    return base


def _txt_compra(c: dict, um: str, hoje: int) -> str:
    q = f"{br(c['quantidade'])} {um}"
    if c["lead_time"] is None:
        return f"Comprar {q} — insumo SEM LEAD TIME cadastrado: não dá para dizer quando chega"
    if c["urgente"]:
        t = f"Comprar {q} HOJE (URGENTE) — lead time de {_dias(c['lead_time'])}, chega {dt(c['chega_se_pedir_hoje'])}"
        if c["dias_depois"] > 0:
            t += f", {_dias(c['dias_depois'])} depois do necessário"
        return t
    return f"Comprar {q} — pedir até {dt(c['pedir_ate'])} (lead time de {_dias(c['lead_time'])})"


def _texto_plano(passos, resumo, um, hoje) -> str:
    if not passos:
        return ""
    r = []
    if resumo["antecipar"] > EPS:
        r.append(f"antecipar {br(resumo['antecipar'])} {um} ({resumo['pedidos_antecipar']} pedido{'s' if resumo['pedidos_antecipar'] > 1 else ''})")
    if resumo["comprar"] > EPS:
        t = f"comprar {br(resumo['comprar'])} {um}"
        if resumo["comprar_hoje"] > EPS:
            t += f" (pedir hoje: {br(resumo['comprar_hoje'])})" if resumo["comprar_hoje"] < resumo["comprar"] - EPS else " (tudo para pedir hoje)"
        r.append(t)
    cob = [x for p in passos for x in p["cobrar"]]
    n_at, n_hj = sum(1 for x in cob if not x["hoje"]), sum(1 for x in cob if x["hoje"])
    if n_at:
        r.append(f"cobrar {n_at} pedido{'s' if n_at > 1 else ''} atrasado{'s' if n_at > 1 else ''}")
    if n_hj:
        r.append(f"confirmar {n_hj} recebimento{'s' if n_hj > 1 else ''} de hoje")
    linhas = ["RESUMO: " + " · ".join(r)]
    for p in passos:
        if p["vencido"]:
            per = dt(p["de"]) if p["de"] == p["ate_original"] else f"de {dt(p['de'])} a {dt(p['ate_original'])}"
            if p["receber"] > EPS:
                linhas.append(f"JÁ VENCIDO — receber {br(p['receber'])} {um} o quanto antes (necessidades {per})")
            else:
                linhas.append(f"JÁ VENCIDO — a falta de {br(p['falta_nas_datas'])} {um} (necessidades {per}) fica coberta por pedidos que já deviam ter chegado ou chegam hoje")
        else:
            quando = f"HOJE ({dt(p['ate'])})" if p["ate_e_hoje"] else f"{dt(p['ate'])} (1ª falta do mês)"
            linhas.append(f"{p['rotulo']} — receber {br(p['receber'])} {um} até {quando}")
        for x in p["cobrar"]:
            if x["hoje"]:
                linhas.append(f"   • Confirmar o recebimento do PC {x['numero']}: {br(x['quantidade'])} {um} chegam hoje")
            else:
                linhas.append(f"   • Cobrar o PC {x['numero']}: {br(x['quantidade'])} {um} atrasados (eram para {dt(x['data'])}) — o cálculo conta com eles já recebidos")
        for a in p["antecipar"]:
            linhas.append("   • " + _txt_pc(a, um))
        if p["comprar"]:
            linhas.append("   • " + _txt_compra(p["comprar"], um, hoje))
    if resumo["sem_data"] > EPS:
        linhas.append(f"Obs.: {br(resumo['sem_data'])} {um} são de PAs sem data de entrega e não entram no plano.")
    return "\n".join(linhas)


def _proxima(passos, um, hoje) -> str:
    if not passos:
        return ""
    p = passos[0]
    quando = "o quanto antes" if p["vencido"] else ("hoje" if p["ate_e_hoje"] else f"até {dt(p['ate'])}")
    if p["antecipar"]:
        a = p["antecipar"][0]
        mais = f" (+{len(p['antecipar']) - 1} pedido(s))" if len(p["antecipar"]) > 1 else ""
        return f"Antecipar PC {a['numero']}: {br(a['antecipar'])} {um} {quando}{mais}"
    if p["cobrar"] and not p["comprar"]:
        x = p["cobrar"][0]
        return f"Confirmar recebimento do PC {x['numero']} (chega hoje)" if x["hoje"] else f"Cobrar PC {x['numero']} (atrasado desde {dt(x['data'])})"
    c = p["comprar"]
    if c["lead_time"] is None:
        return f"Comprar {br(c['quantidade'])} {um} {quando} (sem lead time)"
    if c["urgente"]:
        return f"URGENTE: comprar {br(c['quantidade'])} {um} hoje (chega {dt(c['chega_se_pedir_hoje'])})"
    return f"Comprar {br(c['quantidade'])} {um} — pedir até {dt(c['pedir_ate'])}"


# ------------------------------------------------------------------ O QUE FALTA (por PA, um insumo por linha)
def cod_txt(codigo: str, cli: str | None) -> str:
    return f"{codigo} (cliente: {cli})" if cli else codigo


def falta_linha(c, pcs, hoje: int, cli: str | None = None) -> str:
    """Uma linha clara para o insumo c (CalcLinha) dentro do PA."""
    if c.n <= 0:
        return ""
    g, um = c.g, c.g.um
    desc = re.sub(r"\s*\[estoque [^\]]*\]", "", g.descricao or "")[:40].strip()
    coberto, comprar = c.n - c.ae, c.ae
    partes = []
    if coberto > EPS:
        nums = sorted({p.numero for p in pcs if p.data == c.o and p.qtd > 0})
        quem = ("PC " + ", ".join(nums)) if nums else "pedido"
        if c.o < hoje:
            partes.append(f"{br(coberto)} já comprados ({quem} atrasado, era para {dt(c.o)} — cobrar o fornecedor)")
        elif c.o == hoje:
            partes.append(f"{br(coberto)} já comprados ({quem} chega hoje)")
        else:
            partes.append(f"{br(coberto)} já comprados ({quem} chega {dt(c.o)} — antecipar)")
    if comprar > EPS:
        t = f"{br(comprar)} sem pedido — COMPRAR"
        if c.ad > 0 and coberto <= EPS:
            t += " (os pedidos que existem já ficam com PAs atendidos antes)"
        lt = c.lead_time
        if lt in (None, ""):
            t += "; sem lead time cadastrado"
        else:
            t += f"; pedindo hoje chega {dt(hoje + int(lt))}"
        partes.append(t)
    return f"• {cod_txt(g.codigo, cli)} {desc}: falta {br(c.n)} {um} → " + " + ".join(partes)


# ------------------------------------------------------------------ mensagem para o cliente
def mensagem_cliente(pl, hoje: int) -> str:
    base = f"{pl.pa} - {pl.descricao}: "
    s = pl.situacao
    pedida = dt(pl.entrega)
    atraso = f"{_dias(pl.atraso)} após a data pedida de {pedida}" if pl.atraso else ""
    atraso_curto = f"{_dias(pl.atraso)} após a data pedida" if pl.atraso else ""
    if s == "PRODUZIDO":
        return base + "produção concluída."
    if s == "PRODUZINDO":
        return base + "em produção."
    if s == "REPROVADO":
        obs = pl.decisao.observacao
        return base + "lote reprovado" + (f" ({obs})" if obs else "") + "."
    if s == "SEM DATA":
        return base + "sem data de entrega — informe a data no PDV ou em Data manual."
    if s == "NO PRAZO":
        return base + f"entrega confirmada para {pedida}."
    if s == "ATRASA - PRAZO DE PRODUÇÃO":
        if pl.entrega < hoje:
            motivo = f"Como a data pedida ({pedida}) já passou, a produção começa agora e leva {_dias(pl.lt)}"
        else:
            motivo = f"A produção leva {_dias(pl.lt)} a partir de hoje, então não dá para entregar em {pedida}"
        return base + f"todos os insumos já estão disponíveis. {motivo}: previsão de entrega {dt(pl.previsao)} ({atraso_curto})."
    if s == "ATRASA - AGUARDA PC":
        chega = f" (o último chega em {dt(pl.completos_em)})" if isinstance(pl.completos_em, int) else ""
        if pl.atraso:
            return base + f"nova previsão de entrega {dt(pl.previsao)} ({atraso}), aguardando a chegada de insumos já comprados{chega}."
        return base + f"entrega mantida para {pedida}, aguardando a chegada de insumos já comprados{chega}."
    if s == "COMPRAR - AINDA DÁ TEMPO":
        return base + f"entrega mantida para {pedida}, desde que os insumos que faltam sejam comprados imediatamente."
    if s == "FALTA COMPRAR - ATRASA":
        return base + f"previsão de entrega {dt(pl.previsao)} ({atraso}), considerando a compra imediata dos insumos que faltam."
    return base + f"entrega de {pedida} em risco: há insumos ainda sem pedido de compra; a nova data será informada assim que a compra for definida."


# ------------------------------------------------------------------ alerta de excesso
def alerta_excesso(disponivel: float, pedidos: float, necessidade: float, um: str, ignorado: bool) -> tuple[str, bool]:
    """(texto, grave). Grave = só os pedidos em aberto já passam de toda a necessidade."""
    if ignorado or pedidos <= 0:
        return "", False
    sobra = disponivel + pedidos - necessidade
    if pedidos > necessidade + EPS:
        return (f"Excesso: só os pedidos em aberto ({br(pedidos)} {um}) já passam de toda a necessidade da carteira "
                f"({br(necessidade)} {um}). Depois de atender tudo sobram {br(sobra)} {um} — avaliar reduzir ou cancelar pedidos."), True
    if sobra > EPS:
        return (f"Sobra: depois de atender toda a carteira ficam {br(min(pedidos, sobra))} {um} "
                f"(disponível {br(disponivel)} + pedidos {br(pedidos)} − necessidade {br(necessidade)})."), False
    return "", False
