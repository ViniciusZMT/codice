# STATE — pfo-ecosystem (Release v5.0.0 / M18)

- **Projeto:** `pfo-ecosystem` (Ecossistema Pessoal AI-Native Headless + `mail_guard` Pro)
- **Repositorio Git local:** pasta de trabalho do projeto.
- **Data:** 2026-12-05
- **Status atual:** **RELEASE `v5.0.0` (`M18`) CONCLUÍDA E APROVADA (`COMPLETED`)** — código em `fd08c02` aprovado por unanimidade pelas três frentes independentes (`QA`, `Code Reviewer` e `Segurança`), gate integral pós-`T-066` verde (**`990 passed in 521.29s`**, `0 failed`, `0 skipped`), contrato e esquema `5.0`, 19 migrações, 28 ferramentas `pfo-mcp`, oito skills e tag local `v5.0.0` (sem `git push`).

## Progresso por Marco
- **M0 — Spikes VM (`T-001`, `T-002`, `H8`):** `AGUARDANDO_VM_REAL` — roteiro validado em `docs/VM_SPIKES_CHECKLIST.md`.
- **M1–M6 — Release `v1.0` (`T-003`..`T-020`):** `COMPLETED` (`b6f061d`..`3e5e8ad`).
- **M7–M9 — Release `v2.1` (`T-021`..`T-030`):** `COMPLETED` (`7d13126`..`1c2cd66`).
- **M10–M12 — Release `v3.0.0` (`T-031`..`T-042`):** `COMPLETED` (`3e29f3b`..`07b1eda`, tag `v3.0.0`).
- **Fase 13 (`M13` — `T-043`..`T-047` — Migração `018`, Blobs SHA-256, Streaming `.eml`/`.mbox`, Auth DKIM/RFC 9989/UTS 39, `sandbox_worker`, `MailConnector` Gmail `historyId`):** `COMPLETED` (`c5e4203`, `952deac`, `f5d15d0`, `24b89bd`, `6445bec`).
- **Fase 14 (`M14` — `T-048`..`T-052` — CNPJ Alfanumérico 2026 + Extratores BR, 3 Fontes Beneficiário, `mail_doc_conflicts` + `unlock-pdf` `stdin`, DTE + Supressão Local RFC 8058, 4 Eixos Independentes):** `COMPLETED` (`645b15d`, `472f5da`, `0fae02d`, `03c32d3`, `423f0e9`).
- **Fase 15 (`M15` — `T-053`..`T-057` + Hardening M15 + Aprovações Independentes):** `COMPLETED` (`699bb89`, `b2647ed`, `bb7b282`, `1135229`, `3589d6e`, `e2b6ab8`, `6382d12`, `682f551`, `acb2712`, `fb16dac`).
- **M16 — Fundação e Agenda (`T-058`–`T-060`):** migração `019_assistant_v5.sql`, contrato e esquema `5.0`, agenda local com checagem de conflito, margens e sugestões, e rotas CLI/MCP (`cf043f0`, `42f2d8e`, `d78fb62`).
- **M17 — Captura Rápida e Briefing (`T-061`–`T-063`):** lote financeiro atômico, idempotência e quarentena MCP, briefing somente leitura e exposição em CLI/MCP (`cf57a7a`, `767a8e3`, `a90e739`).
- **M18 — Operação e release (`T-064`–`T-066`):** `COMPLETED` — Zero Textão (`d7c62b6`), desempenho (`06f2798`), Testes de Ouro e NFRs (`dd438b1`), hardening (`fd08c02`), fechamento documental (`4d7f306`) e gate integral final (`990 passed`, tag local `v5.0.0`, sem `git push`).

## Qualidade e Evidências (`v5.0.0`)

- **Gate integral final (`v5.0.0`):** QA, Code Reviewer e Segurança aprovaram por unanimidade em `fd08c02`; gate integral pós-`T-066` concluído com **`990 passed in 521.29s (0:08:41)`** (`0 failed`, `0 skipped`), `ruff` (`197` arquivos formatados, `0` violações), `mypy --strict` (`108` arquivos Windows e Linux), `uv lock --check --offline` e `test_v5_golden_assistant.py` (`4 passed in 22.21s`, `NFR-021` `p95 <= 82.36ms` e `max <= 92.29ms`).
- **Verificação local:** `ruff check .`, `ruff format --check .`, `mypy --strict` no Windows, com alvo Linux e em contêiner Linux, `uv lock --check --offline`, `pfo core version` e os quatro testes de [Ouro/NFR v5.0](docs/TEST_EVIDENCE_v5.0.md) passaram. Os quatro p95 da carga com 1.000 eventos locais e 50 externos ficaram abaixo de 150 ms.
- **Pendências na VM real do Titular:** spikes `T-001`/`T-002`, custódia de SO `H8`, conectores nativos externos (`NFR-041`) e confinamento de SO do sandbox. O apoio a dados externos do assistente v5 é via payload efêmero, sem integrar provedores no core.

## Histórico de Qualidade e Auditoria (`v4.0.0`)
- **Python / SQLite / Beancount / openpyxl:** Python `3.14.9` · SQLite **`3.53.1`** (`THREADSAFE=1`, WAL) · `Beancount 3.2.3` · `openpyxl 3.1.5`.
- **`pytest -q`:** **`832 passed in 534.26s (0:08:54)`** (`0 failed`, `0 skipped`; `TC-001`–`TC-050B`, incluindo Golden Tests `TC-050A` e `TC-050B` em `2 passed in 18.52s`, registrados em `docs/TEST_EVIDENCE_v4.0.md`).
- **`ruff check .` / `ruff format --check .`:** `0` violações em `178` arquivos.
- **`mypy --strict src/pfo`:** `0` erros em `100` arquivos (Windows e `--platform linux`).
- **`uv lock --check --offline`:** `Resolved 36 packages in 4ms`.
- **Auditorias Independentes (`M15` em `fb16dac`):** `Engenheiro de QA` (**APPROVED**), `Code Reviewer` (**APPROVED**), `Especialista Segurança` (**APPROVED** no escopo de código/repositório; controles de host/SO `H8`, conectores nativos externos `NFR-041` e confinamento OS do sandbox aguardam a VM real).
