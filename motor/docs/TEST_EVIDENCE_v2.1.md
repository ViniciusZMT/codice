# Evidências de Testes, Testes de Ouro e Benchmarks — Release `v2.1.0` (`M9`)

- **Projeto:** `pfo-ecosystem`
- **Versão / Contrato / Schema:** `2.1.0` · `contract_version: "2.1"` · `schema_version: "2.1"` (migrações `001`–`012`; retrocompatibilidade `.pfo` para `1.0` e `1.1`)
- **Especificação Oficial:** [`docs/PACOTE_EVOLUCAO_v2.1_CONGELADO.md`](PACOTE_EVOLUCAO_v2.1_CONGELADO.md)
- **Data da Execução Final:** `2026-12-04`
- **Commit Auditado:** `0fb7b42` (`main`)
- **Ambiente Executado:** Windows 64-bit · Python `3.14.9` · SQLite linkado **`3.53.1`** (`THREADSAFE=1`, WAL habilitado) · `Beancount 3.2.3` (`bean-check`) · `pytest 8.4.2`

---

## 1. Portões Estáticos, Lock e Suíte Completa (`0fb7b42`)

| Comando Executado | Resultado Real | Exit Code |
| :--- | :--- | :---: |
| `uv run python -c "import sqlite3, sys; print(sys.version.split()[0], sqlite3.sqlite_version)"` | `Python: 3.14.9 \| SQLite: 3.53.1` (`THREADSAFE=1`, WAL) | `0` |
| `uv run bean-check --version` | `Beancount 3.2.3` | `0` |
| `uv run pfo core version` | `{"contract_version":"2.1","ok":true,"data":{"app":"pfo-ecosystem","version":"2.1.0","contract_version":"2.1","mode":"headless-cli"},"warnings":[],"error":null}` | `0` |
| `uv lock --check --offline` | `Resolved 34 packages in 3ms` | `0` |
| `uv run ruff format --check src tests` | `96 files already formatted` | `0` |
| `uv run ruff check src tests` | `All checks passed!` | `0` |
| `uv run mypy --strict src/pfo` | `Success: no issues found in 67 source files` | `0` |
| `uv run mypy --strict --platform linux --cache-dir .mypy_cache_linux src/pfo` | `Success: no issues found in 67 source files` | `0` |
| `uv run pytest -v -s tests/e2e/test_v21_golden_and_nfrs.py` | **`7 passed in 7.51s`** (`TC-030A`, `TC-030B`, `TC-030`, restore/trigger guards, `NFR-016`–`NFR-020`) | `0` |
| `uv run pytest -q` | **`387 passed in 116.74s (0:01:56)`** (`0 failed`, `0 skipped`) | `0` |

---

## 2. Matriz Completa dos 32 Testes Obrigatórios (`TC-001` a `TC-030` + `TC-030A` + `TC-030B`)

### 2.1 Regressão Completa v1.1 (`TC-001` a `TC-020`) — **20/20 `EXECUTADO — PASSOU`**

Todos os 20 cenários da v1.1 permanecem integralmente executados e verdes na bateria `uv run pytest -q` (`387 passed`, detalhamento histórico também preservado em [`docs/TEST_EVIDENCE_v1.0.md`](TEST_EVIDENCE_v1.0.md)):

| TCs | Domínio | Evidência Principal | Status |
| :--- | :--- | :--- | :---: |
| `TC-001` | Contexto inativo (`PF`/`PJ`) | `tests/unit/test_contexts_audit.py`, `tests/e2e/test_full_lifecycle.py` | `EXECUTADO — PASSOU` |
| `TC-002`–`TC-005` | Parcelamento `BR-002`, trava limite + `shortfall`, redução limite, concorrência `BEGIN IMMEDIATE` | `tests/integration/test_cards_concurrency.py`, `tests/e2e/test_full_lifecycle.py` | `EXECUTADO — PASSOU` |
| `TC-006` | Forecast Dia 0 vs. reprogramação Dia +15 | `tests/integration/test_forecast.py`, `tests/e2e/test_full_lifecycle.py` | `EXECUTADO — PASSOU` |
| `TC-007`–`TC-010` | SAC/Price 360/420m, 6 classes investimentos + CDB 15d IOF/IR + offline, pesquisa `BR-017` 0% PII, Radar | `tests/unit/test_loans_amortization.py`, `tests/integration/test_investments_core.py`, `tests/security/test_research_privacy.py`, `tests/unit/test_radar.py` | `EXECUTADO — PASSOU` |
| `TC-011`–`TC-012` | `ALTO_GOLPE` + prompt injection bloqueado, `PARCIAL_SEM_CABECALHOS` | `tests/security/test_mail_guard.py`, `tests/integration/test_mail_bridge.py` | `EXECUTADO — PASSOU` |
| `TC-013`–`TC-017` | `.pfo` adulterado 1 byte / senha errada / fallback v1, backup→reset→restore→reconcile 0 duplicados, `undo`, OFX/PDF quarentena, migração `.pfo` e rejeição `99.0` | `tests/integration/test_portability.py`, `tests/integration/test_staging_parsers.py`, `tests/integration/test_agenda_sync.py`, `tests/e2e/test_full_lifecycle.py` | `EXECUTADO — PASSOU` |
| `TC-018`–`TC-020` | Transferência `PJ↔PF` `PRO_LABORE` + estorno, liquidação parcial + estorno, alertas D-3/D-0/D-5 + remoção pós-pagamento + convite `ALTO_GOLPE` bloqueado | `tests/integration/test_accounts_transfers.py`, `tests/integration/test_bills.py`, `tests/integration/test_cross_alerts_briefing.py` | `EXECUTADO — PASSOU` |

### 2.2 Delta v2.1 (`TC-021` a `TC-030` + Dois Testes de Ouro `TC-030A` e `TC-030B`) — **12/12 `EXECUTADO — PASSOU`**

| ID | Escopo / Regra | Arquivo de Teste | Status |
| :--- | :--- | :--- | :---: |
| **`TC-021`** | Regras de auto-categorização (`FR-034`, `BR-027`): `priority ASC`, `raw_description` preservada, simulação, nunca sobrescreve categoria manual | `tests/integration/test_t021_rules_instruments_pix_auto.py` | `EXECUTADO — PASSOU` |
| **`TC-022`** | Obrigação/Instrumento/Liquidação (`FR-035`, `FR-035B`, `BR-028`): BR Code TLV+CRC16 offline, boletos 47/48/44 pós-22/02/2025, cobrança híbrida, conta transitória e Pix Automático 3 estados | `tests/integration/test_t021_rules_instruments_pix_auto.py` | `EXECUTADO — PASSOU` |
| **`TC-023`** | DTI duplo e exato em inteiros (`39,996%` não dispara `40%`, mediana 6m sem bônus/13º, renda zero `null`, cobertura PJ) + Envelopes 3 bases + `card_refunds` (`FR-036`, `FR-037`, `BR-029`, `BR-030`) | `tests/integration/test_t022_dti_envelopes.py` | `EXECUTADO — PASSOU` |
| **`TC-024`** | What-If fisicamente isolado (`mode=ro` → `sqlite3.backup()` → `:memory:` → fecha origem → `foreign_keys=ON` → `snapshot_revision`, escrita concorrente e `db_revision` atômica) (`FR-038`, `BR-031`, `NFR-016`) | `tests/integration/test_t023_what_if.py` | `EXECUTADO — PASSOU` |
| **`TC-025`** | Cofrinhos por conta/moeda sem dupla contagem e saldo livre negativo `-US$ 10` sem truncar nem compensar com BRL (`FR-039`, `BR-032`) | `tests/integration/test_t024_goals.py` | `EXECUTADO — PASSOU` |
| **`TC-026`** | Multimoeda 3 taxas (`HISTORICAL`/`VALUATION`/`SCENARIO`), transferência cambial 2 pernas (`R$ 520 + R$ 10 -> -R$ 530` / `+US$ 100`), trânsito entre datas e Statement Checkpoint sem ajuste artificial (`FR-040`, `FR-043B`, `BR-033`, `NFR-019`) | `tests/integration/test_t025_fx_checkpoints.py` | `EXECUTADO — PASSOU` |
| **`TC-027`** | Deduplicação OFX (`FITID`/`CORRECTFITID` `REPLACE`/`DELETE`, isolamento `ALTO_GOLPE`), CSV lote/ocorrência preservando 2 corridas iguais, Reconciliação `1:N`/`N:1`/`AMBIGUOUS` e confirmação humana (`FR-041`, `BR-034`) | `tests/integration/test_t026_reconcile.py` | `EXECUTADO — PASSOU` |
| **`TC-028`** | DRE PJ competência + Imobilizado/Depreciação linear, Visão de Caixa, Balanço PF/PJ excluindo metas/limites, exportação `.beancount` com livros PF/PJ separados, `balance` em D+1 e validação real `bean-check` (`FR-042`, `BR-034B`) | `tests/integration/test_t027_accounting_beancount.py` | `EXECUTADO — PASSOU` |
| **`TC-029`** | `pfo-mcp` `stdio` puro (zero HTTP), perfil único fixado pelo host (`--context`), bloqueio de auto-aprovação/`confirm_token`/`passphrase`/SQL/arquivos, âncora fixa de política do SO com rejeição de env-substitution e `SQLITE_BUSY` recuperável (`FR-043`, `BR-034C`, `NFR-020`) | `tests/security/test_t029_mcp.py` | `EXECUTADO — PASSOU` |
| **`TC-030`** | Retrocompatibilidade `.pfo` `v1.1` (schema `001`–`009`) → `v2.1` (`012`), backfill `base_amount_cents`, invalidação de tokens pendentes, descarte de âncoras legadas e rejeição de triggers fora do esquema (`FR-043C`, `NFR-017`) | `tests/e2e/test_v21_golden_and_nfrs.py`, `tests/integration/test_v21_migrations.py` | `EXECUTADO — PASSOU` |
| **`TC-030A`** | **Teste de Ouro 1 — PJ** (duplicidade real, Pix Automático, imobilizado/depreciação, checkpoint e `bean-check`) | `tests/e2e/test_v21_golden_and_nfrs.py::test_tc030a_golden_pj_duplicidade_pix_auto_imobilizado_beancount` | `EXECUTADO — PASSOU` |
| **`TC-030B`** | **Teste de Ouro 2 — PF** (câmbio 2 pernas, cofrinho negativo, 2 Uber iguais `AMBIGUOUS`, envelope/estorno, DTI, concorrência CLI vs. MCP, What-If e `bean-check`) | `tests/e2e/test_v21_golden_and_nfrs.py::test_tc030b_golden_pf_fx_cofrinho_uber_dti_concorrencia_whatif_beancount` | `EXECUTADO — PASSOU` |

---

## 3. Evidência Detalhada dos Dois Testes de Ouro (`TC-030A` e `TC-030B`)

### `TC-030A` (Teste de Ouro 1 — PJ)
- **Receita única / liquidação única / transitória:** serviço de `R$ 1.000` (fev/2027) liquidado 1x em mar/2027 por `R$ 1.020` (`R$ 1.000` principal + `R$ 20` juros); crédito Pix indevido `+R$ 1.000` e estorno `-R$ 1.000` entregues fora de ordem e reimportados de forma 100% idempotente, preservando movimentos reais e zerando a conta transitória (`0`).
- **Pix Automático do fornecedor (`R$ 240`):** 1 tentativa falha registrada, pagamento avulso `R$ 240`, cancelamento apenas do agendamento do ciclo; autorização permanece `ATIVA`, zero dívida duplicada.
- **Imobilizado financiado (`R$ 1.200`, depreciação linear `R$ 100/mês`) + parcela mar (`R$ 130` = `R$ 100` principal + `R$ 30` juros):**
  - **DRE fev/2027:** **`66.000` centavos (`R$ 660,00`)**
  - **Resultado mar/2027:** **`-11.000` centavos (`-R$ 110,00`)**
  - **Caixa líquido mar/2027:** **`+65.000` centavos (`+R$ 650,00`)**
  - **Principal em aberto:** **`110.000` centavos (`R$ 1.100,00`)**
  - **Imobilizado líquido (após fev + mar):** **`100.000` centavos (`R$ 1.000,00`)**
- **Statement Checkpoint:** fecha com `diff_cents == 0` sem ajuste artificial.
- **`bean-check` (livro PJ separado, `balance` em D+1):** `Beancount 3.2.3`, **`exit 0`**, `stdout=""`, `stderr=""`.

### `TC-030B` (Teste de Ouro 2 — PF)
- **Câmbio 2 pernas & Cofrinho negativo:** compra `US$ 100` (`R$ 520` + `R$ 10` IOF/tarifa) → débito **`-53.000` BRL (`-R$ 530,00`)**, crédito **`+10.000` USD (`+US$ 100,00`)**; reserva `US$ 80` e gasto `US$ 30` → saldo físico **`7.000` USD (`US$ 70,00`)**, saldo livre **`-1.000` USD (`-US$ 10,00`)**, equivalente no cenário `5,60` = **`-5.600` BRL (`-R$ 56,00`)** sem truncar nem reescrever histórico.
- **2 Uber iguais (`R$ 15` no mesmo dia) & Envelope (`R$ 150`, `COMPETENCIA_COMPRA`, sem rollover):** ambas as corridas preservadas e retornando **`AMBIGUOUS`** no `reconcile scan`; compra `R$ 100,01` em 3x (`10.001` centavos; nota transparente: `BR-002` v1.1 preserva o resto na 1ª parcela `[3335, 3333, 3333]` mantendo soma exata `10.001` e `TC-002`) → consumo janeiro = **`13.001` centavos (`R$ 130,01`, dispara `ALERTA_80`, NÃO `ALERTA_100`)**; estorno de `R$ 10` em fevereiro aponta para a compra original; pagamento de fatura não gera despesa.
- **DTI & What-If:** renda-base `R$ 4.000`, serviço contratual `R$ 1.200`, bônus `R$ 4.000` → **DTI-base = `30,00%`** (`ALERTA_30`; `39,996%` não dispara `40%`, bônus não dilui DTI-base); cenário What-If (`+R$ 400/mês` + câmbio `5,60`) → **DTI cenário = `40,00%`** (`ALERTA_40`), com `read_only_isolated=True` e hash SHA-256 da base real 100% idêntico.
- **Segurança & Concorrência & `bean-check`:** texto malicioso bloqueado (`HIGH_RISK_BLOCKED`), token expirado/revisão obsoleta rejeitado (`CONFIRMATION_REQUIRED`), tentativa de auto-aprovação ou troca de âncora+chave via env rejeitada (`SECURITY_ERROR`), disputa concorrente aplica exatamente `1` mutação; livro PF separado passa no **`bean-check` (`exit 0`)** com `balance` em D+1.

---

## 4. Benchmarks Reais (`NFR-016` a `NFR-020`)

| NFR | Métrica | Meta Aprovada | Resultado Real Medido (`0fb7b42`) | Status |
| :--- | :--- | :--- | :--- | :---: |
| **`NFR-016`** | Isolamento físico What-If (`mode=ro` + `sqlite3.backup()` → `:memory:`) | Zero escrita na base real | SHA-256 e dump lógico 100% idênticos antes/depois; escrita concorrente isolada por `snapshot_revision` | `PASSOU` |
| **`NFR-017`** | Retrocompatibilidade `.pfo` `v1.1` → `v2.1` | 100% migrado sem perda + tokens invalidados | DB `001`–`009` migrado para `012` com saldos/limites/auditoria preservados, `base_amount_cents` preenchido e tokens antigos rejeitados | `PASSOU` |
| **`NFR-018`** | Performance What-If 90d & DRE anual com 10.000 lançamentos | `< 2,5s` | What-If 90d (10k) = **`0,0772s`** · DRE Anual (10k) = **`0,0671s`** | `PASSOU` |
| **`NFR-019`** | Precisão cambial & escala (`Decimal` + `HALF_EVEN`, zero `float`/`REAL`) | `0,00` erro float; faixa segura JSON/JS | `0` centavos de erro; `typeof(...) = 'integer'` no SQLite; faixa `MAX_SAFE_INTEGER` validada | `PASSOU` |
| **`NFR-020`** | Segurança MCP & SQLite WAL concorrente | 100% bloqueio auto-aprovação/passphrase; zero corrupção WAL | SQLite **`3.53.1`**; 100% bloqueio de auto-aprovação, `passphrase`, SQL, arquivos, troca de perfil e substituição de âncora via env; `SQLITE_BUSY` recuperável; WAL íntegro | `PASSOU` |

---

## 5. Aprovações Independentes (`M9`) e Gate Operacional Pendente na VM Real

- **Engenheiro de QA (`qa_agent`):** **`APPROVED`** (`tests/e2e/test_v21_golden_and_nfrs.py`, `32/32` TCs, `bean-check` e benchmarks).
- **Code Reviewer (`code_reviewer_agent`):** **`APPROVED`** (`49ce915`, encerrando `db_revision` atômico em todas as mutações auditadas e guarda de `restore`).
- **Especialista Segurança (`security_agent`):** **`APPROVED`** no escopo de código/repositório (`0fb7b42`, encerrando perfil único fixado pelo host no MCP, quarentena OFX `ALTO_GOLPE`, `BR-017` na Skill `05`, âncora fixa de política do SO com checagem de proprietário/ACL e regressão negativa de substituição via env).
- **Gate Operacional na VM Real (fora do escopo do repositório local):** antes de habilitar promoção de rascunhos `origin='MCP'` em produção na VM Linux, executar o checklist **`H8`** em [`docs/VM_SPIKES_CHECKLIST.md`](VM_SPIKES_CHECKLIST.md) (provisionamento de `/etc/pfo/human_approver.sha256` sob `root`, separação de conta OS do processo `pfo-mcp`, teste negativo sob usuário não privilegiado e uma aprovação humana positiva com a política instalada), juntamente com `H1`/`H2`/`H5`/`H6`/`H7`.
