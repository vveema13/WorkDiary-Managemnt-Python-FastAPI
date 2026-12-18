#!/usr/bin/env bash
# One-time setup: virtualenv, install, .env, database.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PY="${PYTHON:-python3}"
"$PY" -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -e ".[dev]"

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "Created .env — edit it to add email / Teams settings."
fi

.venv/bin/wd settings >/dev/null   # creates data/workdiary.db
echo
echo "✅ Installed. Try:"
echo "   $ROOT/.venv/bin/wd serve        # web UI on http://localhost:8765"
echo "   $ROOT/.venv/bin/wd add 'something'"
echo
echo "Put 'wd' on your PATH (zsh):"
echo "   echo 'export PATH=\"$ROOT/.venv/bin:\$PATH\"' >> ~/.zshrc && source ~/.zshrc"
