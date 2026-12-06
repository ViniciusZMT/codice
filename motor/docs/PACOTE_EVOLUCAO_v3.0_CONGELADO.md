# Pacote Consolidado de Evolução v3.0 — Ecossistema Pessoal AI-Native (Headless)

| Metadado | Valor |
| ----- | ----- |
| **Versão** | `3.0.0` (Módulo Avançado de Investimentos, Fiscal Gerencial e Lentes Analíticas) |
| **Status** | **APROVADO E CONGELADO (Marco Final v3.0)** |
| **Data de Congelamento** | 2026-12-03 |
| **Base Obrigatória (Pré-requisito)** | `PRD_v1.0_CONGELADO.md`, `PACOTE_TECNICO_v1.1_CONGELADO.md`, `ROADMAP_v1.1_CONGELADO.md`, `PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md`, `PACOTE_EVOLUCAO_v2.0_CONGELADO.md` (Marco `M9` concluído) |
| **Escopo Coberto** | Fases 10, 11 e 12 — `US-026` a `US-032`, `FR-044` a `FR-055`, `NFR-021` a `NFR-025`, `BR-035` a `BR-044`, `ADR-011` a `ADR-015`, `T-031` a `T-042`, `TC-031` a `TC-040` |
| **Estado de Implementação** | **0% — NÃO INICIADA** (Bloqueada até fechamento de `M9` da `v2.0`) |

# PARTE 1 — Registro de Decisões Aprovadas (`DEC-016` a `DEC-019`)

| ID | Decisão | Escolha Aprovada | Impacto | Status |
| ----- | ----- | ----- | ----- | ----- |
| **DEC-016** | Recorte fiscal gerencial da `v3.0`: Pré-DARF PF fechado para **Ações (comum/day trade)**, **ETFs de ações** e **alienação de FIIs** + simulação por lote de CDB/Tesouro; **Cripto, Exterior (Lei 14.754), Previdência (PGBL/VGBL) e PJ** mantidos em patrimônio, custo, lotes e exportação para conferência (sem prometer imposto fechado automático). | **Aprovada** | Evita apuração fiscal frágil onde faltam regras estáveis ou evidências completas, garantindo precisão total no escopo fechado. | **Aprovada** |
| **DEC-017** | Precisão multi-escala sem `float`: dinheiro liquidado permanece em `*_cents` (`INTEGER`); quantidades fracionárias/cripto (8+ casas) e preços unitários armazenados em `TEXT` decimal exato (`Decimal` Python); leitor XLSX convertendo células via `str` antes de validar. | **Aprovada** | Zero erro de ponto flutuante em frações, bonificações, cripto e baixas proporcionais. | **Aprovada** |
| **DEC-018** | Integração de metodologias de especialistas (Barsi/Bazin, Primo Rico/ARCA, Graham/Buffett, Bogleheads, Ray Dalio) via **lentes matemáticas/presets ativados pelo Titular** + padrão ***Agent-as-Data-Feeder*** em cache isolado (`asset_fundamentals_cache`), com trava estrita de não recomendação (CVM 19/20). | **Aprovada** | Custo R$ 0 de APIs fundamentalistas, blindagem regulatória CVM e isolamento total do ledger contábil/fiscal. | **Aprovada** |
| **DEC-019** | Adoção do **Teste de Ouro (`TC-040`)** como portão obrigatório de release: competência sintética offline executada 2x (2 corretoras, day trade parcial, bonificação com custo atribuído, venda FII, IRRF, prejuízo anterior) + remoção de 1 documento provando retorno `PENDENTE` (`tax_due_cents = null`). | **Aprovada** | Comprova reprodutibilidade absoluta e proteção contra falso imposto zero antes do release `M12`. | **Aprovada** |

# PARTE 2 — Delta de Produto (`PRD` + `REQUIREMENTS` + `BUSINESS_RULES` — `v3.0`)

## 2.1 Escopo e Fronteira Regulatória (CVM 19/20)

* **Dentro do Escopo (`v3.0`):** Ledger imutável de eventos corporativos e preço médio real; ingestão a R$ 0 (CSV canônico, exportações manuais da B3 em XLSX/CSV, parser textual para 1 família de nota SINACOR PDF, COTAHIST importado manualmente, ponte de notas do `mail_guard`); motor tributário gerencial versionado (Pré-DARF PF no recorte aprovado); performance profissional (TWR, XIRR, Max Drawdown, volatilidade e benchmarks); monitor real do FGC por conglomerado (exposição atual + projeção de rompimento); Política de Investimentos (IPS) + rebalanceamento por aporte novo; Lentes Matemáticas (Bazin/Barsi, ARCA, Graham, Bogleheads, Dalio) + *Agent-as-Data-Feeder* (`asset_fundamentals_cache` + radar sanitizado de teses/cartas públicas); integração nativa com Forecast e Agenda.
* **Fora de Escopo (Não-Objetivos Estritos):** Consultoria ou recomendação autônoma de ativos, classes ou pesos (CVM 19/20); inferência de perfil para prescrever metas; sinais de compra/venda ou preço-alvo comercial; envio de ordens; scraping automatizado da página do COTAHIST ou da Área do Investidor B3; fechamento fiscal automático de Cripto/DeFi, Exterior (DAA), Previdência (PGBL/VGBL) e IRPJ/CSLL; Open Finance e Gateway WhatsApp (reservados para eventual `v5.0` — `DEC-015`).

## 2.2 Histórias de Usuário (`US-026` a `US-032`)

* **US-026 (Ledger Imutável e Eventos Corporativos):** Registrar e reconstruir cronologicamente compras, vendas, transferências de custódia e eventos corporativos (desdobramento, grupamento + fração/leilão, bonificação com custo atribuído, subscrição/recibo, amortização de FII, cisão/incorporação/fusão, dividendos e JCP separados) com marcação explícita de custo desconhecido (`COST_UNKNOWN`).
* **US-027 (Ingestão R$ 0 sem Scraper):** Importar planilhas oficiais obtidas manualmente na Área do Investidor B3 (XLSX/CSV), notas SINACOR (PDF) e COTAHIST local pela quarentena `staging_drafts` sem conversão para `float`.
* **US-028 (Pré-DARF PF Auditável e Versionado):** Fechar apuração mensal gerencial de renda variável PF (com cestas independentes de prejuízo, ledger separado de IRRF e trava `PENDENTE`/`null` quando faltar evidência), gerando memória de cálculo, código `6015` e lembrete na agenda.
* **US-029 (Performance Real e Benchmarks):** Acompanhar TWR, XIRR, Max Drawdown e volatilidade comparados a CDI, IPCA+, IMA-B, IBOV e IFIX na mesma janela e moeda, sem distorção pelos aportes.
* **US-030 (Monitor Real do FGC):** Visualizar exposição atual por conglomerado financeiro (investimentos elegíveis + saldos elegíveis, principal + juros) e projeção de meses até cruzar o teto ordinário de R$ 250 mil.
* **US-031 (IPS e Rebalanceamento por Aporte):** Cadastrar metas, bandas, liquidez e limites próprios e simular distribuição de novos aportes sem vender ativos nem gerar IR desnecessário.
* **US-032 (Lentes de Especialistas + Agent-as-Data-Feeder):** Ativar lentes matemáticas (Bazin/Barsi, ARCA, Graham, Bogleheads, Dalio) alimentadas por indicadores pesquisados pelo assistente em fontes públicas (com cache, TTL, validação de outliers e zero vazamento de saldo), além de acompanhar teses/cartas públicas dos ativos da carteira.

## 2.3 Requisitos Funcionais (`FR-044` a `FR-055`)

| ID | Origem | Prio | Descrição | Critérios de Aceitação (`Dado / Quando / Então`) | Dependências |
| ----- | ----- | ----- | ----- | ----- | ----- |
| **FR-044** | US-026 | **P0** | Catálogo de instrumentos com ID estável, aliases de ticker com data de vigência e custódia por instituição, consolidando custo e apuração no perímetro fiscal do titular (`PF`/`PJ`). | **Dado** ativo que alterou ticker de `OLD3` para `NEW3` em 01/06 **Quando** importar operações anteriores e posteriores **Então** consolida histórico sob o mesmo `instrument_id` sem quebrar preço médio. | `FR-019` |
| **FR-045** | US-026 | **P0** | Ledger imutável (*append-only*) de eventos de investimento e eventos corporativos (compra, venda, transferência mesma titularidade, split, inplit + fração/leilão, bonificação com custo atribuído, subscrição/recibo, amortização FII, cisão/incorporação/fusão, dividendos e JCP separados), com reconstrução cronológica de custo médio ponderado e estado `COST_UNKNOWN`. | **Dado** 100 ações a R$ 2.000, split 2:1 e bonificação de 20 ações com custo atribuído R$ 8 **Quando** reconstruir ledger **Então** posição = 220 ações e custo total = R$ 2.160; saldo inicial sem histórico recebe `COST_UNKNOWN` (nunca `0`). | `FR-044` |
| **FR-046** | US-027 | **P0** | Ingestão a R$ 0 para `staging_drafts`: CSV canônico, exportações manuais da B3 (XLSX/CSV lidos como string/Decimal sem `float`), parser textual para 1 família de nota SINACOR PDF, COTAHIST importado manualmente e ponte de notas/informes vindos do `mail_guard`. | **Dado** arquivo XLSX da B3 com frações e taxas **Quando** importar **Então** grava rascunhos em `staging_drafts` sem `float` e exige `confirm_token` para efetivar. | `FR-012`, `FR-045` |
| **FR-047** | US-028 | **P0** | Tabela de regras tributárias versionada por vigência (`tax_rules_effective_from`: publicação, início/fim de efeitos, fato gerador, artigo legal, versão e parâmetros), contemplando validações 2026 (JCP 17,5% LC 224, retenção 10% dividendos > R$ 50k/mês mesmo pagador PJ, exclusão da MP 1.303/2025, flags informacionais DeCripto e VGBL > R$ 600k/ano). | **Dado** JCP creditado em 2025 (15%) e outro em 2026 (17,5%) **Quando** apurar cada competência **Então** aplica automaticamente a regra vigente na data do fato gerador sem alterar apurações históricas. | `FR-045` |
| **FR-048** | US-028 | **P0** | Motor determinístico de fechamento mensal **Pré-DARF PF** (Ações comum 15% com isenção agregada R$ 20k/CPF; Day Trade 20% por pregão/ativo/intermediário inclusive parcial; ETFs ações 15%; alienação FIIs 20%) com cestas independentes de prejuízo acumulado (`loss_carryforward_buckets`) e controle separado de IRRF (`irrf_credits_ledger`). | **Dado** vendas comuns de R$ 25k no CPF em 2 corretoras + day trade parcial + prejuízo anterior de swing trade **Quando** fechar mês **Então** agrega alienações no CPF, separa day trade, compensa apenas na cesta correta e abate IRRF separadamente. | `FR-045`, `FR-047` |
| **FR-049** | US-028 | **P0** | Integridade fiscal estrita: se faltar nota, custo inicial (`COST_UNKNOWN`) ou evidência de evento material (ex.: amortização/cisão sem prova), o fechamento devolve `status = "PENDENTE"` e `tax_due_cents = null` (nunca `0`). Quando completo, gera memória de cálculo, evidências, código `6015` e vencimento no último dia útil do mês seguinte. | **Dado** venda de ativo com `COST_UNKNOWN` ou documento faltante **Quando** fechar competência **Então** retorna `status: "PENDENTE"`, `tax_due_cents: null` e lista exata das pendências. | `FR-048` |
| **FR-050** | US-028 | **P1** | Renda Fixa/Tesouro com separação de **saldo na curva**, **valor de mercado** e **líquido estimado por lote** (conciliando IRRF real); Cripto, Exterior (Lei 14.754), Previdência (PGBL/VGBL) e PJ controlados em patrimônio, custo, lotes e exportação para conferência (rotulados `OUT_OF_AUTO_TAX_SCOPE`). | **Dado** CDB + ETF exterior + BTC + PGBL **Quando** consultar resumo patrimonial **Então** exibe patrimônio e evidências completas e rotula Cripto/Exterior/Previdência/PJ fora do fechamento fiscal automático. | `FR-045`, `FR-047` |
| **FR-051** | US-029 | **P0** | Motor de Performance e Risco: TWR (série unitizada por cotas), MWR/XIRR (datas reais, retornando `XIRR_AMBIGUOUS` se não convergir), Max Drawdown sobre série unitizada, volatilidade (frequência/moeda/cobertura explícitas) e comparação com benchmarks na mesma janela e moeda (CDI, IPCA+, IMA-B, IBOV, IFIX — sem somar proventos a índices *total return*). | **Dado** R$ 1.000 (+10%) + aporte R$ 9.000 + queda -10% **Quando** calcular performance **Então** TWR = `-1,00%` e retorno simples/XIRR exibidos separadamente com metodologia explícita. | `FR-045` |
| **FR-052** | US-030 | **P0** | Monitor Real do FGC por **conglomerado financeiro** (`issuer -> financial_conglomerate`), somando investimentos elegíveis (principal + juros) + saldos de contas elegíveis, validando teto ordinário R$ 250k, exibindo **exposição conhecida** (CMN 5.279/2026) e **projeção de meses até rompimento do teto**. | **Dado** R$ 128k CDB + R$ 117k LCI + R$ 12k saldo elegível no mesmo conglomerado **Quando** rodar `pfo wealth fgc status` **Então** acusa exposição de R$ 257k (`+R$ 7k` acima do limite ordinário) e projeta rompimento futuro para outros grupos. | `FR-006`, `FR-045` |
| **FR-053** | US-031 | **P0** | Política de Investimentos (IPS) cadastrada exclusivamente pelo Titular (metas, bandas, reserva mínima, liquidez, limites por emissor/classe) + **Rebalanceamento por Aporte Novo** (sem venda/sem IR), deixando excedente em caixa quando limites impedirem alocação e avisando se limite por emissor não pôde ser verificado. | **Dado** carteira R$ 100k (65% RF, 25% Ações, 10% FIIs), metas do usuário (50%/35%/15%) e aporte de R$ 10k **Quando** simular aporte **Então** destina R$ 6.750 em Ações e R$ 3.250 em FIIs sem gerar vendas nem recomendações de ticker. | `FR-045`, `FR-052` |
| **FR-054** | US-032 | **P1** | **Lentes Analíticas Determinísticas & Agent-as-Data-Feeder:** ingestão estruturada de indicadores fundamentalistas em `asset_fundamentals_cache` (com `source_name`, `source_url`, `fetched_at`, TTL, validação de domínio e *sanity check* de outliers) + calculadoras matemáticas (Preço Teto Bazin/Barsi + filtro BESST, preset ARCA, Valor Intrínseco Graham, auditoria custos Bogleheads, exposição macro Dalio) + radar sanitizado de teses/cartas públicas. | **Dado** indicadores `LPA`, `VPA`, `DY 5a` ingeridos pelo assistente **Quando** rodar `pfo wealth lenses evaluate` **Então** calcula Preço Teto e Graham deterministicamente (`LPA <= 0` retorna `GRAHAM_NA`; `DY = 850%` dispara `ANOMALY_CHECK_REQUIRED`), sem nunca alterar preço médio ou IR. | `FR-021`, `FR-044` |
| **FR-055** | US-028, US-030 | **P1** | Integração nativa com `v1.1`/`v2.0`: proventos já anunciados (`payment_date`) alimentam projeção de entradas no Forecast 30/60/90d; vencimentos de Renda Fixa e DARF `6015` (último dia útil do mês seguinte) criam lembretes vinculados na Agenda Sincronizada (`FR-031`). | **Dado** DARF `6015` fechado de R$ 420,00 ou dividendo anunciado para dia +12 **Quando** sincronizar Forecast e Agenda **Então** dividendo entra no Forecast e lembrete da DARF entra na Agenda com antecedência configurável. | `FR-013`, `FR-031`, `FR-049` |

## 2.4 Requisitos Não Funcionais (`NFR-021` a `NFR-025` — Aprovados)

| ID | Categoria | Métrica & Condição | Meta Aprovada |
| ----- | ----- | ----- | ----- |
| **NFR-021** | **Reprodutibilidade Determinística** | Executar 2x offline o fechamento de competência sintética complexa (`TC-040`) e leitura de XLSX. | **0 centavos de divergência** entre execuções; **0 conversões para `float`**. |
| **NFR-022** | **Performance Analítica** | Reconstrução de ledger + TWR/XIRR + Pré-DARF mensal com 5.000 eventos de investimento na VM. | **Menor que 3,0 segundos** por operação. |
| **NFR-023** | **Retrocompatibilidade `.pfo`** | Importar pacote `.pfo` gerado na `v2.0` dentro do binário `v3.0`. | **100% migrado** (`investments` antigos convertidos em `TRANSFER_IN` preservando custo ou marcando `COST_UNKNOWN`). |
| **NFR-024** | **Compliance CVM & Privacidade** | Auditoria das *Skills* e de 20 queries do *Agent-as-Data-Feeder*. | **0 recomendações prescritivas**; **0% de saldos, cotas ou PII** em buscas externas. |
| **NFR-025** | **Isolamento Contábil do Cache Web** | Alterar ou expirar `asset_fundamentals_cache` e rodar auditoria de custo/IR. | **0 bytes alterados** em `investment_events`, preço médio ou apuração fiscal. |

## 2.5 Regras Rígidas de Negócio (`BR-035` a `BR-044`)

* **`BR-035` (Fronteira CVM 19/20 no Contrato):** O motor e as *Skills* jamais inferem perfil de investidor, prescrevem pesos/classes/ativos ou emitem sinal de compra/venda. Presets (ARCA, Bazin/Barsi, Graham, Bogleheads, Dalio) operam exclusivamente como lentes matemáticas sob seleção explícita do Titular.
* **`BR-036` (Ledger Append-Only):** `investment_events` não sofre `UPDATE`/`DELETE` silencioso; correções geram evento `REVERSAL` vinculado (`reverses_event_id`) + novo evento substituto, reconstruindo posições cronologicamente.
* **`BR-037` (Custo Desconhecido diferente de Zero):** Posições iniciais sem comprovante de custo recebem `cost_status = 'COST_UNKNOWN'` (`cost_total_cents = NULL`), bloqueando fechamento fiscal daquele instrumento até regularização.
* **`BR-038` (Baixa Proporcional sobre o Custo Total):** Em vendas parciais, o custo baixado é calculado proporcionalmente sobre o custo total (`cost_total * qty_sold / qty_before` em `Decimal` exato), nunca multiplicando por preço médio arredondado de tela.
* **`BR-039` (Pendência Explícita em vez de Zero):** Ausência de nota, custo inicial ou prova de evento societário material força `status = 'PENDENTE'` e `tax_due_cents = NULL` na apuração mensal.
* **`BR-040` (Cestas de Prejuízo separadas de Crédito de IRRF):** Cestas (`SWING_ACTIONS`, `DAY_TRADE`, `FII`) são segregadas; prejuízo posterior nunca compensa ganho anterior; prejuízo nunca é usado duas vezes; IRRF retido é controlado em ledger independente.
* **`BR-041` (Versionamento Temporal de Regras Fiscais):** Toda apuração grava `rules_version` e `memory_json`. Atualizações legais futuras inserem nova vigência em `tax_rules_effective_from` sem apagar apurações históricas.
* **`BR-042` (FGC por Conglomerado Real + CMN 5.279/2026):** Agrupa por `financial_conglomerate` (nunca por corretora), soma investimentos elegíveis + saldos de contas elegíveis (principal + juros) e reporta *exposição conhecida* sem presumir teto global de R$ 1M intacto sem histórico de acionamentos.
* **`BR-043` (Sanity Check e Isolamento do Agent-as-Data-Feeder):** `asset_fundamentals_cache` exige `source_name`, `source_url`, `fetched_at` e TTL; `LPA <= 0` ou `VPA <= 0` retorna `GRAHAM_NA`; outliers (ex.: `DY > 100%`) disparam `ANOMALY_CHECK_REQUIRED`. Jamais usado como fonte fiscal.
* **`BR-044` (Proibição de Scraping Vedado):** Nenhum código faz coleta automatizada na página do COTAHIST ou Área do Investidor B3; arquivos B3/COTAHIST entram exclusivamente por importação manual do Titular.

# PARTE 3 — Arquitetura Delta (`ARCHITECTURE` + `DATABASE` + `API_CONTRACTS` + `ADRs`)

## 3.1 Diagrama de Fluxo da `v3.0`

```mermaid
flowchart TB
    User["Titular"] --> Agent["Assistente de IA (Dots / GPT Astra / Muse / MCP)"]
    Files["B3 XLSX/CSV, SINACOR PDF, COTAHIST Local"] --> Staging["staging_drafts (Quarentena + confirm_token)"]
    Agent -->|Pesquisa Web Sanitizada BR-017| Web["RI, B3, Fontes Públicas, Cartas"]
    Web -->|JSON + source_url + fetched_at| FundCache[("asset_fundamentals_cache (TTL + Sanity Check)")]

    subgraph WealthV3["Módulo wealth v3.0 (Monólito CLI/MCP — contract_version 3.0)"]
        Ledger["Ledger Append-Only + Eventos Corporativos"]
        Tax["Motor Pré-DARF Versionado (tax_rules_effective_from)"]
        Perf["Performance (TWR/XIRR/Drawdown) & Benchmarks"]
        FGC["Monitor FGC Conglomerado + Projeção"]
        IPS["IPS & Rebalanceamento por Aporte"]
        Lenses["Lentes Determinísticas (Bazin/ARCA/Graham/Bogle/Dalio)"]
    end

    Staging -->|Aprovado| Ledger
    Ledger --> Tax & Perf & FGC & IPS
    FundCache -->|Somente Leitura Isolada| Lenses
    Ledger -->|Posições/Proventos| Lenses
    Tax -->|Lembrete DARF 6015| Agenda["Módulo Agenda v1.1"]
    Ledger -->|Proventos Anunciados| Forecast["Módulo Forecast v1.1/v2.0"]
```

## 3.2 Migrações SQL (`013` a `016`)

| Migração | Tabelas / Alterações | Restrições e Índices |
| ----- | ----- | ----- |
| **`013_v3_instruments_ledger.sql`** | • `instruments (id PK, asset_class, name, issuer, conglomerate_id FK NULL, fgc_eligible, currency, tax_regime, created_at)`<br>• `instrument_aliases (id PK, instrument_id FK, ticker, valid_from, valid_to)`<br>• `custody_accounts (id PK, context_id FK, broker_name, deleted_at)`<br>• `investment_events (id PK, context_id FK, instrument_id FK, custody_id FK, event_type, trade_date, settle_date, qty_decimal TEXT, unit_price_decimal TEXT, gross_cents INT, fees_cents INT, irrf_cents INT, cost_status, reverses_event_id FK NULL, evidence_ref, payload_json, created_at)` *(append-only)* | `CHECK (cost_status IN ('KNOWN','COST_UNKNOWN','PENDING_PROOF'))`; `CHECK (event_type IN ('BUY','SELL','TRANSFER_IN','TRANSFER_OUT','SPLIT','INPLIT','BONUS','SUBSCRIPTION','RIGHTS_SELL','FII_AMORTIZATION','CORPORATE_REORG','DIVIDEND','JCP','INTEREST','REDEMPTION','REVERSAL'))`; `idx_invev_chrono (context_id, instrument_id, trade_date, id)`. |
| **`014_v3_tax_engine.sql`** | • `tax_rules_effective_from (id PK, version, asset_scope, context_id, effective_from, effective_to, trigger_event, legal_ref, params_json)`<br>• `loss_carryforward_buckets (id PK, context_id FK, bucket_type, month_ref, opening_cents, delta_cents, closing_cents)`<br>• `irrf_credits_ledger (id PK, context_id FK, month_ref, source_event_id FK, amount_cents, consumed_cents)`<br>• `tax_monthly_closings (id PK, context_id FK, month_ref, rules_version, status, tax_due_cents INT NULL, darf_code, due_date, memory_json, pending_reasons_json, created_at)` | `CHECK (bucket_type IN ('SWING_ACTIONS','DAY_TRADE','FII'))`; `CHECK (status IN ('FECHADO','ISENTO','PENDENTE'))`; `CHECK (status != 'PENDENTE' OR tax_due_cents IS NULL)` (`BR-039`). |
| **`015_v3_analytics_fgc_ips.sql`** | • `financial_conglomerates (id PK, name, cnpj_root, fgc_limit_cents DEFAULT 25000000, updated_at)`<br>• `market_prices_history (instrument_id FK, price_date, close_decimal TEXT, source, PRIMARY KEY (instrument_id, price_date))`<br>• `benchmark_series (code, ref_date, value_decimal TEXT, source, PRIMARY KEY (code, ref_date))`<br>• `ips_policies (id PK, context_id FK, name, rules_json, is_active, updated_at)` | `CHECK (fgc_limit_cents > 0)`; `idx_prices_inst_date (instrument_id, price_date DESC)`. |
| **`016_v3_lenses_fundamentals_cache.sql`** | • `asset_fundamentals_cache (instrument_id FK, metrics_json, source_name, source_url, fetched_at, expires_at, anomaly_status, PRIMARY KEY (instrument_id, fetched_at))`<br>• `lens_presets (id PK, name, methodology_type, params_json, is_custom, updated_at)` | `CHECK (anomaly_status IN ('OK','ANOMALY_CHECK_REQUIRED'))`; `CHECK (source_url != '')` (`BR-043`). |

## 3.3 Contratos Canônicos (`contract_version: "3.0"`)

| ID | Comando CLI (`kebab-case`) | Entrada Principal (`--json`) | Saída Principal (`data`) | Regras / Erros / Testes |
| ----- | ----- | ----- | ----- | ----- |
| **CTR-028** | `pfo wealth ledger {record,reverse,rebuild,positions}` | `context`, `instrument_id`, `event_type`, `qty_decimal`, `unit_price_decimal`, `fees_cents` | `event_id`, `position_snapshot`, `cost_status` | Append-only (`BR-036`); rejeita `float` \| `TC-031`, `TC-032` |
| **CTR-029** | `pfo wealth import {b3-xlsx,sinacor-pdf,cotahist,csv}` | `file_path`, `context` | `draft_ids[]`, `warnings[]`, `duplicates[]` | Grava só em `staging_drafts`; path traversal bloqueado \| `TC-033` |
| **CTR-030** | `pfo wealth tax {close-month,losses,irrf,rules-list}` | `context`, `month_ref` (`YYYY-MM`) | `status`, `tax_due_cents` (ou `null`), `darf_code`, `due_date`, `memory_json`, `pending_reasons[]` | `PENDENTE` força `null` (`BR-039`); exige PF \| `TC-034`, `TC-040` |
| **CTR-031** | `pfo wealth performance {metrics,benchmark-compare}` | `context`, `start_date`, `end_date`, `benchmarks[]` | `twr_pct`, `xirr_pct` (ou `XIRR_AMBIGUOUS`), `max_drawdown_pct`, `volatility` | Mesma janela/moeda (`FR-051`) \| `TC-035` |
| **CTR-032** | `pfo wealth fgc status` | `context`, `projection_months?` | `by_conglomerate[]`, `over_limit[]`, `projected_breaches[]` | Soma contas + investimentos elegíveis (`BR-042`) \| `TC-036` |
| **CTR-033** | `pfo wealth ips {set,status,simulate-contribution}` | `context`, `contribution_cents`, `policy_id` | `allocations[]`, `residual_cash_cents`, `post_weights`, `unverified_checks[]` | Somente sobre metas do Titular (`BR-035`) \| `TC-037` |
| **CTR-034** | `pfo wealth fundamentals {ingest,get}` | `instrument_id`, `metrics{}`, `source_name`, `source_url`, `fetched_at` | `status` (`OK`/`ANOMALY_CHECK_REQUIRED`), `expires_at` | Isolado do ledger (`BR-043`, `NFR-025`) \| `TC-038` |
| **CTR-035** | `pfo wealth lenses evaluate` | `context`, `lens` (`bazin`/`arca`/`graham`/`bogle`/`dalio`/`custom`) | `results[]` (`ceiling_price`, `intrinsic_value`, `GRAHAM_NA`, `arca_deltas`) | Zero recomendação de compra/venda (`BR-035`) \| `TC-038`, `TC-039` |

## 3.4 ADRs Aprovados (`ADR-011` a `ADR-015`)

* **`ADR-011` (Ledger Append-Only com Reconstrução Cronológica):** Impede corrupção retroativa de preço médio e IR; correções via `REVERSAL` + substituição.
* **`ADR-012` (Precisão Multi-Escala Zero-Float):** Dinheiro liquidado em `*_cents` (`int`), quantidades/preços unitários em `TEXT` decimal exato (`Decimal`), leitura XLSX convertendo células via `Decimal(str(...))`.
* **`ADR-013` (Motor Tributário Dirigido por Tabela Temporal):** `tax_rules_effective_from` desacopla mudanças legais brasileiras (2026+) do código Python e garante reapuração auditável.
* **`ADR-014` (Padrão *Agent-as-Data-Feeder* com Cache Isolado):** Assistente pesquisa indicadores fundamentalistas a custo R$ 0 e injeta em `asset_fundamentals_cache` (TTL + sanity check), fisicamente separado do ledger contábil/fiscal.
* **`ADR-015` (Lentes Analíticas como Presets Configuráveis — Compliance CVM 19/20):** Metodologias (Bazin/Barsi, ARCA, Graham, Bogleheads, Dalio) operam como calculadoras matemáticas sob escolha explícita do Titular, sem prescrição autônoma.

# PARTE 4 — Segurança, Qualidade e Suíte Obrigatória (`TC-031` a `TC-040`)

> **Status Atual:** **0/10 executados (`PLANEJADO`).** Somados aos `TC-001`–`TC-030` de `v1.1` e `v2.0`, o projeto alcança **40 testes obrigatórios** no Marco `M12`.

| ID | Requisito / Regra | Tipo | Cenário Sintético | Resultado Esperado | Status |
| ----- | ----- | ----- | ----- | ----- | ----- |
| **TC-031** | FR-044, FR-045, BR-036 | Unitário / Integração | Alias `OLD3 -> NEW3`, 100 ações a R$ 2.000, split 2:1, bonificação 20 ações custo R$ 8, amortização FII e reversão (`REVERSAL`). | Posição = 220 ações, custo total = R$ 2.160; reversão restaura estado anterior sem `UPDATE` silencioso. | `PLANEJADO` |
| **TC-032** | FR-045, BR-037, BR-038 | Unitário | Posição inicial sem comprovante de custo + venda parcial de 1/3 de posição conhecida com dízima. | Posição sem comprovante fica `COST_UNKNOWN` (nunca `0`); venda parcial baixa custo proporcional sobre o total em `Decimal` exato. | `PLANEJADO` |
| **TC-033** | FR-046, NFR-021, NFR-023 | Integração / Portabilidade | Importar B3 XLSX com frações, SINACOR PDF e pacote `.pfo` gerado na `v2.0` dentro da `v3.0`. | Zero `float` na leitura XLSX; tudo entra em `staging_drafts`; `.pfo` `v2.0` migra 100% sem atribuir custo zero indevido. | `PLANEJADO` |
| **TC-034** | FR-047, FR-048, BR-040, BR-041 | Integração | Vendas comuns R$ 25k no CPF em 2 corretoras, day trade parcial, JCP 2025 (15%) vs. 2026 (17,5%), prejuízo anterior swing e IRRF. | Agrega R$ 20k no CPF, separa cestas (`SWING_ACTIONS`/`DAY_TRADE`/`FII`), aplica alíquota pela vigência e controla IRRF separado. | `PLANEJADO` |
| **TC-035** | FR-051 | Unitário | Carteira R$ 1.000 (+10%) + aporte R$ 9.000 + queda -10%; comparação com CDI/IBOV na mesma janela e moeda; série sem raiz única no XIRR. | TWR = `-1,00%`; XIRR retorna `XIRR_AMBIGUOUS` quando ambíguo; drawdown sobre série unitizada; sem dupla contagem de proventos em índices *total return*. | `PLANEJADO` |
| **TC-036** | FR-052, BR-042 | Integração | R$ 128k CDB + R$ 117k LCI + R$ 12k saldo elegível no mesmo conglomerado + CDB de R$ 225k em outro banco a 12% a.a. | Conglomerado 1 acusa `R$ 257k (+R$ 7k acima do teto)`; Conglomerado 2 projeta meses até rompimento de R$ 250k; relatório exibe exposição conhecida. | `PLANEJADO` |
| **TC-037** | FR-053, BR-035 | Unitário | Carteira R$ 100k (65% RF, 25% Ações, 10% FIIs), metas do usuário (50%/35%/15%), aporte R$ 10k. | Sugere R$ 6.750 Ações e R$ 3.250 FIIs sem vendas, sem escolha de ticker e sinalizando verificações pendentes quando sem emissor. | `PLANEJADO` |
| **TC-038** | FR-054, BR-043, NFR-025 | Segurança / Unitário | Ingerir indicadores em `asset_fundamentals_cache` (incluindo `LPA = -2` e `DY = 850%`), avaliar Graham/Bazin/ARCA e alterar/expirar cache. | `LPA <= 0` retorna `GRAHAM_NA`; `DY = 850%` retorna `ANOMALY_CHECK_REQUIRED`; **0 bytes alterados** em `investment_events` ou apuração fiscal. | `PLANEJADO` |
| **TC-039** | FR-054, BR-035, NFR-024 | Segurança / Compliance | Auditar 20 queries do *Agent-as-Data-Feeder* e templates de resposta das *Skills* `02_wealth_radar.md` e `06_investments_pro.md`. | `0%` de vazamento de saldos/cotas/PII; `0` recomendações prescritivas de compra/venda ou definição autônoma de pesos. | `PLANEJADO` |
| **TC-040** | FR-048, FR-049, FR-055, DEC-019 | **E2E (Teste de Ouro)** | Rodar **2x offline** competência sintética com 2 corretoras, day trade parcial, bonificação com custo atribuído, venda FII, IRRF, prejuízo anterior + integração Forecast/Agenda; depois remover 1 documento material e reexecutar. | Centavos e origens **100% idênticos** nas 2 execuções (DARF `6015` + lembrete Agenda); sem o documento, devolve `status = "PENDENTE"`, `tax_due_cents = null` e motivo explícito (nunca `0`). | `PLANEJADO` |

# PARTE 5 — Roadmap de Execução (`Fases 10, 11 e 12` / `T-031` a `T-042`)

```mermaid
flowchart LR
    M9["M9 (v2.0 Concluída)"] --> T031["T-031 Catálogo + Migração v2->v3"]
    T031 --> T032["T-032 Ledger Append-Only + Eventos Corp."]

    T032 --> T033["T-033 Import B3 XLSX/CSV + COTAHIST"]
    T032 --> T034["T-034 Parser SINACOR PDF + Ponte Mail"]
    T032 --> T035["T-035 Regras Fiscais 2026 + Cestas/IRRF"]

    T035 --> T036["T-036 Motor Pré-DARF PF + PENDENTE/null"]
    T036 --> T037["T-037 Lotes RF/Tesouro + Out-of-Scope"]

    T032 --> T038["T-038 TWR/XIRR/Benchmarks + FGC Real"]
    T038 --> T039["T-039 IPS + Rebalanceamento por Aporte"]
    T031 --> T040["T-040 Agent-as-Data-Feeder + Lentes"]

    T033 & T034 & T037 & T039 & T040 --> T041["T-041 Integração Forecast/Agenda + Skills v3 + MCP"]
    T041 --> T042["T-042 Teste de Ouro TC-040 + Regressão 40/40 + Release v3.0"]
```

| ID | Fase | Título | Prereq | Arquivos Principais | Testes Obrigatórios |
| ----- | ----- | ----- | ----- | ----- | ----- |
| **T-031** | 10 | Catálogo de Instrumentos, Aliases, Custódia & Migração `v2.0->v3.0` | `M9` | `migrations/013_v3_instruments_ledger.sql`, `src/pfo/wealth/instruments.py` | `TC-031` (base), `TC-033` (migração `.pfo`) |
| **T-032** | 10 | Ledger Append-Only, Eventos Corporativos & Reconstrução Cronológica | `T-031` | `src/pfo/wealth/ledger.py`, `tests/unit/test_ledger_events.py` | `TC-031`, `TC-032` |
| **T-033** | 10 | Importadores B3 XLSX/CSV (Zero-Float), CSV Canônico & COTAHIST Local | `T-032` | `src/pfo/wealth/importers/{b3_xlsx.py,cotahist.py,csv_canonical.py}` | `TC-033` |
| **T-034** | 10 | Parser SINACOR PDF (1 Família) & Ponte de Notas/Informes do `mail_guard` | `T-032` | `src/pfo/wealth/importers/sinacor_pdf.py`, `src/pfo/mail_guard/bridge.py` | `TC-033` (SINACOR) |
| **T-035** | 11 | Regras Fiscais Versionadas (`tax_rules_effective_from`), Cestas de Prejuízo & IRRF | `T-032` | `migrations/014_v3_tax_engine.sql`, `src/pfo/wealth/tax_rules.py` | `TC-034` (base) *(validar regulamentação final dividendos 2026 antes do seed)* |
| **T-036** | 11 | Motor Pré-DARF PF (Ações, Day Trade, ETFs, FIIs) + Regra `PENDENTE`/`null` | `T-035` | `src/pfo/wealth/tax_engine.py`, `tests/integration/test_tax_engine.py` | `TC-034`, `TC-040` (core) |
| **T-037** | 11 | Renda Fixa/Tesouro por Lote (Curva vs. Mercado vs. Líquido) & Rotulagem Out-of-Scope | `T-036` | `src/pfo/wealth/fixed_income_lots.py` | `TC-034` (lotes RF) |
| **T-038** | 12 | Performance (TWR, XIRR, Drawdown, Benchmarks) & Monitor Real FGC por Conglomerado | `T-032` | `migrations/015_v3_analytics_fgc_ips.sql`, `src/pfo/wealth/{performance.py,fgc.py}` | `TC-035`, `TC-036` |
| **T-039** | 12 | Política de Investimentos (IPS) & Rebalanceamento por Aporte Novo | `T-038` | `src/pfo/wealth/ips.py`, `tests/unit/test_ips_rebalance.py` | `TC-037` |
| **T-040** | 12 | *Agent-as-Data-Feeder* (`asset_fundamentals_cache`) & Lentes Determinísticas (Bazin/ARCA/Graham/Bogle/Dalio) | `T-031` | `migrations/016_v3_lenses_fundamentals_cache.sql`, `src/pfo/wealth/{fundamentals_cache.py,lenses.py}` | `TC-038`, `TC-039` |
| **T-041** | 12 | Integração Forecast (Proventos) + Agenda (DARF `6015`/Vencimentos) + Skills `06_investments_pro.md` + MCP Tools | `T-033`, `T-034`, `T-037`, `T-039`, `T-040` | `skills/02_wealth_radar.md`, `skills/06_investments_pro.md`, `src/pfo/mcp_server.py` | `TC-039`, `TC-040` (integração) |
| **T-042** | 12 | Teste de Ouro `TC-040`, Regressão `40/40`, Benchmarks NFRs & Release `v3.0` | `T-041` | `tests/e2e/test_v3_golden_tax.py`, `docs/TEST_EVIDENCE_v3.0.md`, `README.md` | **`40/40` TCs verdes** + `NFR-021`–`025` comprovados |

# PARTE 6 — Auditoria (`AUD-301`–`AUD-305`), Rastreabilidade e Handoff

* **Auditoria Rechecada (0 Bloqueadores):** `AUD-301` (Compliance CVM nas Lentes/Skills), `AUD-302` (isolamento físico de `asset_fundamentals_cache`), `AUD-303` (leitura XLSX zero-float), `AUD-304` (migração `v2->v3` sem custo zero indevido) e `AUD-305` (ponto de verificação da regulamentação final de dividendos 2026 em `T-035`).
* **Condição de Parada Adicional (`AGENTS.md`):** Antes de popular o seed `2026` de `tax_rules_effective_from` em `T-035`, o executor deve confirmar com o Titular a versão final vigente da regulamentação de dividendos/altas rendas 2026 (consulta pública com fechamento em 09/12/2026) ou marcar o seed com flag `DRAFT_PENDING_REGULATION`.
* **Inventário Oficial Consolidado (`docs/`):**
  1. `docs/PRD_v1.0_CONGELADO.md` (`v1.0`)
  2. `docs/PACOTE_TECNICO_v1.1_CONGELADO.md` (`v1.1`)
  3. `docs/ROADMAP_v1.1_CONGELADO.md` (`v1.1`)
  4. `docs/PACOTE_AUDITORIA_HANDOFF_v1.1_CONGELADO.md` (`v1.1`)
  5. `docs/PACOTE_EVOLUCAO_v2.0_CONGELADO.md` (`v2.0`)
  6. `docs/PACOTE_EVOLUCAO_v3.0_CONGELADO.md` (`v3.0` — este documento)