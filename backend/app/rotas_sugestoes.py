"""Rota do módulo SUGESTÕES: GET /api/importacoes/{iid}/sugestoes.

Nada é gravado: as sugestões são calculadas sobre a carteira com as decisões e ajustes atuais.
Cache em memória por (cliente, importação, tolerância), invalidado:
  - explicitamente por invalidar(cliente_id), e
  - automaticamente quando o "carimbo" (decisões, ajustes de PC, lead times, ignorados) muda.
"""
from __future__ import annotations

import hashlib
import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Query

from . import db, servico
from .auth import checa_cliente, get_db, usuario_atual
from .motor.sugestoes import gerar_sugestoes

router = APIRouter()
_cache: dict = {}
_lock = threading.Lock()


def invalidar(cliente_id: int):
    with _lock:
        for k in [k for k in _cache if k[0] == cliente_id]:
            _cache.pop(k, None)


def _carimbo(ent) -> str:
    partes = (sorted((k, repr(v)) for k, v in ent.decisoes.items()),
              [repr(a) for a in ent.ajustes_pc],
              sorted(ent.lead_time.items()), sorted(ent.ignorar), ent.hoje, ent.lt_producao_padrao)
    return hashlib.sha1(repr(partes).encode()).hexdigest()


@router.get("/api/importacoes/{iid}/sugestoes")
def sugestoes(iid: int, tolerancia_dias: int = Query(0, ge=0, le=60),
              u=Depends(usuario_atual), s=Depends(get_db)):
    from .simulacao import ops_de
    if iid == 0:                                    # "Todos os meus clientes"
        from .main import _todos
        imp = _todos(u, s)
        ops_de = lambda *_a: None                   # noqa: E731
    else:
        imp = s.get(db.Importacao, iid)
        if not imp:
            raise HTTPException(404, "Importação não encontrada.")
        checa_cliente(u, imp.cliente_id, s)
    ent, ids, _ = servico.montar(imp, s, ops_de(u, imp.cliente_id, s))
    carimbo = _carimbo(ent)
    chave = (imp.cliente_id, imp.id, tolerancia_dias)
    with _lock:
        hit = _cache.get(chave)
        if hit and hit[0] == carimbo:
            return hit[1]
    info: dict = {}
    lista = gerar_sugestoes(ent, None, tolerancia_dias=tolerancia_dias, identidades=ids, info=info)
    if "ref" in imp.get_entradas():          # carga SAP: só sugestões que mexem em linhas deste cliente
        ords = servico.resultado(imp, s, ops_de(u, imp.cliente_id, s))["_ordens"]
        lista = [x for x in lista if all(p["ordem_pa"] in ords for p in x.get("pas", []))]
    por_tipo: dict = {}
    for x in lista:
        por_tipo[x["tipo"]] = por_tipo.get(x["tipo"], 0) + 1
    out = dict(importacao_id=imp.id, hoje=imp.data_base.isoformat(),
               gerado_em=time.strftime("%Y-%m-%dT%H:%M:%S"), tolerancia_dias=tolerancia_dias,
               total=len(lista), por_tipo=por_tipo,
               por_prioridade={p: sum(1 for x in lista if x["prioridade_sugestao"] == p) for p in (1, 2, 3)},
               estatisticas=info, sugestoes=lista)
    with _lock:
        _cache[chave] = (carimbo, out)
    return out
