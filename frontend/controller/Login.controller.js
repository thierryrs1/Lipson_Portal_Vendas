sap.ui.define([
    "sap/ui/core/mvc/Controller",
    "sap/m/MessageToast",
    "sap/m/MessageBox"
], function (Controller, MessageToast, MessageBox) {
    "use strict";

    return Controller.extend("sps.portal.controller.Login", {
        onLogin: function () {
            var sLogin = this.byId("inpLogin").getValue().trim();
            var sSenha = this.byId("inpSenha").getValue();
            if (!sLogin || !sSenha) {
                MessageToast.show("Informe usuário e senha.");
                return;
            }

            var oRouter = this.getOwnerComponent().getRouter();
            var oModel = this.getOwnerComponent().getModel("session");

            window.PortalApp.login(sLogin, sSenha).then(function (u) {
                oModel.setProperty("/usuario", u);
                MessageToast.show("Bem-vindo, " + (u.nome || u.login));
                oRouter.navTo("main", {}, true);
            }).catch(function (err) {
                MessageBox.error(err.message || "Falha no login.");
            });
        }
    });
});
