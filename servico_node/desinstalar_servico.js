const path = require("path");
const { Service } = require("node-windows");

const svc = new Service({
    name: "SPS_Lipson_Portal_Materiais",
    script: path.join(__dirname, "runner.js")
});

svc.on("uninstall", () => {
    console.log("Serviço PortalSPS_UI5 desinstalado com sucesso.");
});

svc.uninstall();
