#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${PFO_VENV_DIR:-$HOME/workspace/.venv-pfo}"
PFO_DATA_DIR="${PFO_DATA_DIR:-$HOME/workspace/.pfo}"
BACKUP_DIR="$PFO_DATA_DIR/backups"

echo "[codice] Raiz do monorepo: $ROOT_DIR"
echo "[codice] Garantindo diretório persistente do banco e backups: $PFO_DATA_DIR"
mkdir -p "$PFO_DATA_DIR" "$BACKUP_DIR"
chmod 700 "$PFO_DATA_DIR" "$BACKUP_DIR"

# Migra banco legado de ~/.pfo/pfo.db (se existir fora de ~/workspace) para o volume persistente
if [ ! -L "$HOME/.pfo" ] && [ -f "$HOME/.pfo/pfo.db" ] && [ ! -f "$PFO_DATA_DIR/pfo.db" ]; then
  echo "[codice] Migrando banco existente de ~/.pfo/pfo.db para $PFO_DATA_DIR/pfo.db"
  cp -p "$HOME/.pfo/pfo.db" "$PFO_DATA_DIR/pfo.db"
  chmod 600 "$PFO_DATA_DIR/pfo.db"
fi

# Mantém ~/.pfo apontando para o volume persistente ~/workspace/.pfo quando possível
if [ ! -e "$HOME/.pfo" ]; then
  ln -s "$PFO_DATA_DIR" "$HOME/.pfo"
fi

echo "[codice] Criando/atualizando venv isolado em: $VENV_DIR"
mkdir -p "$(dirname "$VENV_DIR")"

if [ ! -x "$VENV_DIR/bin/python" ]; then
  python3 -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install -e "$ROOT_DIR/motor"

echo "[codice] Verificando Códice (pfo)..."
"$VENV_DIR/bin/pfo" core version

if [ -f "$PFO_DATA_DIR/pfo.db" ]; then
  chmod 600 "$PFO_DATA_DIR/pfo.db"
  echo "[codice] Banco persistente encontrado: $PFO_DATA_DIR/pfo.db"
  "$VENV_DIR/bin/pfo" --db "$PFO_DATA_DIR/pfo.db" core health || true
else
  echo "[codice] Nenhum banco em $PFO_DATA_DIR/pfo.db ainda (verifique backups em $BACKUP_DIR ou nuvem antes de core init)."
fi

echo "[codice] Executando auditoria da camada operacional..."
"$VENV_DIR/bin/python" "$ROOT_DIR/assistant-layer/deliverables/scripts/audit_and_seed.py" audit-all

echo "[codice] Pronto! Banco persistente: $PFO_DATA_DIR/pfo.db"
echo "  - SOUL:   $ROOT_DIR/assistant-layer/deliverables/muse/SOUL.md"
echo "  - Memory: $ROOT_DIR/assistant-layer/deliverables/muse/MEMORY_TEMPLATE.md"
echo "  - Guia:   $ROOT_DIR/BOOTSTRAP_MUSE.md"
