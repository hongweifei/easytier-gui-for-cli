#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if ! command -v uv >/dev/null 2>&1; then
    echo "未找到 uv，请先安装：https://docs.astral.sh/uv/" >&2
    exit 1
fi
if [ ! -x .venv/bin/python ]; then
    uv sync
fi
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
exec sudo -E .venv/bin/python easytier_gui.py "$@"
