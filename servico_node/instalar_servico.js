const path = require("path");
const { Service } = require("node-windows");

const svc = new Service({
    name: "SPS_Lipson_Portal_Materiais",
    description: "Portal de Materiais e Compras SPS (SAP UI5 + HANA + Service Layer)",
    script: path.join(__dirname, "runner.js"),
    wait: 2,
    grow: 0.5
});

svc.on("install", () => {
    console.log("Serviço PortalSPS_UI5 instalado! Iniciando...");
    svc.start();
});

svc.on("alreadyinstalled", () => {
    console.log("Serviço PortalSPS_UI5 já está instalado.");
});

svc.install();
