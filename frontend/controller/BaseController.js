sap.ui.define([
    "sap/ui/core/mvc/Controller",
    "sap/ui/core/UIComponent"
], function (Controller, UIComponent) {
    "use strict";

    return Controller.extend("sps.portal.controller.BaseController", {
        getRouter: function () {
            return UIComponent.getRouterFor(this);
        },

        getModel: function (sName) {
            return this.getView().getModel(sName) || (this.getOwnerComponent() && this.getOwnerComponent().getModel(sName));
        },

        setModel: function (oModel, sName) {
            return this.getView().setModel(oModel, sName);
        },

        getErrorDescription: function (err) {
            if (!err) {
                return "Falha inesperada na comunicação com o servidor.";
            }
            if (typeof err === "string") {
                return err;
            }
            return err.message || err.detail || err.error || "Usuário e/ou Senha inválidos";
        }
    });
});
