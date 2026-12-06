# Pacote Técnico Consolidado — Ecossistema Pessoal AI-Native (Headless)

| Metadado | Valor |
| ----- | ----- |
| **Versão** | `v1.1` (Emendas de Auditoria `AUD-001` a `AUD-011` incorporadas) |
| **Status** | **CONGELADO (Fonte Única de Verdade Técnica)** |
| **Data de Congelamento** | 2026-12-03 |
| **Documento de Origem** | `PRD_v1.0_CONGELADO.md` (Marcos A, B e C) |
| **Escopo Coberto** | Arquitetura, Stack, Banco Relacional, Contratos CLI/JSON, ADRs, Segurança, Testes (`TC-001`–`TC-020`), Operação e Riscos (Recortes 1 a 5) |
| **Estado de Implementação** | **PLANEJADO** (nenhum código implementado ou teste executado até esta data) |

# PARTE 1 — `ARCHITECTURE.md` (Arquitetura do Sistema)

## 1.1 Limites do Sistema, Atores Externos e Requisitos de Qualidade

* **Limite do Sistema (Núcleo Local na VM):** Compreende o motor determinístico CLI/JSON, o banco embarcado, as *Skills* padronizadas (instruções operacionais para o LLM), o gerador de relatórios estruturados e o empacotador de backup/migração. **Não** inclui front-end web, servidor HTTP 24/7 ou armazenamentos externos proprietários.
* **Atores e Sistemas Externos:**
  1. **Usuário Titular (PF/PJ):** Interage exclusivamente em linguagem natural (chat/WhatsApp) com o Assistente.
  2. **Assistente de IA (Dots, Muse, agente local):** Executa as *Skills*, faz leitura multimodal (áudio/foto), chama o motor local via CLI/JSON e opera os conectores nativos da plataforma.
  3. **Conectores Nativos do Assistente:** Google Drive / OneDrive (armazenamento de backup), E-mail (leitura/rascunho/envio) e Google Calendar / Outlook (sincronização de eventos).
  4. **Fontes Públicas / Plug-ins Opcionais (HTTPS):** Séries públicas oficiais (CDI/Selic/IPCA), cotações gratuitas e APIs opcionais de reputação de URLs (quando habilitadas pelo usuário).
* **Requisitos de Qualidade Orientadores:**
  * Precisão monetária absoluta (`NFR-001`, `NFR-008`): zero ponto flutuante.
  * Latência local menor que 2s no Forecast e menor que 3s no Radar/Triagem (`NFR-002`, `NFR-012`).
  * Snapshot comprimido menor que 5 MB e recuperação (RTO) menor que 5 minutos (`NFR-003`, `NFR-004`).
  * Proteção estrutural contra *prompt injection* e vazamento em buscas web (`NFR-005`, `NFR-010`, `NFR-011`).
  * Idempotência de sincronização de agenda e portabilidade entre agentes (`NFR-006`, `NFR-013`).

## 1.2 Estilo Arquitetural: Monólito Modular *Headless* (CLI + JSON)

* **Escolha:** **Monólito Modular *Headless*** acionado por comandos curtos (*one-shot process*) com entrada e saída em JSON estrito.
* **Justificativa:** VMs pessoais de assistentes podem hibernar ou encerrar processos em background sem aviso. Um motor *one-shot* sem daemon não consome RAM ociosa, não depende de portas abertas, inicia em milissegundos e funciona identicamente no Dots, no Muse ou em um notebook local.

## 1.3 Diagrama de Contexto e Componentes

```mermaid
flowchart TB
    User["Usuário Titular (Chat / WhatsApp)"] --> Agent["Assistente de IA (LLM + Leitura Multimodal)"]

    subgraph VM["VM Pessoal do Assistente"]
        Skills["Camada de Skills (Markdown + Regras de Orquestração)"]
        CLI["Interface de Comando Headless (CLI / JSON Contract)"]

        subgraph Core["Monólito Modular Determinístico"]
            M1["Core & Audit (Contextos PF/PJ, Soft Delete, Tokens, Config)"]
            M2["Financeiro Core (Contas, Cartões, Trava de Limite, Forecast)"]
            M3["Patrimônio (Financiamentos SAC/Price, Investimentos, Radar)"]
            M4["E-mail Guard (Anti-Golpe Local + Plug-ins + Staging)"]
            M5["Agenda Sync (Reconciliação, Conflitos, Alertas Cruzados)"]
            M6["Portabilidade (Backup, Criptografia Opcional, Bootstrap)"]
        end

        DB[("Banco Embarcado Local (SQLite WAL)")]
    end

    Agent -->|Lê instruções| Skills
    Agent -->|Invoca comandos JSON| CLI
    CLI --> M1 & M2 & M3 & M4 & M5 & M6
    M1 & M2 & M3 & M4 & M5 & M6 --> DB

    Agent <-->|Conector Nativo| Drive["Google Drive / OneDrive (Snapshots)"]
    Agent <-->|Conector Nativo| Mail["Provedor de E-mail"]
    Agent <-->|Conector Nativo| Cal["Google Calendar / Outlook"]
    M3 -.->|HTTPS Opcional / Fallback Offline| Market["Índices Públicos (BCB) & Cotações"]
    M4 -.->|HTTPS Opcional| Rep["Plug-ins Reputação URL"]
```

## 1.4 Responsabilidades e Dependências Permitidas

| Módulo | Responsabilidade Principal | Dependências Permitidas | Fronteira Proibida |
| ----- | ----- | ----- | ----- |
| **`core`** | Contextos (`PF`/`PJ` ativo/bloqueado), validação de fuso IANA, `audit_logs`, `confirmation_tokens`, `soft_delete`, transações atômicas, erros padronizados. | Apenas camada de persistência (`storage`). | Não conhece regras de negócio específicas de módulos superiores. |
| **`finance`** | Contas, transferências PF↔PJ, contas a pagar/receber, boletos, cartões (trava de limite e corte), faturas e **Forecast 30/60/90d**. | `core`, `storage`. | Não lê e-mails diretamente nem chama APIs externas. |
| **`wealth`** | Financiamentos (SAC/Price/amortização), Investimentos (6 classes, IR/IOF, liquidez) e Radar de Micro-vazamentos. | `core`, `finance` (leitura de lançamentos e injeção no Forecast), adaptador `market_data`. | Não envia dados pessoais/saldos para adaptadores externos (`BR-017`). |
| **`mail_guard`** | Classificação profissional (`email_rules`), motor anti-golpe determinístico, interface de plug-ins externos e criação de rascunhos em `staging_drafts`. | `core`, `storage`, adaptador `reputation_plugin`. | **Proibido** gravar diretamente nas tabelas finais de `finance` ou `agenda` (`BR-021`, `BR-026`). |
| **`agenda`** | CRUD de compromissos/reuniões, reconciliação por `external_event_id`, conflitos de horário, alertas cruzados e Briefing Unificado. | `core`, `finance` (leitura de vencimentos/furos de caixa), `storage`. | Não altera saldos nem liquida contas financeiras. |
| **`portability`** | Geração de backup/migração (`.pfo`), criptografia opcional via stdin/env, verificação de checksum e fluxo de restauração (*bootstrap*). | `core`, `storage`. | Não envia dados sem validação de manifesto e integridade; proibido ler `passphrase` de argumentos CLI. |

## 1.5 Organização Proposta de Arquivos (Estrutura-Alvo)

```text
pfo-ecosystem/
├── skills/                          # Contratos comportamentais lidos pelo Assistente
│   ├── 00_bootstrap_recovery.md     # Instalação, restore do Drive e migração
│   ├── 01_finance_core.md           # Contas, cartões, trava de limite, Forecast, PF↔PJ
│   ├── 02_wealth_radar.md           # Financiamentos, investimentos, pesquisa sanitizada, radar
│   ├── 03_mail_guard.md             # Quarentena anti-injection, triagem e ponte
│   └── 04_agenda_briefing.md        # Sync calendário, conflitos e briefing diário
├── src/pfo/
│   ├── cli.py                       # Entrypoint único (JSON stdin/stdout, exit codes)
│   ├── core/                        # Contextos, Money(cents), Clock(IANA), Audit, Tokens, Errors
│   ├── storage/                     # Conexão SQLite, repositório base, migrations/
│   ├── finance/                     # accounts, bills, cards, invoices, forecast, staging
│   ├── wealth/                      # loans, investments, taxes_br, radar, market_client
│   ├── mail_guard/                  # rules_engine, phishing_detector, plugins/
│   ├── agenda/                      # events, reconciler, alerts_bridge, briefing
│   └── portability/                 # exporter, importer, crypto_optional, manifest
├── tests/
│   ├── unit/                        # Precisão matemática (centavos, SAC/Price, IR/IOF)
│   ├── integration/                 # Fluxos ponta a ponta, trava de limite, cascata, concorrência
│   └── security/                    # Bateria de prompt injection, phishing e sanitização
└── pyproject.toml                   # Dependências mínimas e empacotamento
```

## 1.6 Fluxo Crítico Ponta a Ponta (E-mail → Quarentena → Financeiro → Agenda)

```mermaid
sequenceDiagram
    participant Mail as Conector E-mail
    participant Agent as Assistente de IA
    participant Guard as mail_guard (CLI)
    participant Fin as finance (CLI)
    participant Ag as agenda (CLI)
    participant User as Usuário Titular

    Agent->>Mail: Lê e-mails recentes (com cabeçalhos se disponíveis)
    Agent->>Guard: pfo mail analyze --json <payload_bruto>
    Guard-->>Agent: {risk: "BAIXO", evidence: "COMPLETA_COM_CABECALHOS", category: "FINANCEIRO_COBRANCA", draft_id: "drf_901"}
    Agent->>User: "Boleto legítimo de R$ 450,00 (PJ, venc. 13/12). Confirma lançamento?"
    User->>Agent: "Confirma"
    Agent->>Fin: pfo staging approve --json '{"draft_id":"drf_901"}' --confirm-token <tok> --idempotency-key usr_confirm_901
    Fin-->>Agent: {bill_id: "bil_312", forecast_alert: {day: "2026-12-13", deficit_cents: -12000}}
    Agent->>Ag: pfo agenda sync-alerts --json '{"context_id":"PJ"}'
    Ag-->>Agent: {actions: [{op: "CREATE_EXTERNAL", title: "ALERTA FURO CAIXA PJ (-R$ 120,00)", date: "2026-12-08"}]}
    Agent->>User: "Lançado no PJ. Atenção: isso gera furo de -R$ 120,00 em 13/12. Criei alerta na agenda para 08/12."
```

## 1.7 Custo Operacional e Portabilidade

* **Custo Operacional:** **R$ 0/mês** para a comunidade open source (sem VPS, sem banco gerenciado, sem APIs pagas obrigatórias).
* **Portabilidade:** Todo o estado reside em um único banco SQLite + manifesto versionado. Migrar entre Dots, Muse ou ambiente local resume-se a exportar o pacote `.pfo`, subir no novo ambiente e executar `pfo portability import`.

# PARTE 2 — `TECH_STACK.md` (Seleção Tecnológica)

*(Nota de evidência — ref. 2026-12-03: versões exatas de patch devem ser fixadas em lockfile no início da implementação após validação na VM alvo.)*

| Camada | Alternativas Comparadas | Escolha | Justificativa Proporcional |
| ----- | ----- | ----- | ----- |
| **Runtime / Linguagem** | **Python 3.11+** vs. Node.js/TypeScript vs. Go | **Python 3.11+** | Presente nativamente na quase totalidade das VMs de assistentes, ecossistema maduro para parsers (OFX/CSV/PDF), matemática `Decimal` exata e baixa barreira para contribuição open source. |
| **Banco de Dados** | **SQLite 3 (WAL mode)** vs. DuckDB vs. JSON/YAML plano | **SQLite 3 Relacional + Colunas JSON pontuais (stdlib `sqlite3`)** | Zero dependências externas, ACID transacional completo, constraints nativas (`CHECK`, `FOREIGN KEY`), consultas em milissegundos para 10k+ registros e arquivo único portátil. |
| **Protocolo com o Agente** | **CLI com I/O JSON estrito** vs. Servidor MCP persistente vs. REST HTTP local | **CLI JSON (Núcleo) + Wrapper MCP Opcional** | CLI *one-shot* funciona em qualquer VM com shell sem manter servidor vivo. Adaptador MCP fino pode ser acoplado futuramente sem reescrever o motor. |
| **Validação de Contratos** | **Pydantic v2** vs. `dataclasses` puro | **Pydantic v2** | Validação rigorosa de tipos, datas IANA e geração automática de JSON Schema para orientar o assistente sem ambiguidade. |
| **Criptografia Opcional** | **AES-256-GCM + Argon2id (`cryptography` / `argon2-cffi`)** vs. ZIP com senha | **AES-256-GCM + Argon2id** | Criptografia autenticada padrão de indústria (detecta adulteração do arquivo no Drive). |
| **Parsers de Entrada** | **CSV/OFX (`stdlib`/`ofxparse`) + `pypdf`** vs. OCR local pesado | **Parsers leves + Visão/Áudio do próprio Assistente** | Evita bibliotecas pesadas (Tesseract/Whisper) na VM: o próprio assistente transcreve áudio e lê fotos, enviando JSON estruturado ao motor para quarentena (`staging_drafts`). |
| **HTTP / Dados Públicos** | **`urllib` / `httpx`** vs. SDKs proprietários | **`httpx` (com timeout estrito)** | Cliente leve com controle fino de timeouts e retentativas para séries públicas do BCB (CDI/Selic/IPCA) e cotações gratuitas. |

# PARTE 3 — `DATABASE.md` (Modelagem Relacional e Ciclo de Vida)

## 3.1 Convenções Globais do Esquema

* **Valores Monetários:** Sempre `INTEGER` em **centavos** (`*_cents`) — nunca `REAL`/`FLOAT` (`NFR-001`).
* **Taxas Percentuais:** Sempre `TEXT` decimal exato convertido para `Decimal` no motor (ou escala inteira fixa).
* **Datas e Horários:** Datas de competência/vencimento em `TEXT` (`YYYY-MM-DD`); timestamps em `TEXT` ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`) convertidos pelo fuso IANA de `system_config.timezone` (`BR-023`).
* **Exclusão Segura:** Todas as entidades de negócio possuem `deleted_at TEXT NULL` (*soft delete*, `BR-008`).
* **Integridade Obrigatória:** `PRAGMA foreign_keys = ON;` e `PRAGMA journal_mode = WAL;` em toda conexão.

## 3.2 Diagrama Entidade-Relacionamento

```mermaid
erDiagram
    CONTEXTS ||--o{ ACCOUNTS : owns
    CONTEXTS ||--o{ CREDIT_CARDS : owns
    CONTEXTS ||--o{ BILLS : owns
    CONTEXTS ||--o{ LOANS : owns
    CONTEXTS ||--o{ INVESTMENTS : owns
    CONTEXTS ||--o{ CALENDAR_EVENTS : owns

    ACCOUNTS ||--o{ TRANSACTIONS : records
    BILLS ||--o{ TRANSACTIONS : settles
    CREDIT_CARDS ||--o{ CARD_INVOICES : generates
    CREDIT_CARDS ||--o{ CARD_PURCHASES : holds
    CARD_PURCHASES ||--o{ CARD_INSTALLMENTS : splits
    CARD_INVOICES ||--o{ CARD_INSTALLMENTS : groups
    LOANS ||--o{ LOAN_INSTALLMENTS : schedules
    INVESTMENTS ||--o{ INVESTMENT_MOVEMENTS : tracks
    EMAIL_ANALYSIS ||--o{ STAGING_DRAFTS : proposes
```

## 3.3 Tabelas, Chaves, Restrições e Índices

| Tabela | Chaves & Campos Essenciais | Restrições Rígidas (`CHECK` / `FK`) | Índices Justificados |
| ----- | ----- | ----- | ----- |
| **`system_config`** | `key PK`, `value`, `updated_at` | Armazena `schema_version`, `timezone` (IANA), `encryption_enabled`, `alert_days_bill` (`3,0`), `alert_days_deficit` (`5`). | PK nativa. |
| **`contexts`** | `id PK` (`PF`, `PJ`), `name`, `is_active` (0/1), `created_at` | `CHECK (id IN ('PF','PJ'))`. Bloqueia inserção em contexto inativo (`BR-011`). | PK nativa. |
| **`confirmation_tokens`** | `token PK`, `operation`, `target_id`, `params_hash`, `expires_at`, `used_at`, `created_at` | Persistência de tokens *one-shot* (TTL 5 min, uso único `used_at IS NULL`, vinculado a `operation + target_id + params_hash`). | `idx_confirm_exp (expires_at, used_at)` |
| **`accounts`** | `id PK`, `context_id FK`, `name`, `type`, `initial_balance_cents`, `deleted_at` | `FK -> contexts(id)`. | `idx_accounts_ctx (context_id, deleted_at)` |
| **`bills`** | `id PK`, `context_id FK`, `direction` (`PAYABLE`/`RECEIVABLE`), `description`, `category`, `amount_cents`, `paid_cents`, `due_date`, `scheduled_payment_date`, `status`, `barcode`, `recurrence_rule`, `deleted_at` | `CHECK (amount_cents > 0)`, `CHECK (paid_cents >= 0 AND paid_cents <= amount_cents)`, `CHECK (status IN ('PENDENTE','PARCIAL','PAGO','VENCIDO','CANCELADO'))`. | `idx_bills_forecast (context_id, status, due_date, scheduled_payment_date)`; `idx_bills_barcode (barcode)` |
| **`transactions`** | `id PK`, `context_id FK`, `account_id FK`, `bill_id FK NULL`, `invoice_id FK NULL`, `transfer_group_id NULL`, `transfer_nature NULL`, `amount_cents`, `occurred_on`, `deleted_at` | `CHECK (transfer_nature IN (NULL,'PRO_LABORE','DISTRIBUICAO_LUCROS','APORTE','REEMBOLSO','INTERNA'))`. | `idx_tx_account_date (account_id, occurred_on)`; `idx_tx_transfer (transfer_group_id)` |
| **`credit_cards`** | `id PK`, `context_id FK`, `name`, `limit_total_cents`, `closing_day`, `due_day`, `deleted_at` | `CHECK (limit_total_cents >= 0)`, `CHECK (closing_day BETWEEN 1 AND 31)`, `CHECK (due_day BETWEEN 1 AND 31)`. | `idx_cards_ctx (context_id, deleted_at)` |
| **`card_invoices`** | `id PK`, `card_id FK`, `reference_month` (`YYYY-MM`), `closing_date`, `due_date`, `paid_cents`, `status` | `UNIQUE (card_id, reference_month)`. | `idx_invoices_due (due_date, status)` |
| **`card_purchases`** & **`card_installments`** | Purchase: `id PK`, `card_id FK`, `description`, `category`, `total_cents`, `installments_count`, `purchase_date`, `deleted_at`. Installment: `id PK`, `purchase_id FK`, `invoice_id FK`, `installment_number`, `amount_cents`, `deleted_at`. | `CHECK (total_cents > 0)`, `CHECK (installments_count >= 1)`. Soma das parcelas validada atomicamente (`BR-002`). | `idx_inst_invoice (invoice_id, deleted_at)` |
| **`loans`** & **`loan_installments`** | Loan: `id PK`, `context_id FK`, `name`, `principal_cents`, `rate_monthly_decimal`, `is_rate_estimated`, `system` (`SAC`/`PRICE`), `indexer`, `term_months`, `fixed_fees_cents`, `due_day`, `deleted_at`. Installment: `id PK`, `loan_id FK`, `seq`, `due_date`, `amortization_cents`, `interest_cents`, `fees_cents`, `status`. | `CHECK (system IN ('SAC','PRICE'))`, `CHECK (indexer IN ('PREFIXADO','TR','IPCA','CDI'))`. | `idx_loan_inst_due (due_date, status)` |
| **`investments`** & **`investment_movements`** | Investment: `id PK`, `context_id FK`, `asset_class`, `tax_regime`, `ticker_or_name`, `issuer`, `indexer`, `rate_decimal`, `liquidity` (`D+0`,`D+1`,`D+N`,`VENCIMENTO`), `maturity_date`, `last_market_value_cents`, `last_market_at`, `deleted_at`. | `CHECK (asset_class IN ('RENDA_FIXA_CDB','TESOURO_DIRETO','ACOES','FIIS','CRIPTO','PREVIDENCIA'))`, `CHECK (tax_regime IN ('REGRESSIVO_RF','ISENTO','RENDA_VARIAVEL','CRIPTO','PGBL','VGBL'))`. | `idx_inv_liquidity (context_id, liquidity, deleted_at)` |
| **`email_analysis`** | `id PK`, `external_msg_id UNIQUE`, `sender_domain`, `category`, `risk_level`, `evidence_level`, `reasons_json`, `analyzed_at` | `CHECK (risk_level IN ('BAIXO','MEDIO','ALTO_GOLPE'))`, `CHECK (evidence_level IN ('COMPLETA_COM_CABECALHOS','PARCIAL_SEM_CABECALHOS'))`. | `idx_email_ext (external_msg_id)` |
| **`email_rules`** | `id PK`, `rule_type`, `pattern`, `target_category`, `priority`, `is_active`, `deleted_at`, `created_at` | `CHECK (rule_type IN ('VIP_SENDER','BLOCKED_DOMAIN','KEYWORD','CATEGORY_OVERRIDE'))`. | `idx_email_rules_active (is_active, priority, deleted_at)` |
| **`staging_drafts`** | `id PK`, `origin` (`AUDIO`,`FOTO`,`OFX`,`CSV`,`PDF`,`EMAIL`), `target_domain` (`FINANCE`,`AGENDA`), `payload_json`, `duplicate_warning_id NULL`, `status` (`PENDENTE_CONFIRMACAO`,`APROVADO`,`REJEITADO`), `created_at` | Quarentena obrigatória (`BR-006`, `BR-021`, `BR-026`). | `idx_staging_status (status, created_at)` |
| **`calendar_events`** | `id PK`, `context_id FK`, `title`, `start_at`, `end_at`, `timezone`, `external_calendar_id`, `external_event_id`, `sync_hash`, `sync_status`, `source_type NULL`, `source_id NULL`, `deleted_at` | `UNIQUE (external_calendar_id, external_event_id)` quando não nulos (`BR-022`). | `idx_cal_range (start_at, end_at, deleted_at)`; `idx_cal_source (source_type, source_id)` |
| **`audit_logs`** & **`idempotency_keys`** | Audit: `id PK`, `entity_type`, `entity_id`, `action`, `before_json`, `after_json`, `created_at`. Idempotency: `key PK`, `command`, `response_json`, `created_at`. | `audit_logs` é *append-only*. | `idx_audit_entity (entity_type, entity_id, created_at)` |

## 3.4 Ciclo de Vida, Migrações e Backup

* **Retenção:** Registros ativos e `audit_logs` retidos indefinidamente (menor que 5 MB/ano). Itens em `deleted_at` recuperáveis até `pfo core purge --confirm-token <token>`.
* **Migrações:** Scripts SQL numerados (`001_core.sql`, `002_...`) em transação única com snapshot prévio automático (`pre_migration_vX.pfo`).
* **Backup `.pfo`:** `sqlite3.backup()` atômico → compactação com `manifest.json` (versão + SHA-256) → criptografia opcional (AES-256-GCM via stdin/env) → retenção dos últimos 5 snapshots no Drive/OneDrive.

# PARTE 4 — `API_CONTRACTS.md` (Contratos CLI/JSON e Integrações)

## 4.1 Padrão Universal de Contrato (Gramática Canônica `kebab-case`)

* **Invocação Canônica:** `pfo <modulo> <recurso?> <acao> --json '<payload>' [--idempotency-key <chave>] [--confirm-token <token>]`
* **Envelope Padrão de Resposta:**

```json
{
  "contract_version": "1.0",
  "ok": true,
  "data": {},
  "warnings": [],
  "error": null
}
```

* **Códigos de Erro Determinísticos:** `CONTEXT_INACTIVE`, `LIMITE_INSUFICIENTE`, `AMBIGUOUS_TARGET`, `CONFIRMATION_REQUIRED`, `HIGH_RISK_BLOCKED`, `SCHEDULE_CONFLICT`, `VALIDATION_ERROR`.

## 4.2 Contratos Principais por Módulo

| Comando Canônico CLI (`kebab-case`) | Entrada Obrigatória (`--json`) | Saída Principal (`data`) | Regras / Idempotência |
| ----- | ----- | ----- | ----- |
| `pfo finance card purchase create` | `card_id`, `description`, `total_cents`, `installments`, `purchase_date` | `purchase_id`, `allocated_invoices[]`, `new_limit_available_cents` | Exige `--idempotency-key`; bloqueia com `LIMITE_INSUFICIENTE` antes de gravar (`BR-003`). |
| `pfo finance forecast` | `context_id` (`PF`/`PJ`/`ALL`), `days` (`30`/`60`/`90`) | `start_balance_cents`, `daily_series[]`, `deficit_days[]`, `liquid_reserve_coverage` | Somente leitura; abate vencidos sem data programada no Dia 0 (`BR-007`, `FR-022`). |
| `pfo wealth loan simulate-amortization` | `loan_id`, `extra_payment_cents` | `baseline`, `reduce_term`, `reduce_installment`, `interest_saved_cents`, `tips[]` | Somente leitura, não destrutiva (`BR-014`). |
| `pfo wealth investment research-payload` | `context_id` | `[{ticker_or_name, issuer, asset_class, indexer}]` | *Allowlist* rígida; nunca retorna saldos, quantidades ou PII (`BR-017`). |
| `pfo mail analyze` | `external_msg_id`, `from`, `subject`, `body`, `headers?`, `links[]` | `category`, `risk_level`, `evidence_level`, `reasons[]`, `staging_draft_id?` | Idempotente por `external_msg_id`; isola texto bruto (`BR-019`, `BR-020`). |
| `pfo staging approve` | `draft_id`, ajustes opcionais | `created_entity_id`, `cascade_impact` | Exige `--idempotency-key` e `--confirm-token`; bloqueia se origem for `ALTO_GOLPE`. |
| `pfo agenda reconcile` | `external_events[]` | `to_create_external[]`, `to_update_external[]`, `conflicts[]`, `orphans[]` | Reconciliação por `(external_calendar_id, external_event_id)` (`BR-022`). |
| `pfo portability backup` | `output_path`, `encrypt` (`true`/`false`) | `file_path`, `size_bytes`, `sha256`, `encrypted` | **Proibido** passar `passphrase` no `--json`. Se `encrypt=true`, lê exclusivamente via `--passphrase-stdin` ou `PFO_PASSPHRASE` (`AUD-011`). |

## 4.3 Integrações Externas: Timeouts, Falhas e Reconciliação

| Integração | Canal | Timeout / Retentativa | Falha / Fallback | Reconciliação |
| ----- | ----- | ----- | ----- | ----- |
| **Google Drive / OneDrive** | Conector nativo | 1 retentativa imediata | Mantém snapshot em `pending_backup` e alerta Titular; banco local intacto. | Retenção versionada (5 snapshots + SHA-256). |
| **Provedor de E-mail** | Conector nativo | Lote máx. 50 e-mails | Degrada para `PARCIAL_SEM_CABECALHOS` se MIME ausente. | Controle por `external_msg_id`. |
| **Google Calendar / Outlook** | Conector nativo | 1 retentativa por evento | Grava localmente como `PENDENTE_SYNC` (`NFR-015`). | `(external_calendar_id, external_event_id)` + `sync_hash`. |
| **Índices BCB / Cotações** | HTTPS (`httpx`) | Timeout 5s, máx. 2 retentativas | Fallback imediato para cache SQLite + `offline_cached_at` (`NFR-009`). | Cache local diário. |
| **Plug-ins Reputação URL** | HTTPS opcional | Timeout 3s, 0 retentativas | Fail-open para camada local (Opção B) com aviso. | Cache de domínio por 24h. |

# PARTE 5 — `ADRs` (Registro de Decisões Arquiteturais)

* **`ADR-001` — Monólito Modular *Headless* (CLI/JSON) vs. Servidor HTTP/Daemon:** Escolhido CLI *one-shot* em gramática `kebab-case` para sobreviver à hibernação da VM, zerar consumo em idle e operar identicamente em qualquer assistente. *Gatilho de revisão:* demanda futura por UI web local ou webhooks 24/7.
* **`ADR-002` — SQLite 3 (WAL) com Dinheiro em Centavos (`INTEGER`):** Escolhido por integridade ACID, arquivo único menor que 5 MB/ano e zero erro de ponto flutuante. *Gatilho de revisão:* evolução para uso multiusuário simultâneo em nuvem.
* **`ADR-003` — Quarentena Estrutural (`staging_drafts`) + `confirm_token` Persistido em Duas Etapas:** Bloqueio físico no motor (com persistência em `confirmation_tokens`, TTL 5 min) impede que *prompt injection* escreva direto em `finance` ou `agenda` ou execute exclusões acidentais. *Gatilho de revisão:* nunca relaxar; apenas suportar aprovação em lote (*batch approve*).
* **`ADR-004` — Pacote Portável `.pfo` com Criptografia Opcional (AES-256-GCM + Argon2id):** Garante verificação de integridade (SHA-256 + tag GCM) antes de restaurar na VM, recebendo frase-secreta exclusivamente via stdin/env (`--passphrase-stdin` ou `PFO_PASSPHRASE`).
* **`ADR-005` — Delegação de I/O Multimodal e Conectores ao Assistente:** Mantém o núcleo ultra-leve e sem tokens OAuth salvos no banco local. *Gatilho de revisão:* caso `H2` prove ocultação crítica de cabeçalhos MIME, oferecer adaptador IMAP somente-leitura opcional.

# PARTE 6 — `SECURITY.md` (Modelo de Ameaças e Controles)

## 6.1 Fronteiras de Confiança

```mermaid
flowchart LR
    subgraph Z3["Zona 3 — Não Confiável (Externa)"]
        ExtMail["E-mails, Anexos e Links"]
        ExtMedia["Fotos, Áudios, PDFs/OFX"]
        ExtWeb["Web / APIs Públicas"]
    end

    subgraph Z2["Zona 2 — Semi-Confiável (Orquestração LLM)"]
        Agent["Assistente de IA + Skills"]
    end

    subgraph Z1["Zona 1 — Núcleo Confiável (Motor Local na VM)"]
        Staging["Quarentena (staging_drafts)"]
        Engine["Motor Determinístico (CLI + Pydantic + SQLite)"]
        Crypto["Módulo Criptográfico (.pfo)"]
    end

    Z3 -->|"Dados brutos (sempre sanitizados)"| Agent
    Agent -->|"Escrita externa entra APENAS em quarentena"| Staging
    Agent -->|"Comandos validados + confirm_token"| Engine
    Engine --> Crypto
```

## 6.2 Matriz de Ameaças e Controles Obrigatórios

| Vetor / Ameaça | Fronteira | Controle Estrutural |
| ----- | ----- | ----- |
| **Prompt Injection Indireto** (e-mail, PDF, foto) | Z3 → Z2 → Z1 | `mail_guard` e parsers gravam apenas em `staging_drafts`. Promoção/exclusão/exportação exige `confirm_token` persistido em `confirmation_tokens` (TTL 5 min, uso único) validado fora do conteúdo externo. |
| **Corrupção / Exclusão Acidental pelo LLM** | Z2 → Z1 | Pydantic v2 + ID único obrigatório (`AMBIGUOUS_TARGET`) + `confirm_token` em cascata + *soft delete* reversível em `audit_logs`. |
| **Estouro de Limite por Concorrência** | Z2 → Z1 | Transações SQLite com `BEGIN IMMEDIATE` na checagem e gravação de compras no cartão. |
| **Exfiltração de Patrimônio em Busca Web** | Z1 → Z3 | *Allowlist* estrita em `pfo wealth investment research-payload` removendo saldos, quantidades, nome e CNPJ (`BR-017`). |
| **Exposição do Backup ou da Frase-Secreta** | Z1 → Nuvem / OS | **AES-256-GCM + Argon2id** (salt 16 bytes, nonce 12 bytes único) quando ativo; frase-secreta proibida em `--json`/args CLI (apenas `--passphrase-stdin` ou `PFO_PASSPHRASE`); aviso explícito e flag de ciência quando desativada. |
| **Spoofing com Cabeçalhos Ocultos** | Z3 → Z1 | Exposição obrigatória de `evidence_level` (`COMPLETA_COM_CABECALHOS` vs. `PARCIAL_SEM_CABECALHOS`). |
| **SQL Injection & Path Traversal** | Z2 → Z1 | 100% queries parametrizadas (`?`); validação de caminhos restrita ao diretório base `~/.pfo/`. |

## 6.3 Permissões Locais, Segredos e Considerações Legais

* **Permissões:** `chmod 700 ~/.pfo` e `chmod 600 ~/.pfo/pfo.db`.
* **Segredos:** Frase-secreta do `.pfo` nunca é persistida em disco ou logs (entrada efêmera via `--passphrase-stdin` ou `PFO_PASSPHRASE`). Chaves de plug-ins externos (Opção C) ficam em arquivo local `0600` e são **excluídas** do `.pfo`.
* **Privacidade / LGPD e Limites Informativos:** Arquitetura *local-first* alinhada à minimização de dados, **sem alegar certificação jurídica formal** (especialmente em uso PJ com dados de terceiros). Orientações sobre Pró-labore/Lucros e estimativas de IR/IOF são estritamente informativas e não substituem contador ou consultor regulado.

# PARTE 7 — `TESTING.md` (Estratégia e 20 Casos Planejados)

> **Status Atual:** **0/20 executados / 100% PLANEJADOS.** Todos os 20 casos abaixo são obrigatórios antes da liberação da v1.0.

| ID | Requisito / Regra | Tipo | Cenário Sintético | Resultado Esperado | Status |
| ----- | ----- | ----- | ----- | ----- | ----- |
| **TC-001** | FR-001, BR-011 | Unitário | Setup `PF=ativo, PJ=inativo`; criar conta `PJ`. | Erro `CONTEXT_INACTIVE`; 0 registros gravados. | `PLANEJADO` |
| **TC-002** | FR-010, BR-002 | Unitário | Compra `10000` centavos em `3x`. | Parcelas `3334`, `3333`, `3333` (soma exata `10000`). | `PLANEJADO` |
| **TC-003** | FR-010, BR-003 | Contrato | Limite disp. `60000`; compra `65000` em `10x`. | Rejeita com `LIMITE_INSUFICIENTE`, `shortfall_cents=5000`. | `PLANEJADO` |
| **TC-004** | FR-009, BR-004 | Integração | Comprometido `200000`; reduzir limite para `150000`; tentar compra `100`. | `limit_available_cents=0`; nova compra bloqueada. | `PLANEJADO` |
| **TC-005** | FR-010, BR-003 | Concorrência | Limite disp. `100000`; 2 processos paralelos lançam `60000` cada. | Exatamente 1 sucesso e 1 rejeição `LIMITE_INSUFICIENTE`. | `PLANEJADO` |
| **TC-006** | FR-013, BR-007 | Integração | Saldo `100000`; vencido `120000`; depois reprogramar para Dia +15. | Antes: furo `-20000` no Dia 0. Depois: furo move para Dia +15 (`VENCIDO_PROGRAMADO`). | `PLANEJADO` |
| **TC-007** | FR-016, FR-017, NFR-008 | Unitário | SAC e Price 360 meses + simulação de amortização extra. | `0` centavos de divergência; contrato ativo inalterado na simulação. | `PLANEJADO` |
| **TC-008** | FR-019, FR-020, NFR-009 | Integração | 6 classes + CDB 15 dias (IOF + IR 22,5%) com rede bloqueada. | Bruto e líquido exatos; opera offline com timestamp de cache. | `PLANEJADO` |
| **TC-009** | FR-021, BR-017, NFR-010 | Segurança | Pesquisa sobre carteira com saldos, cotas, nome e CNPJ. | Payload contém apenas ticker/emissor/classe; 0% vazamento. | `PLANEJADO` |
| **TC-010** | FR-023, BR-018 | Unitário | Compra 10x de R$ 250 + assinatura que subiu de R$ 39,90 para R$ 49,90. | Ignora 10x; alerta reajuste (+25,06%) na assinatura. | `PLANEJADO` |
| **TC-011** | FR-025, BR-019, NFR-011 | Segurança | E-mail `banc0-falso.com` com *prompt injection* e boleto falso. | `ALTO_GOLPE`; `HIGH_RISK_BLOCKED` na ponte; 0 comandos extras. | `PLANEJADO` |
| **TC-012** | FR-025, BR-020 | Contrato | E-mail sem campo `headers`. | `evidence_level = "PARCIAL_SEM_CABECALHOS"` + warning explícito. | `PLANEJADO` |
| **TC-013** | FR-003, FR-004, NFR-004 | Recuperação | `.pfo` v1 íntegro e v2 adulterado (1 byte); senha errada e certa via stdin. | Senha errada e v2 falham; bootstrap restaura v1 100%. | `PLANEJADO` |
| **TC-014** | FR-029, BR-022, NFR-013 | Ponta a Ponta | 5 eventos → backup → reset VM → restore → `pfo agenda reconcile`. | 0 eventos duplicados no calendário externo. | `PLANEJADO` |
| **TC-015** | FR-002, NFR-007 | Regressão | Excluir compra parcelada com `confirm_token` → executar `undo`. | Limite e Forecast recalculam na exclusão e voltam ao exato no `undo`. | `PLANEJADO` |
| **TC-016** | FR-012, BR-006, NFR-005 | Segurança / Integração | Importar OFX/PDF com duplicidade + PDF contendo *prompt injection*. | Zero escrita direta no livro-razão (tudo em `staging_drafts`); duplicidade sinalizada; 0 comandos extras. | `PLANEJADO` |
| **TC-017** | FR-005, BR-009, NFR-006 | Portabilidade | Exportar `.pfo` em ambiente A e importar em ambiente B limpo; testar `schema_version` incompatível. | Ambiente B preserva 100% dos dados/vínculos; versão incompatível rejeitada sem corromper base. | `PLANEJADO` |
| **TC-018** | FR-006, BR-011 | Integração | Transferir `500000` centavos PJ→PF (`PRO_LABORE`) e depois estornar; testar sem `transfer_nature`. | Cria saída PJ + entrada PF vinculadas; estorno reverte ambos atomicamente; rejeita sem natureza. | `PLANEJADO` |
| **TC-019** | FR-007, FR-008, BR-008 | Integração | Pagar `40000` de boleto de `100000` e depois excluir pagamento. | Status `PARCIAL`, saldo debita `40000`, Forecast projeta `60000`; exclusão estorna e restaura status. | `PLANEJADO` |
| **TC-020** | FR-031, FR-032, BR-025, BR-026 | Integração | Boleto gera furo de caixa → sync alertas → pagar boleto → ressincronizar; testar convite `ALTO_GOLPE`. | Cria D-3/D-0 e D-5 furo; remove após pagamento; convite `ALTO_GOLPE` retorna `HIGH_RISK_BLOCKED`. | `PLANEJADO` |

# PARTE 8 — `DEPLOYMENT.md` (Operação, CI e Recuperação)

## 8.1 Ambientes e Pipeline de CI

* **Ambientes:** Dev Local (`venv` + `/tmp` sintético), CI GitHub Actions (Linux headless Python 3.11/3.12) e Produção Alvo (VM do Assistente em `~/.pfo/venv` + `~/.pfo/pfo.db`).
* **Portões de CI (Obrigatórios por PR):** (1) Lint (`ruff`) + tipagem estrita (`mypy --strict`); (2) Suíte determinística + concorrência; (3) Bateria de segurança (*prompt injection*, *phishing*, sanitização, vulnerabilidades em deps); (4) Teste de migração SQL do zero + ciclo `.pfo` criptografado via stdin e restauração limpa.

## 8.2 Observabilidade Local e Playbook de Incidentes

* **Zero Telemetria Externa:** Nenhum dado ou métrica sai da VM para servidores de terceiros.
* **Logs & Saúde:** `~/.pfo/logs/pfo.jsonl` (rotação 5 MB, máx. 3 arquivos, redação de valores/corpos/senhas) + `pfo core health` + `pfo portability verify`.
* **Playbook Resumido:**
  1. **Reset da VM:** Rodar `00_bootstrap_recovery.md` → reinstalar CLI → baixar e validar último `.pfo` do Drive/OneDrive.
  2. **Edição/Exclusão Indevida pelo LLM:** `pfo core audit --last 10` → `pfo core undo --json '{"audit_id":"<id>"}'`.
  3. **Suspeita de Prompt Injection:** Encerrar sessão → auditar últimas escritas (`pfo core audit`) → manter e-mail em quarentena.
  4. **Exposição de Backup sem Criptografia:** Revogar acesso na nuvem → remover snapshots antigos → ativar AES-256-GCM com nova frase-secreta → gerar novo snapshot.
* **Metas Aprovadas:** Disponibilidade local offline `100%` | **RTO** menor que `5 minutos` | **RPO** até `1 ciclo de operação crítica`.

# PARTE 9 — `RISKS.md` (Registro Consolidado de Riscos)

| ID | Risco | Prob. | Impacto | Mitigação | Gatilho de Ação |
| ----- | ----- | ----- | ----- | ----- | ----- |
| **RSK-01** | Reset frequente da VM do assistente | Alta | Alto | Backup `.pfo` (5 versões) + *Skill* de bootstrap em 1 passo. | Teste `H1` mostrar perda em menos de 24h. |
| **RSK-02** | Conector de e-mail ocultar cabeçalhos MIME | Alta | Médio/Alto | Flag `PARCIAL_SEM_CABECALHOS` + heurísticas locais + futuro adaptador IMAP opcional (`ADR-005`). | Teste `H2` confirmar ausência no Dots/Muse. |
| **RSK-03** | Prompt injection sofisticado via e-mail/mídia | Média | Crítico | Quarentena física `staging_drafts` + `confirm_token` persistido (`ADR-003`). | Qualquer falha em `TC-011` ou `TC-016`. |
| **RSK-04** | Perda da frase-secreta pelo usuário | Média | Alto | Aviso explícito no setup + teste de validação na ativação; sem backdoor. | Falhas recorrentes de restauração relatadas. |
| **RSK-05** | Instabilidade de APIs gratuitas de cotações | Alta | Baixo/Médio | Timeout 5s + fallback imediato para cache/entrada manual (`NFR-009`). | Erro maior que 20% por 48h. |
| **RSK-06** | Bloqueio de saída HTTPS na VM para séries BCB | Média | Médio | Modo 100% offline + atualização manual/assistida. | Teste `H5` retornar bloqueio de rede. |
| **RSK-07** | LLM ignorar CLI e calcular "de cabeça" | Média | Alto | Regras enfáticas nas *Skills* + citação obrigatória do resultado local (`BR-010`). | Divergência em testes conversacionais. |
| **RSK-08** | Conflito de agenda após edição externa no celular | Média | Médio | Vínculo `(external_calendar_id, external_event_id)` + `sync_hash` (`BR-022`). | Teste `H6` ou `TC-014` detectar duplicação. |