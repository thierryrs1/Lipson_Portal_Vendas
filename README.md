# Portal de Vendas & PCP - SPS (SAP UI5 Bootstrap)

Reconstrução do portal utilizando **SAP UI5 (via bootstrap)** no frontend, mantendo o motor MRP, regras de negócio, consultas SQL HANA e integração com a Service Layer do SAP Business One.

## Estrutura
- `backend/`: API FastAPI, motor MRP, autenticação via Service Layer e conector SAP HANA (`hdbcli`).
- `frontend/`: Aplicação SAP UI5 (`index.html`, `manifest.json`, `Component.js`, `app.js`, XML Views e Controllers).
- `sap/consultas/`: Consultas SQL executadas no SAP HANA.
- `.env`: Credenciais do SAP HANA e Service Layer.

## Como executar
```powershell
cd C:\SPS\Lipson\Portal_Vendas\PORTAL_UI5\backend
python -m uvicorn app.main:app --host 0.0.0.0 --port 8014
```
Acesse: `http://localhost:8014`
