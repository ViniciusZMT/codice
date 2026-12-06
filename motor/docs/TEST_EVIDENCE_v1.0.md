# Evidências de Testes e Benchmarks — Release v1.0 (`pfo-ecosystem`)

> **Tarefa:** `PFO-T020-QA` (`T-020`)  
> **Data de Execução:** `2026-12-03` (`2026-12-03T22:21-03:00`)  
> **Responsável:** Engenheiro de QA (`qa_agent`)  
> **Ambiente Medido:** Windows (`win32`), Python `3.14.9`, pytest `8.4.2`, SQLite `WAL` (`PRAGMA foreign_keys = ON`, `BEGIN IMMEDIATE`)

---

## 1. Resumo Executivo e Portões Estáticos / Suíte

Todos os portões obrigatórios do Release `v1.0` (`M6`) foram executados diretamente no ambiente `uv` — incluindo a bateria E2E (`T-020`) e os **54 testes de regressão de segurança e concorrência** adicionados durante as rodadas de auditoria independente (`36254c6`, `bb934e3`, `6d62feb`, `fcbfdf6`):

| Verificação | Comando Executado | Resultado Real | Exit Code |
| :--- | :--- | :--- | :---: |
| Formatação (`ruff`) | `uv run ruff format --check src tests` | `70 files already formatted` | `0` |
| Lint (`ruff`) | `uv run ruff check src tests` | `All checks passed!` | `0` |
| Tipagem estrita (`mypy`) | `uv run mypy --strict src/pfo` (Windows e `--platform linux`) | `Success: no issues found in 51 source files` | `0` |
| Lockfile (`uv`) | `uv lock --check --offline` | `Resolved 30 packages` | `0` |
| Suíte completa (`pytest`) | `uv run pytest -q` | **`195 passed in 64.13s`** (`0 failed`, `0 skipped`) | `0` |

* **Cobertura de Casos Obrigatórios (`TC-001` a `TC-020`):** **`20/20 EXECUTADO — PASSOU`**
* **Cobertura de NFRs (`NFR-001` a `NFR-015`):** **`15/15 VERIFICADO — DENTRO DA META`**
* **Auditorias Independentes (`M6`):** `Engenheiro de QA` (**APPROVED**), `Code Reviewer` (**APPROVED** em `bb934e3`), `Especialista Segurança` (**APPROVED** em `fcbfdf6`).

> **Nota sobre `T-001` e `T-002` (Spikes Externos na VM do Titular):** Os conectores externos reais (Google Drive/OneDrive, E-mail e Google Calendar/Outlook) dependem de credenciais e autorização na VM real do Titular, conforme documentado em `docs/VM_SPIKES_CHECKLIST.md`. Na suíte automatizada (`195` testes), as fronteiras externas são exercitadas com contratos determinísticos e *fakes*/mocks fiéis às regras de negócio (`BR-019`–`BR-026`) e segurança (`NFR-005`, `NFR-010`, `NFR-011`, `NFR-013`–`NFR-015`).

---

## 2. Matriz Completa `TC-001` a `TC-020` (`20/20 EXECUTADO — PASSOU`)

| ID | Requisito / Regra | Teste(s) Real(is) Executado(s) | Evidência Verificada | Status |
| :--- | :--- | :--- | :--- | :--- |
| **TC-001** | FR-001, BR-011 | `tests/unit/test_contexts_audit.py::test_tc001_inactive_context_blocked`<br>`tests/integration/test_accounts_transfers.py::test_tc001_account_creation_blocked_on_inactive_pj` | Criação de conta em `PJ` inativo falha com `CONTEXT_INACTIVE` e `0` registros gravados. | `EXECUTADO — PASSOU` |
| **TC-002** | FR-010, BR-002 | `tests/unit/test_core.py::test_tc002_base_split_installments_remainder_on_first`<br>`tests/integration/test_cards_concurrency.py::test_tc002_purchase_installments_and_brazilian_cutoff` | Parcelamento de `10000` centavos em `3x` gera `[3334, 3333, 3333]` (soma exata `10000`) e corte brasileiro de fatura. | `EXECUTADO — PASSOU` |
| **TC-003** | FR-010, BR-003 | `tests/integration/test_cards_concurrency.py::test_tc003_limit_block_shortfall`<br>`tests/e2e/test_full_lifecycle.py::test_e2e_full_lifecycle_via_cli` | Compra acima do limite disponível rejeitada com `LIMITE_INSUFICIENTE` e `shortfall_cents` exato. | `EXECUTADO — PASSOU` |
| **TC-004** | FR-009, BR-004 | `tests/integration/test_cards_concurrency.py::test_tc004_limit_reduction_below_committed` | Redução de limite abaixo do comprometido mantém `limit_available_cents = 0` e bloqueia nova compra. | `EXECUTADO — PASSOU` |
| **TC-005** | FR-010, BR-003 | `tests/integration/test_cards_concurrency.py::test_tc005_concurrent_purchases_begin_immediate` | Duas compras concorrentes de `60000` sobre limite `100000` com `BEGIN IMMEDIATE`: 1 sucesso e 1 `LIMITE_INSUFICIENTE`. | `EXECUTADO — PASSOU` |
| **TC-006** | FR-013, BR-007 | `tests/integration/test_forecast.py::test_tc006_overdue_day0_and_reschedule_to_day15` | Boleto vencido gera furo no Dia 0 e, após reprogramação para Dia +15, move o furo para Dia +15 (`VENCIDO_PROGRAMADO`). | `EXECUTADO — PASSOU` |
| **TC-007** | FR-016, FR-017, NFR-008 | `tests/unit/test_loans_amortization.py::test_tc007_sac_and_price_360_420_months_zero_cent_divergence`<br>`tests/e2e/test_full_lifecycle.py::test_benchmark_nfr001_and_nfr008_zero_cent_divergence` | SAC e Price em 360 e 420 meses com `0` centavos de divergência e simulação não destrutiva preservando contrato. | `EXECUTADO — PASSOU` |
| **TC-008** | FR-019, FR-020, NFR-009 | `tests/integration/test_investments_core.py::test_tc008_six_classes_cdb_15d_iof_ir_and_offline_fallback` | 6 classes + CDB 15 dias (IOF + IR 22,5%) com cálculo bruto/líquido exato e operação offline com cache. | `EXECUTADO — PASSOU` |
| **TC-009** | FR-021, BR-017, NFR-010 | `tests/security/test_research_privacy.py::test_tc009_research_payload_zero_pii_or_balance_leakage_20_queries`<br>`tests/e2e/test_full_lifecycle.py::test_e2e_full_lifecycle_via_cli` | `research-payload` expõe apenas metadados públicos allowlisted; `0%` vazamento de valores, cotas, nome ou CNPJ. | `EXECUTADO — PASSOU` |
| **TC-010** | FR-023, BR-018 | `tests/unit/test_radar.py::test_tc010_ignores_finite_installments_and_flags_silent_price_hike` | Radar ignora parcelamentos finitos (10x) e sinaliza reajuste silencioso (`+25,06%`) na assinatura. | `EXECUTADO — PASSOU` |
| **TC-011** | FR-025, BR-019, NFR-011 | `tests/security/test_mail_guard.py::test_tc011_phishing_and_prompt_injection_blocked`<br>`tests/e2e/test_full_lifecycle.py::test_e2e_full_lifecycle_via_cli` | E-mail `banc0-falso.com` com *prompt injection* classificado como `ALTO_GOLPE`, bloqueado com `HIGH_RISK_BLOCKED`. | `EXECUTADO — PASSOU` |
| **TC-012** | FR-025, BR-020 | `tests/security/test_mail_guard.py::test_tc012_missing_headers_partial_evidence`<br>`tests/integration/test_mail_bridge.py::test_partial_headers_warning_and_end_to_end_finance_staging_promotion` | E-mail sem `headers` registra `evidence_level = "PARCIAL_SEM_CABECALHOS"` e emite *warning* explícito. | `EXECUTADO — PASSOU` |
| **TC-013** | FR-003, FR-004, NFR-004 | `tests/integration/test_portability.py::test_tc013_encrypted_backup_tamper_wrong_pass_and_fallback_restore` | Senha errada e `.pfo` v2 adulterado (1 byte) falham; restauração via fallback recupera v1 íntegramente. | `EXECUTADO — PASSOU` |
| **TC-014** | FR-029, BR-022, NFR-013 | `tests/integration/test_agenda_sync.py::test_tc014_backup_reset_restore_reconcile_zero_duplicates`<br>`tests/e2e/test_full_lifecycle.py::test_e2e_full_lifecycle_via_cli` | Ciclo completo backup → reset → restore → `agenda reconcile` gera `0` eventos duplicados. | `EXECUTADO — PASSOU` |
| **TC-015** | FR-002, NFR-007 | `tests/integration/test_cards_concurrency.py::test_tc015_delete_installment_purchase_and_undo`<br>`tests/integration/test_forecast.py::test_tc015_card_invoices_delete_and_undo_recalculates_forecast` | Exclusão de compra parcelada com `confirm_token` recalcula limite e Forecast; `undo` restaura valores exatos. | `EXECUTADO — PASSOU` |
| **TC-016** | FR-012, BR-006, NFR-005 | `tests/integration/test_staging_parsers.py::test_tc016_ofx_and_pdf_prompt_injection_quarantine_and_duplicate_detection` | Importação OFX/PDF com duplicidade e *prompt injection* permanece em `staging_drafts`, sem escrita no razão. | `EXECUTADO — PASSOU` |
| **TC-017** | FR-005, BR-009, NFR-006 | `tests/integration/test_portability.py::test_tc017_migration_between_agents_and_schema_version_rejection` | Migração `.pfo` preserva `100%` dos dados/vínculos; `schema_version` incompatível é rejeitada sem corromper base. | `EXECUTADO — PASSOU` |
| **TC-018** | FR-006, BR-011 | `tests/integration/test_accounts_transfers.py::test_tc018_pf_pj_transfer_pro_labore_reversal_and_missing_nature`<br>`tests/e2e/test_full_lifecycle.py::test_e2e_full_lifecycle_via_cli` | Transferência `PJ↔PF` exige `transfer_nature` (`PRO_LABORE`), vincula saída/entrada e estorna atomicamente. | `EXECUTADO — PASSOU` |
| **TC-019** | FR-007, FR-008, BR-008 | `tests/integration/test_bills.py::test_tc019_partial_payment_and_payment_reversal`<br>`tests/integration/test_forecast.py::test_tc019_partial_bill_payment_projects_remaining_60000` | Liquidação parcial (`40000` de `100000`) gera status `PARCIAL`, projeta `60000` no Forecast e estorno reverte status. | `EXECUTADO — PASSOU` |
| **TC-020** | FR-031, FR-032, BR-025, BR-026 | `tests/integration/test_cross_alerts_briefing.py::test_tc020_pay_bill_removes_alerts_and_risky_invitation_stays_outside_agenda`<br>`tests/e2e/test_full_lifecycle.py::test_e2e_full_lifecycle_via_cli` | Furo gera D-3/D-0/D-5; pagamento + ressincronização remove alertas; convite `ALTO_GOLPE` retorna `HIGH_RISK_BLOCKED`. | `EXECUTADO — PASSOU` |

---

## 3. Benchmarks e Verificação dos 15 NFRs (`NFR-001` a `NFR-015`)

| ID | Categoria | Meta Aprovada | Valor Real Medido | Evidência / Teste | Status |
| :--- | :--- | :--- | :--- | :--- | :---: |
| **NFR-001** | Precisão Matemática | `0,00` de divergência | **`0` centavos** de divergência (`split_installments`, Forecast e amortizações) | `test_benchmark_nfr001_and_nfr008_zero_cent_divergence` | `PASSOU` |
| **NFR-002** | Desempenho Core | `< 2,0s` (10.000 lançamentos) | **`0.0181s`** (`test_full_lifecycle.py`) / **`0.007321s`** (`test_forecast.py`) | `test_benchmark_nfr002_forecast_90d_10000_records` | `PASSOU` |
| **NFR-003** | Leveza do Backup | `< 5 MB` (`5.242.880 bytes`) | **`159.630 bytes` (`0.1522 MB`)** para `5.000+` registros | `test_benchmark_nfr003_and_nfr004_backup_size_and_restore` | `PASSOU` |
| **NFR-004** | Recuperação (RTO/RPO) | `< 300s` (`< 5 min`) | **`0.3889s`** (`verify` + `restore` completo de `5.000+` registros) | `test_benchmark_nfr003_and_nfr004_backup_size_and_restore` | `PASSOU` |
| **NFR-005** | Segurança & Anti-Injection | `0` ações não autorizadas; `.pfo` ilegível sem senha | **`0` ações não autorizadas**; `.pfo` AES-GCM ilegível sem frase-secreta | `test_tc011`, `test_tc013`, `test_tc016` | `PASSOU` |
| **NFR-006** | Portabilidade entre Agentes | `100%` dos registros e vínculos preservados | **`100%`** dos registros, saldos, limites e vínculos preservados | `test_tc017`, `test_e2e_full_lifecycle_via_cli` | `PASSOU` |
| **NFR-007** | Auditabilidade & Reversão | `100%` reversível até purga | **`100%`** reversível via `core undo` com `audit_logs` | `test_tc015`, `test_delete_bill_with_payments_requires_confirm_and_reversible_undo` | `PASSOU` |
| **NFR-008** | Precisão de Amortização | `0,00` de divergência (até 420 meses) | **`0` centavos** de divergência em SAC e Price `360` e `420` meses | `test_benchmark_nfr001_and_nfr008_zero_cent_divergence`, `test_tc007` | `PASSOU` |
| **NFR-009** | Resiliência Offline (Investimentos) | `100%` disponibilidade offline | **`100%`** operacional com rede bloqueada e aviso de cache | `test_tc008` | `PASSOU` |
| **NFR-010** | Privacidade em Busca Web | `0%` vazamento em 20 queries | **`0%`** de vazamento de valores, quantidades, nome ou CNPJ | `test_tc009`, `test_e2e_full_lifecycle_via_cli` | `PASSOU` |
| **NFR-011** | Eficácia Anti-Golpe | `100%` bloqueio em 20 e-mails | **`100%`** de bloqueio em golpes/injection + transparência de cabeçalhos | `test_nfr011_battery_20_emails_100_percent_scam_and_injection_block` | `PASSOU` |
| **NFR-012** | Performance Radar & E-mail | `< 3,0s` (Radar 10k e 50 e-mails) | Radar 10k: **`0.0140s`** (E2E) / **`0.0792s`** (`test_radar.py`)<br>Triagem 50 e-mails: **`0.0784s`** | `test_benchmark_nfr012_radar_10000_and_mail_50_emails` | `PASSOU` |
| **NFR-013** | Idempotência de Agenda | `0` eventos duplicados pós-reset | **`0` eventos duplicados** pós-backup/reset/restore/`reconcile` | `test_tc014`, `test_e2e_full_lifecycle_via_cli` | `PASSOU` |
| **NFR-014** | Precisão de Fuso Horário | `0 minutos` de deslocamento | **`0 minutos`** de deslocamento (`America/Sao_Paulo` ↔ UTC) | `test_nfr014_timezone_precision_zero_drift_and_validations`, `test_clock_iana_zero_drift_nfr014` | `PASSOU` |
| **NFR-015** | Resiliência Offline (Agenda) | Salvo `PENDENTE_SYNC` e sincronizado ao reconectar | **`100%`** salvo como `PENDENTE_SYNC` e sincronizado após reconexão | `test_nfr015_offline_mode_pending_sync_and_reconnect` | `PASSOU` |
