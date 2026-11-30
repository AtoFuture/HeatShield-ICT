#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ "${1:-}" == "--setup" ]]; then
  shift
  INDEX_URL="${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple}"
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 .venv || uv venv .venv
    uv pip install --python .venv/bin/python --index-url "$INDEX_URL" -r runtime/requirements-runtime.txt
  else
    python3 -m venv .venv
    .venv/bin/python -m pip install -i "$INDEX_URL" -r runtime/requirements-runtime.txt
  fi
fi

if [[ ! -x ".venv/bin/python" ]]; then
  echo "未检测到虚拟环境 .venv/bin/python。"
  echo "首次运行请执行: ./start-local.sh --setup"
  echo "或手动执行:"
  echo "  python3 -m venv .venv && .venv/bin/pip install -r runtime/requirements-runtime.txt"
  exit 1
fi

exec .venv/bin/python -B runtime/scripts/run_local.py "$@"
