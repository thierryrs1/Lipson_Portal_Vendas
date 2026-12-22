/* eslint-disable no-underscore-dangle */
/* eslint-disable no-undef */
sap.ui.define(
    [
        "sps/portal/controller/BaseController",
        "sap/ui/model/json/JSONModel",
        "sap/m/MessageToast",
        "sps/portal/base/Validator"
    ],
    (BaseController, JSONModel, MessageToast, Validator) =>
        BaseController.extend("sps.portal.controller.Login", {
            validator: new Validator(),

            onInit() {
                sessionStorage.setItem("token", "");
                document.title = "Login — Análise de Carteira";

                // Model para controlar os estados da view
                const oViewModel = new JSONModel({
                    inputUserState: "None",
                    dbSchema: ""
                });
                this.setModel(oViewModel, "appView");

                // Exibe na tela de login em qual base/schema SAP o portal está conectado
                if (window.PortalApp && window.PortalApp.obterInfoBase) {
                    window.PortalApp.obterInfoBase().then((info) => {
                        if (info && info.db_schema) {
                            oViewModel.setProperty("/dbSchema", `Base: ${info.db_schema}`);
                        }
                    }).catch(() => {});
                }

                // Cria o model de login para guardar os dados digitados na view
                const oLogin = new JSONModel({
                    username: "",
                    password: ""
                });
                this.setModel(oLogin, "login");
                this.modelLogin = this.getModel("login");

                // Registra os campos no MessageManager para erros de validação
                this._attachHandlersValidation();

                // Coloca o foco no campo Usuário ao renderizar (inclusive ao voltar do Logout)
                const oUserInput = this.byId("userInput");
                if (oUserInput) {
                    oUserInput.addEventDelegate({
                        onAfterRendering() {
                            oUserInput.focus();
                        }
                    });
                }

                const oRouter = this.getRouter();
                if (oRouter && oRouter.getRoute("login")) {
                    oRouter.getRoute("login").attachPatternMatched(() => {
                        document.title = "Login — Análise de Carteira";
                        const oPass = this.byId("passwordInput");
                        if (oPass) {
                            oPass.setValue("");
                            oPass.setValueState("None");
                        }
                        if (oUserInput) {
                            oUserInput.setValueState("None");
                            setTimeout(() => oUserInput.focus(), 50);
                        }
                    });
                }
            },

            /**
             * Confirmação do login (toda comunicação HTTP passa pelo window.PortalApp em app.js)
             */
            async onLoginPress() {
                try {
                    const oView = this.getView();
                    oView.setBusyIndicatorDelay(0);
                    oView.setBusy(true);

                    // Campos que serão validados
                    const aInputs = [
                        oView.byId("userInput"),
                        oView.byId("passwordInput")
                    ];

                    const bValidationError = this.validator.validateEmptyFields(aInputs);

                    if (bValidationError) {
                        MessageToast.show("Informe o Usuário e Senha");
                        return;
                    }

                    const username = this.byId("userInput").getValue().trim();
                    const password = this.byId("passwordInput").getValue();
                    sessionStorage.setItem("token", "");

                    const u = await window.PortalApp.login(username, password);
                    const perms = window.PortalApp.permissoesMenu(u);

                    sessionStorage.setItem("token", "sap_sl_authenticated");
                    sessionStorage.setItem("companyName", "Lipson");
                    sessionStorage.setItem("perms", JSON.stringify(perms));

                    const oSessionModel = this.getOwnerComponent().getModel("session");
                    if (oSessionModel) {
                        oSessionModel.setProperty("/usuario", u);
                    }

                    document.title = "Análise de Carteira - Lipson";
                    MessageToast.show(`Bem-vindo, ${u.nome || u.login}`);
                    this.getRouter().navTo("main", {}, true);
                } catch (err) {
                    let message;
                    if (err && (err.status === 401 || err.error === "Unauthorized")) {
                        message = "Usuário e/ou Senha inválidos";
                    } else {
                        message = this.getErrorDescription(err);
                    }
                    MessageToast.show(message, { duration: 6000 });
                } finally {
                    this.getView().setBusy(false);
                }
            },

            /**
             * Seta os campos que serão validados no MessageManager do SAP UI5
             */
            _attachHandlersValidation() {
                const oView = this.getView();
                const oCore = sap.ui.getCore && sap.ui.getCore();
                const oMsgMgr = oCore && oCore.getMessageManager && oCore.getMessageManager();
                if (oMsgMgr) {
                    const oUser = oView.byId("userInput");
                    const oPass = oView.byId("passwordInput");
                    if (oUser) {
                        oMsgMgr.registerObject(oUser, true);
                    }
                    if (oPass) {
                        oMsgMgr.registerObject(oPass, true);
                    }
                }
            }
        })
);
