"""PCP — tela de PROGRAMAÇÃO.

O PCP vê todas as linhas de pedido (todos os clientes), programa a data do PA finalizado só para o que está COMPLETO
(material em casa) ou, por exceção, numa data DEPOIS da chegada do material do pedido de compra. Antes de confirmar,
o portal mostra o impacto (quem perde material). Programados vão à frente da fila do cálculo. Sugestões: PAs que
ficam completos se programados antes (ex.: PA de entrega posterior que falta menos), com o impacto nos outros.
"""
from __future__ import annotations

import datetime as dt
import threading

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, servico
from .auth import checa_cliente, clientes_permitidos, get_db, usuario_atual

router = APIRouter()
_cache: dict = {}
_lock = threading.Lock()
PODE_PROGRAMAR = ("PCP", "ADMIN")
MOTIVOS = ("Falta de material", "Pedido de compra atrasado", "Máquina / linha", "Qualidade / reprovação",
           "Prioridade da diretoria ou do cliente", "Mudança do pedido", "Mão de obra", "Data alterada no Beas", "Outro")
REF_LIBERAR = "LIBERAR_PV"          # pendência "Pedir ao PCP para liberar" a data do pedido de venda de uma linha programada


def _motivo(dados) -> tuple[str, str]:
    m = str(dados.get("motivo") or "").strip()
    obs = str(dados.get("observacao_motivo") or dados.get("obs_motivo") or "").strip()
    if m not in MOTIVOS:
        raise HTTPException(400, "Escolha o motivo da reprogramação: " + ", ".join(MOTIVOS) + ".")
    if m == "Outro" and not obs:
        raise HTTPException(400, "Motivo 'Outro': escreva qual é o motivo.")
    return m, obs


def concluido(l: dict) -> bool:
    return servico.linha_concluida(l)


def status_programacao(l: dict, hoje: dt.date) -> tuple[str, int]:
    """CONCLUÍDO / ATRASADO (data programada passou e o PA não foi finalizado) / EM PRODUÇÃO / NO PRAZO."""
    if not l.get("data_programada"):
        return "", 0
    dp = dt.date.fromisoformat(l["data_programada"])
    if concluido(l):
        return "CONCLUÍDO", 0
    if dp < hoje:
        return "ATRASADO", (hoje - dp).days
    st = (l.get("status_producao") or "").lower()
    if l.get("situacao") == "PRODUZINDO" or "produção" in st:
        return "EM PRODUÇÃO", 0
    return "NO PRAZO", 0


def _ultima(cid, s):
    return s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc()).limit(1))


def _ident(p: dict) -> tuple:
    return (p["pa"], p["pedido_cliente"] or "", dt.date.fromisoformat(p["entrega_pdv"]) if p["entrega_pdv"] else None, p["ocorrencia"])


def _linhas(u, s):
    """Todas as linhas que o usuário enxerga, com cliente e importação de origem."""
    out, vistos = [], set()
    for c in clientes_permitidos(u, s):
        imp = _ultima(c.id, s)
        if imp is None:
            continue
        r = servico.resultado(imp, s)
        for p in r["painel"]:
            k = (imp.id, p["ordem_pa"])
            if k in vistos:
                continue
            vistos.add(k)
            out.append(dict({k2: v for k2, v in p.items() if k2 != "insumos"}, cliente_id=c.id, cliente_nome=c.nome,
                            importacao_id=imp.id, hoje=r["hoje"],
                            insumos_falta=[dict(codigo=x["codigo"], descricao=x["descricao"], falta=x["falta"], um=x["um"])
                                           for x in p["insumos"] if x["falta"] > 0]))
    return out


@router.get("/api/pcp/programacao")
def programacao(u=Depends(usuario_atual), s=Depends(get_db)):
    linhas = _linhas(u, s)
    cont = {}
    for l in linhas:
        cont[l["pcp"]] = cont.get(l["pcp"], 0) + 1
    from . import chao_fabrica, sap_conector
    from .rotas_alertas import carga_global
    _g, _out, e = carga_global(s)
    chao_fabrica.datas_beas(linhas, (e or {}).get("ops_beas") or [])
    lib = pedidos_liberacao(s)
    for l in linhas:
        l["pedido_liberacao"] = lib.get(_ref_liberar(l["cliente_id"], l["pa"], l["pedido_cliente"], l["entrega_pdv"], l["ocorrencia"]))
    return dict(linhas=linhas, contagem=cont, pode_programar=u.perfil in PODE_PROGRAMAR,
                dono_data_op=sap_conector.config(s).get("dono_data_op") or "PORTAL",
                hoje=linhas[0]["hoje"] if linhas else dt.date.today().isoformat())


def _comparar(antes: dict, depois: dict, alvo: int) -> list[dict]:
    """Linhas (de todos os clientes) que pioram com a programação — pela COMPARAÇÃO ÚNICA do portal (impactos.comparar):
    perdem o material em casa, completam mais tarde, a previsão piora, atrasam mais ou passam a faltar mais insumos."""
    from . import impactos
    al = next((p for p in depois["painel"] if p["ordem_pa"] == alvo), None)
    alvos = {impactos._ident(al)} if al else set()
    cmp_ = impactos.comparar(antes, depois, alvos)
    imp = []
    for x in cmp_["pioraram"]:
        imp.append(dict(ordem_pa=x["ordem_pa"], cliente=x["cliente"], pedido=x["pedido"], pa=x["pa"], produto=x["produto"], entrega=x["entrega"],
                        programado=x["programado"], situacao_antes=x["antes"]["situacao"], situacao_depois=x["depois"]["situacao"],
                        motivo=x["motivo"], causa=x.get("causa", ""), valor=x.get("valor"), insumos=x.get("insumos") or [],
                        perde_material=bool(x["antes"].get("em_casa") and not x["depois"].get("em_casa"))))
    imp.sort(key=lambda x: (not x["programado"], x["entrega"] or "9999"))
    return imp


def _avaliar(imp: db.Importacao, s, ident: tuple, data: dt.date | None, so_em_casa: bool = False) -> dict:
    """1º tenta como programação normal (material em casa: reserva o estoque, vai à frente da fila);
    senão, como exceção (conta com o pedido de compra): só vale numa data DEPOIS da chegada do material."""
    antes = servico.calculo_global(imp, s)
    memo = antes.setdefault("_avaliacoes", {})        # vive junto com o resultado em cache: muda o estado, zera
    if (ident, data) in memo:
        return dict(memo[(ident, data)])
    if so_em_casa and (ident, data, "casa") in memo:
        return dict(memo[(ident, data, "casa")])
    r = _avaliar_calc(imp, s, ident, data, antes, so_em_casa)
    if len(memo) < 500:
        memo[(ident, data, "casa") if r.get("_parcial") else (ident, data)] = dict(r)
    return r


def sem_op(p: dict) -> bool:
    """WEB44: carga SAP e a linha não tem OP aberta (o pedido inteiro sem OP). OP parcial (parte do pedido) pode programar."""
    return p.get("op_aberta") is not None and (p.get("op_aberta") or 0) <= 0.5


def _avaliar_calc(imp, s, ident, data, antes, so_em_casa=False) -> dict:
    linha_a = next((p for p in antes["painel"] if _ident(p) == ident), None)
    if linha_a is None:
        raise HTTPException(404, "Linha não encontrada na carteira atual (reimportaram a carteira?).")
    hoje = dt.date.fromisoformat(antes["hoje"])
    lim = lambda d: {k: v for k, v in d.items() if k != "insumos"}
    if linha_a["situacao"] in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
        return dict(ok=False, excecao=False, motivo="PA já produzido / em produção.", linha=lim(linha_a),
                    material_completo_em=linha_a["material_completo_em"], material_em_casa=False, impactos=[])
    if sem_op(linha_a):
        return dict(ok=False, excecao=False, sem_op=True, linha=lim(linha_a),
                    motivo="Este pedido ainda não tem OP aberta no Beas. Abra a OP no Beas antes de programar: é a OP que gera a "
                           "necessidade e o empenho do material.",
                    material_completo_em=linha_a["material_completo_em"], material_em_casa=linha_a["material_em_casa"], impactos=[])
    if data and data < hoje:
        return dict(ok=False, excecao=False, motivo="A data programada não pode ser antes de hoje.", linha=lim(linha_a),
                    material_completo_em=linha_a["material_completo_em"], material_em_casa=linha_a["material_em_casa"], impactos=[])
    depois = servico.calculo_global(imp, s, prog_extra={ident: (data or hoje, False)})
    linha = next(p for p in depois["painel"] if _ident(p) == ident)
    if linha["material_em_casa"]:
        return dict(ok=True, excecao=False, motivo="", linha=lim(linha), material_completo_em=linha["material_completo_em"],
                    material_em_casa=True, impactos=_comparar(antes, depois, linha["ordem_pa"]))
    if so_em_casa:      # sugestões do PCP: só interessa se fica com o material em casa (não calcula a exceção)
        return dict(ok=False, excecao=False, motivo="", linha=lim(linha), material_completo_em=linha["material_completo_em"],
                    material_em_casa=False, impactos=[], _parcial=True)
    # exceção: na data programada, contando com o pedido de compra
    depois = servico.calculo_global(imp, s, prog_extra={ident: (data or hoje, True)})
    linha = next(p for p in depois["painel"] if _ident(p) == ident)
    if not linha["material_completo_em"]:
        return dict(ok=False, excecao=False, motivo="Material incompleto: falta comprar insumo (não há pedido de compra que complete).",
                    linha=lim(linha), material_completo_em=None, material_em_casa=False, impactos=[])
    if linha.get("material_pc_atrasado"):
        return dict(ok=False, excecao=True, linha=lim(linha), material_completo_em=linha["material_completo_em"], material_em_casa=False,
                    motivo="O pedido de compra que completa este PA está ATRASADO (a data de entrega já passou e o material não chegou). "
                           "Peça a nova data ao fornecedor e atualize o pedido no SAP antes de programar.", impactos=[])
    chega = dt.date.fromisoformat(linha["material_completo_em"])
    ok = data is not None and data > chega
    return dict(ok=ok, excecao=True, linha=lim(linha), material_completo_em=linha["material_completo_em"], material_em_casa=False,
                motivo="" if ok else (f"Material ainda não está completo: só completa com a chegada do pedido de compra em {chega:%d/%m/%Y}. "
                                      f"Programe numa data DEPOIS disso (a partir de {chega + dt.timedelta(days=1):%d/%m/%Y})."),
                impactos=_comparar(antes, depois, linha["ordem_pa"]))


def lotes_que_vencem(linha: dict, inicio: dt.date | None) -> list[dict]:
    """Lotes que esta linha usa e que vencem ANTES do início programado (não poderão ser usados)."""
    if not inicio:
        return []
    out = []
    for x in linha.get("insumos_vencer") or []:
        if x.get("validade") and x["validade"] < inicio.isoformat() and x.get("situacao") != "GRANEL":
            q = f"{(x.get('qtd') or 0):,.0f}".replace(",", ".")
            out.append(dict(item=x["item"], descricao=(x.get("descricao") or "").split(" [estoque ")[0], lote=x["lote"], validade=x["validade"],
                            qtd=x.get("qtd"), consumido=x.get("consumido"),
                            texto=f"lote {x['lote']} de {x['item']} vence {x['validade'][8:10]}/{x['validade'][5:7]}/{x['validade'][:4]}, "
                                  f"antes do início {inicio:%d/%m/%Y} — {q} no lote"))
    return out


def _alvo(dados, u, s):
    cid = int(dados["cliente_id"])
    checa_cliente(u, cid, s)
    imp = _ultima(cid, s)
    if imp is None:
        raise HTTPException(404, "Cliente sem carteira.")
    ent = dados.get("entrega_pdv")
    ident = (dados["pa"], dados.get("pedido") or "", dt.date.fromisoformat(ent) if ent else None, int(dados.get("ocorrencia") or 1))
    data = dt.date.fromisoformat(dados["data"]) if dados.get("data") else None
    return cid, imp, ident, data


@router.post("/api/pcp/previa")
def previa(dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """dados: {cliente_id, pa, pedido, entrega_pdv, ocorrencia, data} — mostra se pode programar e o impacto, sem gravar."""
    _cid, imp, ident, data = _alvo(dados, u, s)
    av = _avaliar(imp, s, ident, data)
    ini = dt.date.fromisoformat(dados["data_inicio"]) if dados.get("data_inicio") else data
    av["lotes_vencem"] = lotes_que_vencem(av.get("linha") or {}, ini)
    return av


@router.post("/api/pcp/programar")
def programar(dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in PODE_PROGRAMAR:
        raise HTTPException(403, "Só o PCP (ou o Administrador) programa a produção.")
    cid, imp, ident, data = _alvo(dados, u, s)
    if data is None:
        raise HTTPException(400, "Informe a data do PA finalizado.")
    av = _avaliar(imp, s, ident, data)
    if not av["ok"]:
        raise HTTPException(400, av["motivo"])
    antes = servico.calculo_global(imp, s)
    acao_h, motivo_h, obs_h, anterior = "PROGRAMADO", "", "", None
    p = s.scalar(select(db.Programacao).where(db.Programacao.cliente_id == cid, db.Programacao.pa == ident[0],
                                              db.Programacao.pedido == ident[1], db.Programacao.entrega_pdv == ident[2],
                                              db.Programacao.ocorrencia == ident[3]))
    hist = dict(cliente_id=cid, pa=ident[0], pedido=ident[1], entrega_pdv=ident[2], ocorrencia=ident[3], usuario_id=u.id, data_nova=data)
    inicio = dt.date.fromisoformat(dados["data_inicio"]) if dados.get("data_inicio") else data
    if inicio > data:
        raise HTTPException(400, "O início da produção não pode ser depois da data do PA finalizado (término).")
    vencem = lotes_que_vencem(av.get("linha") or {}, inicio)
    if vencem and not dados.get("ciente_vencimento"):
        raise HTTPException(400, "Atenção: " + "; ".join(v["texto"] for v in vencem)
                            + ". Marque que está ciente (o material desse lote não poderá ser usado) ou escolha um início antes do vencimento.")
    ops = [str(o) for o in (av.get("linha") or {}).get("ops") or [] if str(o).strip()]
    h = None
    if p is None:
        p = db.Programacao(cliente_id=cid, pa=ident[0], pedido=ident[1], entrega_pdv=ident[2], ocorrencia=ident[3])
        s.add(p)
        h = db.ProgramacaoHistorico(acao="PROGRAMADO", ops=", ".join(ops), **hist)
    elif p.data_programada != data or (p.data_inicio or p.data_programada) != inicio:
        motivo, obs = _motivo(dados)             # reprogramar: motivo obrigatório
        acao_h, motivo_h, obs_h, anterior = "REPROGRAMADO", motivo, obs, p.data_programada
        h = db.ProgramacaoHistorico(acao="REPROGRAMADO", data_anterior=p.data_programada, motivo=motivo, observacao=obs, ops=", ".join(ops), **hist)
    if h is not None:
        if vencem:
            h.observacao = ((h.observacao or "") + " | ciente: " + "; ".join(v["texto"] for v in vencem)).strip(" |")
        s.add(h)
    p.data_programada, p.data_inicio, p.excecao, p.observacao, p.atualizado_por = data, inicio, av["excecao"], str(dados.get("observacao") or ""), u.id
    s.add(db.Auditoria(usuario_id=u.id, cliente_id=cid, acao="programacao",
                       detalhe=f"{ident[0]} {ident[1]} -> {data:%d/%m/%Y}" + (" (exceção: conta com pedido de compra)" if av["excecao"] else "")
                       + (f" | impacta {len(av['impactos'])} linha(s)" if av["impactos"] else "")))
    # grava início/término nas OPs do SAP ligadas à linha (quando pedido e quando a gravação no SAP está ligada)
    sap_res = []
    if dados.get("gravar_sap") and h is not None:
        from . import sap_gravar
        if not ops:
            sap_res.append(dict(ok=False, op="", mensagem="Esta linha não tem OP no Beas — a programação ficou só no portal."))
        for op in ops:
            try:
                r_ = sap_gravar.gravar_op(s, u, op, inicio, data, motivo_h or "Programação", obs_h, item=ident[0],
                                          antes=anterior.isoformat() if anterior else "")
            except sap_gravar.ErroGravacao as e:
                r_ = dict(ok=False, mensagem=str(e))
            sap_res.append(dict(r_, op=op))
        h.sap = " | ".join(("OK " if x["ok"] else "ERRO ") + x["mensagem"] for x in sap_res)[:300]
    s.commit()
    _limpar(s)
    _historico_impacto(s, u, imp, antes, acao_h, ident, cid,
                       (f"de {anterior:%d/%m/%Y} " if anterior else "") + f"para {data:%d/%m/%Y}" + (" (exceção: conta com pedido de compra)" if av["excecao"] else ""),
                       motivo_h, obs_h)
    return dict(ok=True, excecao=av["excecao"], impactos=av["impactos"], sap=sap_res, ops=ops)


def _historico_impacto(s, u, imp, antes, acao, ident, cid, texto, motivo="", obs=""):
    from . import impactos
    depois = servico.calculo_global(imp, s)
    alvo = (ident[0], ident[1], ident[2].isoformat() if ident[2] else None, ident[3])
    c = s.get(db.Cliente, cid)
    impactos.registrar(s, u, acao, impactos.comparar(antes, depois, {alvo}), cliente_id=cid, cliente=c.nome if c else "",
                       pa=ident[0], pedido=ident[1], descricao=f"Programação do PA {texto}", motivo=motivo, observacao=obs)
    s.commit()


@router.delete("/api/pcp/programar/{pid}")
def desprogramar(pid: int, motivo: str = "", observacao_motivo: str = "", u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in PODE_PROGRAMAR:
        raise HTTPException(403, "Só o PCP (ou o Administrador) programa a produção.")
    p = s.get(db.Programacao, pid)
    if p is None:
        raise HTTPException(404, "Programação não encontrada.")
    checa_cliente(u, p.cliente_id, s)
    m, obs = _motivo(dict(motivo=motivo, observacao_motivo=observacao_motivo))
    imp = _ultima(p.cliente_id, s)
    antes = servico.calculo_global(imp, s) if imp else None
    ident, cid_, dant = (p.pa, p.pedido, p.entrega_pdv, p.ocorrencia), p.cliente_id, p.data_programada
    s.add(db.ProgramacaoHistorico(cliente_id=p.cliente_id, pa=p.pa, pedido=p.pedido, entrega_pdv=p.entrega_pdv, ocorrencia=p.ocorrencia,
                                  acao="REMOVIDO", data_anterior=p.data_programada, motivo=m, observacao=obs, usuario_id=u.id))
    s.add(db.Auditoria(usuario_id=u.id, cliente_id=p.cliente_id, acao="programacao_removida", detalhe=f"{p.pa} {p.pedido} ({m})"))
    for pend in s.scalars(select(db.Pendencia).where(db.Pendencia.status == "ABERTA",
                                                     db.Pendencia.referencia == _ref_liberar(p.cliente_id, p.pa, p.pedido, p.entrega_pdv, p.ocorrencia))):
        pend.status, pend.concluido_em = "CONCLUÍDA", dt.datetime.now()
        pend.solucao = f"Linha tirada da programação por {u.nome} em {dt.date.today():%d/%m/%Y} (motivo: {m}{' — ' + obs if obs else ''}). A data do pedido de venda está liberada."
    s.delete(p)
    s.commit()
    _limpar(s)
    if antes is not None:
        _historico_impacto(s, u, imp, antes, "REMOVIDO", ident, cid_, f"programada para {dant:%d/%m/%Y} retirada", m, obs)
    return dict(ok=True)


def _limpar(s):
    for c in s.scalars(select(db.Cliente)):
        servico.invalidar(c.id)
    with _lock:
        _cache.clear()


@router.get("/api/pcp/sugestoes")
def sugestoes(u=Depends(usuario_atual), s=Depends(get_db)):
    """PAs que ficam com material completo se forem programados antes — com o impacto nos outros. Mostra primeiro os que
    passam na frente de PAs de entrega anterior (o caso 'PA depois que falta menos')."""
    linhas = _linhas(u, s)
    chave = (u.id, tuple(sorted((l["importacao_id"], l["ordem_pa"], l["pcp"], l.get("data_programada") or "") for l in linhas)))
    with _lock:
        if chave in _cache:
            return _cache[chave]
    cands = [l for l in linhas if l["pcp"] in ("COMPLETA COM PEDIDO DE COMPRA", "INCOMPLETO") and not l.get("data_programada") and not l.get("sem_op")]
    cands.sort(key=lambda l: (len(l["insumos_falta"]), l["entrega_considerada"] or "9999"))
    out = []
    for l in cands[:20]:
        imp = s.get(db.Importacao, l["importacao_id"])
        ident = (l["pa"], l["pedido_cliente"] or "", dt.date.fromisoformat(l["entrega_pdv"]) if l["entrega_pdv"] else None, l["ocorrencia"])
        # filtro rápido: se o estoque físico inteiro de um insumo que falta não cobre esta linha, ir para a frente não resolve
        base_ = servico.calculo_global(imp, s)
        disp = base_.get("_disp") or base_.setdefault("_disp", {i["codigo"]: i.get("disponivel") or 0 for i in base_["insumos"]})
        la = next((p for p in base_["painel"] if _ident(p) == ident), None)
        if la is not None and any((x.get("falta") or 0) > 1e-9 and (disp.get(x["codigo"]) or 0) < (x.get("necessidade") or 0) - 1e-6
                                  for x in la.get("insumos") or []):
            continue
        av = _avaliar(imp, s, ident, None, so_em_casa=True)
        if not av["material_em_casa"]:
            continue
        frente = [x for x in av["impactos"] if (x["entrega"] or "9999") < (l["entrega_considerada"] or "9999")]
        out.append(dict(cliente_id=l["cliente_id"], cliente=l["cliente_nome"], pedido=l["pedido_cliente"], pa=l["pa"],
                        produto=l["produto"], quantidade=l["quantidade"], entrega=l["entrega_considerada"], valor=l.get("valor"),
                        entrega_pdv=l["entrega_pdv"], ocorrencia=l["ocorrencia"], situacao=l["situacao"],
                        faltava=l["insumos_falta"], impactos=av["impactos"], passa_na_frente=len(frente),
                        texto=(f"Se programar agora, {l['pa']} ({l['cliente_nome']}, entrega {_br(l['entrega_considerada'])}) fica com o material "
                               f"completo usando o estoque" + (f" — passa na frente de {len(frente)} PA(s) de entrega anterior." if frente else ".")
                               + (f" Impacto: {len(av['impactos'])} linha(s) pioram." if av["impactos"] else " Não prejudica nenhuma outra linha."))))
    out.sort(key=lambda x: (len(x["impactos"]) > 0, len(x["impactos"]), x["entrega"] or "9999"))
    # WEB44: material completo, mas sem OP aberta no Beas — o passo seguinte é abrir a OP (sem OP não se programa)
    abrir = [dict(cliente_id=l["cliente_id"], cliente=l["cliente_nome"], pedido=l["pedido_cliente"], pa=l["pa"], produto=l["produto"],
                  quantidade=l["quantidade"], entrega=l["entrega_considerada"], valor=l.get("valor"),
                  texto=f"{l['pa']} ({l['cliente_nome']}, entrega {_br(l['entrega_considerada'])}): material completo, mas sem OP no Beas — "
                        "abra a OP para poder programar.")
             for l in linhas if l.get("sem_op") and l["pcp"] in ("COMPLETO — A PROGRAMAR", "COMPLETA COM PEDIDO DE COMPRA")]
    abrir.sort(key=lambda x: x["entrega"] or "9999")
    r = dict(sugestoes=out, avaliados=min(20, len(cands)), candidatos=len(cands), abrir_op=abrir)
    with _lock:
        _cache[chave] = r
    return r


def _br(iso):
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else "sem data"


def historico(cids, s) -> dict:
    """(cliente_id, pa, pedido, entrega_pdv, ocorrência) -> lista de eventos (mais antigo primeiro)."""
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    out = {}
    for h in s.scalars(select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.cliente_id.in_(list(cids)))
                       .order_by(db.ProgramacaoHistorico.quando, db.ProgramacaoHistorico.id)):
        out.setdefault((h.cliente_id, h.pa, h.pedido, h.entrega_pdv, h.ocorrencia), []).append(dict(
            acao=h.acao, data_anterior=h.data_anterior.isoformat() if h.data_anterior else None,
            data_nova=h.data_nova.isoformat() if h.data_nova else None, motivo=h.motivo or "", observacao=h.observacao or "",
            usuario=nomes.get(h.usuario_id, ""), quando=h.quando.isoformat(timespec="minutes") if h.quando else None,
            ops=h.ops or "", sap=h.sap or ""))
    return out


@router.get("/api/pcp/acompanhamento")
def acompanhamento(u=Depends(usuario_atual), s=Depends(get_db)):
    """Acompanhamento da programação: o que o PCP programou está acontecendo? Status, atraso, reprogramações e motivos."""
    linhas = _linhas(u, s)
    hoje = dt.date.fromisoformat(linhas[0]["hoje"]) if linhas else dt.date.today()
    cids = {l["cliente_id"] for l in linhas}
    hist = historico(cids, s)
    progs, motivos = [], {}
    for l in linhas:
        chave = (l["cliente_id"], l["pa"], l["pedido_cliente"] or "", dt.date.fromisoformat(l["entrega_pdv"]) if l["entrega_pdv"] else None, l["ocorrencia"])
        h = hist.get(chave, [])
        if not l.get("data_programada") and not h:
            continue
        st, dias = status_programacao(l, hoje)
        rep_ = [x for x in h if x["acao"] == "REPROGRAMADO"]
        for x in rep_:
            motivos[x["motivo"]] = motivos.get(x["motivo"], 0) + 1
        primeira = next((x["data_nova"] for x in h if x["acao"] == "PROGRAMADO"), l.get("data_programada"))
        progs.append(dict({k: l.get(k) for k in ("cliente_id", "cliente_nome", "importacao_id", "ordem_pa", "pa", "produto", "quantidade", "valor",
                                                  "pedido_cliente", "entrega_pdv", "ocorrencia", "entrega_considerada", "data_programada",
                                                  "programacao_id", "programacao_excecao", "programacao_alerta", "status_producao", "situacao",
                                                  "material_em_casa", "material_completo_em", "material_pc_atrasado", "pcp", "ops")},
                          status=st or "REMOVIDO", dias_atraso=dias, reprogramacoes=len(rep_), primeira_data=primeira,
                          ultimo_motivo=rep_[-1]["motivo"] if rep_ else "", historico=h))
    ativos = [p for p in progs if p["data_programada"]]
    vencidos = [p for p in ativos if p["status"] == "CONCLUÍDO" or (p["data_programada"] and p["data_programada"] < hoje.isoformat())]
    na_data = [p for p in vencidos if p["status"] == "CONCLUÍDO" and not p["reprogramacoes"]]
    cont = {}
    for p in ativos:
        cont[p["status"]] = cont.get(p["status"], 0) + 1
    return dict(hoje=hoje.isoformat(), linhas=progs, contagem=cont, motivos=sorted(motivos.items(), key=lambda x: -x[1]),
                aderencia=(len(na_data) / len(vencidos)) if vencidos else None, vencidos=len(vencidos), cumpridos_na_data=len(na_data),
                total_reprogramacoes=sum(p["reprogramacoes"] for p in progs), lista_motivos=list(MOTIVOS),
                pode_programar=u.perfil in PODE_PROGRAMAR)


@router.get("/api/pcp/motivos")
def motivos_(u=Depends(usuario_atual)):
    return dict(motivos=list(MOTIVOS))


# ------------------------------------------------------------------ PV travado: "Pedir ao PCP para liberar"
def _ref_liberar(cid, pa, pedido, entrega, ocorrencia) -> str:
    ent = entrega.isoformat() if isinstance(entrega, dt.date) else (str(entrega)[:10] if entrega else "")
    return f"{REF_LIBERAR}|{cid}|{pa}|{pedido or ''}|{ent}|{int(ocorrencia or 1)}"


def pedidos_liberacao(s) -> dict:
    """referência -> pedido aberto (planejador pediu ao PCP para tirar a linha da programação)."""
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    return {p.referencia: dict(id=p.id, motivo=p.descricao or "", por=nomes.get(p.criado_por, ""),
                               quando=p.criado_em.isoformat(timespec="minutes") if p.criado_em else None)
            for p in s.scalars(select(db.Pendencia).where(db.Pendencia.status == "ABERTA", db.Pendencia.referencia.like(REF_LIBERAR + "|%")))}


def _linha_alvo(d: dict):
    ent = d.get("entrega_pdv")
    return (int(d.get("cliente_id") or 0), str(d.get("pa") or ""), str(d.get("pedido") or ""),
            dt.date.fromisoformat(str(ent)[:10]) if ent else None, int(d.get("ocorrencia") or 1))


@router.get("/api/pcp/pedido-liberacao")
def pedido_liberacao(cliente_id: int, pa: str, pedido: str = "", entrega_pdv: str = "", ocorrencia: int = 1,
                     u=Depends(usuario_atual), s=Depends(get_db)):
    cid, pa_, ped, ent, oc = _linha_alvo(dict(cliente_id=cliente_id, pa=pa, pedido=pedido, entrega_pdv=entrega_pdv, ocorrencia=ocorrencia))
    checa_cliente(u, cid, s)
    from .gravacao import ALTERA_DATA_PV, programacao_da_linha
    p = programacao_da_linha(s, cid, pa_, ped, ent, oc)
    return dict(programada=p is not None, data_programada=p.data_programada.isoformat() if p else None,
                aberto=pedidos_liberacao(s).get(_ref_liberar(cid, pa_, ped, ent, oc)),
                pode_pedir=u.perfil == "PLANEJADOR", pode_tirar=u.perfil in PODE_PROGRAMAR, altera_pv=u.perfil in ALTERA_DATA_PV)


@router.post("/api/pcp/pedido-liberacao")
def pedir_liberacao(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """O planejador pede ao PCP para tirar a linha da programação (e liberar a data do pedido de venda). Vira pendência do PCP
    e aviso na Central de Avisos; quando o PCP tira a linha da programação, a pendência fecha sozinha."""
    if u.perfil != "PLANEJADOR":
        raise HTTPException(403, "Só o Planejador pede a liberação ao PCP (o PCP e o Administrador tiram a linha da programação direto).")
    cid, pa_, ped, ent, oc = _linha_alvo(d)
    c = checa_cliente(u, cid, s, editar=True)
    motivo = str(d.get("motivo") or "").strip()
    if not motivo:
        raise HTTPException(400, "Escreva o motivo (por que a data do pedido de venda precisa mudar).")
    from .gravacao import programacao_da_linha
    p = programacao_da_linha(s, cid, pa_, ped, ent, oc)
    if p is None:
        raise HTTPException(400, "Esta linha não está programada: a data do pedido de venda já pode ser alterada.")
    ref = _ref_liberar(cid, pa_, ped, ent, oc)
    if ref in pedidos_liberacao(s):
        raise HTTPException(409, "Já existe um pedido aberto para o PCP liberar esta linha.")
    nova = str(d.get("nova_data") or "")[:10]
    txt = motivo + (f" · nova data desejada para o pedido de venda: {nova[8:10]}/{nova[5:7]}/{nova[:4]}" if nova else "")
    pend = db.Pendencia(titulo=f"Liberar a data do pedido de venda: {c.nome} · {pa_}"[:200],
                        descricao=f"{u.nome} pede para tirar da programação o PA {pa_} (pedido {ped or '—'}, programado para "
                                  f"{p.data_programada:%d/%m/%Y}) para mudar a data do pedido de venda. Motivo: {txt}",
                        cliente=c.nome, referencia=ref, perfil_responsavel="PCP", prazo=dt.date.today() + dt.timedelta(days=1),
                        criado_por=u.id)
    s.add(pend)
    s.add(db.Auditoria(usuario_id=u.id, cliente_id=cid, acao="pedido_liberacao_pv", detalhe=f"{pa_} {ped} — {txt}"[:500]))
    s.commit()
    return dict(ok=True, id=pend.id)


# ------------------------------------------------------------------ OP com data mudada direto no Beas
@router.post("/api/pcp/op-beas")
def resolver_op_beas(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """A OP da linha programada está com outra data no Beas. O PCP decide:
    acao = "aceitar"  → a programação do portal passa a ser a data do Beas (reprogramação com motivo "Data alterada no Beas");
    acao = "regravar" → o portal grava de novo na OP do Beas a data programada no portal."""
    if u.perfil not in PODE_PROGRAMAR:
        raise HTTPException(403, "Só o PCP (ou o Administrador) decide a data da OP.")
    cid, pa_, ped, ent, oc = _linha_alvo(d)
    checa_cliente(u, cid, s)
    from .gravacao import programacao_da_linha
    p = programacao_da_linha(s, cid, pa_, ped, ent, oc)
    if p is None:
        raise HTTPException(404, "Esta linha não está programada no portal.")
    from . import chao_fabrica
    from .rotas_alertas import carga_global
    _g, _out, e = carga_global(s)
    lin = next((l for l in _linhas(u, s) if l["cliente_id"] == cid and l["pa"] == pa_ and (l["pedido_cliente"] or "") == ped
                and (l["entrega_pdv"] or None) == (ent.isoformat() if ent else None) and l["ocorrencia"] == oc), None)
    if lin is None:
        raise HTTPException(404, "Linha não encontrada na carteira atual.")
    chao_fabrica.datas_beas([lin], (e or {}).get("ops_beas") or [])
    if not lin.get("beas_fim"):
        raise HTTPException(400, "A OP desta linha não foi encontrada na última carga do Beas.")
    acao = d.get("acao")
    if acao == "aceitar":
        fim = dt.date.fromisoformat(lin["beas_fim"][:10])
        ini = dt.date.fromisoformat(lin["beas_inicio"][:10]) if lin.get("beas_inicio") else fim
        r = programar(dict(cliente_id=cid, pa=pa_, pedido=ped, entrega_pdv=ent.isoformat() if ent else None, ocorrencia=oc,
                           data=fim.isoformat(), data_inicio=min(ini, fim).isoformat(), motivo="Data alterada no Beas",
                           observacao_motivo=f"O PCP aceitou a data que está no Beas (era {p.data_programada:%d/%m/%Y} no portal).",
                           ciente_vencimento=bool(d.get("ciente_vencimento")), gravar_sap=False), u, s)
        return dict(r, acao="aceitar", data=fim.isoformat())
    if acao == "regravar":
        from . import sap_gravar
        st = sap_gravar.status_op(s)
        if not st["ativo"]:
            raise HTTPException(400, st["motivo"])
        res = []
        for op in [str(o) for o in lin.get("ops") or [] if str(o).strip()]:
            try:
                r_ = sap_gravar.gravar_op(s, u, op, p.data_inicio or p.data_programada, p.data_programada, "Data alterada no Beas",
                                          "O PCP regravou na OP a data programada no portal.", item=pa_, antes=lin["beas_fim"])
            except sap_gravar.ErroGravacao as x:
                r_ = dict(ok=False, mensagem=str(x))
            res.append(dict(r_, op=op))
        s.add(db.Auditoria(usuario_id=u.id, cliente_id=cid, acao="op_beas_regravada",
                           detalhe=f"{pa_} {ped} → {p.data_programada:%d/%m/%Y}: " + " | ".join(x.get("mensagem", "") for x in res)[:400]))
        s.commit()
        return dict(ok=all(x.get("ok") for x in res) and bool(res), acao="regravar", sap=res)
    raise HTTPException(400, "Ação inválida (aceitar ou regravar).")


# ------------------------------------------------------------------ Painel do planejador: botão DETALHES
@router.get("/api/clientes/{cid}/linha-detalhe")
def linha_detalhe(cid: int, pa: str, pedido: str = "", entrega_pdv: str = "", ocorrencia: int = 1, u=Depends(usuario_atual), s=Depends(get_db)):
    """Tudo o que aconteceu com uma linha de pedido: programação do PCP (com reprogramações e motivos), impactos (mudanças
    que a afetaram, de quem e por quê), histórico do material e pedido de liberação do PV."""
    import json as _json
    from . import impactos, material
    checa_cliente(u, cid, s)
    ent = dt.date.fromisoformat(entrega_pdv[:10]) if entrega_pdv else None
    h = historico({cid}, s).get((cid, pa, pedido or "", ent, int(ocorrencia or 1)), [])
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    imps = []
    from .auth import VEEM_TODOS
    ve_todos = u.perfil in VEEM_TODOS or bool(u.acesso_geral)
    cli_nome = (s.get(db.Cliente, cid).nome if s.get(db.Cliente, cid) else "")
    desde = dt.datetime.now() - dt.timedelta(days=365)
    ped_curto = (pedido or "").split(" · ")[-1]
    for x in s.scalars(select(db.ImpactoHistorico).where(db.ImpactoHistorico.quando >= desde).order_by(db.ImpactoHistorico.id.desc())):
        d = _json.loads(x.dados or "{}")
        papel, lin = None, None
        for chave_, rot in (("alvos", "MUDANÇA NESTA LINHA"), ("pioraram", "PIOROU"), ("melhoraram", "MELHOROU")):
            for l in d.get(chave_) or []:
                # WEB50: a entrega pode ter mudado no SAP depois da mudança — vale o mesmo pedido + PA
                if l.get("pa") == pa and (l.get("pedido") or "").split(" · ")[-1] == ped_curto:
                    papel, lin = rot, l
                    break
            if papel:
                break
        if papel:
            desc_, causa_, ins_ = x.descricao or "", lin.get("causa") or "", lin.get("insumos") or []
            if not ve_todos and (x.cliente or "") != cli_nome:
                # WEB47: de outro cliente, só o nome (a mudança foi num pedido de outro cliente)
                desc_ = f"{material.ROT_ORIGEM.get((x.acao or '').upper(), x.acao)} em um pedido do cliente {x.cliente}"
                causa_ = material.causa_publica_mudanca(x.acao, cli_nome, lin, x.cliente or "")
            if not ve_todos:
                ins_ = [dict(i, quem=[q if q.get("cliente") == cli_nome else dict(pa="", pedido="", cliente=q.get("cliente")) for q in i.get("quem") or []])
                        for i in ins_]
            imps.append(dict(quando=x.quando.isoformat(timespec="minutes") if x.quando else None, usuario=nomes.get(x.usuario_id, ""), acao=x.acao,
                             descricao=desc_, motivo=x.motivo or "", observacao=x.observacao or "", papel=papel,
                             o_que_mudou=lin.get("motivo") or "", causa=causa_, insumos=ins_))
        if len(imps) >= 60:
            break
    cli = s.get(db.Cliente, cid)
    k_cands = [material.chave(n, pa, pedido, ent, ocorrencia) for n in {cli.nome if cli else ""} | {e_.cliente for e_ in s.scalars(
        select(db.MaterialEstado).where(db.MaterialEstado.pa == pa, db.MaterialEstado.pedido == (pedido or "")))}]
    mat = []
    nomes_cli = {c.nome for c in s.scalars(select(db.Cliente))}
    for k_ in k_cands:
        mat += [material.evento_para(e_, k_.split("|")[0], ve_todos, nomes_cli) for e_ in material.eventos_por_chave(s, {k_}).get(k_, [])]
    est = next((e_ for e_ in (s.get(db.MaterialEstado, k_) for k_ in k_cands) if e_ is not None), None)
    # WEB50: a vida da linha do pedido de venda no SAP (carga a carga) e os PCs dos insumos que faltam a esta linha
    pv = [dict(quando=x.quando.isoformat(timespec="minutes") if x.quando else None, evento=x.evento, de=x.de or "", para=x.para or "",
               detalhe=x.detalhe or "", ped_lipson=x.ped_lipson or "", linha=x.linha or "")
          for x in s.scalars(select(db.PVEvento).where(db.PVEvento.pa == pa, db.PVEvento.pedido == (pedido or "")).order_by(db.PVEvento.id))]
    return dict(programacao=h, impactos=imps, material=sorted(mat, key=lambda z: z["quando"]), pv=pv,
                completo_desde=est.completo_desde.isoformat(timespec="minutes") if est and est.completo_desde else None,
                pedido_liberacao=pedidos_liberacao(s).get(_ref_liberar(cid, pa, pedido, ent, ocorrencia)))
