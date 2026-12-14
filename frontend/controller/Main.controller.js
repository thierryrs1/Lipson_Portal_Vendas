sap.ui.define([
    "sap/ui/core/mvc/Controller",
    "sap/m/MessageToast",
    "sap/m/MessageBox"
], function (Controller, MessageToast, MessageBox) {
    "use strict";

    return Controller.extend("sps.portal.controller.Main", {
        onInit: function () {
            var oRouter = this.getOwnerComponent().getRouter();
            oRouter.getRoute("main").attachPatternMatched(this._onRouteMatched, this);
        },

        _onRouteMatched: function () {
            var that = this;
            var oModel = this.getOwnerComponent().getModel("session");

            window.PortalApp.obterSapConfig().then(function (cfg) {
                oModel.setProperty("/sapConfig", cfg);
            }).catch(function (err) {
                MessageToast.show("Erro ao carregar config SAP: " + err.message);
            });

            window.PortalApp.listarClientes().then(function (cls) {
                oModel.setProperty("/clientes", cls);
                if (cls && cls.length > 0) {
                    oModel.setProperty("/clienteSelecionado", cls[0].id);
                    that._carregarDadosCliente(cls[0].id);
                }
            }).catch(function () {});
        },

        _carregarDadosCliente: function (iClienteId) {
            var oModel = this.getOwnerComponent().getModel("session");
            window.PortalApp.obterAtualCliente(iClienteId).then(function (res) {
                oModel.setProperty("/pedidos", res.pedidos || []);
                oModel.setProperty("/insumos", res.insumos || []);
            }).catch(function () {
                oModel.setProperty("/pedidos", []);
                oModel.setProperty("/insumos", []);
            });
        },

        onTrocarCliente: function (oEvent) {
            var sKey = oEvent.getParameter("selectedItem").getKey();
            this.getOwnerComponent().getModel("session").setProperty("/clienteSelecionado", sKey);
            this._carregarDadosCliente(sKey);
        },

        onToggleSideNav: function () {
            var oToolPage = this.byId("toolPage");
            oToolPage.setSideExpanded(!oToolPage.getSideExpanded());
        },

        onItemSelect: function (oEvent) {
            var sKey = oEvent.getParameter("item").getKey();
            var oNav = this.byId("navContainer");
            var mPages = {
                visao: this.byId("pageVisao"),
                pedidos: this.byId("pagePedidos"),
                insumos: this.byId("pageInsumos"),
                clientes: this.byId("pageClientes"),
                sap: this.byId("pageSap")
            };
            if (mPages[sKey]) {
                oNav.to(mPages[sKey]);
            }
        },

        onTestarSap: function () {
            MessageToast.show("Testando conexão SAP...");
            window.PortalApp.testarSap().then(function (res) {
                MessageBox.success(res.mensagem || "Conexão SAP validada com sucesso!");
            }).catch(function (err) {
                MessageBox.error(err.message || "Falha ao testar conexão SAP.");
            });
        },

        onBuscarSap: function () {
            MessageToast.show("Iniciando carga do SAP HANA...");
            window.PortalApp.buscarSapAgora().then(function (res) {
                MessageBox.success(res.mensagem || "Carga SAP concluída.");
            }).catch(function (err) {
                MessageBox.error(err.message || "Erro ao buscar carga SAP.");
            });
        },

        onLogout: function () {
            var oRouter = this.getOwnerComponent().getRouter();
            var oModel = this.getOwnerComponent().getModel("session");
            window.PortalApp.logout().finally(function () {
                oModel.setProperty("/usuario", null);
                oRouter.navTo("login", {}, true);
            });
        }
    });
});
