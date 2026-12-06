# Pacote Final de Auditoria e AI Handoff — Ecossistema Pessoal AI-Native (Headless)

| Metadado | Valor |
| ----- | ----- |
| **Versão** | `v1.1` (Alinhada integralmente às versões `v1.1` do Pacote Técnico e do Roadmap) |
| **Status** | **APROVADO E CONGELADO (Marco Final Encerrado)** |
| **Data de Congelamento** | 2026-12-03 |
| **Conjunto Oficial (Sem Contradições)** | `PRD_v1.0_CONGELADO.md`, `PACOTE_TECNICO_v1.1_CONGELADO.md`, `ROADMAP_v1.1_CONGELADO.md`, `PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md` |
| **Estado de Implementação** | **0% — NÃO INICIADA** (Pronto para arranque imediato em `T-003` + Spikes `T-001`/`T-002`) |

# PARTE 1 — `AUDIT.md` (Resumo da Auditoria e Rechecagem)

> **Transparência Metodológica:** A auditoria cruzada foi conduzida por meio de quatro perspectivas simuladas (*Produto*, *Arquitetura*, *Segurança/Qualidade* e *Executor*). Todos os 11 achados (`AUD-001` a `AUD-011`) foram **incorporados diretamente** no `PACOTE_TECNICO_v1.1_CONGELADO.md` e no `ROADMAP_v1.1_CONGELADO.md`, eliminando qualquer necessidade de errata.

* **Bloqueadores abertos:** `0` (`AUD-010` — `confirmation_tokens` e `AUD-011` — `passphrase` apenas via stdin/env — já incorporados na v1.1).
* **Lacunas de esquema/contrato:** `0` (`investments.tax_regime`, `email_rules` e CLI canônica `kebab-case` já incorporados na v1.1).
* **Cobertura de testes obrigatórios:** `20/20` (`TC-001` a `TC-020` já integrados na v1.1, em estado `PLANEJADO`).
* **Ciclos no DAG / IDs órfãos / Decisões pendentes:** `0`.

# PARTE 2 — `TRACEABILITY.md` (Matriz Completa de Rastreabilidade)

## 2.1 Requisito → História → Tarefa → Teste Obrigatório

| Requisitos | História(s) | Tarefa(s) | Testes Obrigatórios (`PLANEJADO`) |
| ----- | ----- | ----- | ----- |
| **FR-001** (Setup, PF/PJ) | US-001, US-003 | T-004 | TC-001 |
| **FR-002** (CRUD, Auditoria, Undo) | US-003 | T-004, T-005 | TC-015 |
| **FR-003, FR-004** (Backup, Bootstrap) | US-001 | T-001, T-006 | TC-013 |
| **FR-005** (Migração entre agentes) | US-002 | T-006 | TC-017 |
| **FR-006** (Contas e PF↔PJ) | US-003 | T-007 | TC-018 |
| **FR-007, FR-008** (Boletos, Liquidação) | US-004 | T-008 | TC-019 |
| **FR-009, FR-010, FR-011** (Cartões, Trava, Faturas) | US-005 | T-009 | TC-002, TC-003, TC-004, TC-005, TC-015 |
| **FR-012** (Staging Multimodal, OFX/CSV/PDF) | US-006 | T-010 | TC-016 |
| **FR-013, FR-014, FR-015** (Forecast 30/60/90d, Cascata) | US-004, US-007 | T-011 | TC-006, TC-015, T-020 (`NFR-002`) |
| **FR-016, FR-017, FR-018** (Financiamentos SAC/Price) | US-008, US-009 | T-012 | TC-007 |
| **FR-019, FR-020, FR-022** (Investimentos 6 classes, IR/IOF, Liquidez) | US-010 | T-013, T-014 | TC-008 |
| **FR-021** (Pesquisa Web Sanitizada) | US-011 | T-014 | TC-009 |
| **FR-023** (Radar de Micro-vazamentos) | US-012 | T-015 | TC-010 |
| **FR-024, FR-025, FR-026, FR-027** (E-mail, Anti-Golpe, Ponte, Envio) | US-013, US-014 | T-016, T-017 | TC-011, TC-012 |
| **FR-028, FR-029, FR-030** (Agenda CRUD, Sync, Conflitos) | US-015 | T-018 | TC-014 |
| **FR-031, FR-032, FR-033** (Alertas Cruzados, Ponte Agenda, Briefing) | US-016, US-017 | T-019 | TC-020 |

## 2.2 Superfície de Interação (`Skill` → Contrato Canônico CLI `kebab-case`)

| Skill (`skills/`) | Comandos Canônicos CLI |
| ----- | ----- |
| **`00_bootstrap_recovery.md`** | `pfo core init`, `pfo core health`, `pfo core audit`, `pfo core undo`, `pfo portability backup`, `pfo portability verify`, `pfo portability restore`, `pfo portability export`, `pfo portability import` |
| **`01_finance_core.md`** | `pfo finance account {create,list,update,delete}`, `pfo finance transfer create`, `pfo finance bill {create,list,update,delete,pay,reschedule}`, `pfo finance card {create,limit-update,limit-status,delete}`, `pfo finance card purchase {create,update,delete}`, `pfo finance card invoice {list,pay}`, `pfo staging {create,list,approve,reject}`, `pfo finance import {ofx,csv,pdf}`, `pfo finance forecast`, `pfo finance report summary` |
| **`02_wealth_radar.md`** | `pfo wealth loan {create,list,update,delete,simulate-amortization,apply-amortization}`, `pfo wealth investment {create,move,list,update,delete,summary,research-payload}`, `pfo wealth market sync`, `pfo wealth radar scan` |
| **`03_mail_guard.md`** | `pfo mail analyze`, `pfo mail triage-batch`, `pfo mail rules {add,list,delete}`, `pfo mail draft-send-preview` |
| **`04_agenda_briefing.md`** | `pfo agenda event {create,list,update,delete}`, `pfo agenda reconcile`, `pfo agenda sync-alerts`, `pfo agenda briefing` |

# PARTE 3 — `AGENTS.md` (Diretrizes Operacionais para Agentes Desenvolvedores)

## 3.1 Ordem Obrigatória de Leitura Antes de Codificar

1. `PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md` (este documento — status, regras e tarefa inicial).
2. `PRD_v1.0_CONGELADO.md` (requisitos e regras de negócio aplicáveis à tarefa).
3. `PACOTE_TECNICO_v1.1_CONGELADO.md` (esquema SQL, contratos CLI `kebab-case` e segurança).
4. `ROADMAP_v1.1_CONGELADO.md` (escopo, arquivos, passos e DoD da tarefa).

## 3.2 Limites Invioláveis (Hard Rules)

* **Zero Float para Dinheiro:** Todo valor monetário usa `int` em centavos (`*_cents`); taxas percentuais usam `Decimal` exato.
* **Zero Front-End / Zero Daemon:** Proibido criar servidor HTTP, interface web ou processo persistente em background (`ADR-001`).
* **Zero Escrita Direta de Fontes Externas:** E-mails, fotos, áudios, OFX, CSV e PDF gravam exclusivamente em `staging_drafts` (`ADR-003`).
* **Zero Segredo em CLI ou Logs:** Frase-secreta `.pfo` entra exclusivamente via `--passphrase-stdin` ou `PFO_PASSPHRASE`. Chaves de plug-ins externos ficam em arquivo local `0600` e **nunca** entram no `.pfo`.
* **Zero Cálculo no LLM:** Todas as *Skills* devem proibir o assistente de calcular saldos, faturas, juros ou Forecast fora da CLI (`BR-010`).
* **Aderência Estrita ao Escopo:** Implementar somente os arquivos e requisitos da tarefa ativa; não antecipar Fase 2 (Open Finance, Pix, Gateway WhatsApp).

## 3.3 Política de TDD e Condições de Parada (Stop & Ask)

* Escrever testes **antes** da implementação nos motores determinísticos.
* Uma tarefa só é `CONCLUÍDA` com `ruff check`, `ruff format --check`, `mypy --strict` e `pytest` (`0 failed`) verdes com saída real registrada.
* **Parar e perguntar ao Titular** se: (1) faltar Python 3.11+ ou SQLite WAL; (2) `T-001`/`T-002` revelarem bloqueio não mitigado; (3) qualquer cálculo apresentar divergência maior que `0` centavos; (4) surgir conflito de produto.

# PARTE 4 — `AI_HANDOFF.md` (Guia de Transferência para Execução)

* **Primeira Tarefa Desbloqueada para Agente de Código:** **`T-003`** (*Bootstrap do Repositório, CLI JSON, Core Determinístico e CI Base*).
* **Em paralelo (Titular na VM real):** **`T-001`** e **`T-002`** (Spikes das hipóteses `H1`, `H2`, `H5`, `H6` e `H7`).
* **Checklist de Arranque em `T-003`:** Confirmar `python3 --version` (3.11+), escolher gerenciador (`uv`, `poetry` ou `pip` + `venv`) e fixar lockfile (`pydantic` v2, `httpx`, `cryptography`, `argon2-cffi`, `pypdf`, `pytest`, `ruff`, `mypy`).
* **Template Obrigatório de Relatório ao Finalizar Cada Tarefa (`T-XXX`):**
  1. **Tarefa:** ID e status (`CONCLUÍDA` / `BLOQUEADA`).
  2. **Arquivos criados/alterados:** caminhos exatos.
  3. **Testes executados:** comando rodado + resultado real (`X passed, 0 failed`) + IDs `TC-*` cobertos.
  4. **Qualidade estática:** resultado de `ruff` e `mypy --strict`.
  5. **Desvios/Riscos:** observações do ambiente.
  6. **Próxima tarefa desbloqueada:** ID conforme DAG do `ROADMAP_v1.1_CONGELADO.md`.

# PARTE 5 — `PROJECT_STATUS.md` e `MANIFEST.md`

## 5.1 Estado Oficial (2026-12-03)

* **Planejamento, Arquitetura, Roadmap e Auditoria:** **100% APROVADO E CONGELADO (0 bloqueadores)**.
* **Implementação (`src/pfo/`, `skills/`, `tests/`):** **0% (NÃO INICIADA)**.
* **Suíte Obrigatória (`TC-001` a `TC-020`):** **0/20 EXECUTADOS (`PLANEJADO`)**.
* **Prontidão para Produção:** **NÃO PRONTO** (condicionado ao fechamento de `M6`).

## 5.2 Inventário Oficial (Substitua quaisquer versões `v1.0` antigas pelas `v1.1` abaixo)

| Arquivo Oficial em `docs/` | Versão Vigente | Status |
| ----- | ----- | ----- |
| `docs/PRD_v1.0_CONGELADO.md` | `1.0` | **Vigente e Congelado** (sem alterações na auditoria) |
| `docs/PACOTE_TECNICO_v1.1_CONGELADO.md` | `1.1` | **Vigente e Congelado** (substitui `v1.0`) |
| `docs/ROADMAP_v1.1_CONGELADO.md` | `1.1` | **Vigente e Congelado** (substitui `v1.0`) |
| `docs/PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md` | `1.1` | **Vigente e Congelado** (substitui `v1.0`) |