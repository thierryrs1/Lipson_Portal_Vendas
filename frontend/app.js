/**
 * Orquestrador completo do Portal de Vendas & PCP - SPS (SAP UI5 Bootstrap).
 * Centraliza TODA a lógica de comunicação HTTP, formatação, agregações, permissões por perfil,
 * downloads, Modo Simulação, Glossário e monitoramento da carga SAP HANA / Service Layer.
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
        CUSTOS: "Custos (preços)"
    };

    var TELAS_COMERCIAL = [
        "avisos", "faturamento", "pedidos", "posso-atender", "pos-cliente",
        "estoque-disponivel", "gestor", "gerencial", "geral", "resumo-cliente",
        "painel", "resumo", "insumos", "extrato", "insumos-lipson", "glossario"
    ];

    var TELAS_CUSTOS = ["precos-custos", "glossario"];

    var MESES_CURTOS = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"];

    var GLOSSARIO = [
        { grupo: "Carteira e pedidos", termo: "Minhas tarefas", onde: "Hoje -> Minhas tarefas", descricao: "O que você precisa fazer, com dono. O portal cria automaticamente a cada carga (PC atrasado, programação vencida, cobrar envio do cliente) e permite criar tarefas próprias com Feito / Adiar / Passar." },
        { grupo: "Carteira e pedidos", termo: "Central de Avisos", onde: "Hoje -> Central de Avisos", descricao: "Informação relevante da carteira: reprogramações do PCP, mudança que impactou pedidos, lotes vencendo e mudanças da última carga SAP." },
        { grupo: "Carteira e pedidos", termo: "Carteira / PA / PV", onde: "Painel de Pedidos", descricao: "Carteira = todos os pedidos de venda (PV) em aberto. PA = Produto Acabado vendido ao cliente. Cada linha do painel representa um PA dentro de um PV." },
        { grupo: "Carteira e pedidos", termo: "Entrega pedida x Previsão", onde: "Painel de Pedidos", descricao: "Entrega pedida é a data solicitada pelo cliente; Previsão é a data calculada pelo motor MRP considerando estoque, chegada de PCs e prazo de produção." },
        { grupo: "Carteira e pedidos", termo: "Posição na fila", onde: "Painel / Extrato", descricao: "Ordem em que a carteira recebe o material disponível: 1º programados pelo PCP, 2º prioridade geral, depois data de necessidade e prioridade interna do cliente." },
        { grupo: "Carteira e pedidos", termo: "Resumo do cliente", onde: "Clientes -> Resumo do cliente", descricao: "Visão consolidada de um cliente: atrasos e motivos, PCs atrasados, falta comprar, material do cliente pendente, reprogramações e lotes a vencer." },
        { grupo: "Situação do material", termo: "Linha protegida (R8)", onde: "Painel / Extrato", descricao: "Linha que já estava com material completo na carga anterior: pedidos novos de outro cliente que entraram depois não tomam o material dela." },
        { grupo: "Situação do material", termo: "Livre na data", onde: "Estoque disponível", descricao: "Menor saldo projetado do insumo daquela data em diante (estoque + PCs - consumo dos pedidos firmes)." },
        { grupo: "Situação do material", termo: "Posso atender? (pedidos novos)", onde: "Clientes -> Posso atender?", descricao: "Simula pedidos novos por PA/CNPJ/PO recalculando toda a carteira com as regras R1-R8 sem gravar nada até salvar o cenário ou enviar ao SAP." },
        { grupo: "Situação do material", termo: "Preço travado & Preços para Custos", onde: "Gestão -> Preços para Custos", descricao: "Vale a última NF do mesmo PA/CNPJ ou grupo na mesma UF (acima de R$ 1,00); quando não há NF no estado, Custos informa o preço da UF." },
        { grupo: "Situação do material", termo: "Material completo / Aguarda PC / Falta comprar", onde: "Visão Geral / Painel", descricao: "Material completo = todos os insumos em casa; Aguarda PC = coberto por pedido de compra; Falta comprar = exige nova compra (Lipson) ou envio do cliente." },
        { grupo: "Compras e insumos", termo: "PC / PC atrasado / Pedir até", onde: "Portal de Compras / Insumos", descricao: "PC = Pedido de Compra. PC atrasado = entrega já passou. Pedir até = data de necessidade menos o lead time do insumo (se já passou, fica URGENTE)." },
        { grupo: "Compras e insumos", termo: "Dono do estoque", onde: "Insumos e Compras", descricao: "LIPSON (matéria-prima comprada pela Lipson) ou nome do cliente (industrialização / estoque de terceiros)." },
        { grupo: "Compras e insumos", termo: "Saldo final & Sobra / Excesso", onde: "Insumos / Pedidos de compra", descricao: "Saldo final = disponível hoje + PCs abertos - necessidade total. Excesso = pedidos abertos superam toda a necessidade da carteira." },
        { grupo: "Produção (PCP)", termo: "Etapa da produção", onde: "Painel / Programação (PCP)", descricao: "SEM OP -> OP ABERTA -> PESAGEM -> SEPARAÇÃO -> PRODUÇÃO -> APONTADO (aguardando faturamento) -> faturado." },
        { grupo: "Produção (PCP)", termo: "Programar & Reprogramação", onde: "Produção -> Programação (PCP)", descricao: "Define início/fim da OP (e grava no Beas via BSL quando ativo). Reprogramações exigem motivo e entram nos indicadores de aderência e estabilidade." },
        { grupo: "Faturamento e indicadores", termo: "Curva ABC & OTIF", onde: "Faturamento / Painel Gerencial", descricao: "ABC classifica clientes por participação no faturamento (A até 80%, B até 95%, C restante). OTIF = entregas no prazo e na quantidade completa (meta 95%)." },
        { grupo: "Beas e chão de fábrica", termo: "Beas / APS / BSL / OEE", onde: "Programação (PCP) / Saúde do Beas", descricao: "Beas é o add-on industrial do SAP B1. O Portal é dono da data da OP via BSL (Beas Service Layer) e monitora eficiência, disponibilidade, OEE e Saúde do Beas." }
    ];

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

    function fmtReais(v) {
        if (v === null || v === undefined || v === "") { return "R$ 0,00"; }
        var n = Number(v);
        if (isNaN(n)) { return "R$ 0,00"; }
        return n.toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
    }

    function fmtFornecedor(v) {
        if (!v) { return "—"; }
        if (typeof v === "string") { return v; }
        return v.nome || v.codigo || v.cod || "—";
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
        if (s.indexOf("NO PRAZO") >= 0 || s === "OK" || s === "COMPLETO" || s === "PRODUZIDO" || s.indexOf("EM CASA") >= 0 || s === "FEITA") {
            return "Success";
        }
        if (s.indexOf("FALTA") >= 0 || s.indexOf("URGENTE") >= 0 || s.indexOf("ERRO") >= 0 || s.indexOf("ATRASAD") >= 0 || s.indexOf("PERDA") >= 0 || s === "ALTA") {
            return "Error";
        }
        if (s.indexOf("ATRASA") >= 0 || s.indexOf("AGUARDA") >= 0 || s.indexOf("COMPRAR") >= 0 || s.indexOf("RISCO") >= 0 || s.indexOf("VENCE") >= 0 || s === "MÉDIA" || s === "MEDIA") {
            return "Warning";
        }
        return "Information";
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
            throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
        }
        return data;
    }

    function baixarUrl(url, opcoesPost) {
        if (!opcoesPost) {
            window.open(url, "_blank");
            return Promise.resolve();
        }
        return fetch(url, Object.assign({ credentials: "include" }, opcoesPost)).then(function (r) {
            if (!r.ok) { throw new Error("Falha ao exportar arquivo (" + r.status + ")"); }
            return r.blob().then(function (blob) {
                var disp = r.headers.get("Content-Disposition") || "";
                var m = disp.match(/filename="?([^";]+)"?/i);
                var nome = (m && m[1]) ? m[1] : "exportacao.xlsx";
                var a = document.createElement("a");
                a.href = URL.createObjectURL(blob);
                a.download = nome;
                document.body.appendChild(a);
                a.click();
                a.remove();
            });
        });
    }

    function permissoesMenu(u) {
        var p = (u && u.perfil) || "CONSULTA";
        var nCli = (u && u.clientes && u.clientes.length) || 0;
        function pode(id, cfg) {
            if (p === "COMERCIAL" && TELAS_COMERCIAL.indexOf(id) < 0) { return false; }
            if (p === "CUSTOS" && TELAS_CUSTOS.indexOf(id) < 0) { return false; }
            if (cfg.admin && p !== "ADMIN") { return false; }
            if (cfg.adminPcp && ["ADMIN", "PCP"].indexOf(p) < 0) { return false; }
            if (cfg.gestor && ["ADMIN", "PCP", "GESTOR", "COMPRADOR"].indexOf(p) < 0 && nCli <= 1) { return false; }
            if (cfg.perfis && cfg.perfis.indexOf(p) < 0) { return false; }
            return true;
        }
        return {
            mostrarSeletorCliente: p !== "CUSTOS",
            podeEditar: ["CONSULTA", "COMPRADOR", "COMERCIAL", "CUSTOS"].indexOf(p) < 0,
            grupoClientesTitulo: ["PLANEJADOR", "COMERCIAL"].indexOf(p) >= 0 ? "Meus clientes" : "Clientes",
            avisos: pode("avisos", {}),
            pendencias: pode("pendencias", {}),
            resumoCliente: pode("resumo-cliente", {}),
            painel: pode("painel", {}),
            faturamento: pode("faturamento", {}),
            possoAtender: pode("posso-atender", {}),
            posCliente: pode("pos-cliente", {}),
            rastreio: pode("rastreio", {}),
            geral: pode("geral", {}),
            resumo: pode("resumo", {}),
            portalCompras: pode("portal-compras", { perfis: ["ADMIN", "GESTOR", "PCP", "COMPRADOR", "PLANEJADOR"] }),
            acoesCompra: pode("acoes-compra", {}),
            estoqueDisponivel: pode("estoque-disponivel", {}),
            insumos: pode("insumos", {}),
            pedidos: pode("pedidos", {}),
            extrato: pode("extrato", {}),
            semGiro: pode("sem-giro", { perfis: ["ADMIN", "GESTOR", "PCP", "COMPRADOR", "PLANEJADOR"] }),
            insumosLipson: pode("insumos-lipson", { perfis: ["ADMIN", "PCP", "GESTOR", "COMPRADOR", "PLANEJADOR", "COMERCIAL"] }),
            insumosVencer: pode("insumos-vencer", {}),
            programacao: pode("programacao", {}),
            materialProgramacao: pode("material-programacao", {}),
            mudancasPcp: pode("mudancas-pcp", {}),
            simulador: pode("simulador", {}),
            gestor: pode("gestor", { gestor: true }),
            gerencial: pode("gerencial", {}),
            precosCustos: pode("precos-custos", { perfis: ["ADMIN", "GESTOR", "CUSTOS"] }),
            importar: pode("importar", { perfis: ["ADMIN", "PCP", "GESTOR", "COMPRADOR", "PLANEJADOR"] }),
            cadastros: pode("cadastros", {}),
            validacao: pode("validacao", { adminPcp: true }),
            admin: pode("admin", { admin: true }),
            familias: pode("familias", { perfis: ["ADMIN", "GESTOR", "PCP"] }),
            glossario: pode("glossario", {}),
            conexaoSap: pode("conexao-sap", { admin: true })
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
                resumoCarteiraTexto: "Sem carteira importada",
                importacaoId: null,
                kpis: { pas: 0, no_prazo: 0, atrasam_aguardam_pc: 0, falta_comprar: 0, produzidos: 0, insumos: 0, insumos_com_falta: 0, pcs_atrasados: 0 },
                painel: [],
                insumos: [],
                pedidosCarteira: [],
                pendentes: [],
                visaoGeral: { alertas: [], semPrev: 0, atrasoMedio: 0, porMes: [], criticos: [] }
            };
        }
        var painel = (dados.painel || []).map(function (p) {
            return Object.assign({}, p, {
                _entregaFmt: fmtData(p.entrega_considerada || p.entrega_pdv),
                _previsaoFmt: fmtData(p.previsao),
                _valorFmt: fmtReais(p.valor || 0),
                _qtdFmt: fmtNum(p.quantidade, 0),
                _opsTexto: (p.ops && p.ops.length) ? p.ops.join(", ") : (p.etapa_producao || "—"),
                _state: estadoSituacao(p.situacao)
            });
        });

        var insumos = (dados.insumos || []).map(function (i) {
            return Object.assign({}, i, {
                _dispFmt: fmtNum(i.disponivel),
                _pcsFmt: fmtNum(i.pedidos_abertos),
                _necFmt: fmtNum(i.necessidade_total),
                _saldoFmt: fmtNum(i.saldo_final),
                _comprarFmt: fmtNum(i.comprar_total),
                _precisaFmt: fmtData(i.precisa_ate),
                _pedirFmt: fmtData(i.pedir_ate),
                _state: estadoSituacao(i.situacao)
            });
        });

        var pedidosTodos = ((dados.pedidos && dados.pedidos.todos) || []).map(function (pc) {
            return Object.assign({}, pc, {
                _dataFmt: fmtData(pc.data),
                _dataOrigFmt: fmtData(pc.data_original),
                _qtdFmt: fmtNum(pc.quantidade),
                _state: (pc.dias_atraso && pc.dias_atraso > 0) ? "Error" : "Success"
            });
        });

        // Cálculos da Visão Geral (idênticos a VisaoGeral.tsx)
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
            var comp = ls.filter(function (x) { return x.material_em_casa || x.classe_mes === "completo"; });
            var valComp = comp.reduce(function (a, x) { return a + (Number(x.valor) || 0); }, 0);
            var noPrazo = ls.filter(function (x) { return x.situacao === "NO PRAZO"; }).length;
            var atrasam = ls.filter(function (x) { return (x.atraso || 0) > 0; }).length;
            var maiorAtr = ls.reduce(function (a, x) { return Math.max(a, Number(x.atraso) || 0); }, 0);
            return {
                mes: m,
                rotulo: rotMes(m),
                linhas: ls.length,
                unidadesFmt: fmtNum(unid, 0),
                valorFmt: fmtReais(val),
                valorCompletoFmt: fmtReais(valComp),
                linhasCompletas: comp.length,
                noPrazo: noPrazo,
                atrasam: atrasam,
                maiorAtraso: maiorAtr || "—"
            };
        });

        var criticos = insumos.filter(function (i) { return !i.ignorado && Number(i.falta_nas_datas) < 0; })
            .sort(function (a, b) { return Number(a.falta_nas_datas) - Number(b.falta_nas_datas); })
            .slice(0, 15);

        var alertas = [];
        var semLT = insumos.filter(function (i) { return !i.ignorado && (i.lead_time === null || i.lead_time === undefined) && Number(i.falta_nas_datas) < 0; });
        if (semLT.length > 0) {
            alertas.push({ texto: semLT.length + " insumo(s) com falta estão sem Lead Time cadastrado.", tipo: "Warning", rota: "cadastros" });
        }
        if ((dados.pendentes || []).length > 0) {
            alertas.push({ texto: dados.pendentes.length + " decisão(ões) pendente(s) de confirmação no Painel.", tipo: "Warning", rota: "painel" });
        }
        if (dados.kpis.pcs_atrasados > 0) {
            alertas.push({ texto: dados.kpis.pcs_atrasados + " pedido(s) de compra atrasado(s) para cobrar dos fornecedores.", tipo: "Error", rota: "pedidos" });
        }

        var dtBase = (dados.importacao && dados.importacao.data_base) ? fmtData(dados.importacao.data_base) : "—";
        return {
            temCarteira: true,
            importacaoId: dados.importacao ? dados.importacao.id : null,
            importacaoInfo: dados.importacao || {},
            resumoCarteiraTexto: "Carteira de " + dtBase + " · " + (dados.kpis.pas || 0) + " PAs",
            kpis: dados.kpis,
            painel: painel,
            painelFiltrado: painel,
            insumos: insumos,
            insumosFiltrados: insumos,
            pedidosCarteira: pedidosTodos,
            pendentes: dados.pendentes || [],
            impacto: dados.impacto || { resumo: [], linhas: [] },
            visaoGeral: {
                alertas: alertas,
                semPrev: semPrev,
                atrasoMedio: atrasoMedio,
                porMes: porMes,
                criticos: criticos
            }
        };
    }

    function criarEstadoInicial() {
        return {
            abaAtual: "portal-compras",
            usuario: null,
            perfilRotulo: "",
            menu: permissoesMenu(null),
            clientes: [],
            clientesMenu: [],
            clienteSelecionado: null,
            resumoCarteiraTexto: "",
            temCarteira: false,
            importacaoId: null,
            importacaoInfo: {},
            contagemAvisos: { nao_lidos: 0, info_nao_lidos: 0, tarefas: 0 },
            simulacao: { ativa: false, mudancas: [] },

            // Carteira atual (Visão Geral, Painel, Insumos, PCs)
            kpis: { pas: 0, no_prazo: 0, atrasam_aguardam_pc: 0, falta_comprar: 0, produzidos: 0, insumos: 0, insumos_com_falta: 0, pcs_atrasados: 0 },
            visaoGeral: { alertas: [], semPrev: 0, atrasoMedio: 0, porMes: [], criticos: [] },
            painel: [],
            painelFiltrado: [],
            filtroPainelBusca: "",
            filtroPainelSit: "TODOS",
            pendentes: [],
            decisaoForm: { pa: "", pedido: "", entrega_pdv: "", ocorrencia: 1, prioridade: "", data_manual: "", observacao: "", motivo: "Prioridade do cliente" },

            insumos: [],
            insumosFiltrados: [],
            filtroInsumosBusca: "",
            filtroInsumosSoFalta: false,

            // 1. Hoje
            avisosDados: { avisos: [], info_nao_lidos: 0 },
            tarefasDados: { abertas: [], adiadas: [], passadas: [], feitas: [], usuarios: [] },
            novaTarefa: { titulo: "", descricao: "", cliente: "", referencia: "", prazo: "" },

            // 2. Clientes
            resumoClienteDados: { kpisLista: [], eventos: [], linhas: [], dias: "30" },
            faturamentoDados: { mes_atual: "", previsto_mes_carteira: 0, totalFaturadoFmt: "R$ 0,00", totalApontadoFmt: "R$ 0,00", notas: [], apontado: [] },
            possoAtenderDados: {
                catalogo: { pas: [], grupos: [], cnpjsPlanos: [], fabricas: [{ id: "A", nome: "Fábrica A" }, { id: "B", nome: "Fábrica B" }] },
                form: { nome: "", cod_cli: "", grupo: "", po: "", pa: "", quantidade: "", entrega: "", filial: "B", observacao: "" },
                resultado: { linhas: [], pioraram: [], melhoraram: [] },
                cenarios: []
            },
            posClienteDados: { pos: [], form: { grupo: "", po: "", pa: "", volume: "" } },
            rastreioDados: { q: "", dias: "30", total: 0, itens: [] },
            resumoMensalDados: { base: "necessidade", valor: "necessidade", mesesTexto: "", linhas: [] },

            // 3. Materiais e Compras
            portalComprasDados: {
                hoje: { faca_hoje: [], cobrar: [], antecipar: [] },
                sugestoes: [],
                carrinho: { itens: [], total: 0 },
                pedidos: [],
                fornecedores: [],
                regras: { regras: [], parametros: {} },
                rfa: { donos: [], problemas: [], unidades_venda: [] }
            },
            acoesCompraDados: { acoes: [], motivos: [] },
            estoqueDispDados: { data: "", itens: [], lotes: [] },
            pedidosCompraDados: { carteira: [], todosSap: [], excesso: [], ajustes: [], novoAjuste: { codigo: "", numero: "", quantidade: "", data: "", observacao: "" } },
            extratoDados: { codigoSelecionado: "", saldo_inicial: 0, insumo: {}, movimentos: [], pedidos: [] },
            semGiroDados: { ate: "", dono: "", donos: [], resumo: { itens: 0, valorFmt: "R$ 0,00" }, itens: [] },
            insumosLipsonDados: { lipson: [], cliente: [], fornecedores: [], sobras: [], excesso: [], desempenho: [] },
            insumosVencerDados: { dias: 30, perdaTotalFmt: "R$ 0,00", itens: [] },

            // 4. Produção (PCP)
            pcpDados: {
                linhas: [],
                formProg: { cliente_id: null, pa: "", pedido: "", entrega_pdv: "", ocorrencia: 1, data_programada: "", motivo: "Programação PCP", observacao: "" },
                sugestoes: [],
                acompanhamento: [],
                capacidade: [],
                semana: { semana_atual: "", serie: [] },
                chao: { recursos: [], paradas: [], aderencia: [] },
                saudeBeas: { total: 0, altas: 0, itens: [] }
            },
            materialProgDados: { linhas: [], media_espera: 0, perdas: [] },
            mudancasPcpDados: { dias: "30", mudancas: [] },

            // 5. Simular
            simularDados: {
                sugestoes: [],
                impactosGlobal: { pioraram: 0, melhoraram: 0, priorizados: 0, programados: 0, linhas: [] },
                impactosHistorico: [],
                historicoImp: [],
                compDe: "",
                compPara: "",
                comparacao: { resumo: [], pdv: [], pcs: [] }
            },

            // 6. Gestão
            gestorDados: { clientes: [], meses: [] },
            gerencialDados: { indicadores: [], otif: [], linhasBi: [], faturados: [], metaPadrao: 0 },
            precosCustosDados: { pendentes: [], historico: [], form: { pa: "", uf: "", grupo: "", preco: "", observacao: "" } },

            // 7. Cadastros e Dados
            importarDados: { historico: [], conferencia: null },
            cadastrosDados: { busca: "", filtro: "todos", itens: [], itensFiltrados: [] },
            validacaoDados: { carga: {}, conferenciaAuto: { conferencias: 0, n_achados: 0, achados: [] }, saude: { falhas: [], compra_liberada: true }, codigoBalanco: "" },
            adminDados: {
                clientes: [],
                usuarios: [],
                formCli: { id: null, nome: "", grupo_economico: "", lt_producao_padrao: 32, ativo: true },
                formUsu: { id: null, nome: "", login: "", senha: "", perfil: "PLANEJADOR", email: "", codigo_sap: "", acesso_geral: false, ativo: true }
            },
            familiasDados: { n_pas: 0, familias: [], valores: [], sugestoes: [], formEq: { campo: "familia", valor_sap: "", padrao: "" } },
            glossarioDados: { busca: "", itens: GLOSSARIO, filtrados: GLOSSARIO },
            sapConfig: {},
            sapHistorico: [],
            sapProgresso: { rodando: false, percentual: 0, etapa: "", segundos: 0, ok: null, mensagem: "" },
            emailConfig: { config: { ativo: false, servidor: "", porta: 587, seguranca: "TLS", usuario: "", remetente: "", hora: "07:30", assunto: "" }, usuarios: [], ultimo_envio: "" },
            senhaForm: { atual: "", nova: "" }
        };
    }

    return {
        criarEstadoInicial: criarEstadoInicial,
        fmtData: fmtData,
        fmtNum: fmtNum,
        fmtReais: fmtReais,
        fmtFornecedor: fmtFornecedor,
        rotMes: rotMes,
        estadoSituacao: estadoSituacao,
        rotuloPerfil: function (p) { return PERFIS_ROTULO[p] || p || ""; },
        permissoesMenu: permissoesMenu,
        montarClientesMenu: montarClientesMenu,
        processarCarteiraAtual: processarCarteiraAtual,
        baixarUrl: baixarUrl,
        obterGlossario: function (busca) {
            var q = String(busca || "").trim().toLowerCase();
            if (!q) { return GLOSSARIO; }
            return GLOSSARIO.filter(function (g) {
                return g.termo.toLowerCase().indexOf(q) >= 0 ||
                       g.descricao.toLowerCase().indexOf(q) >= 0 ||
                       g.grupo.toLowerCase().indexOf(q) >= 0;
            });
        },

        // Sessão e Autenticação
        login: function (login, senha) {
            return request("/api/login", { method: "POST", body: JSON.stringify({ login: login, senha: senha }) });
        },
        logout: function () { return request("/api/logout", { method: "POST" }); },
        me: function () { return request("/api/me"); },
        trocarSenha: function (atual, nova) {
            return request("/api/me/senha", { method: "POST", body: JSON.stringify({ atual: atual, nova: nova }) });
        },
        contagemAvisos: function () { return request("/api/avisos/contagem"); },

        // Grupo 1: Hoje
        obterAvisos: function () { return request("/api/avisos"); },
        marcarAvisosLidos: function (chaves, lido) {
            return request("/api/avisos/lidos", { method: "POST", body: JSON.stringify({ chaves: chaves, lido: lido !== false }) });
        },
        obterTarefas: function () { return request("/api/tarefas"); },
        acaoTarefa: function (corpo) {
            return request("/api/tarefas/acao", { method: "POST", body: JSON.stringify(corpo) });
        },
        criarPendencia: function (corpo) {
            return request("/api/pendencias", { method: "POST", body: JSON.stringify(corpo) });
        },

        // Grupo 2: Clientes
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
        obterResumoCliente: function (cid, dias) {
            var q = "?dias=" + encodeURIComponent(dias || 30) + (cid && Number(cid) > 0 ? "&cliente_id=" + cid : "");
            return request("/api/resumo-cliente" + q);
        },
        obterFaturamento: function () { return request("/api/faturamento"); },
        obterCatalogoCenarios: function () { return request("/api/cenarios/catalogo"); },
        listarCenarios: function () { return request("/api/cenarios"); },
        calcularCenario: function (corpo) {
            return request("/api/cenarios/calcular", { method: "POST", body: JSON.stringify(corpo) });
        },
        salvarCenario: function (corpo) {
            return request("/api/cenarios", { method: "POST", body: JSON.stringify(corpo) });
        },
        recalcularCenario: function (id) {
            return request("/api/cenarios/" + id + "/recalcular", { method: "POST", body: "{}" });
        },
        excluirCenario: function (id) {
            return request("/api/cenarios/" + id, { method: "DELETE" });
        },
        obterPosCliente: function () { return request("/api/pos-cliente"); },
        salvarPoCliente: function (corpo) {
            return request("/api/pos-cliente", { method: "POST", body: JSON.stringify(corpo) });
        },
        obterRastreio: function (q, dias) {
            return request("/api/rastreio?q=" + encodeURIComponent(q || "") + "&dias=" + encodeURIComponent(dias || 30));
        },
        obterResumoMensal: function (iid, base, valor) {
            return request("/api/importacoes/" + iid + "/resumo-mensal?base=" + encodeURIComponent(base || "necessidade") + "&valor=" + encodeURIComponent(valor || "necessidade"));
        },

        // Grupo 3: Materiais e Compras
        portalComprasHoje: function () { return request("/api/portal-compras/hoje"); },
        portalComprasSugestoes: function () { return request("/api/portal-compras/sugestoes"); },
        portalComprasCarrinho: function () { return request("/api/portal-compras/carrinho"); },
        adicionarCarrinho: function (corpo) {
            return request("/api/portal-compras/carrinho", { method: "POST", body: JSON.stringify(corpo) });
        },
        removerCarrinho: function (id) {
            return request("/api/portal-compras/carrinho/" + id, { method: "DELETE" });
        },
        gerarPedidosCarrinho: function () {
            return request("/api/portal-compras/carrinho/gerar", { method: "POST", body: "{}" });
        },
        portalComprasPedidos: function () { return request("/api/portal-compras/pedidos"); },
        cancelarPedidoPortal: function (id, motivo) {
            return request("/api/portal-compras/pedidos/" + id + "/cancelar", { method: "POST", body: JSON.stringify({ motivo: motivo || "Cancelado pelo usuário" }) });
        },
        portalComprasFornecedores: function () { return request("/api/portal-compras/fornecedores"); },
        portalComprasRegras: function () { return request("/api/portal-compras/regras"); },
        portalComprasRfaValidacao: function () { return request("/api/portal-compras/rfa/validacao"); },
        obterAcoesCompra: function () { return request("/api/compras/acoes"); },
        marcarAcaoCompraFeita: function (chave, feita, obs) {
            return request("/api/compras/acoes/feita", { method: "POST", body: JSON.stringify({ chave: chave, feita: feita, obs: obs || "" }) });
        },
        decidirAcaoCompra: function (corpo) {
            return request("/api/compras/acoes/decisao", { method: "POST", body: JSON.stringify(corpo) });
        },
        obterEstoqueDisponivel: function (data) {
            return request("/api/estoque-disponivel" + (data ? "?data=" + encodeURIComponent(data) : ""));
        },
        obterEstoqueLotes: function () { return request("/api/estoque-lotes"); },
        obterTodosPedidosCompra: function () { return request("/api/compras/pedidos"); },
        obterPedidosExcesso: function () { return request("/api/compras/pedidos/excesso"); },
        checarPedidoExcesso: function (chave, obs, desfazer) {
            return request("/api/compras/pedidos/excesso/checar", { method: "POST", body: JSON.stringify({ chave: chave, observacao: obs || "", desfazer: !!desfazer }) });
        },
        listarAjustesPC: function (cid) { return request("/api/clientes/" + cid + "/ajustes-pc"); },
        salvarAjustePC: function (cid, corpo) {
            return request("/api/clientes/" + cid + "/ajustes-pc", { method: "POST", body: JSON.stringify(corpo) });
        },
        excluirAjustePC: function (cid, aid) {
            return request("/api/clientes/" + cid + "/ajustes-pc/" + aid, { method: "DELETE" });
        },
        obterExtratoInsumo: function (iid, codigo) {
            return request("/api/importacoes/" + iid + "/extrato/" + encodeURIComponent(codigo));
        },
        obterSemGiro: function (ate, dono) {
            return request("/api/sem-giro?ate=" + encodeURIComponent(ate || "") + "&dono=" + encodeURIComponent(dono || ""));
        },
        obterInsumosLipson: function () { return request("/api/insumos-lipson"); },
        obterLipsonAnalise: function () { return request("/api/lipson/analise"); },
        obterComprasExcesso: function () { return request("/api/compras/excesso"); },
        obterDesempenhoFornecedores: function () { return request("/api/fornecedores/desempenho"); },
        obterInsumosVencer: function () { return request("/api/insumos-vencer"); },

        // Grupo 4: Produção (PCP)
        obterProgramacao: function () { return request("/api/pcp/programacao"); },
        programarLinha: function (corpo) {
            return request("/api/pcp/programar", { method: "POST", body: JSON.stringify(corpo) });
        },
        removerProgramacao: function (pid, motivo, obs) {
            return request("/api/pcp/programar/" + pid + "?motivo=" + encodeURIComponent(motivo || "Retirado da programação") + "&observacao=" + encodeURIComponent(obs || ""), { method: "DELETE" });
        },
        obterPcpSugestoes: function () { return request("/api/pcp/sugestoes"); },
        obterPcpAcompanhamento: function () { return request("/api/pcp/acompanhamento"); },
        obterPcpCapacidade: function () { return request("/api/pcp/capacidade?semanas=8"); },
        obterPcpSemana: function () { return request("/api/pcp/semana"); },
        obterChaoFabrica: function (dias) { return request("/api/pcp/chao-fabrica?dias=" + encodeURIComponent(dias || 30)); },
        obterSaudeBeas: function () { return request("/api/pcp/saude-beas"); },
        obterMaterialProgramacao: function () { return request("/api/pcp/material-programacao"); },
        obterMaterialPerdas: function (dias) { return request("/api/pcp/material-perdas?dias=" + encodeURIComponent(dias || 30)); },
        obterMudancasPcp: function (dias) { return request("/api/pcp/mudancas?dias=" + encodeURIComponent(dias || 30)); },
        marcarMudancasPcpVisto: function () {
            return request("/api/pcp/mudancas/visto", { method: "POST", body: "{}" });
        },

        // Grupo 5: Simular
        obterSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao"); },
        iniciarSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao", { method: "POST", body: "{}" }); },
        gravarSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao/gravar", { method: "POST", body: "{}" }); },
        descartarSimulacao: function (cid) { return request("/api/clientes/" + cid + "/simulacao", { method: "DELETE" }); },
        obterSugestoesCarteira: function (iid) { return request("/api/importacoes/" + iid + "/sugestoes"); },
        obterImpactosGlobal: function () { return request("/api/impactos/global"); },
        obterImpactosHistorico: function (dias) { return request("/api/impactos/historico?dias=" + encodeURIComponent(dias || 30)); },
        obterHistoricoCliente: function (cid) { return request("/api/clientes/" + cid + "/historico"); },
        compararImportacoes: function (cid, deId, paraId) {
            return request("/api/clientes/" + cid + "/comparar?de=" + encodeURIComponent(deId) + "&para=" + encodeURIComponent(paraId));
        },

        // Grupo 6: Gestão
        obterGestorResumo: function () { return request("/api/gestor/resumo"); },
        obterBiDados: function () { return request("/api/bi/dados"); },
        salvarBiMetas: function (padrao, meses) {
            return request("/api/bi/metas", { method: "PUT", body: JSON.stringify({ padrao: Number(padrao || 0), meses: meses || {} }) });
        },
        obterIndicadores: function () { return request("/api/indicadores"); },
        obterBiOtif: function () { return request("/api/bi/otif"); },
        obterCustosPendentes: function () { return request("/api/custos/pendentes"); },
        salvarPrecoCusto: function (corpo) {
            return request("/api/custos/precos", { method: "POST", body: JSON.stringify(corpo) });
        },

        // Grupo 7: Cadastros e Dados
        uploadPlanilhaCarteira: function (cid, file, dataBase, observacao) {
            var fd = new FormData();
            fd.append("arquivos", file);
            if (dataBase) { fd.append("data_base", dataBase); }
            if (observacao) { fd.append("observacao", observacao); }
            return request("/api/clientes/" + cid + "/importacoes", { method: "POST", body: fd });
        },
        obterInsumosConfig: function (cid) { return request("/api/clientes/" + cid + "/insumos-config"); },
        salvarInsumoConfig: function (cid, corpo) {
            return request("/api/clientes/" + cid + "/insumos-config", { method: "PUT", body: JSON.stringify(corpo) });
        },
        obterValidacaoCarga: function () { return request("/api/validacao/carga"); },
        obterConferenciaCarga: function () { return request("/api/conferencia-carga"); },
        obterSaudeCarga: function () { return request("/api/saude-carga"); },
        listarClientes: function () { return request("/api/admin/clientes"); },
        salvarAdminCliente: function (corpo) {
            return request("/api/admin/clientes", { method: "POST", body: JSON.stringify(corpo) });
        },
        listarAdminUsuarios: function () { return request("/api/admin/usuarios"); },
        salvarAdminUsuario: function (corpo) {
            return request("/api/admin/usuarios", { method: "POST", body: JSON.stringify(corpo) });
        },
        obterFamilias: function () { return request("/api/familias"); },
        salvarEquivalenciaFamilia: function (corpo) {
            return request("/api/familias/equivalencias", { method: "POST", body: JSON.stringify(corpo) });
        },
        excluirEquivalenciaFamilia: function (eid) {
            return request("/api/familias/equivalencias/" + eid, { method: "DELETE" });
        },
        obterSapConfig: function () { return request("/api/admin/sap"); },
        salvarSapConfig: function (dados) {
            return request("/api/admin/sap", { method: "PUT", body: JSON.stringify(dados) });
        },
        obterProgressoSap: function () { return request("/api/admin/sap/progresso"); },
        testarSap: function () { return request("/api/admin/sap/testar", { method: "POST" }); },
        buscarSapAgora: function (motivo) {
            return request("/api/admin/sap/sincronizar", {
                method: "POST",
                body: JSON.stringify({ assincrono: true, motivo: motivo || "" })
            });
        },
        obterEmailConfig: function () { return request("/api/admin/email"); },
        salvarEmailConfig: function (dados) {
            return request("/api/admin/email", { method: "PUT", body: JSON.stringify(dados) });
        },
        testarEmail: function () { return request("/api/admin/email/testar", { method: "POST", body: "{}" }); },
        enviarEmailAgora: function () { return request("/api/admin/email/enviar-agora", { method: "POST", body: "{}" }); }
    };
})();
