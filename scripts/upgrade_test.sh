#!/usr/bin/env bash
# Testa atualização: a versão anterior cria e popula o banco; a versão atual migra e continua.
# Uso: scripts/upgrade_test.sh <tag-atual>   (ex.: v0.2.0)
set -euo pipefail

CURRENT="${1:-HEAD}"
PREV="$(git describe --tags --abbrev=0 --match 'v*.*.*' "${CURRENT}^" 2>/dev/null || true)"
PREV="${2:-$PREV}"
if [[ -z "${PREV}" ]]; then
  echo "Nenhuma versão anterior a ${CURRENT}: nada a testar."
  exit 0
fi
echo "Atualização ${PREV} -> ${CURRENT}"

WORK="$(mktemp -d)"
trap 'git worktree remove --force "${WORK}/prev" >/dev/null 2>&1 || true; rm -rf "${WORK}"' EXIT
git worktree add --detach "${WORK}/prev" "${PREV}" >/dev/null
(cd "${WORK}/prev" && uv sync --frozen --no-dev -q)

PG_URL="${MENSAGEIRO_TEST_PG_URL:-postgresql+psycopg://mensageiro:mensageiro@localhost/mensageiro_test}"
for URL in "sqlite:///${WORK}/upgrade.db" "${PG_URL}"; do
  echo "== ${URL%%:*}"
  if [[ "${URL}" == postgresql* ]]; then
    uv run python - "${URL}" <<'PY'
import sys
from sqlalchemy import create_engine, text
with create_engine(sys.argv[1]).begin() as c:
    c.execute(text("DROP SCHEMA IF EXISTS public CASCADE")); c.execute(text("CREATE SCHEMA public"))
PY
  fi
  export MENSAGEIRO_DATABASE_URL="${URL}" MENSAGEIRO_DATA_DIR="${WORK}"
  uv run python scripts/upgrade_check.py --phase seed --project "${WORK}/prev"
  uv run python scripts/upgrade_check.py --phase verify --project .
done
echo "Atualização OK"
