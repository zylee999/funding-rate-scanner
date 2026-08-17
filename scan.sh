#!/bin/bash
cd "$(dirname "$0")"
echo "[$(date '+%H:%M:%S')] Running scan..."

# Try async worker first (faster), fall back to sync
if python3 -c "import aiohttp" 2>/dev/null && [ -f async_worker.py ]; then
    python3 async_worker.py > scan_result.json 2>/dev/null
    if [ $? -eq 0 ]; then
        python3 -c "import json; d=json.load(open('scan_result.json')); print(f'Done (async): {len(d)} pairs')"
        exit 0
    fi
    echo "Async worker failed, falling back to sync..."
fi

python3 scan_worker.py > scan_result.json 2>/dev/null
python3 -c "import json; d=json.load(open('scan_result.json')); print(f'Done (sync): {len(d)} pairs')"
