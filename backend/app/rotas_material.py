"""Relatório "Material completo × programação" (Produção) — regra R4.

Por linha de pedido: desde quando o material está completo (em casa), quando o PCP programou e para quando, quantos dias
ficou completo esperando programação, e se perdeu o material (quando, por quê, quem). Usa material_estado/material_eventos
(gravados a cada carga SAP e a cada mudança gravada) e o histórico da programação do PCP.
"""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends
from sqlalchemy import select

from . import db, material, servico
from .auth import get_db, usuario_atual
from .rotas_pcp import _linhas, historico

router = APIRouter()


@router.get("/api/pcp/material-programacao")
def material_programacao(u=Depends(usuario_atual), s=Depends(get_db)):
    linhas = _linhas(u, s)
    hoje = dt.date.fromisoformat(linhas[0]["hoje"]) if linhas else dt.date.today()
    if s.scalar(select(db.MaterialEstado).limit(1)) is None and linhas:      # 1º uso: cria a foto inicial
        imp = s.get(db.Importacao, linhas[0]["importacao_id"])
        material.fotografar(s, servico.calculo_global(imp, s), "INÍCIO DO HISTÓRICO", u.id, entradas=servico.base_da_carga(imp, s)[1])
    est = {e.chave: e for e in s.scalars(select(db.MaterialEstado))}
    chaves = {}
    for l in linhas:
        if l.get("op_granel"):
            continue
        chaves[material.chave(l["cliente_nome"] if not l.get("cliente") else l["cliente"], l["pa"], l["pedido_cliente"], l["entrega_pdv"], l["ocorrencia"])] = l
    evs = material.eventos_por_chave(s, set(chaves))
    from .auth import VEEM_TODOS
    ve_todos = u.perfil in VEEM_TODOS or bool(u.acesso_geral)
    nomes_cli = {c.nome for c in s.scalars(select(db.Cliente))}
    evs = {k: [material.evento_para(x, k.split("|")[0], ve_todos, nomes_cli) for x in v] for k, v in evs.items()}
    hist = historico({l["cliente_id"] for l in linhas}, s)
    out = []
    for k, l in chaves.items():
        e = est.get(k)
        h = hist.get((l["cliente_id"], l["pa"], l["pedido_cliente"] or "", dt.date.fromisoformat(l["entrega_pdv"]) if l["entrega_pdv"] else None, l["ocorrencia"]), [])
        prog_em = next((x["quando"] for x in reversed(h) if x["acao"] == "PROGRAMADO"), None)        # última vez que entrou na programação
        sit = material.situacao(l)
        desde = e.completo_desde if e is not None and e.completo_desde else None
        ev = evs.get(k, [])
        perda = next((x for x in reversed(ev) if x["evento"] == "PERDEU O MATERIAL"), None)
        agora = dt.date.today()
        if desde and prog_em and l.get("data_programada"):
            pe = dt.datetime.fromisoformat(prog_em)
            espera = (pe.date() - desde.date()).days if pe >= desde.replace(second=0, microsecond=0) else None      # programado antes do início do histórico: não se sabe
        elif desde and not l.get("data_programada"):
            espera = max(0, (agora - desde.date()).days)
        else:
            espera = None
        # WEB45: uma pergunta por grupo — o que precisa de ação aparece primeiro
        dp = dt.date.fromisoformat(l["data_programada"]) if l.get("data_programada") else None
        comp_em = dt.date.fromisoformat(l["material_completo_em"]) if l.get("material_completo_em") else None
        problemas = []
        if dp and sit != material.PRODUZIDO:
            if dp < hoje:
                problemas.append(f"a data de produção ({dp.strftime('%d/%m/%Y')}) já passou e o PA não foi finalizado")
            if sit == material.INCOMPLETO:
                problemas.append(f"programado sem material — falta comprar ({int(l.get('insumos_em_falta') or 0)} insumo(s))")
            elif sit == material.COM_PC and comp_em and comp_em > dp:
                problemas.append(f"o material só fica completo em {comp_em.strftime('%d/%m/%Y')} (pedido de compra), depois da data de produção")
            if l.get("sem_op"):
                problemas.append("sem OP aberta no Beas (a programação não reserva material)")
        # WEB48: lote de um insumo deste PA vai vencer antes de ser usado — marcado em todas as situações (menos produzido)
        perde_l = [x for x in l.get("insumos_vencer") or [] if x.get("situacao") == "VAI PERDER"] if sit != material.PRODUZIDO else []
        lote_txt = "; ".join(f"lote {x['lote']} do {x['item']} vence em {dt.date.fromisoformat(str(x['validade'])[:10]).strftime('%d/%m/%Y')} antes de ser usado"
                             for x in perde_l[:3])
        if dp and perde_l:
            problemas.append(lote_txt)
        if sit == material.PRODUZIDO:
            grupo = "PRODUZIDO"
        elif dp and problemas:
            grupo = "PROGRAMADO COM PROBLEMA"
        elif dp:
            grupo = "PROGRAMADO"
        elif sit == material.EM_CASA:
            grupo = "PRONTO PARA PROGRAMAR"
        elif perda:
            grupo = "PERDEU O MATERIAL"
        else:
            grupo = "FALTA MATERIAL"
        if sit == material.EM_CASA:
            mat_txt = f"em casa desde {desde.strftime('%d/%m/%Y %H:%M')}" if desde else "em casa"
        elif sit == material.COM_PC:
            mat_txt = f"completa quando o pedido de compra chegar ({comp_em.strftime('%d/%m/%Y')})" if comp_em else "completa com pedido de compra"
        elif sit == material.PRODUZIDO:
            mat_txt = "produzido"
        else:
            mat_txt = f"falta comprar ({int(l.get('insumos_em_falta') or 0)} insumo(s))"
        out.append(dict(cliente=l.get("cliente") or l["cliente_nome"], cliente_id=l["cliente_id"], pedido=l["pedido_cliente"], pa=l["pa"],
                        produto=l["produto"], quantidade=l["quantidade"], valor=l.get("valor"), entrega=l["entrega_considerada"],
                        entrega_pdv=l["entrega_pdv"], ocorrencia=l["ocorrencia"], situacao_material=sit, material_completo_em=l.get("material_completo_em"),
                        completo_desde=desde.isoformat(timespec="minutes") if desde else None,
                        programado_em=prog_em, programado_para=l.get("data_programada"), reprogramacoes=sum(1 for x in h if x["acao"] == "REPROGRAMADO"),
                        dias_esperando=espera, grupo=grupo, problemas=problemas, material_txt=mat_txt, previsao=l.get("previsao"),
                        atraso=l.get("atraso") or 0, perdeu=bool(perda), perdeu_em=perda["quando"] if perda else None,
                        perdeu_causa=perda["causa"] if perda else "", perdeu_quem=perda["quem"] if perda else "",
                        perdeu_origem=perda["origem"] if perda else "", eventos=ev, lote_perde=bool(perde_l), lote_txt=lote_txt))
    cont = {}
    for x in out:
        cont[x["grupo"]] = cont.get(x["grupo"], 0) + 1
    espera = [x["dias_esperando"] for x in out if x["grupo"] == "PRONTO PARA PROGRAMAR" and x["dias_esperando"] is not None]
    return dict(hoje=hoje.isoformat(), linhas=out, contagem=cont,
                media_espera=round(sum(espera) / len(espera), 1) if espera else None,
                inicio_historico=min((e.atualizado for e in est.values()), default=None))


@router.get("/api/pcp/material-perdas")
def material_perdas(dias: int = 90, u=Depends(usuario_atual), s=Depends(get_db)):
    """WEB47 — Histórico: quando a linha perdeu o material (ou o material ficou para depois), por quê, quem e quanto vale.
    Resumo por causa, por cliente afetado e por quem causou; lotes que venceram ou foram bloqueados. Quem não vê todos os
    clientes vê só as linhas dos seus clientes e, de outro cliente, só o nome."""
    from .auth import VEEM_TODOS, clientes_permitidos
    import json as _json
    ve_todos = u.perfil in VEEM_TODOS or bool(u.acesso_geral)
    vis = {c.nome for c in clientes_permitidos(u, s)}
    nomes_cli = {c.nome for c in s.scalars(select(db.Cliente))}
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    linhas = {}
    for l in _linhas(u, s):
        linhas[material.chave(l.get("cliente") or l["cliente_nome"], l["pa"], l["pedido_cliente"], l["entrega_pdv"], l["ocorrencia"])] = l
    desde = dt.datetime.now() - dt.timedelta(days=max(1, min(730, dias)))
    out = []
    for ev in s.scalars(select(db.MaterialEvento).where(db.MaterialEvento.quando >= desde).order_by(db.MaterialEvento.quando.desc())):
        if ev.evento not in ("PERDEU O MATERIAL", "MUDOU A PREVISÃO DO MATERIAL"):
            continue
        if ev.evento == "MUDOU A PREVISÃO DO MATERIAL" and not (ev.situacao_para == material.INCOMPLETO or ev.situacao_para != material.EM_CASA and
                                                                (ev.completo_em_para and ev.completo_em_de and ev.completo_em_para > ev.completo_em_de)):
            continue                      # só o que PIOROU (ficou para depois ou deixou de ter data)
        if not ve_todos and ev.cliente not in vis:
            continue
        e = dict(quando=ev.quando.isoformat(timespec="minutes"), evento=ev.evento, de=ev.situacao_de or "", para=ev.situacao_para,
                 completo_em_de=ev.completo_em_de.isoformat() if ev.completo_em_de else None,
                 completo_em_para=ev.completo_em_para.isoformat() if ev.completo_em_para else None,
                 causa=ev.causa or "", origem=ev.origem or "",
                 quem="carga SAP" if (ev.origem or "").upper().startswith("CARGA") else nomes.get(ev.usuario_id, ""), categoria=ev.categoria or "",
                 dados=_json.loads(ev.dados) if ev.dados else {})
        e = material.evento_para(e, ev.cliente, ve_todos, nomes_cli)
        l = linhas.get(ev.chave) or {}
        out.append(dict(e, cliente=ev.cliente, pedido=ev.pedido, pa=ev.pa, produto=(l.get("produto") or "").split("] ")[-1],
                        valor=l.get("valor"), entrega=l.get("entrega_considerada") or (ev.entrega_pdv.isoformat() if ev.entrega_pdv else None),
                        agora=material.situacao(l) if l else "fora da carteira",
                        categoria=ev.categoria or ("CARGA SAP (sem detalhe)" if (ev.origem or "").upper().startswith("CARGA") else (ev.origem or "OUTRO"))))
    def resumo(chave_):
        r = {}
        for x in out:
            for k in chave_(x):
                z = r.setdefault(k or "—", dict(n=0, valor=0.0))
                z["n"] += 1
                z["valor"] += x["valor"] or 0
        return sorted(({"chave": k, "n": v["n"], "valor": round(v["valor"], 2)} for k, v in r.items()), key=lambda z: -z["n"])
    lotes = [dict(l, cliente=x["cliente"], pedido=x["pedido"], quando=x["quando"]) for x in out for l in (x["dados"] or {}).get("lotes") or []]
    # WEB49 (Guilherme, 09/12): VALOR EM RISCO HOJE — cada pedido conta UMA vez, só os que ainda estão sem o material em
    # casa (ou não produzidos), com a causa MAIS RECENTE (a que deixou o pedido assim agora)
    ultimo = {}
    for x in out:                                  # out vem do mais novo para o mais antigo
        k = (x["cliente"], x["pedido"], x["pa"])
        if k not in ultimo:
            ultimo[k] = x
    risco = [x for x in ultimo.values() if x["agora"] in (material.COM_PC, material.INCOMPLETO)]
    for x in out:
        x["causa_atual"] = ultimo.get((x["cliente"], x["pedido"], x["pa"])) is x
        x["ainda_sem_material"] = x["agora"] in (material.COM_PC, material.INCOMPLETO)
    por_atual = {}
    for x in risco:
        z = por_atual.setdefault(x["categoria"] or "—", dict(n=0, valor=0.0))
        z["n"] += 1
        z["valor"] += x["valor"] or 0
    em_risco = dict(n=len(risco), valor=round(sum(x["valor"] or 0 for x in risco), 2),
                    recuperados=sum(1 for x in ultimo.values() if x["agora"] == material.EM_CASA),
                    produzidos=sum(1 for x in ultimo.values() if x["agora"] == material.PRODUZIDO),
                    pedidos_atingidos=len(ultimo),
                    por_causa_atual=sorted(({"chave": k, "n": v["n"], "valor": round(v["valor"], 2)} for k, v in por_atual.items()),
                                           key=lambda z: -z["valor"]))
    return dict(dias=dias, eventos=out, por_causa=resumo(lambda x: [x["categoria"]]), por_cliente=resumo(lambda x: [x["cliente"]]),
                por_quem=resumo(lambda x: [x["quem"] or ("carga SAP" if (x["origem"] or "").upper().startswith("CARGA") else "—")]),
                causaram=resumo(lambda x: sorted(set((x["dados"] or {}).get("outros_clientes") or []) | {q.get("cliente") for q in (x["dados"] or {}).get("quem") or [] if q.get("cliente") and q.get("cliente") != x["cliente"]})),
                lotes=lotes, ve_todos=ve_todos, em_risco=em_risco)
