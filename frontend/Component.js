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

            var oInitial = (window.PortalApp && window.PortalApp.criarEstadoInicial)
                ? window.PortalApp.criarEstadoInicial()
                : { usuario: null, clientes: [], clientesMenu: [] };

            var oSessionModel = new JSONModel(oInitial);
            oSessionModel.setSizeLimit(20000);
            this.setModel(oSessionModel, "session");

            this.getRouter().initialize();
        }
    });
});
