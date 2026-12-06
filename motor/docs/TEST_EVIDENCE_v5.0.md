# Evidências de testes e auditoria — Release `v5.0.0` (`M18`)

**Baseline auditada:** `fd08c02205c83fc1a78a2b7b8e500b8f168bb367` (`fd08c02`), 10 commits sobre `2f30f0a` (`v4.0.0`). **Data da coleta local:** 2026-12-05, Windows, Python 3.14.9 e pytest 8.4.2. **Estado:** **COMPLETED** — código aprovado por unanimidade nas 3 auditorias independentes (`fd08c02`) e gate integral pós-`T-066` concluído pelo Master Orchestrator (`990 passed in 521.29s`, `0 failed`, `0 skipped`, tag local `v5.0.0`, sem `git push`).

| Metadado | Valor verificado |
| --- | --- |
| Aplicação, contrato e esquema | `version: "5.0.0"`, `contract_version: "5.0"` e `schema_version: "5.0"` |
| Migrações SQLite | 19, de `001_core.sql` a [`019_assistant_v5.sql`](../src/pfo/storage/migrations/019_assistant_v5.sql) |
| Interface MCP | 28 ferramentas registradas, via `stdio` e com perfil fixado |
| Manuais operacionais | 8 arquivos Markdown em [`skills/`](../skills), incluindo `06_investments_pro.md` e `06_assistant_ops.md` |

Escopo e critérios na [especificação congelada v5.0](PACOTE_EVOLUCAO_v5.0_CONGELADO.md).

## 1. Portões e origem das evidências

No Windows, os comandos locais usaram os executáveis do ambiente virtual do projeto. A checagem Linux nativa usou contêiner descartável com dependências do mesmo lock. Os resultados textuais abaixo são os da coleta em `fd08c02`. A suíte acumulada e os pareceres são citados com sua origem e não equivalem à reexecução no commit documental.

| Comando | Saída observada ou reportada | Origem |
| --- | --- | --- |
| `ruff check .` | `All checks passed!` | Local, saída 0 |
| `ruff format --check .` | `196 files already formatted` | Local, saída 0 |
| `mypy --strict src/pfo` | `Success: no issues found in 108 source files` | Windows local, saída 0 |
| `mypy --strict --platform linux --cache-dir .mypy_cache_linux src/pfo` | `Success: no issues found in 108 source files` | Alvo Linux analisado a partir do Windows, saída 0 |
| `mypy --strict src/pfo` | `Success: no issues found in 108 source files` | Linux nativo em contêiner, CPython 3.12.16, saída 0 |
| `uv lock --check --offline` | `Resolved 36 packages in 2ms` | Local, saída 0 |
| `pfo core version` | Envelope JSON literal abaixo | Local, saída 0 |
| `pytest -v -s tests/e2e/test_v5_golden_assistant.py` | `4 passed in 26.09s` | Local, saída 0 |
| `pytest -q` dirigido a T-060/T-063 (filtro abaixo) | `13 passed, 7 deselected in 39.60s` | Local, saída 0. Casos excluídos pelo filtro não são testes pulados. |
| `pytest -q` | `990 passed in 521.29s (0:08:41)`, 0 falhas e 0 pulados | Gate integral pós-`T-066` executado em `4d7f306` pelo Master Orchestrator (`exit 0`). Revalida também os `990 passed in 481.28s` reportados em `fd08c02`. |
| `pytest -v -s tests/e2e/test_v5_golden_assistant.py` (gate final `4d7f306`) | `4 passed in 22.21s` (`check-slot CLI p95=34.65ms`, `check-slot MCP p95=8.86ms`, `briefing CLI p95=82.36ms`, `briefing MCP p95=67.44ms`) | Gate final pós-`T-066` em `4d7f306` (`exit 0`), todos os `p95` e `max` (`<= 92.29ms`) abaixo de `150 ms`. |

```json
{"contract_version":"5.0","ok":true,"data":{"app":"pfo-ecosystem","version":"5.0.0","contract_version":"5.0","mode":"headless-cli"},"warnings":[],"error":null}
```

Comando da bateria dirigida local:

```bash
python -m pytest -q tests/integration/test_t060_agenda_cli_mcp.py tests/integration/test_t063_assistant_cli_mcp.py -k 'tc051 or tc052 or tc053 or tc054 or tc055 or tc056 or tc057 or independent or truncated'
```

## 2. Matriz acumulada — `TC-001` a `TC-060B`

### 2.1 Casos anteriores

As matrizes versionadas são a referência por caso. A suíte de 990 testes reportada para `fd08c02` é a evidência de regressão acumulada desta baseline.

| Casos | Evidência histórica detalhada |
| --- | --- |
| `TC-001`–`TC-020` | [v1.0 / M6](TEST_EVIDENCE_v1.0.md) |
| `TC-021`–`TC-030`, `TC-030A` e `TC-030B` | [v2.1 / M9](TEST_EVIDENCE_v2.1.md) |
| `TC-031`–`TC-040` | [v3.0 / M12](TEST_EVIDENCE_v3.0.md) |
| `TC-041`–`TC-049`, `TC-050A` e `TC-050B` | [v4.0 / M15](TEST_EVIDENCE_v4.0.md) |

### 2.2 Delta v5.0

A parte 4 da especificação define nove casos. Não há casos autônomos `TC-058`, `TC-059` ou `TC-060` sem sufixo. Esses números não foram contabilizados como testes nem como pulados.

| Caso | Critério demonstrado | Evidência executável | Resultado na baseline |
| --- | --- | --- | --- |
| `TC-051` | CLI e MCP detectam `OVERLAP` com eventos locais e externos, sem persistir o externo | [T-060](../tests/integration/test_t060_agenda_cli_mcp.py), `test_tc051_detects_overlap_in_both_sources_without_relaying_mcp_narratives` | Passou na bateria dirigida local |
| `TC-052` | `TIGHT_BUFFER` com 30 min de folga para 45 min requeridos, duas sugestões rechecadas como `OK` | [T-060](../tests/integration/test_t060_agenda_cli_mcp.py), `test_tc052_buffer_of_45_and_two_rechecked_free_slots` | Passou na bateria dirigida local |
| `TC-053` | Intervalo invertido ou vazio, estrutura inválida e excesso de eventos externos são rejeitados | [T-060](../tests/integration/test_t060_agenda_cli_mcp.py), `test_tc053_invalid_intervals_external_shapes_and_limit_are_rejected` | Passou na bateria dirigida local |
| `TC-054` | Lote MCP fica em `staging_drafts` com `origin: "MCP"`, impacto exato e registro financeiro intacto | [T-063](../tests/integration/test_t063_assistant_cli_mcp.py), `test_tc054_and_tc055_mcp_stages_with_exact_impact_and_replays` | Passou na bateria dirigida local e no Ouro `TC-060B` local |
| `TC-055` | Reenvio do mesmo lote não duplica rascunhos, chave isolada por `PF`/`PJ` e payload divergente rejeitado | [T-063](../tests/integration/test_t063_assistant_cli_mcp.py), `test_tc054_and_tc055_mcp_stages_with_exact_impact_and_replays` e `test_mcp_replays_same_key_independently_in_both_profiles` | Passou na bateria dirigida local e no Ouro `TC-060B` local para reenvio no mesmo perfil |
| `TC-056` | Texto externo não executa ações nem autoriza confirmação. MCP mascara narrativas e bloqueia aprovação de rascunho | [T-063](../tests/integration/test_t063_assistant_cli_mcp.py), `test_tc056_tc057_real_cli_and_mcp_mask_and_leave_approval_boundary_intact` | Passou na bateria dirigida local |
| `TC-057` | Briefing agrega agenda, conflitos, vencimentos, alertas críticos e pendências, com tempo sob o limite no p95 | [T-063](../tests/integration/test_t063_assistant_cli_mcp.py), `test_tc056_tc057_real_cli_and_mcp_mask_and_leave_approval_boundary_intact` e `test_tc057_nfr021_warm_cli_and_real_mcp_round_trip` | Agregação passou na bateria dirigida local. Latência medida localmente abaixo. |
| `TC-060A` | Conflito e sugestões, criação local explícita e briefing sem duplicar nem persistir o externo | [Ouro v5.0](../tests/e2e/test_v5_golden_assistant.py), `test_tc060a_golden_agenda_conflict_and_briefing_dedupe` | `PASSED` local |
| `TC-060B` | Lote com dois rascunhos, impacto inteiro, idempotência e promoção humana separada | [Ouro v5.0](../tests/e2e/test_v5_golden_assistant.py), `test_tc060b_golden_quick_batch_impact_security_and_human_promotion` | `PASSED` local |

## 3. Medições e requisitos não funcionais

| Requisito | Verificação | Resultado local |
| --- | --- | --- |
| `NFR-021` | Agenda e briefing com 1.000 eventos locais e 50 externos. Limite `p95 < 150 ms` por operação e transporte. | `PASSED`. Medidas abaixo. |
| `NFR-022` | Horário sem offset assume `America/Sao_Paulo` e emite aviso. O motor compara timestamps inteiros em UTC. | `PASSED`. O pacote de integração `T-060` também verifica o horário UTC normalizado e a semântica de conflitos. |
| `NFR-023` | Bloqueio de `socket.socket` e `socket.create_connection` no teste, com checagem de agenda e briefing concluídos. | `PASSED` nos fluxos cobertos, sem chamadas de rede observadas. Não generaliza para conectores legados ou para o host. |
| `NFR-024` | Importação criptografada de snapshots sintéticos legados `1.1`, `2.1`, `3.0` e `4.0`. | `PASSED`. Chegaram ao esquema `5.0` com a migração `019` e `db_revision > 30`, acima da revisão do destino. O importador declara suporte a `1.0`, `1.1`, `2.0`, `2.1`, `3.0`, `4.0` e `5.0`. O Ouro não importa cada versão declarada. |

O mesmo teste de `NFR-022`–`NFR-024` checou a presença das regras Zero Textão na skill. Para `NFR-021`, o teste aquece as rotas antes de medir. CLI inclui despacho no processo e serialização, sem tempo de inicialização do executável (20 amostras). MCP inclui ida e volta no `stdio` de um servidor já iniciado (30 amostras). O briefing usa janela de sete dias.

| Operação | Transporte | p50 (ms) | p95 (ms) | Máximo (ms) | Gate p95 |
| --- | --- | ---: | ---: | ---: | --- |
| `agenda check-slot` | CLI | 42.63 | 55.37 | 60.30 | Passou |
| `agenda check-slot` | MCP | 8.69 | 10.20 | 10.64 | Passou |
| `assistant briefing` | CLI | 38.74 | 103.91 | 120.94 | Passou |
| `assistant briefing` | MCP | 73.41 | 131.02 | 151.29 | Passou |

O máximo de 151.29 ms no briefing MCP ficou acima de 150 ms, mas o requisito é de p95. Linhas literais da coleta local:

```text
tests/e2e/test_v5_golden_assistant.py::test_tc060a_golden_agenda_conflict_and_briefing_dedupe PASSED
tests/e2e/test_v5_golden_assistant.py::test_tc060b_golden_quick_batch_impact_security_and_human_promotion PASSED
tests/e2e/test_v5_golden_assistant.py::test_nfr021_latency_1000_local_and_50_external_events NFR-021 (1000 local + 50 external): check-slot CLI p50=42.63ms p95=55.37ms max=60.30ms | check-slot MCP p50=8.69ms p95=10.20ms max=10.64ms | briefing CLI p50=38.74ms p95=103.91ms max=120.94ms | briefing MCP p50=73.41ms p95=131.02ms max=151.29ms
PASSED
tests/e2e/test_v5_golden_assistant.py::test_nfr022_nfr023_nfr024_and_skill_06_compliance PASSED

============================= 4 passed in 26.09s ==============================
```

## 4. Testes de Ouro — evidência observada

### `TC-060A` — Agenda e briefing em dois canais

- Reunião online das 14h às 15h contra dentista presencial às 15h30. A CLI e o MCP retornaram `TIGHT_BUFFER`, `gap_min: 30`, `untrusted_external: true` e duas sugestões. A CLI revalidou as duas opções como `OK`.
- O teste criou explicitamente o compromisso no horário original pela CLI e verificou o aumento de `db_revision`. Isso demonstra a separação entre checagem e mutação. Não é autorização para ignorar a escolha do Titular exigida na [skill operacional](../skills/06_assistant_ops.md).
- Os dois briefings devolveram dois itens e um conflito de margem com 30 min. Apenas a reunião local foi persistida. O briefing não aumentou `db_revision`.

### `TC-060B` — Lote, impacto e fronteira humana

- Mercado em crédito (8.500 centavos) e gasolina em débito (4.200 centavos) produziram dois rascunhos `STAGED` / `origin: "MCP"`, com `total_batch_cents: 12700`. Reenviar o mesmo lote devolveu os mesmos IDs e `idempotent_replay: true`.
- Mercado teve média de 3.000 centavos, com percentual de envelope e variação como inteiros. Combustível retornou `month_total_cents: 4200`, `envelope_pct: 42`, `avg_6m_status: "INSUFFICIENT_HISTORY"` e `delta_vs_avg_6m_pct: null`.
- O SHA-256 do registro financeiro ficou igual até a promoção. Autoaprovação no lote foi rejeitada com `VALIDATION_ERROR` e aprovação pelo MCP com `SECURITY_ERROR`.
- O teste comprovou o desafio e a promoção pela CLI com prova humana e âncora **de teste**. Depois, os dois rascunhos ficaram `APROVADO` e o SHA-256 mudou. Isso não comprova a custódia efetiva da âncora no SO da VM real (`H8`).

## 5. Desempenho, hardening e pareceres

| Commit | Mudança verificada |
| --- | --- |
| `06f2798` | Otimização do caminho de busca da agenda e da projeção/serialização MCP. A codificação do envelope é reutilizada e só campos de horário canônicos recebem o caminho rápido. A redação dos demais textos permanece. |
| `fd08c02` | Quatro remediações e 12 casos de regressão adicionais. A deduplicação prefere `external_ref` quando ambos têm referência, sem colapsar eventos distintos que coincidem no título e horário. A busca de slots salta bloqueios longos em vez de percorrer dia a dia. As chaves de lote foram isoladas por `PF`/`PJ` sem perder reenvios legados do dono. O briefing limita a 500 pares de conflito e avisa ao identificar o 501º. |

Pareceres independentes sobre `fd08c02`, conforme repassados pela coordenação:

| Frente | Veredito | Evidência reportada |
| --- | --- | --- |
| Engenheiro de QA | `APPROVED` | 140 testes dirigidos aprovados. p95 de 60.31 ms (checagem CLI), 11.20 ms (checagem MCP), 106.04 ms (briefing CLI) e 32.09 ms (briefing MCP). Execução distinta da coleta local da seção 3. |
| Code Reviewer | `APPROVED` | 0 achados abertos. |
| Especialista Segurança | `APPROVED` | 0 achados abertos no escopo auditado. |

**Fora do gate de código:** execução dos spikes e dos controles de custódia de SO, conectores de e-mail do host e confinamento real do sandbox seguem no [checklist da VM do Titular](VM_SPIKES_CHECKLIST.md). Gate integral final (`990 passed`) concluído e tag local `v5.0.0` preparada sem `git push`.
