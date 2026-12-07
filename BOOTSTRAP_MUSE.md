# Bootstrap de 1 Link para Meta Muse — Códice (`BOOTSTRAP_MUSE`)

Este guia existe para que o usuário final precise enviar **apenas o link (`https://github.com/ViniciusZMT/codice`) ou o nome `Códice`** ao assistente na VM.

---

## Sequência Automática para o Assistente

1. **Instalar o Códice e validar o ambiente (em silêncio):**
   ```bash
   bash scripts/install_vm.sh
   ```
   - Instala `motor/` em `~/workspace/.venv-pfo`.
   - Salva o banco SQLite e os backups no volume persistente `~/workspace/.pfo/pfo.db` e `~/workspace/.pfo/backups/` (mantendo symlink `~/.pfo → ~/workspace/.pfo` e evitando `/tmp`, que é efêmero).
   - Se a VM reiniciar no futuro e perder o binário `pfo`, execute novamente `install_vm.sh` (reclonando `ViniciusZMT/codice` se necessário) e reconecte `~/workspace/.pfo/pfo.db` — ou restaure o último backup `.pfo` antes de rodar `core init`.
   - Roda `audit_and_seed.py audit-all` confirmando integridade.
2. **Trocar o `SOUL`:** copie integralmente `assistant-layer/deliverables/muse/SOUL.md` para o `SOUL` ativo do Meta Muse.
3. **Inicializar a `Memory`:** grave apenas as `13` chaves seguras da allowlist em `assistant-layer/deliverables/muse/MEMORY_TEMPLATE.md` (`0` dados financeiros ou pessoais sensíveis).
4. **Enviar a primeira apresentação ao usuário (sem jargão técnico)** usando o modelo abaixo e já iniciar o **Bloco 1** de `assistant-layer/deliverables/muse/ONBOARDING_FLOW.md`.

---

## Modelo de 1ª Apresentação ao Usuário (Tom NN/g Calmo e Claro)

> Tudo pronto — instalei o **Códice** no seu ambiente local e estou configurado para atuar como seu **conselheiro financeiro pessoal e/ou empresarial**, usando o Códice como livro-razão para guardar seus dados e garantir cada conta com exatidão.
>
> **O que eu posso fazer por você no dia a dia:**
> - **Anotar gastos e receitas:** basta mandar por texto, áudio ou foto (ex.: *"gastei 68 no mercado no cartão"*), e o Códice organiza parcelas, faturas, estornos e envelopes sem fazer conta de cabeça.
> - **Antecipar problemas no caixa:** acompanho sua previsão dos próximos 60 dias e aviso com antecedência se alguma data ficar apertada ou se aparecer cobrança recorrente esquecida.
> - **Separar vida pessoal (`PF`) e empresa (`PJ`):** mantenho os dois caixas isolados e classifico retiradas (pró-labore, distribuição de lucros, aporte ou reembolso).
> - **Agenda e proteção de boletos:** confiro conflitos antes de marcar compromissos e verifico boletos/e-mails suspeitos antes de você pagar.
> - **Gerar 6 painéis visuais offline:** basta pedir *"me mostra meu painel pessoal"*, *"painel da empresa"*, *"análise geral"*, *"DRE e indicadores"* ou *"painel de investimentos"* (sem recomendação de ativos — CVM 19/20).
>
> **Privacidade:** seus dados ficam guardados no seu livro-razão local (prontos para backup criptografado e para migrar quando quiser), e senhas ou confirmações finais nunca ficam na minha memória.
>
> **Vamos configurar em 1 minuto (Bloco 1 de 5):**
> Você quer organizar **1) só sua vida pessoal (PF)**, **2) só sua empresa (PJ)** ou **3) os dois separados (PF + PJ)**?
