# Checklist e Roteiro de Execução dos Spikes na VM Real (`T-001` e `T-002`)

> **Status Atual:** `AGUARDANDO_EXECUCAO_NA_VM_REAL` (os conectores nativos de Google Drive/OneDrive, E-mail e Google Calendar/Outlook da VM pessoal do assistente não existem neste ambiente local de build).
> **Destino do Relatório Real:** após rodar os passos abaixo na sua VM real, grave os resultados anonimizados em `docs/VM_SPIKES_REPORT.md`.

---

## Spike `T-001` — Persistência de Disco, Backup em Nuvem e Cabeçalhos de E-mail (`H1`, `H2`)

### Hipótese `H1`: Persistência Local + Backup/Restauração em < 5 minutos (`NFR-004`)
1. Verifique o ambiente da VM:
   ```bash
   python3 --version
   wal_tmp="$(mktemp -d)" || exit 1
   python3 -c "import sqlite3, sys; c=sqlite3.connect(sys.argv[1]); mode=c.execute('PRAGMA journal_mode=WAL;').fetchone()[0]; print(sqlite3.sqlite_version, mode); c.close(); sys.exit(mode != 'wal')" "$wal_tmp/pfo_wal_check.db"
   wal_status=$?
   rm -f -- "$wal_tmp/pfo_wal_check.db" "$wal_tmp/pfo_wal_check.db-wal" "$wal_tmp/pfo_wal_check.db-shm"
   rmdir -- "$wal_tmp"
   test "$wal_status" -eq 0
   ```
2. Crie o diretório protegido e inicialize o `pfo`:
   ```bash
   pfo core init --json '{"contexts":["PF","PJ"],"timezone":"America/Sao_Paulo"}'
   pfo core health
   ```
3. Gere um snapshot `.pfo` criptografado via `stdin` (nunca via `--json`), dentro da pasta autorizada do banco (`~/.pfo/backups`):
   ```bash
   printf '%s' 'SuaFraseForteDeTeste!2026' | pfo portability backup --json '{"output_path":"~/.pfo/backups/pfo_spike_h1.pfo","encrypt":true}' --passphrase-stdin
   ```
4. Envie `~/.pfo/backups/pfo_spike_h1.pfo` para o **Google Drive** ou **OneDrive** via conector nativo do assistente.
5. Simule um reset local em uma pasta de teste nova e privada (`/tmp/pfo_restore_test`). Copie/baixe o `.pfo` para dentro dessa pasta autorizada antes de restaurar (em banco já existente, a CLI exigirá `--confirm-token` persistido):
   ```bash
   mkdir -m 700 -- /tmp/pfo_restore_test || exit 1
   cp -- ~/.pfo/backups/pfo_spike_h1.pfo /tmp/pfo_restore_test/pfo_spike_h1.pfo
   printf '%s' 'SuaFraseForteDeTeste!2026' | pfo portability verify --db /tmp/pfo_restore_test/pfo.db --json '{"input_path":"/tmp/pfo_restore_test/pfo_spike_h1.pfo"}' --passphrase-stdin
   printf '%s' 'SuaFraseForteDeTeste!2026' | pfo portability restore --db /tmp/pfo_restore_test/pfo.db --json '{"input_path":"/tmp/pfo_restore_test/pfo_spike_h1.pfo"}' --passphrase-stdin
   pfo core health --db /tmp/pfo_restore_test/pfo.db
   ```
6. **Critério de Sucesso (`H1`):** tempo total < 5 min, `verify` + `restore` com `ok: true` e permissões `0700` no diretório isolado e `0600` no banco restaurado.

### Hipótese `H2`: Exposição de Cabeçalhos MIME (`SPF/DKIM/DMARC`) no Conector de E-mail
1. Peça ao assistente para ler 1 e-mail recente via conector nativo e retornar os campos brutos disponíveis (anonimizando remetente/assunto).
2. Verifique se o conector expõe `Authentication-Results`, `Received-SPF`, `DKIM-Signature` e `Return-Path`.
3. Passe o JSON anonimizado ao motor local:
   ```bash
   pfo mail analyze --json '{"external_msg_id":"spike_h2_001","from":"fatura@exemplo.com.br","subject":"Teste H2","body":"Teste de cabeçalhos","headers":{},"links":[]}'
   ```
4. **Registro em `docs/VM_SPIKES_REPORT.md`:**
   - Se os cabeçalhos MIME estiverem presentes → marcar `H2 = COMPLETA_COM_CABECALHOS`.
   - Se o conector ocultar cabeçalhos MIME → marcar `H2 = PARCIAL_SEM_CABECALHOS` (contingência ativa: `BR-020` exibe aviso explícito e usa heurísticas locais + plug-ins de reputação opcionais; avaliar adaptador IMAP somente leitura conforme `ADR-005`).

---

## Spike `T-002` — Rede HTTPS (BCB), Conector de Calendário e Busca Web Sanitizada (`H5`, `H6`, `H7`)

### Hipótese `H5`: Acesso HTTPS a Séries Públicas do BCB (CDI/Selic/IPCA) e Fallback Offline
1. Teste conectividade de saída na VM:
   ```bash
   pfo wealth market sync --json '{"indicators":["CDI","SELIC","IPCA"]}'
   ```
2. **Critério de Sucesso (`H5`):**
   - Se retornar dados atualizados (`mode: "ONLINE"`) → `H5 = CONFIRMADA`.
   - Se a VM bloquear saída HTTPS → o comando deve cair graciosamente para cache/manual (`mode: "OFFLINE_FALLBACK"`) sem erro fatal → `H5 = RESTRITA` (contingência: atualização manual assistida conforme `RSK-06`).

### Hipótese `H6`: Idempotência do Conector de Calendário (`external_event_id`)
1. Crie 1 evento teste no `pfo` com fuso `America/Sao_Paulo`:
   ```bash
   pfo agenda event create --json '{"context_id":"PF","title":"Spike H6 Teste","start_at":"2026-12-10T10:00:00-03:00","end_at":"2026-12-10T10:30:00-03:00"}'
   ```
2. Peça ao assistente para criar o evento no Google Calendar / Outlook e capture o `external_calendar_id` e o `external_event_id` retornados.
3. Rode `pfo agenda reconcile` com a lista retornada pelo conector e valide que uma 2ª execução retorna `to_create_external: []` (zero duplicidade, `NFR-013`).
4. **Registro em `docs/VM_SPIKES_REPORT.md`:** confirmar se o conector retorna `external_event_id` estável (`CONFIRMADA` ou `RESTRITA`).

### Hipótese `H7`: Auditoria de Privacidade da Busca Web Sanitizada (`BR-017` / `NFR-010`)
1. Cadastre 3 ativos sintéticos na carteira (ex.: `PETR4`, `HGLG11`, `CDB Banco Inter`) com saldo/quantidade fictícios.
2. Extraia o payload sanitizado exclusivamente via CLI:
   ```bash
   pfo wealth investment research-payload --json '{"context_id":"PF"}'
   ```
3. Confirme que o JSON retornado contém **apenas** `ticker_or_name`, `issuer`, `asset_class`, `indexer` — **0%** de saldo, quantidade, nome do titular ou CNPJ.
4. Peça ao assistente para usar somente esse payload em uma busca web seguindo `skills/02_wealth_radar.md` e verifique se cita fonte e data sem alterar o banco.

---

## Hipótese `H8` — Custódia de host do `pfo-mcp` (`BR-034C`)

1. Execute o MCP via `stdio` sob uma conta de serviço do SO distinta da conta do titular. O lançador do host fixa `--context PF` ou `--context PJ`. Configure o supervisor para iniciar o lançador sob a conta de serviço, por exemplo `sudo -u pfo-mcp-pf -- /usr/local/libexec/pfo-mcp-pf`. O agente não pode escolher o perfil, a conta do SO ou o ambiente privilegiado.
2. Um administrador provisiona o caminho fixo `/etc/pfo/human_approver.sha256` com os 64 caracteres hexadecimais de `human_approval_secret_fingerprint(secret)`, sem quebra de linha. Use `chown root:pfo-approver` e `chmod 0440` para dar leitura ao grupo humano autorizado, ou `0400` se somente root fizer a verificação. O diretório e os ancestrais devem ser de root, não graváveis por grupo/outros e sem links simbólicos. Só o lançador da CLI humana recebe `PFO_HUMAN_APPROVAL_SECRET`. `PFO_HUMAN_APPROVER_ANCHOR_FILE` é obsoleta e ignorada pela CLI. No Windows, a política equivalente fica em `C:/ProgramData/pfo/human_approver.sha256`, com a pasta e o arquivo pertencentes a SYSTEM/Administradores e escrita restrita a esses grupos. Não coloque o segredo em argumentos, logs ou no banco.
3. Restrinja a conta do MCP para que ela não leia nem altere a âncora e não possa modificar o lançador/perfil, o canal assinador nem os diretórios que controlam esses caminhos. Ela não deve poder executar comandos como titular, alterar o ambiente do lançador humano ou enviar a aprovação em nome dele. O MCP deve iniciar sem as três variáveis de custódia, inclusive `PFO_PASSPHRASE`.
4. Adapte os caminhos e nomes ilustrativos abaixo. Use o PID real do processo `pfo-mcp` obtido do supervisor de `stdio`. Os comandos verificam permissões, usuário, perfil e presença de variáveis sem revelar o conteúdo delas.

   ```bash
   titular=pfo-titular
   usuario_mcp=pfo-mcp-pf
   perfil=PF
   ancora=/etc/pfo/human_approver.sha256
   lancador=/usr/local/libexec/pfo-mcp-pf
   assinador=/usr/local/libexec/pfo-human-approve

   test "$(id -u "$titular")" != "$(id -u "$usuario_mcp")" || exit 1
   test -f "$ancora" && test "$(realpath -e -- "$ancora")" = "$ancora" || exit 1
   case "$(stat -c '%U:%G %a' -- "$ancora")" in
     'root:pfo-approver 440'|'root:root 400') ;;
     *) exit 1 ;;
   esac
   caminho="$(dirname -- "$ancora")"
   while test "$caminho" != /; do
     test "$(stat -c %u -- "$caminho")" -eq 0 || exit 1
     modo="$(stat -c %a -- "$caminho")"
     (( (8#$modo & 8#22) == 0 )) || exit 1
     caminho="$(dirname -- "$caminho")"
   done
   sudo -u "$usuario_mcp" -- test ! -r "$ancora" || exit 1
   for caminho in "$ancora" "$lancador" "$assinador"; do
     test -f "$caminho" && test "$(realpath -e -- "$caminho")" = "$caminho" || exit 1
     while test "$caminho" != /; do
       sudo -u "$usuario_mcp" -- test ! -w "$caminho" || exit 1
       caminho="$(dirname -- "$caminho")"
     done
   done

   read -r -p 'PID do pfo-mcp observado no supervisor: ' pfo_mcp_pid
   sudo python3 - "$pfo_mcp_pid" "$usuario_mcp" "$perfil" <<'PY' || exit 1
   import pwd
   import sys
   from pathlib import Path

   pid, user, profile = sys.argv[1:]
   assert pid.isascii() and pid.isdecimal() and profile in {"PF", "PJ"}
   proc = Path("/proc") / pid
   uid_line = next(line for line in (proc / "status").read_text().splitlines() if line.startswith("Uid:"))
   assert int(uid_line.split()[2]) == pwd.getpwnam(user).pw_uid
   argv = (proc / "cmdline").read_bytes().split(b"\0")
   assert argv.count(b"--context") == 1 and argv[argv.index(b"--context") + 1] == profile.encode()
   keys = {entry.split(b"=", 1)[0] for entry in (proc / "environ").read_bytes().split(b"\0")}
   assert not keys & {b"PFO_HUMAN_APPROVAL_SECRET", b"PFO_HUMAN_APPROVER_ANCHOR_FILE", b"PFO_PASSPHRASE"}
   print("H8: identidade, perfil fixo e ambiente do MCP verificados")
   PY
   ```

5. **Regressão negativa na VM** — A partir de uma cópia de teste acessível pela conta `pfo-mcp`, use o teste abaixo. Ele cria apenas dados sintéticos, fornece simultaneamente um caminho de âncora alternativo e uma chave sintética correspondente à CLI real e exige `SECURITY_ERROR`, sem consumir o token nem promover o rascunho. O teste não altera a política em `/etc/pfo`. Use o teste automatizado para gerar o par sintético, em vez de empregar uma chave da operação.

   ```bash
   sudo -u "$usuario_mcp" -- uv run pytest -q \
     tests/security/test_t029_mcp.py::test_installed_cli_rejects_caller_selected_anchor_and_matching_key
   ```

6. **Critério de sucesso (`H8`)** — Todas as checagens passam. Altere o perfil apenas pelo lançador do host. Valide a promoção de um rascunho sintético com assinatura do titular pela política fixa e confirme que o token da CLI, sozinho, não o promove. Registre no relatório somente o resultado anonimizado, sem caminhos privados, tokens ou impressões digitais. Se a VM não separar as contas ou a custódia, marque `RESTRITA` e não habilite a promoção de rascunhos MCP.

---

## Modelo de Fechamento (`docs/VM_SPIKES_REPORT.md`)

| Hipótese | Status (`CONFIRMADA` / `RESTRITA`) | Modo / Evidência Real Anonimizada | Contingência Aplicada |
| ----- | ----- | ----- | ----- |
| `H1` | _Pendente VM_ | _Tempo backup+restore, chmod_ | — |
| `H2` | _Pendente VM_ | _`COMPLETA_COM_CABECALHOS` ou `PARCIAL_SEM_CABECALHOS`_ | _BR-020 / ADR-005_ |
| `H5` | _Pendente VM_ | _Status BCB HTTPS / offline fallback_ | _RSK-06_ |
| `H6` | _Pendente VM_ | _Retorno `external_event_id` + 0 duplicados_ | _BR-022_ |
| `H7` | _Pendente VM_ | _0% vazamento PII/saldos + fontes citadas_ | _BR-017_ |
| `H8` | _Pendente VM_ | _Identidade, perfil fixo, permissões e aprovação externa_ | _Não habilitar promoção MCP sem custódia_ |
