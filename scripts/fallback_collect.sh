#!/usr/bin/env bash
# 収集の「予備」の入口。launchd(15 分おき)から呼ぶ。中身は scripts/cycle.py、説明は docs/ops.md。
#   scripts/fallback_collect.sh            … 1 回分
#   scripts/fallback_collect.sh --dry-run  … 判定だけ(git fetch 以外は何も変えない)
cd "$(dirname "$0")/.." || exit 2
exec python3 -u -m scripts.cycle "$@"
