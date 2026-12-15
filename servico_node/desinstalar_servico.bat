@echo off
cd /d "%~dp0"
echo Desinstalando servico Windows PortalSPS_UI5 (execute como Administrador)...
node desinstalar_servico.js
pause
