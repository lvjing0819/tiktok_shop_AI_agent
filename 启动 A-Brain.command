#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    echo '请先运行项目 start.sh 完成初始化。'
    exit 1
fi
exec .venv/bin/python -B scripts/start_abrain.py --reload-stale --open
