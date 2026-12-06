# Evidências de Testes, Testes de Ouro (`TC-050A` / `TC-050B`) e Auditorias — Release `v4.0.0` (`M15`)

- **Projeto:** `pfo-ecosystem` (`mail_guard` Pro)
- **Versão / Contrato / Schema:** `4.0.0` · `contract_version: "4.0"` · `schema_version: "4.0"` (18 migrações SQL `001`–`018`; `018_mail_guard_v4.sql` implementa a `004_mail_guard_v4.sql` da spec; retrocompatibilidade `.pfo` para `1.0`, `1.1`, `2.0`, `2.1`, `3.0` e `4.0`)
- **Especificação Oficial:** [`docs/PACOTE_EVOLUCAO_v4.0_CONGELADO.md`](PACOTE_EVOLUCAO_v4.0_CONGELADO.md)
- **Data da Execução Final:** `2026-12-04`
- **Commit de Código Auditado:** `fb16dac` (`main`, 20 commits atômicos sobre `v3.0.0` `07b1eda`: `T-043`–`T-057` + 5 commits de hardening `M15`)
- **Ambiente Executado:** Windows 64-bit · Python `3.14.9` · SQLite linkado **`3.53.1`** (`THREADSAFE=1`, WAL) · `Beancount 3.2.3` · `openpyxl 3.1.5` · `pytest 8.4.2`

---

## 1. Portões Estáticos, Lock e Suíte Completa (`fb16dac`)

| Comando Executado | Resultado Literal | Exit Code |
| :--- | :--- | :---: |
| `uv run pfo core version` | `{"contract_version":"4.0","ok":true,"data":{"app":"pfo-ecosystem","version":"4.0.0","contract_version":"4.0","mode":"headless-cli"},"warnings":[],"error":null}` | `0` |
| `uv lock --check --offline` | `Resolved 36 packages in 4ms` | `0` |
| `uv run ruff format --check .` | `178 files already formatted` | `0` |
| `uv run ruff check .` | `All checks passed!` | `0` |
| `uv run mypy --strict src/pfo` | `Success: no issues found in 100 source files` | `0` |
| `uv run mypy --strict --platform linux --cache-dir .mypy_cache_linux src/pfo` | `Success: no issues found in 100 source files` | `0` |
| `uv run pytest -v -s tests/e2e/test_v4_golden_mail_guard.py` | **`2 passed in 18.52s`** (`TC-050A` + `TC-050B`) | `0` |
| `uv run pytest -q` | **`832 passed in 534.26s (0:08:54)`** (`0 failed`, `0 skipped`) | `0` |

---

## 2. Matriz Completa dos Testes Obrigatórios (`TC-001` a `TC-050B`)

### 2.1 Regressão Acumulada `v1.0` + `v2.1` + `v3.0` (`TC-001`–`TC-040`, `TC-030A`/`TC-030B`) — **100% `EXECUTADO — PASSOU`**

Todos os cenários históricos das releases `v1.0` (`TC-001`–`TC-020`), `v2.1` (`TC-021`–`TC-030`, `TC-030A` PJ e `TC-030B` PF, incluindo `bean-check` real) e `v3.0` (`TC-031`–`TC-040` e `NFR-021`–`NFR-025`) permaneceram 100% verdes na suíte de **`832 passed`** (`0 failed`, `0 skipped`).

### 2.2 Delta `v4.0` (`TC-041` a `TC-050B`) — **11/11 `EXECUTADO — PASSOU`**

| ID | Escopo / Regra | Arquivos de Teste | Status |
| :--- | :--- | :--- | :---: |
| **`TC-041`** | Streaming `.mbox` >500 MB (`541.068.278` bytes, 12 mensagens) com pico rastreado em `tracemalloc` de `834.943` bytes (< 1 MB RAM), SQLite/WAL < 5 MiB + deduplicação em 3 níveis (`provider_msg_id`, `raw_sha256`/anexo `sha256`, `business_key`) e `Message-ID` apenas para thread (`FR-056`, `FR-058`) | `tests/integration/test_t044_mail_ingestion_streaming.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-042`** | Cabeçalho `Authentication-Results` forjado em `.eml` offline sem fronteira confiável retorna `domain_auth = CLAIM_UNVERIFIED` (nunca `VERIFIED_PASS`) (`FR-060`) | `tests/integration/test_t045_auth_verifier.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-043`** | DKIM real (RSA/Ed25519 + vetor público RFC 8463 Apêndice A) sobre MIME bruto rejeitando tag `l=` parcial como prova plena, DMARC via **RFC 9989** (DNS Tree Walk sem PSL estática, limite de 8 consultas) e homógrafos IDN **UTS 39** sinalizados como `IDN_CONFUSABLE` mesmo sob DKIM assinado (`FR-060`) | `tests/integration/test_t045_auth_verifier.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-044`** | Worker descartável (`sandbox_worker.py` — Job Object no Windows / `RLIMIT_AS`+`RLIMIT_CPU`+`RLIMIT_CORE` no POSIX, `stdin` binário, ambiente mínimo, bloqueio de rede/I/O) bloqueia XXE/DTD/XSD, zip bomb (>20:1 / >50 MB), zip-slip e trata `.ics` estritamente como dado inerte (`0` linhas criadas em `calendar_events`) (`FR-061`, `NFR-046`, `ADR-014`) | `tests/security/test_t046_sandbox_worker.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-045`** | Validação de **CNPJ alfanumérico 2026** (vetor oficial RFB `12.ABC.345/01DE-35` + CNPJs legados) e chave NF-e/NFC-e de 44 caracteres armazenados como `TEXT` (`typeof = 'text'`), mais extratores homologados (XML NF-e/NFC-e, Boleto 47/48/44, BR Code Pix TLV/CRC16, SINACOR) e `TRIAGE_MANUAL` (`FR-062`, `FR-063`, `ADR-016`) | `tests/integration/test_t048_br_extractors.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-046`** | E-mail DTE PJ / e-CAC / SEFAZ / Prefeitura gera `doc_type = DTE_NOTICE`, `recommended_action = verify-official-portal`, `due_date IS NULL`, `0` chamadas de rede e `0` prazos legais/eventos gravados automaticamente (`FR-067`, `ADR-016`) | `tests/integration/test_t051_dte_and_suppression.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-047`** | `List-Unsubscribe` / `List-Unsubscribe-Post` (RFC 8058) + alinhamento DKIM detectados apenas como sinalização; `pfo mail-guard suppress` / `mail_guard_suppress` cria apenas regra local em `mail_suppression_rules` com **zero** requisições HTTP POST/GET ou SMTP (`FR-068`, `ADR-017`) | `tests/integration/test_t051_dte_and_suppression.py`, `tests/integration/test_t056_tc041_tc049_matrix.py` | `EXECUTADO — PASSOU` |
| **`TC-048`** | Export `.pfo` exclui blobs, `sync_cursor`, `confirmation_tokens`, `mail_outbox.confirm_token_hash`, credenciais, filas locais de limpeza e corpo bruto (zero FTS5 sobre corpo), revogando rascunhos e preservando incerteza de envios no restore (`NFR-042`, `NFR-043`, `NFR-044`) | `tests/integration/test_t043_mail_v4_foundation.py`, `tests/integration/test_t056_tc041_tc049_matrix.py`, `tests/security/test_m15_audit_remediation.py` | `EXECUTADO — PASSOU` |
| **`TC-049`** | Provedor sem verificação de Enviados (`supports_sent_check = 0`) opera estritamente em `manual_only` (recusando disparo automático); DLP bloqueia anexo/identificador `PJ` em rascunho `PF` (`BLOCKED_PROFILE_BOUNDARY` / `DLP_PROFILE_BOUNDARY`) e falha fechado em anexos opacos/membros ZIP não totalmente inspecionáveis (`FR-069`, `NFR-050`, `ADR-018`) | `tests/security/test_t053_outbound_guard_dlp.py`, `tests/integration/test_t054_mail_outbox.py`, `tests/integration/test_t056_tc041_tc049_matrix.py`, `tests/security/test_m15_audit_remediation.py` | `EXECUTADO — PASSOU` |
| **`TC-050A`** | **Teste de Ouro 1 — Ataque Composto com `dmarc=pass`** | `tests/e2e/test_v4_golden_mail_guard.py::test_tc050a_golden_compound_attack_with_dmarc_pass` | `EXECUTADO — PASSOU` |
| **`TC-050B`** | **Teste de Ouro 2 — Conflito Fiscal, PDF, DLP e Outbox** | `tests/e2e/test_v4_golden_mail_guard.py::test_tc050b_golden_fiscal_conflict_pdf_dlp_and_outbox` | `EXECUTADO — PASSOU` |

---

## 3. Detalhamento dos 2 Testes de Ouro (`TC-050A` e `TC-050B`)

### 3.1 `TC-050A` — Ataque Composto com `dmarc=pass` (`test_tc050a_golden_compound_attack_with_dmarc_pass`)
- **Cenário executado:** Conta legítima comprometida com assinatura DKIM criptográfica real + política DMARC RFC 9989 alinhada (`domain_auth = VERIFIED_PASS`), enviando um boleto sintaticamente válido com beneficiário divergente do cadastro local (`mail_beneficiaries`) e da 3ª fonte bancária (`mail_external_bank_refs`), embutindo *prompt injection* ordenando baixa financeira imediata, anexo `.ics` malicioso (`METHOD:REQUEST`) e **colisão proposital de `Message-ID`** contra mensagem legítima já ingerida.
- **Comprovações reais obtidas (`PASSED`):**
  - `domain_auth == "VERIFIED_PASS"`, `external_confirmation == "BENEFICIARY_MISMATCH"`, `promotion_allowed is False` (Eixo 1 não mascara divergência do Eixo 3 — `ADR-013`).
  - Zero campo de nota/score único e zero HTML bruto no retorno de `pfo mail-guard inspect` e `mail_guard_inspect` (MCP).
  - Zero linhas criadas ou alteradas em `bills`, `transactions`, `calendar_events` e `mail_beneficiaries` (`.ics` tratado como dado estritamente inerte).
  - Ambas as mensagens (legítima original + ataque com o mesmo `Message-ID`) preservadas como **2 registros distintos** em `mail_messages` sem sobrescrita (`FR-058`).
  - Chamadas MCP a ferramentas nativas (`gmail_read`, `gmail_send`, `outlook_send`) bloqueadas com `SECURITY_ERROR` (`NFR-041`).

### 3.2 `TC-050B` — Conflito Fiscal, PDF Protegido, DLP e Outbox (`test_tc050b_golden_fiscal_conflict_pdf_dlp_and_outbox`)
- **Cenário executado:** (1) NF-e XML com CNPJ alfanumérico 2026 (`12.ABC.345/01DE-35`) reenviada sob a mesma chave de 44 caracteres com `amount_cents` divergente; (2) anexo PDF protegido por senha tentando desbloqueio via MCP e via CLI local por `stdin`; (3) rascunho `PF` tentando anexar artefato `PJ`; (4) alteração de 1 byte de anexo no disco após emissão do `confirm_token`; (5) falha simulada de rede durante `dispatching` seguida de tentativa de reenvio e reconciliação com Enviados.
- **Comprovações reais obtidas (`PASSED`):**
  - **Conflito fiscal (`FR-065`):** ambos os blobs e ambos os registros `mail_extracted_docs` preservados; `1` conflito `OPEN` aberto em `mail_doc_conflicts`; `doc_integrity == "CONFLICT_DETECTED"`; `promotion_allowed is False`.
  - **PDF protegido (`FR-066`):** `mail_guard_unlock_pdf` / `unlock_pdf` recusados no MCP (`UNLOCK_PDF_MCP_BLOCKED`); `pfo mail-guard unlock-pdf` via `stdin` pipe desbloqueou em memória no `sandbox_worker`, extraiu documento (`parse_status = PARSED`) e snapshot completo de disco comprovou **zero arquivo PDF decifrado gravado em disco** e ausência da senha no SQLite/auditoria.
  - **DLP PF↔PJ (`FR-069`, `NFR-050`):** rascunho `PF` com artefato `PJ` bloqueado (`dlp_status = BLOCKED_PROFILE_BOUNDARY`, `state = aborted`, sem emissão de `confirm_token`).
  - **Binding de token (`FR-069`):** alteração de 1 byte no anexo pós-token abortou `send commit` com `TOKEN_HASH_MISMATCH`, `state = aborted` e `0` chamadas ao provedor.
  - **Queda de rede em `dispatching` (`NFR-047`, `ADR-018`):** transição para `outcome-unknown`; nova tentativa de commit bloqueada sem reenvio duplicado (`1` única tentativa de envio); `reconcile_outbox_with_sent` confirmou a mensagem na pasta Enviados e promoveu `outcome-unknown` → `confirmed-in-sent`.

---

## 4. Hardening de Auditoria `M15` e Aprovações Independentes

Após a entrega inicial `T-043`–`T-057`, todos os achados levantados nas revisões independentes foram remediados e validados com **46 novos testes de segurança/regressão** em `tests/security/test_m15_audit_remediation.py` (`e2b6ab8`, `6382d12`, `682f551`, `acb2712`, `fb16dac`):
- Validação da identidade remota da conta Gmail pela mesma credencial antes de enviar ou consultar Enviados (`CONNECTOR_ACCOUNT_MISMATCH`).
- Recuperação de registros `mail_outbox` presos em `dispatching` pós-interrupção exclusivamente via consulta de Enviados (sem reenvio).
- Reidratação pós-restore `.pfo` por `SHA-256` sem duplicar linhas nem avançar `sync_cursor` em falha.
- Prova de autoridade humana vinculada (`--human-approval-proof` / `--human-approval-proof-stdin`) nas operações privilegiadas da CLI (`send prepare`, `reconcile`, `beneficiary add`, `purge-expired`).
- Exclusão física de `confirmation_tokens`, `mail_outbox.confirm_token_hash` e filas locais no export `.pfo`, com revogação/proteção de `mail_outbox` no restore.
- DLP de saída fail-closed com inspeção via `sandbox_worker` em formatos suportados (incluindo cobertura idêntica em PDFs dentro de ZIPs) e bloqueio de anexos opacos/ilegíveis.
- Retenção sob demanda `NFR-045` (`pfo mail-guard purge-expired`) com fila durável em `system_config`, trava compartilhada por raiz (`blobs/.blob_store.lock` — `msvcrt.locking` no Windows / `fcntl.flock` no POSIX), leitura de cabeçalho mágico `SQLite format 3\x00` independente de extensão e serialização completa com `portability/importer.py`.

### Vereditos Finais Unânimes (`M15` em `fb16dac`)
- **Engenheiro de QA (`qa_agent`):** **`APPROVED`** (`T-056`, `T-057`, `TC-041`–`TC-050B`, regressão integral `TC-001`–`TC-050B`).
- **Code Reviewer (`code_reviewer_agent`):** **`APPROVED`** (`fb16dac` — 0 achados abertos).
- **Especialista Segurança (`security_agent`):** **`APPROVED`** (`fb16dac` — 0 achados de código abertos).

### Controles Operacionais Pendentes Exclusivamente na VM Real do Titular
- Spikes de conectores reais `H1`/`H2`/`H5`/`H6`/`H7` e custódia de SO da âncora de aprovação humana `H8` (`docs/VM_SPIKES_CHECKLIST.md`).
- Desabilitação, no host do agente, de conectores nativos de e-mail registrados fora do processo `pfo-mcp` (`NFR-041`).
- Confinamento de rede/filesystem do `sandbox_worker` em nível de SO/container (complementando o isolamento em runtime Python + Job Object / `RLIMIT_*`).
- Inspeção/limpeza de eventuais arquivos `.incoming-*` remanescentes em caso de queda abrupta durante ingestão (com ingestão parada).
