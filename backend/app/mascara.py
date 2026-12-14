"""Regra do portal: o planejador (e consulta / comercial) vê o detalhe só dos SEUS clientes — de outros clientes
aparece só o NOME (03/12/2026, achado A01 do auditor).

Aplicado como filtro de saída em toda resposta JSON da API para quem não enxerga todos os clientes:
  1) dicionário com "cliente" = outro cliente → apaga pedido, PA, produto e valor (fica o nome e "outro_cliente");
  2) textos ("PA00050025 (pedido SCJ0069, entrega 06/12/2026) BODY WASH…", "SC JOHNSON · SCJ0069", "pedido SCJ0069",
     códigos de pedido e de PA que são só de outros clientes) → "pedido de outro cliente (SC JOHNSON)".
O mapa pedido → cliente e PA → clientes vem do PDV da carga SAP mais recente (cache por carga)."""
from __future__ import annotations

import json
import re

from sqlalchemy import select

from . import db

_CACHE: dict = {}
# item do histórico de mudanças (tem "acao"): a "descricao" é o texto da mudança — não apaga, só troca os códigos
CAMPOS_HIST = ("pedido", "pedido_cliente", "pa", "produto", "valor", "causa")
# campos que identificam o registro e voltam para o servidor (não mexer no texto)
PULAR = {"codigo", "chave", "conta", "contas", "codigos", "cliente", "cliente_carga", "senha", "login", "email", "url", "id", "ref", "referencia"}
CAMPOS_DETALHE = ("pedido", "pedido_cliente", "pa", "produto", "descricao", "descricao_pa", "valor", "pedido_lipson", "ped_lipson",
                  "causa", "pa_desc", "po", "ops", "data_pedido", "entrega", "precisa_ate", "quantidade", "falta", "consome")


def _mapa(s) -> dict:
    imp = s.scalar(select(db.Importacao).order_by(db.Importacao.id.desc()).limit(1))
    if imp is None:
        return dict(ped={}, pa={}, nomes=set(), id=None)
    if _CACHE.get("id") == imp.id:
        return _CACHE
    from . import servico
    try:
        g, _e, _c = servico.base_da_carga(imp, s)
        pdv = (g.get_entradas() or {}).get("pdv") or []
    except Exception:                                # noqa: BLE001
        pdv = []
    ped, pa = {}, {}
    for p in pdv:
        txt = str(p.get("pedido") or "")
        if " · " in txt:
            cli, cod = txt.split(" · ", 1)
            ped[cod.strip()] = cli.strip()
            pa.setdefault(str(p.get("pa") or ""), set()).add(cli.strip())
    nomes = {c.nome for c in s.scalars(select(db.Cliente))}
    _CACHE.clear()
    _CACHE.update(id=imp.id, ped=ped, pa=pa, nomes=nomes)
    return _CACHE


class Mascara:
    def __init__(self, s, vis: set[str]):
        m = _mapa(s)
        self.vis = vis
        self.nomes = m["nomes"] | set(m["ped"].values())
        self.ped = {c: n for c, n in m["ped"].items() if n not in vis and len(c) >= 4}
        self.pas = {p: sorted(cs)[0] for p, cs in m["pa"].items() if cs and not (cs & vis)}
        fora = sorted(self.nomes - vis, key=len, reverse=True)
        self.rx_item = re.compile(r"(PA\w+) \(pedido ([^,()]+), entrega ([^)]*)\)([^:\n•]*)")
        self.rx_ped_par = re.compile(r"\(pedidos? (?:([^()·,]+?) · )?([\w\-/.]+)(?:\s*[,·][^)]*)?\)")
        self.rx_cli_ped = re.compile(r"\b(" + "|".join(re.escape(n) for n in fora) + r") · ([\w\-/.]+)") if fora else None
        # só os códigos de PEDIDO de outros clientes (o código do PA sozinho não é do pedido: o catálogo de PAs do
        # "Posso atender?" mostra todos os PAs com estrutura)
        cods = sorted(set(self.ped), key=len, reverse=True)
        self.rx_cod = re.compile(r"(?<![\w-])(" + "|".join(re.escape(c) for c in cods) + r")(?![\w-])") if cods else None

    def _cod(self, m) -> str:
        c = m.group(1)
        if c in self.ped:
            return f"(pedido de {self.ped[c]})"
        return f"(PA de {self.pas[c]})"

    def texto(self, t: str) -> str:
        if not t or len(t) < 4:
            return t

        def item(m):
            cod = m.group(2).split(" · ")[-1].strip()
            cli = self.ped.get(cod) or (m.group(2).split(" · ")[0] if " · " in m.group(2) and m.group(2).split(" · ")[0] not in self.vis else None)
            if cli is None:
                return m.group(0)
            return f"pedido de outro cliente ({cli}, entrega {m.group(3)})"
        t = self.rx_item.sub(item, t)
        def par(m):
            cli = self.ped.get(m.group(2)) or (m.group(1) if m.group(1) and m.group(1) in self.nomes and m.group(1) not in self.vis else None)
            return f"(pedido de outro cliente: {cli})" if cli else m.group(0)
        t = self.rx_ped_par.sub(par, t)
        if self.rx_cli_ped is not None:
            t = self.rx_cli_ped.sub(lambda m: f"{m.group(1)} · (outro cliente)", t)
        if self.rx_cod is not None:
            t = self.rx_cod.sub(self._cod, t)
        return t

    def aplica(self, o, chave=None):
        if isinstance(o, dict):
            c = o.get("cliente")
            if isinstance(c, str) and c and c in self.nomes and c not in self.vis:
                o = dict(o)
                for k in (CAMPOS_HIST if "acao" in o else CAMPOS_DETALHE):
                    if k in o and o[k] not in (None, ""):
                        o[k] = None if k == "valor" else ""
                if "acao" not in o:
                    for k, v in list(o.items()):
                        if k.startswith("valor") and isinstance(v, (int, float)):
                            o[k] = None                 # R$ de outro cliente (travado, a faturar…)
                        elif k in ("linhas", "pedidos", "pas", "itens") and isinstance(v, list):
                            o[k] = []                   # detalhe linha a linha de outro cliente: não vai
                o["outro_cliente"] = True
            return {k: self.aplica(v, k) for k, v in o.items()}
        if isinstance(o, list):
            return [self.aplica(v, chave) for v in o]
        if isinstance(o, str):
            return o if chave in PULAR else self.texto(o)
        return o


def de_usuario(u, s):
    """Máscara para um usuário já carregado (exportações em Excel), ou None quando ele vê todos os clientes."""
    from .auth import VEEM_TODOS, clientes_permitidos
    if u is None or u.perfil in VEEM_TODOS or u.acesso_geral or u.perfil == "CUSTOS":
        return None
    return Mascara(s, {c.nome for c in clientes_permitidos(u, s)})


def para_usuario(request):
    """Máscara do usuário da requisição, ou None quando ele vê todos os clientes."""
    try:
        uid = request.session.get("uid")
    except AssertionError:
        return None
    if not uid:
        return None
    from .auth import VEEM_TODOS, clientes_permitidos
    with db.SessionLocal() as s:
        u = s.get(db.Usuario, uid)
        if u is None or u.perfil in VEEM_TODOS or u.acesso_geral or u.perfil == "CUSTOS":
            return None              # CUSTOS só acessa a tela de preços (bloqueio em auth) e precisa do PA e do cliente
        vis = {c.nome for c in clientes_permitidos(u, s)}
        return Mascara(s, vis)
