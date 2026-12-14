"""HISTÓRICO DO MATERIAL COMPLETO (regra R4, revisão geral 02/12/2026).

A cada carga SAP (ou importação da planilha) e a cada mudança gravada que mexe na fila (prioridade, prioridade geral,
programação do PCP, data de pedido de compra/venda, simulação gravada), o portal guarda, por linha de pedido:
  * a situação do material: EM CASA (todo o material no estoque), COMPLETO COM PC (completa com a chegada de pedido de
    compra, numa data) ou INCOMPLETO (falta comprar);
  * desde quando está completo (em casa) e, quando deixa de estar, QUANDO, POR QUÊ e QUEM:
      - mudança gravada: a própria mudança (ex.: "prioridade geral do PA x da Braé", "PC 40205 adiado"), com o usuário;
      - nova carga SAP: pedido novo que entrou na frente, estoque baixado (consumo de OP, baixa, lote bloqueado ou vencido)
        ou pedido de compra que mudou — insumo a insumo.
Tabelas: material_estado (a foto atual de cada linha) e material_eventos (o histórico).
"""
from __future__ import annotations

import datetime as dt
import json

from sqlalchemy import select

from . import db

EM_CASA, COM_PC, INCOMPLETO, PRODUZIDO = "EM CASA", "COMPLETO COM PC", "INCOMPLETO", "PRODUZIDO"


def situacao(p: dict) -> str:
    if (p.get("situacao") or "") in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
        return PRODUZIDO
    if p.get("material_em_casa"):
        return EM_CASA
    return COM_PC if p.get("material_completo_em") else INCOMPLETO


def situacao_estado(e: dict) -> str:
    """Situação a partir do estado antes/depois de impactos.comparar."""
    if e.get("situacao") in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
        return PRODUZIDO
    if e.get("em_casa"):
        return EM_CASA
    return COM_PC if e.get("completo_em") else INCOMPLETO


def chave(cliente: str, pa: str, pedido: str, entrega, ocorrencia) -> str:
    ent = entrega.isoformat() if isinstance(entrega, dt.date) else (str(entrega)[:10] if entrega else "")
    return f"{cliente or ''}|{pa}|{pedido or ''}|{ent}|{int(ocorrencia or 1)}"


def _d(v):
    try:
        return dt.date.fromisoformat(str(v)[:10]) if v and str(v)[:4].isdigit() else None
    except ValueError:
        return None


def _br(d) -> str:
    d = _d(d)
    return d.strftime("%d/%m/%Y") if d else "—"


def _evento(de: str | None, para: str) -> str:
    if de is None:
        return "ENTROU NA CARTEIRA"
    if para == EM_CASA and de != EM_CASA:
        return "FICOU COMPLETO"
    if de == EM_CASA and para not in (EM_CASA, PRODUZIDO):
        return "PERDEU O MATERIAL"
    if para == PRODUZIDO:
        return "PRODUZIDO"
    return "MUDOU A PREVISÃO DO MATERIAL"


def _aplica(s, est: dict, k: str, base: dict, sit: str, completo_em, origem: str, causa: str, usuario_id, agora, insumos=None,
            registrar_entrada=True, categoria: str = "", dados: dict | None = None):
    """Atualiza o estado de uma linha e grava o evento quando a situação (ou a data do material) mudou."""
    e = est.get(k)
    ce = _d(completo_em)
    if e is not None and e.situacao == sit and (e.completo_em == ce or sit in (EM_CASA, PRODUZIDO)):
        # WEB48 (Guilherme, 08/12): o PA continua com tudo em casa (ou produzido) — só a data-base da carga andou: não
        # é mudança, não vira evento
        e.completo_em = ce
        if insumos is not None:
            e.insumos = json.dumps(insumos)
        return None
    de = e.situacao if e is not None else None
    ev = _evento(de, sit)
    if e is None:
        e = db.MaterialEstado(chave=k, **base)
        s.add(e)
        est[k] = e
    ce_ant = e.completo_em
    e.situacao, e.completo_em, e.atualizado = sit, ce, agora
    if sit == EM_CASA and de != EM_CASA:
        e.completo_desde = agora
    elif sit != EM_CASA and sit != PRODUZIDO:
        e.completo_desde = None
    if insumos is not None:
        e.insumos = json.dumps(insumos)
    if ev == "ENTROU NA CARTEIRA" and not registrar_entrada:
        return None
    s.add(db.MaterialEvento(quando=agora, chave=k, situacao_de=de or "", situacao_para=sit, completo_em_de=ce_ant, completo_em_para=ce,
                            evento=ev, causa=(causa or "")[:1000], origem=(origem or "")[:40], usuario_id=usuario_id,
                            categoria=(categoria or "")[:60], dados=json.dumps(dados or {}, ensure_ascii=False, default=str), **base))
    return ev


def _base(cliente, p) -> dict:
    return dict(cliente=cliente or "", pa=p["pa"], pedido=p.get("pedido_cliente") or p.get("pedido") or "",
                entrega_pdv=_d(p.get("entrega_pdv")), ocorrencia=int(p.get("ocorrencia") or 1))


def _ins_linha(p: dict) -> dict:
    return {x["codigo"]: round(float(x.get("falta") or 0), 6) for x in p.get("insumos") or []}


def fotografar(s, out: dict, origem: str, usuario_id=None, cliente_padrao: str = "", entradas: dict | None = None) -> dict:
    """Foto da carteira inteira (carga SAP / importação): compara com a anterior e grava os eventos com a causa,
    insumo a insumo. Devolve a contagem de eventos por tipo."""
    agora = dt.datetime.now()
    est = {e.chave: e for e in s.scalars(select(db.MaterialEstado))}
    primeira = not est
    ins_ant = db.ler_config(s, "material_insumos", {}) or {}
    ins_novo = {}
    for i in out.get("insumos") or []:
        ins_novo[i["codigo"]] = dict(disp=round(float(i.get("disponivel") or 0), 4), desc=(i.get("descricao") or "").split(" [estoque ")[0],
                                     pcs=sorted([(str(p["numero"]), round(float(p.get("quantidade") or 0), 4), p.get("data") or "")
                                                 for p in (out.get("pedidos") or {}).get("todos") or [] if p["codigo"] == i["codigo"]]))
    # WEB47: lotes de cada insumo (situação e validade) e o que vai vencer antes de ser usado — para dizer QUAL lote
    # venceu, foi bloqueado ou baixou quando a linha perde o material
    if entradas:
        for l in entradas.get("estoque_lotes") or []:
            n = ins_novo.get(l.get("conta"))
            if n is not None:
                lts = n.setdefault("lotes", {})
                k_, sit_ = str(l.get("lote") or "?"), l.get("situacao") or ""
                if k_ in lts and lts[k_][2] != sit_:
                    k_ = f"{k_} ({sit_.lower()})"
                z_ = lts.setdefault(k_, [0.0, l.get("validade"), sit_])
                z_[0] = round(z_[0] + float(l.get("qtd") or 0), 4)
        for v in entradas.get("lotes_vencer") or []:
            n = ins_novo.get(v.get("conta"))
            if n is not None and float(v.get("perde") or 0) > 1e-9:
                n.setdefault("perde", {})[str(v.get("lote") or "?")] = [str(v.get("validade"))[:10], round(float(v["perde"]), 4)]
    linhas = [p for p in out.get("painel") or [] if not p.get("op_granel")]
    chaves = {chave(p.get("cliente") or cliente_padrao, p["pa"], p.get("pedido_cliente"), p.get("entrega_pdv"), p.get("ocorrencia")): p for p in linhas}
    novas = [p for k, p in chaves.items() if k not in est]
    cont: dict[str, int] = {}
    for k, p in chaves.items():
        cli = p.get("cliente") or cliente_padrao
        sit = situacao(p)
        e = est.get(k)
        causa, cat, dados = "", "", None
        if primeira:
            causa = "início do histórico do material" + (" (já estava completo — a data de antes não é conhecida)" if sit == EM_CASA else "")
        elif e is not None and (e.situacao != sit or e.completo_em != _d(p.get("material_completo_em"))):
            rk = {EM_CASA: 0, COM_PC: 1, INCOMPLETO: 2}
            ce = _d(p.get("material_completo_em"))
            piorou_ = rk.get(sit, 0) > rk.get(e.situacao, 0) or (sit == e.situacao == COM_PC and ce and e.completo_em and ce > e.completo_em)
            causa, cats, dados = causa_carga(p, json.loads(e.insumos or "{}"), ins_ant, ins_novo, novas, cliente_padrao, piorou=bool(piorou_))
            cat = cats[0] if cats else ""
        ev = _aplica(s, est, k, _base(cli, p), sit, p.get("material_completo_em"), origem if not primeira else "INÍCIO DO HISTÓRICO",
                     causa, usuario_id, agora, _ins_linha(p), registrar_entrada=not primeira, categoria=cat, dados=dados)
        if ev:
            cont[ev] = cont.get(ev, 0) + 1
    db.gravar_config(s, "material_insumos", ins_novo)
    s.commit()
    return cont


GENERICO = "passou a faltar (a necessidade ou a ordem da fila mudou na nova carga)"


def _q(v) -> str:
    """Quantidade no padrão brasileiro: 1.234,5 · 0,3."""
    v = float(v or 0)
    t = f"{v:,.3f}".rstrip("0").rstrip(".")
    return t.replace(",", "X").replace(".", ",").replace("X", ".")


def causa_carga(p: dict, ins_linha_ant: dict, ins_ant: dict, ins_novo: dict, novas: list, cliente_padrao: str,
                piorou: bool = False) -> tuple[str, list, dict]:
    """Por que a linha mudou entre duas cargas, insumo a insumo. Devolve (texto completo, categorias, dados) — dados traz
    o mesmo texto sem pedido/PA de OUTRO cliente (causa_publica), para quem só pode ver o nome dos outros clientes."""
    cli_linha = p.get("cliente") or cliente_padrao
    partes, publico, cats, quem, lotes_ev = [], [], [], [], []
    for x in _insumos_da_causa(p, ins_linha_ant, ins_ant, ins_novo, piorou):
        c = x["codigo"]
        a, n = ins_ant.get(c) or {}, ins_novo.get(c) or {}
        item = f"{c.split('@')[0]} {n.get('desc') or ''}".strip()
        um_ = f" {x.get('um')}" if x.get("um") else ""
        motivos, motivos_pub = [], []

        def add(cat, txt, pub=None):
            motivos.append(txt)
            motivos_pub.append(pub if pub is not None else txt)
            if cat not in cats:
                cats.append(cat)
        la, ln = a.get("lotes") or {}, n.get("lotes") or {}
        lot_txt = []
        for lote, (qa, val, sa) in la.items():
            qn, _vn, sn = (ln.get(lote) or [0.0, val, ""])
            if sa == "DISPONÍVEL" and sn == "VENCIDO":
                add("LOTE VENCIDO", f"lote {lote} venceu em {_br(_vn or val)} ({_q(qa)}{um_})")
                lotes_ev.append(dict(lote=lote, item=c, validade=_vn or val, qtd=qa, tipo="VENCIDO"))
            elif sa == "DISPONÍVEL" and sn == "BLOQUEADO":
                add("LOTE BLOQUEADO", f"lote {lote} bloqueado pela qualidade ({_q(qa)}{um_})")
                lotes_ev.append(dict(lote=lote, item=c, validade=val, qtd=qa, tipo="BLOQUEADO"))
            elif sa == "DISPONÍVEL" and qn < qa - 1e-6:
                lot_txt.append(f"lote {lote}: {_q(qa)} → {_q(qn)}{um_}")
        if lot_txt:
            add("ESTOQUE BAIXOU", "estoque baixou (consumo de OP ou baixa) — " + ", ".join(lot_txt[:3]))
        for lote, (val, perde) in (n.get("perde") or {}).items():
            if lote not in (a.get("perde") or {}):
                add("LOTE VENCE ANTES DE USAR", f"lote {lote} vence em {_br(val)}, antes de chegar a vez deste pedido — perde {_q(perde)}{um_}")
                lotes_ev.append(dict(lote=lote, item=c, validade=val, qtd=perde, tipo="VENCE ANTES DE USAR"))
        if a and not la and n.get("disp", 0) < a.get("disp", 0) - 1e-6:
            add("ESTOQUE BAIXOU", f"estoque baixou de {_q(a['disp'])} para {_q(n['disp'])}{um_} (consumo de OP, baixa de estoque, lote bloqueado ou vencido)")
        if a and [tuple(z) for z in a.get("pcs") or []] != [tuple(z) for z in n.get("pcs") or []]:
            antes = {z[0]: z for z in a.get("pcs") or []}
            for z in n.get("pcs") or []:
                y = antes.get(z[0])
                if y is None:
                    continue
                if y[2] != z[2]:
                    add("PEDIDO DE COMPRA ADIADO" if (z[2] or "") > (y[2] or "") else "PEDIDO DE COMPRA MUDOU", f"PC {z[0]} passou de {_br(y[2])} para {_br(z[2])}")
                elif y[1] != z[1]:
                    add("PEDIDO DE COMPRA MUDOU", f"PC {z[0]} mudou de {_q(y[1])} para {_q(z[1])}{um_}")
            sumiu = [num for num in antes if num not in {z[0] for z in n.get("pcs") or []}]
            if sumiu:
                add("PEDIDO DE COMPRA SAIU", f"PC {', '.join(sumiu[:3])} saiu (recebido, cancelado ou fechado)")
        frente = [q for q in novas if q is not p and any(y["codigo"] == c for y in q.get("insumos") or [])
                  and (q.get("insumos_ate") or "9999") <= (p.get("insumos_ate") or "9999")]
        if frente:
            for q in frente[:3]:
                quem.append(dict(cliente=q.get("cliente") or cliente_padrao, pa=q["pa"], pedido=(q.get("pedido_cliente") or "").split(" · ")[-1]))
            outros = sorted({q.get("cliente") or cliente_padrao for q in frente} - {cli_linha})
            add("PEDIDO NOVO DE OUTRO CLIENTE" if outros else "PEDIDO NOVO NA FRENTE",
                "pedido novo na frente: " + ", ".join(f"{q['pa']} (pedido {(q.get('pedido_cliente') or '').split(' · ')[-1] or '—'}, "
                                                      f"{q.get('cliente') or cliente_padrao})" for q in frente[:3]),
                "pedido novo na frente: " + ", ".join(
                    (f"{q['pa']} (pedido {(q.get('pedido_cliente') or '').split(' · ')[-1] or '—'})" if (q.get("cliente") or cliente_padrao) == cli_linha
                     else f"um pedido do cliente {q.get('cliente') or cliente_padrao}") for q in frente[:3]))
        partes.append(f"{item}: " + ("; ".join(motivos) if motivos else GENERICO))
        publico.append(f"{item}: " + ("; ".join(motivos_pub) if motivos_pub else GENERICO))
    com_motivo = [k for k, t in enumerate(partes) if not t.endswith(GENERICO)]
    if com_motivo:                       # fala só dos insumos com causa; os outros só passaram a faltar por causa deles
        partes = [partes[k] for k in com_motivo]
        publico = [publico[k] for k in com_motivo]
    if not partes:
        if situacao(p) == PRODUZIDO:
            return "a OP foi apontada / o PA foi produzido", ["PRODUZIDO"], {}
        return "nova carga SAP: mudou a data do material", ["OUTRO"], {}
    txt = "Nova carga SAP — " + " | ".join(partes[:4])
    pub = "Nova carga SAP — " + " | ".join(publico[:4])
    return txt, cats or ["OUTRO"], dict(categorias=cats or ["OUTRO"], quem=quem, lotes=lotes_ev, causa_publica=pub)


def _insumos_da_causa(p, ins_linha_ant, ins_ant, ins_novo, piorou):
    """Insumos a explicar: os que passaram a faltar. Se a linha piorou e nenhum 'passou a faltar' (a foto da linha é de
    antes de uma mudança gravada), os que mudaram de verdade na carga: lote vencido/bloqueado/baixou, estoque ou PC."""
    ins = p.get("insumos") or []
    sel = [x for x in ins if float(x.get("falta") or 0) > float(ins_linha_ant.get(x["codigo"], 0) or 0) + 1e-9]
    if sel or not piorou:
        return sel

    def mudou(c):
        a, n = ins_ant.get(c) or {}, ins_novo.get(c) or {}
        if not a:
            return False
        if abs(float(a.get("disp") or 0) - float(n.get("disp") or 0)) > 1e-6 or a.get("pcs") != n.get("pcs"):
            return True
        la, ln = a.get("lotes") or {}, n.get("lotes") or {}
        return any((ln.get(k) or [0, None, ""])[2] != v[2] or (ln.get(k) or [0])[0] < v[0] - 1e-6 for k, v in la.items()) or \
            bool(set(n.get("perde") or {}) - set(a.get("perde") or {}))
    return [x for x in ins if mudou(x["codigo"])]


ROT_ORIGEM = {"PRIORIDADE": "Prioridade", "PRIORIDADE GERAL": "Prioridade geral", "PROGRAMADO": "Programação do PCP",
              "REPROGRAMADO": "Reprogramação do PCP", "REMOVIDO": "Retirada da programação", "PEDIDO DE COMPRA": "Mudança em pedido de compra",
              "SIMULAÇÃO": "Simulação gravada", "DATA MANUAL": "Data manual", "SITUAÇÃO": "Situação do pedido", "PRAZO": "Prazo de produção"}


def categoria_mudanca(origem: str, cli_linha: str, quem: list, alvo: bool) -> str:
    o = (origem or "").upper()
    if alvo:
        return "MUDANÇA NESTE PEDIDO"
    outro = any(q.get("cliente") and q["cliente"] != cli_linha for q in quem)
    if o.startswith("PRIORIDADE"):
        return "PRIORIDADE DE OUTRO CLIENTE" if outro else "PRIORIDADE DO PRÓPRIO CLIENTE"
    if o in ("PROGRAMADO", "REPROGRAMADO", "REMOVIDO"):
        return "PROGRAMAÇÃO DO PCP" + (" (OUTRO CLIENTE)" if outro else "")
    if o.startswith("PEDIDO DE COMPRA"):
        return "PEDIDO DE COMPRA MUDOU"
    if o.startswith("SIMULA"):
        return "SIMULAÇÃO GRAVADA"
    return "MUDANÇA EM OUTRO PEDIDO"


def causa_publica_mudanca(origem: str, cli_linha: str, x: dict, alvo_cliente: str) -> str:
    """O porquê sem pedido/PA de outro cliente: 'Prioridade em um pedido do cliente BRAÉ — passou na frente em 2 insumo(s)
    do estoque Lipson: A, B'."""
    rot = ROT_ORIGEM.get((origem or "").upper(), origem or "Mudança")
    ins = x.get("insumos") or []
    quem_cli = sorted({q.get("cliente") for i in ins for q in i.get("quem") or [] if q.get("cliente")})
    feito = f"{rot} em um pedido do cliente {alvo_cliente}" if alvo_cliente and alvo_cliente != cli_linha else rot
    usados = [i.get("descricao") or i.get("item") for i in ins if i.get("quem")]
    if not usados:
        return feito + (f" — {x.get('motivo')}" if x.get("motivo") else "")
    lip = any(i.get("lipson") for i in ins if i.get("quem"))
    if quem_cli == [alvo_cliente] and alvo_cliente != cli_linha:
        quem_txt = "ele"
    else:
        quem_txt = ", ".join(f"o pedido do cliente {c}" if c != cli_linha else "outro pedido do mesmo cliente" for c in quem_cli) or "outro pedido"
    return (f"{feito} — {quem_txt} passou na frente e usou {'o estoque da Lipson' if lip else 'o estoque'} reservado para este pedido: "
            f"{', '.join(usados[:4])}")


def registrar_mudanca(s, cmp_: dict, origem: str, descricao: str, usuario_id) -> None:
    """Mudança gravada (impactos.registrar): as linhas alteradas, as que pioraram e as que melhoraram ganham o evento com a
    causa da mudança (e quem fez)."""
    agora = dt.datetime.now()
    grupos = [(x, False) for x in cmp_.get("alvos") or []] + [(x, True) for x in cmp_.get("pioraram") or []] + \
             [(x, False) for x in cmp_.get("melhoraram") or []]
    if not grupos:
        return
    est = {e.chave: e for e in s.scalars(select(db.MaterialEstado))}
    if not est:            # sem foto inicial ainda: a primeira carga/relatório cria
        return
    for x, piorou in grupos:
        if x.get("entrega_pdv") is None and x.get("ocorrencia") is None:
            continue
        k = chave(x.get("cliente"), x["pa"], x.get("pedido"), x.get("entrega_pdv"), x.get("ocorrencia"))
        if k not in est:
            continue
        causa = (x.get("causa") if piorou and x.get("causa") else "") or descricao
        if piorou and x.get("causa"):
            causa = f"{descricao} — {x['causa']}"
        quem = [dict(cliente=q.get("cliente") or "", pa=q.get("pa"), pedido=q.get("pedido")) for i in x.get("insumos") or [] for q in i.get("quem") or []]
        alvo = not piorou and x in (cmp_.get("alvos") or [])
        cat = categoria_mudanca(origem, x.get("cliente") or "", quem, alvo)
        alvo_cli = ((cmp_.get("alvos") or [{}])[0] or {}).get("cliente") or ""
        dados = dict(categorias=[cat], quem=quem[:12], insumos=[i.get("descricao") or i.get("item") for i in x.get("insumos") or [] if i.get("quem")][:8],
                     causa_publica=causa if alvo else causa_publica_mudanca(origem, x.get("cliente") or "", x, alvo_cli))
        _aplica(s, est, k, _base(x.get("cliente"), dict(pa=x["pa"], pedido=x.get("pedido"), entrega_pdv=x.get("entrega_pdv"), ocorrencia=x.get("ocorrencia"))),
                situacao_estado(x["depois"]), x["depois"].get("completo_em"), origem, causa, usuario_id, agora, categoria=cat, dados=dados)


def eventos_por_chave(s, chaves: set | None = None) -> dict:
    nomes = {u.id: u.nome for u in s.scalars(select(db.Usuario))}
    out: dict = {}
    q = select(db.MaterialEvento).order_by(db.MaterialEvento.quando, db.MaterialEvento.id)
    for ev in s.scalars(q):
        if chaves is not None and ev.chave not in chaves:
            continue
        out.setdefault(ev.chave, []).append(dict(quando=ev.quando.isoformat(timespec="minutes"), evento=ev.evento, de=ev.situacao_de or "",
                                                 para=ev.situacao_para, completo_em_de=ev.completo_em_de.isoformat() if ev.completo_em_de else None,
                                                 completo_em_para=ev.completo_em_para.isoformat() if ev.completo_em_para else None,
                                                 causa=ev.causa or "", origem=ev.origem or "", quem=nomes.get(ev.usuario_id, ""),
                                                 categoria=ev.categoria or "", dados=json.loads(ev.dados) if ev.dados else {}))
    return out


def evento_para(e: dict, cli_linha: str, ve_todos: bool, nomes_clientes: set) -> dict:
    """WEB47 — o evento como o usuário pode ver: quem não vê todos os clientes vê de outro cliente só o nome."""
    if ve_todos:
        return e
    d = dict(e.get("dados") or {})
    quem = [q for q in d.get("quem") or [] if q.get("cliente") == cli_linha]
    outros = sorted({q.get("cliente") for q in d.get("quem") or [] if q.get("cliente") and q.get("cliente") != cli_linha})
    d["quem"] = quem
    d["outros_clientes"] = outros
    causa = d.get("causa_publica")
    if not causa:
        txt = e.get("causa") or ""
        citados = [n for n in nomes_clientes if n and n != cli_linha and n in txt]
        causa = txt if not citados else f"mudança em pedido de outro cliente ({', '.join(sorted(citados))}) — o detalhe fica com quem vê todos os clientes"
    return dict(e, causa=causa, dados=d)
