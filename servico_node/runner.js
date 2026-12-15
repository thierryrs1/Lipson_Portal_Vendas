const { spawn } = require("child_process");
const path = require("path");

const backendDir = path.resolve(__dirname, "..", "backend");
const porta = process.env.INSTALL_PORT || "8014";

function iniciar() {
    const proc = spawn("python", ["-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", porta], {
        cwd: backendDir,
        stdio: "inherit",
        windowsHide: true
    });

    proc.on("exit", (code) => {
        console.error(`[PortalSPS_UI5] Processo encerrado com código ${code}. Reiniciando em 3s...`);
        setTimeout(iniciar, 3000);
    });
}

iniciar();
