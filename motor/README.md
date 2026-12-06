# pfo-ecosystem

**Ecossistema Pessoal AI-Native (Headless), versão `5.0.0`** — núcleo determinístico em Python 3.11+ com CLI JSON (`contract_version: "5.0"`), 28 ferramentas no `pfo-mcp` via `stdio`, SQLite WAL (19 migrações, esquema `5.0`) e oito skills. Reúne finanças PF/PJ, contabilidade, investimentos, portabilidade criptografada `.pfo`, e-mail blindado e o assistente v5 com agenda local, captura em lote e briefing.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Mode](https://img.shields.io/badge/architecture-headless%20CLI%20JSON-informational)

---

## Estado Atual do Projeto

> **Release `v5.0.0` — `M16` a `M18` (`T-058`–`T-066`) concluída e aprovada.** O código em `fd08c02` recebeu aprovação unânime de QA, Code Reviewer e Segurança, com gate integral final verde (**`990 passed`**, `0 failed`, `0 skipped`) e tag local `v5.0.0` (sem `git push`).
> - **Agenda local:** verifique conflitos e folgas com `pfo agenda check-slot` antes de criar. As margens padrão são 15 min online e 45 min presencial. Dados de calendários externos entram só como JSON efêmero do host, sem OAuth, SDKs ou rede no assistente v5.
> - **Financeiro e briefing:** `pfo finance quick-batch` exige chave de idempotência e, via MCP, cria somente rascunhos para aprovação humana. `pfo assistant briefing` agrega agenda, conflitos, contas, alertas de e-mail e pendências. A [skill Zero Textão](skills/06_assistant_ops.md) descreve os fluxos e exemplos.
> - **Qualidade:** **`990 passed`** (`0 failed`, `0 skipped`) no gate integral final de `v5.0.0`, incluindo `TC-001`–`TC-060B`, os 2 Testes de Ouro (`TC-060A` e `TC-060B`) e `NFR-021` (`p95 <= 82.36ms < 150ms`). Consulte as [evidências v5.0](docs/TEST_EVIDENCE_v5.0.md).

### Histórico da release v4.0.0

> **Release `v4.0.0` — Fases 1–15 Completas (Marcos `M1`–`M15` aprovados em auditoria independente):**
> - **Implementado e validado (`T-003` a `T-057` + Hardening `M15`):** núcleo `core`, `storage` (18 migrações SQL `001`–`018`), `portability` (retrocompatível `1.0`–`4.0`, sem blobs/cursores/tokens/corpos no `.pfo`), `finance`, `accounting` (DRE PJ, balanço PF/PJ e `.beancount` validado por `bean-check`), `wealth` v3.0, **`mail_guard` Pro v4.0** (blobs SHA-256 fora do SQLite com trava por raiz, streaming `.eml`/`.mbox` >500 MB, DKIM sem `l=` parcial + DMARC RFC 9989 + IDN UTS 39, `sandbox_worker` descartável anti-XXE/zip-bomb/ICS inerte, `MailConnector` Gmail `historyId`, CNPJ alfanumérico 2026 + extratores BR, cruzamento de beneficiário em 3 fontes, `mail_doc_conflicts`, `unlock-pdf` via `stdin` sem disco, DTE `verify-official-portal`, supressão local sem HTTP POST, 4 eixos independentes sem score único, DLP PF↔PJ + segredos, `confirm_token` vinculado a `canonical_hash`, `mail_outbox` persistida com `outcome-unknown`/`manual_only` e retenção `purge-expired`), `agenda`, wrapper `pfo-mcp` via `stdio` (**22 tools**, bloqueio `UNLOCK_PDF_MCP_BLOCKED` e política anti-bypass `NFR-041`), **7 *Skills*** em `skills/` e evidências em [`docs/TEST_EVIDENCE_v4.0.md`](docs/TEST_EVIDENCE_v4.0.md).
> - **Qualidade e auditoria independente (`APPROVED` por QA, Code Reviewer e Segurança em `fb16dac`):** **`832 passed`** (`0 failed`, `0 skipped`), **`TC-001`–`TC-050B`** (incluindo os 2 Testes de Ouro **`TC-050A`** e **`TC-050B`**), `bean-check` (`Beancount 3.2.3`) `exit 0`, `ruff` limpo (`178` arquivos) e `mypy --strict src/pfo` com `0` erros em `100` arquivos (Windows e `--platform linux`).
> - **Pendente apenas na VM real do Titular (`M0` / `H8` / host):** validação empírica dos conectores externos (`H1`, `H2`, `H5`, `H6`, `H7`), custódia de SO `H8` ([`docs/VM_SPIKES_CHECKLIST.md`](docs/VM_SPIKES_CHECKLIST.md)), desabilitação no host de conectores nativos de e-mail fora do `pfo-mcp` (`NFR-041`), confinamento OS do sandbox e confirmação regulatória final de dividendos/altas rendas 2026 (`DRAFT_PENDING_REGULATION`).

---

## Arquitetura Headless

O `pfo-ecosystem` foi desenhado para operar **100% sem interface gráfica, servidor HTTP ou daemon em background** (`ADR-001`). Toda interação ocorre via comandos CLI determinísticos `pfo <domínio> <ação> --json '<payload>'` retornando um único envelope JSON em `stdout`:

```json
{
  "contract_version": "5.0",
  "ok": true,
  "data": {},
  "warnings": [],
  "error": null
}
```

### Pilares Arquiteturais
- **Persistência SQLite WAL (`ADR-002`):** banco local único (`~/.pfo/pfo.db` por padrão, configurável por `PFO_HOME`, `PFO_DB_PATH` ou `--db`), `PRAGMA foreign_keys = ON`, `journal_mode = WAL`, transações atômicas (`BEGIN IMMEDIATE`), blobs `mail_guard` segregados fora do SQLite (`blobs/<profile_id>/<aa>/<bb>/<sha256>`) e 19 migrações SQL (`src/pfo/storage/migrations/001_core.sql` a `019_assistant_v5.sql`).
- **Isolamento Estrito `PF` / `PJ` (`BR-001`, `BR-011`):** contextos independentes com bloqueio determinístico quando inativos (`CONTEXT_INACTIVE`) e registro explícito de natureza em transferências `PF↔PJ`.
- **Segurança de Mutação (`T-005`):** ações destrutivas ou sensíveis exigem `--confirm-token` persistido em `confirmation_tokens` (uso único e TTL), ações financeiras críticas exigem `--idempotency-key`, e mutações gravam trilha em `audit_logs` com suporte a `pfo core undo`.
- **Quarentena Multimodal (`ADR-003`):** entradas externas (OFX, CSV, PDF, e-mails, áudio/foto via assistente) gravam exclusivamente em `staging_drafts` (`PENDENTE_CONFIRMACAO`), exigindo revisão e aprovação explícita antes de promover para tabelas definitivas.
- **Códigos de Saída Determinísticos:**

| Código de Erro | Exit Code | Significado |
| --- | --- | --- |
| *(sucesso)* | `0` | Operação concluída (`ok: true`) |
| `INTERNAL_ERROR` | `1` | Erro inesperado |
| `VALIDATION_ERROR` | `2` | Payload, flag ou formato inválido |
| `CONTEXT_INACTIVE` | `3` | Contexto `PF` ou `PJ` desativado |
| `LIMITE_INSUFICIENTE` | `4` | Trava bloqueante de limite de cartão |
| `AMBIGUOUS_TARGET` | `5` | Múltiplos alvos correspondentes |
| `CONFIRMATION_REQUIRED` | `6` | Exige confirmação explícita com `--confirm-token` |
| `HIGH_RISK_BLOCKED` | `7` | Bloqueio anti-golpe (`ALTO_GOLPE`) |
| `SCHEDULE_CONFLICT` | `8` | Conflito de horário na agenda |
| `NOT_FOUND` | `9` | Registro não encontrado |
| `SECURITY_ERROR` | `10` | Violação de segurança (ex.: `passphrase` em `--json`/CLI) |
| `INTEGRITY_ERROR` | `11` | Falha de checksum/assinatura/descriptografia `.pfo` |

---

## Pré-requisitos e Instalação na VM do Assistente

### Pré-requisitos
- **Python 3.11+** (`python3 --version`)
- **SQLite com suporte a WAL** (embutido no Python 3.11+)
- **Git** (para clonar o repositório)
- **Permissões POSIX locais:** o diretório `~/.pfo` é criado automaticamente com `chmod 700` e o banco `~/.pfo/pfo.db` com `chmod 600`.

### Opção 1 — Instalação via `uv` (Recomendada)

```bash
git clone <URL_DO_REPOSITORIO> pfo-ecosystem
cd pfo-ecosystem
uv sync --extra dev
uv run pfo core version
```

Para executar apenas dependências de produção na VM do assistente:

```bash
uv sync --no-dev
uv run pfo core version
```

### Opção 2 — Instalação via `pip` + `venv`

```bash
git clone <URL_DO_REPOSITORIO> pfo-ecosystem
cd pfo-ecosystem
python3 -m venv ~/.pfo/venv
source ~/.pfo/venv/bin/activate   # No Windows PowerShell: ~\.pfo\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e .                  # Ou: pip install -e ".[dev]" para incluir pytest, ruff e mypy
pfo core version
```

### Variáveis de Ambiente Suportadas
- `PFO_HOME`: sobrescreve o diretório base padrão (`~/.pfo`).
- `PFO_DB_PATH`: sobrescreve o caminho completo do arquivo SQLite (`pfo.db`).
- `PFO_PASSPHRASE`: entrega efêmera da frase-secreta para arquivos `.pfo` (alternativa ao `--passphrase-stdin`; **nunca** salve em arquivo versionado ou passe via `--json`).

---

## Quickstart (`pfo core init`)

Inicialize os contextos `PF` e `PJ` com fuso horário IANA explícito e verifique a saúde do ambiente:

```bash
pfo core init --json '{"contexts":["PF","PJ"],"timezone":"America/Sao_Paulo"}'
pfo core health
```

Auditoria e reversão determinística:

```bash
pfo core audit --json '{"limit":10}'
pfo core undo --json '{"audit_id":"aud_..."}'
```

---

## Segurança e Portabilidade `.pfo`

Os backups utilizam o contêiner autenticado `PFO1` (`src/pfo/portability/`), empacotando o snapshot consistente do banco, manifesto com checksums e retenção configurável (`keep_last`). Quando `encrypt: true` (padrão recomendado), o conteúdo é cifrado com **AES-256-GCM** e chave derivada via **Argon2id** (`time_cost=2`, `64 MiB`, `parallelism=2`, `salt` de 16 bytes e `nonce` de 12 bytes com header autenticado como AAD).

> **Regra de Segurança (`AUD-011`):** A CLI **rejeita** (`SECURITY_ERROR`, exit code `10`) qualquer tentativa de passar `passphrase` ou `password` em `--json` ou flags de linha de comando. Use exclusivamente `--passphrase-stdin` ou a variável efêmera `PFO_PASSPHRASE`. Chaves de plug-ins externos opcionais ficam em arquivo local `0600` e **nunca** entram no `.pfo`.

### Exemplos Seguros de Backup, Verificação e Restauração

Via `--passphrase-stdin` (pipe):

```bash
# Backup criptografado com retenção dos últimos 5 snapshots
printf '%s' "$PFO_PASSPHRASE" | pfo portability backup \
  --json '{"output_path":"~/.pfo/backups/snap.pfo","encrypt":true,"keep_last":5}' \
  --passphrase-stdin

# Verificação de integridade e descriptografia sem alterar o banco local
printf '%s' "$PFO_PASSPHRASE" | pfo portability verify \
  --json '{"input_path":"~/.pfo/backups/snap.pfo"}' \
  --passphrase-stdin

# Restauração com fallback automático para snapshot anterior se o mais recente falhar
printf '%s' "$PFO_PASSPHRASE" | pfo portability restore \
  --json '{"candidate_paths":["~/.pfo/backups/snap_v2.pfo","~/.pfo/backups/snap_v1.pfo"]}' \
  --passphrase-stdin
```

Via variável efêmera `PFO_PASSPHRASE` (útil também na migração entre assistentes):

```bash
PFO_PASSPHRASE='SuaFraseForteAqui' pfo portability export \
  --json '{"output_path":"migracao.pfo","encrypt":true}'

PFO_PASSPHRASE='SuaFraseForteAqui' pfo portability import \
  --json '{"input_path":"migracao.pfo"}'
```

---

## Visão dos Módulos e 8 *Skills*

Cada módulo possui regras determinísticas em `src/pfo/` e um manual operacional correspondente em `skills/` para orientar o assistente de IA sem alucinações numéricas:

| Domínio / Módulo | Código em `src/pfo/` | Skill Operacional | Responsabilidade Principal |
| --- | --- | --- | --- |
| **Core & Portabilidade** | `core/`, `storage/`, `portability/` | [`skills/00_bootstrap_recovery.md`](skills/00_bootstrap_recovery.md) | Inicialização, healthcheck, auditoria, `undo`, `confirmation_tokens`, idempotência, `db_revision`, backup/restore `.pfo` (esquemas suportados de `1.0` a `5.0`) e recuperação pós-reset (`< 5 min`). |
| **Financeiro Core & v2.1** | `finance/` (`accounts`, `transfers`, `bills`, `cards`, `invoices`, `staging`, `parsers`, `forecast`, `reports`, `rules`, `instruments`, `pix_auto`, `dti`, `envelopes`, `goals`, `fx`, `checkpoints`, `reconcile`) | [`skills/01_finance_core.md`](skills/01_finance_core.md) | Contas `PF`/`PJ`, regras, BR Code TLV/CRC16, boletos pós-22/02/2025, Pix Automático 3 estados, DTI exato, envelopes 3 bases, cofrinhos multimoeda com saldo livre negativo, câmbio 3 taxas/2 pernas, Statement Checkpoint, reconciliação `1:N`/`N:1`/`AMBIGUOUS` e Forecast 30/60/90d (incluindo proventos anunciados). |
| **Inteligência Patrimonial & Radar** | `wealth/` (`loans`, `investments`, `taxes_br`, `market_client`, `research_sanitizer`, `radar`) | [`skills/02_wealth_radar.md`](skills/02_wealth_radar.md) | Financiamentos SAC/Price com simulação não destrutiva, investimentos legados, sync BCB com fallback offline, pesquisa web sanitizada (`BR-017`) e Radar de micro-vazamentos. |
| **E-mail Blindado Pro v4.0** | `mail_guard/` (`blob_store`, `ingestion`, `auth_verifier`, `sandbox_worker`, `connectors/*`, `cnpj`, `extractors`, `reconciler`, `conflicts`, `pdf_unlock`, `dte_classifier`, `suppression`, `trust_axes`, `outbound_guard`, `outbox`, `phishing_detector`, `rules_engine`, `bridge`) | [`skills/03_mail_guard.md`](skills/03_mail_guard.md) | 4 eixos independentes sem score único, DKIM/RFC 9989/UTS 39, worker descartável, streaming `.eml`/`.mbox`, CNPJ alfanumérico 2026, 3 fontes de beneficiários, conflitos, `unlock-pdf` local, DTE sem ciência automática, supressão local RFC 8058, DLP PF↔PJ, `confirm_token` vinculado, Outbox persistida e política `NFR-041`. |
| **Agenda Sincronizada & Briefing** | `agenda/` (`events`, `reconciler`, `alerts_bridge`, `briefing`) | [`skills/04_agenda_briefing.md`](skills/04_agenda_briefing.md) | Compromissos com fuso IANA explícito, trava de conflitos/terceiros, reconciliação idempotente com Google Calendar/Outlook, alertas financeiros/DARF `6015`/vencimentos RF e Briefing Diário/Semanal. |
| **What-If, Contabilidade, Beancount & MCP** | `finance/what_if.py`, `accounting/` (`fixed_assets`, `reports`, `beancount_exporter`), `mcp/server.py` | [`skills/05_accounting_whatif.md`](skills/05_accounting_whatif.md) | What-If fisicamente isolado (`mode=ro` → `:memory:`), DRE PJ com imobilizado/depreciação, visão de caixa, balanço PF/PJ, exportador `.beancount` validado por `bean-check` e wrapper `pfo-mcp` via `stdio` endurecido. |
| **Investimentos Pro v3.0 (CVM 19/20)** | `wealth/` (`instruments`, `ledger`, `importers/*`, `tax_rules`, `tax_engine`, `fixed_income_lots`, `performance`, `fgc`, `ips`, `fundamentals_cache`, `lenses`) | [`skills/06_investments_pro.md`](skills/06_investments_pro.md) | Catálogo/aliases, ledger append-only, importadores B3 XLSX zero-float / COTAHIST / SINACOR PDF, Pré-DARF PF versionado (`PENDENTE`/`null`), lotes RF + `OUT_OF_AUTO_TAX_SCOPE`, TWR/XIRR/Benchmarks, Monitor Real FGC, IPS por aporte e Lentes Matemáticas CVM 19/20 em cache isolado. |
| **Assistente Operacional v5.0** | `agenda/` (`models`, `service`), `assistant/` (`quick_batch`, `briefing`) | [`skills/06_assistant_ops.md`](skills/06_assistant_ops.md) | Agenda local determinística, captura de despesas em lote, briefing e Zero Textão. |

### Contrato Canônico CLI e MCP (`contract_version: "5.0"`)

As rotas CLI são registradas em [`src/pfo/cli/__init__.py`](src/pfo/cli/__init__.py), com adaptadores v5.0 em `agenda.py` e `assistant.py`. O servidor `pfo-mcp` tem 28 ferramentas e opera com perfil fixado em `--context PF` ou `--context PJ`. As restrições herdadas do e-mail (`UNLOCK_PDF_MCP_BLOCKED` e `NFR-041`) permanecem.

| Operação v5.0 | CLI | Ferramenta MCP |
| --- | --- | --- |
| Checar horário e margem | `pfo agenda check-slot` | `pfo_agenda_check_slot` |
| Criar compromisso local | `pfo agenda create` | `pfo_agenda_create` |
| Listar compromissos locais | `pfo agenda list` | `pfo_agenda_list` |
| Cancelar compromisso local | `pfo agenda cancel` | `pfo_agenda_cancel` |
| Capturar despesas em lote | `pfo finance quick-batch` | `pfo_finance_quick_batch` |
| Gerar briefing somente leitura | `pfo assistant briefing` | `pfo_assistant_briefing` |

As rotas v5 de agenda local não substituem `pfo agenda event` e demais rotas legadas de sincronização. O operador deve checar conflitos antes de criar. A rota v5 de criação é separada e não executa essa checagem automaticamente.

| Skill | Comandos Canônicos CLI (`kebab-case`) |
| --- | --- |
| `00_bootstrap_recovery.md` | `pfo core version`, `pfo core init`, `pfo core health`, `pfo core audit`, `pfo core undo`, `pfo core purge`, `pfo core context {list,activate,deactivate}`, `pfo portability {backup,verify,restore,export,import}` |
| `01_finance_core.md` | `pfo finance account {create,list,update,delete}`, `pfo finance transfer create`, `pfo finance bill {create,list,update,delete,pay,reschedule}`, `pfo finance card {create,limit-update,limit-status,delete}`, `pfo finance card purchase {create,update,delete}`, `pfo finance cards refund`, `pfo finance card invoice {list,pay}`, `pfo finance rules {create,simulate,list,delete}`, `pfo finance instrument {parse-brcode,parse-boleto,link}`, `pfo finance pix-auto {authorize,cycle,attempt,cancel}`, `pfo finance dti`, `pfo finance envelope {create,status,list,delete}`, `pfo finance goal {create,allocate,withdraw,list,delete}`, `pfo finance fx {transfer,rate-set}`, `pfo finance checkpoint {create,list}`, `pfo finance reconcile {scan,allocate,confirm}`, `pfo staging {create,list,approve,reject}`, `pfo finance import {ofx,csv,pdf}`, `pfo finance forecast`, `pfo finance report summary`, `pfo finance quick-batch` |
| `02_wealth_radar.md` | `pfo wealth loan {create,list,update,delete,simulate-amortization,apply-amortization}`, `pfo wealth investment {create,move,list,update,delete,summary,research-payload}`, `pfo wealth market sync`, `pfo wealth radar scan` |
| `03_mail_guard.md` | `pfo mail-guard {ingest,inspect,unlock-pdf,reconcile,suppress,beneficiary add,purge-expired}`, `pfo mail-guard send {prepare,commit}`, `mail_guard_{ingest,inspect,reconcile,suppress,send_prepare,send_commit}` (MCP), além dos legados `pfo mail {analyze,triage-batch,rules,draft-send-preview}` |
| `04_agenda_briefing.md` | `pfo agenda event {create,list,update,delete}`, `pfo agenda reconcile`, `pfo agenda sync-alerts`, `pfo agenda briefing` |
| `05_accounting_whatif.md` | `pfo finance what-if`, `pfo accounting {dre,cash-view,balance-sheet}`, `pfo accounting fixed-asset {create,list,delete}`, `pfo accounting export-beancount`, `pfo-mcp --db <path> --context <PF\|PJ>` |
| `06_investments_pro.md` | `pfo wealth instrument {create,alias-add,resolve,list}`, `pfo wealth custody {create,list,delete}`, `pfo wealth ledger {record,reverse,rebuild,positions}`, `pfo wealth import {b3-xlsx,sinacor-pdf,cotahist,csv}`, `pfo wealth tax {close-month,losses,irrf,rules-list,scope-summary}`, `pfo wealth fixed-income lots`, `pfo wealth performance {metrics,benchmark-compare}`, `pfo wealth fgc {status,conglomerate-upsert}`, `pfo wealth ips {set,status,simulate-contribution}`, `pfo wealth fundamentals {ingest,get,research-queries}`, `pfo wealth lenses evaluate` |

---

## Regras Invioláveis

| Regra | Referência | Garantia no Sistema |
| --- | --- | --- |
| **Zero `float` para dinheiro** | `BR-010`, `NFR-001` | Valores monetários usam exclusivamente `int` em centavos (`*_cents`); taxas percentuais usam `Decimal` exato. |
| **Zero cálculo no LLM** | `BR-010`, `BR-012` | Todas as *Skills* proíbem o assistente de somar saldos, faturas, juros, IR/IOF ou Forecast fora da CLI. |
| **Zero frontend / zero daemon** | `ADR-001` | Proibido servidor HTTP, interface web ou processo persistente em background. |
| **Zero escrita direta de fontes externas** | `ADR-003`, `BR-006`, `BR-021` | OFX, CSV, PDF, e-mail, foto e áudio gravam apenas em `staging_drafts` (`PENDENTE_CONFIRMACAO`). |
| **Zero segredo em `--json`, CLI ou logs** | `AUD-011` | Frase-secreta `.pfo` aceita somente via `--passphrase-stdin` ou `PFO_PASSPHRASE`; chaves externas não entram no `.pfo`. |
| **Zero vazamento em busca web** | `BR-017`, `NFR-010` | `research-payload` expõe apenas `ticker_or_name`, `issuer`, `asset_class` e `indexer` — nunca saldos, quantidades, titular ou CNPJ. |
| **Trava real de limite e conflitos** | `BR-003`, `BR-024` | Cartão bloqueia compra acima do limite (`LIMITE_INSUFICIENTE`); a agenda legada e outras ações sensíveis exigem confirmação quando indicado pelo contrato. Na agenda local v5, a checagem prévia é regra operacional. |
| **Quarentena anti-golpe e anti-injection** | `BR-019`, `BR-020` | Conteúdo de e-mail é tratado como dado não confiável; `ALTO_GOLPE` bloqueia ponte (`HIGH_RISK_BLOCKED`). |

---

## Testes e Qualidade Estática

Para validar a base localmente (mesmos portões do [workflow de CI](.github/workflows/ci.yml)):

```bash
# Com uv
uv lock --check --offline
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy --strict src/pfo
uv run pytest -v
uv run pytest -v -s tests/e2e/test_v5_golden_assistant.py
```

Ou dentro do ambiente virtual ativado (`venv`):

```bash
ruff check src tests
ruff format --check src tests
mypy --strict src/pfo
pytest -v
```

Na baseline `fd08c02` da `v5.0.0`, `ruff check .` e `ruff format --check .` passaram com 196 arquivos já formatados, `mypy --strict` passou em 108 arquivos no Windows e em Linux, e `uv lock --check --offline` passou. A [evidência v5.0](docs/TEST_EVIDENCE_v5.0.md) registra 4 testes de Ouro/NFR aprovados localmente e separa a suíte acumulada de 990 testes reportada pelo Backend do gate final pós-documentação.

Resultado histórico verificado na release `v4.0.0` (`M15`, `T-003` a `T-057` + hardening de auditoria em `fb16dac`):
- `pytest -q`: **832 passed, 0 failed, 0 skipped** (`TC-001`–`TC-050B`, incluindo os 2 Testes de Ouro `TC-050A` e `TC-050B`)
- `bean-check` (`Beancount 3.2.3`): **exit 0** nos livros separados `PJ` e `PF`
- `ruff check .`: **All checks passed!**
- `ruff format --check .`: **178 files already formatted**
- `mypy --strict src/pfo`: **0 issues** em 100 arquivos fonte (Windows e `--platform linux`)

---

## Documentação Complementar e Evidências

- **Checklist de Spikes na VM Real (`T-001`, `T-002` e `H8`):** [`docs/VM_SPIKES_CHECKLIST.md`](docs/VM_SPIKES_CHECKLIST.md) — roteiro para validar na VM do Titular Google Drive/OneDrive (`H1`), cabeçalhos MIME de e-mail (`H2`), saída HTTPS BCB (`H5`), idempotência do calendário (`H6`), privacidade da busca web (`H7`) e custódia de SO do aprovador humano MCP (`H8`).
- **Evidências de Release `v5.0.0` (`M18`):** [`docs/TEST_EVIDENCE_v5.0.md`](docs/TEST_EVIDENCE_v5.0.md) — matriz até `TC-060B`, medições e pareceres da baseline.
- **Evidências de Release `v4.0.0` (`M15` — concluída):** [`docs/TEST_EVIDENCE_v4.0.md`](docs/TEST_EVIDENCE_v4.0.md) — matriz `TC-001`–`TC-050B`, Testes de Ouro `TC-050A` e `TC-050B`, hardening `M15` e aprovações unânimes.
- **Evidências de Releases Anteriores:** [`docs/TEST_EVIDENCE_v3.0.md`](docs/TEST_EVIDENCE_v3.0.md) (`M12`), [`docs/TEST_EVIDENCE_v2.1.md`](docs/TEST_EVIDENCE_v2.1.md) (`M9`) e [`docs/TEST_EVIDENCE_v1.0.md`](docs/TEST_EVIDENCE_v1.0.md) (`M6`).
- **Especificações Congeladas (`docs/`):**
  - [`docs/PACOTE_EVOLUCAO_v5.0_CONGELADO.md`](docs/PACOTE_EVOLUCAO_v5.0_CONGELADO.md)
  - [`docs/PACOTE_EVOLUCAO_v4.0_CONGELADO.md`](docs/PACOTE_EVOLUCAO_v4.0_CONGELADO.md)
  - [`docs/PACOTE_EVOLUCAO_v3.0_CONGELADO.md`](docs/PACOTE_EVOLUCAO_v3.0_CONGELADO.md)
  - [`docs/PACOTE_EVOLUCAO_v2.1_CONGELADO.md`](docs/PACOTE_EVOLUCAO_v2.1_CONGELADO.md)
  - [`docs/PRD_v1.0_CONGELADO.md`](docs/PRD_v1.0_CONGELADO.md)
  - [`docs/PACOTE_TECNICO_v1.1_CONGELADO.md`](docs/PACOTE_TECNICO_v1.1_CONGELADO.md)
  - [`docs/ROADMAP_v1.1_CONGELADO.md`](docs/ROADMAP_v1.1_CONGELADO.md)
  - [`docs/PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md`](docs/PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md)

## Licença

Distribuído sob a licença **MIT**. Consulte [`LICENSE`](LICENSE).
