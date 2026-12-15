sap.ui.define([
    "sap/ui/core/mvc/Controller",
    "sap/m/MessageToast",
    "sap/m/MessageBox",
    "sap/m/Dialog",
    "sap/m/Button",
    "sap/m/Label",
    "sap/m/Input",
    "sap/m/VBox"
], function (Controller, MessageToast, MessageBox, Dialog, Button, Label, Input, VBox) {
    "use strict";

    var MAPA_PAGINAS = {
        "portal-compras": "page_portal_compras",
        "acoes-compra": "page_acoes_compra",
        "estoque-disponivel": "page_estoque_disponivel",
        "insumos": "page_insumos",
        "pedidos": "page_pedidos",
        "extrato": "page_extrato",
        "sem-giro": "page_sem_giro",
        "insumos-lipson": "page_insumos_lipson",
        "insumos-vencer": "page_insumos_vencer"
    };

    return Controller.extend("sps.portal.controller.Main", {
        onInit: function () {
            var that = this;
            var oRouter = this.getOwnerComponent().getRouter();
            oRouter.getRoute("main").attachPatternMatched(this._onRouteMatched, this);
            this._fnSessaoExpirada = function () {
                that.getOwnerComponent().getModel("session").setProperty("/usuario", null);
                oRouter.navTo("login", {}, true);
            };
            window.addEventListener("sps-sessao-expirada", this._fnSessaoExpirada);
        },

        onAfterRendering: function () {
            this._habilitarOrdenacaoEFiltroTabelas();
        },

        _habilitarOrdenacaoEFiltroTabelas: function () {
            var aTabelas = this.getView().findAggregatedObjects(true, function (oCtrl) {
                return oCtrl.isA && oCtrl.isA("sap.m.Table");
            });
            aTabelas.forEach(function (oTable) {
                if (oTable.data("spsSortInit")) { return; }
                oTable.data("spsSortInit", true);

                // Filtro rápido automático no headerToolbar
                if (!oTable.getHeaderToolbar()) {
                    var oSearch = new sap.m.SearchField({
                        width: "280px",
                        placeholder: "Filtrar nesta tabela...",
                        liveChange: function (oEvt) {
                            var sQ = String(oEvt.getParameter("newValue") || "").trim().toLowerCase();
                            var oBind = oTable.getBinding("items");
                            if (!oBind) { return; }
                            if (!sQ) { oBind.filter([]); return; }
                            oBind.filter([new sap.ui.model.Filter({
                                path: "",
                                test: function (oObj) {
                                    return JSON.stringify(oObj || {}).toLowerCase().indexOf(sQ) >= 0;
                                }
                            })]);
                        }
                    });
                    oTable.setHeaderToolbar(new sap.m.OverflowToolbar({
                        content: [new sap.m.ToolbarSpacer(), oSearch]
                    }));
                }

                // Ordenação por duplo clique no cabeçalho de cada coluna
                var aCols = oTable.getColumns();
                var oTpl = oTable.getBindingInfo("items") && oTable.getBindingInfo("items").template;
                var aCells = (oTpl && oTpl.getCells) ? oTpl.getCells() : [];
                aCols.forEach(function (oCol, idx) {
                    var oHdr = oCol.getHeader();
                    var oCell = aCells[idx];
                    if (!oHdr || !oCell) { return; }
                    var sPath = null;
                    ["text", "title", "number"].some(function (prop) {
                        var bi = oCell.getBindingInfo(prop);
                        if (bi && bi.parts && bi.parts[0] && bi.parts[0].path) {
                            sPath = bi.parts[0].path;
                            return true;
                        }
                        return false;
                    });
                    if (!sPath) { return; }
                    oHdr.addStyleClass("sapMPointer");
                    oHdr.setTooltip("Duplo clique para ordenar");
                    oHdr.attachBrowserEvent("dblclick", function () {
                        var oBind = oTable.getBinding("items");
                        if (!oBind) { return; }
                        var bDesc = !oCol.data("spsDesc");
                        oCol.data("spsDesc", bDesc);
                        oBind.sort(new sap.ui.model.Sorter(sPath, bDesc));
                    });
                });
            });
        },

        _model: function () {
            return this.getOwnerComponent().getModel("session");
        },

        _cid: function () {
            var v = this._model().getProperty("/clienteSelecionado");
            return (v === null || v === undefined || v === "") ? null : Number(v);
        },

        _onRouteMatched: function () {
            var that = this;
            var oModel = this._model();

            window.PortalApp.me().then(function (u) {
                that._aplicarUsuario(u);
                if (u.perfil === "ADMIN") {
                    that._carregarSap();
                    window.PortalApp.obterProgressoSap().then(function (prog) {
                        oModel.setProperty("/sapProgresso", prog || {});
                        if (prog && prog.rodando) {
                            that._iniciarPollingSap();
                        }
                    }).catch(function () {});
                }
                var m = oModel.getProperty("/menu") || {};
                var sSalva = localStorage.getItem("sps_aba_atual");
                var sInicial = (sSalva && MAPA_PAGINAS[sSalva]) ? sSalva : (m.portalCompras ? "portal-compras" : "estoque-disponivel");
                that._navegarParaAba(sInicial);
            }).catch(function () {
                that.getOwnerComponent().getRouter().navTo("login", {}, true);
            });
        },

        _aplicarUsuario: function (u) {
            var oModel = this._model();
            oModel.setProperty("/usuario", u);
            oModel.setProperty("/perfilRotulo", window.PortalApp.rotuloPerfil(u.perfil));
            oModel.setProperty("/menu", window.PortalApp.permissoesMenu(u));
            oModel.setProperty("/clientes", u.clientes || []);
            var menuClis = window.PortalApp.montarClientesMenu(u);
            oModel.setProperty("/clientesMenu", menuClis);

            if (menuClis.length > 0) {
                var atual = oModel.getProperty("/clienteSelecionado") || localStorage.getItem("sps_cliente_id");
                var existe = menuClis.some(function (c) { return String(c.id) === String(atual); });
                var sel = existe ? atual : String(menuClis[0].id);
                oModel.setProperty("/clienteSelecionado", String(sel));
                this._carregarCarteiraAtual(Number(sel));
            } else {
                oModel.setProperty("/clienteSelecionado", null);
                oModel.setProperty("/resumoCarteiraTexto", "Nenhum cliente liberado");
            }
        },

        _carregarCarteiraAtual: function (cid) {
            var that = this;
            var oModel = this._model();
            if (cid === null || cid === undefined || isNaN(cid)) { return; }

            window.PortalApp.obterAtualCliente(cid).then(function (res) {
                var proc = window.PortalApp.processarCarteiraAtual(res);
                Object.keys(proc).forEach(function (k) {
                    oModel.setProperty("/" + k, proc[k]);
                });
                that.onFiltrarInsumos();
                var sAba = oModel.getProperty("/abaAtual");
                if (["extrato", "pedidos"].indexOf(sAba) >= 0) {
                    that._carregarDadosDaAba(sAba);
                }
            }).catch(function () {
                var vazio = window.PortalApp.processarCarteiraAtual(null);
                Object.keys(vazio).forEach(function (k) {
                    oModel.setProperty("/" + k, vazio[k]);
                });
            });
        },

        onTrocarCliente: function (oEvent) {
            var oItem = oEvent.getParameter("selectedItem");
            if (!oItem) { return; }
            var sKey = oItem.getKey();
            localStorage.setItem("sps_cliente_id", sKey);
            this._model().setProperty("/clienteSelecionado", sKey);
            this._carregarCarteiraAtual(Number(sKey));
        },

        onToggleSideNav: function () {
            var oToolPage = this.byId("toolPage");
            oToolPage.setSideExpanded(!oToolPage.getSideExpanded());
        },

        onItemSelect: function (oEvent) {
            var oItem = oEvent.getParameter("item");
            var sKey = oItem.getKey();
            if (!sKey) { return; }
            if (sKey.indexOf("grp_") === 0) {
                oItem.setExpanded(!oItem.getExpanded());
                return;
            }
            this._navegarParaAba(sKey);
        },

        _navegarParaAba: function (sKey) {
            var sPageId = MAPA_PAGINAS[sKey];
            if (!sPageId) { return; }
            var oPage = this.byId(sPageId);
            if (oPage) {
                localStorage.setItem("sps_aba_atual", sKey);
                this._model().setProperty("/abaAtual", sKey);
                this.byId("navContainer").to(oPage);
                this._carregarDadosDaAba(sKey);
            }
        },

        _carregarDadosDaAba: function (sKey) {
            switch (sKey) {
                case "portal-compras": this.onCarregarPortalCompras(); break;
                case "acoes-compra": this.onCarregarAcoesCompra(); break;
                case "estoque-disponivel": this.onCarregarEstoqueDisponivel(); break;
                case "insumos": this.onFiltrarInsumos(); break;
                case "pedidos": this.onCarregarPedidosCompra(); break;
                case "extrato": this.onCarregarExtratoSelecionado(); break;
                case "sem-giro": this.onCarregarSemGiro(); break;
                case "insumos-lipson": this.onCarregarInsumosLipson(); break;
                case "insumos-vencer": this.onCarregarInsumosVencer(); break;
                default: break;
            }
        },

        // ==================== MATERIAIS E COMPRAS (9 ABAS) ====================
        onCarregarPortalCompras: function () {
            var oModel = this._model();
            window.PortalApp.portalComprasHoje().then(function (r) { oModel.setProperty("/portalComprasDados/hoje", r || {}); }).catch(function () {});
            window.PortalApp.portalComprasCarrinho().then(function (r) { oModel.setProperty("/portalComprasDados/carrinho", r || { itens: [], total: 0 }); }).catch(function () {});
        },

        onSelecionarSubAbaPortalCompras: function (oEvent) {
            var sKey = oEvent.getParameter("key");
            var oModel = this._model();
            if (sKey === "sugestoes" && !(oModel.getProperty("/portalComprasDados/sugestoes") || []).length) {
                window.PortalApp.portalComprasSugestoes().then(function (r) { oModel.setProperty("/portalComprasDados/sugestoes", (r && r.sugestoes) || []); }).catch(function () {});
            } else if (sKey === "pedidos" && !(oModel.getProperty("/portalComprasDados/pedidos") || []).length) {
                window.PortalApp.portalComprasPedidos().then(function (r) { oModel.setProperty("/portalComprasDados/pedidos", (r && r.pedidos) || r || []); }).catch(function () {});
            } else if (sKey === "rfa" && !(oModel.getProperty("/portalComprasDados/rfa/donos") || []).length) {
                window.PortalApp.portalComprasRfaValidacao().then(function (r) { oModel.setProperty("/portalComprasDados/rfa", r || { donos: [] }); }).catch(function () {});
            }
        },

        onAdicionarSugestaoCarrinho: function (oEvent) {
            var that = this;
            var oSug = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.adicionarCarrinho({
                codigo: oSug.codigo,
                quantidade: Number(oSug.sugerido || oSug.total || 1),
                cod_fornecedor: oSug.cod_fornecedor || "",
                fornecedor: oSug.fornecedor || ""
            }).then(function () {
                MessageToast.show("Adicionado ao carrinho!");
                that.onCarregarPortalCompras();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onRemoverItemCarrinho: function (oEvent) {
            var that = this;
            var oItem = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.removerCarrinho(oItem.id).then(function () {
                MessageToast.show("Item removido do carrinho.");
                that.onCarregarPortalCompras();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onGerarPedidosCarrinho: function () {
            var that = this;
            window.PortalApp.gerarPedidosCarrinho().then(function () {
                MessageBox.success("Pedidos de compra gerados com sucesso!");
                that.onCarregarPortalCompras();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onBaixarPdfPedidoPortal: function (oEvent) {
            var oPed = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.baixarUrl("/api/portal-compras/pedidos/" + oPed.id + "/pdf");
        },

        onCancelarPedidoPortal: function (oEvent) {
            var that = this;
            var oPed = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.cancelarPedidoPortal(oPed.id, "Cancelado no Portal UI5").then(function () {
                MessageToast.show("Pedido cancelado.");
                that.onCarregarPortalCompras();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onCarregarAcoesCompra: function () {
            var oModel = this._model();
            window.PortalApp.obterAcoesCompra().then(function (r) {
                oModel.setProperty("/acoesCompraDados/acoes", (r && r.acoes) || []);
            }).catch(function () {});
        },

        onMarcarAcaoCompraFeita: function (oEvent) {
            var that = this;
            var oAcao = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.marcarAcaoCompraFeita(oAcao.chave, true, "Concluída no Portal UI5").then(function () {
                MessageToast.show("Ação marcada como feita!");
                that.onCarregarAcoesCompra();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onDecidirAcaoCompraPadrao: function (oEvent) {
            var that = this;
            var oAcao = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.decidirAcaoCompra({
                chave: oAcao.chave,
                decisao: "COMO SUGERIDO",
                quantidade: oAcao.quantidade,
                motivo: "",
                observacao: "Aprovado conforme sugestão MRP"
            }).then(function () {
                MessageToast.show("Decisão gravada!");
                that.onCarregarAcoesCompra();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onCarregarEstoqueDisponivel: function () {
            var oModel = this._model();
            var dt = oModel.getProperty("/estoqueDispDados/data") || "";
            window.PortalApp.obterEstoqueDisponivel(dt).then(function (r) {
                oModel.setProperty("/estoqueDispDados/itens", (r && r.itens) || []);
                if (r && r.data && !dt) { oModel.setProperty("/estoqueDispDados/data", r.data); }
            }).catch(function () {});
            window.PortalApp.obterEstoqueLotes().then(function (r) {
                oModel.setProperty("/estoqueDispDados/lotes", (r && (r.lotes || r.itens)) || []);
            }).catch(function () {});
        },

        onFiltrarInsumos: function () {
            var oModel = this._model();
            var lista = oModel.getProperty("/insumos") || [];
            var q = String(oModel.getProperty("/filtroInsumosBusca") || "").trim().toLowerCase();
            var soFalta = !!oModel.getProperty("/filtroInsumosSoFalta");
            var filt = lista.filter(function (i) {
                if (soFalta && !(Number(i.comprar_total) > 0 || Number(i.falta_nas_datas) < 0)) { return false; }
                if (!q) { return true; }
                return [i.codigo, i.descricao, i.dono, i.situacao].join(" ").toLowerCase().indexOf(q) >= 0;
            });
            oModel.setProperty("/insumosFiltrados", filt);
        },

        onExportarInsumosExcel: function () {
            var iid = this._model().getProperty("/importacaoId");
            if (!iid) { return; }
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/exportar/insumos");
        },

        onCarregarPedidosCompra: function () {
            var oModel = this._model();
            var cid = this._cid();
            window.PortalApp.obterTodosPedidosCompra().then(function (r) {
                oModel.setProperty("/pedidosCompraDados/todosSap", (r && r.pedidos) || []);
            }).catch(function () {});
            window.PortalApp.obterPedidosExcesso().then(function (r) {
                oModel.setProperty("/pedidosCompraDados/excesso", (r && r.pedidos) || []);
            }).catch(function () {});
            if (cid && cid > 0) {
                window.PortalApp.listarAjustesPC(cid).then(function (aj) {
                    oModel.setProperty("/pedidosCompraDados/ajustes", aj || []);
                }).catch(function () {});
            }
        },

        onExportarPedidosExcel: function () {
            var iid = this._model().getProperty("/importacaoId");
            if (!iid) { return; }
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/exportar/pedidos");
        },

        onChecarPcExcesso: function (oEvent) {
            var that = this;
            var oPc = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.checarPedidoExcesso(oPc.chave, "Verificado no Portal UI5", false).then(function () {
                MessageToast.show("PC marcado como verificado.");
                that.onCarregarPedidosCompra();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onSalvarAjustePC: function () {
            var that = this;
            var cid = this._cid();
            if (!cid || cid <= 0) { MessageBox.warning("Selecione um cliente específico."); return; }
            var f = this._model().getProperty("/pedidosCompraDados/novoAjuste");
            window.PortalApp.salvarAjustePC(cid, {
                codigo: f.codigo,
                numero: f.numero,
                data: f.data || null,
                quantidade: f.quantidade === "" ? null : Number(f.quantidade),
                observacao: f.observacao || ""
            }).then(function () {
                MessageToast.show("Ajuste de PC incluído!");
                that._carregarCarteiraAtual(cid);
                that.onCarregarPedidosCompra();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onExcluirAjustePC: function (oEvent) {
            var that = this;
            var cid = this._cid();
            var oAj = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.excluirAjustePC(cid, oAj.id).then(function () {
                MessageToast.show("Ajuste removido.");
                that._carregarCarteiraAtual(cid);
                that.onCarregarPedidosCompra();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onAbrirExtratoDeItem: function (oEvent) {
            var oObj = oEvent.getSource().getBindingContext("session").getObject();
            if (oObj && oObj.codigo) {
                this._model().setProperty("/extratoDados/codigoSelecionado", oObj.codigo);
                this._navegarParaAba("extrato");
            }
        },

        onSelecionarInsumoExtrato: function () {
            this.onCarregarExtratoSelecionado();
        },

        onCarregarExtratoSelecionado: function () {
            var oModel = this._model();
            var iid = oModel.getProperty("/importacaoId");
            var cod = oModel.getProperty("/extratoDados/codigoSelecionado");
            var insumos = oModel.getProperty("/insumos") || [];
            if (!cod && insumos.length > 0) {
                cod = insumos[0].codigo;
                oModel.setProperty("/extratoDados/codigoSelecionado", cod);
            }
            if (!iid || !cod) { return; }
            window.PortalApp.obterExtratoInsumo(iid, cod).then(function (ext) {
                oModel.setProperty("/extratoDados/saldo_inicial", (ext && ext.saldo_inicial) || 0);
                oModel.setProperty("/extratoDados/movimentos", (ext && ext.movimentos) || []);
                oModel.setProperty("/extratoDados/pedidos", (ext && ext.pedidos) || []);
            }).catch(function (e) { MessageToast.show(e.message); });
        },

        onCarregarSemGiro: function () {
            var oModel = this._model();
            var ate = oModel.getProperty("/semGiroDados/ate") || "";
            var dono = oModel.getProperty("/semGiroDados/dono") || "";
            window.PortalApp.obterSemGiro(ate, dono).then(function (r) {
                oModel.setProperty("/semGiroDados/itens", (r && r.itens) || []);
                if (r && r.ate && !ate) { oModel.setProperty("/semGiroDados/ate", r.ate); }
                oModel.setProperty("/semGiroDados/resumo", {
                    itens: (r && r.resumo && r.resumo.itens) || 0,
                    valorFmt: window.PortalApp.fmtReais((r && r.resumo && r.resumo.valor) || 0)
                });
            }).catch(function () {});
        },

        onExportarSemGiroExcel: function () {
            var ate = this._model().getProperty("/semGiroDados/ate") || "";
            window.PortalApp.baixarUrl("/api/sem-giro/excel?ate=" + encodeURIComponent(ate));
        },

        onBaixarDossieSemGiro: function () {
            var ate = this._model().getProperty("/semGiroDados/ate") || "";
            window.PortalApp.baixarUrl("/api/sem-giro/dossie?ate=" + encodeURIComponent(ate));
        },

        onCarregarInsumosLipson: function () {
            var oModel = this._model();
            window.PortalApp.obterInsumosLipson().then(function (r) {
                oModel.setProperty("/insumosLipsonDados/lipson", (r && r.lipson) || []);
                oModel.setProperty("/insumosLipsonDados/fornecedores", (r && r.fornecedores) || []);
            }).catch(function () {});
            window.PortalApp.obterLipsonAnalise().then(function (an) {
                oModel.setProperty("/insumosLipsonDados/sobras", (an && an.sobras) || []);
            }).catch(function () {});
            window.PortalApp.obterDesempenhoFornecedores().then(function (d) {
                oModel.setProperty("/insumosLipsonDados/desempenho", (d && (d.fornecedores || d)) || []);
            }).catch(function () {});
        },

        onCarregarInsumosVencer: function () {
            var oModel = this._model();
            window.PortalApp.obterInsumosVencer().then(function (r) {
                oModel.setProperty("/insumosVencerDados/itens", (r && r.itens) || []);
                oModel.setProperty("/insumosVencerDados/dias", (r && r.dias) || 30);
                oModel.setProperty("/insumosVencerDados/perdaTotalFmt", window.PortalApp.fmtReais((r && r.perda_total) || 0));
            }).catch(function () {});
        },

        // ==================== SINCRONIZAÇÃO DIRETA SAP HANA ====================
        _carregarSap: function () {
            var oModel = this._model();
            window.PortalApp.obterSapConfig().then(function (cfg) {
                oModel.setProperty("/sapConfig", (cfg && cfg.config) ? cfg.config : (cfg || {}));
                oModel.setProperty("/sapHistorico", (cfg && cfg.historico) ? cfg.historico : []);
            }).catch(function () {});
        },

        onBuscarSap: function () {
            var that = this;
            var oModel = this._model();
            MessageToast.show("Iniciando sincronização direta com o SAP HANA...");
            window.PortalApp.buscarSapAgora().then(function (res) {
                if (res && res.progresso) {
                    oModel.setProperty("/sapProgresso", res.progresso);
                }
                if (res && res.em_andamento) {
                    if (res.ok === false) {
                        MessageToast.show(res.mensagem || "Sincronização já em andamento.");
                    }
                    that._iniciarPollingSap();
                    return;
                }
                if (!res || res.ok === false) {
                    MessageBox.error((res && res.mensagem) || "Erro ao iniciar carga SAP.");
                    return;
                }
                that._posCargaConcluida();
                MessageBox.success(res.mensagem || "Carga SAP concluída.");
            }).catch(function (err) {
                MessageBox.error(err.message || "Erro ao buscar carga SAP.");
            });
        },

        _iniciarPollingSap: function () {
            if (this._timerSap) { return; }
            var that = this;
            var oModel = this._model();
            this._timerSap = setInterval(function () {
                window.PortalApp.obterProgressoSap().then(function (prog) {
                    oModel.setProperty("/sapProgresso", prog || {});
                    if (!prog || !prog.rodando) {
                        clearInterval(that._timerSap);
                        that._timerSap = null;
                        that._posCargaConcluida();
                        if (prog && prog.ok === false) {
                            MessageBox.error(prog.mensagem || "A sincronização com o SAP terminou com erro.");
                        } else if (prog && prog.ok === true) {
                            MessageBox.success(prog.mensagem || "Sincronização SAP concluída!");
                        }
                    }
                }).catch(function () {});
            }, 1500);
        },

        _posCargaConcluida: function () {
            var that = this;
            this._carregarSap();
            window.PortalApp.me().then(function (u) {
                that._aplicarUsuario(u);
                var sAba = that._model().getProperty("/abaAtual");
                if (sAba) { that._carregarDadosDaAba(sAba); }
            }).catch(function () {});
        },

        // ==================== SENHA & LOGOUT ====================
        onAbrirDialogSenha: function () {
            var that = this;
            var inpAtual = new Input({ type: "Password", placeholder: "Senha atual" });
            var inpNova = new Input({ type: "Password", placeholder: "Nova senha (mín. 6 caracteres)" });
            var dlg = new Dialog({
                title: "Trocar Senha",
                type: "Message",
                content: new VBox({
                    items: [
                        new Label({ text: "Senha Atual" }),
                        inpAtual,
                        new Label({ text: "Nova Senha", class: "sapUiSmallMarginTop" }),
                        inpNova
                    ]
                }),
                beginButton: new Button({
                    text: "Alterar Senha",
                    type: "Emphasized",
                    press: function () {
                        window.PortalApp.trocarSenha(inpAtual.getValue(), inpNova.getValue()).then(function () {
                            MessageToast.show("Senha alterada com sucesso!");
                            dlg.close();
                        }).catch(function (e) { MessageBox.error(e.message); });
                    }
                }),
                endButton: new Button({
                    text: "Cancelar",
                    press: function () { dlg.close(); }
                }),
                afterClose: function () { dlg.destroy(); }
            });
            that.getView().addDependent(dlg);
            dlg.open();
        },

        onLogout: function () {
            var oRouter = this.getOwnerComponent().getRouter();
            var oModel = this._model();
            window.PortalApp.logout().finally(function () {
                oModel.setProperty("/usuario", null);
                oRouter.navTo("login", {}, true);
            });
        },

        onExit: function () {
            if (this._timerSap) {
                clearInterval(this._timerSap);
                this._timerSap = null;
            }
            if (this._fnSessaoExpirada) {
                window.removeEventListener("sps-sessao-expirada", this._fnSessaoExpirada);
            }
        }
    });
});
