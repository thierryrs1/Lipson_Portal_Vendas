/* eslint-disable no-unused-vars */
/* eslint-disable no-empty-function */
/* eslint-disable no-undef */
sap.ui.define(
  ["sps/wms/controller/BaseController", "sap/ui/model/json/JSONModel"],
  (BaseController, JSONModel) =>
    BaseController.extend("sps.wms.controller.etiquetavolume", {
      route: "etiquetavolume",
      async initialize() {
        const perms = JSON.parse(sessionStorage.getItem("perms"));
        if (!perms.Etiqueta_Volume) {
          this.navTo("home");
        }
        this.setModel(new JSONModel(), "Data");
        this.setModel(new JSONModel(), "TiposEtiqueta");
        this.setModel(new JSONModel(), "Impressoras");
        this.setModel(new JSONModel(), "Fornecedores");
        this.setModelProperty("Data", "YesNo", [
          {
            key: "",
            text: ""
          },
          {
            key: "Y",
            text: "Sim"
          },
          {
            key: "N",
            text: "Não"
          }
        ]);
        this.setModelProperty("Data", "CompanyName", sessionStorage.getItem("companyName"));
        this.carregaTiposEtiqueta();
        this.carregaImpressoras();
        this.carregaFornecedores();
      },

      async carregaTiposEtiqueta() {
        try {
          const tiposEtiqueta = await this.serverService.get("/etiqueta/getTiposEtiquetaVolume");
          tiposEtiqueta.splice(0, 0, { DocEntry: "", Descr: ""});
          this.setModelProperty("TiposEtiqueta", "Items", tiposEtiqueta);
        } catch (err) {
          this.showExceptionMessageBox("Erro", "getTiposEtiquetaVolume", err);
        }
      },

      async carregaFornecedores() {
        try {
          const fornecedores = await this.serverService.get("/etiqueta/getFornecedoresVolume");
          fornecedores.splice(0, 0, { CardCode: "", Text: ""});
          this.setModelProperty("Fornecedores", "Items", fornecedores);
        } catch (err) {
          this.showExceptionMessageBox("Erro", "getFornecedoresVolume", err);
        }
      },

      async carregaImpressoras(tipoEtq) {
        if (!tipoEtq) {
          tipoEtq = "";
        }
        try {
          const impressoras = await this.serverService.post(`/etiqueta/getImpressorasVolume`, { tipoEtq });
          impressoras.splice(0, 0, { Impressora: "" });
          this.setModelProperty("Impressoras", "Items", impressoras);
          if (impressoras.length == 2) {
            this.setModelProperty("Data", "Impressora", impressoras[1].Impressora);
          } else if (impressoras.length > 2) {
            const df = impressoras.find((p) => p.default == "Y");
            if (df) {
              this.setModelProperty("Data", "Impressora", df.Impressora);
            }
          }
        } catch (err) {
          this.showExceptionMessageBox("Erro", "getImpressorasVolume", err);
        }
      },

      carregaDados: async function () {
        sap.ui.core.BusyIndicator.show();
        this.getView().byId("tblList").clearSelection();
        const tblList = this.getView().byId("tblList");
        const aColumns = tblList.getColumns();
        for (var i = 0; i < aColumns.length; i++) {
          tblList.filter(aColumns[i], null);
        }
        try {
          const data = this.getModel("Data").getData();

          const filter = [
            data.ItemCode || "",
            data.Lote || "",
            data.DataIni || "",
            data.DataFin || "",
            data.CardCode || "",
            data.tipoEtq || "",
            data.Serial || ""
          ];
          const list = await this.serverService.post("/etiqueta/getListaImpressoesVolume", {
            filter,
          });

          if (!list || list.length == 0) {
            data.Items = [];
            this.setModelProperty("Data", "Items", []);
            sap.ui.core.BusyIndicator.hide();
            return;
          }

          if (list.length >= 5000) {
            this.showToast("Mostrando os 5000 itens mais recentes; reveja o filtro.")
          }

          const cols = Object.keys(list[0]);

          // cria model limpando nomes das props
          const modelList = [];
          list.map((line) => {
            const newLine = {};
            cols.map((col) => {
              const propName = col.replace(/ _\(.+$/, "");
              newLine[propName] = line[col];
            });
            modelList.push(newLine);
          });

          this.getModel("Data").setSizeLimit(modelList.length);

          this.setModelProperty("Data", "Items", modelList);

          // insere colunas na tabela

          tblList.destroyColumns();
          let visibleColCount = 0;
          for (let i = 0; i < cols.length; i++) {
            const capture = cols[i].match(/^(.+?) _\((.+)\)_(.{0,3})/);
            if (!capture) {
              continue;
            }
            const propName = capture[1];
            const label = capture[2];
            const formatOpt = capture[3];
            const isInput = /I/.test(formatOpt);
            const alignOpt = formatOpt.replace(/[0-9]/g, "");
            const isNumber = /[0-9]/.test(formatOpt);
            const isDate = /Data/.test(label);
            let decimals = "";
            if (isNumber) {
              decimals = capture[3].match(/([0-9]+)/)[1];
            }
            let hAlign = "Left";
            if (alignOpt) {
              if (alignOpt == "L") {
                hAlign = "Left";
              } else if (alignOpt == "C") {
                hAlign = "Center";
              } else if (alignOpt == "R") {
                hAlign = "Right";
              }
            }
            let template = {};
            if (!isInput) {
              if (isNumber) {
                template = new sap.m.ObjectStatus({
                  text: {
                    path: `Data>${propName}`,
                    textAlign: hAlign,
                    type: new sap.ui.model.type.Float({
                      maxFractionDigits: decimals,
                      minFractionDigits: decimals,
                    }),
                  }
                });
              } else {
                template = new sap.m.ObjectStatus({
                  text: {
                    path: `Data>${propName}`,
                    textAlign: hAlign,
                  },
                });
              }
            } else {
              template = new sap.m.Input({
                textAlign: hAlign,
                width: "7em",
                type: isNumber ? sap.m.InputType.Number : sap.m.InputType.Text,
                value: { path: `Data>${propName}` }
              });
            }

            const filterType = isNumber
              ? "Float"
              : isDate
              ? "Date"
              : "String";
            let filterTypeObj;
            if (filterType == "Float")
              filterTypeObj = new sap.ui.model.type.Float();
            else if (filterType == "Date")
              filterTypeObj = new sap.ui.model.type.String();
            if (filterType == "String")
              filterTypeObj = new sap.ui.model.type.String();
            visibleColCount++;
            const column = new sap.ui.table.Column({
              label: new sap.m.Label({ text: label }),
              hAlign,
              template,
              autoResizable: true,
              filterProperty: propName,
              filterType: filterTypeObj,
            });

            tblList.addColumn(column);
          }

        } catch (ex) {
          this.showExceptionMessageBox(
            "Erro",
            "Erro buscando lista de impressões",
            ex
          );
        } finally {
          sap.ui.core.BusyIndicator.hide();
        }
      },

      onFilter: function() {
        this.carregaDados();
      },

      onClearForm: function() {
        this.setModel(new JSONModel(), "Data");
        this.getView().byId("tblList").clearSelection();
        const tblList = this.getView().byId("tblList");
        const aColumns = tblList.getColumns();
        for (var i = 0; i < aColumns.length; i++) {
          tblList.filter(aColumns[i], null);
        }
      },

      onRowSelectionChange: function() {
        const tblList = this.getView().byId("tblList");
        const selectedIndices = tblList.getSelectedIndices();
        if (!selectedIndices || selectedIndices.length == 0) {
          this.tipoEtq = -1;
          this.carregaImpressoras();
          return;
        }
        
        const path = tblList.getContextByIndex(selectedIndices[0]).getPath();
        const model = this.getModel("Data");
        const item = model.getProperty(path);
        this.carregaImpressoras(item.tipoEtq);
        
      },

      onPrintPressed: async function() {
        const tblList = this.getView().byId("tblList");
        const selectedIndices = tblList.getSelectedIndices();
        if (!selectedIndices || selectedIndices.length == 0) {
          this.showErrorMessageBox("Erro", "Nenhuma linha selecionada");
          return;
        }
        const data = this.getModel("Data").getData();
        if (!data.Impressora || data.Impressora == "") {
          this.showErrorMessageBox("Erro", "Impressora não selecionada");
          return;
        }
      
        const confVolumesLineKey = [];
        const tipo = [];
        const model = this.getModel("Data");
        for (let i = 0; i < selectedIndices.length; i++) {
          const path = tblList.getContextByIndex(selectedIndices[i]).getPath();
          const item = model.getProperty(path);
          if (item.tipoEtq === '100X50 RECEB SEM CONF' || '100X50 RECEB SEM CONF STATUS' ||'60X30 RECEB SEM CONF' ||'60X30 RECEB SEM CONF STATUS'){
            confVolumesLineKey.push({
              volume: item.confVolumesLineKey,
              quantity: item.quantity,
              nota: item.serial
            });
          }else{
            confVolumesLineKey.push({
              volume: item.confVolumesLineKey,
              quantity: item.quantity
            });
          }
          if (tipo.length === 0) { tipo.push(item.tipoEtq) };
        }
        try {
          await this.serverService.post("/etiqueta/imprimeVolumes", { impressora: data.Impressora,tipo:tipo[0], confVolumesLineKeys: confVolumesLineKey});
          this.showSuccessMessageBox("Enviado", "Enviado para impressão");
          this.carregaDados();
        } catch (err) {
          this.showExceptionMessageBox("Erro", "Erro ao imprimir", err);
        }
        
      }
    })
);