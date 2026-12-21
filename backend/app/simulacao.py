"""MODO SIMULAÇÃO.

O planejador entra no modo simulação e mexe à vontade (prioridade, data manual, situação, LT de produção,
antecipar/alterar/cancelar/incluir pedido de compra, lead time e ignorar de insumo, "aplicar" sugestões).
Cada mudança vira uma operação num rascunho (tabela simulacoes, por usuário + cliente). Todas as telas
mostram a carteira RECALCULADA com o rascunho por cima do que está gravado. Nada muda para os outros
usuários até ele clicar em "Gravar tudo". "Descartar" apaga o rascunho; dá para desfazer uma mudança só.
"""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select

from . import db, gravacao as gv, servico
from .auth import checa_cliente, get_db, usuario_atual

router = APIRouter()


# ------------------------------------------------------------------ rascunho
def _sim(u, cid, s):
    return s.scalar(select(db.Simulacao).filter_by(usuario_id=u.id, cliente_id=cid))


def ops_de(u, cid: int, s):
    """Lista de operações da simulação ativa do usuário neste cliente, ou None se não está simulando."""
    sm = _sim(u, cid, s)
    return json.loads(sm.ops or "[]") if sm else None


def _br(iso):
    return dt.date.fromisoformat(iso).strftime("%d/%m/%Y") if iso else ""


def _num(v):
    if v is None:
        return ""
    return f"{v:,.0f}".replace(",", ".") if float(v).is_integer() else f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _descreve(op: dict, antes: dict | None = None) -> str:
    t = op["tipo"]
    if t == "decisao":
        from . import impactos
        ch, c = op["chave"], op["campos"]
        quem = f"{ch['pa']} (pedido {ch['pedido'] or '—'}, entrega {_br(ch['entrega_pdv']) or 'sem data'})"
        partes = impactos.de_para(c, impactos.linha_antes(antes, ch))
        if "situacao" in c:
            partes.append(f"situação {c['situacao']}")
        if "lt_producao" in c:
            partes.append(f"prazo de produção {c['lt_producao']} dias" if c["lt_producao"] is not None else "prazo de produção padrão")
        if "observacao" in c:
            partes.append("observação alterada")
        return f"{quem}: " + "; ".join(partes or ["sem mudança"])
    if t == "ajuste_pc":
        n = op["dados"]
        if not n["numero"]:
            return f"Novo pedido manual de {n['codigo']}: {_num(n['quantidade'])} chegando em {_br(n['data'])}"
        partes = []
        if n["data"]:
            partes.append(f"chega em {_br(n['data'])}")
        if n["quantidade"] is not None:
            partes.append("cancelado (quantidade 0)" if n["quantidade"] == 0 else f"quantidade {_num(n['quantidade'])}")
        return f"PC {n['numero']} de {n['codigo']}: " + " e ".join(partes)
    if t == "ajuste_pc_excluir":
        return f"Desfazer ajuste do pedido de compra ({op.get('rotulo', '')})"
    if t == "insumo":
        n = op["dados"]
        partes = []
        if "lead_time" in n:
            partes.append(f"lead time {_num(n['lead_time'])} dias" if n["lead_time"] is not None else "lead time da planilha")
        if "ignorar" in n:
            partes.append("ignorar (não controlar)" if n["ignorar"] else ("controlar" if n["ignorar"] is False else "ignorar conforme a planilha"))
        if "codigo_cliente" in n:
            partes.append(f"código no cliente {n['codigo_cliente']}" if n["codigo_cliente"] else
                          ("sem código no cliente" if n["codigo_cliente"] == "" else "código no cliente conforme a planilha"))
        return f"Insumo {n['codigo']}: " + "; ".join(partes or ["observação"])
    return t


def registrar(s, u, cid: int, op: dict):
    """Acrescenta uma operação ao rascunho do usuário (já validada/normalizada)."""
    sm = _sim(u, cid, s)
    ops = json.loads(sm.ops or "[]")
    if op["tipo"] == "ajuste_pc":
        op["sim_id"] = -(len(ops) + 1) - 1000 * (sm.id or 0)
    op["descricao"] = _descreve(op)
    op["quando"] = dt.datetime.now().isoformat(timespec="seconds")
    ops.append(op)
    sm.ops = json.dumps(ops, ensure_ascii=False)
    s.commit()
    servico.invalidar(cid, so_simulacao=True)
    return op


# ------------------------------------------------------------------ aplicação do rascunho (usada pelo servico)
def sobrepor_decisoes(decs: list[dict], ops) -> list[dict]:
    """decs: decisões gravadas como dicts (pa, pedido, entrega_pdv(date|None), ocorrencia, campos...)."""
    if not ops:
        return decs
    por = {(d["pa"], d["pedido"], d["entrega_pdv"], d["ocorrencia"]): d for d in decs}
    for op in ops:
        if op["tipo"] != "decisao":
            continue
        ch = op["chave"]
        k = (ch["pa"], ch["pedido"], gv.d_(ch["entrega_pdv"]), ch["ocorrencia"])
        d = por.get(k)
        if d is None:
            d = dict(id=None, pa=k[0], pedido=k[1], entrega_pdv=k[2], ocorrencia=k[3], data_manual=None, prioridade=None, prioridade_geral=None,
                     situacao="A PRODUZIR", lt_producao=None, observacao="")
            por[k] = d
        for c, v in op["campos"].items():
            d[c] = gv.d_(v) if c == "data_manual" else v
    return list(por.values())


def sobrepor_ajustes_pc(lista: list[dict], ops) -> list[dict]:
    """lista: ajustes gravados como dicts (id, codigo, numero, quantidade, data(ISO), observacao)."""
    if not ops:
        return lista
    lista = [dict(a) for a in lista]
    for op in ops:
        if op["tipo"] == "ajuste_pc":
            n = op["dados"]
            alvo = None
            if n.get("id") is not None:
                alvo = next((a for a in lista if a["id"] == int(n["id"])), None)
            if alvo is None and n["numero"]:
                alvo = next((a for a in lista if a["codigo"] == n["codigo"] and a["numero"] == n["numero"]), None)
            campos = {k: n[k] for k in ("codigo", "numero", "quantidade", "data", "observacao")}
            if alvo:
                alvo.update(campos)
            else:
                lista.append(dict(id=op["sim_id"], **campos))
        elif op["tipo"] == "ajuste_pc_excluir":
            lista = [a for a in lista if a["id"] != op["id"]]
    return lista


def sobrepor_insumos(aj: dict, ops) -> dict:
    """aj: {codigo: {lead_time, ignorar, observacao}} gravados."""
    if not ops:
        return aj
    aj = {k: dict(v) for k, v in aj.items()}
    for op in ops:
        if op["tipo"] == "insumo":
            n = op["dados"]
            a = aj.setdefault(n["codigo"], dict(lead_time=None, ignorar=None, codigo_cliente=None, observacao=""))
            for k in ("lead_time", "ignorar", "codigo_cliente", "observacao"):
                if k in n:
                    a[k] = n[k]
    return aj


# ------------------------------------------------------------------ rotas
def _resumo(u, cid, s, detalhado: bool = False):
    sm = _sim(u, cid, s)
    if not sm:
        return dict(ativa=False)
    ops = json.loads(sm.ops or "[]")
    out = dict(ativa=True, iniciada_em=sm.iniciada_em.isoformat(timespec="minutes"),
               mudancas=[dict(indice=i, tipo=o["tipo"], descricao=o["descricao"], quando=o.get("quando")) for i, o in enumerate(ops)])
    # Ativação do modo simulação (ou rascunho ainda sem mudanças): retorna na hora (~10 ms) sem recalcular 2x a carga global nem comparar todos os PAs!
    if not ops or not detalhado:
        if not ops:
            out.update(pas_melhoram=0, pas_pioram=0, alvos_sem_efeito=0, outros_clientes=[], dias_ganhos=0, dias_perdidos=0)
        return out
    imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc()).limit(1))
    if imp is None:
        return out
    real = servico.resultado(imp, s)
    sim = servico.resultado(imp, s, ops)
    # COMPARAÇÃO ÚNICA (a mesma do Histórico de impactos, da programação do PCP e dos pedidos de compra), na carteira
    # INTEIRA: uma mudança na MP da Lipson pode piorar o pedido de outro cliente.
    from . import impactos
    antes, depois = servico.calculo_global(imp, s), servico.calculo_global(imp, s, ops)
    alvos = {(o["chave"]["pa"], o["chave"]["pedido"] or "", o["chave"]["entrega_pdv"], o["chave"]["ocorrencia"]) for o in ops if o["tipo"] == "decisao"}
    cmp_ = impactos.comparar(antes, depois, alvos)

    def dias(x):
        a, d = impactos._dd(x["antes"]["previsao"]), impactos._dd(x["depois"]["previsao"])
        return (dt.date.fromisoformat(a) - dt.date.fromisoformat(d)).days if a and d else 0
    todos_ = cmp_["pioraram"] + cmp_["melhoraram"] + cmp_["alvos"]
    out.update(kpis_real=real["kpis"], kpis_sim=sim["kpis"], impacto=cmp_,
               pas_melhoram=len(cmp_["melhoraram"]), pas_pioram=len(cmp_["pioraram"]),
               alvos_sem_efeito=sum(1 for x in cmp_["alvos"] if x.get("efeito") == "SEM MUDANÇA"),
               outros_clientes=sorted({x["cliente"] for x in cmp_["pioraram"] + cmp_["melhoraram"] if x["cliente"]} - {getattr(s.get(db.Cliente, cid), "nome", "")}),
               dias_ganhos=sum(max(0, dias(x)) for x in todos_), dias_perdidos=sum(max(0, -dias(x)) for x in todos_))
    return out


@router.get("/api/clientes/{cid}/simulacao")
def simulacao(cid: int, detalhado: bool = False, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    return _resumo(u, cid, s, detalhado=detalhado)


@router.post("/api/clientes/{cid}/simulacao")
def iniciar(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    if not _sim(u, cid, s):
        s.add(db.Simulacao(usuario_id=u.id, cliente_id=cid, ops="[]"))
        gv.audit(s, u, "simulacao_inicio", cid)
        s.commit()
    return _resumo(u, cid, s)


@router.delete("/api/clientes/{cid}/simulacao")
def descartar(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    sm = _sim(u, cid, s)
    if sm:
        gv.audit(s, u, "simulacao_descartada", cid, mudancas=len(json.loads(sm.ops or "[]")))
        s.delete(sm)
        s.commit()
        servico.invalidar(cid, so_simulacao=True)
    return dict(ativa=False)


@router.delete("/api/clientes/{cid}/simulacao/mudancas/{indice}")
def desfazer(cid: int, indice: int, u=Depends(usuario_atual), s=Depends(get_db)):
    checa_cliente(u, cid, s)
    sm = _sim(u, cid, s)
    if not sm:
        raise HTTPException(400, "Você não está no modo simulação.")
    ops = json.loads(sm.ops or "[]")
    if not 0 <= indice < len(ops):
        raise HTTPException(404, "Mudança não encontrada.")
    ops.pop(indice)
    sm.ops = json.dumps(ops, ensure_ascii=False)
    s.commit()
    servico.invalidar(cid, so_simulacao=True)
    return _resumo(u, cid, s)


@router.post("/api/clientes/{cid}/simulacao/gravar")
def gravar(cid: int, d: dict | None = Body(None), u=Depends(usuario_atual), s=Depends(get_db)):
    """Grava de verdade todas as mudanças do rascunho, na ordem em que foram feitas, e sai do modo simulação.
    {motivo, observacao_motivo} — obrigatório quando a simulação piora alguma linha (regra do histórico)."""
    d = d or {}
    checa_cliente(u, cid, s, editar=True)
    sm = _sim(u, cid, s)
    if not sm:
        raise HTTPException(400, "Você não está no modo simulação.")
    ops = json.loads(sm.ops or "[]")
    from . import impactos
    imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc()).limit(1))
    antes = servico.calculo_global(imp, s) if imp else None
    motivo = (d.get("motivo") or "").strip()[:80]
    # as linhas mudadas na simulação são o "alvo": o porquê de quem piorou aponta para elas ("o PA X passou na frente")
    alvos = {(o["chave"]["pa"], o["chave"].get("pedido") or "", o["chave"].get("entrega_pdv"), int(o["chave"].get("ocorrencia") or 1))
             for o in ops if o.get("tipo") == "decisao" and isinstance(o.get("chave"), dict)}
    cmp_ = None
    if antes is not None and ops:
        cmp_ = impactos.comparar(antes, servico.calculo_global(imp, s, ops), alvos)
        if cmp_["pioraram"] and not motivo:
            return JSONResponse(status_code=409, content=dict(
                erro=f"A simulação piora {len(cmp_['pioraram'])} linha(s). Informe o motivo para gravar (fica no Histórico de mudanças).",
                precisa_motivo=True, motivos=list(impactos.MOTIVOS_PRIORIZACAO), n_pioraram=len(cmp_["pioraram"]),
                perdem_material=impactos.perdem_material(cmp_)))
        if motivo == "Outro" and not (d.get("observacao_motivo") or "").strip():
            raise HTTPException(400, "Motivo 'Outro': escreva o detalhe.")
    from .main import _bloqueia_pc_lipson     # mesmas regras do caminho normal (nada passa pelo modo teste)
    for op in ops:
        if op["tipo"] == "decisao":
            gv.checa_linha_do_cliente(s, cid, op["chave"])
            gv.checa_prioridade(s, u, cid, op)
        elif op["tipo"] == "ajuste_pc":
            _bloqueia_pc_lipson(u, imp, op["dados"].get("codigo"), s, cid)
        elif op["tipo"] == "ajuste_pc_excluir" and op["id"] > 0:
            a = next((x for x in servico.ajustes_pc(cid, s) if x["id"] == op["id"]), None)
            if a:
                _bloqueia_pc_lipson(u, imp, a["codigo"], s, cid)
    ids: dict[int, int] = {}
    for op in ops:
        t = op["tipo"]
        if t == "decisao":
            gv.grava_decisao(s, u, cid, op)
        elif t == "ajuste_pc":
            n = dict(op["dados"])
            if n.get("id") is not None and int(n["id"]) < 0:
                n["id"] = ids.get(int(n["id"]))
            ids[op["sim_id"]] = gv.grava_ajuste_pc(s, u, cid, n)
        elif t == "ajuste_pc_excluir":
            aid = ids.get(op["id"]) if op["id"] < 0 else op["id"]
            if aid:
                gv.exclui_ajuste_pc(s, u, cid, aid)
        elif t == "insumo":
            gv.grava_insumo(s, u, cid, op["dados"])
        s.flush()
    gv.audit(s, u, "simulacao_gravada", cid, mudancas=len(ops))
    s.delete(sm)
    s.commit()
    servico.invalidar(cid)
    if antes is not None and ops:
        cl = s.get(db.Cliente, cid)
        # o impacto é o que foi mostrado antes de gravar (estado gravado × estado com as mudanças da simulação)
        impactos.registrar(s, u, "SIMULAÇÃO", cmp_ if cmp_ is not None else impactos.comparar(antes, servico.calculo_global(imp, s), alvos),
                           cliente_id=cid, cliente=cl.nome if cl else "",
                           descricao=f"Simulação gravada com {len(ops)} mudança(s): " + " | ".join(_descreve(o, antes) for o in ops)[:1500],
                           motivo=motivo, observacao=(d.get("observacao_motivo") or "").strip())
        s.commit()
    return dict(ativa=False, gravadas=len(ops))
