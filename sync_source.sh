#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
git fetch origin main

PROTECTED=(
  "test_autotrade_safety.py"
  "trading_bot/autotrade.py"
  "trading_bot/position_monitor.py"
  "trading_bot/backtest.py"
  "trading_bot/state.json"
  "trading_bot/state.json.lock"
  "trading_bot/monitor_state.json"
)

changed=0
for f in $(git diff --name-only HEAD origin/main); do
  skip=0
  for p in "${PROTECTED[@]}"; do
    if [ "$f" = "$p" ]; then
      echo "SKIP $f (local runtime file)"
      skip=1
      break
    fi
  done
  if [ "$skip" -eq 1 ]; then
    continue
  fi
  if git checkout origin/main -- "$f" 2>/dev/null; then
    echo "SYNC $f"
    changed=1
  else
    echo "SKIP $f (not present in origin/main)"
  fi
done

if [ "$changed" -eq 1 ]; then
  git add -u
  git commit -m "sync source from origin/main" || true
fi

if git diff --quiet HEAD origin/main -- "${PROTECTED[@]}"; then
  echo "PROTECTED_STATUS clean"
else
  echo "PROTECTED_STATUS changed"
fi

git status --short
