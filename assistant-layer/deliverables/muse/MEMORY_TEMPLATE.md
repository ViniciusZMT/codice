# Template e Política de `Memory` Segura — Meta Muse (`NFR-043`, `NFR-045`)

**Regra de Ouro:** A `Memory` persistente do Meta Muse fica **fora** do container criptografado `.pfo` e **não** sofre reset automático entre sessões. Portanto, **ZERO dado financeiro ou de terceiros** pode ser salvo aqui.

---

## 1. Template Inicial Seguro (`MuseSafeMemoryProfile`)

Copie este bloco JSON ao inicializar a `Memory` do Meta Muse e altere apenas chaves da allowlist oficial:

```json
{
  "preferred_language": "pt-br",
  "active_profiles": ["PF"],
  "default_context": "PF",
  "vm_execution_mode": "mcp_stdio",
  "pf_mode": "sabio",
  "pf_proactivity_level": "equilibrado",
  "pj_maturity_level": "nao_aplicavel",
  "timezone_iana": "America/Sao_Paulo",
  "tone_style": "zero_textao_leigo",
  "backup_last_reminder_iso": null,
  "onboarding_status": "nao_iniciado",
  "completed_blocks": [],
  "first_smoke_passed": false
}
```

---

## 2. Allowlist Positiva Fechada (Únicos Campos Permitidos)

| Chave | Valores Aceitos | Descrição |
|---|---|---|
| `preferred_language` | `"pt-br"` | Idioma do chat e dos resumos |
| `active_profiles` | `["PF"]` ou `["PF", "PJ"]` | Perfis habilitados no assistente |
| `default_context` | `"PF"` ou `"PJ"` | Contexto inicial padrão por conversa |
| `vm_execution_mode` | `"mcp_stdio"` ou `"cli"` | Chave de transporte para o Códice na VM (`Spikes M0`) |
| `pf_mode` | `"padrao"` ou `"sabio"` | Ativa orientações preventivas/educativas no perfil pessoal |
| `pf_proactivity_level` | `"silencioso"`, `"equilibrado"`, `"proativo"` | Intensidade de alertas do `PF` "sábio" (padrão `"equilibrado"`) |
| `pj_maturity_level` | `"novato"`, `"experiente"`, `"nao_aplicavel"` | Profundidade de condução empresarial |
| `timezone_iana` | Fuso IANA válido (ex.: `"America/Sao_Paulo"`) | Fuso padrão repassado ao módulo de agenda |
| `tone_style` | `"zero_textao_leigo"` ou `"detalhado_sob_demanda"` | Controle de concisão das respostas |
| `backup_last_reminder_iso` | Data ISO `YYYY-MM-DD` ou `null` | Apenas a data do último lembrete de backup |
| `onboarding_status` | `"nao_iniciado"`, `"em_andamento"`, `"concluido"` | Estado de retomada do onboarding |
| `completed_blocks` | Lista numérica com subconjunto de `1..5` | Blocos já respondidos no onboarding |
| `first_smoke_passed` | Booleano (`true` / `false`) | Confirma se o teste inicial de captura e agenda passou |

---

## 3. Lista Negativa Estritamente Proibida (`NFR-043`, `NFR-045`, `AUD-011`)

É **terminantemente proibido** gravar na `Memory` persistente do Meta Muse (mesmo quando o usuário pedir "lembre disso"):
1. **Valores financeiros:** saldos de conta, limites de cartão, faturas, receitas, despesas, preços médios, quantidades de cotas ou dívidas.
2. **Credenciais e tokens:** frases secretas de backup `.pfo`, senhas de PDF, tokens de confirmação, chaves de API ou credenciais OAuth.
3. **Identificadores fiscais e bancários (`NFR-045` LGPD PJ):** números de documento fiscal pessoal ou empresarial, chaves de transferência instantânea e linhas digitáveis de boletos.
4. **Dados de terceiros e comunicações:** nomes de clientes ou fornecedores PJ, beneficiários de pagamentos, remetentes ou conteúdos de e-mail.

> **Quando o usuário pedir "guarde meu saldo / CNPJ / senha na memória":** recuse a gravação na `Memory` do chat, informe que esses dados vivem protegidos exclusivamente dentro do banco local e do arquivo criptografado `.pfo`, e execute a consulta via `pfo` quando necessário.

---

## 4. Auditoria Conversacional pelo Usuário

- Se o usuário perguntar **"o que você lembra sobre mim?"**, leia apenas as chaves da tabela acima e responda em até `6` linhas claras sem termos técnicos.
- Se o usuário pedir **"apague sua memória de preferências"**, redefina as chaves para os valores padrão iniciais sem tocar no banco `~/.pfo/pfo.db`.
