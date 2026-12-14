"""RESUMO DO CLIENTE — tudo o que está acontecendo com a carteira de UM cliente, numa tela, para o planejador.

* GET /api/resumo-cliente?cliente_id=&dias=45
  - números: carteira, no prazo, vão atrasar (R$/un), já vencidos, sem material, aguardam PC, PC atrasado, cliente precisa
    enviar, fora do lead time, programados, reprogramados, impactados por mudanças;
  - "o que está acontecendo": eventos com gravidade e os PAs atingidos (expande com o motivo, insumo a insumo):
    fornecedor mudou a data do PC, PC atrasado, PC chega depois da necessidade, falta comprar, cliente precisa enviar,
    outro pedido (prioridade do planejador ou programação do PCP) consumiu o material, reprogramação/retirada do PCP,
    pedido que entrou fora do lead time, lote que vence, programado e atrasado na fábrica;
  - linhas: cada PA com previsão, atraso, situação, motivos (com o insumo, o PC, a OP) e o histórico da linha.
Os links (PA, insumo, PC, OP) levam para as telas de detalhe.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from . import db, servico
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_alertas import carga_global

router = APIRouter()
GRAV = {"ALTA": 0, "MÉDIA": 1, "BAIXA": 2}


def _br(d):
    d = str(d or "")
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 and d[4] == "-" else (d or "sem previsão")


def _n(v, dec=0):
    s = f"{(v or 0):,.{dec}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _ped(p):
    return (p.get("pedido_cliente") or "").split(" · ")[-1]


def _alvo(p, **k):
    return dict(ordem_pa=p["ordem_pa"], pa=p["pa"], produto=p.get("descricao_pa") or p.get("produto"), pedido=_ped(p),
                entrega=p.get("entrega_pdv"), previsao=p.get("previsao"), atraso=p.get("atraso") or 0, valor=p.get("valor") or 0.0,
                quantidade=p.get("quantidade") or 0.0, **k)


def _status_op(p) -> str:
    """"OP 6134: Apontado · Sem OP (10.000)" → "OP 6134 apontada · faltam 10.000 un. sem OP aberta"."""
    import re as _re
    partes = []
    for x in [x.strip() for x in (p.get("status_producao") or "").split("·") if x.strip()]:
        m = _re.match(r"Sem OP \(([\d.,]+)\)", x)
        if m:
            partes.append(f"faltam {m.group(1)} un. sem OP aberta")
            continue
        m = _re.match(r"OP (\S+): (.+)", x)
        partes.append(f"OP {m.group(1)} {'apontada' if m.group(2).strip().lower() == 'apontado' else 'em ' + m.group(2).strip().lower()}" if m else x)
    return " · ".join(partes) or "sem OP"


def _concluido(p):
    return servico.linha_concluida(p)


def _levou_nomes(levou: list, nome: str) -> list:
    """'PA… (pedido X, CLIENTE)' → de outro cliente só 'um pedido do cliente CLIENTE' (WEB47)."""
    out = []
    for t in levou:
        cli = str(t).rsplit(", cliente ", 1)[-1].rstrip(")") if ", cliente " in str(t) else nome
        out.append(t if cli == nome else f"um pedido do cliente {cli or 'outro cliente'}")
    return out


@router.get("/api/resumo-cliente")
def resumo_cliente(cliente_id: int | None = None, dias: int = 45, u=Depends(usuario_atual), s=Depends(get_db)):
    perm = [c for c in clientes_permitidos(u, s) if c.nome != servico.CARGA_GLOBAL]
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False, clientes=[dict(id=c.id, nome=c.nome) for c in perm])
    nomes_carga = {p.get("cliente") for p in out["painel"]}
    perm = [c for c in perm if c.nome in nomes_carga]
    if not perm:
        raise HTTPException(403, "Nenhum cliente da carga liberado para você.")
    c = next((x for x in perm if x.id == cliente_id), None) if cliente_id else None
    c = c or perm[0]
    nome = c.nome
    hoje = out["hoje"]
    hj = dt.date.fromisoformat(hoje)
    desde = dt.datetime.combine(hj - dt.timedelta(days=max(1, dias)), dt.time())
    pnl = [p for p in out["painel"] if p.get("cliente") == nome and not p.get("op_granel")]
    por_ordem = {p["ordem_pa"]: p for p in pnl}
    ident = {(p["pa"], p["pedido_cliente"] or "", p.get("entrega_pdv") or None, p["ocorrencia"]): p for p in pnl}
    ins = {i["codigo"]: i for i in out["insumos"]}
    pcs_info = {(pc["codigo"], str(pc["numero"])): pc for pc in out["pedidos"]["todos"]}
    nomes_u = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    from .auth import VEEM_TODOS
    from . import material
    ve_todos = u.perfil in VEEM_TODOS or bool(u.acesso_geral)
    planejadores = sorted(x.nome for x in s.scalars(select(db.Usuario).where(db.Usuario.perfil == "PLANEJADOR", db.Usuario.ativo.is_(True)))
                          if c.id in {y.id for y in x.clientes})

    # ------------------------------------------------------------------ histórico de cada linha
    hist_l = defaultdict(list)
    for h in s.scalars(select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.cliente_id == c.id)
                       .order_by(db.ProgramacaoHistorico.quando, db.ProgramacaoHistorico.id)):
        p = ident.get((h.pa, h.pedido or "", h.entrega_pdv.isoformat() if h.entrega_pdv else None, h.ocorrencia))
        if p is None:
            continue
        hist_l[p["ordem_pa"]].append(dict(quando=h.quando.isoformat(timespec="minutes") if h.quando else None, tipo=h.acao,
                                          texto=(f"programado para {_br(h.data_nova)}" if h.acao == "PROGRAMADO" else
                                                 f"reprogramado de {_br(h.data_anterior)} para {_br(h.data_nova)}" if h.acao == "REPROGRAMADO" else
                                                 f"a entrega do pedido mudou no SAP de {_br(h.data_anterior)} para {_br(h.data_nova)} — programação mantida" if h.acao == "ENTREGA MUDOU" else
                                                 f"retirado da programação (estava para {_br(h.data_anterior)})"),
                                          motivo=h.motivo or "", observacao=h.observacao or "", quem=nomes_u.get(h.usuario_id, ""),
                                          adiou=bool(h.acao == "REPROGRAMADO" and h.data_anterior and h.data_nova and h.data_nova > h.data_anterior)))

    eventos = []

    def ev(tipo, grav, titulo, texto, afetados, quando=None, motivo="", quem="", links=None, detalhe=None):
        afetados = [a for a in afetados if a]
        eventos.append(dict(tipo=tipo, gravidade=grav, titulo=titulo, texto=texto, quando=quando, motivo=motivo, quem=quem,
                            afetados=afetados, valor=round(sum(a.get("valor") or 0 for a in {a["ordem_pa"]: a for a in afetados}.values()), 2),
                            links=links or {}, detalhe=detalhe or []))

    # ------------------------------------------------------------------ 1) mudanças gravadas que pioraram linhas deste cliente
    impact_l = defaultdict(list)
    for h in s.scalars(select(db.ImpactoHistorico).where(db.ImpactoHistorico.quando >= desde).order_by(db.ImpactoHistorico.quando.desc())):
        if nome not in (h.clientes_afetados or "") and h.cliente != nome:
            continue
        try:
            d = json.loads(h.dados or "{}")
        except ValueError:
            d = {}
        meus = [x for x in d.get("pioraram") or [] if x.get("cliente") == nome]
        if not meus:
            continue
        alvos = d.get("alvos") or []
        quando = h.quando.isoformat(timespec="minutes") if h.quando else None
        quem = nomes_u.get(h.usuario_id, "")
        afet, det = [], []
        for x in meus:
            p = ident.get((x["pa"], x.get("pedido") or "", None, 1)) or next(
                (q for q in pnl if q["pa"] == x["pa"] and (q["pedido_cliente"] or "") == (x.get("pedido") or "")), None)
            if p is None:
                continue
            a_, d_ = x.get("antes") or {}, x.get("depois") or {}
            afet.append(_alvo(p, previsao_antes=a_.get("previsao"), previsao_depois=d_.get("previsao"), atraso_antes=a_.get("atraso"),
                              atraso_depois=d_.get("atraso"), motivo=x.get("motivo") or ""))
            for z in x.get("insumos") or []:
                det.append(dict(ordem_pa=p["ordem_pa"], pa=p["pa"], item=z.get("item"), codigo=z.get("codigo"), descricao=z.get("descricao"),
                                falta_antes=z.get("falta_antes"), falta_depois=z.get("falta_depois"), chega_antes=z.get("chega_antes"),
                                chega_depois=z.get("chega_depois"), levou=(z.get("levou") or []) if ve_todos else _levou_nomes(z.get("levou") or [], nome),
                                pedidos=z.get("pedidos") or [], fazer=z.get("fazer") or ""))
            txt_ = h.descricao or ""
            if not ve_todos and h.cliente and h.cliente != nome and h.acao != "PEDIDO DE COMPRA":
                txt_ = f"{material.ROT_ORIGEM.get((h.acao or '').upper(), h.acao)} em um pedido do cliente {h.cliente}"
            impact_l[p["ordem_pa"]].append(dict(quando=quando, tipo=h.acao, texto=txt_, motivo=h.motivo or "", quem=quem,
                                                detalhe=x.get("motivo") or ""))
        if not afet:
            continue
        outro = h.cliente and h.cliente != nome and h.acao != "PEDIDO DE COMPRA"
        alvo_txt = ", ".join(f"pedido {(a.get('pedido') or '').split(' · ')[-1]} ({a.get('pa')})" for a in alvos[:2])
        if h.acao == "PEDIDO DE COMPRA":
            tipo, titulo = "PC COM DATA ALTERADA", "Pedido de compra mudou de data"
            texto = f"{h.descricao}. Atrasa {len(afet)} PA(s) deste cliente."
        elif outro:
            tipo = "OUTRO CLIENTE PASSOU NA FRENTE"
            titulo = {"PRIORIDADE GERAL": "Prioridade geral de outro cliente consumiu material",
                      "PRIORIDADE": "Prioridade de outro cliente consumiu material", "DATA MANUAL": "Data de outro cliente mudou e consumiu material",
                      "SIMULAÇÃO": "Mudanças de outro cliente consumiram material", "PEDIDO DE VENDA": "Data de outro cliente mudou e consumiu material"
                      }.get(h.acao, "Programação do PCP de outro cliente consumiu material")
            o_que = h.descricao or ""
            if ve_todos:
                texto = (f"{quem or 'Alguém'} — {o_que.rstrip('.')} — no cliente {h.cliente}"
                         + (f" ({alvo_txt})" if alvo_txt and alvo_txt not in o_que else "")
                         + f". O material que estava reservado para {len(afet)} PA(s) deste cliente foi usado lá.")
            else:
                # WEB47: de outro cliente, só o nome
                texto = (f"{material.ROT_ORIGEM.get((h.acao or '').upper(), h.acao)} em um pedido do cliente {h.cliente}. "
                         f"O material que estava reservado para {len(afet)} PA(s) deste cliente foi usado lá.")
        else:
            tipo = "MUDANÇA NESTE CLIENTE"
            titulo = {"PRIORIDADE": "Prioridade dentro do cliente", "PROGRAMADO": "Programação do PCP", "REPROGRAMADO": "Reprogramação do PCP",
                      "REMOVIDO": "Programação retirada"}.get(h.acao, "Mudança gravada")
            texto = f"{h.descricao or ''} — piorou {len(afet)} outro(s) PA(s) deste cliente.".strip(" —")
        cod = next((z["codigo"] for z in det if z.get("codigo")), "")
        num = ""
        if h.acao == "PEDIDO DE COMPRA" and (h.descricao or "").startswith("PC "):
            num = h.descricao.split()[1]
        ev(tipo, "ALTA" if sum(a["valor"] for a in afet) > 50000 or outro else "MÉDIA", titulo, texto, afet, quando, h.motivo or "", quem,
           dict(insumo=cod, pc=num), det[:40])

    # ------------------------------------------------------------------ 2) situação atual do material (rastreio)
    por_pc = defaultdict(list)          # (codigo, numero) -> [(p, rastreio)]
    falta_c, envia, vencer = defaultdict(list), defaultdict(list), defaultdict(list)
    motivos_l = defaultdict(list)
    for p in pnl:
        if _concluido(p):
            continue
        for r in p.get("rastreio") or []:
            if r["situacao"] == "EM CASA":
                continue
            cod = r.get("codigo") or next((x["codigo"] for x in p.get("insumos") or [] if x["codigo"].split("@")[0] == r["item"]), "")
            i = ins.get(cod) or {}
            dono = i.get("dono") or ""
            cli_envia = bool(dono and dono != "LIPSON" and "@" in cod and cod.split("@")[1].split("-")[-1][:1] == "3")
            pcs_l = []
            for x in r.get("pedidos") or []:
                if x["para_esta_linha"] <= 0:
                    continue
                pc = pcs_info.get((cod, str(x["numero"]))) or {}
                orig = pc.get("data_original") if pc.get("data_original") and pc.get("data_original") != x["chega"] else None
                pcs_l.append(dict(numero=x["numero"], fornecedor=x.get("fornecedor") or "", chega=x["chega"], data_original=orig,
                                  atrasado=x["atrasado"], chega_tarde=x["chega_tarde"], quantidade=x["para_esta_linha"]))
                por_pc[(cod, str(x["numero"]))].append((p, r, x, orig))
            m = dict(item=r["item"], codigo=cod, descricao=r["descricao"], um=r["um"], situacao=r["situacao"], precisa=r["precisa"],
                     em_casa=r["em_casa"], falta=r["falta"], falta_comprar=r["falta_comprar"], precisa_ate=r.get("precisa_ate"),
                     completa_em=r.get("completa_em"), pedidos=pcs_l, cliente_envia=cli_envia, lipson=dono == "LIPSON", lead_time=i.get("lead_time"),
                     pedir_ate=i.get("pedir_ate"))
            motivos_l[p["ordem_pa"]].append(m)
            if r["falta_comprar"] > 1e-9:
                (envia if cli_envia else falta_c)[cod].append((p, m))
        for v in p.get("insumos_vencer") or []:
            vencer[v.get("item") or ""].append((p, v))
    for (cod, num), lst in por_pc.items():
        pc = pcs_info.get((cod, num)) or {}
        x0, orig = lst[0][2], lst[0][3]
        afet = [_alvo(p) for p, _r, _x, _o in lst]
        desc = lst[0][1]["descricao"]
        if x0["atrasado"]:
            dias_ = (hj - dt.date.fromisoformat(x0["chega"])).days
            ev("PC ATRASADO", "ALTA", f"Pedido de compra atrasado — {desc}",
               f"PC {num} ({x0.get('fornecedor') or 'fornecedor'}) devia ter chegado em {_br(x0['chega'])} ({dias_} dia(s) de atraso). "
               f"{len(afet)} PA(s) deste cliente dependem dele.", afet, None, "", "", dict(insumo=cod, pc=num))
        elif x0["chega_tarde"] or orig:
            txt = (f"PC {num} ({x0.get('fornecedor') or 'fornecedor'}) chega em {_br(x0['chega'])}"
                   + (f" (a data era {_br(orig)})" if orig else "") + (", depois da data em que o material precisava estar na fábrica" if x0["chega_tarde"] else "")
                   + f". {len(afet)} PA(s) dependem dele.")
            ev("PC CHEGA DEPOIS DA NECESSIDADE" if x0["chega_tarde"] else "PC COM DATA ALTERADA", "ALTA" if x0["chega_tarde"] else "MÉDIA",
               f"{'Material chega tarde' if x0['chega_tarde'] else 'PC com data alterada'} — {desc}", txt, afet, None,
               (pc.get("observacao") or "") if orig else "", "", dict(insumo=cod, pc=num))
    for cod, lst in falta_c.items():
        m0 = lst[0][1]
        tot = sum(m["falta_comprar"] for _p, m in lst)
        ev("FALTA COMPRAR", "ALTA", f"Falta comprar — {m0['descricao']}",
           f"Falta {_n(tot, 1 if m0['um'] == 'KG' else 0)} {m0['um']} sem pedido de compra"
           + (f"; lead time {int(m0['lead_time'])} dia(s), pedir até {_br(m0['pedir_ate'])}" if m0.get("lead_time") not in (None, "") and m0.get("pedir_ate") else "")
           + f". {len(lst)} PA(s) parados por isso.", [_alvo(p) for p, _m in lst], None, "", "", dict(insumo=cod))
    envios_pc = defaultdict(list)           # R7: pedidos de envio do cliente (PC para o cadastro do cliente como fornecedor)
    for pc in out["pedidos"]["todos"]:
        if pc.get("envio_cliente") and (pc.get("quantidade") or 0) > 0:
            envios_pc[pc["codigo"]].append(pc)
    for cod, lst in envia.items():
        m0 = lst[0][1]
        tot = sum(m["falta_comprar"] for _p, m in lst)
        pcs_e = sorted(envios_pc.get(cod, []), key=lambda x: x.get("data") or "")
        txt_pc = ("; ".join(f"pedido de envio nº {x['numero']} ({_n(x['quantidade'])} {m0['um']}) previsto para {_br(x['data'])}"
                            + (" — ATRASADO" if x.get("data") and x["data"] < hoje else "") for x in pcs_e[:3])
                  if pcs_e else "não há pedido de envio do cliente para este insumo — fazer o pedido de compra para o cadastro do cliente")
        ev("CLIENTE PRECISA ENVIAR", "ALTA", f"Cliente precisa enviar — {m0['descricao']}",
           f"Industrialização: aguardando o envio de {_n(tot, 1 if m0['um'] == 'KG' else 0)} {m0['um']} para {len(lst)} PA(s): {txt_pc}. Cobrar o envio do cliente.",
           [_alvo(p) for p, _m in lst], None, "", "", dict(insumo=cod, pc=pcs_e[0]["numero"] if pcs_e else ""))
    envios = []
    usados = {x["codigo"] for p in pnl for x in p.get("insumos") or []}
    for cod, lst in envios_pc.items():
        if cod not in usados:
            continue
        i = ins.get(cod) or {}
        for pc in lst:
            envios.append(dict(codigo=cod, item=cod.split("@")[0], descricao=(i.get("descricao") or "").split(" [estoque ")[0], um=i.get("um") or "",
                               numero=pc["numero"], quantidade=pc["quantidade"], data=pc.get("data"), atrasado=bool(pc.get("data") and pc["data"] < hoje),
                               falta=round(sum(m["falta_comprar"] for _p, m in envia.get(cod, [])), 4)))
    envios.sort(key=lambda x: (not x["atrasado"], x["data"] or "9999"))
    for cod, lst in vencer.items():
        v0 = lst[0][1]
        perde = any(v.get("situacao") == "VAI PERDER" for _p, v in lst)
        conta = next((x["codigo"] for x in lst[0][0].get("insumos") or [] if x["codigo"].split("@")[0] == cod), cod)
        ev("LOTE VENCENDO", "ALTA" if perde else "BAIXA", f"Lote vencendo — {v0.get('descricao') or cod}",
           f"Lote {v0.get('lote')} vence em {_br(v0.get('validade'))} ({v0.get('dias')} dia(s))"
           + (f": {_n(v0.get('perde'), 1)} vão se perder se a produção não andar." if perde else ": deve ser consumido a tempo pela carteira.")
           + f" Usado por {len(lst)} PA(s) deste cliente.", [_alvo(p) for p, _v in lst], None, "", "", dict(insumo=conta))
    # ------------------------------------------------------------------ 3) pedidos fora do lead time, programação, fábrica
    fora = []
    for p in pnl:
        dpd, ent, lt = p.get("data_pedido"), p.get("entrega_pdv"), p.get("lt_considerado")
        if dpd and ent and lt:
            prazo = (dt.date.fromisoformat(ent) - dt.date.fromisoformat(dpd)).days
            if prazo < lt:
                fora.append(_alvo(p, data_pedido=dpd, prazo_dado=prazo, lead_time=lt))
    if fora:
        ev("FORA DO LEAD TIME", "MÉDIA", f"{len(fora)} pedido(s) entraram fora do lead time",
           "Pedido colocado com menos dias do que o prazo combinado com o cliente: " + "; ".join(
               f"pedido {a['pedido']} ({a['pa']}) colocado em {_br(a['data_pedido'])} para {_br(a['entrega'])} — {a['prazo_dado']} dia(s) de {a['lead_time']}"
               for a in fora[:6]) + ("…" if len(fora) > 6 else ""), fora)
    rep = defaultdict(list)
    for o, hs in hist_l.items():
        for h in hs:
            if h["tipo"] in ("REPROGRAMADO", "REMOVIDO") and (h["quando"] or "") >= desde.isoformat():
                rep[(h["tipo"], h["motivo"])].append((por_ordem[o], h))
    for (tipo, mot), lst in rep.items():
        afet = [_alvo(p, motivo=h["texto"]) for p, h in lst]
        ev("REPROGRAMADO PELO PCP" if tipo == "REPROGRAMADO" else "RETIRADO DA PROGRAMAÇÃO", "MÉDIA",
           f"{'Reprogramado' if tipo == 'REPROGRAMADO' else 'Retirado da programação'} — motivo: {mot or 'não informado'}",
           "; ".join(f"pedido {a['pedido']} ({a['pa']}): {a['motivo']}" for a in afet[:5]) + ("…" if len(afet) > 5 else ""),
           afet, max(h["quando"] or "" for _p, h in lst), mot, lst[-1][1]["quem"])
    atras_fab = [p for p in pnl if p.get("data_programada") and p["data_programada"] < hoje and not _concluido(p)]
    if atras_fab:
        ev("ATRASADO NA FÁBRICA", "ALTA", f"{len(atras_fab)} PA(s) programados e atrasados na fábrica",
           "A data programada pelo PCP já passou e a quantidade do pedido ainda não foi toda apontada (OP aberta, parte sem OP ou sem OP): "
           + "; ".join(f"{p['pa']} (pedido {_ped(p)}, programado {_br(p['data_programada'])}, {_status_op(p)})" for p in atras_fab[:5]),
           [_alvo(p, programado=p["data_programada"], status=p.get("status_producao") or "", ops=p.get("ops") or []) for p in atras_fab])
    eventos.sort(key=lambda x: (GRAV[x["gravidade"]], -(x["valor"] or 0)))

    # ------------------------------------------------------------------ 4) linhas e números
    linhas = []
    for p in pnl:
        dpd, ent, lt = p.get("data_pedido"), p.get("entrega_pdv"), p.get("lt_considerado")
        prazo = (dt.date.fromisoformat(ent) - dt.date.fromisoformat(dpd)).days if dpd and ent else None
        hs = hist_l.get(p["ordem_pa"], [])
        conc = _concluido(p)
        linhas.append(dict(
            ordem_pa=p["ordem_pa"], pa=p["pa"], produto=p.get("descricao_pa") or p["produto"], pedido=_ped(p), ped_lipson=p.get("ped_lipson") or "",
            quantidade=p.get("quantidade"), valor=p.get("valor") or 0.0, entrega=ent, entrega_considerada=p.get("entrega_considerada"),
            previsao=p.get("previsao"), atraso=p.get("atraso") or 0, situacao=p.get("situacao"), situacao_tela=p.get("situacao_tela") or p.get("situacao"),
                    programacao_vencida=bool(p.get("programacao_vencida")), pcp=p.get("pcp"), prioridade=p.get("prioridade"),
            data_programada=p.get("data_programada"), status_producao=p.get("status_producao") or "", ops=p.get("ops") or [], concluido=conc,
            etapa_producao=p.get("etapa_producao") or "", apontado_em=p.get("apontado_em"),
            vencido=bool(ent and ent < hoje and not conc), data_pedido=dpd, prazo_dado=prazo, lead_time=lt,
            fora_lead_time=bool(prazo is not None and lt and prazo < lt), material_em_casa=p.get("material_em_casa"),
            material_completo_em=p.get("material_completo_em"), material_pc_atrasado=p.get("material_pc_atrasado"), ordens_granel=p.get("ordens_granel") or [],
            reprogramacoes=sum(1 for h in hs if h["tipo"] == "REPROGRAMADO"), adiado=any(h["adiou"] for h in hs),
            impactado=len(impact_l.get(p["ordem_pa"], [])), motivos=motivos_l.get(p["ordem_pa"], []),
            historico=sorted(hs + impact_l.get(p["ordem_pa"], []), key=lambda h: h["quando"] or "")))
    linhas.sort(key=lambda l: (-(l["atraso"] or 0) if not l["concluido"] else 1, l["entrega_considerada"] or "9999"))

    def soma(ls):
        return dict(n=len(ls), valor=round(sum(l["valor"] for l in ls), 2), unidades=round(sum(l["quantidade"] or 0 for l in ls), 2))
    abertas = [l for l in linhas if not l["concluido"]]
    k = dict(
        # mesmas contas do Painel de Pedidos (pela situação da linha) — um número só para cada conceito
        carteira=soma(linhas), no_prazo=soma([l for l in abertas if (l["situacao"] or "") == "NO PRAZO" and not l.get("programacao_vencida")]),
        vao_atrasar=soma([l for l in abertas if (l["situacao"] or "").startswith("ATRASA")
                          or ((l["situacao"] or "") == "NO PRAZO" and l.get("programacao_vencida"))]),
        programacao_vencida=soma([l for l in abertas if l.get("programacao_vencida")]),
        vencidos=soma([l for l in linhas if l["vencido"]]), sem_material=soma([l for l in abertas if "COMPRAR" in (l["situacao"] or "")]),
        aguardam_pc=soma([l for l in abertas if any(m["situacao"] == "COBERTO POR PEDIDO DE COMPRA" for m in l["motivos"])
                         and not any(m["falta_comprar"] > 1e-9 for m in l["motivos"])]),
        pc_atrasado=soma([l for l in abertas if l["material_pc_atrasado"]]),
        cliente_envia=soma([l for l in abertas if any(m["cliente_envia"] and m["falta_comprar"] > 1e-9 for m in l["motivos"])]),
        fora_lead_time=soma([l for l in linhas if l["fora_lead_time"]]), programados=soma([l for l in abertas if l["data_programada"]]),
        reprogramados=soma([l for l in linhas if l["reprogramacoes"]]), adiados=soma([l for l in linhas if l["adiado"]]),
        impactados=soma([l for l in linhas if l["impactado"]]), concluidos=soma([l for l in linhas if l["concluido"]]),
        completos_sem_prog=soma([l for l in abertas if l["material_em_casa"] and not l["data_programada"]]),
        apontados=soma([l for l in linhas if l["etapa_producao"] == "APONTADO"]),
        atrasam_total=soma([l for l in abertas if (l["atraso"] or 0) > 0]))      # por qualquer motivo (inclui dependem de compra)
    _atr = [l["atraso"] for l in abertas if l["atraso"]]
    atraso_medio = (sum(_atr) / len(_atr)) if _atr else 0
    # entregas por mês (pedido × previsão) e faturado nos últimos meses
    meses = defaultdict(lambda: dict(valor=0.0, no_prazo=0.0, atrasa=0.0, n=0))
    for l in abertas:
        m_ = (l["entrega_considerada"] or "")[:7] or "sem data"
        meses[m_]["valor"] += l["valor"]
        meses[m_]["n"] += 1
        meses[m_]["atrasa" if l["atraso"] else "no_prazo"] += l["valor"]
    fat = defaultdict(float)
    for f in out.get("faturados") or []:
        if f.get("cliente") == nome:
            fat[f["mes"]] += f.get("valor") or 0
    return dict(existe=True, hoje=hoje, cliente=dict(id=c.id, nome=nome), clientes=[dict(id=x.id, nome=x.nome) for x in perm],
                planejadores=planejadores, kpis=k, atraso_medio=round(atraso_medio, 1), eventos=eventos,
                contagem_eventos=dict(ALTA=sum(1 for x in eventos if x["gravidade"] == "ALTA"), MÉDIA=sum(1 for x in eventos if x["gravidade"] == "MÉDIA")),
                linhas=linhas, envios=envios, meses=[dict(mes=m_, **{k_: round(v, 2) if isinstance(v, float) else v for k_, v in d.items()}) for m_, d in sorted(meses.items())],
                faturado=[dict(mes=m_, valor=round(v, 2)) for m_, v in sorted(fat.items())[-6:]], dias=dias)
