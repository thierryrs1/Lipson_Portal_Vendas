sap.ui.define([
    "sap/ui/core/UIComponent",
    "sap/ui/model/json/JSONModel"
], function (UIComponent, JSONModel) {
    "use strict";

    return UIComponent.extend("sps.portal.Component", {
        metadata: {
            manifest: "json"
        },

        init: function () {
            UIComponent.prototype.init.apply(this, arguments);

            var oSessionModel = new JSONModel({
                usuario: null,
                clientes: [],
                clienteSelecionado: null,
                painel: {},
                sapConfig: {}
            });
            this.setModel(oSessionModel, "session");

            this.getRouter().initialize();
        }
    });
});
