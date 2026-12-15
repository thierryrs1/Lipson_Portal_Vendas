@echo off
cd /d "%~dp0"
if not exist node_modules (
    echo Instalando node-windows...
    call npm install
)
echo Instalando servico Windows PortalSPS_UI5 (execute como Administrador)...
node instalar_servico.js
pause
