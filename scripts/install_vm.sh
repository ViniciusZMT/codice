#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${PFO_VENV_DIR:-$HOME/workspace/.venv-pfo}"

echo "[pfo-assistant] Raiz do monorepo: $ROOT_DIR"
echo "[pfo-assistant] Criando/atualizando venv isolado em: $VENV_DIR"
mkdir -p "$(dirname "$VENV_DIR")"

if [ ! -x "$VENV_DIR/bin/python" ]; then
  python3 -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install -e "$ROOT_DIR/motor"

echo "[pfo-assistant] Verificando motor pfo..."
"$VENV_DIR/bin/pfo" core version

echo "[pfo-assistant] Executando auditoria da camada operacional..."
"$VENV_DIR/bin/python" "$ROOT_DIR/assistant-layer/deliverables/scripts/audit_and_seed.py" audit-all

echo "[pfo-assistant] Pronto! Agora aplique:"
echo "  - SOUL:   $ROOT_DIR/assistant-layer/deliverables/muse/SOUL.md"
echo "  - Memory: $ROOT_DIR/assistant-layer/deliverables/muse/MEMORY_TEMPLATE.md"
echo "  - Guia:   $ROOT_DIR/BOOTSTRAP_MUSE.md"
