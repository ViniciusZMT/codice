# Evidências de Testes, Teste de Ouro (`TC-040`) e Benchmarks — Release `v3.0.0` (`M12`)

- **Projeto:** `pfo-ecosystem`
- **Versão / Contrato / Schema:** `3.0.0` · `contract_version: "3.0"` · `schema_version: "3.0"` (17 migrações SQL `001`–`017`; retrocompatibilidade `.pfo` para `1.0`, `1.1`, `2.0`, `2.1` e `3.0`)
- **Especificação Oficial:** [`docs/PACOTE_EVOLUCAO_v3.0_CONGELADO.md`](PACOTE_EVOLUCAO_v3.0_CONGELADO.md)
- **Data da Execução Final:** `2026-12-04`
- **Commit Auditado:** `baf4bd9` (`main`)
- **Ambiente Executado:** Windows 64-bit · Python `3.14.9` · SQLite linkado **`3.53.1`** (`THREADSAFE=1`, WAL) · `Beancount 3.2.3` · `openpyxl 3.1.5` · `pytest 8.4.2`

---

## 1. Portões Estáticos, Lock e Suíte Completa (`baf4bd9`)

| Comando Executado | Resultado Real | Exit Code |
| :--- | :--- | :---: |
| `uv run python -c "import sqlite3, sys; print('Python:', sys.version.split()[0], '\| SQLite:', sqlite3.sqlite_version)"` | `Python: 3.14.9 \| SQLite: 3.53.1` | `0` |
| `uv run bean-check --version` | `Beancount 3.2.3` | `0` |
| `uv run pfo core version` | `{"contract_version":"3.0","ok":true,"data":{"app":"pfo-ecosystem","version":"3.0.0","contract_version":"3.0","mode":"headless-cli"},"warnings":[],"error":null}` | `0` |
| `uv lock --check --offline` | `Resolved 36 packages in 1ms` | `0` |
| `uv run ruff format --check src tests` | `123 files already formatted` | `0` |
| `uv run ruff check src tests` | `All checks passed!` | `0` |
| `uv run mypy --strict src/pfo` | `Success: no issues found in 82 source files` | `0` |
| `uv run mypy --strict --platform linux --cache-dir .mypy_cache_linux src/pfo` | `Success: no issues found in 82 source files` | `0` |
| `uv run pytest -v -s tests/e2e/test_v3_golden_tax.py` | **`3 passed in 6.27s`** (`TC-040`, `TC-039`, `NFR-021`–`NFR-025`) | `0` |
| `uv run pytest -q` | **`566 passed in 153.75s (0:02:33)`** (`0 failed`, `0 skipped`) | `0` |

---

## 2. Matriz Completa dos 40 Testes Obrigatórios (`TC-001` a `TC-040` + `TC-030A`/`TC-030B`)

### 2.1 Regressão Completa `v1.1` + `v2.1` (`TC-001` a `TC-030` + `TC-030A` + `TC-030B`) — **30/30 + 2/2 `EXECUTADO — PASSOU`**

Todos os cenários das releases `v1.1` (`TC-001`–`TC-020`) e `v2.1` (`TC-021`–`TC-030`, `TC-030A` PJ e `TC-030B` PF, incluindo `bean-check` real `exit 0` em PJ e PF) seguem integralmente verdes em `uv run pytest -q` (`566 passed`, detalhamento histórico preservado em [`docs/TEST_EVIDENCE_v1.0.md`](TEST_EVIDENCE_v1.0.md) e [`docs/TEST_EVIDENCE_v2.1.md`](TEST_EVIDENCE_v2.1.md)).

### 2.2 Delta `v3.0` (`TC-031` a `TC-040`) — **10/10 `EXECUTADO — PASSOU`**

| ID | Escopo / Regra | Arquivo de Teste | Status |
| :--- | :--- | :--- | :---: |
| **`TC-031`** | Alias `OLD3 -> NEW3`, 100 ações a R$ 2.000, split 2:1, bonificação 20 ações custo R$ 8 (`220` ações, custo total `216000` centavos), amortização FII e `REVERSAL` append-only (`FR-044`, `FR-045`, `BR-036`) | `tests/integration/test_t031_instruments_migration.py`, `tests/unit/test_ledger_events.py` | `EXECUTADO — PASSOU` |
| **`TC-032`** | Posição inicial sem comprovante fica `COST_UNKNOWN` (`cost_total_cents = None`, nunca `0`) + venda parcial 1/3 com baixa proporcional exata sobre custo total (`3333` e `6667`), 8 casas decimais e leilão de fração (`FR-045`, `BR-037`, `BR-038`) | `tests/unit/test_ledger_events.py` | `EXECUTADO — PASSOU` |
| **`TC-033`** | B3 XLSX zero-float lido diretamente do texto XML `<v>` (até 24 casas), CSV canônico/B3, COTAHIST 245 bytes local, SINACOR PDF com rateio exato + ponte `mail_guard` WEALTH e migração `.pfo` `v2.0`/`v2.1 -> v3.0` sem custo zero indevido (`FR-046`, `NFR-021`, `NFR-023`) | `tests/integration/test_t031_instruments_migration.py`, `tests/integration/test_t033_wealth_importers.py`, `tests/integration/test_t034_sinacor_mail_bridge.py` | `EXECUTADO — PASSOU` |
| **`TC-034`** | Vendas comuns R$ 25k no CPF em 2 corretoras, Day Trade parcial, JCP 2025 (`15%`) vs. 2026 (`17,5%` LC 224/2025), dividendos 2026 com flag `DRAFT_PENDING_REGULATION`, exclusão MP 1.303/2025, cestas segregadas (`SWING_ACTIONS`/`DAY_TRADE`/`FII`), IRRF separado e lotes RF/Tesouro + `OUT_OF_AUTO_TAX_SCOPE` (`FR-047`, `FR-048`, `FR-050`, `BR-040`, `BR-041`) | `tests/integration/test_t035_tax_rules.py`, `tests/integration/test_tax_engine.py`, `tests/integration/test_t037_fixed_income_lots.py` | `EXECUTADO — PASSOU` |
| **`TC-035`** | TWR `-1,00%` (carteira R$ 1.000 +10% + aporte R$ 9.000 + queda -10%), Max Drawdown unitizado `-10,00%`, `XIRR_AMBIGUOUS` (incluindo verificação global para raízes `0%` e `-99,999%`), volatilidade e benchmarks sem dupla contagem de proventos (`FR-051`) | `tests/integration/test_t038_performance_fgc.py` | `EXECUTADO — PASSOU` |
| **`TC-036`** | Monitor Real FGC por conglomerado: R$ 128k CDB + R$ 117k LCI + R$ 12k saldo elegível = `R$ 257k (+R$ 7k)` acima do teto ordinário + CDB R$ 225k a 12% a.a. cruzando R$ 250k no mês 12 + exposição conhecida CMN 5.279/2026 (`FR-052`, `BR-042`) | `tests/integration/test_t038_performance_fgc.py` | `EXECUTADO — PASSOU` |
| **`TC-037`** | IPS cadastrada pelo Titular (50%/35%/15%) sobre R$ 100k (65%/25%/10%) com aporte R$ 10k → exatamente **`R$ 6.750` Ações + `R$ 3.250` FIIs**, 0 vendas, 0 IR, 0 recomendação de ticker e excedente retido em `residual_cash_cents` (`FR-053`, `BR-035`) | `tests/unit/test_ips_rebalance.py` | `EXECUTADO — PASSOU` |
| **`TC-038`** | `asset_fundamentals_cache` isolado com `LPA = -2` → `GRAHAM_NA`, `DY = 850%` → `ANOMALY_CHECK_REQUIRED`, 5 lentes + custom isoladas por `context_id` (`PF<->PJ`), upgrade/restore convergente `016->017` e **0 bytes alterados** em ledger/fiscal (`FR-054`, `BR-043`, `NFR-025`) | `tests/security/test_t040_lenses_fundamentals.py` | `EXECUTADO — PASSOU` |
| **`TC-039`** | Auditoria de `skills/02_wealth_radar.md` e `skills/06_investments_pro.md` (`BR-017`, `BR-019`, `BR-035`, `BR-044`, CVM 19/20, `0` recomendações prescritivas) + `>= 20` queries do *Agent-as-Data-Feeder* com `0%` PII/saldos/cotas (`FR-054`, `BR-035`, `NFR-024`) | `tests/security/test_t040_lenses_fundamentals.py`, `tests/e2e/test_v3_golden_tax.py::test_tc039_skills_cvm_compliance_and_20_queries_privacy` | `EXECUTADO — PASSOU` |
| **`TC-040`** | **Teste de Ouro Obrigatório (`DEC-019`)** — execução 2x offline idêntica + Forecast/Agenda DARF `6015` + remoção de 1 documento retornando `PENDENTE`/`tax_due_cents = null` | `tests/e2e/test_v3_golden_tax.py::test_tc040_golden_tax_reproducible_and_pending_guard` | `EXECUTADO — PASSOU` |

---

## 3. Evidência do Teste de Ouro (`TC-040`) e Benchmarks Reais (`NFR-021`–`NFR-025`)

### Teste de Ouro `TC-040` (`tests/e2e/test_v3_golden_tax.py`)
- **Cenário sintético offline completo:** 2 corretoras (`custody_accounts` A e B) em `PF`, vendas comuns de ações > R$ 20k/CPF, Day Trade parcial no mesmo pregão/intermediário, bonificação com custo atribuído, venda de FII (20%), prejuízo anterior em `SWING_ACTIONS` (R$ 1.000), IRRF retido (2.300 centavos) controlado separadamente, provento anunciado (`R$ 450,00`) alimentando o Forecast e lembrete de DARF `6015` na Agenda.
- **Execução 2x em bancos independentes + re-fechamento idempotente:** **`status = "FECHADO"`**, **`darf_code = "6015"`**, **`tax_due_cents = 81.700` centavos (`R$ 817,00`)**, **`0` centavos de divergência**, cestas `loss_carryforward_buckets` idênticas, `irrf_credits_ledger` idêntico, Forecast com provento líquido incluído (`>= 45.000` centavos) e lembrete `darf_6015:2026-10` sincronizado na Agenda.
- **Remoção de 1 documento material (`evidence_ref = None` na bonificação):** reexecução devolve **`status = "PENDENTE"`**, **`tax_due_cents = null` (`None`)** (jamais `0`), `pending_reasons` explícito, **`0`** consumo em `SWING_ACTIONS` (R$ 1.000 preservado intacto) e `irrf_credits_ledger` (`0`), e **`0`** lembretes DARF `6015` na Agenda.
- **Imposição incondicional (`BR-039`):** CLI rejeita `require_evidence=false` com `VALIDATION_ERROR`.

### Benchmarks Reais (`NFR-021` a `NFR-025` em `baf4bd9`)

| NFR | Métrica | Meta Aprovada | Resultado Real Medido (`baf4bd9`) | Status |
| :--- | :--- | :--- | :--- | :---: |
| **`NFR-021`** | Reprodutibilidade `TC-040` (2x offline) & B3 XLSX zero-float | `0` centavos divergência; `0` conversões `float` | `0` centavos divergência (`81700 == 81700`); XLSX XML `<v>` preserva `0.12345678` e até 24 casas decimais sem `float` | `PASSOU` |
| **`NFR-022`** | Performance analítica com **5.000 eventos** | `< 3,0s` por operação | `rebuild_positions = 0,4494s` · `calculate_performance = 0,3369s` · `close_tax_month = 0,6559s` | `PASSOU` |
| **`NFR-023`** | Retrocompatibilidade `.pfo` `v2.0`/`v2.1` → `v3.0` | 100% migrado sem atribuir custo zero indevido | `KNOWN = 500000` preservado; posição sem histórico migrada como `COST_UNKNOWN` (`cost_total_cents = None`) | `PASSOU` |
| **`NFR-024`** | Compliance CVM 19/20 & privacidade em 20 queries | `0` recomendações prescritivas; `0%` PII/saldos | `0` recomendações prescritivas nas Skills `02`/`06`, Lentes e IPS; `0%` PII/saldos/cotas em `>= 20` queries | `PASSOU` |
| **`NFR-025`** | Isolamento físico de `asset_fundamentals_cache` | `0` bytes alterados no ledger/fiscal | SHA-256 canônico idêntico (`d533e49e54988f5112b4e00bb958213325411e16371496a73f9569693ad47358`) após alterar e expirar cache | `PASSOU` |

---

## 4. Nota Regulatória 2026 (`AUD-305`) e Aprovações Independentes (`M12`)

- **Flag `DRAFT_PENDING_REGULATION` (`AUD-305`):** A regra seed de retenção de 10% sobre dividendos/altas rendas > R$ 50.000/mês do mesmo pagador PJ em 2026 (`tax_rules_effective_from`, migração `014`) está marcada explicitamente com **`regulation_status = 'DRAFT_PENDING_REGULATION'`** (apenas informacional, não somada automaticamente ao DARF `6015`) até confirmação final pelo Titular. A MP 1.303/2025 foi explicitamente excluída; JCP 2025 (`15%`) vs. 2026 (`17,5%` LC 224/2025) e flags informacionais `DECRIPTO_INFO`/`VGBL_600K_INFO` estão ativas por vigência.
- **Engenheiro de QA (`qa_agent`):** **`APPROVED`** (`TC-001`–`TC-040` + `TC-030A`/`TC-030B`, `TC-040` e `NFR-021`–`NFR-025`).
- **Especialista Segurança (`security_agent`):** **`APPROVED`** no gate AppSec/CVM/Privacidade do código (`5559b28`, com recomendação atendida em `463d7dd`/`baf4bd9`).
- **Code Reviewer (`code_reviewer_agent`):** **`APPROVED`** (`baf4bd9`, com validação empírica de convergência `016->017` para ambas as variantes `eec10a4` e `5559b28`).
- **Pendências Exclusivas na VM Real:** Spikes externos `H1`/`H2`/`H5`/`H6`/`H7` e gate operacional de custódia de SO `H8` (`pfo-mcp` / `/etc/pfo/human_approver.sha256`) em [`docs/VM_SPIKES_CHECKLIST.md`](VM_SPIKES_CHECKLIST.md).
