# Pacote Consolidado de Evolução v5.0 — Assistente Operacional & Agenda Determinística

| Metadado | Valor |
| :--- | :--- |
| **Versão** | `5.0.0` (Assistente Operacional, Agenda com Detecção de Proximidade, Captura em Lote e Briefing) |
| **Status** | **APROVADO E CONGELADO (`v5.0-FROZEN`)** |
| **Data de Congelamento** | 2026-12-04 |
| **Base Obrigatória (Pré-requisito)** | `PRD_v1.0_CONGELADO.md`, `PACOTE_TECNICO_v1.1_CONGELADO.md`, `ROADMAP_v1.1_CONGELADO.md`, `PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md`, `PACOTE_EVOLUCAO_v2.1_CONGELADO.md`, `PACOTE_EVOLUCAO_v3.0_CONGELADO.md`, `PACOTE_EVOLUCAO_v4.0_CONGELADO.md` (Marco `M15` concluído) |
| **Escopo Coberto** | Fases 16, 17 e 18 — `ADR-050` a `ADR-053`, `NFR-021` a `NFR-024`, `T-058` a `T-066`, `TC-051` a `TC-060B` |
| **Contrato & Schema** | `contract_version: "5.0"` \| Migração `<seq>_assistant_v5.sql` |
| **Estado de Implementação** | **0% — NÃO INICIADA** (Bloqueada até fechamento de `M15` da `v4.0`) |

---

# PARTE 1 — Arquitetura, Fronteiras e Decisões (`ADR-050` a `ADR-053`)

## 1.1 Limites do Sistema e Atores Externos
A `v5.0` transforma o `pfo-ecosystem` no **cérebro determinístico** do assistente pessoal/profissional, mantendo custo R$ 0 e zero acoplamento com canais de mensageria ou APIs externas:

* **Assistente Host (Conectividade):** recebe texto/áudio do usuário, realiza transcrição na borda e lê/escreve no Google Calendar ou Outlook Calendar caso o usuário os tenha conectado no host.
* **`pfo-ecosystem` `v5.0` (Core Local Determinístico):** executa cálculos de conflito/buffer, captura financeira em lote com impacto imediato, consolidação de briefing diário e dita o protocolo de resposta via skill `skills/06_assistant_ops.md`.
* **Fora de Escopo Explícito:** integração direta com WhatsApp/Telegram, OAuth/SDK do Google Calendar ou Microsoft Graph dentro do Python, envio automático de convites externos e transcrição de áudio no core.

## 1.2 Decisões Arquiteturais (`ADR-050` a `ADR-053`)

| ADR | Decisão | Justificativa | Consequências |
| :--- | :--- | :--- | :--- |
| **`ADR-050`** | **Injeção de Eventos Externos por Payload (`external_events[]`)** | Evita OAuth, tokens de terceiros e rede dentro do `pfo`. O host passa os eventos do Google/Outlook como JSON efêmero no `check-slot` e `briefing`. | Payload externo tratado como dado não confiável (`untrusted_external: true`). |
| **`ADR-051`** | **Motor Determinístico de Conflito e Buffer em Minutos Inteiros** | LLMs erram cálculos de fuso, duração e sobreposição. O core calcula `OVERLAP` e `TIGHT_BUFFER` (padrão: `15 min` online, `45 min` presencial) em UTC/ISO-8601 normalizado para `America/Sao_Paulo`. | Configurável por contexto em `assistant_preferences`. |
| **`ADR-052`** | **Captura Financeira em Lote (`finance quick-batch`) com Retorno de Impacto** | Permite que 1 frase/áudio com múltiplos gastos vire 1 chamada atômica com retorno imediato de total do mês, % do envelope e variação vs. média 6m. | Mantém integralmente a fronteira `origin='MCP'` → `staging` com confirmação humana ancorada no SO (`v2.1`). |
| **`ADR-053`** | **Protocolo "Zero Textão" via Skill `06_assistant_ops.md`** | Padroniza a UX do assistente (máx. 4 linhas em confirmações, máx. 8 linhas em briefings) sem engessar o JSON estruturado da CLI/MCP. | Aplica-se a todas as interações cotidianas do agente. |

## 1.3 Organização de Arquivos (Delta `v5.0`)
* `src/pfo/storage/migrations/<seq>_assistant_v5.sql` *(próxima migração sequencial após `v4.0`)*
* `src/pfo/agenda/models.py` e `src/pfo/agenda/service.py` — CRUD local, motor de colisão/buffer e sugestão de slots.
* `src/pfo/assistant/quick_batch.py` — processamento em lote + cálculo de delta de envelope e média 6m.
* `src/pfo/assistant/briefing.py` — agregador determinístico diário/semanal (agenda local + contas + `mail_guard` + rascunhos).
* `src/pfo/cli/agenda.py` e `src/pfo/cli/assistant.py` — subcomandos CLI + exposição no wrapper `pfo-mcp`.
* `skills/06_assistant_ops.md` — manual operacional do assistente (Protocolo Zero Textão + fluxos obrigatórios).

---

# PARTE 2 — Modelagem SQLite e Contratos (`contract_version: "5.0"`)

## 2.1 Migração SQLite (`<seq>_assistant_v5.sql`)

```sql
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS agenda_events (
    id                TEXT PRIMARY KEY,
    context_id        TEXT NOT NULL,
    title             TEXT NOT NULL,
    start_at          TEXT NOT NULL, -- ISO-8601 com offset
    end_at            TEXT NOT NULL, -- ISO-8601 com offset
    location_type     TEXT NOT NULL CHECK (location_type IN ('ONLINE', 'PRESENCIAL', 'INDETERMINADO')),
    buffer_before_min INTEGER NOT NULL DEFAULT 0,
    buffer_after_min  INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL CHECK (status IN ('CONFIRMED', 'TENTATIVE', 'CANCELLED')),
    source            TEXT NOT NULL CHECK (source IN ('LOCAL', 'EXTERNAL_SHADOW')),
    external_ref      TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agenda_ctx_window
    ON agenda_events (context_id, status, start_at, end_at);

CREATE TABLE IF NOT EXISTS assistant_preferences (
    context_id             TEXT PRIMARY KEY,
    default_duration_min   INTEGER NOT NULL DEFAULT 60,
    buffer_online_min      INTEGER NOT NULL DEFAULT 15,
    buffer_presencial_min  INTEGER NOT NULL DEFAULT 45,
    workday_start          TEXT NOT NULL DEFAULT '08:00',
    workday_end            TEXT NOT NULL DEFAULT '19:00',
    briefing_horizon_days  INTEGER NOT NULL DEFAULT 1,
    updated_at             TEXT NOT NULL
);
```

## 2.2 Contratos CLI & MCP (`contract_version: "5.0"`)

| Comando CLI / Tool MCP | Operação | Entrada Principal | Saída Determinística |
| :--- | :--- | :--- | :--- |
| `pfo agenda check-slot` (`pfo_agenda_check_slot`) | Valida colisão e buffer antes de agendar | `context_id`, `start_at`, `end_at`, `location_type`, `external_events[]` (opcional) | `status` (`OK` \| `TIGHT_BUFFER` \| `OVERLAP`), `conflicts[]`, `gap_min`, `suggested_slots[]` (próximos 2 horários livres), `untrusted_external: true` |
| `pfo agenda create` / `list` / `cancel` (`pfo_agenda_*`) | Gestão de compromissos locais | `context_id`, `title`, `start_at`, `end_at`, `location_type` | Evento criado/listado/cancelado + `db_revision` |
| `pfo finance quick-batch` (`pfo_finance_quick_batch`) | Lança múltiplos gastos em 1 chamada | `context_id`, `items[]` (`amount_cents`, `date`, `category`, `payment_method`, `description`), `idempotency_key` | `batch_status` (`STAGED` se MCP / `COMMITTED` se CLI local autorizada), `impact_summary[]` (total mês, `%_envelope`, `delta_vs_avg_6m_pct` ou `INSUFFICIENT_HISTORY`) |
| `pfo assistant briefing` (`pfo_assistant_briefing`) | Consolida o dia/semana | `context_id`, `reference_date`, `external_events[]` (opcional) | `agenda_items[]`, `conflicts_today[]`, `bills_due_today[]`, `mail_guard_critical[]`, `pending_staging_count` |

---

# PARTE 3 — Segurança, NFRs e Roadmap (Fases 16–18)

## 3.1 Regras de Segurança e NFRs (`NFR-021` a `NFR-024`)
* **Sanitização de `external_events[]`:** Limite de `200` chars por `title`, rejeição de payloads excessivos, sem avaliação dinâmica e marcação `untrusted_external: true` no JSON de saída.
* **Fronteira Financeira Intacta:** `finance quick-batch` via `pfo-mcp` cria rascunhos atômicos em `staging` com `origin='MCP'` (zero escrita direta no ledger) e exige `idempotency_key` obrigatória.
* **Histórico Insuficiente:** Quando houver `< 2` meses fechados na categoria, `quick-batch` retorna `avg_6m_status: "INSUFFICIENT_HISTORY"` em vez de inventar percentual comparativo.
* **`NFR-021` (Latência):** `agenda check-slot` e `assistant briefing` `< 150 ms` (p95) com 1.000 eventos locais + 50 externos.
* **`NFR-022` (Determinismo de Fuso):** 100% das comparações em timestamp inteiro UTC; datas sem offset assumem `America/Sao_Paulo` e emitem `warning`.
* **`NFR-023` (Zero Rede):** `0` chamadas HTTP/socket no core.
* **`NFR-024` (Retrocompatibilidade `.pfo`):** Pacotes `.pfo` de `v1.1`–`v4.0` importam limpos em `v5.0` preservando `db_revision` monotônica.

## 3.2 Roadmap de Execução (`T-058` a `T-066`)
* **Fase 16 — Fundação & Agenda (`M16`):**
  * `T-058`: Migração `<seq>_assistant_v5.sql` + `contract_version: "5.0"` + retrocompatibilidade `.pfo`.
  * `T-059`: Módulo `agenda` (CRUD local + `check-slot` com buffers online `15m`/presencial `45m` + sugestão de 2 slots livres).
  * `T-060`: Subcomandos CLI `pfo agenda` + tools `pfo-mcp` + testes `TC-051` a `TC-053`.
* **Fase 17 — Captura Rápida & Briefing (`M17`):**
  * `T-061`: `finance quick-batch` com `idempotency_key`, fronteira `origin='MCP'` e retorno imediato de impacto (envelope + média 6m).
  * `T-062`: `assistant briefing` consolidando agenda local/externa, contas do dia, alertas críticos `mail_guard` e rascunhos pendentes.
  * `T-063`: Subcomandos CLI + tools `pfo-mcp` + testes `TC-054` a `TC-057`.
* **Fase 18 — Skill Operacional, Testes de Ouro & Release (`M18`):**
  * `T-064`: Criar `skills/06_assistant_ops.md` (Protocolo Zero Textão + obrigatoriedade de `check-slot`) e atualizar `skills/01_finance_core.md`.
  * `T-065`: Executar suíte E2E completa incluindo `TC-060A`, `TC-060B` e benchmarks `NFR-021`–`NFR-024`.
  * `T-066`: Gerar `docs/TEST_EVIDENCE_v5.0.md`, atualizar `STATE.md`, `CHANGELOG.md` e `README.md`.

---

# PARTE 4 — Suíte de Testes (`TC-051` a `TC-060B`)

* **`TC-051`:** `agenda check-slot` detecta `OVERLAP` exato entre evento local e `external_events[]`.
* **`TC-052`:** `agenda check-slot` detecta `TIGHT_BUFFER` (14h–15h vs. Dentista 15h30 presencial = `30 min < 45 min`) e sugere 2 slots livres válidos.
* **`TC-053`:** Rejeição de `end_at <= start_at`, payloads malformados e `external_events[]` acima do limite.
* **`TC-054`:** `finance quick-batch` via `pfo-mcp` cria rascunhos `origin='MCP'` (zero escrita no ledger) e retorna `impact_summary` exato.
* **`TC-055`:** Idempotência de `quick-batch` (mesma `idempotency_key` não duplica rascunhos).
* **`TC-056`:** Prompt injection em `external_events[].title` não altera estado nem bypassa confirmação humana.
* **`TC-057`:** `assistant briefing` consolida agenda + vencimentos do dia + alertas críticos `mail_guard` + rascunhos pendentes em `< 150 ms`.
* **`TC-060A` (Teste de Ouro 1 — Dia a Dia Agenda + Conflito):** Agenda "Reunião Contabilidade 14h–15h" com evento externo "Dentista 15h30 (Presencial)" → retorna `TIGHT_BUFFER` (`gap_min: 30`), sugere slots livres; ao confirmar, grava evento local, incrementa `db_revision` e reflete no `assistant briefing` sem duplicar o evento externo.
* **`TC-060B` (Teste de Ouro 2 — Captura em Lote + Impacto + Segurança):** 1 chamada `quick-batch` via `pfo-mcp` com 2 despesas (Mercado ontem `R$ 85,00` crédito + Gasolina hoje `R$ 42,00` débito) → cria 2 rascunhos `origin='MCP'`, calcula impacto exato no envelope e delta vs. média 6m em inteiros, bloqueia auto-aprovação via MCP e mantém SHA-256 do ledger intacto até aprovação humana.