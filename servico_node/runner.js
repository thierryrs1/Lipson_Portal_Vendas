const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");

const backendDir = path.resolve(__dirname, "..", "backend");
const porta = process.env.PORTA || "8014";
const pythonExe = process.env.PYTHON_EXE || "C:\\Program Files\\Python314\\python.exe";
const userSite = "C:\\Users\\Admin\\AppData\\Roaming\\Python\\Python314\\site-packages";
const logFile = path.join(__dirname, "portal_servico.log");

function iniciar() {
    const out = fs.openSync(logFile, "a");
    const env = Object.assign({}, process.env, {
        PYTHONPATH: process.env.PYTHONPATH ? `${userSite};${process.env.PYTHONPATH}` : userSite
    });

    const proc = spawn(pythonExe, ["-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", porta], {
        cwd: backendDir,
        env: env,
        stdio: ["ignore", out, out],
        windowsHide: true
    });

    proc.on("exit", (code) => {
        fs.appendFileSync(logFile, `[PortalSPS_UI5] Processo encerrado com código ${code}. Reiniciando em 3s...\n`);
        setTimeout(iniciar, 3000);
    });
}

iniciar();
