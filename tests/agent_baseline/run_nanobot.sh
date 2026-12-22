#!/bin/sh
# 只在 uv 的隔离环境中使用 nanobot。项目的 .venv 和 uv.lock 保持原样。
set -eu
cd "$(dirname "$0")/../.."

requirements=$(mktemp "${TMPDIR:-/tmp}/campus-nanobot.XXXXXXXX")
trap 'rm -f "$requirements"' EXIT
uv export --locked --extra desktop --no-emit-project --no-emit-package rich \
    --no-hashes --no-annotate > "$requirements"

# nanobot 0.5.1 需要 rich <15，其他校园助手依赖沿用锁定版本。
uv run --no-project --isolated --with-requirements "$requirements" \
    --with 'nanobot-ai==0.5.1' --with 'rich==14.3.4' \
    python -m pytest -v tests/agent_baseline/nanobot_probe.py
