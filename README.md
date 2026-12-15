# Portal de Materiais e Compras - SPS (SAP UI5 Bootstrap)

Portal reconstruído em **SAP UI5 (via bootstrap `sap_horizon`)**, mantendo todo o motor MRP (regras R1 a R8), consultas SQL diretas no SAP HANA (`hdbcli`) e autenticação/integração com a Service Layer do SAP Business One.

## Estrutura do Projeto
- `backend/`: API FastAPI, motor MRP, autenticação automática via Service Layer, conector direto SAP HANA (`hdbcli`) e monitoramento de progresso (`%`) em tempo real (`/api/admin/sap/progresso`).
- `frontend/`: Aplicação SAP UI5 Bootstrap (`index.html`, `manifest.json`, `Component.js`, `app.js`, `view/Main.view.xml`, `view/fragments/GrupoMateriais.fragment.xml` e Controllers), com toda a lógica centralizada em `app.js` (`window.PortalApp`).
- `sap/consultas/`: Consultas SQL executadas diretamente no SAP HANA.
- `.env`: Credenciais do SAP HANA (`DB_IP`, `DB_PORT`, `DB_USER`, `DB_PASS`, `DB_SCHEMA`) e Service Layer (`SL_URL`, `SL_COMPANY_DB`, `SL_USER`, `SL_PASS`, `SL_VERIFY_SSL`).

## Abas do Portal (Materiais e compras)
1. **Portal de Compras** (Faça Hoje / PCs atrasados para cobrar, Sugestões de compra, Carrinho, Pedidos gerados com PDF e Validação RFA)
2. **Ações de compra** (decisões do comprador e marcação de ações feitas)
3. **Estoque disponível** (projeção Livre na Data e Estoque por Lotes)
4. **Insumos e Compras** (necessidade, disponível, PCs abertos, saldo final, comprar, pedir até e exportação Excel)
5. **Pedidos de compra** (PCs da Carteira, Todos os PCs SAP, PCs com Excesso e Ajustes de PC)
6. **Extrato do Insumo** (fila de consumo unidade a unidade com motivo da posição)
7. **Estoque sem giro** (consulta por data de corte, exportação Excel e Dossiê)
8. **Insumos da Lipson** (Estoque Lipson, Sobras e Desempenho de Fornecedores)
9. **Insumos a vencer** (lotes próximos do vencimento e perda estimada)

*(A sincronização direta com o SAP HANA e barra de progresso `%` ficam disponíveis direto no botão **Sincronizar SAP** no cabeçalho superior.)*

## Como executar
```powershell
cd C:\SPS\Lipson\Portal_Vendas\PORTAL_UI5\backend
python -m uvicorn app.main:app --host 0.0.0.0 --port 8014
```
Acesse no navegador: `http://localhost:8014`
