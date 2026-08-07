# 🔍 Binance Funding Rate Scanner

全市场币安合约资金费率扫描器，综合评分 + OI/MC + 多空比 + 年化 APR，自带 Web 仪表盘。

## 功能

| 功能 | 说明 |
|------|------|
| **综合评分** | 费率(45%) + OI/MC(25%) + 成交量(15%) + 多空比(15%)，0-100 分 |
| **年化 APR** | funding_rate × 3 次/天 × 365 天，快速判断费率肥不肥 |
| **OI/MC 比** | 合约持仓/现货市值，>100% 有挤压风险 |
| **多空比** | Binance 全市场多空账户比，>2.5 多头拥挤，<0.4 空头拥挤 |
| **距结算倒计时** | 距下次资金费率结算时间，方便决策持仓时长 |
| **CoinGecko/CoinPaprika 降级** | MC 数据源自动降级，一个挂了切另一个 |
| **中英文切换** | Web 界面一键切换 |
| **CSV 导出** | 一键下载扫描结果 |

## 文件说明

```
funding_scanner.py   # CLI 扫描器（python funding_scanner.py --top 20）
scan_worker.py       # 数据采集 worker，输出 JSON
server.py            # Web 仪表盘服务器（零依赖，无框架）
templates/
  dashboard.html     # 前端仪表盘
scan.sh              # 手动刷新数据
start.sh             # 启动服务器（挂了自动重启）
```

## 使用方法

### Web 仪表盘

```bash
# 1. 采集数据
./scan.sh

# 2. 启动服务器
./start.sh

# 3. 浏览器打开 http://localhost:8080
```

### 命令行

```bash
# 默认扫描
python3 funding_scanner.py

# 只看负费率
python3 funding_scanner.py --negative --top 20

# 费率 ≥ 1%
python3 funding_scanner.py --funding-threshold 0.01

# 按 OI/MC 排序
python3 funding_scanner.py --sort oi_mc --top 30

# 导出 CSV
python3 funding_scanner.py --export results.csv
```

## 依赖

```bash
pip install requests rich
```

## 数据源

| 数据 | 来源 |
|------|------|
| 资金费率 / OI / Mark Price | Binance Futures API（免费，无需 API Key） |
| 24h 成交量 / 涨跌幅 | Binance Futures API |
| 多空账户比 | Binance Futures `globalLongShortAccountRatio` |
| 市值 | CoinGecko → CoinPaprika 自动降级 |

## 评分公式

```
funding_score = min(|rate| × 120, 1.0)
oi_score      = min(OI/MC / 3, 1.0)
vol_score     = min(volume / max_volume × 8, 0.5)
ls_score      = min(|L/S - 1| × 0.15, 0.3)

score = (funding_score × 0.45 + oi_score × 0.25 + vol_score × 0.15 + ls_score) × 100
```

## License

MIT
