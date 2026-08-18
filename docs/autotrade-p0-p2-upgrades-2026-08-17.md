# AutoTrade P0/P2 升级记录（2026-08-17/18）

## 当前交易规则（STRICT TWO-WAY）

- A/D 状态做多；C 状态且正费率 `>= 0.3%` 才允许做空；B 状态禁多；蓝筹豁免。
- `MIN_SCORE=45`，`ADX>=20`，ATR(14) 计算 SL/TP 并限幅（SL <= 20%，TP <= 40%）。
- 最大并发 6 仓；总名义 `<= 3x` 余额、同向名义 `<= 2x` 余额。
- 交易所 Algo `STOP_MARKET` / `TRAILING_STOP_MARKET` 为主保护；TP1 +10% 平半仓并移动止损到保本。

## P0 修复

1. 日亏熔断：`daily_start_balance` 和熔断改用账户权益（`totalMarginBalance`），平仓后用 `fetch_my_trades` 尽力取真实已实现盈亏，不再只统计 bot 自己看到的仓位。
2. 开仓小额订单：删除 `amount + 1` 写法，按 LOT_SIZE stepSize 向上取整到 5 美元最小名义，修正后超过目标 2 倍或 50 美元直接拒绝。
3. 平仓残留限价单：先记录 limit 单 id，3 秒未成交先撤单再市价；所有平仓兜底显式 `reduceOnly: True`；平仓后清理残留 STOP/TP/TRAILING algo 单。
4. 双状态文件：`state.json` 加 fcntl 文件锁和原子写入；position_monitor 与 autotrade 共用同一 state.json；monitor 的止损/TP1 盈亏进入 `daily_loss` 与 `compute_live_metrics`。

## P2 升级

- 订单簿：`check_depth()` 从 1000 档降到 100 档，并加 10 秒缓存。
- 重试：`retry_call()` 对 ccxt/requests 网络异常做指数退避重试（3 次），接入 scanner、Algo 单、positions/balance。
- 告警：`send_error_alert()` 复用 `qqmail_sender.py`，仅错误类邮件（日亏熔断、止损单连续失败、autotrade 异常退出、monitor 异常限流 300 秒）。
- 凭证：`API_KEY`/`API_SECRET` 从硬编码挪到 `.env`，`.env` 已加入 `.gitignore`。

## 运维注意

- `.env`、`state.json`、`monitor_state.json`、`funding_history.db`、`alert_state.json` 均为本地/运行时文件，不入库。
- `position_monitor` 重启后生效；autotrade 由每小时调度自动加载新代码。
- 验证：`py_compile` 通过，18 项 mock 单元测试全部通过。

## 2026-08-18 修复：monitor 异常邮件骚扰

- 根因：`position_monitor` 直接调用 `fetch_positions()` / `fetch_ticker()`，网络抖动/超时未走重试，异常后 5 分钟限流发邮件，间歇性网络问题导致每小时都收到告警。
- 修复：
  - monitor 的 `fetch_positions()` / `fetch_ticker()` 改走 `retry_call()` 指数退避重试（3 次）。
  - ccxt 超时从 10s 提到 20s（`'timeout': 20000`）。
  - monitor 错误告警限流从 300s 放宽到 3600s。
  - 邮件内容对 `signature=...` 做脱敏，不再出现一次性 HMAC 签名。
- 验证：`py_compile` 通过，19 项 mock 单元测试全部通过；重启后 20 秒观察无新错误。
