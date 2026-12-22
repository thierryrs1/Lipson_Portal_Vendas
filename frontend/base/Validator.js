sap.ui.define([
    "sap/ui/base/Object",
    "sap/ui/core/library"
], function (BaseObject, coreLibrary) {
    "use strict";

    var ValueState = coreLibrary.ValueState;

    return BaseObject.extend("sps.portal.base.Validator", {
        /**
         * Valida campos obrigatórios vazios marcando ValueState.Error e limpando automaticamente ao digitar.
         * @param {sap.m.InputBase[]} aInputs Lista de controles Input a validar
         * @returns {boolean} true quando existe erro de validação (algum campo vazio)
         */
        validateEmptyFields: function (aInputs) {
            var bValidationError = false;

            (aInputs || []).forEach(function (oInput) {
                if (!oInput) {
                    return;
                }
                if (!oInput.data("spsLiveValidate")) {
                    oInput.data("spsLiveValidate", true);
                    oInput.attachLiveChange(function () {
                        if (String(oInput.getValue() || "").trim()) {
                            oInput.setValueState(ValueState.None);
                            oInput.setValueStateText("");
                        }
                    });
                }

                var sVal = String(oInput.getValue() || "").trim();
                if (!sVal) {
                    oInput.setValueState(ValueState.Error);
                    oInput.setValueStateText("Campo obrigatório");
                    bValidationError = true;
                } else {
                    oInput.setValueState(ValueState.None);
                    oInput.setValueStateText("");
                }
            });

            return bValidationError;
        }
    });
});
