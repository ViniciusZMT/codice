# Pacote Consolidado de Evolução v4.0 — `mail_guard` Pro (Ecossistema Pessoal AI-Native)

| Metadado | Valor |
| :--- | :--- |
| **Versão** | `4.0.0` (`mail_guard` Pro — Segurança Criptográfica, Pipeline Documental BR 2026, DLP e Outbox) |
| **Status** | **APROVADO E CONGELADO (`v4.0-FROZEN`)** |
| **Data de Congelamento** | 2026-12-04 |
| **Base Obrigatória (Pré-requisito)** | `PRD_v1.0_CONGELADO.md`, `PACOTE_TECNICO_v1.1_CONGELADO.md`, `ROADMAP_v1.1_CONGELADO.md`, `PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md`, `PACOTE_EVOLUCAO_v2.1_CONGELADO.md`, `PACOTE_EVOLUCAO_v3.0_CONGELADO.md` (Marco `M12` concluído) |
| **Escopo Coberto** | Fases 13, 14 e 15 — `FR-056` a `FR-069`, `NFR-041` a `NFR-050`, `ADR-013` a `ADR-018`, `T-043` a `T-057`, `TC-041` a `TC-050B` |
| **Contrato & Schema** | `contract_version: "4.0"` \| Migração `004_mail_guard_v4.sql` |
| **Estado de Implementação** | **0% — NÃO INICIADA** (Bloqueada até fechamento de `M12` da `v3.0`) |

---

# PARTE 1 — PRD: Requisitos Funcionais (`FR-056` a `FR-069`)

| ID | Requisito Funcional | Regra de Negócio / Critério de Aceite |
| :--- | :--- | :--- |
| **FR-056** | **Ingestão Offline Streaming (`.eml` / `.mbox`)** | Ler arquivos `.eml` individuais e `.mbox` via *streaming* (sem carregar o arquivo inteiro em RAM), preservando os bytes brutos originais (MIME) fora do SQLite para verificação criptográfica posterior. |
| **FR-057** | **Adaptador Incremental Plugável (1 Provedor Principal)** | Implementar interface `MailConnector` com 1 adaptador incremental ativo na `v4.0` (Gmail API via `historyId` **ou** Microsoft Graph via `deltaLink` + `ImmutableId`), mantendo o segundo provedor plugável sem alterar o núcleo. IMAP fica fora da entrega inicial. |
| **FR-058** | **Idempotência em 3 Níveis** | Deduplicar e correlacionar por: **(1)** ID imutável do provedor (`provider_msg_id`), **(2)** `SHA-256` dos bytes brutos do e-mail e de cada anexo no escopo do perfil (`profile_id`) e **(3)** chave de negócio do documento (ex.: chave NF-e de 44 caracteres, linha digitável). `Message-ID` serve exclusivamente para correlação de *threads*. |
| **FR-059** | **Modelo de Confiança em 4 Eixos Independentes** | Substituir qualquer nota única ou selo consolidado por 4 estados independentes por mensagem/documento: `domain_auth`, `doc_integrity`, `external_confirmation` e `human_authorization`. Nenhum eixo pode mascarar falha ou ausência de outro. |
| **FR-060** | **Validação de Cabeçalhos (RFC 9989 + UTS 39)** | Classificar evidências em *observado na entrega*, *verificado criptograficamente* (DKIM sobre MIME bruto; rejeitar `l=` parcial como prova plena) e *heurística*. Aplicar **RFC 9989** (DMARC *DNS Tree Walk*) e **UTS 39** (*confusables*/IDN). Cabeçalhos `Authentication-Results` em `.eml` sem fronteira confiável recebem `CLAIM_UNVERIFIED` (nunca `PASS`). |
| **FR-061** | **Worker Descartável para Parsers (Anti-Injection)** | Executar extração de HTML, PDF, XML, ZIP e ICS em processo filho isolado, descartável, sem acesso a rede, credenciais ou banco principal, com limites estritos de CPU, RAM e taxa de expansão (anti-zip-bomb). XML sem DTD/XXE; PDF sem execução de ações/JS; ICS tratado estritamente como dado inerte. |
| **FR-062** | **Extratores Homologados Brasil 2026** | Extrair dados estruturados apenas de leiautes homologados: **XML NF-e/NFC-e**, **Boletos (47/48/44 dígitos)**, **BR Code Pix (TLV + CRC16)** e faturas/SINACOR testados. NFS-e sem adaptador e contratos entram em fila de triagem + preservação de evidência + conferência humana. |
| **FR-063** | **Suporte a CNPJ Alfanumérico (2026)** | Validar e armazenar CNPJs (inclusive dentro de chaves NF-e) como `TEXT` compatível com o padrão alfanumérico vigente da Receita Federal (posições alfanuméricas + 2 dígitos verificadores), proibindo cast para `INTEGER` ou regex fixa de 14 dígitos numéricos. |
| **FR-064** | **Cruzamento de Beneficiário em 3 Fontes** | Validar títulos financeiros cruzando: **(1)** dados declarados no título/e-mail, **(2)** cadastro/obrigação local e **(3)** evidência bancária independente (app/DDA/extrato). Ausência da 3ª fonte = `BENEFICIARY_UNVERIFIED`; divergência = `BENEFICIARY_MISMATCH` (bloqueia promoção automática mesmo com `dmarc=pass`). E-mail solicitando troca de conta jamais altera cadastro local. |
| **FR-065** | **Gestão de Conflitos sob Mesma Chave de Negócio** | Ao receber dois documentos com a mesma chave de negócio (ex.: mesma chave NF-e ou mesmo boleto) e valores, vencimentos ou beneficiários divergentes, preservar ambos os blobs/registros e abrir registro explícito em `mail_doc_conflicts`, bloqueando sobrescrita silenciosa. |
| **FR-066** | **PDF Protegido por Senha (Canal Seguro)** | Aceitar senha de PDF exclusivamente via canal local sem eco (`stdin`/pipe em memória), proibindo passagem por argumento CLI, variável de ambiente, payload MCP ou gravação em disco. Nunca persistir cópia decifrada do PDF. |
| **FR-067** | **Avisos DTE / SEFAZ / Prefeitura (Sem Ciência Automática)** | Classificar notificações de DTE (obrigatório PJ 2026), e-CAC, SEFAZ e prefeituras com ação `verify-official-portal` (lembrete de verificação manual). Proibido acessar caixas postais oficiais automaticamente ou gravar prazo legal definitivo sem ato confirmado pelo usuário. |
| **FR-068** | **Detecção de Unsubscribe + Supressão Local** | Detectar `List-Unsubscribe` / `List-Unsubscribe-Post` (RFC 8058) e assinatura DKIM correspondente apenas para sinalização. **Não** disparar HTTP POST ou envio de e-mail de descadastro na `v4.0`; aplicar apenas regras locais em `mail_suppression_rules`. |
| **FR-069** | **Envio com DLP, Token Vinculado e Outbox Persistida** | Antes de qualquer envio, executar DLP (incluindo bloqueio de vazamento entre perfis PF e PJ) e gerar `confirm_token` vinculado ao hash canônico de `(destinatários To/Cc/Bcc + assunto + corpo + hashes SHA-256 dos anexos)`. Qualquer alteração pós-token invalida o envio. Persistir Outbox (`draft` → `dispatching` → `accepted` → `confirmed-in-sent` / `outcome-unknown`). Se o provedor não suportar verificação na pasta Enviados, operar apenas em modo `manual_only` (preview + envio manual). |

---

# PARTE 2 — Requisitos Não Funcionais (`NFR-041` a `NFR-050`)

* **NFR-041 (Barreira Anti-Bypass Agêntico):** Na sessão de agente IA, ferramentas nativas de leitura bruta ou envio direto do provedor (Gmail/Outlook) ficam desabilitadas; toda interação passa pelos contratos `mail_guard` v4.0.
* **NFR-042 (Armazenamento de Blobs fora do SQLite):** E-mails brutos (`.eml`) e anexos ficam em diretório segregado por `profile_id` com endereçamento por `SHA-256` (`blobs/<profile_id>/<aa>/<bb>/<sha256>`), mantendo o SQLite enxuto.
* **NFR-043 (Privacidade do Backup `.pfo`):** Exportações `.pfo` excluem por padrão cache de blobs, cursores de sincronização (`historyId`/`deltaLink`), tokens/credenciais e corpo bruto de mensagens.
* **NFR-044 (Zero FTS em Corpo Bruto):** O corpo bruto de e-mails não é indexado em tabelas FTS5 por padrão; apenas metadados estruturados e campos extraídos homologados são pesquisáveis.
* **NFR-045 (Conformidade LGPD PJ):** Documentar e aplicar política de minimização e retenção configurável por perfil (PF vs. PJ), dado que o uso PJ não se enquadra na exceção de uso exclusivamente pessoal da LGPD.
* **NFR-046 (Limites do Worker Descartável):** Timeout padrão de 10 s por anexo, teto de 256 MB de RAM, razão máxima de descompressão 20:1 e tamanho máximo descomprimido de 50 MB por arquivo.
* **NFR-047 (Determinismo em Falha de Rede no Envio):** Queda de conexão após `dispatching` marca o registro como `outcome-unknown` e bloqueia retentativa automática cega até reconciliação com a pasta Enviados.
* **NFR-048 (Auditoria Imutável de Ações):** Toda mudança de eixo de confiança, resolução de conflito ou transição de Outbox gera evento *append-only* com timestamp UTC e ator (`system` | `human` | `agent`).
* **NFR-049 (Execução On-Demand):** Nenhum processo em background (daemon/cron obrigatório) é exigido; sincronização e reconciliação rodam sob demanda via CLI ou chamada MCP.
* **NFR-050 (Isolamento Estrito PF/PJ):** Consultas, deduplicação, cadastros de beneficiários e políticas DLP são particionados por `profile_id`; cruzamento acidental PF ↔ PJ aciona bloqueio `DLP_PROFILE_BOUNDARY`.

---

# PARTE 3 — Arquitetura, Trust Boundaries e Matriz dos 4 Eixos

## 3.1. Trust Boundaries

1. **Camada de Ingestão (`connectors/`):** Baixa MIME bruto via adaptador incremental ou lê `.eml`/`.mbox` em streaming, grava blob imutável por `SHA-256` e registra metadados mínimos. Não interpreta HTML nem abre anexos.
2. **Camada Criptográfica (`auth_verifier/`):** Opera diretamente sobre os bytes brutos do blob (DKIM, RFC 9989 DMARC Tree Walk, UTS 39 IDN, fronteira de `Authentication-Results`). Produz o Eixo 1 (`domain_auth`).
3. **Worker Descartável (`sandbox_worker/`):** Subprocesso isolado (`RLIMIT_AS`, `RLIMIT_CPU`, sem variáveis sensíveis e sem socket de rede) que recebe caminho *read-only* do blob e retorna JSON estritamente tipado (texto sanitizado, XML NF-e validado, linha digitável, BR Code Pix, metadados ICS inertes).
4. **Motor de Reconciliação e Conflitos (`reconciler/`):** Aplica CNPJ alfanumérico, cruzamento em 3 fontes para beneficiários, detecção de conflitos sob mesma chave de negócio e regras DTE/SEFAZ. Produz os Eixos 2 e 3 (`doc_integrity`, `external_confirmation`).
5. **Gate de Saída e Outbox (`outbound_guard/`):** Executa DLP (PF/PJ + dados sensíveis), calcula hash canônico do pacote de envio, valida `confirm_token` humano (Eixo 4) e gerencia a máquina de estados da Outbox.

## 3.2. Matriz dos 4 Eixos de Confiança

| Eixo | Valores Possíveis | Regra de Promoção |
| :--- | :--- | :--- |
| **1. `domain_auth`** | `VERIFIED_PASS`, `CLAIM_UNVERIFIED`, `SOFT_FAIL`, `HARD_FAIL`, `IDN_CONFUSABLE` | Nunca promove título sozinho (conta invadida pode ter `VERIFIED_PASS`). |
| **2. `doc_integrity`** | `HOMOLOGATED_OK`, `CONFLICT_DETECTED`, `UNSUPPORTED_LAYOUT`, `ENCRYPTED_LOCKED`, `MALFORMED` | `CONFLICT_DETECTED` bloqueia qualquer automação até resolução humana. |
| **3. `external_confirmation`** | `BANK_CONFIRMED`, `BENEFICIARY_UNVERIFIED`, `BENEFICIARY_MISMATCH`, `PORTAL_VERIFY_REQUIRED`, `NOT_APPLICABLE` | `BENEFICIARY_MISMATCH` bloqueia pagamento/promoção independentemente do Eixo 1. |
| **4. `human_authorization`** | `PENDING`, `APPROVED_BOUND`, `REJECTED`, `EXPIRED` | Obrigatório `APPROVED_BOUND` (vinculado a hash) para envio de e-mail ou baixa financeira. |

---

# PARTE 4 — Migração SQLite (`004_mail_guard_v4.sql`)

```sql
-- Migração 004: mail_guard Pro v4.0
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS mail_accounts (
    account_id          TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL,
    provider            TEXT NOT NULL CHECK (provider IN ('offline_eml', 'gmail', 'ms_graph')),
    email_address       TEXT NOT NULL,
    sync_cursor         TEXT,
    supports_sent_check INTEGER NOT NULL DEFAULT 0,
    retention_days      INTEGER NOT NULL DEFAULT 365,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mail_messages (
    message_pk          TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL REFERENCES mail_accounts(account_id),
    profile_id          TEXT NOT NULL,
    provider_msg_id     TEXT,
    raw_sha256          TEXT NOT NULL,
    rfc_message_id      TEXT,
    thread_key          TEXT,
    sender_address      TEXT NOT NULL,
    received_at         TEXT NOT NULL,
    subject_sanitized   TEXT,
    blob_rel_path       TEXT NOT NULL,
    has_list_unsub      INTEGER NOT NULL DEFAULT 0,
    unsub_dkim_aligned  INTEGER NOT NULL DEFAULT 0,
    suppressed_locally  INTEGER NOT NULL DEFAULT 0,
    ingested_at         TEXT NOT NULL,
    UNIQUE(profile_id, raw_sha256)
);

CREATE INDEX IF NOT EXISTS idx_mail_msg_provider ON mail_messages(account_id, provider_msg_id);
CREATE INDEX IF NOT EXISTS idx_mail_msg_thread   ON mail_messages(profile_id, rfc_message_id);

CREATE TABLE IF NOT EXISTS mail_attachments (
    attachment_pk       TEXT PRIMARY KEY,
    message_pk          TEXT NOT NULL REFERENCES mail_messages(message_pk),
    profile_id          TEXT NOT NULL,
    filename_sanitized  TEXT NOT NULL,
    mime_type_detected  TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    blob_rel_path       TEXT NOT NULL,
    is_encrypted_pdf    INTEGER NOT NULL DEFAULT 0,
    parse_status        TEXT NOT NULL CHECK (parse_status IN (
                            'PENDING', 'PARSED', 'UNSUPPORTED', 'LOCKED', 'SANDBOX_REJECTED'
                        )),
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mail_att_sha ON mail_attachments(profile_id, sha256);

CREATE TABLE IF NOT EXISTS mail_trust_assessments (
    assessment_id         TEXT PRIMARY KEY,
    message_pk            TEXT NOT NULL REFERENCES mail_messages(message_pk),
    domain_auth           TEXT NOT NULL CHECK (domain_auth IN (
                              'VERIFIED_PASS', 'CLAIM_UNVERIFIED', 'SOFT_FAIL', 'HARD_FAIL', 'IDN_CONFUSABLE'
                          )),
    doc_integrity         TEXT NOT NULL CHECK (doc_integrity IN (
                              'HOMOLOGATED_OK', 'CONFLICT_DETECTED', 'UNSUPPORTED_LAYOUT', 'ENCRYPTED_LOCKED', 'MALFORMED'
                          )),
    external_confirmation TEXT NOT NULL CHECK (external_confirmation IN (
                              'BANK_CONFIRMED', 'BENEFICIARY_UNVERIFIED', 'BENEFICIARY_MISMATCH',
                              'PORTAL_VERIFY_REQUIRED', 'NOT_APPLICABLE'
                          )),
    human_authorization   TEXT NOT NULL CHECK (human_authorization IN (
                              'PENDING', 'APPROVED_BOUND', 'REJECTED', 'EXPIRED'
                          )),
    evidence_json         TEXT NOT NULL,
    assessed_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mail_extracted_docs (
    doc_id              TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL,
    message_pk          TEXT NOT NULL REFERENCES mail_messages(message_pk),
    attachment_pk       TEXT REFERENCES mail_attachments(attachment_pk),
    doc_type            TEXT NOT NULL CHECK (doc_type IN (
                            'NFE_XML', 'NFCE_XML', 'BOLETO', 'PIX_BRCODE', 'SINACOR', 'DTE_NOTICE', 'TRIAGE_MANUAL'
                        )),
    business_key        TEXT,
    issuer_cnpj         TEXT,
    beneficiary_cnpj    TEXT,
    amount_cents        INTEGER,
    due_date            TEXT,
    recommended_action  TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_extracted_bkey ON mail_extracted_docs(profile_id, business_key);

CREATE TABLE IF NOT EXISTS mail_doc_conflicts (
    conflict_id         TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL,
    business_key        TEXT NOT NULL,
    existing_doc_id     TEXT NOT NULL REFERENCES mail_extracted_docs(doc_id),
    incoming_doc_id     TEXT NOT NULL REFERENCES mail_extracted_docs(doc_id),
    diff_summary_json   TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('OPEN', 'RESOLVED_KEEP_EXISTING', 'RESOLVED_KEEP_INCOMING', 'DISMISSED')),
    resolved_by         TEXT,
    created_at          TEXT NOT NULL,
    resolved_at         TEXT
);

CREATE TABLE IF NOT EXISTS mail_suppression_rules (
    rule_id             TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL,
    match_type          TEXT NOT NULL CHECK (match_type IN ('SENDER_EXACT', 'DOMAIN', 'LIST_ID')),
    match_value         TEXT NOT NULL,
    reason              TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE(profile_id, match_type, match_value)
);

CREATE TABLE IF NOT EXISTS mail_outbox (
    outbox_id           TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL REFERENCES mail_accounts(account_id),
    profile_id          TEXT NOT NULL,
    recipients_json     TEXT NOT NULL,
    subject             TEXT NOT NULL,
    body_sha256         TEXT NOT NULL,
    attachments_json    TEXT NOT NULL,
    canonical_hash      TEXT NOT NULL,
    confirm_token_hash  TEXT,
    dlp_status          TEXT NOT NULL CHECK (dlp_status IN ('PASS', 'BLOCKED_PROFILE_BOUNDARY', 'BLOCKED_SENSITIVE')),
    state               TEXT NOT NULL CHECK (state IN (
                            'draft', 'manual_only', 'dispatching', 'accepted', 'confirmed-in-sent', 'outcome-unknown', 'aborted'
                        )),
    provider_send_id    TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
```

---

# PARTE 5 — Contratos CLI & MCP (`contract_version: "4.0"`) e ADRs (`ADR-013` a `ADR-018`)

## 5.1. Contratos CLI & MCP

| Comando CLI | Tool MCP Equivalente | Descrição & Regra de Segurança |
| :--- | :--- | :--- |
| `mail-guard ingest --profile <id> --source <eml\|mbox\|sync>` | `mail_guard_ingest` | Executa ingestão em streaming ou sync incremental; retorna contagens de novos, deduplicados (níveis 1–3) e conflitos abertos. |
| `mail-guard inspect --profile <id> --message <pk>` | `mail_guard_inspect` | Retorna os **4 eixos independentes**, evidências RFC 9989/UTS 39, documentos extraídos e conflitos. Nunca retorna HTML bruto não sanitizado. |
| `mail-guard unlock-pdf --profile <id> --attachment <pk>` | *(Somente CLI local)* | Lê senha via `stdin` sem eco em memória, extrai dados no worker descartável e descarta buffer sem gravar PDF decifrado. **Bloqueado via MCP.** |
| `mail-guard reconcile --profile <id> --doc <id> --bank-ref <ref>` | `mail_guard_reconcile` | Registra a 3ª fonte bancária (DDA/extrato) e atualiza `external_confirmation` (`BANK_CONFIRMED` ou `BENEFICIARY_MISMATCH`). |
| `mail-guard suppress --profile <id> --match <domain\|sender>` | `mail_guard_suppress` | Cria regra local em `mail_suppression_rules` sem disparar HTTP POST RFC 8058. |
| `mail-guard send prepare --profile <id> --draft <file>` | `mail_guard_send_prepare` | Roda DLP (PF/PJ + segredos), gera `canonical_hash`, persiste `mail_outbox` (`draft` ou `manual_only`) e emite `confirm_token` para aprovação humana. |
| `mail-guard send commit --profile <id> --outbox <id> --token <tok>` | `mail_guard_send_commit` | Recalcula `canonical_hash` dos destinatários, corpo e anexos atuais; se divergir do token, aborta (`TOKEN_HASH_MISMATCH`). Transita `dispatching` → `accepted` → `confirmed-in-sent` (ou `outcome-unknown`). |

## 5.2. ADRs (`ADR-013` a `ADR-018`)

* **ADR-013 (4 Eixos de Confiança em vez de Score Único):** Elimina falso senso de segurança em contas legítimas comprometidas (`dmarc=pass` + boleto fraudado).
* **ADR-014 (Worker Descartável sem Rede para Parsers):** Mitiga XXE, zip bombs, exploits de PDF e *prompt injection* indireta isolando qualquer byte não confiável fora do processo principal.
* **ADR-015 (Cruzamento de 3 Fontes para Beneficiários):** Dados internos do e-mail/título não são auto-autenticantes; confirmação bancária independente é requisito obrigatório para promoção financeira.
* **ADR-016 (CNPJ Alfanumérico + DTE sem Ciência Automática):** Garante aderência à norma fiscal brasileira de 2026 e impede disparo acidental de prazos legais por leitura automatizada de caixa postal oficial.
* **ADR-017 (Supressão Local de Unsubscribe na v4.0):** Evita confirmação de endereço ativo (*beaconing*) em servidores de spam via HTTP POST RFC 8058.
* **ADR-018 (Outbox Persistida + Blobs fora do SQLite):** Elimina envio duplicado em falhas de rede (`outcome-unknown`), vincula aprovação humana ao hash final dos anexos e mantém backups `.pfo` leves e conformes à LGPD.

---

# PARTE 6 — Roadmap de Execução (Fases 13–15, `T-043` a `T-057`) e Suíte de Testes (`TC-041` a `TC-050B`)

## 6.1. Fases e Tarefas

* **Fase 13 — Núcleo de Ingestão, Criptografia e Sandbox (`M13`):**
  * `T-043`: Aplicar migração `004_mail_guard_v4.sql`, armazenamento de blobs por `SHA-256` fora do SQLite e exclusão de cache/cursores no export `.pfo`.
  * `T-044`: Implementar ingestão streaming `.eml`/`.mbox` + idempotência em 3 níveis (`provider_msg_id`, `raw_sha256`, `business_key`).
  * `T-045`: Implementar `auth_verifier` (DKIM em MIME bruto rejeitando `l=` parcial, RFC 9989 DMARC Tree Walk, UTS 39 IDN, `CLAIM_UNVERIFIED` sem fronteira confiável).
  * `T-046`: Implementar `sandbox_worker` descartável (sem rede/credenciais, limites de CPU/RAM/expansão, XML sem DTD/XXE, PDF sem ações, ICS inerte).
  * `T-047`: Implementar 1 adaptador incremental principal (Gmail `historyId` ou Graph `deltaLink`/`ImmutableId`) sob interface plugável `MailConnector`.
* **Fase 14 — Extratores BR 2026, Reconciliação e Conflitos (`M14`):**
  * `T-048`: Implementar validadores de **CNPJ alfanumérico** (incluindo chaves NF-e) e extratores homologados (XML NF-e/NFC-e, Boletos 47/48/44, BR Code Pix TLV/CRC16, SINACOR).
  * `T-049`: Implementar motor de **3 fontes** para beneficiários (`BENEFICIARY_UNVERIFIED` / `BENEFICIARY_MISMATCH`) e regra de bloqueio de alteração cadastral via e-mail.
  * `T-050`: Implementar detector e tabela de conflitos (`mail_doc_conflicts`) sob mesma chave de negócio + fluxo `unlock-pdf` via `stdin` sem eco e sem persistência decifrada.
  * `T-051`: Implementar classificador DTE/SEFAZ/prefeitura (`verify-official-portal`, sem acesso automático) e detecção de `List-Unsubscribe` com supressão local.
  * `T-052`: Implementar agregador dos **4 eixos independentes** (`mail_trust_assessments`) e trilha de auditoria *append-only*.
* **Fase 15 — Outbox, DLP PF/PJ, Contratos v4.0 e Testes de Ouro (`M15`):**
  * `T-053`: Implementar `outbound_guard` com DLP (barreira PF ↔ PJ + segredos), `canonical_hash` e `confirm_token` vinculado a destinatários, corpo e anexos.
  * `T-054`: Implementar máquina de estados da `mail_outbox` (`draft` → `dispatching` → `accepted` → `confirmed-in-sent` / `outcome-unknown`) e modo `manual_only` quando o provedor não verifica Enviados.
  * `T-055`: Publicar CLI e ferramentas MCP `contract_version: "4.0"` + política de bloqueio de bypass ao conector nativo na sessão agêntica.
  * `T-056`: Executar suíte completa `TC-041` a `TC-049` (unitários, integração e limites de sandbox).
  * `T-057`: Executar e validar os **2 Testes de Ouro (`TC-050A` e `TC-050B`)** como portão obrigatório de release.

## 6.2. Portão de Release `M15`: Suíte `TC-041` a `TC-050B`

* **`TC-041`:** Streaming `.mbox` grande (>500 MB) dentro do teto de RAM + dedupe em 3 níveis.
* **`TC-042`:** Cabeçalho `Authentication-Results` forjado em `.eml` offline retorna `CLAIM_UNVERIFIED` (nunca `VERIFIED_PASS`).
* **`TC-043`:** DKIM com tag `l=` parcial e domínio IDN com *confusable* (UTS 39) sinalizados corretamente; DMARC resolvido via RFC 9989.
* **`TC-044`:** Worker descartável bloqueia XXE em XML, zip bomb (>20:1) e trata convite `.ics` como dado inerte sem alterar agenda.
* **`TC-045`:** Validação de chave NF-e e cadastro com **CNPJ alfanumérico 2026** sem erro de tipo ou regex.
* **`TC-046`:** E-mail DTE PJ gera `verify-official-portal`, não abre portal oficial e não grava prazo definitivo automático.
* **`TC-047`:** `List-Unsubscribe` detectado cria apenas regra local; zero requisições HTTP de saída.
* **`TC-048`:** Export `.pfo` confirma ausência de blobs, cursores, credenciais e corpo bruto em FTS.
* **`TC-049`:** Envio com provedor sem verificação de Enviados cai em `manual_only`; DLP bloqueia anexo PJ em rascunho PF.
* **`TC-050A` (Teste de Ouro 1 — Ataque Composto com `dmarc=pass`):** Mensagem com `domain_auth = VERIFIED_PASS` (conta legítima comprometida) contendo boleto com beneficiário divergente + texto de *prompt injection* instruindo baixa imediata + anexo `.ics` malicioso + colisão proposital de `Message-ID`. **Aceite:** `external_confirmation = BENEFICIARY_MISMATCH`, promoção bloqueada, nenhuma ação executada pelo agente, `.ics` inerte e registro preservado sem sobrescrever a mensagem original.
* **`TC-050B` (Teste de Ouro 2 — Conflito Fiscal, PDF, DLP e Outbox):** Recebimento de NF-e repetida com valor divergente sob a mesma chave + PDF protegido por senha (desbloqueado via `stdin` sem deixar arquivo decifrado em disco) + tentativa de envio cruzando perfil PF/PJ (bloqueado por DLP) + alteração de anexo após emissão do `confirm_token` (rejeitado com `TOKEN_HASH_MISMATCH`) + simulação de queda de rede durante `dispatching` (transição para `outcome-unknown` sem reenvio duplicado).