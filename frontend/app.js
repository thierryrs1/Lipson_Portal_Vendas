/**
 * Orquestrador central do Portal Análise de Carteira - SPS (SAP UI5 Bootstrap).
 * Contém TODA a lógica de comunicação HTTP, formatação pt-BR, cálculos da Visão Geral e do
 * Painel de Pedidos (KPIs de prazo e R$, explosão de insumos do PA, mensagens por pedido,
 * decisões com renumeração/motivo, Modo Simulação e sincronização direta SAP HANA).
 */
window.PortalApp = (function () {
    "use strict";

    var PERFIS_ROTULO = {
        ADMIN: "Administrador",
        PLANEJADOR: "Planejador",
        CONSULTA: "Consulta",
        PCP: "PCP",
        GESTOR: "Gestor / Diretoria",
        COMPRADOR: "Comprador",
        COMERCIAL: "Comercial (só visualização)",
        CUSTOS: "Custos"
    };

    var MOTIVOS_PV = [
        "Pedido do cliente (nova data solicitada)",
        "Falta de matéria-prima / embalagem",
        "Atraso do fornecedor (pedido de compra)",
        "Atraso no envio de insumo pelo cliente",
        "Capacidade / reprogramação da produção",
        "Alinhamento comercial com o cliente",
        "Outro"
    ];

    var MESES_CURTOS = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"];

    function fmtData(iso) {
        if (!iso) { return "—"; }
        var s = String(iso).slice(0, 10);
        if (s.length === 10 && s.charAt(4) === "-" && s.charAt(7) === "-") {
            return s.slice(8, 10) + "/" + s.slice(5, 7) + "/" + s.slice(0, 4);
        }
        return String(iso);
    }

    function fmtNum(v, dec) {
        if (v === null || v === undefined || v === "") { return "—"; }
        var n = Number(v);
        if (isNaN(n)) { return String(v); }
        return n.toLocaleString("pt-BR", {
            minimumFractionDigits: dec !== undefined ? dec : 0,
            maximumFractionDigits: dec !== undefined ? dec : 2
        });
    }

    function fmtInt(v) {
        return fmtNum(v, 0);
    }

    function fmtReais(v) {
        if (v === null || v === undefined || v === "") { return "R$ 0,00"; }
        var n = Number(v);
        if (isNaN(n)) { return "R$ 0,00"; }
        return n.toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
    }

    function fmtReaisCurto(v) {
        var n = Number(v || 0);
        if (isNaN(n)) { return "R$ 0"; }
        var abs = Math.abs(n);
        if (abs >= 1e6) {
            return "R$ " + (n / 1e6).toLocaleString("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " mi";
        }
        if (abs >= 1e3) {
            return "R$ " + (n / 1e3).toLocaleString("pt-BR", { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + " mil";
        }
        return fmtReais(n);
    }

    function pedCurto(s) {
        if (!s) { return "—"; }
        var partes = String(s).split(" · ");
        return partes[partes.length - 1] || String(s);
    }

    function separarCodigoDeposito(cod) {
        var s = String(cod || "");
        var idx = s.indexOf("@");
        if (idx >= 0) {
            return { item: s.slice(0, idx), deposito: s.slice(idx + 1) };
        }
        return { item: s || "—", deposito: "—" };
    }

    function codItem(cod) {
        return separarCodigoDeposito(cod).item;
    }

    function codDeposito(cod) {
        return separarCodigoDeposito(cod).deposito;
    }

    function descLimpa(d) {
        return String(d || "").replace(/\s*\[estoque [^\]]*\]/gi, "").replace(/^\[[^\]]*\]\s*/, "");
    }

    function clienteEnvia(i) {
        var dono = String((i && i.dono) || "").toUpperCase();
        var cod = String((i && i.codigo) || "");
        return !!dono && dono !== "LIPSON" && /@[A-Z0-9]+-3\d$/i.test(cod);
    }

    function situacaoInsumoTela(i) {
        var sit = String((i && i.situacao) || "");
        if (clienteEnvia(i) && sit.indexOf("COMPRAR") >= 0) {
            return sit.replace(/COMPRAR/g, "CLIENTE ENVIAR");
        }
        return sit;
    }

    function proximaAcaoInsumo(i) {
        var t = String((i && i.proxima_acao) || "").trim();
        if (!t) {
            var oqf = String((i && i.o_que_fazer) || "").trim();
            t = oqf ? oqf.split("\n")[0] : "";
        }
        if (clienteEnvia(i) && t) {
            t = t.replace(/\bcomprar\b/i, "cobrar do cliente o envio de").replace(/\bComprar\b/, "Cobrar do cliente o envio de");
        }
        return t || "—";
    }

    function calcularKpisInsumos(lista, verIgnorados, filtroDono) {
        var base = (lista || []).filter(function (i) {
            if (i.descricao === "sem necessidade de compra") { return false; }
            if (!verIgnorados && i.ignorado) { return false; }
            if (filtroDono && i.dono !== filtroDono) { return false; }
            return true;
        });
        return {
            todos: base.length,
            falta: base.filter(function (i) { return Number(i.falta_nas_datas) < 0; }).length,
            comprar: base.filter(function (i) { return String(i.situacao || "").indexOf("COMPRAR") >= 0 && !clienteEnvia(i); }).length,
            enviar: base.filter(function (i) { return String(i.situacao || "").indexOf("COMPRAR") >= 0 && clienteEnvia(i); }).length,
            antecipar: base.filter(function (i) { return String(i.situacao || "").indexOf("ANTECIPAR") >= 0; }).length,
            urgente: base.filter(function (i) { return String(i.situacao || "").indexOf("URGENTE") >= 0; }).length,
            excesso: base.filter(function (i) { return !!i.alerta_excesso; }).length
        };
    }

    function rotMes(m) {
        if (!m || m === "sem data") { return "sem data"; }
        var idx = Number(String(m).slice(5, 7)) - 1;
        if (idx >= 0 && idx < 12) {
            return MESES_CURTOS[idx] + "/" + String(m).slice(2, 4);
        }
        return String(m);
    }

    function estadoSituacao(sit) {
        var s = String(sit || "").toUpperCase();
        if (!s) { return "None"; }
        if (s.indexOf("NO PRAZO") >= 0 || s === "OK" || s === "COMPLETO" || s === "PRODUZIDO" || s.indexOf("EM CASA") >= 0 || s === "ATENDIDO") {
            return "Success";
        }
        if (s.indexOf("FALTA") >= 0 || s.indexOf("URGENTE") >= 0 || s.indexOf("ERRO") >= 0 || s.indexOf("ATRASAD") >= 0 || s.indexOf("PERDA") >= 0 || s.indexOf("PIOR") >= 0) {
            return "Error";
        }
        if (s.indexOf("ATRASA") >= 0 || s.indexOf("AGUARDA") >= 0 || s.indexOf("COMPRAR") >= 0 || s.indexOf("RISCO") >= 0 || s.indexOf("VENCE") >= 0) {
            return "Warning";
        }
        return "Information";
    }

    function classeMaterialLinha(p) {
        if (p.classe_mes) { return p.classe_mes; }
        var sit = String(p.situacao || "");
        if (["PRODUZIDO", "PRODUZINDO", "REPROVADO"].indexOf(sit) >= 0) { return "fora"; }
        if (p.material_em_casa || String(p.completos_em || "").toUpperCase() === "COMPLETOS") { return "completo"; }
        if (sit.indexOf("COMPRAR") >= 0 || sit.indexOf("SEM PREVISÃO") >= 0) { return "comprar"; }
        return "aguarda_pc";
    }

    async function request(url, options) {
        var opts = Object.assign({ credentials: "include" }, options || {});
        if (!(opts.body instanceof FormData)) {
            opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
        }
        var resp = await fetch(url, opts);
        if (resp.status === 401 && url !== "/api/login" && url !== "/api/me") {
            window.dispatchEvent(new CustomEvent("sps-sessao-expirada"));
        }
        var text = await resp.text();
        var data = {};
        try {
            data = text ? JSON.parse(text) : {};
        } catch (e) {
            data = { detail: text };
        }
        if (!resp.ok) {
            var msg = data.detail || data.erro || data.mensagem || ("Erro HTTP " + resp.status);
            if (Array.isArray(data.detalhes) && data.detalhes.length) {
                msg += ": " + data.detalhes.join(" | ");
            }
            var err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
            err.status = resp.status;
            err.dados = data;
            throw err;
        }
        return data;
    }

    function baixarUrl(url) {
        window.open(url, "_blank");
    }

    function permissoesMenu(u) {
        var p = (u && u.perfil) || "CONSULTA";
        var nCli = (u && u.clientes && u.clientes.length) || 0;
        var podeEditar = ["CONSULTA", "COMPRADOR", "COMERCIAL", "CUSTOS"].indexOf(p) < 0;
        return {
            podeEditar: podeEditar,
            alteraDataPV: ["PLANEJADOR", "ADMIN"].indexOf(p) >= 0 && podeEditar,
            editaPrioGeral: ["PCP", "GESTOR", "ADMIN"].indexOf(p) >= 0 && podeEditar,
            podeSimular: ["COMERCIAL", "CUSTOS"].indexOf(p) < 0,
            gestor: ["ADMIN", "PCP", "GESTOR", "COMPRADOR"].indexOf(p) >= 0 || nCli > 1,
            conexaoSap: p === "ADMIN"
        };
    }

    function montarClientesMenu(u) {
        var lista = (u && u.clientes) ? u.clientes.slice() : [];
        if (lista.length > 1) {
            lista.unshift({ id: 0, nome: "Todos os meus clientes" });
        }
        return lista;
    }

    function processarCarteiraAtual(dados) {
        if (!dados || !dados.kpis) {
            return {
                temCarteira: false,
                todosClientes: false,
                resumoCarteiraTexto: "Sem carteira importada — clique em Sincronizar SAP",
                importacaoId: null,
                importacaoInfo: {},
                kpis: { pas: 0, no_prazo: 0, atrasam_aguardam_pc: 0, falta_comprar: 0, produzidos: 0, priorizados: 0, insumos: 0, insumos_com_falta: 0, pcs_atrasados: 0 },
                kpisValor: { temValor: false, totalFmt: "R$ 0", completoFmt: "R$ 0", completoPct: "", aguardaFmt: "R$ 0", aguardaPct: "", riscoFmt: "R$ 0", comprarFmt: "R$ 0", comprarPct: "", foraFmt: "R$ 0" },
                alertasPainel: [],
                painel: [],
                painelFiltrado: [],
                opcoesFiltroPainel: { clientes: [], pedidos: [], meses: [] },
                insumos: [],
                insumosFiltrados: [],
                kpisInsumos: { todos: 0, falta: 0, comprar: 0, enviar: 0, antecipar: 0, urgente: 0, excesso: 0 },
                opcoesDonoInsumos: [{ key: "", text: "Todos os donos do estoque" }],
                pedidosCarteira: [],
                pedidosAtrasados: [],
                pendentes: [],
                impactoLinhas: [],
                impactoResumo: [],
                visaoGeral: { alertas: [], semPrev: 0, atrasoMedio: 0, porMes: [], criticos: [] }
            };
        }

        var mapaDono = {};
        (dados.insumos || []).forEach(function (i) { mapaDono[i.codigo] = i.dono || ""; });

        var painel = (dados.painel || []).map(function (p) {
            var compUpper = String(p.completos_em || "").toUpperCase();
            var completosTexto = compUpper === "COMPLETOS"
                ? "já em casa"
                : (fmtData(p.completos_em) + (p.classe_mes === "risco" ? " (RISCO)" : ""));
            var pcpDataTexto = p.data_programada
                ? ("PCP: " + fmtData(p.data_programada) + (p.n_alteracoes > 0 ? " (" + p.n_alteracoes + "x)" : ""))
                : "Não programado";
            var etapaUpper = String(p.etapa_producao || "").toUpperCase();
            var etapaState = etapaUpper.indexOf("APONTADO") >= 0
                ? "Success"
                : (etapaUpper.indexOf("PRODU") >= 0 || etapaUpper.indexOf("PESAG") >= 0 || etapaUpper.indexOf("SEPARA") >= 0 ? "Information" : "None");

            var valorTxt = fmtReais(p.valor || 0);
            if (p.valor_estimado) {
                valorTxt = (p.valor_estimado.preco ? fmtReais(p.valor) + " (EST.)" : "SEM PREÇO");
            }

            var sitPrincipal = p.situacao_tela || p.situacao || "";
            var alertaLoteTexto = "";
            var alertaLoteState = "None";
            if (p.alerta_vencimento === "PERDA") {
                alertaLoteTexto = "LOTE PERDE";
                alertaLoteState = "Error";
            } else if (p.alerta_vencimento === "VENCE" || (p.insumos_vencer && p.insumos_vencer.length)) {
                alertaLoteTexto = "LOTE VENCE (30d)";
                alertaLoteState = "Warning";
            }

            var insumosDetalhe = (p.insumos || []).map(function (ins) {
                var como = "atendido";
                if (Number(ins.falta) > 0) {
                    var acoes = ["falta " + fmtNum(ins.falta) + " " + (ins.um || "")];
                    var ehLip = String(mapaDono[ins.codigo] || "").toUpperCase() === "LIPSON" || String(ins.codigo || "").indexOf("@LB") > 0 || String(ins.codigo || "").indexOf("@LA") > 0;
                    if (ehLip) { acoes.push("[LIPSON]"); }
                    if (Number(ins.pc_cobre) > 0) { acoes.push("antecipar " + fmtNum(ins.pc_cobre)); }
                    if (Number(ins.comprar) > 0) { acoes.push("comprar " + fmtNum(ins.comprar)); }
                    como = acoes.join(" · ");
                }
                var sepIns = separarCodigoDeposito(ins.codigo);
                return Object.assign({}, ins, {
                    _codItem: sepIns.item,
                    _deposito: sepIns.deposito,
                    _descLimpa: descLimpa(ins.descricao),
                    _consumoFmt: fmtNum(ins.necessidade) + " " + (ins.um || ""),
                    _saldoAntesDepois: fmtNum(ins.saldo_antes) + " → " + fmtNum(ins.saldo_apos),
                    _comoResolver: como,
                    _chegaFmt: String(ins.chega_em || "").toUpperCase() === "EM CASA" ? "em casa" : fmtData(ins.chega_em),
                    _state: Number(ins.falta) > 0 ? "Error" : estadoSituacao(ins.situacao)
                });
            });

            return Object.assign({}, p, {
                _classeMat: classeMaterialLinha(p),
                _pedidoCurto: pedCurto(p.pedido_cliente),
                _produtoLimpo: String(p.produto || "").replace(/^\[[^\]]*\]\s*/, ""),
                _qtdFmt: fmtInt(p.quantidade),
                _entregaPdvFmt: fmtData(p.entrega_pdv),
                _entregaConsFmt: fmtData(p.entrega_considerada),
                _insumosAteFmt: fmtData(p.insumos_ate),
                _previsaoFmt: fmtData(p.previsao),
                _dataManualFmt: p.data_programada ? ("🔒 " + (p.data_manual ? fmtData(p.data_manual) : "travada")) : (p.data_manual ? fmtData(p.data_manual) : "—"),
                _completosTexto: completosTexto,
                _completosState: compUpper === "COMPLETOS" ? "Success" : (p.classe_mes === "risco" ? "Error" : "None"),
                _pcpDataTexto: pcpDataTexto,
                _etapaState: etapaState,
                _valorFmt: valorTxt,
                _sitPrincipal: sitPrincipal,
                _alertaLoteTexto: alertaLoteTexto,
                _alertaLoteState: alertaLoteState,
                _state: estadoSituacao(p.situacao),
                _insumosDetalhe: insumosDetalhe
            });
        });

        // KPIs de Valor em R$ (idênticos ao Painel.tsx linhas 91-105)
        var temValor = painel.some(function (p) { return Number(p.valor) > 0; });
        var somaVal = function (cl) {
            return painel.filter(function (p) { return !cl || p._classeMat === cl; })
                .reduce(function (a, p) { return a + (Number(p.valor) || 0); }, 0);
        };
        var totVal = somaVal("");
        var pctStr = function (v) { return totVal > 0 ? (Math.round((v / totVal) * 100) + "% da carteira") : ""; };
        var kpisValor = {
            temValor: temValor,
            totalFmt: fmtReaisCurto(totVal),
            completoFmt: fmtReaisCurto(somaVal("completo")),
            completoPct: pctStr(somaVal("completo")),
            aguardaFmt: fmtReaisCurto(somaVal("aguarda_pc")),
            aguardaPct: pctStr(somaVal("aguarda_pc")),
            riscoFmt: fmtReaisCurto(somaVal("risco")),
            riscoPct: pctStr(somaVal("risco")),
            comprarFmt: fmtReaisCurto(somaVal("comprar")),
            comprarPct: pctStr(somaVal("comprar")),
            foraFmt: fmtReaisCurto(somaVal("fora"))
        };

        // Opções de filtro do Painel de Pedidos
        var setClis = {}, setPeds = {}, setMeses = {};
        painel.forEach(function (p) {
            if (p.cliente) { setClis[p.cliente] = true; }
            if (p.pedido_cliente) { setPeds[p.pedido_cliente] = true; }
            if (p.entrega_considerada) { setMeses[String(p.entrega_considerada).slice(0, 7)] = true; }
        });
        var opcoesFiltroPainel = {
            clientes: [{ key: "", text: "Todos os clientes" }].concat(Object.keys(setClis).sort().map(function (c) { return { key: c, text: c }; })),
            pedidos: [{ key: "", text: "Todos os pedidos" }].concat(Object.keys(setPeds).sort().map(function (k) { return { key: k, text: "Pedido " + pedCurto(k) }; })),
            meses: [{ key: "", text: "Todos os meses" }].concat(Object.keys(setMeses).sort().map(function (m) { return { key: m, text: rotMes(m) }; }))
        };

        var dtBaseIso = (dados.importacao && dados.importacao.data_base) ? String(dados.importacao.data_base).slice(0, 10) : "";
        var setDonos = {};
        var insumos = (dados.insumos || []).map(function (i) {
            if (i.dono) { setDonos[i.dono] = true; }
            var sep = separarCodigoDeposito(i.codigo);
            var sitTela = situacaoInsumoTela(i);
            var bPedirVencido = !!(i.pedir_ate && dtBaseIso && String(i.pedir_ate).slice(0, 10) < dtBaseIso);
            var bClienteEnvia = clienteEnvia(i);
            var sobraNum = Number(i.sobra || 0);
            var sobraBadge = i.alerta_excesso ? (i.alerta_grave ? "EXCESSO" : "SOBRA") : "";
            var sobraState = i.alerta_excesso ? (i.alerta_grave ? "Error" : "Warning") : "None";
            var sobraDetalhe = i.alerta_excesso ? ("+" + fmtNum(sobraNum) + " " + (i.um || "")) : "—";
            var ltTexto = (i.lead_time === null || i.lead_time === undefined) ? "sem LT" : (i.lead_time + "d");
            return Object.assign({}, i, {
                _codItem: sep.item,
                _deposito: sep.deposito,
                _descLimpa: descLimpa(i.descricao),
                _sitTela: sitTela,
                _proximaAcao: proximaAcaoInsumo(i),
                _clienteEnvia: bClienteEnvia,
                _pedirVencido: bPedirVencido,
                _sobraBadge: sobraBadge,
                _sobraState: sobraState,
                _sobraDetalhe: sobraDetalhe,
                _ltTexto: ltTexto,
                _semLT: (i.lead_time === null || i.lead_time === undefined),
                _faltaFmt: Number(i.falta_nas_datas) ? fmtNum(i.falta_nas_datas) : "—",
                _dispFmt: fmtNum(i.disponivel),
                _pcsFmt: fmtNum(i.pedidos_abertos),
                _necFmt: fmtNum(i.necessidade_total),
                _saldoFmt: fmtNum(i.saldo_final),
                _comprarFmt: Number(i.comprar_total) > 0 ? fmtNum(i.comprar_total) : "—",
                _precisaFmt: fmtData(i.precisa_ate),
                _pedirFmt: fmtData(i.pedir_ate),
                _state: estadoSituacao(sitTela)
            });
        });

        var donosOrdenados = Object.keys(setDonos).sort(function (a, b) {
            if (a === "LIPSON") { return -1; }
            if (b === "LIPSON") { return 1; }
            return a.localeCompare(b);
        });
        var opcoesDonoInsumos = [{ key: "", text: "Todos os donos do estoque" }].concat(
            donosOrdenados.map(function (d) {
                return { key: d, text: d === "LIPSON" ? "LIPSON (estoque Lipson)" : d };
            })
        );
        var kpisInsumos = calcularKpisInsumos(insumos, false, "");

        var mapPc = function (pc) {
            var sepPc = separarCodigoDeposito(pc.codigo);
            return Object.assign({}, pc, {
                _codItem: sepPc.item,
                _deposito: sepPc.deposito,
                _descLimpa: descLimpa(pc.descricao),
                _dataFmt: fmtData(pc.data),
                _dataOrigFmt: fmtData(pc.data_original),
                _qtdFmt: fmtNum(pc.quantidade),
                _state: (pc.dias_atraso && pc.dias_atraso > 0) ? "Error" : "Success"
            });
        };
        var pedidosTodos = ((dados.pedidos && dados.pedidos.todos) || []).map(mapPc);
        var pedidosAtrasados = ((dados.pedidos && dados.pedidos.atrasados) || []).map(mapPc);

        // Alertas do Painel e Visão Geral
        var alertasPainel = [];
        var semLT = insumos.filter(function (i) { return !i.ignorado && (i.lead_time === null || i.lead_time === undefined) && Number(i.falta_nas_datas) < 0; });
        if (semLT.length > 0) {
            alertasPainel.push({ texto: semLT.length + " insumo(s) com falta estão sem Lead Time — PAs dependentes aparecem SEM PREVISÃO.", tipo: "Warning" });
        }
        var comVencer = painel.filter(function (p) { return p.insumos_vencer && p.insumos_vencer.length > 0; });
        if (comVencer.length > 0) {
            var nPerda = comVencer.filter(function (p) { return p.alerta_vencimento === "PERDA"; }).length;
            alertasPainel.push({
                texto: comVencer.length + " PA(s) usam insumo que vence nos próximos 30 dias" + (nPerda ? (" (" + nPerda + " com PERDA antes do uso)") : "") + ". Abra [+] Detalhes na linha.",
                tipo: nPerda ? "Error" : "Warning"
            });
        }

        // Visão Geral (Resumo por mês e Top críticos)
        var semPrev = painel.filter(function (p) {
            var s = String(p.situacao || "");
            return s.indexOf("SEM PREVISÃO") >= 0 || s === "SEM DATA";
        }).length;
        var atrasados = painel.filter(function (p) { return (p.atraso || 0) > 0; });
        var atrasoMedio = atrasados.length
            ? Math.round(atrasados.reduce(function (acc, p) { return acc + (p.atraso || 0); }, 0) / atrasados.length)
            : 0;

        var mapaMes = {};
        painel.forEach(function (p) {
            var m = p.entrega_considerada ? String(p.entrega_considerada).slice(0, 7) : "sem data";
            if (!mapaMes[m]) { mapaMes[m] = []; }
            mapaMes[m].push(p);
        });
        var porMes = Object.keys(mapaMes).sort().map(function (m) {
            var ls = mapaMes[m];
            var unid = ls.reduce(function (a, x) { return a + (Number(x.quantidade) || 0); }, 0);
            var val = ls.reduce(function (a, x) { return a + (Number(x.valor) || 0); }, 0);
            var comp = ls.filter(function (x) { return x._classeMat === "completo"; });
            var valComp = comp.reduce(function (a, x) { return a + (Number(x.valor) || 0); }, 0);
            var noPrazo = ls.filter(function (x) { return x.situacao === "NO PRAZO"; }).length;
            var atrasam = ls.filter(function (x) { return (x.atraso || 0) > 0; }).length;
            var maiorAtr = ls.reduce(function (a, x) { return Math.max(a, Number(x.atraso) || 0); }, 0);
            return {
                mes: m,
                rotulo: rotMes(m),
                linhas: ls.length,
                unidadesFmt: fmtInt(unid),
                valorFmt: fmtReaisCurto(val),
                valorCompletoFmt: fmtReaisCurto(valComp),
                linhasCompletas: comp.length,
                noPrazo: noPrazo,
                atrasam: atrasam,
                maiorAtraso: maiorAtr || "—"
            };
        });

        var criticos = insumos.filter(function (i) { return !i.ignorado && Number(i.falta_nas_datas) < 0; })
            .sort(function (a, b) { return Number(a.falta_nas_datas) - Number(b.falta_nas_datas); })
            .slice(0, 15);

        var pendentesFmt = (dados.pendentes || []).map(function (pd) {
            return Object.assign({}, pd, {
                _entregaAntFmt: fmtData(pd.entrega_antiga),
                _entregaNovaFmt: fmtData(pd.entrega_nova)
            });
        });

        var impactoLinhas = ((dados.impacto && dados.impacto.linhas) || []).map(function (il) {
            return Object.assign({}, il, {
                _entregaFmt: fmtData(il.entrega),
                _prevAntesFmt: fmtData(il.previsao_antes),
                _prevDepoisFmt: fmtData(il.previsao_depois),
                _state: estadoSituacao(il.efeito)
            });
        });

        var dtBase = (dados.importacao && dados.importacao.data_base) ? fmtData(dados.importacao.data_base) : "—";
        return {
            temCarteira: true,
            todosClientes: !!dados.todos,
            importacaoId: dados.importacao ? dados.importacao.id : null,
            importacaoInfo: dados.importacao || {},
            resumoCarteiraTexto: "Carteira de " + dtBase + " · " + (dados.kpis.pas || 0) + " PAs",
            kpis: dados.kpis,
            kpisValor: kpisValor,
            alertasPainel: alertasPainel,
            painel: painel,
            painelFiltrado: painel,
            opcoesFiltroPainel: opcoesFiltroPainel,
            insumos: insumos,
            insumosFiltrados: insumos,
            kpisInsumos: kpisInsumos,
            opcoesDonoInsumos: opcoesDonoInsumos,
            pedidosCarteira: pedidosTodos,
            pedidosAtrasados: pedidosAtrasados,
            pendentes: pendentesFmt,
            impactoLinhas: impactoLinhas,
            impactoResumo: ((dados.impacto && dados.impacto.resumo) || []).map(function (t) { return { texto: t }; }),
            visaoGeral: {
                alertas: alertasPainel,
                semPrev: semPrev,
                atrasoMedio: atrasoMedio,
                porMes: porMes,
                criticos: criticos
            }
        };
    }

    function gerarMensagensPorPedido(painel, nomeCliente, dataBaseIso) {
        var grupos = {};
        (painel || []).forEach(function (p) {
            var k = p.pedido_cliente || "sem pedido";
            if (!grupos[k]) { grupos[k] = []; }
            grupos[k].push(p);
        });
        return Object.keys(grupos).sort().map(function (k) {
            var ls = grupos[k];
            var ok = ls.filter(function (p) {
                return p.situacao === "NO PRAZO" || ["PRODUZIDO", "PRODUZINDO"].indexOf(p.situacao) >= 0;
            }).length;
            var cab = "Pedido " + pedCurto(k) + " — " + (nomeCliente || "") + " — posição em " + fmtData(dataBaseIso);
            var sub = ls.length + " item(ns): " + ok + " no prazo/produção e " + (ls.length - ok) + " com nova previsão.";
            var itens = ls.map(function (p) { return "• " + (p.mensagem || ""); }).join("\n");
            return {
                pedido: pedCurto(k),
                texto: [cab, sub, "", itens].join("\n")
            };
        });
    }

    function criarEstadoInicial() {
        return {
            abaAtual: "painel",
            usuario: null,
            perfilRotulo: "",
            menu: permissoesMenu(null),
            motivosPV: MOTIVOS_PV.map(function (m) { return { key: m, text: m }; }),
            clientes: [],
            clientesMenu: [],
            clienteSelecionado: null,
            todosClientes: false,
            resumoCarteiraTexto: "",
            temCarteira: false,
            importacaoId: null,
            importacaoInfo: {},
            simulacao: { ativa: false, mudancas: [] },

            // Painel de Pedidos & Carteira
            kpis: { pas: 0, no_prazo: 0, atrasam_aguardam_pc: 0, falta_comprar: 0, produzidos: 0, priorizados: 0, insumos: 0, insumos_com_falta: 0, pcs_atrasados: 0 },
            kpisValor: { temValor: false, totalFmt: "R$ 0", completoFmt: "R$ 0", completoPct: "", aguardaFmt: "R$ 0", aguardaPct: "", riscoFmt: "R$ 0", comprarFmt: "R$ 0", comprarPct: "", foraFmt: "R$ 0" },
            alertasPainel: [],
            painel: [],
            painelFiltrado: [],
            opcoesFiltroPainel: { clientes: [], pedidos: [], meses: [] },
            filtroPainel: { busca: "", grupo: "todos", cliente: "", pedido: "", mes: "", soPriorizados: false, verMaisColunas: false },
            pendentes: [],
            detalhePA: null,
            mensagensPedidos: [],
            dataPvForm: { cliente_id: null, pa: "", produto: "", pedido: "", ped_lipson: "", entrega_pdv: "", ocorrencia: 1, nova_data: "", motivo: MOTIVOS_PV[0], observacao: "" },

            // Visão Geral & Resumo Mensal
            visaoGeral: { alertas: [], semPrev: 0, atrasoMedio: 0, porMes: [], criticos: [] },
            resumoMensalDados: { base: "necessidade", valor: "necessidade", busca: "", mesesTexto: "", linhas: [], linhasFiltradas: [] },

            // Insumos, Pedidos de Compra e Extrato
            insumos: [],
            insumosFiltrados: [],
            kpisInsumos: { todos: 0, falta: 0, comprar: 0, enviar: 0, antecipar: 0, urgente: 0, excesso: 0 },
            opcoesDonoInsumos: [{ key: "", text: "Todos os donos do estoque" }],
            filtroInsumos: { busca: "", grupo: "todos", dono: "", verIgnorados: false, verMaisColunas: false },
            pedidosCarteira: [],
            pedidosAtrasados: [],
            ajustesPC: [],
            novoAjustePC: { codigo: "", numero: "", quantidade: "", data: "", observacao: "" },
            extratoDados: { codigoSelecionado: "", saldo_inicial: 0, insumo: {}, movimentos: [], pedidos: [] },

            // Simulador, Sugestões & Comparação
            impactoLinhas: [],
            impactoResumo: [],
            simularDados: {
                sugestoes: [],
                historicoImp: [],
                compDe: "",
                compPara: "",
                comparacaoResumo: []
            },

            // Visão do Gestor
            gestorDados: { clientes: [], meses: [] },

            // Sincronização SAP HANA
            sapConfig: {},
            sapHistorico: [],
            sapProgresso: { rodando: false, percentual: 0, etapa: "", segundos: 0, ok: null, mensagem: "" }
        };
    }

    return {
        criarEstadoInicial: criarEstadoInicial,
        fmtData: fmtData,
        fmtNum: fmtNum,
        fmtInt: fmtInt,
        fmtReais: fmtReais,
        fmtReaisCurto: fmtReaisCurto,
        pedCurto: pedCurto,
        codItem: codItem,
        codDeposito: codDeposito,
        separarCodigoDeposito: separarCodigoDeposito,
        descLimpa: descLimpa,
        clienteEnvia: clienteEnvia,
        calcularKpisInsumos: calcularKpisInsumos,
        rotMes: rotMes,
        estadoSituacao: estadoSituacao,
        rotuloPerfil: function (p) { return PERFIS_ROTULO[p] || p || ""; },
        permissoesMenu: permissoesMenu,
        montarClientesMenu: montarClientesMenu,
        processarCarteiraAtual: processarCarteiraAtual,
        gerarMensagensPorPedido: gerarMensagensPorPedido,
        baixarUrl: baixarUrl,

        // Autenticação
        login: function (login, senha) {
            return request("/api/login", { method: "POST", body: JSON.stringify({ login: login, senha: senha }) });
        },
        logout: function () { return request("/api/logout", { method: "POST" }); },
        me: function () { return request("/api/me"); },
        trocarSenha: function (atual, nova) {
            return request("/api/me/senha", { method: "POST", body: JSON.stringify({ atual: atual, nova: nova }) });
        },

        // Carteira & Painel de Pedidos
        obterAtualCliente: function (cid) { return request("/api/clientes/" + cid + "/atual"); },
        salvarDecisaoPainel: function (cid, corpo) {
            return request("/api/clientes/" + cid + "/decisoes", { method: "PUT", body: JSON.stringify(corpo) });
        },
        resolverDecisaoPendente: function (cid, did, acao, entregaNova) {
            return request("/api/clientes/" + cid + "/decisoes/" + did + "/resolver", {
                method: "POST",
                body: JSON.stringify({ acao: acao, entrega_nova: entregaNova || null })
            });
        },
        alterarDataPV: function (cid, corpo) {
            return request("/api/clientes/" + cid + "/pedido-venda/data", { method: "POST", body: JSON.stringify(corpo) });
        },

        // Resumo Mensal, Extrato e Ajustes de PC
        obterResumoMensal: function (iid, base, valor) {
            return request("/api/importacoes/" + iid + "/resumo-mensal?base=" + encodeURIComponent(base || "necessidade") + "&valor=" + encodeURIComponent(valor || "necessidade"));
        },
        obterExtratoInsumo: function (iid, codigo) {
            return request("/api/importacoes/" + iid + "/extrato/" + encodeURIComponent(codigo));
        },
        listarAjustesPC: function (cid) { return request("/api/clientes/" + cid + "/ajustes-pc"); },
        salvarAjustePC: function (cid, corpo) {
            return request("/api/clientes/" + cid + "/ajustes-pc", { method: "POST", body: JSON.stringify(corpo) });
        },
        excluirAjustePC: function (cid, aid) {
            return request("/api/clientes/" + cid + "/ajustes-pc/" + aid, { method: "DELETE" });
        },

        // Simulação, Sugestões e Comparação
        obterSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao"); },
        iniciarSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao", { method: "POST", body: "{}" }); },
        gravarSimulacao: function (cid, extra) {
            return request("/api/clientes/" + cid + "/simulacao/gravar", { method: "POST", body: JSON.stringify(extra || {}) });
        },
        descartarSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao", { method: "DELETE" }); },
        obterSugestoesCarteira: function (iid) { return request("/api/importacoes/" + iid + "/sugestoes"); },
        obterHistoricoCliente: function (cid) { return request("/api/clientes/" + cid + "/historico"); },
        compararImportacoes: function (cid, deId, paraId) {
            return request("/api/clientes/" + cid + "/comparar?de=" + encodeURIComponent(deId) + "&para=" + encodeURIComponent(paraId));
        },

        // Visão do Gestor
        obterGestorResumo: function () { return request("/api/gestor/resumo"); },

        // Sincronização SAP HANA
        obterSapConfig: function () { return request("/api/admin/sap"); },
        obterProgressoSap: function () { return request("/api/admin/sap/progresso"); },
        testarSap: function () { return request("/api/admin/sap/testar", { method: "POST" }); },
        buscarSapAgora: function (motivo) {
            return request("/api/admin/sap/sincronizar", {
                method: "POST",
                body: JSON.stringify({ assincrono: true, motivo: motivo || "" })
            });
        }
    };
})();
