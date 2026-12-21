# Portal Análise de Carteira — SPS (SAP UI5 Bootstrap + 100% SAP HANA)

Portal enxuto reconstruído em **SAP UI5 (via bootstrap `sap_horizon`)** focado exclusivamente no módulo de **Análise de Carteira** (primeira onda do projeto), preservando 100% do motor MRP em níveis (regras R1 a R8), leitura paralela em memória direto no **SAP HANA** (`hdbcli` — sem geração intermediária de Excel), **persistência 100% no SAP HANA** (schema `"SPSPortalMateriais"`, sem dependência de SQLite) e autenticação/gravação via **Service Layer** do SAP Business One.

## Estrutura Enxuta do Projeto
- `backend/`: API FastAPI enxuta e motor MRP (`app/motor/`), persistência nativa no SAP HANA via `sqlalchemy-hana` + `hdbcli` (`app/db.py`, `app/hana_relatorios.py`), autenticação via Service Layer, conector HANA paralelo em memória (`sap_conector.py` + `_WbMemoria` em `carga_sap.py`) e cache multinível em memória (entradas descompactadas + cálculo MRP global pré-aquecido no startup + JSON limpo por cliente para troca instantânea).
- `frontend/`: Aplicação SAP UI5 Bootstrap (`index.html`, `favicon.ico`, `manifest.json`, `Component.js`, `app.js`, `base/Validator.js`, `controller/BaseController.js`, `view/Login.view.xml`, `view/Main.view.xml`, `view/fragments/GrupoAnalise.fragment.xml` e Controllers no padrão SPS), com toda a lógica HTTP/MRP centralizada em `app.js` (`window.PortalApp`).
- `sap/consultas/`: As **13 consultas SQL** essenciais do motor MRP da Análise de Carteira (`PEDIDOS`, `OP_POSICOES`, `OP_COMPONENTES`, `ESTRUTURA`, `COMPRAS`, `ITENS`, `LEAD_TIME`, `DEPOSITOS`, `ESTOQUE`, `EMPENHO`, `ITEM_DEPOSITO`, `CODIGO_CLIENTE`, `CLIENTES`) + `CLIENTES_USUARIO.sql` (regra de permissão do dropdown de clientes via `OUSR`, `@SPS_GRUPOECONOMICO` e `@SPS_MATPLAN_CLIENTE`).
- `sap/DDL_PORTAL_HANA.sql`: Script DDL único do **SAP HANA** (`CREATE COLUMN TABLE`, índices e triggers no schema `"SPSPortalMateriais"`) contendo todas as 42 tabelas operacionais/históricas do Portal + 3 tabelas analíticas abertas (`mrp_resultado_painel`, `mrp_resultado_insumos`, `mrp_resultado_explosao`) atualizadas automaticamente para relatórios SQL / BI / Crystal Reports.
- `docs/MANUAL_FUNCIONAL_E_CALCULOS.md`: **Documentação Funcional, Regras de Negócio (R1 a R8, FEFO) e Fórmulas Matemáticas completas** do motor MRP e de todas as 10 abas do portal.
- `servico_node/`: Instalador de Serviço do Windows via Node.js (`node-windows`) na porta `8014`.

## Telas Implementadas (Aba Análise)
1. **Painel de Pedidos** *(tela inicial principal)*:
   - Grid responsivo de 6 colunas para KPIs de **Prazo** (clicáveis com destaque visual do filtro ativo) e KPIs de **Valor em R$ (com IPI)** sem corte de títulos;
   - Filtros por busca, cliente, pedido, mês de entrega e toggle *"Mostrar mais colunas (fila, datas e decisões)"*;
   - Tabela com cabeçalho fixo (`sticky`), badges separados de situação/validade de lote e programação PCP/etapa da OP;
   - Modal **`Detalhes`** com explosão insumo a insumo do PA (`Consumo`, `Saldo antes → depois`, `Falta e como resolver`, `Insumo completo em`, `Situação`), mensagem pronta para o cliente com cópia em 1 clique e gravação de decisões (*Prioridade do cliente*, *Prioridade geral*, *Data manual*, *Situação do PA*, *Prazo de produção*, *Observação*);
   - Modal **Mensagens por pedido**, modal **Mudar data do Pedido de Venda**, **Exportar para Excel** e **Relatório para o cliente (Excel)**.
2. **Visão Geral** (KPIs, alertas, Resumo por Mês de Entrega e Insumos Críticos).
3. **Resumo de Insumos por Mês** (mapa mensal com colunas separadas de `Código` e `Depósito`, necessidade/entrega e falta/compra + Excel).
4. **Insumos e Compras** (7 KPIs clicáveis de filtro, colunas separadas de `Código` e `Depósito`, tipografia compacta, filtro por dono do estoque, *Próxima ação* resumida e modal `Plano` com ações mês a mês, PAs com falta e PCs + Excel).
5. **Pedidos de compra** (colunas separadas de `Código Item` e `Depósito` sem quebra de linha, Todos da Carteira, PCs Atrasados e Simulação/Ajuste de recebimento de PC + Excel).
6. **Extrato do Insumo** (cards de resumo do insumo, bloco **O QUE FAZER** mês a mês com selos de antecipação/compra/cobrança e alerta de excesso, tabela lateral de **Pedidos de compra do insumo** e extrato bancário completo PA a PA na ordem de atendimento da fila).
7. **Insumos a vencer** (lotes que vencem nos próximos 30 dias pela regra FEFO: KPIs clicáveis *Lotes a vencer*, *Vão perder*, *Usar primeiro* e *Granel a vencer*, colunas separadas de `Código Item` e `Depósito`, modal dos pedidos/PAs que usam cada lote e exportação Excel com abas `LOTES` e `PEDIDOS`).
8. **Simular e ver impacto** (Modo Simulação Iniciar/Gravar/Descartar, Impacto das Prioridades, Sugestões Automáticas e Comparar Cargas).
9. **Visão do Gestor** (consolidado de todos os clientes e meses).
10. **Clientes por Usuário (Administração SAP — exclusivo `SUPERUSER = 'Y'`)**:
    - Visível somente para superusuários do SAP (`OUSR."SUPERUSER" = 'Y'`);
    - Seleciona qualquer usuário ativo da `OUSR` e um ou vários clientes de `@SPS_GRUPOECONOMICO` (`MultiComboBox`), gravando diretamente via **Service Layer** no UDO `SPS_MATPLAN_CLIENTE` (`POST /b1s/v1/SPS_MATPLAN_CLIENTE` e `DELETE /b1s/v1/SPS_MATPLAN_CLIENTE('{Code}')`);
    - Invalida e sincroniza na hora o cache do dropdown de clientes do usuário vinculado e registra trilha de auditoria no portal.

## Serviço do Windows
Execute `servico_node\instalar_servico.bat` como Administrador para registrar/iniciar o serviço Windows, e acesse `http://localhost:8014`.
