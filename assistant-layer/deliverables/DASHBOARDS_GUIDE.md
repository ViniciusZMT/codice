# Guia de Dashboards Visuais (`DASHBOARDS_GUIDE`)

**Objetivo:** Gerar painéis visuais claros, responsivos (`390px` mobile + impressão PDF A4) e confiáveis sob demanda dentro da VM do assistente — **sem servidor web (`ADR-001`)**, **sem cálculo feito de cabeça (`BR-010`)**, **sem bordões fixos (padrão NN/g)** e **sem misturar caixas `PF` e `PJ` (`BR-001`)**.

---

## 1. Catálogo de `6` Dashboards Offline

| Modo (`--mode`) | Nome do Painel | Quando o Assistente Deve Chamar | Escopo Adaptativo (`--scope`) |
|---|---|---|---|
| **`pf`** *(ou `leigo`)* | **Painel Pessoal (PF)** | Dia a dia pessoal: saldo, projeção 60d, envelopes, cartão (`%` + vencimento), radar de recorrências e próximos 7 dias. | Exclusivo `PF` |
| **`pj`** *(ou `empresarial`)* | **Painel Empresarial (PJ)** | Operação da empresa: caixa PJ, projeção 60d, DRE × Caixa, retiradas `PF ↔ PJ`, proteção de boletos e simulação "E se". | Exclusivo `PJ` |
| **`profissional`** | **Painel Profissional — KPIs & PF × PJ** | Visão gerencial com curvas de 60 dias, DTI PF, simulador de amortização SAC, Monitor FGC e política IPS (CVM 19/20). | `Só PF` (`1` col), `Só PJ` (`1` col) ou `PF + PJ` (`2` cols) |
| **`dre-indicadores`** | **Painel Contábil & Indicadores (DRE, Balanço & DTI)** | Quando o usuário pedir DRE detalhada por categoria, Balanço Patrimonial, margem, DTI ou fôlego de caixa. Respeita o contexto ativo (`--context PF\|PJ`). Nota do motor: `pfo accounting dre` gera DRE contábil apenas para `PJ`; no contexto `PF`, o painel exibe **Fluxo de Caixa PF** + Balanço + DTI sem inventar DRE (`BR-010`/`BR-039`). | `Só PF`, `Só PJ` ou `PF + PJ` |
| **`analise-geral`** | **Análise Geral — Raio-X do Período (360°)** | Fechamento de mês ou visão executiva: síntese NN/g, curvas de caixa, Top 5 gastos, semáforo de saúde, compromissos e próximos passos. | `Só PF` (`1` col), `Só PJ` (`1` col) ou `PF + PJ` (`2` cols) |
| **`investimentos`** | **Painel de Investimentos — FGC & IPS** | Carteira e patrimônio sob CVM 19/20: alocação IPS vs. meta/bandas, Monitor FGC por conglomerado, lentes descritivas (`Custo desconhecido` / `Pendente`) e simulador SAC. | `Só PF`, `Só PJ` ou `PF + PJ` |

### Regra de Escopo Adaptativo (`--scope auto | pf | pj | pf_pj`)
- **`Só PF` ou `Só PJ`:** o bloco superior expande para `100%` da largura (`1` coluna) com curva de 60 dias mais ampla, omitindo completamente o outro contexto (DTI pessoal aparece apenas no contexto `PF`).
- **`PF + PJ`:** os blocos `PF · Pessoal` (verde-petróleo `#0F766E`) e `PJ · Empresa` (azul `#1D4ED8`) ficam lado a lado em `2` colunas no desktop e empilhados no mobile, **nunca somando os dois caixas num saldo único**.

---

## 2. Como o Assistente Deve Gerar os Dashboards na VM

Use sempre o script local `deliverables/scripts/build_dashboard.py` (Python 3.11+ stdlib puro, HTML/CSS/SVG 100% inline, aceita `--output` ou `--out`):

```bash
# 1. Painel Pessoal (PF)
python3 pfo-assistant-layer/deliverables/scripts/build_dashboard.py \
  --mode pf --db ~/workspace/pfo_e2e_pilot.db --out ~/workspace/painel_pf.html

# 2. Painel Empresarial (PJ)
python3 pfo-assistant-layer/deliverables/scripts/build_dashboard.py \
  --mode pj --db ~/workspace/pfo_e2e_pilot.db --out ~/workspace/painel_pj.html

# 3. Painel Profissional (detecta automaticamente Só PF, Só PJ ou PF + PJ)
python3 pfo-assistant-layer/deliverables/scripts/build_dashboard.py \
  --mode profissional --scope auto --db ~/workspace/pfo_e2e_pilot.db --out ~/workspace/painel_profissional.html

# 4. Painel Contábil & Indicadores (respeita o contexto ativo da conversa: PF ou PJ)
python3 pfo-assistant-layer/deliverables/scripts/build_dashboard.py \
  --mode dre-indicadores --context PJ --db ~/workspace/pfo_e2e_pilot.db --out ~/workspace/painel_dre_pj.html

# 5. Análise Geral — Raio-X 360°
python3 pfo-assistant-layer/deliverables/scripts/build_dashboard.py \
  --mode analise-geral --scope auto --db ~/workspace/pfo_e2e_pilot.db --out ~/workspace/painel_geral.html

# 6. Painel de Investimentos — FGC & IPS (CVM 19/20)
python3 pfo-assistant-layer/deliverables/scripts/build_dashboard.py \
  --mode investimentos --scope pf --db ~/workspace/pfo_e2e_pilot.db --out ~/workspace/painel_investimentos.html
```

- **Preview offline sem banco:** adicione `--demo` no lugar de `--db` para validar o layout ilustrativo.
- **Envio ao usuário:** envie o arquivo `.html` (abre offline no celular ou desktop) ou converta para PDF A4 via impressão local sem alterar nenhum número.
- **Privacidade & Compliance:** nunca grave números do dashboard na `Memory` (`NFR-043`/`NFR-045`); preserve sempre o rodapé **CVM 19/20** (`BR-035`), o aviso de contador na DRE e os estados `Indisponível` / `Sem histórico suficiente (< 2 meses)` / `Custo desconhecido` (`BR-039`).

## 3. Dados, períodos e impressão

Com --scope auto, --context PF ou --context PJ restringe a saída a um único contexto ativo. Sem --context, auto detecta os contextos ativos. Escopos explícitos exigem os contextos solicitados ativos. Os painéis Pessoal e Empresarial são exclusivos do seu contexto.

Use --ref-date AAAA-MM-DD para definir a data de projeção e --ref-month AAAA-MM para selecionar a competência. O Top 5 compara gastos em reais dentro do próprio contexto, líquidos de estornos, sem duplicar pagamento de fatura. Valores ausentes são indicados na interface.

Em dados reais, use --amortization-cents para simular amortização do primeiro financiamento ativo de cada contexto. No Empresarial, use --extra-expense-cents para comparar a projeção base com uma despesa adicional. Sem valor informado, o painel sinaliza que o cenário está indisponível.

Na impressão, o navegador usa A4 retrato com margens de 12 mm e disposição em uma coluna. As legendas preservam os estados sem depender da cor. Arquivos gerados com um banco real devem ficar fora do Git.
