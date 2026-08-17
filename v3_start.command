#!/bin/bash
# Funding Rate Scanner v3 — 双击启动
# 自动 clone 或更新仓库，安装依赖，启动服务器

REPO_DIR="$HOME/Documents/ChatGPT/funding-rate-scanner"
REPO_URL="https://github.com/zylee999/funding-rate-scanner.git"

echo "========================================="
echo "  Funding Rate Scanner v3"
echo "  FastAPI + WebSocket 实时架构"
echo "========================================="
echo ""

# Clone or update
if [ -d "$REPO_DIR/.git" ]; then
    echo "更新代码..."
    cd "$REPO_DIR"
    git pull origin main 2>/dev/null
else
    echo "克隆仓库..."
    mkdir -p "$(dirname "$REPO_DIR")"
    git clone "$REPO_URL" "$REPO_DIR" 2>/dev/null
    cd "$REPO_DIR"
fi

# Kill existing servers
lsof -ti :8080 -sTCP:LISTEN 2>/dev/null | xargs kill -9 2>/dev/null
sleep 1

# Install deps
echo "检查依赖..."
python3 -c "import fastapi, uvicorn, aiohttp, websockets" 2>/dev/null || {
    echo "安装依赖..."
    pip3 install fastapi uvicorn aiohttp websockets
}

echo ""
echo "启动服务器..."
echo "  仪表盘: http://localhost:8080"
echo "  WebSocket: ws://localhost:8080/ws/live"
echo "  按 Ctrl+C 停止"
echo ""

python3 server_fastapi.py --port 8080
