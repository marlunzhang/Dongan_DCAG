#!/usr/bin/env bash
set -euo pipefail

BUNDLE_ROOT="$(cd "$(dirname "$0")" && pwd)"
export DCF_HOME="$BUNDLE_ROOT"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1

VENV_PY="$BUNDLE_ROOT/.venv/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
  echo "[提示] 尚未初始化本地环境，请先运行一次 启动工作台.command。" >&2
  exit 1
fi

exec "$VENV_PY" -B -m app.collectors.cli "$@"
