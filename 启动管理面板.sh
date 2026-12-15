#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    uv sync
fi
exec sudo -E .venv/bin/python easytier_gui.py "$@"
