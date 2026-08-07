#!/bin/bash
cd "$(dirname "$0")"
echo "[$(date '+%H:%M:%S')] Running scan..."
python3 scan_worker.py > scan_result.json 2>/dev/null
python3 -c "import json; print(f'Done: {len(json.load(open(\"scan_result.json\")))} pairs')"
