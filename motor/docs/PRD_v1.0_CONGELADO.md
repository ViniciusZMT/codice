# Product Requirements Document (PRD) — Ecossistema Pessoal AI-Native (Headless)

| Metadado | Valor | 
| ----- | ----- | 
| **Versão** | `v1.0` | 
| **Status** | **CONGELADO (Aprovado nos Marcos A, B e C)** | 
| **Data de Congelamento** | 2026-12-03 | 
| **Modelo de Distribuição** | Open Source (Comunidade) | 
| **Ambiente-Alvo** | VM Pessoal de Assistentes de IA (ex.: OpenAI Dots, Meta Muse e equivalentes) | 
| **Escopo Coberto** | Fase 1 Completa — Recortes 1 a 5 | 

## 1. Visão do Produto e Problema

### 1.1 Problema

Usuários que administram finanças pessoais e empresariais (PF e PJ) enfrentam perdas financeiras silenciosas (assinaturas esquecidas, tarifas recorrentes, juros de financiamentos mal amortizados, furos de caixa inesperados) e alto risco operacional na triagem diária de e-mails, boletos e compromissos. Os assistentes de IA com VM própria oferecem capacidade conversacional e automação básica, mas carecem de uma **camada de dados estruturada, determinística, auditável e soberana** que execute regras rígidas de negócio sem alucinação matemática e sem aprisionamento a um único fornecedor de IA.

### 1.2 Visão

Construir um ecossistema pessoal **open source, *headless* (AI-native, sem front-end web) e portável**, executado dentro da VM de assistentes de IA. Ele fornece um banco de dados leve embarcado, motores determinísticos de cálculo/validação e *Skills* padronizadas para que qualquer assistente gerencie:

1. **Finanças Completas (PF e PJ isolados)** — contas, boletos, cartões com trava real de limite, Forecast 30/60/90 dias, financiamentos/amortização, investimentos (6 classes + pesquisa contextual) e radar de micro-vazamentos.

2. **E-mail Blindado** — triagem profissional via conector nativo + motor anti-golpe em camadas + ponte segura para Financeiro e Agenda.

3. **Agenda Sincronizada** — compromissos, reuniões e lembretes sincronizados com Google Calendar / Outlook + alertas cruzados de vencimentos e furo de caixa.

4. **Portabilidade e Sobrevivência na VM** — backup automático leve em nuvem (Google Drive / OneDrive, criptografia opcional), *Skill* de reinstalação/restauração pós-reset e pacote único de migração entre diferentes assistentes.

## 2. Registro de Decisões Consolidadas (Decision Log)

| ID | Decisão | Justificativa | Status | 
| ----- | ----- | ----- | ----- | 
| **DEC-001** | Fase 1 focada em **Finanças PF/PJ**, **Investimentos**, **E-mail Blindado** e **Agenda Sincronizada**; adiamento de Open Finance/Pix e Gateway WhatsApp próprio. | Elimina bloqueios regulatórios (Banco Central), custos recorrentes obrigatórios e risco de banimento/fraude financeira inicial. | Aprovada | 
| **DEC-002** | Execução **100% na VM do assistente** + **backup automático leve** (Drive/OneDrive) + **pacote único de migração entre agentes** + *Skill* de bootstrap pós-reset. | Custo zero de servidor, resiliência contra reset de VM e liberdade para trocar de plataforma de IA. | Aprovada | 
| **DEC-003** | Arquitetura **Headless (sem front-end)**, exclusiva para operação por IAs, com motor determinístico, **CRUD completo** e regras bloqueantes (ex.: trava real de limite de cartão). | Elimina alucinação matemática do LLM e garante integridade operacional real. | Aprovada | 
| **DEC-004** | **Forecast 30/60/90 dias separado (PF e PJ)** incorporando saldo atual, contas a pagar/receber, vencidos (com opção de reprogramação), **faturas futuras de cartão** e **financiamentos**. | Evita mistura patrimonial e prevê o dia exato e valor de qualquer furo de caixa. | Aprovada | 
| **DEC-005** | Ingestão financeira **híbrida multimodal** (Chat, **Áudio**, **Foto**, OFX/CSV/PDF e E-mail validado) com estágio obrigatório de conferência. | Máxima praticidade diária sem contaminar o livro-razão com erros de leitura. | Aprovada | 
| **DEC-006** | E-mail via **conector nativo do assistente** + Anti-golpe **determinístico local (Camada B)** com **plug-ins externos opcionais agnósticos (Camada C)**. | Zero atrito de configuração IMAP/SMTP e extensível sem amarrar o núcleo a fornecedores pagos. | Aprovada | 
| **DEC-007** | Agenda em modo **Híbrido Sincronizado** (Google Calendar / Outlook via conector do assistente + banco local portável). | Garante notificações push confiáveis no celular mesmo se a VM hibernar, preservando vínculos e histórico portável. | Aprovada | 
| **DEC-008** | **Criptografia opcional** nos backups e pacotes de migração, com aviso explícito de risco caso o usuário opte por desativar. | Equilibra facilidade de adoção na comunidade open source com proteção forte para quem desejar. | Aprovada | 
| **DEC-009** | Inclusão do módulo de **Investimentos** na Fase 1 com CRUD completo e integração de liquidez ao Forecast. | Fecha o ciclo patrimonial completo (passivos, fluxo de caixa e ativos). | Aprovada | 
| **DEC-010** | Investimentos em modo **Híbrido Gratuito** (séries oficiais CDI/Selic/IPCA + cotações gratuitas + fallback offline) + **pesquisa contextual sanitizada do assistente** vinculada aos ativos da carteira. | Custo zero para a comunidade, precisão numérica offline/online e inteligência ativa sobre a carteira real. | Aprovada | 
| **DEC-011** | Cobertura explícita de **6 classes de investimento** na v1 (`Renda Fixa/CDB`, `Tesouro Direto`, `Ações`, `FIIs`, `Cripto`, `Previdência`) exibindo **rentabilidade bruta e líquida estimada**. | Cobre a carteira típica do investidor brasileiro com visão real pós-tributação. | Aprovada | 
| **DEC-012** | Setup inicial pergunta perfis ativos (`Somente PF`, `Somente PJ` ou `PF + PJ`) bloqueando lado inativo; regra de corte de cartão padrão brasileira; alertas financeiros padrão **3 dias antes e no dia (vencimentos)** e **5 dias antes (furo de caixa)**, editáveis. | Reduz erro operacional e padroniza a experiência inicial brasileira. | Aprovada | 

## 3. Personas, Atores e Matriz de Permissões

| Persona / Ator | Papel no Ecossistema | Permissões | Restrições Rígidas | 
| ----- | ----- | ----- | ----- | 
| **Usuário Titular (PF/PJ)** | Dono soberano dos dados e decisor final. Interage via chat ou WhatsApp do assistente. | Leitura total; CRUD completo em todas as entidades; ajuste de limites; ativação/desativação de contextos (`PF`/`PJ`); aprovação de rascunhos; configuração de backup/criptografia, regras de e-mail, plug-ins externos e antecedência de alertas; exportação/importação de migração. | Sujeito apenas às travas matemáticas e de integridade do motor (ex.: não lançar compra acima do limite sem antes ajustar limite ou liberar saldo). | 
| **Assistente de IA (na VM)** | Operador conversacional das *Skills*. Traduz intenções do Titular em chamadas ao motor determinístico e conectores. | Consultar base; executar cálculos determinísticos; criar rascunhos (`PENDENTE_CONFIRMACAO`); efetivar CRUD sob comando explícito; rodar backup automático; executar pesquisa web sanitizada de investimentos; sincronizar agenda e triar e-mails. | **Proibido** calcular valores financeiros "de cabeça"; **proibido** burlar trava de limite; **proibido** executar exclusão destrutiva em cascata, purga definitiva, envio de e-mail ou convite/cancelamento de reunião com terceiros sem confirmação explícita; **proibido** gravar mídia/e-mail direto no livro-razão; **proibido** vazar saldos/quantidades/CNPJ em buscas web. | 
| **Entradas Externas (Foto, Áudio, OFX/CSV/PDF, E-mail, Fontes Web)** | Fontes de dados brutos (confiança zero). | Alimentar extração de rascunhos (`PENDENTE_CONFIRMACAO`) e briefings informativos (com fonte e data). | **Nenhuma** permissão de escrita direta no banco contábil, execução de comandos, alteração de limites, envio de mensagens ou exportação de backups. | 

## 4. Objetivos Mensuráveis (KPIs da Fase 1)

* **O1 — Integridade Financeira Determinística:** `0,00` de divergência entre saldos, limites disponíveis, faturas e Forecast frente à conferência manual em casos de referência.

* **O2 — Previsibilidade de Caixa:** Identificar antecipadamente `100%` dos dias com saldo negativo (furo de caixa) nas janelas de 30, 60 e 90 dias, separadamente em PF e PJ.

* **O3 — Zero Estouro Silencioso de Cartão:** `100%` das tentativas de lançamento acima do limite disponível bloqueadas pelo motor antes da gravação.

* **O4 — Resiliência e Portabilidade na VM:** Restauração completa pós-reset da VM (ou migração entre assistentes) em menos de 5 minutos com `100%` dos dados e vínculos preservados.

* **O5 — Precisão em Financiamentos & Amortização:** `0,00` de divergência em tabelas SAC/Price e simulações de amortização (prazo vs. parcela).

* **O6 — Visibilidade Patrimonial & Liquidez Cruzada:** Cobertura de `100%` das 6 classes de investimento (bruto e líquido estimado) com cruzamento de liquidez `D+0`/`D+1` no Forecast.

* **O7 — Detecção Proativa de Micro-vazamentos:** Identificação automática de assinaturas ocultas, reajustes silenciosos e micro-gastos recorrentes sem falsos positivos em parcelamentos finitos.

* **O8 — Blindagem de E-mail & Ponte Segura:** `100%` de bloqueio em testes simulados de *phishing* clássico e *prompt injection*, com extração segura de boletos legítimos para revisão.

* **O9 — Confiabilidade de Agenda & Zero Duplicidade:** `100%` dos eventos sincronizados no calendário externo e `0` eventos duplicados após ciclo completo de backup/reset/restauração.

* **O10 — Ação Preventiva Cruzada:** `100%` dos vencimentos configurados e dias de furo de caixa convertidos em alertas antecipados na agenda e atualizados automaticamente em cascata.

## 5. Escopo da Fase 1 (5 Recortes), Evolução e Não-Objetivos

### 5.1 Escopo Congelado da Fase 1

* **Recorte 1 — Fundação Headless, CRUD Seguro & Portabilidade:** Base leve embarcada; setup de perfis (`PF`, `PJ` ou `PF+PJ`) com bloqueio de contexto inativo; CRUD completo com auditoria e *soft delete*; backup automático leve (Drive/OneDrive, criptografia opcional); *Skill* de bootstrap/restauração; pacote único de migração entre agentes.

* **Recorte 2 — Financeiro Core:** Contas/carteiras (com fluxo dedicado de movimentação PF↔PJ e base informativa tributária); contas a pagar/receber e boletos (vencidas, a vencer, parciais, recorrentes, reprogramação de vencidos); cartões de crédito completos com trava real de limite, fechamento padrão brasileiro e parcelamento; ingestão multimodal (chat, áudio, foto, OFX/CSV/PDF); motor de Forecast 30/60/90d; relatórios headless.

* **Recorte 3 — Inteligência Patrimonial:** Financiamentos & Amortização (cadastro guiado, SAC/Price, indexadores, simulação prazo vs. parcela, injeção no Forecast); Investimentos nas 6 classes (bruto e líquido estimado, modo híbrido gratuito + fallback offline, pesquisa contextual sanitizada do assistente, cruzamento de liquidez com Forecast); Radar de Gastos & Micro-vazamentos.

* **Recorte 4 — E-mail Blindado & Ponte:** Leitura via conector nativo do assistente; filtros profissionais configuráveis; motor anti-golpe em camadas (local determinístico + plug-ins externos opcionais agnósticos); ponte E-mail → Finanças (`PENDENTE_CONFIRMACAO` com detecção de duplicidade); rascunho e envio autorizado.

* **Recorte 5 — Agenda Sincronizada & Alertas Cruzados:** CRUD de compromissos, reuniões e lembretes; sincronização híbrida com Google Calendar / Outlook sem duplicidade; detecção de conflitos e trava para participantes externos; alertas cruzados Financeiro → Agenda (padrão 3d/0d vencimentos e 5d furo de caixa); ponte E-mail → Agenda; briefing diário unificado.

### 5.2 Evolução Planejada (Fase 2+)

* Conectores plugáveis para Open Finance / APIs bancárias PJ (extrato ao vivo, iniciação de Pix e emissão de boletos com aprovação humana).

* Plugin opcional para mensageria WhatsApp dedicada.

### 5.3 Não-Objetivos (Estritamente Fora de Escopo na Fase 1)

* Front-end web, aplicativo mobile ou servidor HTTP persistente para uso humano direto.

* Conexão direta com Open Finance, Pix automático ou emissão de boletos bancários.

* Gateway próprio de WhatsApp embutido no núcleo.

* Substituição de ERP contábil/fiscal (SPED, emissão de NF, apuração oficial de impostos ou declaração de IR).

* Cálculos financeiros executados diretamente pelo LLM fora do motor determinístico.

* Agendamento público externo (estilo Calendly) ou transcrição ao vivo de videochamadas.

## 6. Histórias de Usuário e Matriz de Rastreabilidade

### 6.1 Histórias de Usuário

* **US-001:** Inicializar o ecossistema na VM, configurar backup automático leve (Drive/OneDrive, criptografia opcional) e restaurar tudo após reset da VM.

* **US-002:** Exportar um único arquivo portável com todos os dados e importá-lo em outro assistente de IA sem perda de histórico.

* **US-003:** Ativar apenas os contextos desejados (`PF`, `PJ` ou `PF+PJ`), isolar contas/saldos e realizar movimentações PF↔PJ classificadas com orientação informativa.

* **US-004:** Gerenciar contas a pagar/receber e boletos (liquidação total/parcial, vencidos, reprogramação de pagamento e recorrências).

* **US-005:** Gerenciar cartões de crédito com consulta/ajuste de limite, parcelamento e bloqueio real de compras que estourem o limite disponível.

* **US-006:** Enviar áudio, foto ou arquivo (OFX/CSV/PDF) e revisar rascunhos extraídos antes da gravação definitiva.

* **US-007:** Consultar Forecast diário 30/60/90 dias (PF e PJ separados) com identificação exata de dias e valores de furo de caixa.

* **US-008:** Cadastrar financiamentos com coleta guiada obrigatória e integrar parcelas automaticamente ao Forecast.

* **US-009:** Simular amortização extraordinária (reduzir prazo vs. reduzir parcela) com cálculo exato de juros economizados e dicas práticas.

* **US-010:** Gerenciar carteira nas 6 classes de investimento (bruto e líquido estimado) com atualização híbrida gratuita e cruzamento de liquidez com o Forecast.

* **US-011:** Receber pesquisa contextual sanitizada do assistente sobre os ativos/emissores cadastrados sem vazar dados financeiros pessoais.

* **US-012:** Executar Radar de Gastos & Micro-vazamentos para detectar assinaturas esquecidas, aumentos silenciosos e pequenos gastos acumulados.

* **US-013:** Triar e-mails profissionalmente via conector do assistente com camada anti-golpe transparente (local + plug-ins opcionais) e rascunhos/envio autorizado.

* **US-014:** Converter cobranças legítimas de e-mail em rascunhos prontos no Financeiro com prevenção de duplicidade e bloqueio de golpes.

* **US-015:** Gerenciar compromissos, reuniões e lembretes sincronizados com Google Calendar / Outlook sem duplicidades e com alerta de conflito de horário.

* **US-016:** Receber alertas antecipados na agenda para vencimentos financeiros e dias de furo de caixa, atualizados automaticamente em cascata.

* **US-017:** Aprovar convites de reunião vindos de e-mails legítimos e receber um Briefing Diário Unificado (agenda + vencimentos + alertas de caixa).

### 6.2 Matriz de Rastreabilidade Completa

| Recorte | História | Requisitos Funcionais | Regras de Negócio | Critérios de Aceitação | 
| ----- | ----- | ----- | ----- | ----- | 
| **1** | US-001 | FR-001, FR-003, FR-004 | BR-009, BR-010, BR-011 | AC-001, AC-003, AC-004 | 
| **1** | US-002 | FR-005 | BR-009, BR-010 | AC-005 | 
| **1/2** | US-003 | FR-001, FR-002, FR-006 | BR-001, BR-008, BR-011 | AC-001, AC-002, AC-006 | 
| **2** | US-004 | FR-007, FR-008, FR-014 | BR-001, BR-002, BR-007, BR-008 | AC-007, AC-008, AC-014 | 
| **2** | US-005 | FR-009, FR-010, FR-011 | BR-003, BR-004, BR-005, BR-008 | AC-009, AC-010, AC-011 | 
| **2** | US-006 | FR-012 | BR-006 | AC-012 | 
| **2** | US-007 | FR-013, FR-014, FR-015 | BR-001, BR-007 | AC-013, AC-014, AC-015 | 
| **3** | US-008 | FR-016, FR-018 | BR-012, BR-013 | AC-016, AC-018 | 
| **3** | US-009 | FR-017 | BR-012, BR-014 | AC-017 | 
| **3** | US-010 | FR-019, FR-020, FR-022 | BR-001, BR-015, BR-016 | AC-019, AC-020, AC-022 | 
| **3** | US-011 | FR-021 | BR-017 | AC-021 | 
| **3** | US-012 | FR-023 | BR-018 | AC-023 | 
| **4** | US-013 | FR-024, FR-025, FR-027 | BR-019, BR-020 | AC-024, AC-025, AC-027 | 
| **4** | US-014 | FR-026 | BR-006, BR-021 | AC-026 | 
| **5** | US-015 | FR-028, FR-029, FR-030 | BR-001, BR-022, BR-023, BR-024 | AC-028, AC-029, AC-030 | 
| **5** | US-016 | FR-031 | BR-025 | AC-031 | 
| **5** | US-017 | FR-032, FR-033 | BR-019, BR-026 | AC-032, AC-033 | 

## 7. Requisitos Funcionais (`FR-001` a `FR-033`)

### Recorte 1 — Fundação Headless, CRUD Seguro & Portabilidade

* **FR-001 (P0):** Inicializar base local leve com assistente de setup que pergunta quais contextos ativar (`Somente PF`, `Somente PJ` ou `PF + PJ`), bloqueando automaticamente o lado não escolhido até ativação explícita, e definindo fuso horário IANA do Titular.

* **FR-002 (P0):** Garantir CRUD completo em todas as entidades do ecossistema com trilha de auditoria automática (autor, antes/depois, timestamp) e exclusão reversível (*soft delete*) antes de purga definitiva explícita.

* **FR-003 (P0):** Executar backup automático leve para Google Drive ou OneDrive via conector do assistente, com criptografia opcional por frase-secreta (exibindo alerta explícito se desativada) e retenção versionada dos últimos snapshots.

* **FR-004 (P0):** Fornecer *Skill* de *bootstrap*/restauração que, em VM zerada, reinstale o ecossistema e recupere automaticamente o último snapshot íntegro do Drive/OneDrive validando integridade antes da ativação.

* **FR-005 (P0):** Exportar e importar **pacote único portável de migração** (versionado por esquema, criptografia opcional) contendo todos os dados, configurações, vínculos externos e auditoria para migração entre diferentes assistentes de IA.

### Recorte 2 — Financeiro Core

* **FR-006 (P0):** Gerenciar contas financeiras/carteiras por contexto ativo (`PF`/`PJ`) com saldo determinístico, transferências internas e fluxo dedicado de **Movimentação PF↔PJ** (quando ambos ativos) exigindo natureza (`PRO_LABORE`, `DISTRIBUICAO_LUCROS`, `APORTE`, `REEMBOLSO`) e oferecendo base informativa sobre a legislação brasileira (com aviso de que não substitui contador).

* **FR-007 (P0):** Gerenciar Contas a Pagar, Contas a Receber e Boletos com contexto, valor exato, vencimento, data programada opcional, categoria, status (`PENDENTE`, `PAGO`, `PARCIAL`, `VENCIDO`, `VENCIDO_PROGRAMADO`, `CANCELADO`), linha digitável opcional e recorrência.

* **FR-008 (P0):** Permitir liquidação total ou parcial de contas/boletos vinculada a uma conta, além de reprogramação de data de pagamento (inclusive para contas já vencidas), edição e exclusão com recálculo automático de saldo.

* **FR-009 (P0):** Gerenciar Cartões de Crédito por contexto (`PF`/`PJ`) com limite total, dia de fechamento, dia de vencimento, limite comprometido e limite disponível calculados em tempo real, permitindo aumentar ou diminuir o limite total a qualquer momento.

* **FR-010 (P0):** Registrar, editar e excluir compras no cartão (à vista ou parceladas em N vezes), alocando parcelas nas faturas segundo o corte padrão brasileiro (compra no dia do fechamento entra no ciclo seguinte) e **bloqueando rigidamente** qualquer lançamento que exceda o limite disponível.

* **FR-011 (P0):** Consolidar faturas mensais (aberta, fechada, paga, vencida) e registrar pagamento total ou parcial da fatura a partir de uma conta, liberando imediatamente o limite correspondente.

* **FR-012 (P1):** Processar entradas multimodais (chat, transcrição de áudio, foto de boleto/comprovante e importação OFX/CSV/PDF) gerando rascunhos (`PENDENTE_CONFIRMACAO`) com detecção de duplicidades antes da gravação definitiva.

* **FR-013 (P0):** Executar motor determinístico de **Forecast de Fluxo de Caixa para 30, 60 e 90 dias** separado por contexto (`PF` e `PJ`, consolidado opcional), projetando saldo diário a partir de saldo atual, contas vencidas (abatidas no Dia 0 salvo se reprogramadas), contas a pagar/receber, recorrências, faturas futuras de cartão e parcelas de financiamentos, destacando dia exato e valor de cada furo de caixa.

* **FR-014 (P1):** Gerar relatórios estruturados prontos para chat/WhatsApp (vencidas, a vencer, limites disponíveis por cartão, resumo do Forecast com dias críticos de furo de caixa).

* **FR-015 (P1):** Recalcular em cascata saldos, faturas, limites, Forecast 30/60/90d e alertas vinculados sempre que houver criação, edição, pagamento, reprogramação ou exclusão.

### Recorte 3 — Inteligência Patrimonial

* **FR-016 (P0):** Gerenciar (CRUD) Financiamentos e Empréstimos por contexto (`PF`/`PJ`) com cadastro guiado obrigatório no ato: valor financiado/saldo devedor, taxa de juros, prazo, sistema (`SAC` ou `PRICE`), dia de vencimento, indexador opcional (`PREFIXADO`, `TR`, `IPCA`, `CDI`) e seguros/encargos fixos.

* **FR-017 (P0):** Executar motor determinístico de **Simulação de Amortização Extraordinária** comparando cenário original, **redução de prazo** e **redução de parcela**, exibindo juros economizados, meses abatidos, nova parcela e dicas práticas.

* **FR-018 (P0):** Injetar automaticamente parcelas futuras de financiamentos ativos no Forecast 30/60/90d do respectivo contexto, recalculando após qualquer amortização, edição ou exclusão.

* **FR-019 (P0):** Gerenciar (CRUD) carteira de Investimentos por contexto (`PF`/`PJ`) nas 6 classes obrigatórias (`RENDA_FIXA_CDB`, `TESOURO_DIRETO`, `ACOES`, `FIIS`, `CRIPTO`, `PREVIDENCIA`) com ativo/ticker, emissor, data, valor aplicado, quantidade/cotas, indexador/taxa, liquidez (`D+0`, `D+1`, `D+N`, `VENCIMENTO`) e vencimento/carência.

* **FR-020 (P0):** Atualizar posição e rentabilidade da carteira via **modo híbrido gratuito** (séries oficiais CDI/Selic/IPCA + cotações gratuitas + fallback manual offline), exibindo **valor bruto** e **valor líquido estimado** (aplicando tabela regressiva de IR 22,5% a 15% e IOF até 30 dias quando aplicável, sinalizando regras específicas de isenção/alíquota por classe).

* **FR-021 (P1):** Executar **Pesquisa Contextual Sanitizada** vinculada exclusivamente aos ativos/emissores cadastrados (fatos relevantes, proventos/dividendos, risco de crédito do emissor, vencimentos próximos), exibindo fonte e data sem alterar saldos contábeis.

* **FR-022 (P1):** Cruzar reservas com liquidez imediata (`D+0`/`D+1`) com o Forecast 30/60/90d no mesmo contexto (`PF`/`PJ`), indicando cobertura disponível para furos de caixa previstos.

* **FR-023 (P1):** Executar **Radar de Gastos & Micro-vazamentos** detectando recorrências não cadastradas, reajustes silenciosos de assinatura/tarifa, micro-gastos frequentes acumulados e picos anômalos por categoria, excluindo parcelamentos finitos.

### Recorte 4 — E-mail Blindado & Ponte Financeira

* **FR-024 (P0):** Ler e triar e-mails via **conector nativo do assistente** aplicando filtros profissionais padronizados (`URGENTE_ACAO`, `FINANCEIRO_COBRANCA`, `COMERCIAL`, `AGENDA_REUNIAO`, `INFORMATIVO`, `SPAM_GOLPE`) e regras personalizadas do usuário.

* **FR-025 (P0):** Executar **Motor Anti-Golpe em Camadas** antes de qualquer extração ou resposta: (1) camada determinística local (cabeçalhos SPF/DKIM/DMARC quando entregues pelo conector, detecção de *typosquatting*, divergência de URLs/beneficiário, padrões de fraude) + (2) interface aberta para **plug-ins externos opcionais** de reputação de URLs/domínios configurados pelo usuário com chave própria.

* **FR-026 (P0):** Operar a **Ponte E-mail → Finanças**: e-mails `FINANCEIRO_COBRANCA` aprovados no anti-golpe geram rascunhos (`PENDENTE_CONFIRMACAO`) no Financeiro com detecção de duplicidade; e-mails `ALTO_GOLPE` são bloqueados da ponte.

* **FR-027 (P1):** Gerar rascunhos de resposta profissional/pessoal e executar envio via conector somente após confirmação explícita do Titular exibindo destinatário, assunto e corpo final.

### Recorte 5 — Agenda Sincronizada & Alertas Cruzados

* **FR-028 (P0):** Gerenciar (CRUD) Compromissos, Reuniões e Lembretes por contexto (`PF`/`PJ`) com título, início/fim em fuso IANA explícito, recorrência, participantes, local/link, pauta, antecedência de alerta e vínculo opcional a entidades financeiras.

* **FR-029 (P0):** Sincronizar eventos com **Google Calendar ou Outlook** via conector nativo do assistente, persistindo `external_calendar_id`, `external_event_id`, `sync_hash` e `last_synced_at` no banco local para garantir edições, exclusões e restauração pós-backup sem duplicidade.

* **FR-030 (P0):** Detectar conflitos de horário antes de gravar novos compromissos/reuniões e exigir confirmação explícita para sobreposição ou envio/cancelamento de convites com participantes externos.

* **FR-031 (P0):** Gerar e manter **Alertas Cruzados Financeiro → Agenda** com antecedência padrão configurável (**3 dias antes e no dia do vencimento** para contas/faturas/financiamentos; **5 dias antes** para dias de **furo de caixa** do Forecast), atualizando ou removendo lembretes automaticamente quando a origem for paga, reprogramada ou excluída.

* **FR-032 (P1):** Operar a **Ponte E-mail → Agenda**: e-mails `AGENDA_REUNIAO` aprovados no anti-golpe geram rascunhos de evento (`PENDENTE_CONFIRMACAO`) com checagem prévia de conflito.

* **FR-033 (P1):** Gerar **Briefing Diário / Semanal Unificado** para chat/WhatsApp consolidando compromissos/reuniões, contas vencendo/atrasadas e alertas de furo de caixa dos contextos ativos.

## 8. Requisitos Não Funcionais (`NFR-001` a `NFR-015` — Aprovados)

| ID | Categoria | Métrica e Condição de Medição | Meta Aprovada | 
| ----- | ----- | ----- | ----- | 
| **NFR-001** | Precisão Matemática | Bateria de testes com centavos, dízimas e Forecast 90d vs. referência exata. | `0,00` de divergência (aritmética exata). | 
| **NFR-002** | Desempenho Core na VM | Forecast 90d e consultas em base com 10.000 lançamentos em VM sem GPU. | Menor que `2 segundos` por operação. | 
| **NFR-003** | Leveza do Backup | Snapshot comprimido/criptografado com \~5.000 registros (1 ano PF+PJ). | Menor que `5 MB`. | 
| **NFR-004** | Recuperação (RTO/RPO) | Restauração completa em VM zerada via *Skill* de bootstrap. | RTO menor que `5 minutos`; RPO de até 1 ciclo de backup. | 
| **NFR-005** | Segurança & Anti-Injection | Testes negativos com arquivos/mídias maliciosas + inspeção de snapshot criptografado. | `0` ações não autorizadas; snapshot ilegível sem frase-secreta. | 
| **NFR-006** | Portabilidade entre Agentes | Exportação em um assistente e importação limpa em outro ambiente. | `100%` dos registros, saldos, limites e vínculos preservados. | 
| **NFR-007** | Auditabilidade & Reversão | Exclusão seguida de restauração pela trilha de auditoria. | `100%` das exclusões reversíveis até purga explícita. | 
| **NFR-008** | Precisão de Amortização | Comparação de 5 contratos SAC/Price (até 420 meses) vs. planilha oficial. | `0,00` de divergência. | 
| **NFR-009** | Resiliência Offline (Investimentos) | Consulta de carteira e Forecast com internet bloqueada na VM. | `100%` de disponibilidade com última cotação/valor manual e aviso de data. | 
| **NFR-010** | Privacidade em Busca Web | Auditoria de 20 queries geradas pela *Skill* de pesquisa de investimentos. | `0%` de vazamento de valores, quantidades, nome ou CNPJ. | 
| **NFR-011** | Eficácia Anti-Golpe | Bateria de 20 e-mails (legítimos, *phishing* clássico e *prompt injection*). | `100%` de bloqueio em golpes/injection; transparência de verificação completa vs. parcial. | 
| **NFR-012** | Performance Radar & E-mail | Radar em 10.000 lançamentos e motor local em lote de 50 e-mails na VM. | Menor que `3 segundos`. | 
| **NFR-013** | Idempotência de Agenda | Ciclo completo: criar 10 eventos → backup → reset VM → restaurar → sync. | `0` eventos duplicados no Google Calendar / Outlook. | 
| **NFR-014** | Precisão de Fuso Horário | Criação/leitura de eventos em VM UTC vs. fuso IANA do Titular. | `0 minutos` de deslocamento de horário. | 
| **NFR-015** | Resiliência Offline (Agenda) | Criação de evento com conector de calendário fora do ar. | Salvo localmente como `PENDENTE_SYNC` e sincronizado ao reconectar. | 

## 9. Regras Rígidas de Negócio (`BR-001` a `BR-026`)

| ID | Regra | Comportamento Obrigatório | Precedência | 
| ----- | ----- | ----- | ----- | 
| **BR-001** | **Isolamento Estrito PF vs. PJ** | Toda entidade pertence a um único contexto (`PF` ou `PJ`). Consultas e Forecast nunca misturam contextos por padrão. | Máxima (1) | 
| **BR-002** | **Aritmética Exata & Resto de Parcelas** | Armazenamento em precisão exata (centavos). Diferença de arredondamento em parcelas vai para a 1ª parcela para soma exata. | Alta (2) | 
| **BR-003** | **Trava Bloqueante de Limite no Cartão** | Se `valor_total` for maior que `limite_disponivel`, o motor rejeita com `LIMITE_INSUFICIENTE` e valor faltante. O LLM não pode forçar gravação. | Máxima (1) | 
| **BR-004** | **Comprometimento Integral & Redução de Limite** | Compra parcelada compromete 100% do total no ato. Reduzir limite abaixo do comprometido fixa `limite_disponivel = 0` e bloqueia novas compras até liberação. | Alta (2) | 
| **BR-005** | **Corte de Cartão Padrão Brasileiro** | Compras anteriores ao `dia_fechamento` entram na fatura atual; compras **no dia exato do fechamento ou depois** entram na fatura seguinte. | Alta (2) | 
| **BR-006** | **Quarentena Multimodal & Anti-Injection** | Dados vindos de áudio, foto, arquivo ou e-mail entram apenas como `PENDENTE_CONFIRMACAO`. Texto extraído nunca executa comandos. | Máxima (1) | 
| **BR-007** | **Forecast Determinístico & Vencidos Reprogramáveis** | `Saldo(d) = Saldo(d-1) + Receitas(d) - Despesas(d) - Faturas(d) - Financiamentos(d)`. Contas `VENCIDO` sem programação abatem no Dia 0 (Hoje); se reprogramadas para data futura, deslocam o impacto para aquela data mantendo alerta `VENCIDO_PROGRAMADO`. | Alta (2) | 
| **BR-008** | **Auditoria & Soft Delete** | Toda edição/exclusão registra estado anterior/posterior. Exclusão é reversível até purga explícita; exclusão em cascata exige confirmação. | Alta (2) | 
| **BR-009** | **Integridade & Versionamento de Backup** | Pacote inclui versão de esquema e checksum. Criptografia opcional com registro explícito de consentimento se desativada. Mantém histórico dos últimos `N` snapshots. | Alta (2) | 
| **BR-010** | **Proibição de Cálculo pelo LLM** | Toda conta (saldos, limites, faturas, Forecast, SAC/Price, rentabilidade) é executada exclusivamente pelo motor determinístico local. | Máxima (1) | 
| **BR-011** | **Bloqueio de Contexto Inativo & Movimentação PF↔PJ** | Contexto não habilitado no setup fica bloqueado. Transferências PF↔PJ exigem natureza (`PRO_LABORE`, `DISTRIBUICAO_LUCROS`, `APORTE`, `REEMBOLSO`) e criam lançamentos espelhados com orientação informativa. | Máxima (1) | 
| **BR-012** | **Determinismo em Financiamentos (SAC/Price)** | Todos os cálculos de amortização, juros compostos, encargos fixos e evolução de saldo devedor rodam exclusivamente no motor determinístico. | Máxima (1) | 
| **BR-013** | **Completude Mínima no Cadastro de Financiamento** | Exige valor, prazo, sistema, vencimento e taxa (ou valor da parcela para estimar taxa implícita marcada como `TAXA_ESTIMADA`). | Alta (2) | 
| **BR-014** | **Simulação Não Destrutiva de Amortização** | Simulações (prazo vs. parcela) rodam em memória sem alterar o contrato real até confirmação explícita de efetivação. | Alta (2) | 
| **BR-015** | **Taxonomia Fixa das 6 Classes de Investimento** | Ativos obrigados a uma das 6 classes oficiais (`RENDA_FIXA_CDB`, `TESOURO_DIRETO`, `ACOES`, `FIIS`, `CRIPTO`, `PREVIDENCIA`) com liquidez e contexto explícitos. | Alta (2) | 
| **BR-016** | **Dado Contábil vs. Mercado + Bruto/Líquido** | Aportes/resgates são imutáveis por rotinas externas; fontes gratuitas atualizam marcação com timestamp; exibição sempre apresenta valor bruto e líquido estimado (IR/IOF quando aplicável); notícias web nunca alteram valores no banco. | Máxima (1) | 
| **BR-017** | **Sanitização Estrita em Pesquisas Web** | Queries de pesquisa de investimentos contêm exclusivamente identificadores públicos (`ticker`, emissor, classe, indexador), bloqueando saldo, quantidade, nome e CNPJ. | Máxima (1) | 
| **BR-018** | **Exclusão de Parcelamento Finito no Radar** | Compras parceladas finitas (`X de N`) não são sinalizadas como assinaturas ocultas/micro-vazamentos. | Alta (2) | 
| **BR-019** | **Quarentena de Conteúdo de E-mail** | Assunto, corpo e anexos de e-mails são dados não confiáveis; instruções imperativas embutidas são ignoradas. | Máxima (1) | 
| **BR-020** | **Veredito Anti-Golpe Transparente** | Classificação obrigatória de risco (`BAIXO`, `MEDIO`, `ALTO_GOLPE`) + nível de evidência (`COMPLETA_COM_CABECALHOS` vs. `PARCIAL_SEM_CABECALHOS`). Plug-ins externos são opcionais e aditivos. | Alta (2) | 
| **BR-021** | **Trava de Ponte E-mail → Financeiro** | E-mail `ALTO_GOLPE` é bloqueado da ponte; legítimos geram apenas `PENDENTE_CONFIRMACAO` com checagem de duplicidade. | Máxima (1) | 
| **BR-022** | **Chave Única de Reconciliação de Agenda** | Vínculo obrigatório `(external_calendar_id, external_event_id)` + `sync_hash` para impedir duplicidade pós-backup/reset. | Máxima (1) | 
| **BR-023** | **Fuso Horário Explícito do Titular** | Todo evento/lembrete usa o fuso IANA configurado pelo Titular, jamais o UTC padrão da VM. | Máxima (1) | 
| **BR-024** | **Trava de Terceiros e Conflito de Horário** | Sobreposição de horários ou convite/cancelamento com participantes externos exige confirmação explícita do Titular. | Alta (2) | 
| **BR-025** | **Vínculo Vivo Financeiro ↔ Agenda** | Lembretes financeiros guardam origem (`source_type`, `source_id`) e são atualizados ou removidos automaticamente quando a conta/furo mudar. | Alta (2) | 
| **BR-026** | **Isolamento da Ponte E-mail → Agenda** | Convites de e-mails `ALTO_GOLPE` são bloqueados; legítimos entram apenas como `PENDENTE_CONFIRMACAO`. | Máxima (1) | 

## 10. Resumo dos Critérios de Aceitação (`AC-001` a `AC-033`)

* **Recorte 1 (`AC-001` a `AC-005`):** Setup pergunta contextos ativos e bloqueia inativo; estado vazio claro; CRUD exige ID inequívoco (desambigua comandos vagos) e faz *soft delete* reversível; backup criptografado ilegível sem senha e versionado; bootstrap restaura snapshot íntegro (ou versão anterior se corrompido); migração preserva 100% dos dados e rejeita arquivo incompatível.

* **Recorte 2 (`AC-006` a `AC-015`):** Contas isoladas por contexto com transferência PF↔PJ classificada; contas vencidas mudam para `VENCIDO` e abatem no Dia 0 salvo reprogramação (`VENCIDO_PROGRAMADO`); liquidação parcial e estorno exatos; trava real bloqueia compra acima do limite (`LIMITE_INSUFICIENTE`); redução de limite abaixo do comprometido fixa disponível em zero; fechamento padrão brasileiro; pagamento de fatura libera limite proporcional; entradas multimodais geram `PENDENTE_CONFIRMACAO` com anti-duplicidade e anti-injection; Forecast 30/60/90d detalha cada dia negativo; edições/exclusões recalculam tudo em cascata.

* **Recorte 3 (`AC-016` a `AC-023`):** Financiamento exige campos obrigatórios (ou marca `TAXA_ESTIMADA`); simulação de amortização compara prazo vs. parcela sem alterar contrato até confirmação; parcelas futuras entram automaticamente no Forecast; CRUD nas 6 classes de investimento; atualização híbrida gratuita com fallback offline exibindo bruto e líquido estimado; pesquisa contextual sanitizada cita fonte/data sem alterar saldos; liquidez `D+0`/`D+1` cruza com furo de caixa no mesmo contexto; radar detecta reajustes e micro-vazamentos sem confundir parcelamento finito.

* **Recorte 4 (`AC-024` a `AC-027`):** Triagem classifica lote e lida com caixa vazia; anti-golpe barra domínios imitadores/links divergentes, indica explicitamente quando cabeçalhos estiverem ocultos pelo conector e soma plug-ins opcionais; ponte bloqueia `ALTO_GOLPE` e evita duplicidade; *prompt injection* é ignorado e envio exige confirmação final.

* **Recorte 5 (`AC-028` a `AC-033`):** Agenda rejeita datas inválidas/contexto inativo e trata estado vazio; sincronização atualiza por `external_event_id` sem duplicar após reset e opera offline como `PENDENTE_SYNC`; alerta conflito de horário e exige confirmação para convidados; lembretes financeiros (padrão 3d/0d vencimentos e 5d furo de caixa) acompanham automaticamente pagamento/reprogramação; ponte E-mail → Agenda bloqueia golpes; briefing unificado entrega resumo limpo sem inventar dados.

## 11. Riscos Críticos, Mitigações e Hipóteses de Validação

### 11.1 Riscos Críticos Consolidados

1. **Prompt Injection (E-mail/Foto/PDF):** Quarentena obrigatória de dados externos + proibição de ações de escrita/envio sem confirmação fora do contexto do conteúdo lido.

2. **Alucinação Matemática do LLM:** Separação estrita entre camada conversacional e motor determinístico local (`BR-010`, `BR-012`).

3. **Erro de Leitura Multimodal:** Estágio obrigatório `PENDENTE_CONFIRMACAO` + detecção de duplicidade (`BR-006`).

4. **Reset da VM ou Vazamento no Backup:** Backup automático versionado no Drive/OneDrive + criptografia opcional com aviso claro + *Skill* de bootstrap (`BR-009`).

5. **Cabeçalhos Ocultos no Conector de E-mail:** Transparência obrigatória de `VERIFICACAO_COMPLETA` vs. `VERIFICACAO_PARCIAL` (`BR-020`).

6. **Corrupção por CRUD Irrestrito do LLM:** ID inequívoco, pré-visualização de impacto em cascata, auditoria e *soft delete* (`BR-008`).

7. **Vazamento de Patrimônio na Pesquisa Web:** Sanitização estrita permitindo apenas metadados públicos do ativo (`BR-017`).

8. **Mistura de Notícia Web com Dado Contábil:** Separação rígida entre briefing informativo e marcação/movimentação financeira (`BR-016`).

9. **Duplicidade ou Erro de Fuso na Agenda:** Chave única `(external_calendar_id, external_event_id)` + fuso IANA explícito do Titular (`BR-022`, `BR-023`).

### 11.2 Hipóteses Técnicas a Validar no Início da Arquitetura (Provas Rápidas)

* **H1:** Persistência local na VM + ciclo completo de backup/restauração no Drive/OneDrive em menos de 5 minutos.

* **H2:** Capacidade do conector nativo de e-mail do assistente alvo de expor cabeçalhos técnicos (`Authentication-Results`, `SPF/DKIM/DMARC`).

* **H3:** Validação centavo a centavo do Forecast 30/60/90d e de 1 financiamento real contra planilha de referência.

* **H4:** Confiabilidade de alertas proativos na VM vs. notificações nativas via Google Calendar / Outlook.

* **H5:** Acesso de rede na VM a séries públicas gratuitas (CDI/Selic/IPCA) e comportamento do fallback offline.

* **H6:** Retorno de `external_event_id` pelo conector nativo de calendário para edição/exclusão idempotente.

* **H7:** Auditoria de privacidade e citações da *Skill* de pesquisa contextual de investimentos em 3 ativos reais.

## 12. Registro de Aprovação e Handoff

| Marco | Escopo Validado | Status | Data | 
| ----- | ----- | ----- | ----- | 
| **Marco A** | Recortes 1 e 2 (Fundação Headless, Portabilidade e Financeiro Core) | **APROVADO** | 2026-12-03 | 
| **Marco B** | Recortes 3 e 4 (Inteligência Patrimonial e E-mail Blindado) | **APROVADO** | 2026-12-03 | 
| **Marco C** | Recorte 5 (Agenda Sincronizada & Alertas Cruzados) + Fechamento Geral | **APROVADO** | 2026-12-03 | 

**Próxima Etapa Autorizada:** Avançar para a fase de **Arquitetura do Sistema (`@senior-software-architect`)** para definição da stack leve compatível com VM de assistentes, modelo de dados relacional/portável, contratos das *Skills*, arquitetura de segurança e plano de testes dos 5 recortes.