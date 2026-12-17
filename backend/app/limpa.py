"""LIMPEZA DO QUE APARECE NA TELA: o portal calcula por conta de estoque (ITEM@DEPÓSITO) e identifica a linha por
"CLIENTE · PEDIDO", mas o usuário só precisa ver o item, a descrição e o pedido.

* EM90000073@B0907-03          → EM90000073   (o disponível soma vários depósitos; o depósito não interessa ao usuário)
* "VIDRO 100ML [estoque ÔMEGA]" → "VIDRO 100ML"
* "[estoque ÔMEGA: falta 30 UN]" → "— falta 30 UN"
* "ÔMEGA COSMÉTICOS · O-106"     → "O-106"     (o cliente já está na coluna Cliente)
* "[ÔMEGA COSMÉTICOS] PERFUME"   → "PERFUME"

Aplicado a TODAS as respostas JSON da API (middleware) e às planilhas exportadas, menos nos campos que identificam
o registro e voltam para o servidor (codigo, chave, conta, pedido, pedido_cliente...). Esses a tela limpa ao mostrar.
"""
from __future__ import annotations

import json
import re

RE_COD = re.compile(r"\b([A-Z]{1,4}\d{4,}[A-Z0-9]*)@(?:GL \(pool Lipson\)|[A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)")
RE_EST_TXT = re.compile(r"\s*\[estoque [^\]:]*:\s*([^\]]*)\]")
RE_EST = re.compile(r"\s*\[estoque [^\]]*\]")
RE_EST_CORTADO = re.compile(r"\s*\[estoque [^\]\n.,;|]*(?=[.,;|\n]|$)")     # "[estoque ÔM" cortado no meio de um texto
PULAR = {"codigo", "chave", "conta", "contas", "codigos", "pedido", "pedido_cliente", "cliente_carga", "senha", "login", "email", "url"}


def item(codigo: str) -> str:
    return (codigo or "").split("@")[0]


def _re_clientes(nomes) -> re.Pattern | None:
    ns = sorted({n for n in nomes if n and len(n) >= 2}, key=len, reverse=True)
    if not ns:
        return None
    alt = "|".join(re.escape(n) for n in ns)
    return re.compile(rf"(?:\[(?:{alt})\] |\b(?:{alt}) · )")


def texto(s: str, rcli: re.Pattern | None = None) -> str:
    if not s or ("@" not in s and "[" not in s and " · " not in s):
        return s
    s = RE_COD.sub(r"\1", s)
    s = RE_EST_TXT.sub(r" — \1", s)
    s = RE_EST.sub("", s)
    s = RE_EST_CORTADO.sub("", s)
    if rcli is not None:
        s = rcli.sub("", s)
    return s


def tudo(o, rcli=None, chave=None):
    if isinstance(o, str):
        return o if chave in PULAR else texto(o, rcli)
    if isinstance(o, list):
        return [tudo(x, rcli, chave) for x in o]
    if isinstance(o, dict):
        return {k: tudo(v, rcli, k) for k, v in o.items()}
    return o


_cache = {"n": None, "re": None}


def re_clientes():
    """Regex dos nomes de clientes cadastrados (refeito quando a lista muda)."""
    from . import db
    with db.SessionLocal() as s:
        nomes = tuple(sorted(n for (n,) in s.query(db.Cliente.nome).all()))
    if nomes != _cache["n"]:
        _cache.update(n=nomes, re=_re_clientes(nomes))
    return _cache["re"]


def instalar(app):
    """Middleware: limpa toda resposta JSON da API antes de ir para a tela."""
    from starlette.responses import Response

    @app.middleware("http")
    async def _limpa(request, call_next):
        resp = await call_next(request)
        if resp.headers.get("x-portal-limpo") == "1":
            h = {k: v for k, v in resp.headers.items() if k.lower() != "x-portal-limpo"}
            return Response(b"".join([c async for c in resp.body_iterator]), status_code=resp.status_code, headers=h, media_type="application/json")
        if not request.url.path.startswith("/api/") or "application/json" not in (resp.headers.get("content-type") or ""):
            return resp
        corpo = b"".join([c async for c in resp.body_iterator])
        try:
            dados = json.loads(corpo or b"null")
        except ValueError:
            return Response(corpo, status_code=resp.status_code, headers=dict(resp.headers))
        if request.url.path not in ("/api/login", "/api/logout", "/api/me") and not request.url.path.startswith("/api/admin"):
            from .mascara import para_usuario
            m = para_usuario(request)            # planejador/consulta/comercial: de outros clientes, só o nome
            if m is not None:
                dados = m.aplica(dados)
        novo = json.dumps(tudo(dados, re_clientes()), ensure_ascii=False, default=str).encode("utf-8")
        h = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-length",)}
        return Response(novo, status_code=resp.status_code, headers=h, media_type="application/json")
