"""WEB50 (Guilherme, 09/12/2026) — "precisa avisar; no dia que não puxar carga não pode ser feita compra".

Cada carga SAP registra aqui o que NÃO foi lido ou calculado (antes isso ficava em silêncio: o portal seguia com um valor
padrão sem ninguém saber). O resultado aparece:
  - na Validação da Carga SAP (quadro "Saúde da carga");
  - na Central de Avisos (aviso FALHA_CARGA para PCP, Compras, Gestor e Administrador);
  - no Portal de Compras e em Ações de compra: sem a carga do dia (ou com falha que afeta a compra), o portal NÃO deixa
    montar nem gravar pedido de compra — mostra o motivo.

config "saude_carga" = {carga_id, data_base, criada_em, falhas: [{parte, erro, impede_compra, quando}]}
config "compra_exige_carga_do_dia" = true/false (padrão true; a base de simulação desliga para treinar com dados antigos).
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from . import db

CHAVE = "saude_carga"


def iniciar(s, g) -> None:
    db.gravar_config(s, CHAVE, dict(carga_id=g.id, data_base=g.data_base.isoformat() if g.data_base else None,
                                    criada_em=(g.criado_em or dt.datetime.now()).isoformat(timespec="minutes"), falhas=[]))


def falha(s, parte: str, erro: str, impede_compra: bool = False, carga_id: int | None = None, commit: bool = False) -> None:
    """Registra uma parte da carga que não foi lida/calculada. Nunca levanta erro. commit=True fora da transação da carga."""
    try:
        v = db.ler_config(s, CHAVE, {}) or {}
        if carga_id is not None and v.get("carga_id") not in (None, carga_id):
            return
        lst = v.setdefault("falhas", [])
        if any(f["parte"] == parte and f["erro"] == erro for f in lst):
            return
        lst.append(dict(parte=parte, erro=str(erro)[:400], impede_compra=bool(impede_compra),
                        quando=dt.datetime.now().isoformat(timespec="minutes")))
        db.gravar_config(s, CHAVE, v)
        s.flush()
        if commit:
            s.commit()
    except Exception:                                   # noqa: BLE001
        if commit:
            s.rollback()


def exige_carga_do_dia(s) -> bool:
    return bool(db.ler_config(s, "compra_exige_carga_do_dia", True))


def _ultima_global(s):
    from . import servico
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    if tec is None:
        return None
    return s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1))


def estado(s, hoje: dt.date | None = None) -> dict:
    """Situação da última carga e se a compra está liberada."""
    hoje = hoje or dt.date.today()
    g = _ultima_global(s)
    v = db.ler_config(s, CHAVE, {}) or {}
    falhas = v.get("falhas") or [] if g is not None and v.get("carga_id") == g.id else []
    ult_sync = s.scalar(select(db.SincronizacaoSAP).order_by(db.SincronizacaoSAP.id.desc()).limit(1))
    sync_erro = bool(ult_sync and ult_sync.status == "ERRO" and (g is None or (ult_sync.inicio and g.criado_em and ult_sync.inicio > g.criado_em)))
    criada = g.criado_em.date() if g is not None and g.criado_em else None
    motivos = []
    if g is None:
        motivos.append("ainda não existe carga do SAP")
    elif exige_carga_do_dia(s) and criada != hoje:
        motivos.append(f"a última carga do SAP é de {criada.strftime('%d/%m/%Y') if criada else '—'} — hoje ainda não houve carga")
    if sync_erro:
        motivos.append(f"a última busca automática no SAP deu erro ({(ult_sync.mensagem or '')[:160]})")
    imp = [f for f in falhas if f.get("impede_compra")]
    if imp:
        motivos.append("parte da carga não foi lida: " + "; ".join(f"{f['parte']} ({f['erro']})" for f in imp[:4]))
    return dict(carga_id=g.id if g is not None else None, data_base=g.data_base.isoformat() if g is not None else None,
                criada_em=g.criado_em.isoformat(timespec="minutes") if g is not None and g.criado_em else None,
                carga_de_hoje=criada == hoje, falhas=falhas, sync_erro=sync_erro,
                sync_mensagem=(ult_sync.mensagem or "") if sync_erro else "", exige_carga_do_dia=exige_carga_do_dia(s),
                pode_comprar=not motivos, motivo_bloqueio="; ".join(motivos))


def checar_compra(s):
    """Levanta HTTP 409 quando a compra está bloqueada (sem carga do dia ou carga com falha)."""
    from fastapi import HTTPException
    st = estado(s)
    if not st["pode_comprar"]:
        raise HTTPException(409, "Compra bloqueada: " + st["motivo_bloqueio"] + ". Rode a carga do SAP (Validação da Carga SAP) "
                                 "e confira com a TI/SPS antes de comprar.")
