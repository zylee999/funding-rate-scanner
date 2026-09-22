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
  # ── 2026-09-22 安全加固：以下三个文件带本机安全修复，而 origin/main 上仍是
  # 旧版本（server.py 绑 0.0.0.0 + 无鉴权端点 + ACAO:*；server_fastapi.py 默认
  # 绑 0.0.0.0；backup.sh 把含 .env 真实密钥的目录复制到桌面）。若不保护，
  # 本脚本会在下一轮把它们 `git checkout origin/main --` 覆盖回去，修复随之失效。
  # 待这些修复合并进 origin/main 后，这三项即可移除。
  "server.py"
  "server_fastapi.py"
  "backup.sh"
  # ── 2026-09-20 补充的预防性保护（★ 更正：当日并无"缺口"）───────────────
  # 这两项**今天都不会被覆盖**：`origin/main` 里根本没有这两个路径，
  # 下面的 `git checkout origin/main -- "$f"` 会失败并落到
  # `SKIP ... (not present in origin/main)`，工作区不受影响（已用临时仓库实测）。
  # 列出来是为了**前瞻**：源仓库一旦收录该路径，checkout 就会成功并覆盖本地
  # 未提交改动（reconcile.py 的 7 行同日基准修复 / 本脚本的白名单本身），
  # 随后的 `git add -u && git commit` 还会把回退永久写进 HEAD。
  # 判断某路径会不会被覆盖，唯一可靠的方法是 `git cat-file -e origin/main:<path>`；
  # `git diff --name-only` 只说明两棵树该路径内容不同，区分不出方向。
  "trading_bot/reconcile.py"
  # 自保护：脚本读的是**启动时读进内存的** PROTECTED，本项必须在本次运行就命中，
  # 否则脚本会在运行中把自己换成 origin/main 或 HEAD 版本，白名单改动随之失效。
  "sync_source.sh"
)

PRE_FILE=$(mktemp)
for p in "${PROTECTED[@]}"; do
  echo "$p $(git hash-object "$p" 2>/dev/null || echo missing)" >> "$PRE_FILE"
done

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

# ⚠️ 已知设计缺陷（2026-09-20 记录，暂未修改）：
#  1) 只存了哈希没存内容，RESTORE 走 `git checkout HEAD --`，恢复的是 **HEAD 版本**
#     而非运行前的工作区版本 ⇒ 对带未提交修改的文件反而会把修复丢掉，日志却显示成功。
#  2) state.json 等运行时状态**未被 git 跟踪**，`git checkout HEAD -- <未跟踪路径>`
#     会失败；该命令不在 if 里，配合顶部 set -euo pipefail 会**中断整个脚本**。
#  加固方向：改用 `cp -p` 从临时副本恢复真实内容，而不是走 HEAD。
for p in "${PROTECTED[@]}"; do
  pre=$(awk -v p="$p" '$1==p {print $2}' "$PRE_FILE")
  cur=$(git hash-object "$p" 2>/dev/null || echo missing)
  if [ "$pre" != "$cur" ]; then
    echo "RESTORE $p"
    git checkout HEAD -- "$p"
  fi
done
rm -f "$PRE_FILE"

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
