"""Gravação das mudanças do planejador no banco (decisões de PA, ajustes de pedido de compra, ajustes de insumo).

Usado pelas rotas normais e pelo "Gravar" do modo simulação (que reaplica o rascunho aqui)."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import HTTPException
from sqlalchemy import select

from . import db

CAMPOS_DEC = ("data_manual", "prioridade", "prioridade_geral", "situacao", "lt_producao", "observacao")
PRIORIDADE_GERAL = ("PCP", "GESTOR", "ADMIN")      # R1: só eles passam um PA na frente de OUTRO cliente (motivo obrigatório)
SITUACOES = ("A PRODUZIR", "PRODUZINDO", "PRODUZIDO", "REPROVADO", "GL FABRICADO")


def audit(s, u, acao, cliente_id=None, **det):
    s.add(db.Auditoria(usuario_id=u.id, cliente_id=cliente_id, acao=acao,
                       detalhe=json.dumps(det, ensure_ascii=False, default=str)))


def d_(v):
    if v in (None, ""):
        return None
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        raise HTTPException(400, f"Data inválida: {str(v)[:20]} (use dd/mm/aaaa).") from None


def num(v, nome: str, minimo: float, maximo: float, inteiro: bool = False, vazio_ok: bool = True):
    """Número digitado pelo usuário: aceita vírgula, recusa texto, infinito, NaN e valor fora da faixa (400, nunca erro 500)."""
    import math
    if v in (None, ""):
        if vazio_ok:
            return None
        raise HTTPException(400, f"Informe {nome}.")
    try:
        x = float(str(v).replace(",", ".")) if not isinstance(v, (int, float)) else float(v)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{nome[:1].upper() + nome[1:]}: valor inválido.") from None
    if not math.isfinite(x) or x < minimo or x > maximo or (inteiro and not x.is_integer()):
        faixa = f"entre {minimo:g} e {maximo:,.0f}".replace(",", ".")
        raise HTTPException(400, f"{nome[:1].upper() + nome[1:]}: use um número {'inteiro ' if inteiro else ''}{faixa}.")
    return int(x) if inteiro else x


def data_ok(v, nome: str = "a data", atras: int = 400, frente: int = 1100):
    """Data digitada: formato válido e dentro de uma janela razoável (por padrão ~1 ano para trás e 3 anos para frente)."""
    d = d_(v)
    if d is None:
        return None
    hoje = dt.date.today()
    if not (hoje - dt.timedelta(days=atras) <= d <= hoje + dt.timedelta(days=frente)):
        raise HTTPException(400, f"{nome[:1].upper() + nome[1:]} fora do período aceito ({(hoje - dt.timedelta(days=atras)):%d/%m/%Y} a "
                                 f"{(hoje + dt.timedelta(days=frente)):%d/%m/%Y}).")
    return d


# ------------------------------------------------------------------ normalização (valida antes de gravar ou simular)
def norm_decisao(dados: dict) -> dict:
    """Valida e normaliza: devolve {chave: {...}, campos: {...}} com datas em ISO."""
    if not dados.get("pa"):
        raise HTTPException(400, "PA não informado.")
    if len(str(dados["pa"])) > 60 or len(str(dados.get("pedido") or "")) > 200:
        raise HTTPException(400, "Linha inválida.")
    chave = dict(pa=str(dados["pa"]), pedido=str(dados.get("pedido") or ""),
                 entrega_pdv=(d_(dados.get("entrega_pdv")).isoformat() if dados.get("entrega_pdv") else None),
                 ocorrencia=int(dados.get("ocorrencia") or 1))
    campos = {}
    for k in CAMPOS_DEC:
        if k not in dados:
            continue
        v = dados[k]
        if k == "data_manual":
            v = data_ok(v, "a data manual").isoformat() if v not in (None, "") else None
        elif k in ("prioridade", "prioridade_geral"):
            if v not in (None, ""):
                try:
                    f_ = float(str(v).replace(",", "."))
                except (TypeError, ValueError):
                    f_ = -1
                if not (1 <= f_ <= 9999) or not f_.is_integer():
                    raise HTTPException(400, "A prioridade é um número inteiro a partir de 1 (1, 2, 3…).")
            v = None if v in (None, "") else num(v, "a prioridade", 1, 9999, inteiro=True) * 1.0
        elif k == "lt_producao":
            v = num(v, "o prazo de produção (dias)", 0, 365, inteiro=True)
        elif k == "observacao":
            v = str(v or "")[:2000]
        elif k == "situacao":
            v = v or "A PRODUZIR"
            if v not in SITUACOES:
                raise HTTPException(400, "Situação inválida.")
        else:
            v = v or ""
        campos[k] = v
    return dict(chave=chave, campos=campos)


def norm_ajuste_pc(dados: dict) -> dict:
    cod = str(dados.get("codigo", "")).strip()
    if not cod or len(cod) > 80:
        raise HTTPException(400, "Informe o código do insumo.")
    numero = str(dados.get("numero") or "").strip()[:40]
    qtd = num(dados.get("quantidade"), "a quantidade", 0, 1e9)
    data = data_ok(dados.get("data"), "a data de entrega do pedido de compra", atras=60)
    if not numero and (qtd in (None, 0) or data is None):
        raise HTTPException(400, "Para incluir um pedido novo, informe quantidade e data.")
    if numero and qtd is None and data is None:
        raise HTTPException(400, "Informe a nova data e/ou a nova quantidade (0 = cancelar).")
    return dict(id=dados.get("id"), codigo=cod, numero=numero, quantidade=qtd, data=data.isoformat() if data else None,
                observacao=str(dados.get("observacao") or "")[:500])


def norm_insumo(dados: dict) -> dict:
    cod = str(dados.get("codigo", "")).strip()
    if not cod or len(cod) > 80:
        raise HTTPException(400, "Informe o código.")
    out = dict(codigo=cod)
    if "lead_time" in dados:
        v = dados["lead_time"]
        if v in (None, ""):
            out["lead_time"] = None
        else:
            out["lead_time"] = num(v, "o lead time (dias)", 0, 720)
    if "ignorar" in dados:
        out["ignorar"] = None if dados["ignorar"] is None else bool(dados["ignorar"])
    if "codigo_cliente" in dados:
        v = dados["codigo_cliente"]
        out["codigo_cliente"] = None if v is None else str(v).strip()[:60]
    if "observacao" in dados:
        out["observacao"] = str(dados["observacao"] or "")[:500]
    return out


# ------------------------------------------------------------------ gravação (sem commit — quem chama faz o commit)
ALTERA_DATA_PV = ("PLANEJADOR", "ADMIN")      # 02/12/2026: só o Planejador (e o Administrador) mudam a data do pedido de venda


def programacao_da_linha(s, cid: int, pa: str, pedido: str, entrega_pdv, ocorrencia: int):
    """Programação do PCP da linha (ou None). entrega_pdv: date, ISO ou None."""
    ent = d_(entrega_pdv) if isinstance(entrega_pdv, str) else entrega_pdv
    return s.scalar(select(db.Programacao).where(db.Programacao.cliente_id == cid, db.Programacao.pa == pa,
                                                 db.Programacao.pedido == (pedido or ""), db.Programacao.entrega_pdv == ent,
                                                 db.Programacao.ocorrencia == int(ocorrencia or 1)))


def msg_pv_travado(p) -> str:
    return (f"Esta linha está programada pelo PCP (PA finalizado em {p.data_programada:%d/%m/%Y}): a data do pedido de venda fica travada. "
            "Para mudar, o PCP precisa tirar a linha da programação — use o botão \"Pedir ao PCP para liberar\" no detalhe do pedido.")


def checa_data_pv(s, u, cid: int, n: dict):
    """Regras da data do pedido de venda no portal (campo "Data manual" = data do PV usada no cálculo):
    só Planejador/Administrador alteram, e linha programada pelo PCP fica travada (para todos, inclusive o admin)."""
    if "data_manual" not in n["campos"]:
        return
    ch = n["chave"]
    d = s.scalar(select(db.DecisaoPA).filter_by(cliente_id=cid, pa=ch["pa"], pedido=ch["pedido"], entrega_pdv=d_(ch["entrega_pdv"]),
                                                ocorrencia=ch["ocorrencia"]))
    atual = d.data_manual.isoformat() if d is not None and d.data_manual else None
    if (n["campos"]["data_manual"] or None) == atual:
        return                                       # não mudou a data (veio junto com outro campo)
    if u.perfil not in ALTERA_DATA_PV:
        raise HTTPException(403, "Só o Planejador (ou o Administrador) altera a data do pedido de venda. "
                                 "O PCP mexe na programação (data da OP), não no pedido.")
    p = programacao_da_linha(s, cid, ch["pa"], ch["pedido"], ch["entrega_pdv"], ch["ocorrencia"])
    if p is not None:
        raise HTTPException(409, msg_pv_travado(p))


ALTERA_PRIORIDADE = ("PLANEJADOR", "ADMIN")    # prioridade DO CLIENTE (só reordena dentro do cliente)


def _mudou(s, cid, n, campo) -> bool:
    ch = n["chave"]
    d = s.scalar(select(db.DecisaoPA).filter_by(cliente_id=cid, pa=ch["pa"], pedido=ch["pedido"], entrega_pdv=d_(ch["entrega_pdv"]),
                                                ocorrencia=ch["ocorrencia"]))
    atual = getattr(d, campo, None) if d is not None else None
    return campo in n["campos"] and (n["campos"][campo] if n["campos"][campo] is not None else None) != atual


def checa_prioridade(s, u, cid: int, n: dict):
    """R1/R2: a prioridade do cliente é do Planejador (e do Admin); a prioridade GERAL — a única que passa na frente de outro
    cliente na matéria-prima da Lipson — é do PCP, do Gestor e do Admin (com motivo obrigatório)."""
    if _mudou(s, cid, n, "prioridade") and u.perfil not in ALTERA_PRIORIDADE:
        raise HTTPException(403, "A prioridade do cliente é do Planejador. O PCP e o Gestor usam a prioridade GERAL (passa na frente de outros clientes, com motivo).")
    if _mudou(s, cid, n, "prioridade_geral") and u.perfil not in PRIORIDADE_GERAL:
        raise HTTPException(403, "Só o PCP, o Gestor ou o Administrador dão prioridade GERAL (passar na frente de outro cliente).")


def prioridades_do_cliente(s, cid: int, ops=None) -> dict:
    """chave (pa, pedido, entrega ISO|None, ocorrência) -> prioridade, já com o rascunho da simulação por cima."""
    out = {}
    for d in s.scalars(select(db.DecisaoPA).where(db.DecisaoPA.cliente_id == cid, db.DecisaoPA.prioridade.is_not(None))):
        out[(d.pa, d.pedido or "", d.entrega_pdv.isoformat() if d.entrega_pdv else None, d.ocorrencia)] = d.prioridade
    for op in ops or []:
        if op.get("tipo") == "decisao" and "prioridade" in op["campos"]:
            ch = op["chave"]
            k = (ch["pa"], ch["pedido"] or "", ch["entrega_pdv"], ch["ocorrencia"])
            if op["campos"]["prioridade"] is None:
                out.pop(k, None)
            else:
                out[k] = op["campos"]["prioridade"]
    return out


def renumeracao(s, cid: int, n: dict, ops=None) -> list[dict]:
    """R2 — número ÚNICO por cliente: se o número digitado já existe em outro PA do cliente, os PAs com esse número ou maior
    descem uma posição (+1). Devolve as decisões a gravar junto (formato de norm_decisao, com 'de' para mostrar)."""
    novo = n["campos"].get("prioridade") if "prioridade" in n["campos"] else None
    if novo is None:
        return []
    ch = n["chave"]
    alvo = (ch["pa"], ch["pedido"] or "", ch["entrega_pdv"], ch["ocorrencia"])
    atuais = {k: v for k, v in prioridades_do_cliente(s, cid, ops).items() if k != alvo}
    if novo not in atuais.values():
        return []
    out = []
    for k, v in sorted(atuais.items(), key=lambda kv: kv[1]):
        if v >= novo:
            out.append(dict(chave=dict(pa=k[0], pedido=k[1], entrega_pdv=k[2], ocorrencia=k[3]), campos=dict(prioridade=v + 1), de=v))
    return out


def ordem_para_decisoes(s, cid: int, chaves: list[dict], ops=None) -> list[dict]:
    """Arrastar para ordenar: a lista completa dos PAs priorizados do cliente, na ordem → prioridades 1, 2, 3…
    Quem tinha prioridade e saiu da lista fica sem prioridade."""
    novas = {(c["pa"], c.get("pedido") or "", (d_(c.get("entrega_pdv")).isoformat() if c.get("entrega_pdv") else None),
              int(c.get("ocorrencia") or 1)): float(i + 1) for i, c in enumerate(chaves)}
    atuais = prioridades_do_cliente(s, cid, ops)
    out = []
    for k in set(novas) | set(atuais):
        v = novas.get(k)
        if atuais.get(k) != v:
            out.append(dict(chave=dict(pa=k[0], pedido=k[1], entrega_pdv=k[2], ocorrencia=k[3]), campos=dict(prioridade=v), de=atuais.get(k)))
    return out


def normalizar_prioridades(s) -> list[dict]:
    """R2 — prioridades REPETIDAS já gravadas (de antes da regra): renumera pela data de necessidade (entrega considerada),
    sem mexer na ordem relativa (1, 1, 3 → 1, 2, 3). Devolve o que mudou, por cliente, para avisar o planejador."""
    import datetime as _dt
    por_cli = {}
    for d in s.scalars(select(db.DecisaoPA).where(db.DecisaoPA.prioridade.is_not(None))):
        por_cli.setdefault(d.cliente_id, []).append(d)
    mudou = []
    for cid, lst in por_cli.items():
        if len({d.prioridade for d in lst}) == len(lst):
            continue
        lst.sort(key=lambda d: (d.prioridade, d.data_manual or d.entrega_pdv or _dt.date(2999, 1, 1), d.ocorrencia, d.id))
        ult, itens = 0, []
        for d in lst:
            novo = max(float(d.prioridade), float(ult + 1))
            if novo != d.prioridade:
                itens.append(dict(pa=d.pa, pedido=d.pedido or "", de=d.prioridade, para=novo))
                d.prioridade = novo
            ult = novo
        if itens:
            c = s.get(db.Cliente, cid)
            mudou.append(dict(cliente_id=cid, cliente=c.nome if c else "", itens=itens))
    if mudou:
        hist = db.ler_config(s, "prioridades_renumeradas", []) or []
        agora = _dt.datetime.now().isoformat(timespec="minutes")
        for m in mudou:
            hist.append(dict(m, id=len(hist) + 1, quando=agora))
        db.gravar_config(s, "prioridades_renumeradas", hist[-50:])
    s.commit()
    return mudou


def sem_efeito(s, cid: int, n: dict) -> bool:
    """A mudança não muda nada do que já está gravado (ex.: apagar a prioridade de uma linha que não tem prioridade)."""
    ch = n["chave"]
    d = s.scalar(select(db.DecisaoPA).filter_by(cliente_id=cid, pa=ch["pa"], pedido=ch["pedido"], entrega_pdv=d_(ch["entrega_pdv"]),
                                                ocorrencia=ch["ocorrencia"]))
    for k, v in n["campos"].items():
        atual = getattr(d, k, None) if d is not None else None
        novo = d_(v) if k == "data_manual" else v
        if (atual in (None, "") and novo in (None, "")) or atual == novo:
            continue
        try:
            if atual is not None and novo is not None and float(atual) == float(novo):
                continue
        except (TypeError, ValueError):
            pass
        return False
    return True


def checa_linha_do_cliente(s, cid: int, chave: dict):
    """A linha (PA, pedido, entrega, ocorrência) tem de ser DESTE cliente. Na carga do SAP as decisões valem no cálculo de todos
    os clientes pela chave da linha: sem esta conferência, quem atende o cliente A mexeria numa linha do cliente B usando o id de A."""
    c = s.get(db.Cliente, cid)
    if c is None:
        raise HTTPException(404, "Cliente não encontrado.")
    ped = str(chave.get("pedido") or "")
    if " · " in ped:
        if ped.split(" · ", 1)[0].strip() != c.nome:
            raise HTTPException(403, "Esta linha não é deste cliente.")
        return
    from . import servico
    imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == cid).order_by(db.Importacao.id.desc()).limit(1))
    if imp is None:
        return
    e_ = imp.get_entradas()
    if "ref" not in e_ and not e_.get("clientes_ids"):
        return                                   # carteira da planilha: só tem linhas deste cliente
    out = servico.calculo_global(imp, s)
    k = (chave.get("pa"), ped, chave.get("entrega_pdv") or None, int(chave.get("ocorrencia") or 1))
    lin = next((p for p in out["painel"] if (p["pa"], p["pedido_cliente"] or "", p.get("entrega_pdv") or None, p["ocorrencia"]) == k), None)
    if lin is None or (lin.get("cliente") or c.nome) != c.nome:
        raise HTTPException(403, "Esta linha não é deste cliente.")


def grava_decisao(s, u, cid: int, n: dict):
    checa_linha_do_cliente(s, cid, n["chave"])
    checa_data_pv(s, u, cid, n)
    ch = n["chave"]
    chave = dict(cliente_id=cid, pa=ch["pa"], pedido=ch["pedido"], entrega_pdv=d_(ch["entrega_pdv"]), ocorrencia=ch["ocorrencia"])
    d = s.scalar(select(db.DecisaoPA).filter_by(**chave)) or db.DecisaoPA(**chave)
    for k, v in n["campos"].items():
        setattr(d, k, d_(v) if k == "data_manual" else v)
    d.atualizado_por = u.id
    s.add(d)
    audit(s, u, "decisao", cid, **ch, **n["campos"])


def grava_ajuste_pc(s, u, cid: int, n: dict) -> int:
    a = s.get(db.AjustePC, n["id"]) if n.get("id") and int(n["id"]) > 0 else None
    if a is not None and a.cliente_id != cid:
        a = None
    if a is None and n["numero"]:
        a = s.scalar(select(db.AjustePC).filter_by(cliente_id=cid, codigo=n["codigo"], numero=n["numero"]))
    a = a or db.AjustePC(cliente_id=cid)
    a.codigo, a.numero, a.quantidade, a.data, a.observacao = n["codigo"], n["numero"], n["quantidade"], d_(n["data"]), n["observacao"]
    a.atualizado_por = u.id
    s.add(a)
    s.flush()
    audit(s, u, "ajuste_pc", cid, codigo=n["codigo"], numero=n["numero"], quantidade=n["quantidade"], data=n["data"])
    return a.id


def exclui_ajuste_pc(s, u, cid: int, aid: int):
    a = s.get(db.AjustePC, aid)
    if a and a.cliente_id == cid:
        audit(s, u, "ajuste_pc_excluido", cid, codigo=a.codigo, numero=a.numero)
        s.delete(a)


def grava_insumo(s, u, cid: int, n: dict):
    cod = n["codigo"]
    a = s.scalar(select(db.AjusteInsumo).filter_by(cliente_id=cid, codigo=cod)) or db.AjusteInsumo(cliente_id=cid, codigo=cod)
    for k in ("lead_time", "ignorar", "codigo_cliente", "observacao"):
        if k in n:
            setattr(a, k, n[k])
    a.atualizado_por = u.id
    if a.lead_time is None and a.ignorar is None and a.codigo_cliente is None and not a.observacao:
        if a.id:
            s.delete(a)
    else:
        s.add(a)
    audit(s, u, "ajuste_insumo", cid, **n)
