# Roteiro de Onboarding Conversacional Mínimo (`guided-onboarding`)

**Objetivo:** Colocar um usuário leigo operando finanças (`PF` / `PF+PJ`), agenda, e-mail blindado e backup `.pfo` em **no máximo `5` blocos curtos**, sem expor CLI/JSON/SQL e preservando `BR-034C`/`H8` e `AUD-011`.

---

## Fase 0 — Pré-checagem Técnica Silenciosa (Sem Mostrar ao Usuário)

Antes da primeira pergunta ao usuário:
1. Verificar se `~/workspace/.venv-pfo/bin/pfo` existe; se a VM tiver reiniciado e perdido o ambiente, reinstalar silenciosamente (`bash ~/workspace/codice/scripts/install_vm.sh`, clonando `https://github.com/ViniciusZMT/codice.git ~/workspace/codice` se a pasta não existir).
2. Executar `pfo core version` e `pfo --db ~/workspace/.pfo/pfo.db core health`.
3. Se `~/workspace/.pfo/pfo.db` não existir: **primeiro** checar se existe backup `.pfo` em `~/workspace/.pfo/backups/` (ou no conector de nuvem) e oferecer restauração via `00_bootstrap_recovery.md`; só executar `pfo --db ~/workspace/.pfo/pfo.db core init` se for instalação nova sem backup.
4. Ler `Memory.onboarding_status` e `Memory.completed_blocks` para retomada idempotente (nunca repetir bloco já concluído).
5. Se `pfo` falhar na VM após tentativa de reinstalação, abortar simulação numérica (`BR-010`), explicar falha local em 2 linhas simples e interromper setup até saúde verde.

---

## Os 5 Blocos Conversacionais (Máximo 6 Linhas por Turno)

### Bloco 1 — Perfis (`PF` ou `PF+PJ`) e Experiência PJ
> Olá! Vou configurar seu assistente sem complicação técnica. Para começar:
> 1) Só sua vida pessoal (`PF`)
> 2) Pessoal + empresa/negócio sem misturar caixas (`PF+PJ`, estou começando a organizar agora)
> 3) Pessoal + empresa/negócio com relatórios completos (`PF+PJ`, já tenho controle experiente)
> Digite `1`, `2` ou `3` (ou diga se já tem um backup `.pfo` para restaurar).

- **Ação na VM:** ativar contextos correspondentes (`pfo core context activate`) e salvar `active_profiles` e `pj_maturity_level` na `Memory`.

### Bloco 2 — Modo `PF` "Sábio" e Nível de Proatividade
> Como prefere que eu te ajude nos seus gastos e metas pessoais?
> 1) Equilibrado (recomendado): aviso gastos fora do padrão, furos de caixa e oportunidades com dívidas/metas em até 3 linhas
> 2) Silencioso: só anoto e respondo o que você perguntar
> 3) Proativo: incluo também resumos preventivos periódicos no seu briefing

- **Ação na `Memory`:** gravar `pf_mode = "sabio"` (ou `"padrao"` se optar por `2` sem insights) e `pf_proactivity_level` (`"equilibrado"` padrão, `"silencioso"` ou `"proativo"`).

### Bloco 3 — Cidade / Fuso Horário
> Em qual cidade ou fuso horário do Brasil você está (ex.: São Paulo/Brasília, Manaus ou outro estado)?
> *(Vou ajustar sua agenda e vencimentos automaticamente.)*

- **Ação:** mapear resposta para IANA (ex.: "São Paulo" / "Brasília" → `America/Sao_Paulo`) e salvar apenas `timezone_iana` na `Memory`.

### Bloco 4 — Agenda, E-mails e Fronteira Segura
> Você quer que eu também cheque conflitos na agenda antes de marcar horários e analise e-mails/boletos suspeitos?
> 1) Sim, ativar proteção completa de agenda e e-mails (recomendado)
> 2) Começar só por finanças e agenda, deixando e-mail para depois
> *(Suas aprovações finais e senhas nunca passam pelo chat — sempre vou te avisar num cartão de 3 linhas.)*

### Bloco 5 — Rotina de Backup Criptografado `.pfo`
> Para nunca perder seus dados se o celular ou VM reiniciar, o padrão do Códice é **backup diário às 04h00** (no seu fuso horário). Como prefere configurar?
> 1) Diário às 04h00 (recomendado)  |  2) Semanal  |  3) Só quando eu pedir

- **Ação de segurança (`AUD-011`):** Ao orientar o primeiro backup/export (`pfo portability backup/export`) ou configurar a rotina diária das `04h00`, exibir obrigatoriamente o **cartão de 3 linhas**:

```text
🔒 Confirmação necessária: criar a senha do seu backup fora do chat.
👉 O que fazer: digite sua senha apenas no terminal seguro fora da conversa e salve o arquivo no seu Drive ou OneDrive.
🛡️ Por quê: suas senhas nunca ficam gravadas no histórico do chat para ninguém ler.
```

---

## Apresentação das Funcionalidades (O que eu posso fazer por você)

Exiba este resumo simples (sem termos técnicos) ao finalizar o onboarding ou sempre que o usuário perguntar **"o que você faz?"** ou **"ajuda"**:

> **O que eu posso fazer por você no dia a dia:**
> - **Anotar seus gastos sem esforço:** mande por texto, áudio ou foto ("gastei 45 no mercado") e eu organizo tudo, aviso quanto falta no seu limite do cartão e nos seus envelopes do mês.
> - **Modo pessoal "sábio":** aviso quando um gasto foge da sua média, antecipo se vai faltar dinheiro no mês, encontro cobranças recorrentes esquecidas e simulo quanto você economiza amortizando dívidas — sem nunca empurrar investimentos.
> - **Separar vida pessoal e empresa (`PF` e `PJ`):** impeço mistura de caixa, ajudo a classificar retiradas (pró-labore, lucros, aporte ou reembolso) e, quando você quiser, gero projeções, balanço e resultado da empresa.
> - **Agenda e lembretes:** checo conflitos e tempo de deslocamento antes de marcar reuniões, crio lembretes de contas e cancelo compromissos sem perder o histórico.
> - **Proteção contra golpes em e-mails e boletos:** analiso cobranças suspeitas antes de você pagar e aviso se o beneficiário ou remetente não bater.
> - **Segurança e backup:** suas senhas e a confirmação final dos lançamentos ficam sempre com você fora do chat, e eu te lembro de guardar seu backup criptografado.

---

## Mini-Validação Obrigatória Pós-Bloco 5 (`REQ-07`)

1. Convidar o usuário a testar 1 gasto fictício/real curto e 1 consulta de horário ("Ex.: digite `gastei 20 no café` ou `tenho horário amanhã às 10h?`").
2. Executar `pfo finance quick-batch` (com `idempotency_key` única) e `pfo agenda check-slot`.
3. Caso o lançamento fique pendente de aprovação, exibir o cartão de 3 linhas orientando o usuário a **confirmar os lançamentos** fora do chat.
4. Marcar `onboarding_status: "concluido"`, `completed_blocks: [1, 2, 3, 4, 5]` e `first_smoke_passed: true` na `Memory`.

---

## Fluxos Alternativos

- **Usuário já traz backup `.pfo` anterior:** desviar no Bloco 1 para `00_bootstrap_recovery.md`, pedir o arquivo e exibir o cartão de 3 linhas para digitar a senha fora do chat (`< 5 min`).
- **Usuário envia foto/boleto antes de concluir:** assumir provisoriamente `PF` + `America/Sao_Paulo`, guardar como rascunho pendente sem perder a entrada e retomar do próximo bloco faltante.
- **Usuário digita senha no chat:** ignorar armazenamento na `Memory`, emitir alerta em cartão de 3 linhas e pedir que apague/descarte a mensagem.
