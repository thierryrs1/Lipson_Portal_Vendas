# Manual Funcional, Regras de Negócio e Fórmulas de Cálculo — Portal Análise de Carteira (Lipson / SPS)

Este documento descreve de ponta a ponta como o **Portal Análise de Carteira — SPS (SAP UI5 + SAP HANA + Service Layer)** funciona, detalhando sua arquitetura, controle de acesso, o funcionamento de cada uma das **10 abas**, as **regras de negócio (R1 a R8)** e todas as **fórmulas matemáticas** executadas pelo motor MRP em níveis.

---

## 1. Visão Geral e Arquitetura do Portal

O portal analisa **todos os pedidos de venda e ordens de produção em aberto da Lipson** em um **cálculo global unificado** (porque vários clientes podem compartilhar matérias-primas/embalagens de estoque próprio da Lipson, enquanto outros usam estoque de industrialização dedicado do cliente) e recorta instantaneamente a visão do cliente selecionado no topo da tela.

```mermaid
flowchart LR
    SAP_B1["SAP Business One HANA\n(Schema SBO_LIPSON)"] -->|"13 Consultas SQL em paralelo\n(hdbcli em memória)"| MOTOR["Motor MRP Global\n(carga_sap.py + motor/core.py)"]
    SL["SAP Service Layer\n(/b1s/v1/Login & UDOs)"] <-->|"Login SAP + Vínculos\nSPS_MATPLAN_CLIENTE"| API["Backend FastAPI\n(Serviço Windows :8014)"]
    MOTOR <--> API
    API <-->|"Persistência 100% HANA\n+ 3 Tabelas Analíticas BI"| HANA_PORTAL["SAP HANA\n(Schema SPSPortalMateriais)"]
    API <-->|"JSON + Cache em Memória"| UI5["Frontend SAP UI5 Bootstrap\n(sap_horizon + app.js)"]
```

### Componentes Principais
| Camada | Tecnologia / Local | Papel |
|---|---|---|
| **Frontend** | SAP UI5 (`sap_horizon`) em [frontend/](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/frontend/) | Interface padrão SPS, com `BaseController.js`, `Validator.js`, XML Views/Fragments e **100% da comunicação HTTP e formatação centralizadas em [app.js](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/frontend/app.js)** (`window.PortalApp`). |
| **Autenticação e UDOs** | SAP Service Layer (`/b1s/v1/`) | Autentica os usuários diretamente com usuário e senha do SAP B1 (`/b1s/v1/Login`) e grava/remove vínculos de clientes por usuário no UDO `SPS_MATPLAN_CLIENTE`. |
| **Leitura ERP / Beas** | `hdbcli` em [sap/consultas/](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/sap/consultas/) | Executa as consultas SQL diretamente em memória no HANA (sem gerar planilhas intermediárias), montando pedidos, OPs do Beas, estrutura multinível, estoques, lotes/validades, empenhos, compras e lead times. |
| **Banco do Portal** | SAP HANA (`"SPSPortalMateriais"`) | Armazena decisões do planejador, prioridades, ajustes de PC, simulações, histórico de impactos, auditoria e **3 tabelas abertas de relatório** (`mrp_resultado_painel`, `mrp_resultado_insumos`, `mrp_resultado_explosao`). |
| **Serviço Windows** | `SPS_Lipson_Portal_Materiais` ([runner.js](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/servico_node/runner.js)) | Mantém a API e o portal rodando continuamente na porta `8014` com reinício automático. |

---

## 2. Login, Permissões e Filtro de Clientes por Usuário

1. **Autenticação direta no SAP**: Ao informar usuário e senha na tela de login ([Login.view.xml](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/frontend/view/Login.view.xml)), o backend valida as credenciais na **Service Layer** (`POST /b1s/v1/Login`). Não é necessário cadastrar senha separada no portal.
2. **Dropdown de Clientes ([CLIENTES_USUARIO.sql](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/sap/consultas/CLIENTES_USUARIO.sql))**:
   - **Superusuário SAP (`OUSR."SUPERUSER" = 'Y'`)**: enxerga automaticamente **todos** os grupos econômicos de `@SPS_GRUPOECONOMICO` + a opção consolidada **"Todos os meus clientes"**.
   - **Usuário comum SAP (`OUSR."SUPERUSER" <> 'Y'`)**: enxerga apenas os grupos econômicos vinculados ao seu `OUSR."USERID"` na tabela de usuário `@SPS_MATPLAN_CLIENTE` (`U_SPS_Usuario` × `U_SPS_GrpEcon`).
3. **Perfis Funcionais do Portal**:
   - `ADMIN` / `PLANEJADOR`: podem priorizar pedidos do cliente, alterar data manual / data do Pedido de Venda, simular cenários e registrar ajustes de PC.
   - `PCP` / `GESTOR` / `ADMIN`: podem definir **Prioridade Geral** (que passa na frente de outros clientes mediante motivo obrigatório) e acessar a **Visão do Gestor**.
   - `CONSULTA` / `COMERCIAL` / `CUSTOS` / `COMPRADOR`: visualização e exportação conforme alçada, sem alterar decisões de fila.

---

## 3. Conceitos Fundamentais da Carga SAP e MRP em Níveis

Antes de calcular faltas e datas, o conversor da carga ([carga_sap.py](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/backend/app/carga_sap.py)) transforma os dados brutos do SAP B1 / Beas nas contas do motor:

### 3.1. Conta de Estoque (`ITEM@DEPÓSITO`) e Dono do Material
No portal, o saldo nunca mistura material próprio da Lipson com material de industrialização enviado por um cliente. Cada conta tem a chave `ITEM@DEPÓSITO` (ex.: `MP00002381@LB-03` ou `EM00013954@B0448-33`), exibida nas tabelas em **duas colunas separadas** (`Código Item` e badge `Depósito`):
- **Normalização de depósitos (`norm_dep`)**:
  - Filial `LA...` / `A...` é consolidada na planta `LB...` / `B...`;
  - Sufixos operacionais disponíveis são consolidados na conta de armazém correspondente:
    - Estoque **Próprio Lipson (Full)**: `-01` (recebimento), `-03` (armazém), `-04` (separação) e `-05` (produção) $\rightarrow$ consolidam em **`-03`** (`dono = "LIPSON"`).
    - Estoque **Industrialização do Cliente**: `-31` (recebimento), `-33` (armazém), `-34` (separação) e `-35` (produção) $\rightarrow$ consolidam em **`-33`** (`dono = Nome do Cliente`).
  - Depósitos bloqueados/não utilizáveis ficam **fora** do disponível: `-02/-32` (reprovado), `-06/-38` (rejeito), `-07/-40` (teste), `-08/-41` (inspeção de PA), `-09/-42` (expedição de PA), `-36/-37/-39` e depósitos de terceiros (salvo parâmetro explícito).
- **Conversão de Milheiro**: Itens cuja UM de estoque no SAP é milheiro (`MI`, `MH`, `ML`, `MIL`) têm quantidades multiplicadas por $1.000$ para trabalhar na mesma base unitária (`UN`).
- **Industrialização (`clienteEnvia`)**: Quando `dono != "LIPSON"` e o depósito termina em `-3x`, o portal sabe que **quem envia o insumo é o cliente**, trocando automaticamente os textos de *"COMPRAR"* por *"CLIENTE ENVIAR / COBRAR ENVIO DO CLIENTE"*.

### 3.2. Demanda Real e Explosão MRP em Níveis (Semiacabados / Granel)
Para cada linha de Pedido de Venda (PA):
1. **Abatimento de PA já pronto**: Estoque de PA na expedição (`-09/-42`) ou inspeção final (`-08/-41`) vinculado ao pedido abate a necessidade; se cobrir $100\%$ da linha ($Q_{\text{exped}} \ge Q_{\text{pedido}}$), a linha recebe status `NA EXPEDIÇÃO - AGUARDA FATURAMENTO`.
2. **Demanda com OP × Sem OP**:
   - Se já existe Ordem de Produção (OP) aberta no Beas para a linha, a demanda dos componentes vem do **saldo real a baixar dos componentes da OP** (`OP_COMPONENTES`), respeitando pesagens/baixas já feitas.
   - Para a parcela do pedido **ainda sem OP aberta** (`saldo_sem_op`), o motor explode a **Estrutura de Produto vigente** (`ESTRUTURA`).
3. **Explosão em Níveis (GL / EI / PI — Granel e Semiacabados)**:
   - Quando um PA consome um semiacabado (ex.: granel `GL...`), o motor **abate primeiro o estoque disponível do semiacabado e as OPs avulsas de granel** que ficam prontas a tempo;
   - **Somente a falta líquida** do semiacabado é explodida para o nível inferior (matérias-primas `MP...` e embalagens `EM...`).
   - OPs avulsas de granel (sem pedido de venda direto) são marcadas como `op_granel`: elas participam normalmente do consumo de MP, mas não poluem a lista de pedidos de clientes (aparecem vinculadas dentro do PA que consome aquele granel).

### 3.3. Regra FEFO de Validade de Lotes (30 dias)
Os lotes em estoque com data de validade passam por simulação **FEFO** (*First Expired, First Out* — vence primeiro, sai primeiro) na ordem da fila:
- Se o lote **vence antes** da data em que um PA da fila conseguiria consumi-lo, essa quantidade é classificada como **`VAI PERDER`** (é descontada do estoque útil da carteira e gera alerta vermelho `LOTE PERDE` no PA).
- Se há consumo antes do vencimento (dentro da janela padrão de 30 dias), o lote é classificado como **`USAR ESTE LOTE PRIMEIRO`** (gera alerta amarelo `LOTE VENCE (30d)` para o PCP/almoxarifado priorizar a separação daquele lote).

---

## 4. Fórmulas Matemáticas do Motor MRP ([motor/core.py](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/backend/app/motor/core.py))

 internamente, todas as datas são convertidas em **números seriais inteiros de dias** (base Excel `1899-12-30`), eliminando ambiguidades de fuso horário, com tolerância numérica $\text{TOL} = 10^{-6}$ (resíduos menores que $10^{-6}$ são tratados como zero).

### 4.1. Datas-Base de Cada Linha de Pedido (PA)

Para cada linha de pedido $p$ na carteira, com data original do Pedido de Venda $E_{\text{pdv}}$:

1. **Entrega Considerada ($E_p$)**:
   $$E_p = \begin{cases} D_{\text{manual}}, & \text{se houver Data Manual gravada} \\ E_{\text{pdv}}, & \text{caso contrário} \end{cases}$$

2. **Lead Time (Prazo) de Produção ($\text{LT}_p$)**:
   $$\text{LT}_p = \begin{cases} \text{LT}_{\text{decisão}}, & \text{se informado manualmente na linha} \\ \text{LT}_{\text{cliente}}, & \text{se o cliente tiver prazo específico} \\ \text{LT}_{\text{padrão}}, & \text{padrão Lipson (32 dias na carga SAP)} \end{cases}$$

3. **Data Limite dos Insumos / Data de Necessidade ($H_p$ — coluna *"Mat. até"*)**:
   $$H_p = E_p - \text{LT}_p$$
   *(É a data em que todos os insumos precisam estar na fábrica para dar tempo de produzir e entregar em $E_p$).*

4. **Linhas Fora da Conta ($\text{fora}_p$)**:
   - Se a situação manual do PA for `PRODUZIDO`, `PRODUZINDO` ou `REPROVADO`, a linha sai do consumo de estoque ($\text{nec} = 0$).
   - Se a situação do PA for `GL FABRICADO`, apenas as matérias-primas (`MP*`) daquele PA zeram necessidade ($\text{nec}_{\text{MP}} = 0$), mantendo o consumo das embalagens (`EM*`).

---

### 4.2. Ordem da Fila de Atendimento e Regras R1, R2, R3 e R8

Quando dois ou mais PAs precisam do mesmo insumo `ITEM@DEPÓSITO`, quem recebe o estoque e os Pedidos de Compra primeiro é definido pela fila `rank_ins` daquele insumo:

1. **1º na fila — Programados pelo PCP com OP aberta no Beas**:
   - Primeiro os programados com material já em casa (ordenados pela `data_programada`);
   - Depois os programados em exceção contando com chegada de PC (ordenados pela `data_programada`).
   - *Regra WEB44*: Se estiver marcado como programado mas **sem OP aberta no Beas**, não reserva material nem fura a fila (exibe alerta `PROGRAMADO SEM OP`).
   - *Regra R3*: Linha programada pelo PCP trava a alteração de Data do PV pelo planejador.
2. **2º na fila — Prioridade Geral (`prioridade_geral` — PCP / Gestor / Admin)**:
   - É a **única** prioridade manual que passa na frente de outros clientes em insumos compartilhados da Lipson (exige justificativa obrigatória registrada no histórico de impactos).
3. **3º na fila — Proteção de Material Completo (Regra R8)**:
   - A cada carga, o portal tira uma "foto" (`MaterialEstado` — Regra R4) das linhas que **já estavam com 100% do material garantido** (`EM CASA` ou `COMPLETO COM PC`).
   - Em insumos compartilhados da **Lipson**, se entrar um **pedido novo de outro cliente** ($D_{\text{criação\_novo}} > D_{\text{completo\_protegido}}$) com data mais curta tentando "roubar" a MP de quem já estava completo, a **Regra R8** ativa iterativamente a vez protegida: o pedido que já estava completo mantém seu material e o pedido recém-chegado aguarda logo atrás dele.
4. **4º na fila — Demais Pedidos pela Data de Necessidade ($H_p$) + Prioridade do Cliente (Regras R1 e R2)**:
   - Entre clientes diferentes, vale estritamente a **Data de Necessidade ($H_p$)**.
   - **Regra R1 (Isolamento entre Clientes)**: Quando o planejador define `Prioridade Cliente` ($1, 2, 3\dots$ — **Regra R2**: número único por cliente, com renumeração automática confirmada), essa prioridade **só troca os PAs do próprio cliente entre as "vezes" (cotas/datas) que aquele cliente já conquistou na fila**.
   - Matematicamente, o pool de estoque/PCs conquistado pelo cliente nas suas datas originais é redistribuído internamente na ordem da prioridade escolhida (`_extrato_r1`), garantindo **zero impacto** no saldo e nas datas de qualquer outro cliente!

---

### 4.3. Balanço "Conta Bancária" de Cada Insumo no PA (`CalcLinha`)

Para um insumo com **Estoque Disponível Inicial** $G$ e lista de **Pedidos de Compra abertos** $\text{PCs} = \{(q_i, d_i)\}$ (já considerando eventuais ajustes/simulações de PC):

- **Total de PCs em aberto do insumo ($\text{AD}$)**:
  $$\text{AD} = \sum_{i} q_i$$

- **Oferta até a Data de Necessidade da linha ($K$)**:
  $$K = G + \sum_{d_i \le H_p} q_i$$
  *(Observação: no cálculo de cobertura da carteira, um PC com data vencida $d_i < \text{hoje}$ conta como oferta contratada já comprada, mas acende o alerta de **PC Atrasado / Risco** até ser efetivamente recebido ou reprogramado).*

- **Necessidade Acumulada na Fila até esta linha ($L$)**:
  $$L = \sum_{\text{rank}(x) \le \text{rank}(c)} \text{nec}_x$$
  *(Ajustada pela Regra R1 caso o cliente tenha reordenado seus próprios PAs).*

- **Saldo do Insumo Após Atender esta Linha ($M$)**:
  $$M = K - L$$

- **Falta do Insumo nesta Linha na Data Necessária ($N$)**:
  $$N = \begin{cases} 0, & \text{se ignorado ou PA fora da conta} \\ \min\big(\text{nec},\; \max(0,\; L - K)\big), & \text{caso contrário} \end{cases}$$

- **Parcela da Falta que Precisa COMPRAR ($\text{AE}$ — sem nenhum PC que cubra)**:
  $$\text{AE} = \begin{cases} 0, & \text{se } N = 0 \\ \min\big(N,\; \max(0,\; L - (G + \text{AD}))\big), & \text{caso contrário} \end{cases}$$

- **Parcela da Falta Coberta por PC que Chega Depois (Antecipável)**:
  $$\text{PC}_{\text{cobre}} = N - \text{AE}$$

- **Data em que os PCs Existentes Cobrem a Parte Comprada ($O$)**:
  $$O = \min \left\{ d_i \;\middle|\; G + \sum_{d_j \le d_i} q_j \ge (L - \text{AE}) - 10^{-9} \right\}$$

- **Data em que Este Insumo Fica Completo para o PA ($\text{AF}$)**:
  $$\text{AF} = \begin{cases} 0 \text{ ("em casa / no prazo")}, & \text{se } N = 0 \\ O, & \text{se } N > 0 \text{ e } \text{AE} = 0 \text{ (coberto por PC futuro)} \\ \text{SEM\_PREVISÃO}, & \text{se } \text{AE} > 0 \text{ e o insumo não tem Lead Time cadastrado} \\ \max\big(O \text{ (se } N-\text{AE}>0\text{)},\; \text{hoje} + \text{LT}_{\text{insumo}}\big), & \text{se } \text{AE} > 0 \text{ com Lead Time} \end{cases}$$

#### Status Individual do Insumo dentro do PA
| Condição | Status Calculado |
|---|---|
| $N = 0$ | `OK` |
| $N > 0$ e $\text{AE} = 0$ | `ATRASA - PC chega dd/mm` |
| $\text{AE} > 0$ e $N - \text{AE} > 0$ | `PC PARCIAL - COMPRAR` |
| $\text{AE} > 0$, $N - \text{AE} = 0$ e $\text{AD} > 0$ | `PC INSUFICIENTE - COMPRAR` *(os PCs existentes já foram consumidos por PAs anteriores na fila)* |
| $\text{AE} > 0$ e $\text{AD} = 0$ | `SEM PC - COMPRAR` |

---

### 4.4. Previsão de Entrega, Atraso e Situação Final do Pedido (PA)

Consolidando todos os insumos $c \in \text{PA}_p$:

1. **Quantidade de Insumos em Falta**:
   $$F_p = \sum_{c \in \text{PA}_p} \mathbb{I}(N_c > 0)$$

2. **Data em que TODOS os Insumos do PA Ficam Completos ($\text{Comp}_p$)**:
   $$\text{Comp}_p = \begin{cases} \text{"COMPLETOS"}, & \text{se } F_p = 0 \\ \text{"SEM PREVISÃO"}, & \text{se } \max_c(\text{AF}_c) = \text{SEM\_PREVISÃO} \\ \max_c(\text{AF}_c), & \text{caso contrário} \end{cases}$$

3. **Ajuste de Dia Útil (`dia_util`)**:
   Na carga SAP, qualquer data final calculada que caia no sábado soma $+2$ dias (segunda-feira) e no domingo soma $+1$ dia (segunda-feira), replicando a função `SPS_VALID_DIA_UTIL`:
   $$\text{Util}(d) = \begin{cases} d + 2, & \text{se } d = \text{sábado} \\ d + 1, & \text{se } d = \text{domingo} \\ d, & \text{se dia de semana} \end{cases}$$

4. **Previsão Calculada de Entrega do PA ($\text{Prev}_p$)**:
   $$\text{Prev}_p = \begin{cases} D_{\text{programada\_PCP}}, & \text{se a linha está programada pelo PCP (com OP aberta)} \\ \max\big(E_p,\; \text{Util}(\text{hoje} + \text{LT}_p)\big), & \text{se } F_p = 0 \text{ (todos os insumos disponíveis)} \\ \max\big(E_p,\; \text{Util}(\max(\text{Comp}_p, \text{hoje}) + \text{LT}_p)\big), & \text{se } F_p > 0 \text{ com data } \text{Comp}_p \\ \text{Sem Previsão}, & \text{se } \text{Comp}_p = \text{"SEM PREVISÃO"} \end{cases}$$

5. **Atraso em Dias ($\text{Atraso}_p$)**:
   $$\text{Atraso}_p = \max(0,\; \text{Prev}_p - E_p)$$

6. **Árvore de Situação do Pedido (`situacao`)**:
   - `PRODUZIDO` / `PRODUZINDO` / `REPROVADO`: se marcado fora da conta;
   - `NA EXPEDIÇÃO - AGUARDA FATURAMENTO`: se o saldo pronto no depósito `-09/-42` já cobre a quantidade do pedido;
   - `SEM DATA`: se o pedido não tem data de entrega;
   - `NO PRAZO`: se $F_p = 0$ e $\text{Atraso}_p = 0$;
   - `ATRASA - PRAZO DE PRODUÇÃO`: se $F_p = 0$ (material todo ok!), mas $\text{hoje} + \text{LT}_p > E_p$;
   - `ATRASA - AGUARDA PC`: se $F_p > 0$, mas $\sum \text{AE}_c = 0$ (tudo o que falta já tem Pedido de Compra aberto, só chega depois de $H_p$);
   - `COMPRAR - AINDA DÁ TEMPO`: se existe $\text{AE}_c > 0$, mas $\text{hoje} + \text{LT}_{\text{insumo}} + \text{LT}_p \le E_p$ ($\text{Atraso}_p = 0$ se comprar já);
   - `FALTA COMPRAR - ATRASA`: se existe $\text{AE}_c > 0$ e mesmo comprando hoje atrasa ($\text{Atraso}_p > 0$);
   - `FALTA COMPRAR - SEM PREVISÃO`: se falta comprar algum insumo que não possui Lead Time cadastrado.
   *(Nota Regra R5: se todos os insumos faltantes forem de depósito `-3x` do cliente, `FALTA COMPRAR` é exibido na tela como `FALTA ENVIO DO CLIENTE`).*

7. **Classificação de Valor R$ e Risco de Faturamento no Mês (`classe_mes`)**:
   - **`completo`**: todos os insumos em casa (sem depender de PC atrasado);
   - **`aguarda_pc`**: depende de PC aberto que chega antes do dia de corte do mês;
   - **`risco`**: aguarda fornecedor, **porém** o PC está atrasado ($d_i < \text{hoje}$) **ou** o material só completa a partir do **dia de corte do mês da entrega** (padrão: **dia 15**) ou em mês posterior — alto risco de não dar tempo de produzir/faturar dentro do mês;
   - **`comprar`**: falta emitir compra (ou envio do cliente);
   - **`fora`**: já produzido / em produção.

---

### 4.5. Consolidação por Insumo e Algoritmo "O QUE FAZER" ([motor/textos.py](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/backend/app/motor/textos.py))

Para cada conta de insumo `ITEM@DEPÓSITO`:
- **Necessidade Total**: $K_{\text{tot}} = \sum \text{nec}_c$
- **Disponível Hoje**: $H_{\text{disp}}$
- **Pedidos de Compra Abertos**: $L_{\text{pc}} = \sum q_i$
- **Saldo Final ao Fim da Carteira**:
  $$M_{\text{final}} = H_{\text{disp}} + L_{\text{pc}} - K_{\text{tot}}$$
- **Comprar Total Líquido**:
  $$\text{Comprar}_{\text{tot}} = \max(0,\; -M_{\text{final}})$$
- **Soma das Faltas nas Datas**:
  $$F_{\text{datas}} = -\sum N_c$$
  *(Repare que um insumo pode ter $M_{\text{final}} \ge 0$ e ainda assim ter $F_{\text{datas}} < 0$: significa que já existe PC comprado suficiente, mas ele chega **depois** da data que o PA precisa $\rightarrow$ a ação é **ANTECIPAR PC**, não comprar mais!).*

#### Como o Plano Mês a Mês ("O QUE FAZER") é Calculado:
1. Os consumos da fila são agrupados primeiro no bloco **`JÁ VENCIDO`** ($H_p < \text{hoje}$) e depois mês a mês (`YYYY-MM`).
2. Para cada mês em que a oferta acumulada não cobre o consumo acumulado, define-se a **Data-Alvo ($\text{alvo}$)** = data da **1ª falta do mês** (ou `hoje`, se já vencido).
3. A quantidade a resolver no mês cobre **o mês inteiro de uma vez só até a 1ª falta do mês**:
   $$\text{Receber}_{\text{mês}} = \max\Big(0,\; \max_{r \in \text{mês}}(\text{Acum}_r) - \text{Oferta}(\text{alvo})\Big)$$
4. O algoritmo resolve $\text{Receber}_{\text{mês}}$ em **3 passos ordenados**:
   - **Passo A (Cobrar / Confirmar)**: lista PCs atrasados ($d_i < \text{hoje}$) ou que chegam hoje ($d_i = \text{hoje}$).
   - **Passo B (Antecipar PCs futuros primeiro)**: consome o saldo disponível de PCs com $d_i > \text{alvo}$ (informando quanto antecipar do PC e quanto de saldo pode continuar na data original).
   - **Passo C (Comprar / Cobrar Envio do resto)**: se ainda sobrar falta após antecipar todos os PCs futuros, gera ordem de compra com:
     $$\text{Pedir até} = \text{alvo} - \text{LT}_{\text{insumo}}$$
     Se $\text{Pedir até} < \text{hoje}$, marca como **`HOJE [URGENTE]`**, informando em que dia chega ($\text{hoje} + \text{LT}_{\text{insumo}}$) e quantos dias após a necessidade.

#### Fórmula de Alerta de Excesso / Sobra de Compra:
Quando há PCs em aberto ($L_{\text{pc}} > 0$) e $M_{\text{final}} = H_{\text{disp}} + L_{\text{pc}} - K_{\text{tot}} > 0$:
- **Excesso Grave (`EXCESSO` — vermelho)**: $L_{\text{pc}} > K_{\text{tot}}$ (só os PCs abertos já superam toda a necessidade da carteira; o estoque atual inteiro nem seria tocado).
- **Sobra (`SOBRA` — amarelo)**: $H_{\text{disp}} + L_{\text{pc}} > K_{\text{tot}}$ com $L_{\text{pc}} \le K_{\text{tot}}$, indicando sobra ao final da carteira de $\min(L_{\text{pc}}, M_{\text{final}})$.

---

## 5. Guia Completo de Cada Aba do Portal

### Aba 1 — Painel de Pedidos *(Tela Principal)*
Mostra todas as linhas de Pedido de Venda (e OPs) do cliente selecionado (ou de todos os clientes permitidos).
- **Cabeçalho Superior (ToolHeader)**:
  - Seletor de **Cliente** (troca instantânea em cache), resumo da data-base e quantidade de PAs, botão **Simular** (ou **Gravar / Descartar Simulação**) e botão **Sincronizar SAP** com barra de progresso em tempo real (`%` e etapa atual).
- **Bloco 1 de KPIs — Prazo (6 cards clicáveis)**:
  - *Linhas de pedido (PAs)*, *No prazo*, *Atrasam c/ material ou PC*, *Dependem de compra*, *Produzidos / produzindo* e *Priorizados*. Clicar em qualquer card filtra a tabela imediatamente.
- **Bloco 2 de KPIs — Material em Valor R$ com IPI (6 cards)**:
  - Soma financeira da carteira dividida em *Valor da carteira*, *Material completo*, *Aguarda fornecedor*, *Risco no mês (corte dia 15 ou PC atrasado)*, *Falta comprar* e *Produzido / produzindo*, exibindo o `% da carteira` que cada fatia representa.
- **Filtros e Colunas Expansíveis**:
  - Busca textual livre, filtro por Cliente (na visão Todos), Pedido, Mês de Entrega e checkbox **"Mostrar mais colunas (fila, datas e decisões)"** (exibe posição na `Fila`, `Mat. até`, `Data manual`, `Prio Cli.`, `Prio Geral`, `LT Prod.` e `Observação`). Todas as tabelas permitem **duplo clique no cabeçalho da coluna para ordenar**.
- **Ações na Linha e no Topo**:
  - **Clique na linha ou botão `Detalhes`**: abre o modal completo do PA com:
    1. *Mensagem pronta para o cliente* + botão **Copiar mensagem**;
    2. *Decisões do Planejador / PCP*: permite gravar `Prioridade Cliente`, `Prioridade Geral`, `Data Manual`, `Situação do PA` (`A PRODUZIR`, `GL FABRICADO`, `PRODUZINDO`, `PRODUZIDO`, `REPROVADO`), `LT Produção` e `Observação`. Se a prioridade colidir com outra do mesmo cliente, pergunta se deseja **renumerar automaticamente**; se piorar outra linha ou for Prioridade Geral, abre o modal de **Impacto e Motivo** mostrando quem piora antes de gravar.
    3. *Explosão de Insumos desta Linha*: mostra cada `Código Item` e `Depósito`, consumo, `Saldo antes → depois`, falta e como resolver, data de chegada e situação (clicar em qualquer insumo abre direto o **Extrato do Insumo**).
  - **Botão Calendário (`Mudar data do Pedido de Venda`)**: altera a data considerada do PV mediante motivo padronizado, mostrando quantas linhas melhoram ou pioram.
  - **Mensagens por pedido**: agrupa todos os itens de cada pedido do cliente em textos prontos para e-mail/WhatsApp.
  - **Exportar para Excel** (interno completo) e **Relatório para o cliente (Excel)** (versão externa limpa: oculta preços internos, fornecedores, números de PC, prioridades internas e observações confidenciais).

---

### Aba 2 — Visão Geral
Resumo executivo da carteira selecionada para reuniões rápidas:
- Alertas automáticos de insumos sem Lead Time e lotes a vencer;
- KPIs de linhas no prazo, atrasadas, sem previsão e **Atraso Médio (em dias)** das linhas atrasadas:
  $$\text{Atraso Médio} = \text{round}\left(\frac{\sum_{p \in \text{atrasados}} \text{Atraso}_p}{|\text{atrasados}|}\right)$$
- **Tabela Resumo por Mês de Entrega**: quantidade de linhas, unidades totais, valor em R$, valor já com material completo, linhas no prazo, linhas que atrasam e maior atraso de cada mês (clicar no mês abre o Painel já filtrado naquele mês);
- **Top 15 Insumos Críticos**: os 15 insumos com maior falta nas datas da carteira atual.

---

### Aba 3 — Resumo de Insumos por Mês
Matriz temporal de planejamento de materiais + exportação para Excel formatado:
- Permite alternar a **Base de Data**:
  - *Por data de necessidade do insumo* ($H_p = E_p - \text{LT}_p$);
  - *Por data de entrega do PA* ($E_p$).
- Permite alternar o **Valor Exibido**:
  - `Necessidade do mês` (consumo bruto mensal);
  - `Falta (necessidade − estoque)` (abate o estoque disponível começando pelos meses mais antigos, sem contar PCs);
  - `Falta contando pedidos que chegam a tempo` ($\sum N_c$);
  - `Falta comprar (sem nenhum pedido)` ($\sum \text{AE}_c$).

---

### Aba 4 — Insumos e Compras
Painel operacional para Compras e Planejamento acompanharem cada conta `ITEM@DEPÓSITO`:
- **7 KPIs Clicáveis**: *Todos*, *Com falta na data*, *Comprar (Lipson)*, *Cobrar envio (Cliente)*, *Antecipar PC*, *Pedir hoje (Urgente)* e *Sobra / Excesso*.
- Filtro por **Dono do Estoque** (`LIPSON` vs. cada cliente de industrialização), busca rápida, toggle de *Não controlados* e toggle de colunas extras (*Falta nas datas*, *Precisa até*, *Sobra / Excesso*).
- Coluna **Próxima ação** com a instrução imediata resumida + botão **`Plano`** que abre o modal detalhado com o **Plano de ação mês a mês**, lista de **PAs com falta** daquele item e **Pedidos de compra em aberto** + atalho para o Extrato.

---

### Aba 5 — Pedidos de Compra
Gestão e simulação da carteira de compras vinculada aos insumos da carteira:
- **Sub-aba 1 (`Todos da Carteira`)**: todos os PCs abertos no SAP para os insumos usados pelo cliente (`Nº PC`, `Código Item`, `Depósito`, `Descrição`, `Fornecedor`, `Chegada`, `Quantidade`, `Origem`).
- **Sub-aba 2 (`PCs Atrasados`)**: destaca apenas os PCs cuja data de entrega prevista no SAP já venceu ($d_i < \text{data\_base}$), com contagem de dias de atraso para cobrança imediata de fornecedores.
- **Sub-aba 3 (`Simular / Ajustar Recebimento de PC`)**: permite ao planejador simular ou gravar uma nova data de chegada, alterar quantidade (ou zerar para simular cancelamento) de um PC existente, ou incluir um **PC Manual (`MANUAL`)** para ver na hora quantos PAs voltam para o prazo.

---

### Aba 6 — Extrato do Insumo
Funciona exatamente como um **extrato bancário** do material para explicar o porquê de cada falta sem caixa-preta:
1. **Seletor pesquisável do Insumo** (por código, descrição ou depósito).
2. **5 Cards Superiores**: identificação/dono/situação, *Estoque Disponível Hoje*, *Pedidos de Compra Abertos*, *Necessidade Total* e *Lead Time / Saldo Final / Falta nas Datas*.
3. **Painel Dividido**:
   - **Esquerda — Bloco `O QUE FAZER`**: selos de resumo (*Antecipar*, *Comprar / Pedir hoje*, *Cobrar atrasados*) e cards mês a mês dizendo quanto receber, até qual dia, qual PC antecipar e quanto comprar (além de alerta de excesso/sobra, se houver).
   - **Direita — `Pedidos de compra deste insumo`**: todos os PCs do item com destaque em vermelho para atrasados e indicação de origem (`SAP`, `SAP - ALTERADO`, `MANUAL`).
4. **Barra de Saldo Inicial + Tabela Movimentos PA a PA**:
   - Lista todos os PAs que consomem aquele insumo na **ordem exata da fila de atendimento (`#`)**, mostrando: `PA / Pedido`, `Produto`, `Entrega PA`, `Precisa até`, `Saldo anterior`, `(+) PCs até a data` (listando quais números de PC entraram naquele ponto), `(−) Consumo`, `(=) Saldo após`, `Falta / Ação`, `Insumo chega` e `Situação`.

---

### Aba 7 — Insumos a Vencer *(Regra FEFO)*
Controle preventivo de perdas por validade de lote (janela padrão de 30 dias):
- **4 KPIs Clicáveis**: *Lotes a vencer*, *Vão perder (vencem antes do uso)*, *Usar primeiro (consumidos a tempo se priorizados)* e *Granel a vencer*.
- Toggle *"Apenas lotes usados pelo cliente selecionado"* vs. visão geral da fábrica.
- Tabela detalhando `Código Item`, `Depósito`, `Descrição`, `Lote`, `Validade`, `Prazo (dias)`, `Qtd no lote`, `Vai perder`, `Consome a tempo`, `Pedidos afetados` e `Situação`.
- Clicar na linha ou no botão **`Ver (N)`** abre o modal com todos os **Pedidos / PAs que dependem daquele lote** (permitindo saltar direto para o PA no Painel ou para o Extrato do Insumo) + **Exportação Excel** com abas `LOTES` e `PEDIDOS`.

---

### Aba 8 — Simular e Ver Impacto
Ambiente seguro ("rascunho") para reuniões de planejamento e S&OP:
- **Modo Simulação (`Iniciar` / `Gravar Simulação` / `Descartar`)**:
  - Ao ativar, cada usuário ganha um rascunho isolado na tabela `simulacoes` (`usuario_id + cliente_id`).
  - Todas as mudanças feitas no Painel (prioridades, datas, situações, LT) e em Pedidos de Compra recalculam todas as abas **somente para quem está simulando**, sem alterar nada para os demais usuários.
  - Ao clicar em **Gravar Simulação**, todas as operações do rascunho são validadas, auditadas no histórico de impactos e aplicadas oficialmente (ou descartadas em 1 clique com **Descartar**).
- **Sub-aba `Impacto das Prioridades`**: compara lado a lado a previsão de cada PA *Sem Prioridade (ordem natural de data)* × *Com Prioridade Atual*, mostrando quem **MELHOROU** e quem **PIOROU**.
- **Sub-aba `Sugestões Automáticas`**: o motor varre oportunidades na carteira (ex.: antecipar um PC específico ou inverter prioridade de dois PAs do cliente para destravar entregas) e permite aplicar a sugestão em 1 clique.
- **Sub-aba `Comparar Cargas`**: compara duas sincronizações históricas do SAP do mesmo cliente mostrando o que entrou, saiu, melhorou ou atrasou de uma carga para outra.

---

### Aba 9 — Visão do Gestor
Painel consolidado multi-cliente para Diretoria, Gestores, PCP e Compras:
- **Tabela Consolidado por Cliente**: coloca todos os clientes lado a lado com *Data-Base*, *Total de PAs*, *Valor da Carteira (R$)*, *No Prazo*, *Aguarda PC*, *Falta Comprar* e *Maior Atraso* (clicar em qualquer cliente abre o Painel de Pedidos já posicionado nele).
- **Tabela Consolidado Geral por Mês**: soma todas as linhas, unidades, entregas no prazo e atrasos da fábrica mês a mês.

---

### Aba 10 — Clientes por Usuário *(Administração SAP — exclusivo `SUPERUSER = 'Y'`)*
Gerenciamento direto da tabela de usuário do SAP `@SPS_MATPLAN_CLIENTE` via **Service Layer**:
- Visível no menu lateral **Administração SAP** **somente** para usuários autenticados que possuam `SUPERUSER = 'Y'` na `OUSR` do SAP B1.
- Permite selecionar qualquer usuário ativo da `OUSR` e vincular um ou múltiplos Grupos Econômicos (`@SPS_GRUPOECONOMICO`) de uma vez (com botão *"Selecionar pendentes"*), executando `POST /b1s/v1/SPS_MATPLAN_CLIENTE` na Service Layer com geração automática do `Code` sequencial de 9 dígitos.
- Permite pesquisar, filtrar por usuário e remover vínculos (`DELETE /b1s/v1/SPS_MATPLAN_CLIENTE('{Code}')`), invalidando o cache do usuário na hora para que o dropdown dele já reflita os novos clientes imediatamente.

---

## 6. Tabelas Analíticas Abertas no SAP HANA para BI / Relatórios

Além das tabelas transacionais do portal no schema `"SPSPortalMateriais"` (definidas em [DDL_PORTAL_HANA.sql](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/sap/DDL_PORTAL_HANA.sql)), o módulo [hana_relatorios.py](file:///C:/SPS/Lipson/Portal_Vendas/PORTAL_UI5/backend/app/hana_relatorios.py) mantém **3 tabelas colunares abertas** sempre atualizadas após cada sincronização SAP ou gravação de decisão, prontas para consumo direto no Power BI, Crystal Reports ou consultas SQL no HANA Studio:

1. **`"SPSPortalMateriais"."mrp_resultado_painel"`**: 1 linha por PA/Pedido de toda a fábrica com datas, previsão, atraso, situação, classe de risco, valores em R$, prioridades e programação PCP.
2. **`"SPSPortalMateriais"."mrp_resultado_insumos"`**: 1 linha por `ITEM@DEPÓSITO` com código do item, depósito, dono, disponível, PCs abertos, necessidade, saldo final, falta nas datas, quantidade a comprar, lead time e próxima ação.
3. **`"SPSPortalMateriais"."mrp_resultado_explosao"`**: explosão completa PA × Insumo na ordem da fila com consumo, saldo antes/depois, falta, cobertura por PC e data de chegada.
