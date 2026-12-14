#!/usr/bin/env bash
set -euo pipefail

BUNDLE_ROOT="$(cd "$(dirname "$0")" && pwd)"
export DCF_HOME="$BUNDLE_ROOT"
export DCF_OPEN_BROWSER="${DCF_OPEN_BROWSER:-1}"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
export NO_PROXY="127.0.0.1,localhost"
export no_proxy="127.0.0.1,localhost"

VENV_DIR="$BUNDLE_ROOT/.venv"
WHEELHOUSE_DIR="$BUNDLE_ROOT/wheelhouse"

find_python() {
  for candidate in python3.12 python3.13 python3.14 python3.15 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
        command -v "$candidate"
        return 0
      fi
    fi
  done
  return 1
}

if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  echo "============================================================"
  echo "  首次启动：正在使用本地 wheelhouse 离线初始化运行环境（无需联网）..."
  echo "============================================================"
  HOST_PY="$(find_python || true)"
  if [[ -z "$HOST_PY" ]]; then
    echo "[错误] 未找到 Python 3.11 及以上版本，请先安装 Python 3.12。"
    exit 1
  fi
  if [[ ! -d "$WHEELHOUSE_DIR" ]]; then
    echo "[错误] 缺少离线依赖目录：$WHEELHOUSE_DIR"
    exit 1
  fi
  "$HOST_PY" -B -m venv "$VENV_DIR"
  "$VENV_DIR/bin/python" -B -m pip install \
    --no-index \
    --find-links "$WHEELHOUSE_DIR" \
    --no-compile \
    --disable-pip-version-check \
    data-classification-workbench
fi

echo "============================================================"
echo "  数据分类分级现场交付工作台（macOS 离线便携版）"
echo "  仅监听 127.0.0.1 本机回环端口 · 零外链 · 凭证与样本不落盘"
echo "============================================================"
echo ""

exec "$VENV_DIR/bin/python" -B -m app.main
