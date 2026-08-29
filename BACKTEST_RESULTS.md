# Backtest 长窗口验证结果

日期：2026-08-29（Asia/Shanghai）
仓库：funding-rate-scanner（开发副本 `/Users/lizhiyuan/Documents/ChatGPT/funding-rate-scanner`）

## 运行命令

```bash
# 采集 ~6 个月（180 天）5m K 线（10 个 watchlist 符号）
python3 -m daytrade.cli collect --hours 4320

# 长窗口回测（全部已采集 K 线）
python3 -m daytrade.cli backtest

# 短窗口回测（最近 1 天，对应默认 collect --hours 24 的窗口）
python3 -m daytrade.cli backtest --days 1
```

`daytrade/klines.py` 的 `fetch` 增加了分页与 3 次重试（指数退避），使 `collect`
能跨多页拉取远超单次 1000 根上限的历史 K 线；`daytrade/cli.py` 的 `backtest`
增加了 `--days` 过滤与聚合统计输出。

## 数据窗口

### K 线（daytrade_state.db，Binance fapi 实拉）

| 指标 | 值 |
| --- | --- |
| 起始 | 2026-03-01 17:10 UTC |
| 结束 | 2026-08-28 17:10 UTC |
| 时长 | ~180 天（约 6 个月） |
| 符号数 | 10（BTC/ETH/BNB/SOL/XRP/DOGE/ADA/AVAX/LINK/SUI） |
| 单符号 K 线数 | 51,840（5m） |
| 总 K 线数 | **518,400** |

Binance 数据拉取不受限：fapi `/klines` 可回溯到 2019 年，本窗口 6 个月完整取回，
无缺口、无重复（按 ts 单调递增、去重校验通过）。

### 扫描 regime 数据（funding_history.db，本地快照）

| 指标 | 值 |
| --- | --- |
| 起始 | 2026-08-11 16:51 UTC |
| 结束 | 2026-08-28 17:10 UTC |
| 扫描次数 | 939 |

**重要限制**：`backtest.simulate` 的 regime（market_state A/B/C/D/N）来自本地
`funding_history.db` 快照，仅覆盖最近 17 天（2026-08-11 起）。2026-08-11 之前的
K 线在回测中 regime 退化为默认 `N`（`policy_for("N")` 允许多空双向 ORB 突破）。
因此 6 个月窗口的后 17 天使用真实 regime，前 ~5.5 个月使用默认 `N` regime。

## 长窗口结果（2026-03-01 → 2026-08-28）

```
BTCUSDT: 342 trades, win 62%, net 102264.1691, PF 2.99, DD 3325.5280
ETHUSDT: 332 trades, win 68%, net 5595.2773, PF 4.94, DD 123.1044
BNBUSDT: 335 trades, win 66%, net 764.3112, PF 2.98, DD 33.0426
SOLUSDT: 343 trades, win 67%, net 193.6391, PF 3.61, DD 5.8359
XRPUSDT: 363 trades, win 66%, net 3.2733, PF 4.20, DD 0.0947
DOGEUSDT: 327 trades, win 73%, net 0.2903, PF 6.88, DD 0.0051
ADAUSDT: 345 trades, win 71%, net 0.8464, PF 5.64, DD 0.0169
AVAXUSDT: 366 trades, win 72%, net 24.7664, PF 4.13, DD 0.7059
LINKUSDT: 337 trades, win 67%, net 24.6757, PF 3.95, DD 0.9540
SUIUSDT: 351 trades, win 69%, net 3.2024, PF 4.52, DD 0.1415

window: 2026-03-01T17:10:00+00:00 -> 2026-08-28T17:10:00+00:00 | bars=518400 | symbols=10
AGGREGATE: 3441 trades, win 68%, net 108874.4513, PF 3.05, DD 3179.8834
```

聚合统计（10 符号合并，按 exit_ts 时序累计净值）：

| 指标 | 值 |
| --- | --- |
| 窗口 | 2026-03-01 → 2026-08-28（约 6 个月） |
| K 线总数 | 518,400 |
| 交易数 | 3,441 |
| 胜率 | 68% |
| Profit Factor | 3.05 |
| 最大回撤 | 3,179.88（原始单位，见下方说明） |

## 短窗口对比（最近 1 天，对应默认 collect --hours 24）

```
window: 2026-08-27T17:25:00+00:00 -> 2026-08-28T17:10:00+00:00 | bars=2859 | symbols=10
AGGREGATE: 17 trades, win 82%, net 210.2633, PF 9.40, DD 24.9840
```

| 指标 | 长窗口（6 个月） | 短窗口（1 天） |
| --- | --- | --- |
| 交易数 | 3,441 | 17 |
| 胜率 | 68% | 82% |
| Profit Factor | 3.05 | 9.40 |
| 最大回撤 | 3,179.88 | 24.98 |

短窗口仅 17 笔交易、胜率/PF 被小样本放大（多个符号 PF=inf），不具备统计意义；
长窗口 3,441 笔交易给出更稳健的胜率（68%）与 PF（3.05）。

## 结果解读限制（不造假说明）

1. **net_pnl / max_drawdown 为原始价格差单位**：`backtest.simulate` 对每笔交易使用
   固定 `qty=1.0`（即 1 个币），未做名义本金归一化。因此绝对值被 BTC/ETH 等高单价
   符号主导（BTC 单符号 net≈102,264），**不可读作真实账户美元盈亏**。跨符号可比、
   有统计意义的指标是交易数、胜率、Profit Factor。
2. **regime 仅覆盖最后 17 天**：前 ~5.5 个月 regime 退化为默认 `N`，方向过滤与真实
   上线策略（含 A/B/C/D 政策）不完全一致。
3. 以上为脚本现状的如实输出；未对盈亏口径做任何美化或重构（重构超出本 P0 范围）。
