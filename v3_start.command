#!/bin/bash
cd "$(dirname "$0")"

echo "========================================="
echo "  Funding Rate Scanner v3"
echo "  FastAPI + WebSocket 实时架构"
echo "========================================="
echo ""

# Kill any existing servers on 8080/8081
lsof -ti :8080 -sTCP:LISTEN 2>/dev/null | xargs kill -9 2>/dev/null
lsof -ti :8081 -sTCP:LISTEN 2>/dev/null | xargs kill -9 2>/dev/null
sleep 1

# Install deps if needed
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
