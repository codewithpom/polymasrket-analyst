#!/usr/bin/env bash
# Convenience launcher (paper mode by default). For live: LIVE=1 ./run.sh
set -euo pipefail
cd "$(dirname "$0")"
source .venv/bin/activate
exec python main.py
