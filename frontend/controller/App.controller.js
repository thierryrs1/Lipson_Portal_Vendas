sap.ui.define([
    "sap/ui/core/mvc/Controller"
], function (Controller) {
    "use strict";

    return Controller.extend("sps.portal.controller.App", {
        onInit: function () {
            var oRouter = this.getOwnerComponent().getRouter();
            var oModel = this.getOwnerComponent().getModel("session");

            window.PortalApp.me().then(function (u) {
                oModel.setProperty("/usuario", u);
                oRouter.navTo("main", {}, true);
            }).catch(function () {
                oRouter.navTo("login", {}, true);
            });
        }
    });
});
