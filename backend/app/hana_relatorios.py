"""Gravação dos resultados analíticos abertos do motor MRP nas tabelas do SAP HANA ("SPSPortalMateriais"):
  - "mrp_resultado_painel"   (1 linha por PA / Pedido de Venda)
  - "mrp_resultado_insumos"  (1 linha por Item x Depósito)
  - "mrp_resultado_explosao" (explosão PA x Insumo)

Permite consultas SQL diretas, Crystal Reports, Power BI e cruzamento nativo com o schema do SAP B1.
"""
from __future__ import annotations

import logging
import threading

from . import db

_lock_rel = threading.Lock()


def _dt(v):
    if not v:
        return None
    s = str(v)[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    return None


def _sep(codigo: str) -> tuple[str, str]:
    s = str(codigo or "")
    if "@" in s:
        a, b = s.split("@", 1)
        return a[:40], b[:30]
    return s[:40], ""


def gravar_snapshot_hana(carga_id: int | None = None):
    """Popula/atualiza as 3 tabelas analíticas de relatório no SAP HANA com o cálculo oficial mais recente."""
    if not db.USANDO_HANA:
        return
    if not _lock_rel.acquire(blocking=False):
        return
    try:
        from sqlalchemy import select
        from . import servico
        from .rotas_gestor import classe_mes, dia_corte

        with db.SessionLocal() as s:
            tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
            if not tec:
                return
            if carga_id:
                g = s.get(db.Importacao, carga_id)
            else:
                g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1))
            if not g:
                return

            glob = servico.calculo_global(g, s, None)
            corte = dia_corte(s)
            mapa_cli = {c.nome: c.id for c in s.scalars(select(db.Cliente))}
            dt_base = g.data_base.isoformat()
            cid_carga = int(g.id)

            linhas_painel = []
            linhas_explosao = []
            for p in glob.get("painel") or []:
                if p.get("op_granel"):
                    continue
                cnome = str(p.get("cliente") or "")[:120]
                cli_id = mapa_cli.get(cnome)
                cl_mes, _ = classe_mes(p, corte)
                linhas_painel.append((
                    cid_carga,
                    dt_base,
                    cli_id,
                    cnome,
                    int(p.get("ordem_pa") or 0),
                    int(p["ordem_atendimento"]) if p.get("ordem_atendimento") is not None else None,
                    str(p.get("pa") or "")[:40],
                    str(p.get("produto") or "")[:255],
                    str(p.get("pedido_cliente") or "")[:120],
                    str(p.get("ped_lipson") or "")[:40],
                    str(p.get("linha_ped") or "")[:20],
                    int(p.get("ocorrencia") or 1),
                    float(p.get("quantidade") or 0.0),
                    float(p.get("valor") or 0.0),
                    _dt(p.get("entrega_pdv")),
                    _dt(p.get("data_manual")),
                    _dt(p.get("entrega_considerada")),
                    _dt(p.get("insumos_ate")),
                    str(p.get("completos_em") or "")[:30],
                    _dt(p.get("previsao")),
                    int(p.get("atraso") or 0),
                    int(p.get("insumos_em_falta") or 0),
                    str(p.get("situacao") or "")[:60],
                    str(p.get("situacao_tela") or p.get("situacao") or "")[:80],
                    str(cl_mes or "")[:20],
                    float(p["prioridade"]) if p.get("prioridade") not in (None, "") else None,
                    float(p["prioridade_geral"]) if p.get("prioridade_geral") not in (None, "") else None,
                    str(p.get("situacao_pa") or "")[:30],
                    int(p.get("lt_considerado") or 0),
                    _dt(p.get("data_programada")),
                    str(p.get("etapa_producao") or "")[:40],
                    str(p.get("alerta_vencimento") or "")[:20],
                    str(p.get("o_que_falta") or ""),
                    str(p.get("mensagem") or ""),
                    str(p.get("observacao") or ""),
                ))
                for ins in p.get("insumos") or []:
                    it_cod, dep_cod = _sep(ins.get("codigo", ""))
                    linhas_explosao.append((
                        cid_carga,
                        dt_base,
                        cli_id,
                        cnome,
                        int(p.get("ordem_pa") or 0),
                        str(p.get("pa") or "")[:40],
                        str(p.get("pedido_cliente") or "")[:120],
                        str(ins.get("codigo") or "")[:60],
                        it_cod,
                        dep_cod,
                        str(ins.get("descricao") or "")[:255],
                        str(ins.get("um") or "")[:15],
                        int(ins["posicao"]) if ins.get("posicao") is not None else None,
                        str(ins.get("por_que_posicao") or "")[:255],
                        float(ins.get("saldo_antes") or 0.0),
                        float(ins.get("necessidade") or 0.0),
                        float(ins.get("saldo_apos") or 0.0),
                        float(ins.get("falta") or 0.0),
                        float(ins.get("pc_cobre") or 0.0),
                        float(ins.get("comprar") or 0.0),
                        str(ins.get("chega_em") or "")[:30],
                        str(ins.get("situacao") or "")[:60],
                    ))

            linhas_insumos = []
            for i in glob.get("insumos") or []:
                it_cod, dep_cod = _sep(i.get("codigo", ""))
                linhas_insumos.append((
                    cid_carga,
                    dt_base,
                    str(i.get("codigo") or "")[:60],
                    it_cod,
                    dep_cod,
                    str(i.get("codigo_cliente") or "")[:60],
                    str(i.get("descricao") or "")[:255],
                    str(i.get("um") or "")[:15],
                    str(i.get("dono") or "")[:120],
                    bool(i.get("ignorado")),
                    bool(i.get("envio_cliente")),
                    float(i.get("disponivel") or 0.0),
                    float(i.get("pedidos_abertos") or 0.0),
                    float(i.get("necessidade_total") or 0.0),
                    float(i.get("saldo_final") or 0.0),
                    float(i.get("falta_nas_datas") or 0.0),
                    float(i.get("comprar_total") or 0.0),
                    float(i.get("sobra") or 0.0),
                    _dt(i.get("precisa_ate")),
                    float(i["lead_time"]) if i.get("lead_time") is not None else None,
                    _dt(i.get("pedir_ate")),
                    str(i.get("situacao") or "")[:60],
                    str(i.get("proxima_acao") or ""),
                    str(i.get("o_que_fazer") or ""),
                    str(i.get("alerta_excesso") or ""),
                ))

            raw = db.engine.raw_connection()
            try:
                cur = raw.cursor()
                cur.execute(f'SET SCHEMA "{db.PORTAL_HANA_SCHEMA}"')
                # Mantém sempre a última fotografia limpa (ou substitui a mesma carga_id)
                for tb in ("mrp_resultado_painel", "mrp_resultado_insumos", "mrp_resultado_explosao"):
                    cur.execute(f'DELETE FROM "{tb}"')

                if linhas_painel:
                    sql_p = (
                        'INSERT INTO "mrp_resultado_painel" ('
                        '"carga_id", "data_base", "cliente_id", "cliente", "ordem_pa", "ordem_atendimento", '
                        '"pa", "produto", "pedido_cliente", "ped_lipson", "linha_ped", "ocorrencia", '
                        '"quantidade", "valor", "entrega_pdv", "data_manual", "entrega_considerada", '
                        '"insumos_ate", "completos_em", "previsao", "atraso", "insumos_em_falta", '
                        '"situacao", "situacao_tela", "classe_mes", "prioridade", "prioridade_geral", '
                        '"situacao_pa", "lt_considerado", "data_programada", "etapa_producao", '
                        '"alerta_vencimento", "o_que_falta", "mensagem", "observacao"'
                        ') VALUES (' + ", ".join(["?"] * 35) + ')'
                    )
                    for k in range(0, len(linhas_painel), 500):
                        cur.executemany(sql_p, linhas_painel[k:k + 500])

                if linhas_insumos:
                    sql_i = (
                        'INSERT INTO "mrp_resultado_insumos" ('
                        '"carga_id", "data_base", "codigo", "item", "deposito", "codigo_cliente", '
                        '"descricao", "um", "dono", "ignorado", "envio_cliente", "disponivel", '
                        '"pedidos_abertos", "necessidade_total", "saldo_final", "falta_nas_datas", '
                        '"comprar_total", "sobra", "precisa_ate", "lead_time", "pedir_ate", '
                        '"situacao", "proxima_acao", "o_que_fazer", "alerta_excesso"'
                        ') VALUES (' + ", ".join(["?"] * 25) + ')'
                    )
                    for k in range(0, len(linhas_insumos), 500):
                        cur.executemany(sql_i, linhas_insumos[k:k + 500])

                if linhas_explosao:
                    sql_e = (
                        'INSERT INTO "mrp_resultado_explosao" ('
                        '"carga_id", "data_base", "cliente_id", "cliente", "ordem_pa", "pa", "pedido_cliente", '
                        '"codigo_insumo", "item_insumo", "deposito_insumo", "descricao", "um", '
                        '"posicao_fila", "por_que_posicao", "saldo_antes", "necessidade", "saldo_apos", '
                        '"falta", "pc_cobre", "comprar", "chega_em", "situacao"'
                        ') VALUES (' + ", ".join(["?"] * 22) + ')'
                    )
                    for k in range(0, len(linhas_explosao), 1000):
                        cur.executemany(sql_e, linhas_explosao[k:k + 1000])

                raw.commit()
                cur.close()
            finally:
                raw.close()
    except Exception:                        # noqa: BLE001
        logging.getLogger(__name__).exception("Falha ao gravar snapshot analítico MRP no SAP HANA")
    finally:
        _lock_rel.release()


def disparar_snapshot_async(carga_id: int | None = None):
    if not db.USANDO_HANA:
        return
    threading.Thread(target=gravar_snapshot_hana, args=(carga_id,), daemon=True).start()
