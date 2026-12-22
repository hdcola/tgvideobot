#!/usr/bin/env bash
set -euo pipefail
ROOT="$(git worktree list --porcelain | awk '/^worktree /{print $2; exit}')"
if [ "$ROOT" != "$PWD" ]; then
  [ -f "$ROOT/.env" ] && ln -sfn "$ROOT/.env" .env
  [ -d "$ROOT/.venv" ] && ln -sfn "$ROOT/.venv" .venv
fi
