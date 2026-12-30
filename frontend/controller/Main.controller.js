sap.ui.define([
    "sap/ui/core/mvc/Controller",
    "sap/ui/core/Item",
    "sap/m/MessageToast",
    "sap/m/MessageBox",
    "sap/m/Dialog",
    "sap/m/Button",
    "sap/m/Label",
    "sap/m/Input",
    "sap/m/TextArea",
    "sap/m/Select",
    "sap/m/Text",
    "sap/m/Title",
    "sap/m/Panel",
    "sap/m/Table",
    "sap/m/Column",
    "sap/m/ColumnListItem",
    "sap/m/ObjectIdentifier",
    "sap/m/ObjectStatus",
    "sap/m/VBox",
    "sap/m/HBox",
    "sap/m/SearchField",
    "sap/m/OverflowToolbar",
    "sap/m/ToolbarSpacer",
    "sap/m/Popover",
    "sap/ui/model/Sorter",
    "sap/ui/model/Filter"
], function (
    Controller, Item, MessageToast, MessageBox, Dialog, Button, Label, Input, TextArea, Select,
    Text, Title, Panel, Table, Column, ColumnListItem, ObjectIdentifier, ObjectStatus,
    VBox, HBox, SearchField, OverflowToolbar, ToolbarSpacer, Popover, Sorter, Filter
) {
    "use strict";

    var MAPA_PAGINAS = {
        "painel": "page_painel",
        "geral": "page_geral",
        "resumo": "page_resumo",
        "insumos": "page_insumos",
        "pedidos": "page_pedidos",
        "extrato": "page_extrato",
        "vencer": "page_vencer",
        "simulador": "page_simulador",
        "gestor": "page_gestor",
        "usuarios_clientes": "page_usuarios_clientes",
        "usuarios_perfis": "page_usuarios_perfis"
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
            this._conectarKpisClicaveis();
        },

        _conectarKpisClicaveis: function () {
            var that = this;
            var aMapa = [
                { id: "kpiPrazoTodos", fn: this.onKpiPainelTodos },
                { id: "kpiPrazoNoPrazo", fn: this.onKpiPainelNoPrazo },
                { id: "kpiPrazoAtrasa", fn: this.onKpiPainelAtrasa },
                { id: "kpiPrazoComprar", fn: this.onKpiPainelComprar },
                { id: "kpiPrazoProd", fn: this.onKpiPainelProduzidos },
                { id: "kpiPrazoPrio", fn: this.onKpiPainelPriorizados },
                { id: "kpiVisaoPas", fn: this.onIrParaPainel },
                { id: "kpiInsTodos", fn: function () { that._setGrupoInsumos("todos"); } },
                { id: "kpiInsFalta", fn: function () { that._setGrupoInsumos("falta"); } },
                { id: "kpiInsComprar", fn: function () { that._setGrupoInsumos("comprar"); } },
                { id: "kpiInsEnviar", fn: function () { that._setGrupoInsumos("enviar"); } },
                { id: "kpiInsAntecipar", fn: function () { that._setGrupoInsumos("antecipar"); } },
                { id: "kpiInsUrgente", fn: function () { that._setGrupoInsumos("urgente"); } },
                { id: "kpiInsExcesso", fn: function () { that._setGrupoInsumos("excesso"); } },
                { id: "kpiVencTodos", fn: function () { that._setSituacaoVencer(""); } },
                { id: "kpiVencPerder", fn: function () { that._setSituacaoVencer("VAI PERDER"); } },
                { id: "kpiVencUsar", fn: function () { that._setSituacaoVencer("USAR ESTE LOTE PRIMEIRO"); } },
                { id: "kpiVencGranel", fn: function () { that._setSituacaoVencer("GRANEL"); } }
            ];
            aMapa.forEach(function (m) {
                var oBox = that.byId(m.id);
                if (oBox && !oBox.data("spsClickInit")) {
                    oBox.data("spsClickInit", true);
                    oBox.attachBrowserEvent("click", function () {
                        m.fn.call(that);
                    });
                }
            });
            this._atualizarDestaqueKpis();
        },

        _atualizarDestaqueKpis: function () {
            var fp = (this._model() && this._model().getProperty("/filtroPainel")) || {};
            var g = fp.grupo || "todos";
            var bPrio = !!fp.soPriorizados;
            var fi = (this._model() && this._model().getProperty("/filtroInsumos")) || {};
            var gi = fi.grupo || "todos";
            var sv = (this._model() && this._model().getProperty("/vencerDados/filtroSituacao")) || "";
            var mAtivos = {
                kpiPrazoTodos: g === "todos" && !bPrio,
                kpiPrazoNoPrazo: g === "no_prazo",
                kpiPrazoAtrasa: g === "atrasa",
                kpiPrazoComprar: g === "comprar",
                kpiPrazoProd: g === "produzidos",
                kpiPrazoPrio: bPrio,
                kpiInsTodos: gi === "todos",
                kpiInsFalta: gi === "falta",
                kpiInsComprar: gi === "comprar",
                kpiInsEnviar: gi === "enviar",
                kpiInsAntecipar: gi === "antecipar",
                kpiInsUrgente: gi === "urgente",
                kpiInsExcesso: gi === "excesso",
                kpiVencTodos: !sv,
                kpiVencPerder: sv === "VAI PERDER",
                kpiVencUsar: sv === "USAR ESTE LOTE PRIMEIRO",
                kpiVencGranel: sv === "GRANEL"
            };
            var that = this;
            Object.keys(mAtivos).forEach(function (id) {
                var oBox = that.byId(id);
                if (oBox) {
                    oBox.toggleStyleClass("spsKpiAtivo", !!mAtivos[id]);
                }
            });
        },

        _habilitarOrdenacaoEFiltroTabelas: function () {
            var aTabelas = this.getView().findAggregatedObjects(true, function (oCtrl) {
                return oCtrl.isA && oCtrl.isA("sap.m.Table");
            });
            var that = this;
            aTabelas.forEach(function (oTable) {
                if (oTable.data("spsSortInit")) { return; }
                oTable.data("spsSortInit", true);

                // Estado de filtros combinados por coluna nesta tabela (igual ao filterProperty do sap.ui.table.Table)
                var mFiltrosColuna = {};
                var sBuscaGeral = "";

                var fnAplicarFiltrosTabela = function () {
                    var oBind = oTable.getBinding("items");
                    if (!oBind) { return; }
                    var aFilters = [];
                    if (sBuscaGeral) {
                        aFilters.push(new Filter({
                            path: "",
                            test: function (oObj) {
                                return JSON.stringify(oObj || {}).toLowerCase().indexOf(sBuscaGeral) >= 0;
                            }
                        }));
                    }
                    Object.keys(mFiltrosColuna).forEach(function (sPath) {
                        var sVal = String(mFiltrosColuna[sPath] || "").trim().toLowerCase();
                        if (!sVal) { return; }
                        aFilters.push(new Filter({
                            path: sPath,
                            test: function (vCampo) {
                                if (vCampo === null || vCampo === undefined) { return false; }
                                var sRaw = String(vCampo).toLowerCase();
                                if (sRaw.indexOf(sVal) >= 0) { return true; }
                                // Se o campo estiver em ISO (YYYY-MM-DD), também compara no formato pt-BR (dd/mm/yyyy)
                                if (/^\d{4}-\d{2}-\d{2}/.test(sRaw) && window.PortalApp && window.PortalApp.fmtData) {
                                    var sBr = String(window.PortalApp.fmtData(sRaw)).toLowerCase();
                                    if (sBr.indexOf(sVal) >= 0) { return true; }
                                }
                                return false;
                            }
                        }));
                    });
                    oBind.filter(aFilters);
                };

                if (!oTable.getHeaderToolbar() && oTable.getId().indexOf("tblPainelPedidos") < 0 && oTable.getId().indexOf("tblInsumosCompras") < 0 && oTable.getId().indexOf("tblPedidosExtrato") < 0 && oTable.getId().indexOf("tblInsumosVencer") < 0 && oTable.getId().indexOf("tblMatplanVinculos") < 0 && oTable.getId().indexOf("tblUsuariosPerfis") < 0) {
                    var oSearch = new SearchField({
                        width: "260px",
                        placeholder: "Filtrar nesta tabela...",
                        liveChange: function (oEvt) {
                            sBuscaGeral = String(oEvt.getParameter("newValue") || "").trim().toLowerCase();
                            fnAplicarFiltrosTabela();
                        }
                    });
                    oTable.setHeaderToolbar(new OverflowToolbar({
                        content: [new ToolbarSpacer(), oSearch]
                    }));
                }

                var aCols = oTable.getColumns();
                var oTpl = oTable.getBindingInfo("items") && oTable.getBindingInfo("items").template;
                var aCells = (oTpl && oTpl.getCells) ? oTpl.getCells() : [];
                aCols.forEach(function (oCol, idx) {
                    var oHdr = oCol.getHeader();
                    var oCell = aCells[idx];
                    if (!oHdr || !oCell) { return; }
                    var fnExtrairPath = function (oCtrl) {
                        var sEncontrado = null;
                        ["text", "title", "number"].some(function (prop) {
                            var bi = oCtrl.getBindingInfo && oCtrl.getBindingInfo(prop);
                            if (bi && bi.parts && bi.parts[0] && bi.parts[0].path) {
                                sEncontrado = bi.parts[0].path;
                                return true;
                            }
                            return false;
                        });
                        if (!sEncontrado && oCtrl.getItems) {
                            (oCtrl.getItems() || []).some(function (oSub) {
                                sEncontrado = fnExtrairPath(oSub);
                                return !!sEncontrado;
                            });
                        }
                        return sEncontrado;
                    };
                    var sPath = fnExtrairPath(oCell);
                    if (!sPath) { return; }

                    var sTituloBase = (oHdr.getText && oHdr.getText()) || "Coluna";
                    oHdr.addStyleClass("sapMPointer");
                    oHdr.setTooltip("Clique para filtrar ou ordenar esta coluna");

                    var fnAbrirMenuColuna = function () {
                        var inpFiltro = new Input({
                            width: "100%",
                            placeholder: "Digite para filtrar...",
                            value: mFiltrosColuna[sPath] || "",
                            layoutData: new sap.m.FlexItemData({ growFactor: 1 }),
                            liveChange: function (oEvt) {
                                var sVal = oEvt.getParameter("value") || "";
                                mFiltrosColuna[sPath] = sVal;
                                if (oHdr.toggleStyleClass) {
                                    oHdr.toggleStyleClass("spsColFiltrada", !!sVal.trim());
                                }
                                fnAplicarFiltrosTabela();
                            },
                            submit: function () {
                                if (oPop && oPop.isOpen()) { oPop.close(); }
                            }
                        });

                        var oPop = new Popover({
                            placement: "Bottom",
                            showHeader: false,
                            contentWidth: "260px",
                            horizontalScrolling: false,
                            verticalScrolling: false,
                            content: new VBox({
                                width: "100%",
                                items: [
                                    new HBox({
                                        width: "100%",
                                        alignItems: "Center",
                                        items: [
                                            new sap.ui.core.Icon({ src: "sap-icon://filter", size: "0.9rem", color: "#0070f2" }).addStyleClass("sapUiTinyMarginEnd"),
                                            new Label({ text: "Filtrar:", design: "Bold" }).addStyleClass("sapUiTinyMarginEnd"),
                                            inpFiltro
                                        ]
                                    }).addStyleClass("sapUiTinyMarginBottom"),
                                    new HBox({
                                        width: "100%",
                                        justifyContent: "SpaceBetween",
                                        alignItems: "Center",
                                        items: [
                                            new HBox({
                                                items: [
                                                    new Button({
                                                        icon: "sap-icon://sort-ascending",
                                                        text: "A-Z",
                                                        tooltip: "Ordenar crescente",
                                                        type: "Transparent",
                                                        press: function () {
                                                            var oBind = oTable.getBinding("items");
                                                            if (oBind) { oBind.sort(new Sorter(sPath, false)); }
                                                            oPop.close();
                                                        }
                                                    }),
                                                    new Button({
                                                        icon: "sap-icon://sort-descending",
                                                        text: "Z-A",
                                                        tooltip: "Ordenar decrescente",
                                                        type: "Transparent",
                                                        press: function () {
                                                            var oBind = oTable.getBinding("items");
                                                            if (oBind) { oBind.sort(new Sorter(sPath, true)); }
                                                            oPop.close();
                                                        }
                                                    })
                                                ]
                                            }),
                                            new Button({
                                                text: "Limpar",
                                                type: "Transparent",
                                                press: function () {
                                                    delete mFiltrosColuna[sPath];
                                                    if (oHdr.removeStyleClass) { oHdr.removeStyleClass("spsColFiltrada"); }
                                                    fnAplicarFiltrosTabela();
                                                    oPop.close();
                                                }
                                            })
                                        ]
                                    })
                                ]
                            }).addStyleClass("sapUiSmallMargin"),
                            afterClose: function () {
                                if (oPop && !oPop.bIsDestroyed) { oPop.destroy(); }
                            }
                        });
                        that.getView().addDependent(oPop);
                        oPop.openBy(oHdr);
                        setTimeout(function () {
                            if (inpFiltro && !inpFiltro.bIsDestroyed) { inpFiltro.focus(); }
                        }, 60);
                    };

                    oHdr.attachBrowserEvent("click", fnAbrirMenuColuna);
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
                var sSalva = localStorage.getItem("sps_aba_atual");
                if ((sSalva === "usuarios_clientes" || sSalva === "usuarios_perfis") && !u.superuser_sap && u.perfil !== "ADMIN" && u.perfil !== "GESTOR") {
                    sSalva = "painel";
                }
                var sInicial = (sSalva && MAPA_PAGINAS[sSalva]) ? sSalva : "painel";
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

        _carregarCarteiraAtual: function (cid, forcar) {
            var that = this;
            var oModel = this._model();
            var oView = this.getView();
            if (cid === null || cid === undefined || isNaN(cid)) { return; }

            var reqToken = (this._reqClienteToken || 0) + 1;
            this._reqClienteToken = reqToken;

            if (oView) {
                oView.setBusyIndicatorDelay(0);
                oView.setBusy(true);
            }

            if (cid > 0) {
                window.PortalApp.obterSimulacao(cid).then(function (sim) {
                    if (that._reqClienteToken !== reqToken) { return; }
                    oModel.setProperty("/simulacao", sim || { ativa: false });
                }).catch(function () {
                    if (that._reqClienteToken !== reqToken) { return; }
                    oModel.setProperty("/simulacao", { ativa: false });
                });
            } else {
                oModel.setProperty("/simulacao", { ativa: false });
            }

            window.PortalApp.obterAtualCliente(cid, !!forcar).then(function (proc) {
                if (that._reqClienteToken !== reqToken) { return; }
                // Atualização atômica em 1 único ciclo de renderização do SAP UI5 (sem 22 re-renders seguidos)
                var dadosAtuais = oModel.getData();
                Object.assign(dadosAtuais, proc);
                oModel.refresh(false);
                var sAba = oModel.getProperty("/abaAtual") || "painel";
                if (sAba === "insumos") {
                    that.onFiltrarInsumos();
                } else {
                    that.onFiltrarPainel();
                }
                if (["resumo", "extrato", "pedidos", "simulador", "vencer"].indexOf(sAba) >= 0) {
                    that._carregarDadosDaAba(sAba);
                }
            }).catch(function () {
                if (that._reqClienteToken !== reqToken) { return; }
                var vazio = window.PortalApp.processarCarteiraAtual(null);
                var dadosAtuais = oModel.getData();
                Object.assign(dadosAtuais, vazio);
                oModel.refresh(false);
            }).finally(function () {
                if (that._reqClienteToken === reqToken && oView) {
                    oView.setBusy(false);
                }
            });
        },

        onTrocarCliente: function (oEvent) {
            var oItem = oEvent.getParameter("selectedItem");
            if (!oItem) { return; }
            var sKey = oItem.getKey();
            localStorage.setItem("sps_cliente_id", sKey);
            var oModel = this._model();
            var bMais = !!oModel.getProperty("/filtroPainel/verMaisColunas");
            oModel.getData().clienteSelecionado = sKey;
            oModel.getData().filtroPainel = {
                busca: "",
                grupo: "todos",
                cliente: "",
                pedido: "",
                mes: "",
                tipo: "",
                soPriorizados: false,
                verMaisColunas: bMais
            };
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

        onIrParaPainel: function () {
            this._navegarParaAba("painel");
        },

        _carregarDadosDaAba: function (sKey) {
            switch (sKey) {
                case "painel": this.onFiltrarPainel(); break;
                case "resumo": this.onCarregarResumoMensal(); break;
                case "insumos": this.onFiltrarInsumos(); break;
                case "pedidos": this.onCarregarAjustesPC(); break;
                case "extrato": this.onCarregarExtratoSelecionado(); break;
                case "vencer": this.onCarregarInsumosVencer(); break;
                case "simulador": this.onCarregarSimulador(); break;
                case "gestor": this.onCarregarGestor(); break;
                case "usuarios_clientes": this.onCarregarMatplanClientes(); break;
                case "usuarios_perfis": this.onCarregarUsuariosPerfis(); break;
                default: break;
            }
        },

        // ==================== 1. PAINEL DE PEDIDOS ====================
        onKpiPainelTodos: function () { this._setGrupoPainel("todos", false); },
        onKpiPainelNoPrazo: function () { this._setGrupoPainel("no_prazo", false); },
        onKpiPainelAtrasa: function () { this._setGrupoPainel("atrasa", false); },
        onKpiPainelComprar: function () { this._setGrupoPainel("comprar", false); },
        onKpiPainelProduzidos: function () { this._setGrupoPainel("produzidos", false); },
        onKpiPainelPriorizados: function () {
            var oModel = this._model();
            var bAtual = !!oModel.getProperty("/filtroPainel/soPriorizados");
            oModel.setProperty("/filtroPainel/soPriorizados", !bAtual);
            this.onFiltrarPainel();
        },

        _setGrupoPainel: function (sGrupo, bSoPrio) {
            var oModel = this._model();
            oModel.setProperty("/filtroPainel/grupo", sGrupo);
            oModel.setProperty("/filtroPainel/soPriorizados", !!bSoPrio);
            this.onFiltrarPainel();
        },

        onLimparFiltrosPainel: function () {
            var oModel = this._model();
            var bMais = !!oModel.getProperty("/filtroPainel/verMaisColunas");
            oModel.setProperty("/filtroPainel", {
                busca: "",
                grupo: "todos",
                cliente: "",
                pedido: "",
                mes: "",
                tipo: "",
                soPriorizados: false,
                verMaisColunas: bMais
            });
            this.onFiltrarPainel();
        },

        onFiltrarPainel: function () {
            var oModel = this._model();
            var lista = oModel.getProperty("/painel") || [];
            var fp = oModel.getProperty("/filtroPainel") || {};
            var q = String(fp.busca || "").trim().toLowerCase();
            var g = fp.grupo || "todos";

            var filt = lista.filter(function (p) {
                var sit = String(p.situacao || "");
                if (g === "no_prazo" && sit !== "NO PRAZO") { return false; }
                if (g === "atrasa" && sit.indexOf("ATRASA") !== 0) { return false; }
                if (g === "comprar" && sit.indexOf("COMPRAR") < 0) { return false; }
                if (g === "produzidos" && ["PRODUZIDO", "PRODUZINDO", "REPROVADO"].indexOf(sit) < 0) { return false; }
                if (fp.soPriorizados && (p.prioridade === null || p.prioridade === undefined)) { return false; }
                if (fp.cliente && p.cliente !== fp.cliente) { return false; }
                if (fp.pedido && p.pedido_cliente !== fp.pedido) { return false; }
                if (fp.mes && String(p.entrega_considerada || "").slice(0, 7) !== fp.mes) { return false; }
                if (fp.tipo === "PV" && !p.ped_lipson) { return false; }
                if (fp.tipo === "OP" && (p.ped_lipson || String(p._pedidoCurto || "").toUpperCase().indexOf("OP") !== 0)) { return false; }
                if (!q) { return true; }
                var txt = [p.pa, p.produto, p.pedido_cliente, p.cliente, p.situacao, p.o_que_falta].join(" ").toLowerCase();
                return txt.indexOf(q) >= 0;
            });
            oModel.setProperty("/painelFiltrado", filt);
            this._atualizarDestaqueKpis();
        },

        onClicarMesVisaoGeral: function (oEvent) {
            var oMes = oEvent.getSource().getBindingContext("session").getObject();
            if (oMes && oMes.mes && oMes.mes !== "sem data") {
                this._model().setProperty("/filtroPainel/mes", oMes.mes);
                this._navegarParaAba("painel");
            }
        },

        _temImportacao: function (iid) {
            return iid !== null && iid !== undefined && iid !== "";
        },

        onExportarPainelExcel: function () {
            var iid = this._model().getProperty("/importacaoId");
            if (!this._temImportacao(iid)) { MessageToast.show("Sem carteira ativa."); return; }
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/exportar/painel");
        },

        onBaixarRelatorioCliente: function () {
            var iid = this._model().getProperty("/importacaoId");
            if (!iid || Number(iid) <= 0) { MessageToast.show("Selecione um cliente específico."); return; }
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/relatorio-cliente");
        },

        onManterDecisaoPendente: function (oEvent) {
            var that = this;
            var cid = this._cid();
            var oPend = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.resolverDecisaoPendente(cid, oPend.decisao_id, "manter", oPend.entrega_nova).then(function () {
                MessageToast.show("Decisão mantida na nova data!");
                that._carregarCarteiraAtual(cid);
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onDescartarDecisaoPendente: function (oEvent) {
            var that = this;
            var cid = this._cid();
            var oPend = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.resolverDecisaoPendente(cid, oPend.decisao_id, "descartar", null).then(function () {
                MessageToast.show("Decisão descartada.");
                that._carregarCarteiraAtual(cid);
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        // ---- Modal [+] Detalhes do PA (explosão insumo a insumo + mensagem + decisões)
        onAbrirDetalhePA: function (oEvent) {
            if (this._dlgDetalhePA && !this._dlgDetalhePA.bIsDestroyed) {
                return;
            }
            var that = this;
            var oModel = this._model();
            var oLinha = oEvent.getSource().getBindingContext("session").getObject();
            if (!oLinha) { return; }
            var menu = oModel.getProperty("/menu") || {};
            var cid = oLinha.cliente_id || this._cid();

            var inpPrio = new Input({ value: oLinha.prioridade !== null && oLinha.prioridade !== undefined ? String(oLinha.prioridade) : "", width: "90px", placeholder: "1, 2...", editable: !!menu.podeEditar });
            var inpPrioGeral = new Input({ value: oLinha.prioridade_geral !== null && oLinha.prioridade_geral !== undefined ? String(oLinha.prioridade_geral) : "", width: "90px", placeholder: "Geral", editable: !!menu.editaPrioGeral });
            var inpDataMan = new Input({ value: oLinha.data_manual || "", width: "135px", placeholder: "AAAA-MM-DD", editable: !!(menu.alteraDataPV && !oLinha.data_programada) });
            var selSit = new Select({
                width: "160px",
                selectedKey: oLinha.situacao_pa || "A PRODUZIR",
                enabled: !!menu.podeEditar,
                items: ["A PRODUZIR", "GL FABRICADO", "PRODUZINDO", "PRODUZIDO", "REPROVADO"].map(function (s) {
                    return new Item({ key: s, text: s });
                })
            });
            var inpLt = new Input({ value: oLinha.lt_producao !== null && oLinha.lt_producao !== undefined ? String(oLinha.lt_producao) : "", width: "95px", placeholder: String(oLinha.lt_considerado || 32), editable: !!menu.podeEditar });
            var inpObs = new Input({ value: oLinha.observacao || "", width: "220px", placeholder: "Observação do planejador", editable: !!menu.podeEditar });

            var oTblIns = new Table({
                noDataText: "Sem insumos explodidos para este PA.",
                columns: [
                    new Column({ width: "120px", header: new Text({ text: "Código Item" }) }),
                    new Column({ width: "92px", header: new Text({ text: "Depósito" }) }),
                    new Column({ width: "190px", header: new Text({ text: "Descrição" }) }),
                    new Column({ width: "100px", hAlign: "End", header: new Text({ text: "(−) Consumo" }) }),
                    new Column({ width: "140px", hAlign: "End", header: new Text({ text: "Saldo antes → depois" }) }),
                    new Column({ header: new Text({ text: "Falta deste PA e como resolver" }) }),
                    new Column({ width: "100px", hAlign: "Center", header: new Text({ text: "Completo em" }) }),
                    new Column({ width: "140px", header: new Text({ text: "Situação" }) })
                ]
            });

            var dlg;
            var aInsDetalhe = window.PortalApp.prepararInsumosDetalhePA(oLinha);
            aInsDetalhe.forEach(function (ins) {
                var oTxtCod = new Text({ text: ins._codItem || window.PortalApp.codItem(ins.codigo) }).addStyleClass("spsMono");
                var oTxtDep = new Text({ text: ins._deposito || window.PortalApp.codDeposito(ins.codigo) }).addStyleClass("spsDepBadge");
                var oTxtDesc = new Text({ text: ins._descLimpa || window.PortalApp.descLimpa(ins.descricao) }).addStyleClass("spsTextSmall");
                oTblIns.addItem(new ColumnListItem({
                    type: "Active",
                    vAlign: "Middle",
                    press: function () {
                        if (dlg) { dlg.close(); }
                        oModel.setProperty("/extratoDados/codigoSelecionado", ins.codigo);
                        that._navegarParaAba("extrato");
                    },
                    cells: [
                        oTxtCod,
                        oTxtDep,
                        oTxtDesc,
                        new Text({ text: ins._consumoFmt }),
                        new Text({ text: ins._saldoAntesDepois }),
                        new ObjectStatus({ text: ins._comoResolver, state: ins._state }),
                        new Text({ text: ins._chegaFmt }),
                        new ObjectStatus({ text: ins.situacao, state: ins._state })
                    ]
                }));
            });

            var bGravando = false;
            var btnGravar = null;
            var fnFecharDialog = function () {
                if (dlg && !dlg.bIsDestroyed) {
                    if (dlg.isOpen && dlg.isOpen()) {
                        dlg.close();
                    } else {
                        dlg.destroy();
                        dlg = null;
                    }
                }
            };

            var fnAbrirModalMotivoImpacto = function (d, extraAtual) {
                var aMotivos = (d.motivos && d.motivos.length) ? d.motivos : [
                    "Urgência comercial / pedido prioritário do cliente",
                    "Antecipação solicitada pelo cliente",
                    "Aproveitamento de lote / campanha de produção",
                    "Falta parcial em outro pedido da fila",
                    "Alinhamento PCP / Diretoria",
                    "Outro"
                ];
                var selMotivo = new Select({
                    width: "100%",
                    items: aMotivos.map(function (m) { return new Item({ key: m, text: m }); })
                });
                var txtDet = new TextArea({
                    rows: 2,
                    width: "100%",
                    value: inpObs.getValue() || "",
                    placeholder: "Detalhe / justificativa (obrigatório se escolher 'Outro')"
                });
                var aLinhasPioram = (d.pioraram || []).slice(0, 8).map(function (p) {
                    return "• " + (p.cliente ? (p.cliente + " · ") : "") + p.pa + " (Pedido " + window.PortalApp.pedCurto(p.pedido) + "): "
                        + window.PortalApp.fmtData(p.antes) + " → " + window.PortalApp.fmtData(p.depois);
                });
                var sResumoImpacto = (d.erro || "Informe o motivo desta priorização.")
                    + (aLinhasPioram.length ? ("\n\nLinhas impactadas:\n" + aLinhasPioram.join("\n")) : "");

                var dlgMot = new Dialog({
                    title: "Confirmar impacto e motivo da prioridade",
                    contentWidth: "520px",
                    content: new VBox({
                        class: "sapUiSmallMargin",
                        items: [
                            new Text({ text: sResumoImpacto, class: "sapUiSmallMarginBottom" }),
                            new Label({ text: "Motivo da priorização", required: true }),
                            selMotivo,
                            new Label({ text: "Observação / detalhe", class: "sapUiSmallMarginTop" }),
                            txtDet
                        ]
                    }),
                    beginButton: new Button({
                        text: "Confirmar e Gravar",
                        type: "Emphasized",
                        press: function () {
                            var sMot = selMotivo.getSelectedKey();
                            var sDet = txtDet.getValue().trim();
                            if (sMot === "Outro" && !sDet) {
                                MessageToast.show("Escreva o detalhe para o motivo 'Outro'.");
                                return;
                            }
                            dlgMot.close();
                            fnEnviarDecisao(Object.assign({}, extraAtual, {
                                motivo: sMot,
                                observacao_motivo: sDet
                            }));
                        }
                    }),
                    endButton: new Button({
                        text: "Cancelar",
                        press: function () { dlgMot.close(); }
                    }),
                    afterClose: function () {
                        if (dlgMot && !dlgMot.bIsDestroyed) { dlgMot.destroy(); }
                    }
                });
                that.getView().addDependent(dlgMot);
                dlgMot.open();
            };

            var fnEnviarDecisao = function (extra) {
                if (bGravando) { return; }
                if (!cid || cid <= 0) {
                    MessageBox.warning("Selecione um cliente específico (ou uma linha com cliente identificado) para gravar decisões.");
                    return;
                }
                if (!dlg || dlg.bIsDestroyed) { return; }

                var corpo = Object.assign({
                    pa: oLinha.pa,
                    pedido: oLinha.pedido_cliente,
                    entrega_pdv: oLinha.entrega_pdv,
                    ocorrencia: oLinha.ocorrencia || 1,
                    prioridade: inpPrio.getValue().trim() === "" ? null : Number(inpPrio.getValue().trim()),
                    prioridade_geral: inpPrioGeral.getValue().trim() === "" ? null : Number(inpPrioGeral.getValue().trim()),
                    data_manual: inpDataMan.getValue().trim() || null,
                    situacao: selSit.getSelectedKey(),
                    lt_producao: inpLt.getValue().trim() === "" ? null : Number(inpLt.getValue().trim()),
                    observacao: inpObs.getValue()
                }, extra || {});

                bGravando = true;
                if (btnGravar && !btnGravar.bIsDestroyed) { btnGravar.setEnabled(false); }
                dlg.setBusyIndicatorDelay(0);
                dlg.setBusy(true);

                window.PortalApp.salvarDecisaoPainel(cid, corpo).then(function (r) {
                    bGravando = false;
                    if (dlg && !dlg.bIsDestroyed) { dlg.setBusy(false); }
                    MessageToast.show((r && r.aviso) ? r.aviso : "Decisão gravada e carteira recalculada!");
                    fnFecharDialog();
                    that._carregarCarteiraAtual(that._cid(), true);
                }).catch(function (err) {
                    bGravando = false;
                    if (dlg && !dlg.bIsDestroyed) { dlg.setBusy(false); }
                    if (btnGravar && !btnGravar.bIsDestroyed) { btnGravar.setEnabled(true); }

                    var d = (err && err.dados) || {};
                    if (err && err.status === 409 && d.precisa_renumerar) {
                        var listaTxt = (d.renumerar || []).map(function (x) {
                            return x.pa + " (" + window.PortalApp.pedCurto(x.pedido) + "): #" + x.de + " → #" + x.para;
                        }).join("\n");
                        setTimeout(function () {
                            MessageBox.confirm("Esta prioridade já existe neste cliente. Deseja confirmar e renumerar?\n\n" + listaTxt, {
                                onClose: function (sAction) {
                                    if (sAction === MessageBox.Action.OK) {
                                        setTimeout(function () {
                                            fnEnviarDecisao(Object.assign({}, extra, { confirma_renumerar: true }));
                                        }, 60);
                                    }
                                }
                            });
                        }, 40);
                        return;
                    }
                    if (err && err.status === 409 && d.precisa_motivo) {
                        setTimeout(function () {
                            fnAbrirModalMotivoImpacto(d, extra);
                        }, 60);
                        return;
                    }
                    setTimeout(function () {
                        MessageBox.error((err && err.message) || "Erro ao gravar decisão.");
                    }, 40);
                });
            };

            btnGravar = new Button({
                text: "Gravar Decisões",
                type: "Emphasized",
                icon: "sap-icon://save",
                press: function () { fnEnviarDecisao({}); }
            });

            dlg = new Dialog({
                title: oLinha.pa + " — " + oLinha._produtoLimpo + " (" + (oLinha.ped_lipson ? ("PV SAP " + oLinha.ped_lipson + " · Cli. " + oLinha._pedidoCurto) : ("Pedido " + oLinha._pedidoCurto)) + ")",
                contentWidth: "1080px",
                contentHeight: "620px",
                resizable: true,
                draggable: true,
                content: new VBox({
                    class: "sapUiSmallMargin",
                    items: [
                        new Panel({
                            headerText: "Mensagem pronta para o cliente",
                            class: "sapUiSmallMarginBottom",
                            content: new HBox({
                                alignItems: "Center",
                                justifyContent: "SpaceBetween",
                                items: [
                                    new Text({ text: oLinha.mensagem || "—" }),
                                    new Button({
                                        text: "Copiar mensagem",
                                        icon: "sap-icon://copy",
                                        press: function () {
                                            if (navigator.clipboard) {
                                                navigator.clipboard.writeText(oLinha.mensagem || "");
                                                MessageToast.show("Mensagem copiada!");
                                            }
                                        }
                                    })
                                ]
                            })
                        }),
                        new Panel({
                            headerText: "Decisões do Planejador / PCP (recalculam a fila na hora)",
                            visible: !!menu.podeEditar,
                            class: "sapUiSmallMarginBottom",
                            content: new HBox({
                                wrap: "Wrap",
                                alignItems: "End",
                                items: [
                                    new VBox({ class: "sapUiSmallMarginEnd", items: [new Label({ text: "Prioridade Cliente" }), inpPrio] }),
                                    new VBox({ class: "sapUiSmallMarginEnd", items: [new Label({ text: "Prioridade Geral" }), inpPrioGeral] }),
                                    new VBox({ class: "sapUiSmallMarginEnd", items: [new Label({ text: "Data Manual" }), inpDataMan] }),
                                    new VBox({ class: "sapUiSmallMarginEnd", items: [new Label({ text: "Situação do PA" }), selSit] }),
                                    new VBox({ class: "sapUiSmallMarginEnd", items: [new Label({ text: "LT Produção (d)" }), inpLt] }),
                                    new VBox({ class: "sapUiSmallMarginEnd", items: [new Label({ text: "Observação" }), inpObs] }),
                                    btnGravar
                                ]
                            })
                        }),
                        new Title({ text: "Explosão de Insumos desta Linha (" + aInsDetalhe.length + ")", level: "H6", class: "sapUiTinyMarginBottom" }),
                        oTblIns
                    ]
                }),
                endButton: new Button({ text: "Fechar", press: fnFecharDialog }),
                afterClose: function () {
                    if (dlg && !dlg.bIsDestroyed) {
                        dlg.destroy();
                    }
                    dlg = null;
                }
            });
            this._dlgDetalhePA = dlg;
            this.getView().addDependent(dlg);
            dlg.open();
        },

        // ---- Modal Mensagens por Pedido do Cliente
        onAbrirMensagensPorPedido: function () {
            var oModel = this._model();
            var painel = oModel.getProperty("/painelFiltrado") || oModel.getProperty("/painel") || [];
            var clis = oModel.getProperty("/clientesMenu") || [];
            var selId = String(oModel.getProperty("/clienteSelecionado"));
            var oCli = clis.filter(function (c) { return String(c.id) === selId; })[0];
            var dtBase = oModel.getProperty("/importacaoInfo/data_base");
            var msgs = window.PortalApp.gerarMensagensPorPedido(painel, oCli ? oCli.nome : "", dtBase);

            var aPanels = msgs.map(function (m) {
                return new Panel({
                    headerText: "Pedido " + m.pedido,
                    class: "sapUiTinyMarginBottom",
                    content: new VBox({
                        items: [
                            new Button({
                                text: "Copiar texto deste pedido",
                                icon: "sap-icon://copy",
                                class: "sapUiTinyMarginBottom",
                                press: function () {
                                    if (navigator.clipboard) {
                                        navigator.clipboard.writeText(m.texto);
                                        MessageToast.show("Texto do pedido " + m.pedido + " copiado!");
                                    }
                                }
                            }),
                            new TextArea({ value: m.texto, rows: 5, width: "100%", editable: false })
                        ]
                    })
                });
            });

            var dlg = new Dialog({
                title: "Mensagens por pedido do cliente (" + msgs.length + ")",
                contentWidth: "760px",
                contentHeight: "540px",
                resizable: true,
                content: new VBox({ class: "sapUiSmallMargin", items: aPanels }),
                endButton: new Button({ text: "Fechar", press: function () { dlg.close(); } }),
                afterClose: function () { dlg.destroy(); }
            });
            this.getView().addDependent(dlg);
            dlg.open();
        },

        // ---- Modal Mudar Data do Pedido de Venda
        onAbrirModalDataPV: function (oEvent) {
            var that = this;
            var oLinha = oEvent.getSource().getBindingContext("session").getObject();
            var cid = oLinha.cliente_id || this._cid();
            var motivos = this._model().getProperty("/motivosPV") || [];

            var inpData = new sap.m.DatePicker({
                value: oLinha.entrega_considerada || oLinha.entrega_pdv || "",
                valueFormat: "yyyy-MM-dd",
                displayFormat: "dd/MM/yyyy",
                placeholder: "dd/mm/aaaa",
                width: "100%"
            });
            var selMot = new Select({
                width: "100%",
                items: motivos.map(function (m) { return new Item({ key: m.key, text: m.text }); })
            });
            var inpObs = new TextArea({ rows: 2, width: "100%", placeholder: "Observação (obrigatória se escolher 'Outro')" });

            var dlg = new Dialog({
                title: "Mudar data do Pedido de Venda — " + oLinha.pa,
                contentWidth: "460px",
                content: new VBox({
                    items: [
                        new Text({ text: (oLinha.ped_lipson ? ("PV SAP " + oLinha.ped_lipson + " · ") : "") + "Pedido " + oLinha._pedidoCurto + " · Entrega atual: " + oLinha._entregaPdvFmt + " · Previsão: " + oLinha._previsaoFmt }).addStyleClass("sapUiSmallMarginBottom"),
                        new Label({ text: "Nova data de entrega" }),
                        inpData,
                        new Label({ text: "Motivo" }).addStyleClass("sapUiSmallMarginTop"),
                        selMot,
                        new Label({ text: "Observação" }).addStyleClass("sapUiSmallMarginTop"),
                        inpObs
                    ]
                }).addStyleClass("sapUiSmallMargin"),
                beginButton: new Button({
                    text: "Gravar nova data",
                    type: "Emphasized",
                    press: function (oBtnEvt) {
                        var oBtn = oBtnEvt.getSource();
                        var sNova = inpData.getValue().trim();
                        var sMot = selMot.getSelectedKey();
                        var sObs = inpObs.getValue().trim();
                        if (!sNova) { MessageToast.show("Informe a nova data."); return; }
                        if (sMot === "Outro" && !sObs) { MessageToast.show("Escreva o motivo na observação."); return; }
                        oBtn.setEnabled(false);
                        dlg.setBusyIndicatorDelay(0);
                        dlg.setBusy(true);
                        window.PortalApp.alterarDataPV(cid, {
                            pa: oLinha.pa,
                            pedido: oLinha.pedido_cliente,
                            entrega_pdv: oLinha.entrega_pdv,
                            ocorrencia: oLinha.ocorrencia || 1,
                            data: sNova,
                            motivo: sMot,
                            observacao: sObs
                        }).then(function (res) {
                            if (dlg && !dlg.bIsDestroyed) {
                                dlg.setBusy(false);
                                if (dlg.isOpen && dlg.isOpen()) { dlg.close(); }
                            }
                            that._carregarCarteiraAtual(that._cid(), true);
                            setTimeout(function () {
                                var sSapMsg = (res.sap && res.sap.mensagem) ? ("\n\nSAP: " + res.sap.mensagem) : "";
                                var sTxt = (res.texto || "Data alterada!") + "\nMelhoram: " + (res.melhoraram || 0) + " · Pioram: " + (res.pioraram || 0) + sSapMsg;
                                if (res.sap && res.sap.ok === false) {
                                    MessageBox.warning(sTxt);
                                } else {
                                    MessageBox.success(sTxt);
                                }
                            }, 80);
                        }).catch(function (e) {
                            if (dlg && !dlg.bIsDestroyed) { dlg.setBusy(false); }
                            if (oBtn && !oBtn.bIsDestroyed) { oBtn.setEnabled(true); }
                            setTimeout(function () { MessageBox.error(e.message); }, 40);
                        });
                    }
                }),
                endButton: new Button({ text: "Cancelar", press: function () { if (dlg && !dlg.bIsDestroyed && dlg.isOpen()) { dlg.close(); } } }),
                afterClose: function () { if (dlg && !dlg.bIsDestroyed) { dlg.destroy(); } }
            });
            this.getView().addDependent(dlg);
            dlg.open();
        },

        // ==================== 3. RESUMO DE INSUMOS POR MÊS ====================
        onCarregarResumoMensal: function () {
            var oModel = this._model();
            var oPage = this.byId("page_resumo");
            var iid = oModel.getProperty("/importacaoId");
            if (!this._temImportacao(iid)) { return; }
            var base = oModel.getProperty("/resumoMensalDados/base") || "necessidade";
            var valor = oModel.getProperty("/resumoMensalDados/valor") || "necessidade";
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterResumoMensal(iid, base, valor).then(function (r) {
                var meses = (r && r.meses) || [];
                var linhas = ((r && r.linhas) || []).map(function (l) {
                    var sep = window.PortalApp.separarCodigoDeposito(l.codigo);
                    var setFalta = {};
                    (l.meses_falta || []).forEach(function (mf) { setFalta[mf] = true; });
                    var chips = [];
                    var partes = [];
                    meses.forEach(function (m) {
                        var v = (l.meses && l.meses[m]) || 0;
                        if (v) {
                            var rot = window.PortalApp.rotMes(m);
                            var valFmt = window.PortalApp.fmtNum(v);
                            var bFalta = !!setFalta[m];
                            var txt = rot + ": " + valFmt;
                            partes.push(txt);
                            chips.push({
                                mes: rot,
                                valorFmt: valFmt,
                                falta: bFalta,
                                texto: txt,
                                state: bFalta ? "Error" : "None"
                            });
                        }
                    });
                    if (Number(l.sem_data) > 0) {
                        var sdFmt = window.PortalApp.fmtNum(l.sem_data);
                        var txtSd = "sem data: " + sdFmt;
                        partes.push(txtSd);
                        chips.push({
                            mes: "sem data",
                            valorFmt: sdFmt,
                            falta: !!l.sem_data_falta,
                            texto: txtSd,
                            state: l.sem_data_falta ? "Warning" : "None"
                        });
                    }
                    var nFalta = chips.filter(function (c) { return c.falta; }).length;
                    var primeiroFalta = chips.filter(function (c) { return c.falta; })[0];
                    var primeiro = primeiroFalta || chips[0];
                    return Object.assign({}, l, {
                        _codItem: sep.item,
                        _deposito: sep.deposito,
                        _descLimpa: window.PortalApp.descLimpa(l.descricao),
                        _mesesResumo: partes.join("  |  ") || "—",
                        _mesesChips: chips,
                        _qtdMesesTexto: nFalta > 0 ? (nFalta + " de " + chips.length + " c/ falta") : (chips.length + " mês(es)"),
                        _qtdMesesState: nFalta > 0 ? "Error" : "Success",
                        _primeiroMesTexto: primeiro ? primeiro.texto : "—",
                        _primeiroMesState: primeiro ? primeiro.state : "None"
                    });
                });
                oModel.setProperty("/resumoMensalDados/mesesTexto", meses.map(window.PortalApp.rotMes).join(", ") || "—");
                oModel.setProperty("/resumoMensalDados/linhas", linhas);
            }).catch(function (e) {
                MessageToast.show((e && e.message) || "Erro ao carregar Resumo de Insumos por Mês.");
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        onAbrirMesesInsumo: function (oEvent) {
            var that = this;
            var oLinha = oEvent.getSource().getBindingContext("session").getObject();
            if (!oLinha) { return; }
            var aMeses = oLinha._mesesChips || [];
            var oTbl = new Table({
                noDataText: "Sem valores mensais para este insumo.",
                columns: [
                    new Column({ width: "120px", header: new Text({ text: "Mês" }) }),
                    new Column({ hAlign: "End", header: new Text({ text: "Quantidade (" + (oLinha.um || "UN") + ")" }) }),
                    new Column({ width: "130px", hAlign: "Center", header: new Text({ text: "Situação" }) })
                ]
            });
            aMeses.forEach(function (m) {
                oTbl.addItem(new ColumnListItem({
                    vAlign: "Middle",
                    cells: [
                        new Text({ text: m.mes }).addStyleClass("spsBoldText"),
                        new Text({ text: m.valorFmt }).addStyleClass(m.falta ? "spsNumRed" : "spsNumText"),
                        new ObjectStatus({ text: m.falta ? "Com falta" : "OK", state: m.state })
                    ]
                }));
            });
            var dlg = new Dialog({
                title: (oLinha._codItem || oLinha.codigo) + " [" + (oLinha._deposito || "—") + "] — " + (oLinha._descLimpa || ""),
                contentWidth: "460px",
                resizable: true,
                draggable: true,
                content: new VBox({
                    class: "sapUiSmallMargin",
                    items: [
                        new HBox({
                            wrap: "Wrap",
                            class: "sapUiSmallMarginBottom",
                            items: [
                                new ObjectStatus({ text: "Disp.: " + window.PortalApp.fmtNum(oLinha.disponivel), state: "Information" }).addStyleClass("sapUiSmallMarginEnd"),
                                new ObjectStatus({ text: "PCs: " + window.PortalApp.fmtNum(oLinha.pedidos), state: "Information" }).addStyleClass("sapUiSmallMarginEnd"),
                                new ObjectStatus({ text: "Comprar: " + window.PortalApp.fmtNum(oLinha.comprar_total), state: Number(oLinha.comprar_total) > 0 ? "Error" : "Success" })
                            ]
                        }),
                        oTbl
                    ]
                }),
                beginButton: new Button({
                    text: "Abrir Extrato",
                    icon: "sap-icon://detail-view",
                    type: "Emphasized",
                    press: function () {
                        dlg.close();
                        that._model().setProperty("/extratoDados/codigoSelecionado", oLinha.codigo);
                        that._navegarParaAba("extrato");
                    }
                }),
                endButton: new Button({ text: "Fechar", press: function () { dlg.close(); } }),
                afterClose: function () { if (dlg && !dlg.bIsDestroyed) { dlg.destroy(); } }
            });
            this.getView().addDependent(dlg);
            dlg.open();
        },

        onExportarResumoMensalExcel: function () {
            var oModel = this._model();
            var iid = oModel.getProperty("/importacaoId");
            if (!this._temImportacao(iid)) { return; }
            var base = oModel.getProperty("/resumoMensalDados/base") || "necessidade";
            var valor = oModel.getProperty("/resumoMensalDados/valor") || "necessidade";
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/exportar-resumo-mensal?base=" + base + "&valor=" + valor);
        },

        // ==================== 4. INSUMOS E COMPRAS ====================
        _setGrupoInsumos: function (sGrupo) {
            this._model().setProperty("/filtroInsumos/grupo", sGrupo);
            this.onFiltrarInsumos();
        },

        onLimparFiltrosInsumos: function () {
            var oModel = this._model();
            var bMais = !!oModel.getProperty("/filtroInsumos/verMaisColunas");
            oModel.setProperty("/filtroInsumos", {
                busca: "",
                grupo: "todos",
                dono: "",
                verIgnorados: false,
                verMaisColunas: bMais
            });
            this.onFiltrarInsumos();
        },

        onFiltrarInsumos: function () {
            var oModel = this._model();
            var lista = oModel.getProperty("/insumos") || [];
            var fi = oModel.getProperty("/filtroInsumos") || {};
            var q = String(fi.busca || "").trim().toLowerCase();
            var g = fi.grupo || "todos";
            var dono = fi.dono || "";
            var verIgn = !!fi.verIgnorados;

            oModel.setProperty("/kpisInsumos", window.PortalApp.calcularKpisInsumos(lista, verIgn, dono));

            var filt = lista.filter(function (i) {
                if (i.descricao === "sem necessidade de compra") { return false; }
                if (!verIgn && i.ignorado) { return false; }
                if (dono && i.dono !== dono) { return false; }

                var sit = String(i.situacao || "");
                var bCliEnv = !!i._clienteEnvia;
                if (g === "falta" && !(Number(i.falta_nas_datas) < 0)) { return false; }
                if (g === "comprar" && !(sit.indexOf("COMPRAR") >= 0 && !bCliEnv)) { return false; }
                if (g === "enviar" && !(sit.indexOf("COMPRAR") >= 0 && bCliEnv)) { return false; }
                if (g === "antecipar" && sit.indexOf("ANTECIPAR") < 0) { return false; }
                if (g === "urgente" && sit.indexOf("URGENTE") < 0) { return false; }
                if (g === "excesso" && !i.alerta_excesso) { return false; }

                if (!q) { return true; }
                return [i.codigo, i._codItem, i._deposito, i.codigo_cliente, i.descricao, i.dono, i._sitTela, i._proximaAcao].join(" ").toLowerCase().indexOf(q) >= 0;
            });
            oModel.setProperty("/insumosFiltrados", filt);
            this._atualizarDestaqueKpis();
        },

        onAbrirDetalheInsumo: function (oEvent) {
            var that = this;
            var oModel = this._model();
            var oIns = oEvent.getSource().getBindingContext("session").getObject();
            if (!oIns) { return; }

            var aItens = [];
            if (oIns.alerta_excesso) {
                aItens.push(new ObjectStatus({
                    text: oIns.alerta_excesso,
                    state: oIns.alerta_grave ? "Error" : "Warning",
                    icon: "sap-icon://alert"
                }).addStyleClass("sapUiSmallMarginBottom"));
            }

            // Resumo numérico rápido no topo do modal
            aItens.push(new HBox({
                wrap: "Wrap",
                class: "sapUiSmallMarginBottom",
                items: [
                    new ObjectStatus({ text: "Disponível: " + oIns._dispFmt + " " + (oIns.um || ""), state: "Information" }).addStyleClass("sapUiMediumMarginEnd"),
                    new ObjectStatus({ text: "PCs Abertos: " + oIns._pcsFmt + " " + (oIns.um || ""), state: "Information" }).addStyleClass("sapUiMediumMarginEnd"),
                    new ObjectStatus({ text: "Necessidade: " + oIns._necFmt + " " + (oIns.um || ""), state: "None" }).addStyleClass("sapUiMediumMarginEnd"),
                    new ObjectStatus({ text: "Saldo Final: " + oIns._saldoFmt + " " + (oIns.um || ""), state: Number(oIns.saldo_final) < 0 ? "Error" : "Success" }).addStyleClass("sapUiMediumMarginEnd"),
                    new ObjectStatus({ text: "Situação: " + (oIns._sitTela || oIns.situacao), state: oIns._state })
                ]
            }));

            // Renderiza cards mês a mês a partir de oIns.plano.passos (igual ao PlanoInsumo.tsx)
            var oPlano = oIns.plano;
            var aPlanoCards = [];
            if (oPlano && Array.isArray(oPlano.passos) && oPlano.passos.length > 0) {
                var r = oPlano.resumo || {};
                var aSelosResumo = [];
                if (Number(r.antecipar) > 0) {
                    aSelosResumo.push(new ObjectStatus({
                        text: "Antecipar " + window.PortalApp.fmtNum(r.antecipar) + " " + (oIns.um || "") + " (" + (r.pedidos_antecipar || 0) + " PC)",
                        state: "Warning",
                        icon: "sap-icon://history"
                    }).addStyleClass("sapUiMediumMarginEnd"));
                }
                if (Number(r.comprar) > 0) {
                    var sHoje = Number(r.comprar_hoje) > 0
                        ? (Number(r.comprar_hoje) < Number(r.comprar) - 0.0001
                            ? " · " + window.PortalApp.fmtNum(r.comprar_hoje) + " pedir hoje"
                            : " · pedir hoje")
                        : "";
                    aSelosResumo.push(new ObjectStatus({
                        text: (oIns._clienteEnvia ? "Cobrar envio de " : "Comprar ") + window.PortalApp.fmtNum(r.comprar) + " " + (oIns.um || "") + sHoje,
                        state: "Error",
                        icon: "sap-icon://cart"
                    }).addStyleClass("sapUiMediumMarginEnd"));
                }
                if (aSelosResumo.length > 0) {
                    aPlanoCards.push(new HBox({ wrap: "Wrap", class: "sapUiTinyMarginBottom", items: aSelosResumo }));
                }

                oPlano.passos.forEach(function (x) {
                    var sCab = (x.vencido ? "JÁ VENCIDO" : (x.rotulo || x.mes)) + " — ";
                    if (Number(x.receber) > 0.0001) {
                        sCab += "receber " + window.PortalApp.fmtNum(x.receber) + " " + (oIns.um || "") + " "
                            + (x.vencido ? "o quanto antes" : (x.ate_e_hoje ? "até HOJE (" + window.PortalApp.fmtData(x.ate) + ")" : "até " + window.PortalApp.fmtData(x.ate) + " (1ª falta do mês)"));
                    } else {
                        sCab += "coberto por PC que já devia ter chegado ou chega hoje";
                    }

                    var aAcoesMes = [new Text({ text: sCab }).addStyleClass("spsBoldText sapUiTinyMarginBottom")];
                    if (x.vencido && x.de) {
                        var sFaixa = x.de === x.ate_original
                            ? ("Necessidade de " + window.PortalApp.fmtData(x.de) + " — já passou")
                            : ("Necessidades de " + window.PortalApp.fmtData(x.de) + " a " + window.PortalApp.fmtData(x.ate_original) + " — já passaram");
                        aAcoesMes.push(new Text({ text: sFaixa }).addStyleClass("spsSubText sapUiTinyMarginBottom"));
                    }

                    (x.cobrar || []).forEach(function (cb) {
                        var sCob = cb.hoje
                            ? ("• Confirmar recebimento do PC " + cb.numero + ": " + window.PortalApp.fmtNum(cb.quantidade) + " " + (oIns.um || "") + " chegam hoje")
                            : ("• Cobrar PC " + cb.numero + ": " + window.PortalApp.fmtNum(cb.quantidade) + " " + (oIns.um || "") + " atrasados (eram para " + window.PortalApp.fmtData(cb.data) + ")");
                        aAcoesMes.push(new ObjectStatus({ text: sCob, state: cb.hoje ? "Success" : "Warning" }));
                    });

                    (x.antecipar || []).forEach(function (an) {
                        var sAnt = "• Antecipar " + window.PortalApp.fmtNum(an.antecipar) + " " + (oIns.um || "") + " do PC " + an.numero
                            + " (chegada atual: " + window.PortalApp.fmtData(an.chegada) + ")";
                        aAcoesMes.push(new ObjectStatus({ text: sAnt, state: "Warning" }));
                    });

                    if (x.comprar) {
                        var c = x.comprar;
                        var sVerbo = oIns._clienteEnvia ? "Cobrar envio de " : "Comprar ";
                        var sComp = c.lead_time === null || c.lead_time === undefined
                            ? ("• " + sVerbo + window.PortalApp.fmtNum(c.quantidade) + " " + (oIns.um || "") + " — sem lead time cadastrado")
                            : (c.urgente
                                ? ("• " + sVerbo + window.PortalApp.fmtNum(c.quantidade) + " " + (oIns.um || "") + " HOJE (URGENTE) · LT " + c.lead_time + "d · chega " + window.PortalApp.fmtData(c.chega_se_pedir_hoje))
                                : ("• " + sVerbo + window.PortalApp.fmtNum(c.quantidade) + " " + (oIns.um || "") + " · pedir até " + window.PortalApp.fmtData(c.pedir_ate) + " (LT " + c.lead_time + "d)"));
                        aAcoesMes.push(new ObjectStatus({ text: sComp, state: "Error" }));
                    }

                    var oCard = new VBox({ items: aAcoesMes }).addStyleClass("spsPlanoCard");
                    if (x.vencido) {
                        oCard.addStyleClass("spsPlanoCardVencido");
                    }
                    aPlanoCards.push(oCard);
                });
            } else {
                aPlanoCards.push(new Text({
                    text: oIns.o_que_fazer || oIns._proximaAcao || "Nada a fazer — o insumo atende todos os PAs nas datas."
                }).addStyleClass("spsTextSmall"));
            }

            aItens.push(new Panel({
                headerText: "Plano de ação mês a mês",
                class: "sapUiSmallMarginBottom",
                content: new VBox({ items: aPlanoCards })
            }));

            if (oIns.pas_com_falta) {
                aItens.push(new Panel({
                    headerText: "PAs com falta deste insumo",
                    class: "sapUiSmallMarginBottom",
                    content: new TextArea({
                        value: oIns.pas_com_falta,
                        rows: 4,
                        width: "100%",
                        editable: false
                    })
                }));
            }

            if (oIns.pedidos_do_insumo) {
                aItens.push(new Panel({
                    headerText: "Pedidos de compra em aberto deste insumo",
                    class: "sapUiSmallMarginBottom",
                    content: new TextArea({
                        value: oIns.pedidos_do_insumo,
                        rows: 4,
                        width: "100%",
                        editable: false
                    })
                }));
            }

            var dlg = new Dialog({
                title: (oIns._codItem || oIns.codigo) + " [Depósito " + (oIns._deposito || "—") + "] — " + (oIns._descLimpa || oIns.descricao),
                contentWidth: "780px",
                resizable: true,
                draggable: true,
                content: new VBox({ class: "sapUiSmallMargin", items: aItens }),
                beginButton: new Button({
                    text: "Abrir Extrato do Insumo",
                    type: "Emphasized",
                    icon: "sap-icon://list",
                    press: function () {
                        dlg.close();
                        oModel.setProperty("/extratoDados/codigoSelecionado", oIns.codigo);
                        that._navegarParaAba("extrato");
                    }
                }),
                endButton: new Button({ text: "Fechar", press: function () { dlg.close(); } }),
                afterClose: function () { dlg.destroy(); }
            });
            this.getView().addDependent(dlg);
            dlg.open();
        },

        onExportarInsumosExcel: function () {
            var iid = this._model().getProperty("/importacaoId");
            if (!this._temImportacao(iid)) { return; }
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/exportar/insumos");
        },

        // ==================== 5. PEDIDOS DE COMPRA ====================
        onCarregarAjustesPC: function () {
            var oModel = this._model();
            var oPage = this.byId("page_pedidos");
            var cid = this._cid();
            if (cid && cid > 0) {
                if (oPage) {
                    oPage.setBusyIndicatorDelay(0);
                    oPage.setBusy(true);
                }
                window.PortalApp.listarAjustesPC(cid).then(function (aj) {
                    oModel.setProperty("/ajustesPC", aj || []);
                }).catch(function (e) {
                    MessageToast.show((e && e.message) || "Erro ao carregar ajustes de PC.");
                }).finally(function () {
                    if (oPage) { oPage.setBusy(false); }
                });
            } else {
                oModel.setProperty("/ajustesPC", []);
            }
        },

        onExportarPedidosExcel: function () {
            var iid = this._model().getProperty("/importacaoId");
            if (!this._temImportacao(iid)) { return; }
            window.PortalApp.baixarUrl("/api/importacoes/" + iid + "/exportar/pedidos");
        },

        onSalvarAjustePC: function () {
            var that = this;
            var cid = this._cid();
            if (!cid || cid <= 0) { MessageBox.warning("Selecione um cliente específico."); return; }
            var f = this._model().getProperty("/novoAjustePC");
            if (!f.codigo || !f.numero) { MessageToast.show("Informe Código do Insumo e Nº do PC."); return; }
            window.PortalApp.salvarAjustePC(cid, {
                codigo: f.codigo,
                numero: f.numero,
                data: f.data || null,
                quantidade: f.quantidade === "" ? null : Number(f.quantidade),
                observacao: f.observacao || ""
            }).then(function () {
                MessageToast.show("Ajuste aplicado no cálculo!");
                that._model().setProperty("/novoAjustePC", { codigo: "", numero: "", quantidade: "", data: "", observacao: "" });
                that._carregarCarteiraAtual(cid);
                that.onCarregarAjustesPC();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onExcluirAjustePC: function (oEvent) {
            var that = this;
            var cid = this._cid();
            var oAj = oEvent.getSource().getBindingContext("session").getObject();
            window.PortalApp.excluirAjustePC(cid, oAj.id).then(function () {
                MessageToast.show("Ajuste removido.");
                that._carregarCarteiraAtual(cid);
                that.onCarregarAjustesPC();
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        // ==================== 6. EXTRATO DO INSUMO ====================
        onAbrirExtratoDeItem: function (oEvent) {
            var oObj = oEvent.getSource().getBindingContext("session").getObject();
            if (oObj && oObj.codigo) {
                this._model().setProperty("/extratoDados/codigoSelecionado", oObj.codigo);
                this._navegarParaAba("extrato");
            }
        },

        onSelecionarInsumoExtrato: function (oEvent) {
            var oItem = oEvent && oEvent.getParameter && oEvent.getParameter("selectedItem");
            if (oItem && oItem.getKey()) {
                this._model().setProperty("/extratoDados/codigoSelecionado", oItem.getKey());
                this.onCarregarExtratoSelecionado();
            }
        },

        _resolverCodigoExtrato: function () {
            var oModel = this._model();
            var insumos = oModel.getProperty("/insumos") || [];
            var oCb = this.byId("cbExtratoInsumo");
            var cod = "";

            if (oCb) {
                var oSelItem = oCb.getSelectedItem && oCb.getSelectedItem();
                if (oSelItem && oSelItem.getKey()) {
                    cod = oSelItem.getKey();
                } else if (oCb.getSelectedKey && oCb.getSelectedKey()) {
                    cod = oCb.getSelectedKey();
                } else if (oCb.getValue && oCb.getValue().trim()) {
                    var sDigitado = oCb.getValue().trim().toLowerCase();
                    var achado = insumos.filter(function (x) {
                        var codFull = String(x.codigo || "").toLowerCase();
                        var codIt = String(x._codItem || "").toLowerCase();
                        var desc = String(x._descLimpa || x.descricao || "").toLowerCase();
                        return codFull === sDigitado || codIt === sDigitado || (codIt + " — " + desc) === sDigitado || codFull.indexOf(sDigitado) === 0 || codIt.indexOf(sDigitado) === 0 || desc.indexOf(sDigitado) >= 0;
                    })[0];
                    if (achado) {
                        cod = achado.codigo;
                    }
                }
            }

            if (!cod) {
                cod = oModel.getProperty("/extratoDados/codigoSelecionado") || "";
            }
            if ((!cod || !insumos.some(function (x) { return x.codigo === cod; })) && insumos.length > 0) {
                var comFalta = insumos.filter(function (x) { return !x.ignorado && Number(x.falta_nas_datas) < 0; });
                cod = (comFalta[0] || insumos[0]).codigo;
            }
            if (cod) {
                oModel.setProperty("/extratoDados/codigoSelecionado", cod);
                if (oCb && oCb.getSelectedKey() !== cod) {
                    oCb.setSelectedKey(cod);
                }
            }
            return cod;
        },

        onCarregarExtratoSelecionado: function () {
            var oModel = this._model();
            var oPage = this.byId("page_extrato");
            var iid = oModel.getProperty("/importacaoId");
            var cod = this._resolverCodigoExtrato();

            if (!this._temImportacao(iid) || !cod) {
                var vazio = window.PortalApp.processarExtratoInsumo(null, null);
                vazio.codigoSelecionado = cod || "";
                oModel.setProperty("/extratoDados", vazio);
                return;
            }

            var dtBase = oModel.getProperty("/importacaoInfo/data_base");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterExtratoInsumo(iid, cod).then(function (ext) {
                var proc = window.PortalApp.processarExtratoInsumo(ext, dtBase);
                proc.codigoSelecionado = cod;
                oModel.setProperty("/extratoDados", proc);
            }).catch(function (e) {
                MessageToast.show(e.message || "Não foi possível carregar o extrato deste insumo.");
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        // ==================== 7. SIMULAR E VER IMPACTO ====================
        onCarregarSimulador: function () {
            var oModel = this._model();
            var cid = this._cid();
            if (cid && cid > 0) {
                window.PortalApp.obterHistoricoCliente(cid).then(function (ls) {
                    var arr = ls || [];
                    oModel.setProperty("/simularDados/historicoImp", arr);
                    if (arr.length >= 2) {
                        oModel.setProperty("/simularDados/compPara", String(arr[0].id));
                        oModel.setProperty("/simularDados/compDe", String(arr[1].id));
                    }
                }).catch(function () {});
            }
        },

        onCarregarSugestoesMotor: function () {
            var oModel = this._model();
            var iid = oModel.getProperty("/importacaoId");
            if (!this._temImportacao(iid)) { return; }
            var oPage = this.byId("page_simulador");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterSugestoesCarteira(iid).then(function (r) {
                oModel.setProperty("/simularDados/sugestoes", (r && r.sugestoes) || []);
            }).catch(function (e) {
                MessageToast.show(e.message || "Falha ao calcular sugestões.");
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        onTrocarSubAbaSimulador: function (oEvent) {
            var sKey = oEvent.getParameter("key");
            if (sKey === "sugestoes") {
                var aSug = this._model().getProperty("/simularDados/sugestoes") || [];
                if (aSug.length === 0) {
                    this.onCarregarSugestoesMotor();
                }
            }
        },

        onIniciarSimulacao: function () {
            var oModel = this._model();
            var oView = this.getView();
            var cid = this._cid();
            if (!cid || cid <= 0) { MessageBox.warning("Selecione um cliente específico para entrar no Modo Simulação."); return; }
            if (oView) {
                oView.setBusyIndicatorDelay(0);
                oView.setBusy(true);
            }
            window.PortalApp.iniciarSimulacao(cid).then(function (sim) {
                // Ativar simulação começa com 0 mudanças: os dados da carteira já exibidos na tela são idênticos!
                oModel.setProperty("/simulacao", sim || { ativa: true, mudancas: [] });
                MessageToast.show("Modo Simulação ativado!");
            }).catch(function (e) {
                MessageBox.error(e.message);
            }).finally(function () {
                if (oView) { oView.setBusy(false); }
            });
        },

        onGravarSimulacao: function () {
            var that = this;
            var oView = this.getView();
            var cid = this._cid();
            if (oView) {
                oView.setBusyIndicatorDelay(0);
                oView.setBusy(true);
            }
            window.PortalApp.gravarSimulacao(cid, { motivo: "Simulação aprovada no Portal UI5" }).then(function () {
                that._model().setProperty("/simulacao", { ativa: false, mudancas: [] });
                MessageBox.success("Alterações da simulação gravadas oficialmente!");
                that._carregarCarteiraAtual(cid, true);
            }).catch(function (e) {
                if (oView) { oView.setBusy(false); }
                MessageBox.error(e.message);
            });
        },

        onDescartarSimulacao: function () {
            var that = this;
            var oModel = this._model();
            var oView = this.getView();
            var cid = this._cid();
            var aMud = oModel.getProperty("/simulacao/mudancas") || [];
            if (oView) {
                oView.setBusyIndicatorDelay(0);
                oView.setBusy(true);
            }
            window.PortalApp.descartarSimulacao(cid).then(function () {
                oModel.setProperty("/simulacao", { ativa: false, mudancas: [] });
                MessageToast.show("Simulação descartada.");
                if (aMud.length > 0) {
                    that._carregarCarteiraAtual(cid, true);
                } else if (oView) {
                    oView.setBusy(false);
                }
            }).catch(function (e) {
                if (oView) { oView.setBusy(false); }
                MessageBox.error(e.message);
            });
        },

        onAplicarSugestaoMotor: function (oEvent) {
            var that = this;
            var cid = this._cid();
            if (!cid || cid <= 0) { MessageBox.warning("Selecione um cliente específico."); return; }
            var oSug = oEvent.getSource().getBindingContext("session").getObject();
            var acao = (oSug && oSug.acao) || {};
            var p = Promise.resolve();
            (acao.decisoes || []).forEach(function (d) {
                p = p.then(function () {
                    return window.PortalApp.salvarDecisaoPainel(cid, Object.assign({}, d, {
                        motivo: "Sugestão automática do portal",
                        confirma_renumerar: true
                    }));
                });
            });
            (acao.ajustes_pc || []).forEach(function (a) {
                p = p.then(function () {
                    return window.PortalApp.salvarAjustePC(cid, Object.assign({}, a, { observacao: "Sugestão do portal" }));
                });
            });
            p.then(function () {
                MessageToast.show("Sugestão aplicada com sucesso!");
                that._carregarCarteiraAtual(cid);
            }).catch(function (e) { MessageBox.error(e.message); });
        },

        onCompararImportacoes: function () {
            var oModel = this._model();
            var oPage = this.byId("page_simulador");
            var cid = this._cid();
            var deId = oModel.getProperty("/simularDados/compDe");
            var paraId = oModel.getProperty("/simularDados/compPara");
            if (!cid || cid <= 0 || !deId || !paraId) {
                MessageToast.show("Selecione um cliente específico e duas cargas para comparar.");
                return;
            }
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.compararImportacoes(cid, deId, paraId).then(function (r) {
                var res = ((r && r.resumo) || []).map(function (t) {
                    return typeof t === "string" ? { texto: t } : t;
                });
                oModel.setProperty("/simularDados/comparacaoResumo", res);
            }).catch(function (e) {
                MessageBox.error(e.message);
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        // ==================== 9. INSUMOS A VENCER ====================
        onCarregarInsumosVencer: function () {
            var that = this;
            var oModel = this._model();
            var oPage = this.byId("page_vencer");
            var bTodos = !!oModel.getProperty("/todosClientes");
            var bEscopo = !!oModel.getProperty("/vencerDados/escopoCliente");
            var cid = (!bTodos && bEscopo) ? this._cid() : null;

            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterInsumosVencer(cid).then(function (resp) {
                var proc = window.PortalApp.processarInsumosVencer(resp);
                oModel.setProperty("/vencerDados/dias", proc.dias);
                oModel.setProperty("/vencerDados/itens", proc.itens);
                oModel.setProperty("/vencerDados/kpis", proc.kpis);
                that.onFiltrarInsumosVencer();
            }).catch(function (e) {
                MessageToast.show(e.message);
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        _setSituacaoVencer: function (sSit) {
            var oModel = this._model();
            var atual = oModel.getProperty("/vencerDados/filtroSituacao") || "";
            oModel.setProperty("/vencerDados/filtroSituacao", (sSit && atual === sSit) ? "" : sSit);
            this.onFiltrarInsumosVencer();
        },

        onLimparFiltrosVencer: function () {
            var oModel = this._model();
            oModel.setProperty("/vencerDados/filtroSituacao", "");
            oModel.setProperty("/vencerDados/busca", "");
            this.onFiltrarInsumosVencer();
        },

        onFiltrarInsumosVencer: function () {
            var oModel = this._model();
            var lista = oModel.getProperty("/vencerDados/itens") || [];
            var sit = oModel.getProperty("/vencerDados/filtroSituacao") || "";
            var q = String(oModel.getProperty("/vencerDados/busca") || "").trim().toLowerCase();

            var filt = lista.filter(function (x) {
                if (sit && x.situacao !== sit) { return false; }
                if (!q) { return true; }
                var pedsTxt = (x._linhasFmt || []).map(function (l) {
                    return [l.cliente, l._pedidoCurto, l.pa, l._produtoLimpo].join(" ");
                }).join(" ");
                return [x.item, x._deposito, x._descLimpa, x.lote, x.situacao, pedsTxt].join(" ").toLowerCase().indexOf(q) >= 0;
            });
            oModel.setProperty("/vencerDados/itensFiltrados", filt);
            this._atualizarDestaqueKpis();
        },

        onExportarInsumosVencerExcel: function () {
            var oModel = this._model();
            var bTodos = !!oModel.getProperty("/todosClientes");
            var bEscopo = !!oModel.getProperty("/vencerDados/escopoCliente");
            var cid = (!bTodos && bEscopo) ? this._cid() : null;
            var sit = oModel.getProperty("/vencerDados/filtroSituacao") || "";
            var params = [];
            if (cid && cid > 0) { params.push("cliente_id=" + encodeURIComponent(cid)); }
            if (sit) { params.push("situacao=" + encodeURIComponent(sit)); }
            window.PortalApp.baixarUrl("/api/insumos-vencer/exportar" + (params.length ? ("?" + params.join("&")) : ""));
        },

        onAbrirPedidosDoLote: function (oEvent) {
            var that = this;
            var oModel = this._model();
            var oLote = oEvent.getSource().getBindingContext("session").getObject();
            if (!oLote) { return; }

            var oTbl = new Table({
                noDataText: "Nenhum pedido da carteira atual consome este lote antes do vencimento.",
                columns: [
                    new Column({ width: "145px", header: new Text({ text: "Cliente" }) }),
                    new Column({ width: "95px", header: new Text({ text: "Pedido" }) }),
                    new Column({ width: "110px", header: new Text({ text: "PA" }) }),
                    new Column({ header: new Text({ text: "Produto" }) }),
                    new Column({ width: "98px", hAlign: "Center", header: new Text({ text: "Entrega" }) }),
                    new Column({ width: "150px", header: new Text({ text: "Programação" }) }),
                    new Column({ width: "105px", hAlign: "Center", header: new Text({ text: "Programado p/" }) })
                ]
            });

            var dlg;
            (oLote._linhasFmt || []).forEach(function (l) {
                oTbl.addItem(new ColumnListItem({
                    type: l.cliente_id ? "Active" : "Inactive",
                    vAlign: "Middle",
                    press: function () {
                        if (!l.cliente_id) { return; }
                        if (dlg) { dlg.close(); }
                        localStorage.setItem("sps_cliente_id", String(l.cliente_id));
                        oModel.setProperty("/clienteSelecionado", String(l.cliente_id));
                        oModel.setProperty("/filtroPainel/busca", l.pa || "");
                        that._carregarCarteiraAtual(Number(l.cliente_id));
                        that._navegarParaAba("painel");
                    },
                    cells: [
                        new Text({ text: l.cliente || "—" }),
                        new Text({ text: l._pedidoCurto }).addStyleClass("spsMono"),
                        new Text({ text: l.pa }).addStyleClass("spsMono"),
                        new Text({ text: l._produtoLimpo }).addStyleClass("spsTextSmall"),
                        new Text({ text: l._entregaFmt }),
                        new ObjectStatus({ text: l.pcp || "—", state: l._pcpState }),
                        new Text({ text: l._progParaFmt })
                    ]
                }));
            });

            var aResumo = [
                new ObjectStatus({ text: oLote.situacao, state: oLote._state }).addStyleClass("sapUiMediumMarginEnd"),
                new ObjectStatus({ text: "Lote: " + (oLote.lote || "—"), state: "Information" }).addStyleClass("sapUiMediumMarginEnd"),
                new ObjectStatus({ text: "Validade: " + oLote._validadeFmt + " (" + oLote._diasFmt + ")", state: oLote._state }).addStyleClass("sapUiMediumMarginEnd"),
                new ObjectStatus({ text: "Qtd no lote: " + oLote._qtdFmt, state: "None" }).addStyleClass("sapUiMediumMarginEnd")
            ];
            if (oLote.situacao === "VAI PERDER") {
                aResumo.push(new ObjectStatus({ text: "Perde: " + oLote._perdeFmt, state: "Error" }));
            } else if (oLote.situacao === "USAR ESTE LOTE PRIMEIRO") {
                aResumo.push(new ObjectStatus({ text: "Consome a tempo: " + oLote._consomeFmt, state: "Warning" }));
            }

            dlg = new Dialog({
                title: oLote.item + " [Depósito " + oLote._deposito + "] — " + oLote._descLimpa,
                contentWidth: "960px",
                resizable: true,
                draggable: true,
                content: new VBox({
                    class: "sapUiSmallMargin",
                    items: [
                        new HBox({ wrap: "Wrap", class: "sapUiSmallMarginBottom", items: aResumo }),
                        new Title({ text: "Pedidos / PAs que dependem deste insumo (" + (oLote._linhasFmt || []).length + ") — clique para abrir no Painel", level: "H6", class: "sapUiTinyMarginBottom" }),
                        oTbl
                    ]
                }),
                beginButton: new Button({
                    text: "Abrir Extrato do Insumo",
                    type: "Emphasized",
                    icon: "sap-icon://list",
                    visible: !!(oLote.conta || (oLote._deposito && oLote._deposito !== "—")),
                    press: function () {
                        var codConta = oLote.conta || (oLote.item + "@" + oLote._deposito);
                        dlg.close();
                        oModel.setProperty("/extratoDados/codigoSelecionado", codConta);
                        that._navegarParaAba("extrato");
                    }
                }),
                endButton: new Button({ text: "Fechar", press: function () { dlg.close(); } }),
                afterClose: function () { dlg.destroy(); }
            });
            this.getView().addDependent(dlg);
            dlg.open();
        },

        // ==================== 8. VISÃO DO GESTOR ====================
        onCarregarGestor: function () {
            var oModel = this._model();
            var oPage = this.byId("page_gestor");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterGestorResumo().then(function (r) {
                oModel.setProperty("/gestorDados/clientes", (r && r.clientes) || []);
                oModel.setProperty("/gestorDados/meses", (r && r.meses) || []);
            }).catch(function (e) {
                MessageToast.show((e && e.message) || "Erro ao carregar Visão do Gestor.");
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        onAbrirClienteDoGestor: function (oEvent) {
            var oCli = oEvent.getSource().getBindingContext("session").getObject();
            if (oCli && oCli.id) {
                localStorage.setItem("sps_cliente_id", String(oCli.id));
                this._model().setProperty("/clienteSelecionado", String(oCli.id));
                this._carregarCarteiraAtual(Number(oCli.id));
                this._navegarParaAba("painel");
            }
        },

        // ==================== 10. CLIENTES POR USUÁRIO (@SPS_MATPLAN_CLIENTE VIA SERVICE LAYER) ====================
        onCarregarMatplanClientes: function () {
            var that = this;
            var oModel = this._model();
            var oPage = this.byId("page_usuarios_clientes");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterMatplanClientes().then(function (res) {
                var usuarios = (res && res.usuarios) || [];
                var grupos = (res && res.grupos) || [];
                var vinculos = (res && res.vinculos) || [];

                var contagemPorUid = {};
                var mapaUsuariosComVinculo = {};
                vinculos.forEach(function (v) {
                    var k = String(v.userid || "");
                    contagemPorUid[k] = (contagemPorUid[k] || 0) + 1;
                    if (k) {
                        mapaUsuariosComVinculo[k] = (v.user_code || ("ID " + k)) + (v.user_nome ? (" — " + v.user_nome) : "");
                    }
                });

                // Ordena colocando usuários comuns primeiro e SUPERUSER por último
                var usuariosForm = usuarios.slice().sort(function (a, b) {
                    if (!!a.superuser !== !!b.superuser) {
                        return a.superuser ? 1 : -1;
                    }
                    return String(a.user_code || "").localeCompare(String(b.user_code || ""));
                }).map(function (u) {
                    var qtd = contagemPorUid[String(u.userid)] || 0;
                    var info = "ID " + u.userid + (u.superuser ? " · SUPERUSER (vê todos)" : (qtd > 0 ? (" · " + qtd + " cliente(s)") : ""));
                    return Object.assign({}, u, { _infoAdicional: info });
                });

                var opcoesFiltro = [{ key: "", text: "Todos os usuários com vínculo (" + Object.keys(mapaUsuariosComVinculo).length + ")" }].concat(
                    Object.keys(mapaUsuariosComVinculo).sort(function (a, b) {
                        return mapaUsuariosComVinculo[a].localeCompare(mapaUsuariosComVinculo[b]);
                    }).map(function (uid) {
                        return { key: uid, text: mapaUsuariosComVinculo[uid] + " (" + (contagemPorUid[uid] || 0) + ")" };
                    })
                );

                oModel.setProperty("/matplanDados/usuarios", usuarios);
                oModel.setProperty("/matplanDados/usuariosForm", usuariosForm);
                oModel.setProperty("/matplanDados/grupos", grupos);
                oModel.setProperty("/matplanDados/vinculos", vinculos);
                oModel.setProperty("/matplanDados/opcoesFiltroUsuario", opcoesFiltro);

                var uidSel = oModel.getProperty("/matplanDados/useridSelecionado");
                if (uidSel && !usuarios.some(function (u) { return String(u.userid) === String(uidSel); })) {
                    oModel.setProperty("/matplanDados/useridSelecionado", "");
                }
                that._atualizarOpcoesGruposMatplan();
                that.onFiltrarMatplanVinculos();
            }).catch(function (e) {
                that._tratarErroMatplanSL(e);
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        _resolverUseridMatplan: function () {
            var oModel = this._model();
            var usuarios = oModel.getProperty("/matplanDados/usuariosForm") || [];
            var oCb = this.byId("cbMatplanUsuario");
            var uid = "";
            if (oCb) {
                var oItem = oCb.getSelectedItem && oCb.getSelectedItem();
                if (oItem && oItem.getKey()) {
                    uid = String(oItem.getKey());
                } else if (oCb.getSelectedKey && oCb.getSelectedKey()) {
                    uid = String(oCb.getSelectedKey());
                } else if (oCb.getValue && oCb.getValue().trim()) {
                    var q = oCb.getValue().trim().toLowerCase();
                    var achado = usuarios.filter(function (u) {
                        var uc = String(u.user_code || "").toLowerCase();
                        var nm = String(u.nome || "").toLowerCase();
                        return uc === q || (uc + " — " + nm) === q || String(u.userid) === q;
                    })[0];
                    if (achado) {
                        uid = String(achado.userid);
                    }
                }
            }
            if (!uid) {
                uid = String(oModel.getProperty("/matplanDados/useridSelecionado") || "");
            }
            if (uid) {
                oModel.setProperty("/matplanDados/useridSelecionado", uid);
                if (oCb && oCb.getSelectedKey() !== uid) {
                    oCb.setSelectedKey(uid);
                }
            }
            return uid;
        },

        _atualizarOpcoesGruposMatplan: function () {
            var oModel = this._model();
            var uid = String(oModel.getProperty("/matplanDados/useridSelecionado") || "");
            var usuarios = oModel.getProperty("/matplanDados/usuarios") || [];
            var grupos = oModel.getProperty("/matplanDados/grupos") || [];
            var vinculos = oModel.getProperty("/matplanDados/vinculos") || [];

            var uObj = usuarios.filter(function (u) { return String(u.userid) === uid; })[0];
            oModel.setProperty("/matplanDados/usuarioSelecionadoEhSuper", !!(uObj && uObj.superuser));
            oModel.setProperty("/matplanDados/perfilSelecionado", uObj ? (uObj.superuser ? "ADMIN" : (uObj.perfil || "CONSULTA")) : "CONSULTA");

            var jaVinculados = {};
            if (uid) {
                vinculos.forEach(function (v) {
                    if (String(v.userid) === uid) {
                        jaVinculados[String(v.grupo_code)] = true;
                    }
                });
            }

            var gruposForm = grupos.map(function (g) {
                var bJa = !!jaVinculados[String(g.code)];
                return Object.assign({}, g, {
                    _jaVinculado: bJa,
                    _textoOpcao: g.name + " (" + g.code + ")" + (bJa ? " — já vinculado" : "")
                });
            });
            oModel.setProperty("/matplanDados/gruposForm", gruposForm);
        },

        onSelecionarUsuarioMatplan: function () {
            this._resolverUseridMatplan();
            this._atualizarOpcoesGruposMatplan();
            if (this._model().getProperty("/matplanDados/filtrarPeloSelecionado")) {
                this.onFiltrarMatplanVinculos();
            }
        },

        onSelecionarTodosPendentesMatplan: function () {
            var uid = this._resolverUseridMatplan();
            if (!uid) {
                MessageToast.show("Selecione primeiro o usuário do SAP.");
                return;
            }
            var gruposForm = this._model().getProperty("/matplanDados/gruposForm") || [];
            var pendentes = gruposForm.filter(function (g) { return !g._jaVinculado; }).map(function (g) { return g.code; });
            if (pendentes.length === 0) {
                MessageToast.show("Este usuário já possui todos os clientes vinculados.");
                return;
            }
            this._model().setProperty("/matplanDados/gruposSelecionados", pendentes);
            var oMcb = this.byId("mcbMatplanGrupos");
            if (oMcb) { oMcb.setSelectedKeys(pendentes); }
            MessageToast.show(pendentes.length + " cliente(s) pendente(s) selecionado(s).");
        },

        onLimparSelecaoMatplan: function () {
            this._model().setProperty("/matplanDados/gruposSelecionados", []);
            var oMcb = this.byId("mcbMatplanGrupos");
            if (oMcb) { oMcb.setSelectedKeys([]); }
        },

        onLimparFiltrosMatplan: function () {
            var oModel = this._model();
            oModel.setProperty("/matplanDados/busca", "");
            oModel.setProperty("/matplanDados/filtroUsuario", "");
            oModel.setProperty("/matplanDados/filtrarPeloSelecionado", false);
            this.onFiltrarMatplanVinculos();
        },

        onFiltrarMatplanVinculos: function () {
            var oModel = this._model();
            var lista = oModel.getProperty("/matplanDados/vinculos") || [];
            var q = String(oModel.getProperty("/matplanDados/busca") || "").trim().toLowerCase();
            var fUid = String(oModel.getProperty("/matplanDados/filtroUsuario") || "");
            var bSoSel = !!oModel.getProperty("/matplanDados/filtrarPeloSelecionado");
            var uidSel = String(oModel.getProperty("/matplanDados/useridSelecionado") || "");

            var filt = lista.filter(function (v) {
                if (bSoSel && uidSel && String(v.userid) !== uidSel) { return false; }
                if (fUid && String(v.userid) !== fUid) { return false; }
                if (!q) { return true; }
                return [v.code, v.userid, v.user_code, v.user_nome, v.grupo_code, v.grupo_nome].join(" ").toLowerCase().indexOf(q) >= 0;
            });
            oModel.setProperty("/matplanDados/vinculosFiltrados", filt);
        },

        _tratarErroMatplanSL: function (e) {
            var msg = (e && e.message) || "Falha ao comunicar com a Service Layer.";
            if (msg.indexOf("Sessão da Service Layer") >= 0) {
                MessageBox.warning(msg);
            } else {
                MessageBox.error(msg);
            }
        },

        onSalvarPerfilUsuarioSap: function () {
            var that = this;
            var uid = this._resolverUseridMatplan();
            if (!uid) {
                MessageBox.warning("Selecione primeiro o usuário do SAP (OUSR).");
                return;
            }
            var oSel = this.byId("selMatplanPerfil");
            var sPerfil = (oSel && oSel.getSelectedKey()) || this._model().getProperty("/matplanDados/perfilSelecionado") || "CONSULTA";
            var oPage = this.byId("page_usuarios_clientes");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.atualizarPerfilUsuarioSap(Number(uid), sPerfil).then(function (res) {
                MessageToast.show((res && res.mensagem) || "Perfil atualizado na OUSR via Service Layer!");
                that.onCarregarMatplanClientes();
            }).catch(function (e) {
                if (oPage) { oPage.setBusy(false); }
                that._tratarErroMatplanSL(e);
            });
        },

        onVincularMatplanClientes: function () {
            var that = this;
            var uid = this._resolverUseridMatplan();
            if (!uid) {
                MessageBox.warning("Selecione um usuário do SAP (OUSR) antes de vincular.");
                return;
            }
            var oMcb = this.byId("mcbMatplanGrupos");
            var aGrupos = (oMcb && oMcb.getSelectedKeys && oMcb.getSelectedKeys().length > 0)
                ? oMcb.getSelectedKeys()
                : (this._model().getProperty("/matplanDados/gruposSelecionados") || []);
            if (!aGrupos || aGrupos.length === 0) {
                MessageBox.warning("Selecione pelo menos um cliente (Grupo Econômico) para vincular.");
                return;
            }

            var oPage = this.byId("page_usuarios_clientes");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.vincularMatplanClientes(Number(uid), aGrupos).then(function (res) {
                MessageToast.show((res && res.mensagem) || "Vínculo(s) gravado(s) via Service Layer!");
                that.onLimparSelecaoMatplan();
                that.onCarregarMatplanClientes();
            }).catch(function (e) {
                if (oPage) { oPage.setBusy(false); }
                that._tratarErroMatplanSL(e);
            });
        },

        onRemoverMatplanCliente: function (oEvent) {
            var that = this;
            var oVinc = oEvent.getSource().getBindingContext("session").getObject();
            if (!oVinc || !oVinc.code) { return; }

            MessageBox.confirm(
                "Deseja remover na Service Layer o cliente \"" + (oVinc.grupo_nome || oVinc.grupo_code) + "\" do usuário \"" + (oVinc.user_code || oVinc.userid) + "\" (Code " + oVinc.code + ")?",
                {
                    title: "Remover Vínculo (@SPS_MATPLAN_CLIENTE)",
                    actions: [MessageBox.Action.DELETE, MessageBox.Action.CANCEL],
                    emphasizedAction: MessageBox.Action.DELETE,
                    onClose: function (sAction) {
                        if (sAction !== MessageBox.Action.DELETE) { return; }
                        var oPage = that.byId("page_usuarios_clientes");
                        if (oPage) {
                            oPage.setBusyIndicatorDelay(0);
                            oPage.setBusy(true);
                        }
                        window.PortalApp.removerMatplanCliente(oVinc.code).then(function (res) {
                            MessageToast.show((res && res.mensagem) || "Vínculo removido via Service Layer!");
                            that.onCarregarMatplanClientes();
                        }).catch(function (e) {
                            if (oPage) { oPage.setBusy(false); }
                            that._tratarErroMatplanSL(e);
                        });
                    }
                }
            );
        },

        // ==================== 11. PERFIS DE USUÁRIOS (SUPERUSER = 'Y' E GESTOR) ====================
        onCarregarUsuariosPerfis: function () {
            var that = this;
            var oModel = this._model();
            var oPage = this.byId("page_usuarios_perfis");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.obterUsuariosPerfis().then(function (res) {
                var usuarios = (res && res.usuarios) || [];
                oModel.setProperty("/perfisDados/usuarios", usuarios);
                that.onFiltrarUsuariosPerfis();
            }).catch(function (e) {
                that._tratarErroMatplanSL(e);
            }).finally(function () {
                if (oPage) { oPage.setBusy(false); }
            });
        },

        onLimparFiltrosPerfis: function () {
            var oModel = this._model();
            oModel.setProperty("/perfisDados/busca", "");
            oModel.setProperty("/perfisDados/filtroPerfil", "");
            this.onFiltrarUsuariosPerfis();
        },

        onFiltrarUsuariosPerfis: function () {
            var oModel = this._model();
            var lista = oModel.getProperty("/perfisDados/usuarios") || [];
            var q = String(oModel.getProperty("/perfisDados/busca") || "").trim().toLowerCase();
            var fp = String(oModel.getProperty("/perfisDados/filtroPerfil") || "").trim().toUpperCase();

            var filt = lista.filter(function (u) {
                if (fp && String(u.perfil || "").toUpperCase() !== fp) { return false; }
                if (!q) { return true; }
                return [u.userid, u.user_code, u.nome, u.perfil].join(" ").toLowerCase().indexOf(q) >= 0;
            });
            oModel.setProperty("/perfisDados/usuariosFiltrados", filt);
        },

        onSalvarPerfilLinha: function (oEvent) {
            var that = this;
            var oUser = oEvent.getSource().getBindingContext("session").getObject();
            if (!oUser || !oUser.userid || oUser.superuser) { return; }

            var oPage = this.byId("page_usuarios_perfis");
            if (oPage) {
                oPage.setBusyIndicatorDelay(0);
                oPage.setBusy(true);
            }
            window.PortalApp.atualizarPerfilUsuarioSap(Number(oUser.userid), oUser.perfil).then(function (res) {
                MessageToast.show((res && res.mensagem) || "Perfil atualizado na OUSR via Service Layer!");
                that.onCarregarUsuariosPerfis();
            }).catch(function (e) {
                if (oPage) { oPage.setBusy(false); }
                that._tratarErroMatplanSL(e);
            });
        },

        // ==================== SINCRONIZAÇÃO DIRETA SAP HANA ====================
        _carregarSap: function () {
            var oModel = this._model();
            window.PortalApp.obterSapConfig().then(function (cfg) {
                oModel.setProperty("/sapConfig", (cfg && cfg.config) ? cfg.config : (cfg || {}));
                oModel.setProperty("/sapHistorico", (cfg && cfg.historico) ? cfg.historico : []);
            }).catch(function () {});
        },

        onBuscarSap: function (oEvent) {
            var that = this;
            var oModel = this._model();
            var oProgAtual = oModel.getProperty("/sapProgresso") || {};
            if (oProgAtual.rodando) {
                this._abrirPopoverProgressoSap(oEvent ? oEvent.getSource() : this.byId("btnSincronizarSap"));
                return;
            }
            this._passosSap = [];
            this._ultimaEtapaSap = "";
            oModel.setProperty("/sapPassosLista", []);
            MessageToast.show("Iniciando sincronização rápida em memória com o SAP HANA...");
            window.PortalApp.buscarSapAgora().then(function (res) {
                if (res && res.progresso) {
                    oModel.setProperty("/sapProgresso", res.progresso);
                    that._registrarPassoSap(res.progresso);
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

        _registrarPassoSap: function (prog) {
            if (!prog || !prog.etapa) { return; }
            if (!this._passosSap) { this._passosSap = []; }
            var sEtapa = String(prog.etapa).trim();
            if (sEtapa && sEtapa !== this._ultimaEtapaSap) {
                this._passosSap.forEach(function (p) { p.concluido = true; });
                this._passosSap.push({
                    etapa: sEtapa,
                    percentual: Number(prog.percentual || 0),
                    concluido: !prog.rodando
                });
                this._ultimaEtapaSap = sEtapa;
            } else if (!prog.rodando && this._passosSap.length) {
                this._passosSap.forEach(function (p) { p.concluido = true; });
            }
            this._model().setProperty("/sapPassosLista", this._passosSap.slice());
        },

        _abrirPopoverProgressoSap: function (oBotao) {
            if (this._popSap && !this._popSap.bIsDestroyed && this._popSap.isOpen()) {
                this._popSap.close();
                return;
            }
            var that = this;
            var oList = new sap.m.List({
                noDataText: "Aguardando etapas do SAP...",
                showSeparators: "Inner",
                items: {
                    path: "session>/sapPassosLista",
                    templateShareable: false,
                    template: new sap.m.StandardListItem({
                        title: "{session>etapa}",
                        wrapping: true,
                        icon: "{= ${session>concluido} ? 'sap-icon://accept' : 'sap-icon://synchronize' }",
                        info: "{= ${session>concluido} ? 'OK' : 'Atual' }",
                        infoState: "{= ${session>concluido} ? 'Success' : 'Information' }"
                    })
                }
            });
            this._popSap = new Popover({
                title: "Progresso da Sincronização SAP",
                placement: "Bottom",
                contentWidth: "460px",
                horizontalScrolling: false,
                content: new VBox({
                    items: [
                        new sap.m.ProgressIndicator({
                            percentValue: "{= Number(${session>/sapProgresso/percentual} || 0) }",
                            displayValue: "{= (${session>/sapProgresso/percentual} || 0) + '%' }",
                            showValue: true,
                            state: "Information",
                            width: "100%"
                        }).addStyleClass("sapUiTinyMarginBottom"),
                        new Text({
                            wrapping: true,
                            text: "{= 'Etapa atual: ' + (${session>/sapProgresso/etapa} || 'Iniciando...') + (${session>/sapProgresso/segundos} ? ' (' + ${session>/sapProgresso/segundos} + 's)' : '') }"
                        }).addStyleClass("spsSubText sapUiSmallMarginBottom"),
                        oList
                    ]
                }).addStyleClass("sapUiSmallMargin"),
                afterClose: function () {
                    if (that._popSap && !that._popSap.bIsDestroyed) {
                        that._popSap.destroy();
                    }
                    that._popSap = null;
                }
            });
            this.getView().addDependent(this._popSap);
            this._popSap.openBy(oBotao || this.byId("btnSincronizarSap"));
        },

        _iniciarPollingSap: function () {
            if (this._timerSap || this._sapPollingAtivo) { return; }
            var that = this;
            var oModel = this._model();
            this._sapPollingAtivo = true;

            var fnCiclo = function () {
                if (!that._sapPollingAtivo) { return; }
                window.PortalApp.obterProgressoSap().then(function (prog) {
                    if (!that._sapPollingAtivo) { return; }
                    oModel.setProperty("/sapProgresso", prog || {});
                    that._registrarPassoSap(prog);
                    if (!prog || !prog.rodando) {
                        that._sapPollingAtivo = false;
                        that._timerSap = null;
                        that._posCargaConcluida();
                        if (prog && prog.ok === false) {
                            MessageBox.error(prog.mensagem || "A sincronização com o SAP terminou com erro.");
                        } else if (prog && prog.ok === true) {
                            MessageBox.success(prog.mensagem || "Sincronização SAP concluída!");
                        }
                        return;
                    }
                    that._timerSap = setTimeout(fnCiclo, 1000);
                }).catch(function () {
                    if (that._sapPollingAtivo) {
                        that._timerSap = setTimeout(fnCiclo, 2000);
                    }
                });
            };

            this._timerSap = setTimeout(fnCiclo, 1000);
        },

        _posCargaConcluida: function () {
            var that = this;
            window.PortalApp.invalidarCacheClientes();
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
            window.PortalApp.invalidarCacheClientes();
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
