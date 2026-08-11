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
| **历史追踪** | SQLite 存储每次扫描，可回查费率演化、极端事件 |
| **Telegram 告警** | 极端费率/OI/MC 自动推送 Telegram |
| **异步扫描** | aiohttp 并发请求，比同步版快 3-5 倍 |
| **OI Delta** | 对比上次扫描的 OI 变化，辅助判断资金流向 |
| **结算倒计时权重** | 距结算越近评分加权越高 |
| **Docker 部署** | 一键 `docker compose up -d` |

```
funding_scanner.py   # CLI 扫描器（python funding_scanner.py --top 20）
scan_worker.py       # 数据采集 worker（同步），输出 JSON
async_worker.py      # 异步数据采集 worker（aiohttp），3-5x 速度
scoring.py           # 共享评分模块（结算时间权重 + OI delta）
history.py           # SQLite 历史追踪（rate 演化、极端事件查询）
alerts.py            # Telegram 告警推送
server.py            # Web 仪表盘服务器
templates/
  dashboard.html     # 前端仪表盘
scan.sh              # 手动刷新数据（自动选 async/sync worker）
start.sh             # 启动服务器（挂了自动重启）
Dockerfile           # Docker 镜像
docker-compose.yml   # 一键部署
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

### Docker 部署

```bash
# 1. 配置 .env（可选：Telegram 告警、交易机器人）
cp .env.example .env
# 编辑 .env 填入你的配置

# 2. 启动
docker compose up -d

# 3. 浏览器打开 http://localhost:8080
```

### Telegram 告警

```bash
# 1. 在 .env 中配置 bot token 和 chat_id
# 2. 查看设置指引
python3 alerts.py --setup

# 3. 测试告警
python3 alerts.py --test
```

### 历史数据查询

```bash
# 保存最新扫描结果到数据库
python3 history.py save

# 查看某币种费率历史
python3 history.py symbol BTCUSDT

# 查看极端事件
python3 history.py extreme

# 数据库统计
python3 history.py stats

# 清理 30 天前的数据
python3 history.py cleanup
```

## 依赖

```bash
pip install requests rich

# 可选：异步加速（推荐）
pip install aiohttp
```

## 数据源

| 数据 | 来源 |
|------|------|
| 资金费率 / OI / Mark Price | Binance Futures API（免费，无需 API Key） |
| 24h 成交量 / 涨跌幅 | Binance Futures API |
| 多空账户比 | Binance Futures `globalLongShortAccountRatio` |
| 市值 | CoinGecko → CoinPaprika 自动降级 |

## 评分公式（v2）

```
funding_score = min(|rate| × 120, 1.0)         # 45%
oi_score      = min(OI/MC / 3, 1.0)            # 20%
vol_score     = min(volume / max_vol × 8, 0.5)  # 10%
ls_score      = min(|L/S - 1| × 0.15, 0.3)     # 10%
time_score    = 1 - countdown / 28800           # 10% (距结算越近越高)
delta_score   = min(|OI_delta| × 2, 0.2)       # 5%  (OI变化方向/幅度)

score = Σ(各维度 × 权重) × 100
```

## License

MIT
