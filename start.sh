#!/bin/bash
cd "$(dirname "$0")"
while true; do
    echo "[$(date '+%H:%M:%S')] Starting server..."
    python3 server.py 2>&1
    echo "[$(date '+%H:%M:%S')] Server stopped, restarting in 2s..."
    sleep 2
done
