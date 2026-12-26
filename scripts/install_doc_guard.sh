#!/bin/sh
set -eu
cd "$(git rev-parse --show-toplevel)"
test -x .githooks/pre-commit && test -f scripts/doc_guard.py || exit 1
path="$PWD/.githooks"
existing=$(git config --get core.hooksPath || true)
if [ "$existing" = "$path" ]; then exit 0; fi
if [ -n "$existing" ] || [ -n "$(find "$(git rev-parse --git-path hooks)" -type f ! -name '*.sample' -print 2>/dev/null)" ]; then
    echo '已有 Git 钩子，请人工合并，未修改配置。' >&2
    exit 1
fi
if [ "$(git config --bool extensions.worktreeConfig || true)" != true ]; then
    if git config --local --get core.worktree >/dev/null || [ "$(git config --local --bool core.bare || true)" = true ]; then
        echo '检测到自定义工作树设置，请先核对 Git 配置。' >&2
        exit 1
    fi
    git config --local extensions.worktreeConfig true
fi
git config --worktree core.hooksPath "$path"
git config --show-origin --get core.hooksPath
