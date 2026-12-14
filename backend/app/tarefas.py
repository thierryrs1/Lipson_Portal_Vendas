"""MINHAS TAREFAS (revisão geral, Fase 6 — 02/12/2026).

Separa o que é AÇÃO (tem dono e precisa ser feito) do que é só INFORMAÇÃO (fica na Central de Avisos).

* Tarefas automáticas: nascem dos avisos de ação de cada perfil (rotas_alertas.DONO_TIPO / eh_tarefa):
  PCP — programação vencida ou sem material, pedido do planejador para liberar a data do PV, data da OP diferente no Beas;
  Comprador — PC atrasado (cobrar o fornecedor), "pedir até" vencido, compra acima da necessidade, estoque de segurança;
  Planejador — "pedir até" vencido e PC atrasado nos insumos do depósito do cliente, cobrar o envio do cliente
  (industrialização), conferir prioridades renumeradas.
  A chave é a do aviso: muda quando a situação muda (ex.: o PC ganha nova data e atrasa de novo → tarefa nova).
  O estado é do PERFIL (um comprador marca feita → sai para os outros compradores).
* Ações: FEITA (volta sozinha se a situação continuar na próxima carga SAP), ADIAR (até uma data), PASSAR (para uma
  pessoa), REABRIR. Tudo fica no histórico (tarefas_eventos): quem, quando, observação.
* Tarefas manuais = as antigas pendências (tabela pendencias), criadas na tela ou a partir de uma linha do Painel.
* Tarefa que deixa de existir (o PC chegou, a programação foi refeita…) sai sozinha da lista.
"""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, servico
from .auth import clientes_permitidos, get_db, usuario_atual

router = APIRouter()
SEM_TAREFAS = ("CONSULTA", "COMERCIAL")
O_QUE_FAZER = dict(
    PROGRAMACAO="Reprogramar ou confirmar a programação (Programação → Programados).",
    LIBERAR_PV="Tirar a linha da programação (com motivo) para o planejador mudar a data do PV — ou responder por que não dá.",
    OP_BEAS="Aceitar a data do Beas ou regravar a data do portal na OP (Programação → Programados).",
    PC_ATRASADO="Cobrar a nova data do fornecedor e atualizar o pedido de compra.",
    PEDIR_ATE="Fazer o pedido de compra (o prazo para pedir já passou).",
    EXCESSO="Rever os pedidos: reduzir, adiar ou marcar como checado.",
    ESTOQUE_SEGURANCA="Comprar para repor o estoque de segurança.",
    ENTREGA_SAP="Conferir se a data de produção programada ainda atende a entrega nova do pedido (Programação → Programados): manter, reprogramar ou combinar com o planejador.",
    PRIO_RENUM="Conferir a nova ordem das prioridades do cliente (dá para arrastar em Simular → Mudar prioridades).",
)
NOMES_ACAO = dict(CRIADA="criada", FEITA="feita", ADIADA="adiada", PASSADA="passada", VOLTOU="voltou", REABERTA="reaberta", CANCELADA="cancelada")


def _carga_id(s) -> int | None:
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    return s.scalar(select(db.Importacao.id).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None


def _evento(s, chave, titulo, acao, u_id, obs="", para_id=None, ate=None):
    s.add(db.TarefaEvento(chave=chave[:200], titulo=(titulo or "")[:300], acao=acao, usuario_id=u_id, para_id=para_id, ate=ate, observacao=obs or ""))


def _o_que_fazer(a) -> str:
    if a["tipo"] == "PEDIR_ATE" and a["titulo"].startswith("Cobrar envio"):
        return "Cobrar o envio do cliente (e fazer o pedido de envio para o cadastro do cliente, se ainda não existe)."
    if a["tipo"] == "PROGRAMACAO" and "VENCIMENTO DO LOTE" in (a["titulo"] + a["detalhe"]).upper():
        return "Programar antes de o lote vencer (ou trocar o lote)."
    return O_QUE_FAZER.get(a["tipo"], "")


def listar(u, s, av: list | None = None) -> dict:
    """Tarefas do usuário: abertas, adiadas, passadas para outra pessoa, feitas (30 dias). Grava a primeira vez que cada
    tarefa automática apareceu e reabre as que voltaram (carga nova ou fim do adiamento)."""
    from .rotas_alertas import TIPOS, _minhas, eh_tarefa, gerar_avisos
    if u.perfil in SEM_TAREFAS:
        return dict(abertas=[], adiadas=[], passadas=[], feitas=[], hoje=dt.date.today().isoformat())
    if av is None:
        av = gerar_avisos(u, s)
    hoje = dt.date.today()
    agora = dt.datetime.now()
    cid = _carga_id(s)
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    autos = [a for a in av if eh_tarefa(u, a) and a.get("dono") != "MANUAL"]
    chaves = {a["chave"] for a in autos}
    est = {x.chave: x for x in s.scalars(select(db.TarefaEstado).where(db.TarefaEstado.chave.in_(chaves)))} if chaves else {}
    mudou = False
    abertas, adiadas, passadas = [], [], []

    def item(a, e, recebida=False):
        dias = (hoje - e.primeira_vez.date()).days if e.primeira_vez else 0
        return dict(origem="AUTO", chave=a["chave"], tipo=a["tipo"], tipo_nome=("Cobrar envio do cliente" if str(a.get("titulo") or "").startswith("Cobrar envio do cliente")
                                                                  else TIPOS.get(a["tipo"], a["tipo"])), gravidade=a["gravidade"],
                    titulo=a["titulo"], detalhe=a["detalhe"], o_que_fazer=_o_que_fazer(a), tela=a["tela"], cliente=a.get("cliente") or "",
                    perfil=a.get("dono") or "", desde=e.primeira_vez.isoformat(timespec="minutes") if e.primeira_vez else None, dias=dias,
                    prazo=None, status=e.status, adiar_ate=e.adiar_ate.isoformat() if e.adiar_ate else None,
                    responsavel=nomes.get(e.responsavel_id, ""), responsavel_id=e.responsavel_id, observacao=e.observacao or "",
                    recebida=recebida, por=nomes.get(e.atualizado_por, ""))

    for a in autos:
        e = est.get(a["chave"])
        if e is None:
            desde = agora
            if a["tipo"] == "LIBERAR_PV":           # a tarefa nasceu quando o planejador pediu (não quando o PCP abriu a lista)
                pid = str(a["chave"]).split("|")[-1]
                pend = s.get(db.Pendencia, int(pid)) if pid.isdigit() else None
                desde = (pend.criado_em if pend is not None and pend.criado_em else agora)
            e = db.TarefaEstado(chave=a["chave"][:200], tipo=a["tipo"], titulo=a["titulo"][:300], detalhe=a["detalhe"], tela=a["tela"],
                                cliente=(a.get("cliente") or "")[:200], primeira_vez=desde, status="ABERTA")
            s.add(e)
            est[a["chave"]] = e
            mudou = True
        elif e.titulo != a["titulo"][:300] or e.detalhe != a["detalhe"]:
            e.titulo, e.detalhe = a["titulo"][:300], a["detalhe"]
            mudou = True
        if e.status == "FEITA" and cid and e.feita_carga is not None and cid > e.feita_carga:
            e.status, e.feita_carga = "ABERTA", None
            _evento(s, e.chave, e.titulo, "VOLTOU", None, "A situação continua na carga SAP nova.")
            mudou = True
        if e.status == "ADIADA" and e.adiar_ate and e.adiar_ate <= hoje:
            e.status, e.adiar_ate = "ABERTA", None
            _evento(s, e.chave, e.titulo, "VOLTOU", None, "Terminou o adiamento.")
            mudou = True
        if e.status == "FEITA":
            continue
        it = item(a, e)
        if e.status == "ADIADA":
            adiadas.append(it)
        elif e.responsavel_id and e.responsavel_id != u.id and e.atualizado_por == u.id:
            passadas.append(it)                       # eu passei para outra pessoa
        elif e.responsavel_id and e.responsavel_id != u.id:
            # a mesma situação também é tarefa minha (ex.: cobrar o envio aparece para o planejador e para Compras): continua comigo,
            # com o aviso de que outra pessoa já passou adiante
            it["aviso_passada"] = f"{it['por'] or 'Alguém'} passou esta tarefa para {it['responsavel'] or 'outra pessoa'}"
            abertas.append(it)
        else:
            abertas.append(it)
    # tarefas automáticas passadas para mim que o meu perfil não recebe (ex.: o PCP passou para um planejador)
    for e in s.scalars(select(db.TarefaEstado).where(db.TarefaEstado.responsavel_id == u.id, db.TarefaEstado.status != "FEITA")):
        if e.chave in chaves:
            continue
        a = dict(chave=e.chave, tipo=e.tipo, titulo=e.titulo, detalhe=e.detalhe, tela=e.tela, cliente=e.cliente, gravidade="alta",
                 dono="")
        (adiadas if e.status == "ADIADA" else abertas).append(item(a, e, recebida=True))
    # manuais (pendências)
    todos = u.perfil in ("ADMIN", "GESTOR")
    for p in s.scalars(select(db.Pendencia).where(db.Pendencia.status == "ABERTA")):
        if not (todos or _minhas(u, p)):
            continue
        venc = bool(p.prazo and p.prazo < hoje)
        it = dict(origem="MANUAL", chave=f"PEND|{p.id}", id=p.id, tipo="MANUAL", tipo_nome=f"Tarefa manual (criada por {nomes.get(p.criado_por, 'alguém')})", gravidade="alta" if venc else "media",
                  titulo=p.titulo, detalhe=p.descricao or "", o_que_fazer="", tela="", cliente=p.cliente or "", referencia=p.referencia or "",
                  perfil=p.perfil_responsavel or "", desde=p.criado_em.isoformat(timespec="minutes") if p.criado_em else None,
                  dias=(hoje - p.criado_em.date()).days if p.criado_em else 0, prazo=p.prazo.isoformat() if p.prazo else None, vencida=venc,
                  status="ABERTA", adiar_ate=None, responsavel=nomes.get(p.responsavel_id, ""), responsavel_id=p.responsavel_id,
                  observacao="", recebida=bool(p.responsavel_id == u.id and p.criado_por != u.id), por=nomes.get(p.criado_por, ""))
        if (p.referencia or "").startswith("LIBERAR_PV|"):
            # o pedido de liberação já é a tarefa automática do PCP ("Pedido para liberar a data do PV"): sem duplicar;
            # para quem pediu, fica em "Passadas" como "aguardando o PCP"
            if p.criado_por == u.id and u.perfil not in ("PCP", "ADMIN", "GESTOR"):
                it.update(tipo_nome="Aguardando o PCP liberar", referencia="", somente_leitura=True)
                passadas.append(it)
            continue
        if p.responsavel_id and p.responsavel_id != u.id and p.criado_por == u.id and not todos:
            passadas.append(it)
        else:
            abertas.append(it)
    # feitas nos últimos 30 dias (por mim, ou de tarefas que eram minhas)
    desde = agora - dt.timedelta(days=30)
    q = select(db.TarefaEvento).where(db.TarefaEvento.quando >= desde, db.TarefaEvento.acao.in_(("FEITA", "CANCELADA"))).order_by(db.TarefaEvento.id.desc())
    feitas = [dict(chave=x.chave, titulo=x.titulo, acao=NOMES_ACAO.get(x.acao, x.acao), usuario=nomes.get(x.usuario_id, ""), observacao=x.observacao or "",
                   quando=x.quando.isoformat(timespec="minutes") if x.quando else None)
              for x in s.scalars(q.limit(300)) if todos or x.usuario_id == u.id or x.chave in est]
    if mudou:
        s.commit()
    ordem = dict(alta=0, media=1)
    abertas.sort(key=lambda x: (ordem.get(x["gravidade"], 2), x.get("prazo") or "9999", -(x["dias"] or 0)))
    # tarefa que já tinha sido marcada como feita e VOLTOU (a situação continua na carga nova): avisa na própria tarefa
    ch_ab = [x["chave"] for x in abertas if x.get("origem") == "AUTO"]
    if ch_ab:
        ult = {}
        for ev in s.scalars(select(db.TarefaEvento).where(db.TarefaEvento.chave.in_(ch_ab)).order_by(db.TarefaEvento.id)):
            ult[ev.chave] = ev
        feita_antes = {}
        for ev in s.scalars(select(db.TarefaEvento).where(db.TarefaEvento.chave.in_(ch_ab), db.TarefaEvento.acao == "FEITA").order_by(db.TarefaEvento.id)):
            feita_antes[ev.chave] = ev
        for x in abertas:
            ev, fe = ult.get(x["chave"]), feita_antes.get(x["chave"])
            if ev is not None and ev.acao == "VOLTOU" and fe is not None:
                x["voltou"] = (f"marcada como feita por {nomes.get(fe.usuario_id, '?')} em {fe.quando:%d/%m/%Y}, mas a situação continua na carga SAP nova"
                               + (f" (obs.: {fe.observacao})" if fe.observacao else ""))
    return dict(abertas=abertas, adiadas=adiadas, passadas=passadas, feitas=feitas, hoje=hoje.isoformat())


def contagem(u, s, av=None) -> dict:
    r = listar(u, s, av)
    return dict(abertas=len(r["abertas"]), altas=sum(1 for x in r["abertas"] if x["gravidade"] == "alta"))


@router.get("/api/tarefas")
def tarefas(u=Depends(usuario_atual), s=Depends(get_db)):
    from .rotas_alertas import NOMES_PERFIL
    r = listar(u, s)
    r["usuarios"] = [dict(id=x.id, nome=x.nome, perfil=x.perfil, clientes=_clientes_de(x, s)) for x in s.scalars(select(db.Usuario).where(db.Usuario.ativo.is_(True)))
                     if x.perfil not in SEM_TAREFAS]
    r["perfis"] = NOMES_PERFIL
    r["clientes"] = sorted({c.nome for c in clientes_permitidos(u, s)} - {servico.CARGA_GLOBAL})
    r["pode"] = u.perfil not in SEM_TAREFAS
    r["equipe"] = u.perfil in ("ADMIN", "GESTOR")
    r["eu"] = u.id
    return r


@router.get("/api/tarefas/historico")
def historico(chave: str, u=Depends(usuario_atual), s=Depends(get_db)):
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    ev = s.scalars(select(db.TarefaEvento).where(db.TarefaEvento.chave == chave).order_by(db.TarefaEvento.id)).all()
    e = s.get(db.TarefaEstado, chave)
    out = []
    if e is not None and e.primeira_vez:
        out.append(dict(acao="apareceu", usuario="portal (carga SAP)", quando=e.primeira_vez.isoformat(timespec="minutes"), observacao="", para="", ate=None))
    if chave.startswith("PEND|"):
        p = s.get(db.Pendencia, int(chave.split("|")[1]))
        if p is not None:
            out.append(dict(acao="criada", usuario=nomes.get(p.criado_por, ""), quando=p.criado_em.isoformat(timespec="minutes") if p.criado_em else None,
                            observacao=p.descricao or "", para=nomes.get(p.responsavel_id, ""), ate=p.prazo.isoformat() if p.prazo else None))
    out += [dict(acao=NOMES_ACAO.get(x.acao, x.acao.lower()), usuario=nomes.get(x.usuario_id, "portal"), quando=x.quando.isoformat(timespec="minutes") if x.quando else None,
                 observacao=x.observacao or "", para=nomes.get(x.para_id, ""), ate=x.ate.isoformat() if x.ate else None) for x in ev]
    return dict(eventos=out)


def _clientes_de(x, s):
    """Nomes dos clientes que a pessoa atende (None = vê todos)."""
    from .auth import VEEM_TODOS
    if x.perfil in VEEM_TODOS or x.acesso_geral:
        return None
    return sorted(c.nome for c in x.clientes)


@router.post("/api/tarefas/acao")
def acao(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{chave, acao: FEITA|ADIAR|PASSAR|REABRIR, observacao, ate (ADIAR), para_id (PASSAR)}"""
    if u.perfil in SEM_TAREFAS:
        raise HTTPException(403, "Seu perfil é só de consulta: não tem tarefas.")
    chave, ac, obs = d.get("chave") or "", (d.get("acao") or "").upper(), (d.get("observacao") or "").strip()
    hoje = dt.date.today()
    ate = None
    if ac == "ADIAR":
        try:
            ate = dt.date.fromisoformat(d.get("ate") or "")
        except ValueError:
            raise HTTPException(400, "Informe até quando adiar.")
        if ate <= hoje:
            raise HTTPException(400, "Adiar é para uma data depois de hoje.")
    para = None
    if ac == "PASSAR":
        para = s.get(db.Usuario, int(d.get("para_id") or 0))
        if para is None or not para.ativo or para.perfil in SEM_TAREFAS:
            raise HTTPException(400, "Escolha para quem passar a tarefa.")
    if ac == "PASSAR":                                  # só para quem atende o cliente da tarefa (ou vê todos)
        alvo = s.get(db.Pendencia, int(chave.split("|")[1])) if chave.startswith("PEND|") and chave.split("|")[1].isdigit() else s.get(db.TarefaEstado, chave)
        clis = {c.strip() for c in ((getattr(alvo, "cliente", "") or "").replace(";", ",").split(",")) if c.strip()}
        meus = _clientes_de(para, s)
        if clis and meus is not None and not (clis & set(meus)):
            raise HTTPException(400, f"{para.nome} não atende {', '.join(sorted(clis))}. Passe para quem atende o cliente, o PCP ou o Gestor.")
    if ac not in ("FEITA", "ADIAR", "PASSAR", "REABRIR"):
        raise HTTPException(400, "Ação inválida.")
    if not chave.startswith("PEND|") and u.perfil not in ("ADMIN", "GESTOR"):
        # só mexe na tarefa automática quem a tem na própria lista (cliente que atende + perfil responsável, ou recebida)
        r = listar(u, s)
        if chave not in {x["chave"] for k in ("abertas", "adiadas", "passadas", "feitas") for x in r[k]}:
            raise HTTPException(403, "Esta tarefa não está na sua lista.")
    if chave.startswith("PEND|"):                       # tarefa manual (pendência)
        from .rotas_alertas import _minhas
        p = s.get(db.Pendencia, int(chave.split("|")[1]))
        if p is None:
            raise HTTPException(404, "Tarefa não encontrada.")
        if not (_minhas(u, p) or u.perfil in ("ADMIN", "GESTOR")):
            raise HTTPException(403, "Só o responsável, quem criou, o Gestor ou o Administrador mexem nesta tarefa.")
        if ac == "FEITA":
            if not obs:
                raise HTTPException(400, "Escreva o que foi feito.")
            p.status, p.solucao, p.concluido_em = "CONCLUÍDA", obs, dt.datetime.now()
        elif ac == "ADIAR":
            p.prazo = ate
        elif ac == "PASSAR":
            p.responsavel_id = para.id
        else:
            p.status, p.concluido_em = "ABERTA", None
        _evento(s, chave, p.titulo, {"ADIAR": "ADIADA", "PASSAR": "PASSADA", "REABRIR": "REABERTA"}.get(ac, ac), u.id, obs, para.id if para else None, ate)
        s.commit()
        return dict(ok=True)
    e = s.get(db.TarefaEstado, chave)
    if e is None:
        raise HTTPException(404, "Tarefa não encontrada (a situação pode ter mudado — atualize a tela).")
    if ac == "FEITA":
        e.status, e.feita_carga, e.adiar_ate = "FEITA", _carga_id(s), None
    elif ac == "ADIAR":
        e.status, e.adiar_ate = "ADIADA", ate
    elif ac == "PASSAR":
        e.status, e.responsavel_id, e.adiar_ate = "ABERTA", para.id, None
    else:
        e.status, e.adiar_ate, e.feita_carga = "ABERTA", None, None
    e.observacao = obs or e.observacao
    e.atualizado_por, e.atualizado_em = u.id, dt.datetime.now()
    _evento(s, chave, e.titulo, {"ADIAR": "ADIADA", "PASSAR": "PASSADA", "REABRIR": "REABERTA"}.get(ac, ac), u.id, obs, para.id if para else None, ate)
    s.add(db.Auditoria(usuario_id=u.id, acao=f"tarefa {ac.lower()}", detalhe=f"{e.titulo[:150]}"))
    s.commit()
    return dict(ok=True)
