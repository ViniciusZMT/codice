# Roadmap e Plano Mestre de Implementação — Ecossistema Pessoal AI-Native (Headless)

| Metadado | Valor |
| ----- | ----- |
| **Versão** | `v1.1` (Emendas de Auditoria `AUD-001`–`AUD-011` e `TC-016`–`TC-020` incorporadas) |
| **Status** | **CONGELADO (Fonte Única de Execução)** |
| **Data de Congelamento** | 2026-12-03 |
| **Documentos de Origem** | `PRD_v1.0_CONGELADO.md` e `PACOTE_TECNICO_v1.1_CONGELADO.md` |
| **Escopo Coberto** | Fase 1 Completa — 7 Fases (0 a 6), 20 Tarefas (`T-001` a `T-020`), 5 Skills, 20 TCs Obrigatórios |
| **Estado Atual** | **PLANEJADO** (pronto para arranque imediato em `T-003` + Spikes `T-001`/`T-002`) |

## 1. Estratégia de Entrega, Caminho Crítico e Paralelismo

A construção segue **7 fases (0 a 6)** e **20 tarefas atômicas (`T-001` a `T-020`)**, estruturadas em **fatias verticais demonstráveis** e **TDD obrigatório** nos motores determinísticos (centavos inteiros, trava de limite, SAC/Price, Forecast, IR/IOF e anti-golpe).

* **Fundação Indispensável:** `T-003` -> `T-004` -> `T-005` (CLI/JSON, SQLite WAL, `confirmation_tokens`, contextos `PF`/`PJ`, auditoria/*soft delete* e `undo`).
* **Caminho Crítico:** `T-003` -> `T-004` -> `T-005` -> `T-007` -> `T-009` -> `T-011` -> `T-019` -> `T-020`.
* **Oportunidades de Paralelismo:**
  * **Início:** `T-001` e `T-002` (Spikes na VM real) rodam em paralelo com `T-003` e `T-004`.
  * **Fase 1:** Núcleo local `.pfo` de `T-006` depende apenas de `T-004` (desacoplado de `T-001`).
  * **Fase 2:** `T-008` (Contas a Pagar/Receber) e `T-009` (Cartões com Trava de Limite) rodam em paralelo após `T-007`.
  * **Fases 3, 4 e 5:** Após `T-011` (Forecast) e `T-010` (Staging), **Fase 3 (Patrimônio)**, **Fase 4 (E-mail Guard)** e **`T-018` (Agenda Core)** avançam em paralelo.

```mermaid
flowchart LR
    T001["T-001 Spike VM/Drive/Mail"] -.->|Apenas seção Drive da Skill| T006["T-006 Portabilidade .pfo"]
    T001 --> T016["T-016 Anti-Golpe Core"]
    T002["T-002 Spike BCB/Cal/Web"] --> T014["T-014 Mercado + Pesquisa"]
    T002 --> T018["T-018 Agenda Core + Sync"]

    T003["T-003 Repo/CLI/Core/CI"] --> T004["T-004 SQLite/Ctx/Audit/Tokens"]
    T004 --> T005["T-005 Confirm/Idemp/Undo"]
    T004 --> T006

    T005 --> T007["T-007 Contas & PF-PJ"]
    T005 --> T016
    T005 --> T018

    T007 --> T008["T-008 Contas Pagar/Receber"]
    T007 --> T009["T-009 Cartões + Trava"]
    T008 & T009 --> T010["T-010 Staging + OFX/CSV/PDF"]
    T008 & T009 --> T011["T-011 Forecast 30/60/90d"]

    T011 --> T012["T-012 Financiamentos SAC/Price"]
    T011 --> T013["T-013 Investimentos + IR/IOF"]
    T013 --> T014
    T008 & T009 & T012 & T014 --> T015["T-015 Radar + Skill 02"]

    T010 & T016 --> T017["T-017 Triagem + Ponte + Skill 03"]
    T011 & T017 & T018 --> T019["T-019 Alertas Cruzados + Skill 04"]

    T006 & T015 & T019 --> T020["T-020 E2E + NFRs + Release v1.0"]
```

## 2. Estimativas Condicionais, Premissas e Marcos de Entrega

* **Unidades de Esforço Relativo:** `P` = 0,5–1 sessão focada | `M` = 1–2 sessões | `G` = 2–3 sessões.
* **Primeiras Tarefas 100% Desbloqueadas:** **`T-003`** (código/fundação) e **`T-001` / `T-002`** (validação empírica na VM).

| Marco | Fase Concluída | Entregável Demonstrável ao Usuário |
| ----- | ----- | ----- |
| **M0 — Evidência de VM** | Fase 0 | `docs/VM_SPIKES_REPORT.md` com resultados reais de `H1`, `H2`, `H5`, `H6` e `H7`. |
| **M1 — Núcleo Portável** | Fase 1 | CLI `pfo` operacional com SQLite WAL, PF/PJ, auditoria, `undo`, backup `.pfo` (AES-256-GCM via stdin/env) e restore pós-reset. |
| **M2 — Financeiro Core** | Fase 2 | Uso diário real: contas PF/PJ, cartões com trava bloqueante de limite, staging multimodal/OFX e Forecast 30/60/90d. |
| **M3 — Patrimônio Completo** | Fase 3 | Simulação exata SAC/Price, carteira nas 6 classes (bruto/líquido + pesquisa sanitizada) e Radar de micro-vazamentos. |
| **M4 — E-mail Blindado** | Fase 4 | Triagem profissional com motor anti-golpe local + plug-in opcional alimentando rascunhos no Financeiro. |
| **M5 — Ecossistema Integrado** | Fase 5 | Agenda sincronizada sem duplicidade + alertas cruzados de vencimentos/furo de caixa + Briefing Diário. |
| **M6 — Release v1.0** | Fase 6 | `20/20` testes obrigatórios executados e verdes, `15/15` NFRs medidos com evidência e repositório open source pronto. |

## 3. Requisitos de Conclusão (*Definition of Done* — DoD) e Portões de Teste

### 3.1 DoD Obrigatório de Toda Tarefa (`T-003` a `T-020`)

1. **Qualidade Estática Verde:** `ruff check`, `ruff format --check` e `mypy --strict` sem violações nos arquivos criados/alterados.
2. **TDD e Suíte de Testes Verde:** Todos os testes unitários, de contrato e de integração da tarefa **escritos e passando** (`pytest` exit code `0`, `0 skipped` em testes obrigatórios, zero regressão).
3. **Integridade de Contrato CLI/JSON:** Subcomandos em `kebab-case`, envelope JSON padrão (`contract_version: "1.0"`, `ok`, `data`, `warnings`, `error`) e códigos de erro determinísticos.
4. **Regras de Domínio & Segurança:** Zero `float` em valores monetários; 100% SQL parametrizado; `passphrase` jamais aceita em `--json`; escritas gravando `audit_logs` e respeitando `deleted_at` e `contexts.is_active`.
5. **CI Verde:** Pipeline GitHub Actions aprovado no PR.

### 3.2 DoD Obrigatório do Release v1.0 (`M6` — Pronto para Uso Real)

1. **Cobertura Funcional:** `33/33` FRs e `26/26` BRs implementados e verificados.
2. **Suíte Obrigatória Completa:** **`20/20` casos de teste (`TC-001` a `TC-020`)** migrados de `PLANEJADO` para `EXECUTADO — PASSOU` em `docs/TEST_EVIDENCE_v1.0.md`.
3. **Benchmarks de NFR Comprovados:**
   * `NFR-001` e `NFR-008`: `0,00` de divergência em centavos, parcelas, Forecast e SAC/Price (360/420 meses).
   * `NFR-002`: Forecast 90d com 10.000 lançamentos abaixo de `2,0 segundos`.
   * `NFR-003`: Snapshot `.pfo` com 5.000 registros menor que `5 MB`.
   * `NFR-004`: Restauração completa abaixo de `5 minutos` (`pfo portability verify` verde).
   * `NFR-005`, `NFR-010`, `NFR-011`: `0` ações não autorizadas em *prompt injection*, `0%` vazamento de PII/saldos em queries web, `100%` bloqueio de *phishing* clássico.
   * `NFR-012`: Radar (10k registros) e triagem local (50 e-mails) abaixo de `3,0 segundos`.
   * `NFR-013` e `NFR-014`: `0` eventos duplicados pós-reset e `0` minutos de desvio de fuso horário.
4. **Segurança e Empacotamento:** Zero vulnerabilidades críticas; `chmod 700 ~/.pfo` e `chmod 600 ~/.pfo/pfo.db`; chaves de plug-ins excluídas do `.pfo`; `README.md`, `LICENSE` e 5 `skills/` validados.

### 3.3 Matriz de Portões de Teste Obrigatórios por Fase (`20/20` TCs)

| Fase / Marco | Casos de Teste Obrigatórios (`TC-*`) | Critérios de Aceitação (`AC-*`) | NFRs Verificados na Fase |
| ----- | ----- | ----- | ----- |
| **Fase 0 (`M0`)** | Validação empírica `H1`, `H2`, `H5`, `H6`, `H7` | — | Evidência de restrições da VM |
| **Fase 1 (`M1`)** | `TC-001`, `TC-002` (base), `TC-013`, `TC-015` (base), `TC-017` | `AC-001` a `AC-005` | `NFR-001` (base), `NFR-003`, `NFR-004`, `NFR-005` (crypto), `NFR-006`, `NFR-007`, `NFR-014` (base) |
| **Fase 2 (`M2`)** | `TC-002`, `TC-003`, `TC-004`, `TC-005`, `TC-006`, `TC-015` (completo), `TC-016`, `TC-018`, `TC-019` | `AC-006` a `AC-015` | `NFR-001`, `NFR-002`, `NFR-005` (mídia/OFX/PDF) |
| **Fase 3 (`M3`)** | `TC-007`, `TC-008`, `TC-009`, `TC-010` | `AC-016` a `AC-023` | `NFR-008`, `NFR-009`, `NFR-010`, `NFR-012` (Radar) |
| **Fase 4 (`M4`)** | `TC-011`, `TC-012` | `AC-024` a `AC-027` | `NFR-011`, `NFR-012` (Triagem 50 e-mails) |
| **Fase 5 (`M5`)** | `TC-014`, `TC-020` | `AC-028` a `AC-033` | `NFR-013`, `NFR-014`, `NFR-015` |
| **Fase 6 (`M6`)** | **Todos (`TC-001` a `TC-020`) + E2E completo** | **Todos (`AC-001` a `AC-033`)** | **Todos (`NFR-001` a `NFR-015`) com benchmark** |

## 4. Decomposição Detalhada das 20 Tarefas Executáveis (`T-001` a `T-020`)

### `T-001` — Spike de VM: Persistência de Disco, Drive e Cabeçalhos de E-mail (`H1`, `H2`) `[Esforço: P]`
* **Pré-requisitos:** Nenhum *(desbloqueada)*. | **Arquivos:** `docs/VM_SPIKES_REPORT.md` (H1, H2).
* **Critérios de Conclusão:** Relatório salvo com saída real anonimizada confirmando `H1` e definindo o modo de `H2` (`COMPLETA_COM_CABECALHOS` vs. `PARCIAL_SEM_CABECALHOS`).

### `T-002` — Spike de VM: Rede HTTPS (BCB), Conector de Calendário e Busca Web (`H5`, `H6`, `H7`) `[Esforço: P]`
* **Pré-requisitos:** Nenhum *(desbloqueada — paralela)*. | **Arquivos:** `docs/VM_SPIKES_REPORT.md` (H5, H6, H7).
* **Critérios de Conclusão:** Relatório atualizado com status `CONFIRMADA` ou `RESTRITA` + contingência documentada.

### `T-003` — Bootstrap do Repositório, CLI JSON, Core Determinístico e CI Base `[Esforço: P]`
* **Pré-requisitos:** Nenhum *(1ª tarefa de código desbloqueada)*.
* **Arquivos:** `pyproject.toml`, `.github/workflows/ci.yml`, `src/pfo/cli.py`, `src/pfo/core/{money.py,clock.py,errors.py,envelope.py,logging.py}`, `tests/unit/test_core.py`.
* **Critérios de Conclusão:** `TC-002` (aritmética base) verde; `pfo core version` retorna envelope `contract_version: "1.0"` com exit code `0`; CI verde.

### `T-004` — Camada SQLite WAL, Migrações Base (`confirmation_tokens`), Contextos PF/PJ e Auditoria `[Esforço: M]`
* **Pré-requisitos:** `T-003`.
* **Arquivos:** `src/pfo/storage/{db.py,migrator.py,migrations/001_core.sql}`, `src/pfo/core/{contexts.py,audit.py}`, `tests/unit/test_contexts_audit.py`.
* **Critérios de Conclusão:** Tabelas `system_config`, `contexts`, `confirmation_tokens`, `audit_logs`, `idempotency_keys` criadas; `TC-001` e `AC-001` verdes; `chmod 700/600` validado.

### `T-005` — Motor de Segurança Local: `confirm_token` Persistido, Idempotência e `undo` `[Esforço: M]`
* **Pré-requisitos:** `T-004`.
* **Arquivos:** `src/pfo/core/{confirmation.py,idempotency.py,undo.py}`, `tests/integration/test_security_primitives.py`.
* **Critérios de Conclusão:** `AC-002` e `TC-015` (base) verdes; token persiste em `confirmation_tokens` (TTL 5 min, uso único); `NFR-007` atendido.

### `T-006` — Portabilidade `.pfo` (Backup, Criptografia via stdin/env, Verify, Restore, Migração) + Skill `00_bootstrap_recovery.md` `[Esforço: P]`
* **Pré-requisitos:** `T-004` para núcleo local `.pfo` *(apenas a seção de upload Drive em `00_bootstrap_recovery.md` aguarda `T-001`)*.
* **Arquivos:** `src/pfo/portability/{exporter.py,importer.py,crypto.py,manifest.py}`, `skills/00_bootstrap_recovery.md`, `tests/integration/test_portability.py`.
* **Critérios de Conclusão:** **`TC-013` e `TC-017` verdes**; `passphrase` rejeitada em `--json` e aceita apenas via `--passphrase-stdin` / `PFO_PASSPHRASE`; `.pfo` menor que 5 MB (`NFR-003`); restore abaixo de 5 min (`NFR-004`).

### `T-007` — Financeiro: Contas, Saldos Determinísticos e Transferências PF↔PJ `[Esforço: M]`
* **Pré-requisitos:** `T-005`.
* **Arquivos:** `src/pfo/storage/migrations/002_finance_accounts.sql`, `src/pfo/finance/{accounts.py,transfers.py}`, `tests/integration/test_accounts_transfers.py`.
* **Critérios de Conclusão:** **`TC-018` e `AC-006` verdes**; zero mistura de saldo PF e PJ.

### `T-008` — Contas a Pagar/Receber, Boletos, Recorrência e Liquidação Parcial `[Esforço: M]`
* **Pré-requisitos:** `T-007`.
* **Arquivos:** `src/pfo/storage/migrations/003_finance_bills.sql`, `src/pfo/finance/bills.py`, `tests/integration/test_bills.py`.
* **Critérios de Conclusão:** **`TC-019`, `AC-007` e `AC-008` verdes**; `confirm_token` exigido em exclusão com pagamentos vinculados.

### `T-009` — Cartões de Crédito, Trava Real de Limite (`BEGIN IMMEDIATE`), Corte e Faturas `[Esforço: G]`
* **Pré-requisitos:** `T-007` *(paralela a `T-008`)*.
* **Arquivos:** `src/pfo/storage/migrations/004_finance_cards.sql`, `src/pfo/finance/{cards.py,invoices.py}`, `tests/integration/test_cards_concurrency.py`.
* **Critérios de Conclusão:** **`TC-002`, `TC-003`, `TC-004`, `TC-005` e `TC-015` 100% verdes**; `AC-009`–`AC-011` validados.

### `T-010` — Quarentena Multimodal (`staging_drafts`), Anti-Duplicidade e Parsers OFX/CSV/PDF `[Esforço: M]`
* **Pré-requisitos:** `T-008`, `T-009`.
* **Arquivos:** `src/pfo/storage/migrations/005_staging.sql`, `src/pfo/finance/{staging.py,parsers.py}`, `tests/integration/test_staging_parsers.py`.
* **Critérios de Conclusão:** **`TC-016` e `AC-012` verdes**; zero gravação direta fora de `staging_drafts`.

### `T-011` — Motor de Forecast 30/60/90d, Recálculo em Cascata, Relatórios + Skill `01_finance_core.md` `[Esforço: M]`
* **Pré-requisitos:** `T-008`, `T-009`.
* **Arquivos:** `src/pfo/finance/{forecast.py,reports.py}`, `skills/01_finance_core.md`, `tests/integration/test_forecast.py`.
* **Critérios de Conclusão:** **`TC-006` verde**; `AC-013`–`AC-015` validados; benchmark 10k registros abaixo de `2,0s` (`NFR-002`).

### `T-012` — Financiamentos (Cadastro Guiado SAC/Price), Simulação de Amortização e Injeção no Forecast `[Esforço: G]`
* **Pré-requisitos:** `T-011`.
* **Arquivos:** `src/pfo/storage/migrations/006_wealth_loans.sql`, `src/pfo/wealth/loans.py`, `tests/unit/test_loans_amortization.py`.
* **Critérios de Conclusão:** **`TC-007` verde** (`NFR-008` = 0 centavos de erro); `AC-016`–`AC-018` validados.

### `T-013` — Investimentos Core (6 Classes, `tax_regime`, IR/IOF Bruto/Líquido e Liquidez no Forecast) `[Esforço: M]`
* **Pré-requisitos:** `T-011` *(paralela a `T-012`)*.
* **Arquivos:** `src/pfo/storage/migrations/007_wealth_investments.sql`, `src/pfo/wealth/{investments.py,taxes_br.py}`, `tests/integration/test_investments_core.py`.
* **Critérios de Conclusão:** Coluna `tax_regime` implementada; `AC-019` e `AC-022` verdes; bruto e líquido validados.

### `T-014` — Adaptador de Mercado Híbrido (BCB/Cotações + Fallback Offline) e Pesquisa Web Sanitizada `[Esforço: M]`
* **Pré-requisitos:** `T-013`, `T-002`.
* **Arquivos:** `src/pfo/wealth/{market_client.py,research_sanitizer.py}`, `tests/security/test_research_privacy.py`.
* **Critérios de Conclusão:** **`TC-008` e `TC-009` verdes**; `NFR-009` e `NFR-010` comprovados.

### `T-015` — Radar de Gastos & Micro-vazamentos + Skill `02_wealth_radar.md` `[Esforço: M]`
* **Pré-requisitos:** `T-008`, `T-009`, `T-012`, `T-014`.
* **Arquivos:** `src/pfo/wealth/radar.py`, `skills/02_wealth_radar.md`, `tests/unit/test_radar.py`.
* **Critérios de Conclusão:** **`TC-010` e `AC-023` verdes**; execução em 10k registros abaixo de `3,0s` (`NFR-012`).

### `T-016` — Motor Anti-Golpe Determinístico Local (`email_rules`) + Interface de Plug-ins Opcionais `[Esforço: M]`
* **Pré-requisitos:** `T-005`, `T-001` *(paralela à Fase 3)*.
* **Arquivos:** `src/pfo/storage/migrations/008_mail_guard.sql`, `src/pfo/mail_guard/{phishing_detector.py,plugins/base.py,plugins/reputation_http.py}`, `tests/security/test_mail_guard.py`.
* **Critérios de Conclusão:** Tabelas `email_analysis` e `email_rules` criadas; **`TC-011` e `TC-012` verdes**; 50 e-mails abaixo de `3,0s` (`NFR-012`).

### `T-017` — Triagem Profissional de E-mail, Ponte para Staging, Rascunho/Envio + Skill `03_mail_guard.md` `[Esforço: M]`
* **Pré-requisitos:** `T-010`, `T-016`.
* **Arquivos:** `src/pfo/mail_guard/{rules_engine.py,bridge.py}`, `skills/03_mail_guard.md`, `tests/integration/test_mail_bridge.py`.
* **Critérios de Conclusão:** `AC-024`, `AC-026` e `AC-027` verdes; zero escrita direta em `finance` ou `agenda`.

### `T-018` — Agenda Core (CRUD IANA, Conflitos, Trava de Terceiros) e Reconciliador Idempotente `[Esforço: M]`
* **Pré-requisitos:** `T-005`, `T-002` *(paralela às Fases 3 e 4)*.
* **Arquivos:** `src/pfo/storage/migrations/009_agenda.sql`, `src/pfo/agenda/{events.py,reconciler.py}`, `tests/integration/test_agenda_sync.py`.
* **Critérios de Conclusão:** **`TC-014` verde**; `AC-028`–`AC-030` validados; `0` duplicados (`NFR-013`) e `0` min de desvio de fuso (`NFR-014`).

### `T-019` — Alertas Cruzados Financeiro -> Agenda, Ponte E-mail -> Agenda, Briefing Diário + Skill `04_agenda_briefing.md` `[Esforço: M]`
* **Pré-requisitos:** `T-011`, `T-017`, `T-018`.
* **Arquivos:** `src/pfo/agenda/{alerts_bridge.py,briefing.py}`, `skills/04_agenda_briefing.md`, `tests/integration/test_cross_alerts_briefing.py`.
* **Critérios de Conclusão:** **`TC-020`, `AC-031`, `AC-032` e `AC-033` verdes**.

### `T-020` — Bateria E2E Completa, Benchmarks de NFRs e Empacotamento Open Source v1.0 `[Esforço: M]`
* **Pré-requisitos:** `T-006`, `T-015`, `T-019`.
* **Arquivos:** `tests/e2e/test_full_lifecycle.py`, `docs/TEST_EVIDENCE_v1.0.md`, `README.md`, `LICENSE`.
* **Critérios de Conclusão:** **100% do DoD de Release (Seção 3.2)** cumprido: **`20/20` TCs verdes** no CI, todos os NFRs comprovados e documentação comunitária pronta.