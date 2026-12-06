# Changelog — pfo-ecosystem

Todas as mudanças relevantes deste projeto são documentadas neste arquivo por marco de entrega (`M0`–`M18`).

## [5.0.0] - 2026-12-05

> Baseline de código `fd08c02` aprovada por unanimidade nas 3 auditorias independentes (`QA`, `Code Reviewer` e `Segurança`) e gate integral final concluído (`990 passed in 521.29s`, `0 failed`, `0 skipped`, tag local `v5.0.0`, sem `git push`).

### Added

- **`M16` (`T-058`–`T-060`):** migração `019_assistant_v5.sql`, versão `5.0.0`, contrato/esquema `5.0` e importação `.pfo` compatível com esquemas `1.0`–`5.0` suportados. Agenda local com `agenda_events` e `assistant_preferences`, verificação determinística de conflito, margens padrão de 15 min online e 45 min presencial, e até dois horários sugeridos. Rotas `pfo agenda check-slot`, `create`, `list` e `cancel` e ferramentas `pfo_agenda_check_slot`, `pfo_agenda_create`, `pfo_agenda_list` e `pfo_agenda_cancel`.
- **`M17` (`T-061`–`T-063`):** `pfo finance quick-batch` / `pfo_finance_quick_batch` para capturar lotes atômicos com `idempotency_key`, impacto no envelope e status de histórico insuficiente. Via MCP o lote é apenas rascunho, sem mutação no registro financeiro. `pfo assistant briefing` / `pfo_assistant_briefing` para consolidar agenda, conflitos, vencimentos, alertas críticos e rascunhos pendentes em uma leitura. Eventos externos entram apenas como dados efêmeros não confiáveis.
- **`M18` (`T-064`–`T-066`):** skill Zero Textão (quatro linhas por confirmação e oito por briefing), atualização do manual financeiro, Testes de Ouro `TC-060A`/`TC-060B` e [matriz de evidências v5.0](docs/TEST_EVIDENCE_v5.0.md). O repositório passa a 19 migrações, 28 ferramentas MCP e oito skills.

### Fixed

- **Desempenho e hardening `M18` (`06f2798`, `fd08c02`):** serialização e busca de agenda otimizadas. Deduplicação prefere referência externa, sugestões saltam bloqueios longos, chaves de lote ficam isoladas por `PF`/`PJ` e o briefing limita conflitos a 500 pares com aviso ao detectar excedente.
- **Evidências da baseline:** 990 testes aprovados na suíte acumulada reportada pelo Backend, sem falhas ou skips. Quatro testes de Ouro/NFR executados localmente e aprovados. QA, Code Reviewer e Segurança reportaram `APPROVED` em `fd08c02`.

### Pending on Target VM

- Permanecem os spikes `T-001`/`T-002`, custódia de SO `H8`, desabilitação de conectores nativos de e-mail fora do MCP (`NFR-041`) e confinamento de SO do sandbox. Consulte o [checklist de VM](docs/VM_SPIKES_CHECKLIST.md).

## [4.0.0] - 2026-12-04

### Added
- **Fase 13 (`M13`) — Núcleo de Ingestão, Criptografia e Sandbox (`c5e4203`, `952deac`, `f5d15d0`, `24b89bd`, `6445bec`):**
  - `T-043`: Migração `018_mail_guard_v4.sql` (implementando `004_mail_guard_v4.sql` da spec com 8 tabelas canônicas + 3 tabelas de suporte `mail_audit_events`, `mail_beneficiaries`, `mail_external_bank_refs`; zero triggers SQLite, zero `REAL`, zero FTS5 sobre corpo bruto, CNPJs como `TEXT`), armazenamento de blobs fora do SQLite (`src/pfo/mail_guard/blob_store.py` em `blobs/<profile_id>/<aa>/<bb>/<sha256>` anti-symlink), exclusão de blobs/cursores/corpos no export `.pfo` (`NFR-043`), retrocompatibilidade `.pfo` `1.0`–`4.0` e elevação para `version: "4.0.0"` / `contract_version: "4.0"` / `schema_version: "4.0"`.
  - `T-044`: Ingestão streaming linha a linha `.eml`/`.mbox` (`src/pfo/mail_guard/ingestion.py`, testada com `.mbox` de `541 MB` e pico `tracemalloc` de `834 KB`) + idempotência em 3 níveis (`provider_msg_id`, `raw_sha256`/anexo `sha256`, `business_key`) mantendo `Message-ID` exclusivamente para correlação de thread (`FR-056`, `FR-058`).
  - `T-045`: Verificador criptográfico `src/pfo/mail_guard/auth_verifier.py` — DKIM real (RSA/Ed25519 + vetor público RFC 8463) sobre MIME bruto rejeitando tag `l=` parcial como prova plena, DMARC via **RFC 9989** (DNS Tree Walk sem PSL estática), detecção **UTS 39** (`IDN_CONFUSABLE`) e `Authentication-Results` sem fronteira confiável classificado como `CLAIM_UNVERIFIED` (`FR-060`).
  - `T-046`: Worker descartável isolado `src/pfo/mail_guard/sandbox_worker.py` (subprocesso sem rede/credenciais/SQLite, Job Object Windows / `RLIMIT_AS`+`RLIMIT_CPU`+`RLIMIT_CORE` POSIX, limites `10s` / `256 MiB` / `20:1` / `50 MiB`, bloqueio XML DTD/XXE/XSD, anti-zip-bomb/zip-slip, PDF sem JS/ações e `.ics` estritamente inerte — `FR-061`, `NFR-046`, `ADR-014`).
  - `T-047`: Interface plugável `MailConnector` e `ConnectorRegistry` (`src/pfo/mail_guard/connectors/{base,gmail,sync}.py`) com adaptador incremental Gmail (`historyId`, `supports_sent_check`, recuperação de `404` sem duplicatas) e sync sob demanda (`FR-057`, `NFR-049`; IMAP bloqueado).
- **Fase 14 (`M14`) — Extratores BR 2026, Reconciliação, Conflitos e 4 Eixos (`645b15d`, `472f5da`, `0fae02d`, `03c32d3`, `423f0e9`):**
  - `T-048`: Validadores de **CNPJ alfanumérico 2026** (norma RFB, incluindo chaves NF-e/NFC-e de 44 caracteres como `TEXT` — `src/pfo/mail_guard/cnpj.py`) e extratores homologados BR 2026 sobre saída JSON do `sandbox_worker` (`src/pfo/mail_guard/extractors.py`: XML NF-e/NFC-e, Boleto 47/48/44, BR Code Pix TLV/CRC16, SINACOR e `TRIAGE_MANUAL` — `FR-062`, `FR-063`).
  - `T-049`: Motor de **3 fontes** para beneficiários (`src/pfo/mail_guard/reconciler.py` — `BANK_CONFIRMED`, `BENEFICIARY_UNVERIFIED`, `BENEFICIARY_MISMATCH` bloqueando promoção mesmo com `dmarc=pass`, proibição de alteração cadastral via e-mail — `FR-064`, `ADR-015`) e carregamento lazy PEP 562 em `src/pfo/mail_guard/__init__.py`.
  - `T-050`: Detector e gestão de conflitos sob mesma chave de negócio (`src/pfo/mail_guard/conflicts.py` preservando ambos blobs/registros em `mail_doc_conflicts` — `FR-065`) + desbloqueio seguro de PDF protegido via `stdin` sem eco e sem arquivo decifrado em disco, bloqueado em MCP (`src/pfo/mail_guard/pdf_unlock.py` — `FR-066`).
  - `T-051`: Classificador DTE/DET/e-CAC/SEFAZ/Prefeitura (`src/pfo/mail_guard/dte_classifier.py` — `verify-official-portal`, `due_date = NULL`, zero acesso automático a portais — `FR-067`, `ADR-016`) + inspeção inerte RFC 8058 `List-Unsubscribe` e supressão exclusivamente local sem HTTP POST (`src/pfo/mail_guard/suppression.py` — `FR-068`, `ADR-017`).
  - `T-052`: Agregador dos **4 eixos independentes** (`src/pfo/mail_guard/trust_axes.py`: `domain_auth`, `doc_integrity`, `external_confirmation`, `human_authorization` — zero score único, histórico append-only em `mail_trust_assessments`, auditoria em `mail_audit_events` e inspeção sanitizada sem HTML/corpo bruto — `FR-059`, `ADR-013`, `NFR-048`).
- **Fase 15 (`M15`) — Outbox, DLP PF/PJ, Contratos 4.0, Golden Tests e Hardening (`699bb89`, `b2647ed`, `bb7b282`, `1135229`, `3589d6e`, `e2b6ab8`, `6382d12`, `682f551`, `acb2712`, `fb16dac`):**
  - `T-053`: `src/pfo/mail_guard/outbound_guard.py` — barreira DLP PF↔PJ (`BLOCKED_PROFILE_BOUNDARY` / `DLP_PROFILE_BOUNDARY`) e segredos (`BLOCKED_SENSITIVE`), `canonical_hash` determinístico sobre `(To/Cc/Bcc + assunto + corpo + SHA-256 dos anexos)` e `confirm_token` vinculado em hash constante (`TOKEN_HASH_MISMATCH`).
  - `T-054`: Máquina de estados persistida `src/pfo/mail_guard/outbox.py` (`draft` → `dispatching` → `accepted` → `confirmed-in-sent` / `outcome-unknown` / `aborted` + `manual_only` quando `supports_sent_check = 0`, zero TOCTOU, bloqueio de retry cego em `outcome-unknown` e reconciliação com Enviados — `FR-069`, `NFR-047`, `ADR-018`).
  - `T-055`: Publicação dos comandos CLI `pfo mail-guard {ingest,inspect,unlock-pdf,reconcile,suppress,send prepare,send commit,beneficiary add,purge-expired}` e das 6 ferramentas MCP `mail_guard_{ingest,inspect,reconcile,suppress,send_prepare,send_commit}` (total **22 tools** no `pfo-mcp`) em `contract_version: "4.0"`, bloqueio `UNLOCK_PDF_MCP_BLOCKED`, barreira anti-bypass `NFR-041` (`AGENTIC_NATIVE_MAIL_BYPASS_BLOCKED`) e atualização de `skills/03_mail_guard.md`.
  - `T-056` e `T-057`: Matriz completa `TC-041`–`TC-049` (`tests/integration/test_t056_tc041_tc049_matrix.py`) e os 2 Testes de Ouro obrigatórios `TC-050A` e `TC-050B` (`tests/e2e/test_v4_golden_mail_guard.py`).
  - **Hardening de Auditoria `M15` (`tests/security/test_m15_audit_remediation.py`, 46 regressões):** verificação da identidade remota Gmail pela mesma credencial no envio/Enviados, recuperação de `dispatching` via consulta de Enviados sem reenvio, reidratação pós-restore `.pfo` por SHA-256, prova humana vinculada na CLI privilegiada, remoção física de `confirmation_tokens` e revogação da `mail_outbox` no export/restore `.pfo`, DLP fail-closed em membros de ZIP/PDFs e anexos opacos, retenção `NFR-045` (`purge-expired`) com fila durável e trava compartilhada por raiz (`blobs/.blob_store.lock`) serializada com `portability/importer.py`.
  - **832 testes verdes (`0 failed`, `0 skipped`)**, `ruff`/`mypy --strict` (Win+Linux) zerados, evidências em `docs/TEST_EVIDENCE_v4.0.md` e aprovação independente unânime (**QA + Code Reviewer + Segurança**).

### Pending on Target VM
- Execução manual pelo Titular dos Spikes `T-001`/`T-002` (`H1`, `H2`, `H5`, `H6`, `H7`), custódia de SO `H8` (`docs/VM_SPIKES_CHECKLIST.md`), desabilitação no host de conectores nativos de e-mail fora do `pfo-mcp` (`NFR-041`) e confinamento em nível de SO para o `sandbox_worker`.

## [3.0.0] - 2026-12-04

### Added
- **Fase 10 — Catálogo, Ledger Append-Only e Ingestão R$ 0 Zero-Float (`3e29f3b`, `5f604d8`, `8465210`, `3f74634`):**
  - `T-031`: Migração `013_v3_instruments_ledger.sql` (sem triggers SQLite, zero `REAL`), `src/pfo/wealth/instruments.py` (catálogo com aliases por vigência `OLD3 -> NEW3` e custódia PF/PJ), elevação para `version: "3.0.0"` / `contract_version: "3.0"` / `schema_version: "3.0"`, dependência `openpyxl>=3.1.0,<4.0.0`, suporte `WEALTH` em `staging_drafts` e migração `.pfo` `1.0`/`1.1`/`2.0`/`2.1` → `3.0` sem atribuir custo zero indevido (`COST_UNKNOWN`).
  - `T-032`: Ledger imutável *append-only* (`src/pfo/wealth/ledger.py`, `BR-036`–`BR-038`) com eventos corporativos (compra, venda com baixa proporcional exata sobre o custo total, transferência mesma titularidade, split, inplit + leilão de fração, bonificação com custo atribuído, subscrição/direitos, amortização FII, reorg societária, dividendos/JCP separados, `REVERSAL`) e promoção `WEALTH` confirmada em `staging.py`.
  - `T-033`: Importadores 100% locais e zero-float para `staging_drafts` (`src/pfo/wealth/importers/{b3_xlsx,csv_canonical,cotahist}.py` — leitura XML `<v>` direta sem `float`, COTAHIST 245 bytes, confinamento de caminhos/anti-symlink e zero scraping `BR-044`).
  - `T-034`: Parser textual SINACOR PDF com rateio exato de taxas/IRRF e orçamento isolado de recursos (`src/pfo/wealth/importers/sinacor_pdf.py`) + ponte de notas/informes no `mail_guard/bridge.py` mantendo bloqueio `ALTO_GOLPE`.
- **Fase 11 — Motor Fiscal Versionado 2026, Pré-DARF PF e Lotes RF (`90ab642`, `c60fe4e`, `8ee24c4`):**
  - `T-035`: Migração `014_v3_tax_engine.sql` e `src/pfo/wealth/tax_rules.py` — regras por vigência (JCP `15%` 2025 vs. `17,5%` 2026 LC 224/2025, exclusão MP 1.303/2025, flags `DECRIPTO_INFO`/`VGBL_600K_INFO`, seed de dividendos/altas rendas 2026 marcado com **`DRAFT_PENDING_REGULATION`**), cestas segregadas (`SWING_ACTIONS`, `DAY_TRADE`, `FII`) e `irrf_credits_ledger` separado.
  - `T-036`: Motor Pré-DARF PF (`src/pfo/wealth/tax_engine.py`): Ações comum 15% com isenção agregada R$ 20k/CPF, Day Trade 20% inclusive parcial, ETFs ações 15%, alienação FIIs 20%, regra de ouro incondicional `PENDENTE`/`tax_due_cents = null` (`BR-039`), código `6015` e vencimento no último dia útil do mês seguinte.
  - `T-037`: Lotes Renda Fixa/Tesouro (`src/pfo/wealth/fixed_income_lots.py`: curva vs. mercado vs. líquido conciliando IRRF real) e rotulagem `OUT_OF_AUTO_TAX_SCOPE` para Cripto, Exterior (Lei 14.754), Previdência (PGBL/VGBL) e PJ (`DEC-016`).
- **Fase 12 — Performance, FGC, IPS, Lentes CVM 19/20, Integrações, MCP v3 e Marco `M12` (`9d3fb5d`, `3fbfb86`, `2c6dd01`, `54d29f3`, `eec10a4`, `5559b28`, `463d7dd`, `baf4bd9`):**
  - `T-038`: Migração `015_v3_analytics_fgc_ips.sql`, motor de performance (`src/pfo/wealth/performance.py`: TWR unitizado, XIRR com prova de unicidade global / `XIRR_AMBIGUOUS`, Max Drawdown unitizado, volatilidade e benchmarks sem dupla contagem) e Monitor Real FGC por conglomerado (`src/pfo/wealth/fgc.py`: investimentos + saldos elegíveis, projeção de rompimento e exposição conhecida CMN 5.279/2026).
  - `T-039`: Política de Investimentos IPS cadastrada exclusivamente pelo Titular + rebalanceamento por aporte novo sem vendas/IR (`src/pfo/wealth/ips.py`, `BR-035`).
  - `T-040`: Migração `016_v3_lenses_fundamentals_cache.sql` + migração incremental convergente `017_v3_lens_presets_context_scope.sql`, *Agent-as-Data-Feeder* fisicamente isolado (`src/pfo/wealth/fundamentals_cache.py`, `NFR-025`, `ANOMALY_CHECK_REQUIRED`, queries sanitizadas `BR-017`) e lentes matemáticas CVM 19/20 (`src/pfo/wealth/lenses.py`: Bazin/Barsi + BESST, ARCA, Graham com `GRAHAM_NA`, Bogleheads, Dalio e custom isoladas por `context_id`).
  - `T-041`: Proventos anunciados no Forecast (`finance/forecast.py`), lembretes DARF `6015` (somente quando `FECHADO`) e vencimentos RF na Agenda (`agenda/alerts_bridge.py`), atualização de `skills/02_wealth_radar.md`, criação de `skills/06_investments_pro.md` e 6 novas tools somente leitura no `pfo-mcp` (`pfo_wealth_{positions,tax_summary,performance,fgc_status,ips_simulate,lenses_evaluate}`).
  - `T-042` + Remediação M12: Teste de Ouro `TC-040` e benchmarks `NFR-021`–`NFR-025` em `tests/e2e/test_v3_golden_tax.py`, **566 testes verdes (`40/40` TCs + `TC-030A`/`TC-030B`)**, evidências em `docs/TEST_EVIDENCE_v3.0.md` e aprovação independente unânime (**QA + Code Reviewer + Segurança**).

### Pending on Target VM
- Execução manual pelo Titular dos Spikes `T-001`/`T-002` (`H1`, `H2`, `H5`, `H6`, `H7`) e do gate operacional de custódia de SO `H8` (`pfo-mcp` / `/etc/pfo/human_approver.sha256`) conforme `docs/VM_SPIKES_CHECKLIST.md`, além da confirmação regulatória final de dividendos/altas rendas 2026 (`DRAFT_PENDING_REGULATION`).

## [2.1.0] - 2026-12-04

### Added
- **Onda Única de Migrações `010`–`012` e Base `v2.1` (`7d13126`):**
  - `010_v2_obligations_rules_envelopes.sql`, `011_v2_goals_multicurrency_checkpoints.sql` (com backfill atômico de `base_amount_cents`), `012_v2_reconciliation_accounting.sql` (com `db_revision` monotônica, `origin='MCP'` em `staging_drafts` e metadados de revisão/contexto/canal em `confirmation_tokens`).
  - Elevação para `version: "2.1.0"`, `contract_version: "2.1"`, `schema_version: "2.1"`, dependência `beancount>=3.0.0,<4.0.0` (`Beancount 3.2.3`) e retrocompatibilidade de importação `.pfo` `1.0`/`1.1` → `2.1` com invalidação automática de `confirmation_tokens` pendentes (`FR-043C`, `NFR-017`).
- **Marco M7 — Fase 7 (`1031800`, `71b4f3e`, `841a860`):**
  - `T-021`: Motor determinístico de regras de auto-categorização (`src/pfo/finance/rules.py`), parsers offline de BR Code TLV/CRC16 e boletos 47/48/44 pós-22/02/2025 + cobrança híbrida + conta transitória (`src/pfo/finance/instruments.py`) e Pix Automático em 3 estados independentes (`src/pfo/finance/pix_auto.py`).
  - `T-022`: DTI duplo e exato em inteiros (`39,996%` não dispara `40%`, mediana 6m sem bônus/13º, cobertura PJ em `src/pfo/finance/dti.py`), Envelopes de Orçamento Mensal em 3 bases (`COMPETENCIA_COMPRA`/`PARCELA`/`CAIXA`, sem dupla contagem de fatura em `src/pfo/finance/envelopes.py`) e estorno parcial de cartão (`card_refunds`).
  - `T-023`: Simulador What-If fisicamente isolado (`src/pfo/finance/what_if.py`: origem `mode=ro` → `sqlite3.backup()` para `:memory:` → fecha origem antes de simular → `PRAGMA foreign_keys = ON` → `snapshot_revision`, zero escrita).
- **Marco M8 — Fase 8 (`11b182b`, `34e916b`, `6eb8560`, `6cb5c37`):**
  - `T-024`: Cofrinhos/Metas por conta e moeda (`src/pfo/finance/goals.py`) exibindo saldo livre negativo nativo sem truncar para zero nem compensar com BRL, integrados ao `Forecast`.
  - `T-025`: Multimoeda determinística (`BRL`/`USD`/`EUR`/`GBP`) com 3 taxas (`HISTORICAL`/`VALUATION`/`SCENARIO`) e transferências cambiais em 2 pernas reais com IOF/tarifa discriminados (`src/pfo/finance/fx.py`), guardas de moeda em transferências/boletos e Ponto de Controle de Saldo de Extrato sem ajuste artificial (`src/pfo/finance/checkpoints.py`).
  - `T-026`: Separação entre deduplicação OFX (`FITID`/`CORRECTFITID` `REPLACE`/`DELETE`) / CSV por lote e ocorrência e reconciliação de movimentos `1:N`/`N:1`/`AMBIGUOUS` com confirmação humana (`src/pfo/finance/reconcile.py`).
  - `T-027`: Camada Contábil Derivada (`src/pfo/accounting/{fixed_assets,reports,beancount_exporter}.py`): DRE Gerencial PJ com competência e depreciação linear mínima, Visão de Caixa, Balanço Patrimonial PF/PJ excluindo metas/limites e exportador `.beancount` em livros separados por perfil validado por `bean-check` com `balance` em D+1.
- **Marco M9 — Fase 9, Testes de Ouro e Auditoria Independente (`9b3f2e3`, `0f20356`, `7f67543`, `49ce915`, `c2bfa8d`, `0fb7b42`):**
  - `T-028`: Atualização de `skills/01_finance_core.md` e `skills/02_wealth_radar.md` e criação de `skills/05_accounting_whatif.md` (`BR-017`/`BR-019`/`BR-034C`).
  - `T-029`: Wrapper `pfo-mcp` via `stdio` puro JSON-RPC 2.0 (`src/pfo/mcp/server.py`, zero daemon HTTP), restrito a 1 perfil autorizado pelo host (`--context`), somente leitura + preparação de rascunhos, bloqueio total de auto-aprovação/`passphrase`/SQL/arquivos e `SQLITE_BUSY` recuperável.
  - `T-030` + Remediação M9: Suíte E2E `tests/e2e/test_v21_golden_and_nfrs.py` (`TC-030A` PJ, `TC-030B` PF, `TC-030`, benchmarks `NFR-016`–`NFR-020`), incremento atômico de `db_revision` em todas as mutações auditadas, quarentena OFX `ALTO_GOLPE`, guarda de `restore` contra âncoras legadas/gatilhos fora do esquema e âncora de aprovação humana fixada em caminho de política do SO com verificação de proprietário/ACL e checklist `H8`.
  - **387 testes verdes (`32/32` TCs)**, `bean-check` `exit 0` em PJ e PF, `ruff`/`mypy --strict` (Windows e Linux) zerados, evidências em `docs/TEST_EVIDENCE_v2.1.md` e aprovação independente unânime (**QA + Code Reviewer + Segurança**).

### Pending on Target VM
- Execução manual pelo Titular dos Spikes `T-001`/`T-002` (`H1`, `H2`, `H5`, `H6`, `H7`) e do gate operacional de custódia de SO `H8` (`pfo-mcp` / `/etc/pfo/human_approver.sha256`) conforme `docs/VM_SPIKES_CHECKLIST.md`.

## [1.0.0] - 2026-12-03

### Added
- **Marco M6 — Release v1.0, E2E, Benchmarks e Hardening de Auditoria (`a8098d4`, `36254c6`, `bb934e3`, `6d62feb`, `fcbfdf6`):**
  - Bateria E2E completa (`tests/e2e/test_full_lifecycle.py`) cobrindo os 5 recortes via CLI e benchmarks reais dos `15/15` NFRs registrados em `docs/TEST_EVIDENCE_v1.0.md` (`20/20` TCs `EXECUTADO — PASSOU`).
  - Trava cooperativa de manutenção (`maintenance_lock`) coordenando `connect()` e `restore`, backup `.bak` com rollback automático e limites de tamanho/expansão `.pfo` (50 MB / 200 MB) e PDF (15 MB / 50 páginas).
  - Publicação atômica de snapshots `.pfo` sem sobrescrita (`fsync` + trava exclusiva `.pfo.publish.lock` + `os.link`), confinamento de caminhos à pasta do banco, rejeição de links simbólicos antes de `resolve()`, consentimento booleano explícito para backup aberto e `--confirm-token` persistido em exportação, poda (`keep_last`), restore em base existente e `purge` com IDs exatos.
  - Camada compartilhada de quarentena em `src/pfo/storage/staging_store.py`, promoção atômica em `BEGIN IMMEDIATE` com `validate_cents` estrito, catálogo público B3 verificável em `src/pfo/wealth/research_sanitizer.py` (`BR-017`), exigência de `https://` em `reputation_http.py`, explicitação de `BR-019` nas 5 *Skills* e `uv sync --frozen` no CI.
  - **54 testes de regressão de segurança e concorrência** em `tests/security/test_audit_remediation.py`, elevando a suíte para **`195 passed, 0 failed, 0 skipped`**, com aprovação independente de QA, Code Reviewer e Segurança.
- **Marco M5 — Alertas Cruzados, Briefing e CLI Completa (`8f7972d`, `T-019`):**
  - `src/pfo/agenda/alerts_bridge.py` (alertas D-3/D-0 e D-5 em fuso IANA atualizados/removidos em cascata) e `src/pfo/agenda/briefing.py` (Briefing Diário/Semanal Unificado).
  - Ligação dos **61 comandos canônicos `kebab-case`** em `src/pfo/cli.py` sob envelope `contract_version: "1.0"`, além de `README.md` completo com guia de instalação na VM.
- **Marcos M2–M4 (`79e03ad`, `T-008`..`T-018`):**
  - Financeiro Core (`bills`, `cards`/`invoices` com `BEGIN IMMEDIATE`, `staging`/`parsers` OFX/CSV/PDF, `forecast`/`reports`), Inteligência Patrimonial (`loans` SAC/Price, `investments` 6 classes + `taxes_br`, `market_client` BCB + fallback offline, `research_sanitizer`, `radar`), E-mail Blindado (`phishing_detector`, `rules_engine`, `bridge`, plug-ins), Agenda Core (`events`, `reconciler`), 5 *Skills* (`00`–`04`) e `LICENSE` (MIT).
- **Marcos M0–M1 (`b6f061d`, `T-001`/`T-002` checklist + `T-003`..`T-007`):**
  - 4 documentos congelados salvos em `docs/`, roteiro `docs/VM_SPIKES_CHECKLIST.md`, `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`, `core/`, `storage/` (SQLite WAL), `portability/` (`.pfo` AES-256-GCM + Argon2id) e contas/transferências `PF↔PJ`.

### Pending on Target VM
- Execução manual pelo Titular dos Spikes `T-001` e `T-002` na VM real com conectores nativos conforme `docs/VM_SPIKES_CHECKLIST.md`.
