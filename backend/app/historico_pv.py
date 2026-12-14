"""WEB50 (Guilherme, 09/12/2026) — a linha do pedido de venda não se perde quando a data muda no SAP.

A identidade de uma linha no portal é cliente + PA + pedido do cliente + entrega + ocorrência (é por ela que ficam
gravadas a programação do PCP, as decisões do planejador e a foto do material). Quando o cliente pede outra data e o
SAP muda a entrega da linha do PV, a identidade muda. Antes da WEB50 a programação "sumia" na carga seguinte.

Agora, a cada carga SAP, o portal casa a carga nova com a anterior pela chave do SAP (DocEntry do PV + número da linha;
sem ela, pelo PA + pedido quando só existe uma linha de cada lado) e:
  1. registra a vida da linha do PV (tabela pv_eventos): ENTROU, DATA MUDOU, QUANTIDADE MUDOU, SAIU, FATURADO;
  2. leva a programação do PCP para a identidade nova (a data de produção fica a mesma), com o histórico da programação
     junto, grava "ENTREGA MUDOU" no histórico da programação e avisa o PCP (Central de Avisos / Minhas tarefas);
  3. leva a foto do material (material_estado) e os eventos de material para a identidade nova — o histórico de perdas
     do PA continua (não recomeça do zero).
As decisões do planejador (prioridade, data manual) continuam pedindo confirmação, como antes (pendência da carga).
"""
from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import select

from . import db

log = logging.getLogger(__name__)


def _br(d) -> str:
    if isinstance(d, str):
        try:
            d = dt.date.fromisoformat(d[:10])
        except ValueError:
            return d
    return d.strftime("%d/%m/%Y") if d else "sem data"


def _n(v) -> str:
    try:
        return f"{float(v):,.0f}".replace(",", ".")
    except (TypeError, ValueError):
        return "—"


def mapa_linhas(s, imp) -> dict:
    """ordem do PA -> dados da linha do PV na carga (identidade do portal + chave do SAP + quantidade)."""
    from . import servico
    from .motor.core import calcular
    ent = servico._entrada_base(imp, s)
    ids = servico.identidades(calcular(ent))
    e = servico.base_da_carga(imp, s)[1]
    info = e.get("linhas_info") or {}
    qt = {}
    for g in e.get("geral") or []:
        qt.setdefault(int(g["ordem_pa"]), g.get("pa_qtde"))
    out = {}
    for o, ident in ids.items():
        i = info.get(str(o)) or {}
        doc = str(i.get("ped_doc_entry") or i.get("ped_lipson") or "").strip()
        ped = ident[1]
        cli = i.get("cliente") or (ped.split(" · ")[0] if " · " in ped else "")
        out[o] = dict(ident=ident, doc=doc, linha=str(i.get("linha_ped") if i.get("linha_ped") is not None else "").strip(),
                      ped_lipson=str(i.get("ped_lipson") or ""), cliente=cli, qtd=qt.get(o), valor=i.get("valor"))
    return out


def _por_chave(m: dict) -> tuple[dict, dict]:
    """(por DocEntry+linha, por PA+pedido — só onde há uma linha)"""
    sap, pp, cont = {}, {}, {}
    for l in m.values():
        if l["doc"]:
            sap[(l["doc"], l["linha"])] = l
        k = (l["ident"][0], l["ident"][1])
        cont[k] = cont.get(k, 0) + 1
        pp[k] = l
    return sap, {k: v for k, v in pp.items() if cont[k] == 1}


def casar(ant: dict, nova: dict) -> tuple[list, list, list]:
    """-> (pares [(linha antiga, linha nova)], saíram [linha antiga], entraram [linha nova])"""
    sap_a, pp_a = _por_chave(ant)
    sap_n, pp_n = _por_chave(nova)
    pares, usados_a, usados_n = [], set(), set()
    for k, la in sap_a.items():
        ln = sap_n.get(k)
        if ln is not None:
            pares.append((la, ln))
            usados_a.add(id(la))
            usados_n.add(id(ln))
    for k, la in pp_a.items():                     # sem a chave do SAP (carteira por planilha): PA + pedido, 1 linha de cada lado
        ln = pp_n.get(k)
        if ln is not None and id(la) not in usados_a and id(ln) not in usados_n:
            pares.append((la, ln))
            usados_a.add(id(la))
            usados_n.add(id(ln))
    sairam = [l for l in ant.values() if id(l) not in usados_a]
    entraram = [l for l in nova.values() if id(l) not in usados_n]
    return pares, sairam, entraram


def reconciliar(s, g, ant, clientes_ids: dict | None = None) -> dict:
    """g = carga SAP nova (global), ant = a carga anterior. Grava os eventos do PV, leva programação e material para a
    identidade nova. Devolve um resumo (para a validação e os testes)."""
    resumo = dict(eventos=0, programacoes=[], material=0, data_mudou=0, qtd_mudou=0, sairam=0, entraram=0)
    if ant is None:
        return resumo
    try:
        m_ant, m_nova = mapa_linhas(s, ant), mapa_linhas(s, g)
    except Exception:                                  # noqa: BLE001 — o histórico não pode derrubar a carga
        log.exception("histórico do PV: não consegui montar as linhas")
        return resumo
    pares, sairam, entraram = casar(m_ant, m_nova)
    nome_id = {n: i for n, i in (clientes_ids or (g.get_entradas().get("clientes_ids") or {})).items()}
    e_nova = g.get_entradas()
    fat = {(str(f.get("ped_lipson") or ""), str(f.get("linha") or "")): f for f in (e_nova.get("faturados_linhas") or [])}
    base = dict(carga_id=g.id, data_base=g.data_base)

    def ev(l, evento, de="", para="", detalhe=""):
        s.add(db.PVEvento(cliente_id=nome_id.get(l["cliente"]), cliente=l["cliente"], pa=l["ident"][0], pedido=l["ident"][1],
                          ped_lipson=l["ped_lipson"], linha=l["linha"], evento=evento, de=str(de)[:60], para=str(para)[:60],
                          detalhe=(detalhe or "")[:1000], **base))
        resumo["eventos"] += 1

    mudou = {}                                          # identidade antiga -> identidade nova
    for la, ln in pares:
        if la["ident"] != ln["ident"]:
            mudou[la["ident"]] = ln
        if la["ident"][2] != ln["ident"][2]:
            ev(ln, "DATA MUDOU", _br(la["ident"][2]), _br(ln["ident"][2]), "data de entrega da linha do pedido de venda mudou no SAP")
            resumo["data_mudou"] += 1
        qa, qn = la.get("qtd"), ln.get("qtd")
        if qa is not None and qn is not None and abs(float(qa) - float(qn)) > 0.001:
            ev(ln, "QUANTIDADE MUDOU", _n(qa), _n(qn), "quantidade da linha do pedido de venda mudou no SAP")
            resumo["qtd_mudou"] += 1
    for la in sairam:
        f = fat.get((la["ped_lipson"], la["linha"]))
        if f:
            notas = ", ".join(str(n.get("numero")) for n in (f.get("notas") or []))
            ev(la, "FATURADO", _br(la["ident"][2]), f"NF {notas}" if notas else "faturado", "a linha saiu da carteira: faturada")
        else:
            ev(la, "SAIU", _br(la["ident"][2]), "", "a linha saiu da carteira (cancelada, fechada ou trocada no SAP)")
        resumo["sairam"] += 1
    for ln in entraram:
        ev(ln, "ENTROU", "", _br(ln["ident"][2]), f"linha nova do pedido de venda (quantidade {_n(ln.get('qtd'))})")
        resumo["entraram"] += 1
    if mudou:
        _levar_programacao(s, g, mudou, nome_id, ev, resumo)
        _levar_material(s, mudou, resumo)
    s.flush()
    return resumo


def _levar_programacao(s, g, mudou: dict, nome_id: dict, ev, resumo):
    cids = sorted({i for i in nome_id.values() if i})
    if not cids:
        return
    progs = list(s.scalars(select(db.Programacao).where(db.Programacao.cliente_id.in_(cids))))
    ocupadas = {(p.cliente_id, p.pa, p.pedido or "", p.entrega_pdv, p.ocorrencia) for p in progs}
    for p in progs:
        k = (p.pa, p.pedido or "", p.entrega_pdv, p.ocorrencia)
        ln = mudou.get(k)
        if ln is None:
            continue
        npa, nped, nent, noc = ln["ident"]
        nk = (p.cliente_id, npa, nped, nent, noc)
        if nk in ocupadas:                              # já existe programação na identidade nova: não junta
            continue
        antiga_ent = p.entrega_pdv
        # o histórico da programação desta linha vai junto (é a mesma linha do PV)
        for h in s.scalars(select(db.ProgramacaoHistorico).where(
                db.ProgramacaoHistorico.cliente_id == p.cliente_id, db.ProgramacaoHistorico.pa == p.pa,
                db.ProgramacaoHistorico.pedido == (p.pedido or ""), db.ProgramacaoHistorico.entrega_pdv == p.entrega_pdv,
                db.ProgramacaoHistorico.ocorrencia == p.ocorrencia)):
            h.pa, h.pedido, h.entrega_pdv, h.ocorrencia = npa, nped, nent, noc
        ocupadas.discard((p.cliente_id, p.pa, p.pedido or "", p.entrega_pdv, p.ocorrencia))
        p.pa, p.pedido, p.entrega_pdv, p.ocorrencia = npa, nped, nent, noc
        ocupadas.add(nk)
        obs = (f"A entrega do pedido de venda mudou no SAP de {_br(antiga_ent)} para {_br(nent)}. A programação foi mantida "
               f"(produção em {_br(p.data_programada)}). Confira se a data de produção ainda atende a entrega nova.")
        s.add(db.ProgramacaoHistorico(cliente_id=p.cliente_id, pa=npa, pedido=nped, entrega_pdv=nent, ocorrencia=noc,
                                      acao="ENTREGA MUDOU", data_anterior=antiga_ent, data_nova=nent,
                                      motivo="Data do PV mudou no SAP", observacao=obs, usuario_id=None))
        ev(ln, "PROGRAMAÇÃO MANTIDA", _br(p.data_programada), _br(p.data_programada),
           f"a programação do PCP ficou na linha (entrega {_br(antiga_ent)} → {_br(nent)})")
        resumo["programacoes"].append(dict(cliente_id=p.cliente_id, pa=npa, pedido=nped, de=str(antiga_ent or ""), para=str(nent or ""),
                                           data_programada=p.data_programada.isoformat()))


def _levar_material(s, mudou: dict, resumo):
    from .material import chave
    est = {e.chave: e for e in s.scalars(select(db.MaterialEstado))}
    for k_ant, e in list(est.items()):
        ln = mudou.get((e.pa, e.pedido or "", e.entrega_pdv, int(e.ocorrencia or 1)))
        if ln is None:
            continue
        npa, nped, nent, noc = ln["ident"]
        k_nova = chave(e.cliente, npa, nped, nent, noc)
        if k_nova in est or k_nova == k_ant:
            continue
        for m in s.scalars(select(db.MaterialEvento).where(db.MaterialEvento.chave == k_ant)):
            m.chave = k_nova                             # a data de entrega de cada evento fica como era no dia
        s.delete(e)
        s.flush()
        n = db.MaterialEstado(chave=k_nova, cliente=e.cliente, pa=npa, pedido=nped, entrega_pdv=nent, ocorrencia=noc,
                              situacao=e.situacao, completo_em=e.completo_em, completo_desde=e.completo_desde, insumos=e.insumos,
                              atualizado=e.atualizado)
        s.add(n)
        est[k_nova] = n
        resumo["material"] += 1
