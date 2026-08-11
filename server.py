#!/usr/bin/env python3
"""Static server with background scan worker."""
import json, csv, io, os, subprocess, sys, threading, time
from http.server import HTTPServer, BaseHTTPRequestHandler

WORKDIR = os.path.dirname(os.path.abspath(__file__))

def load_data():
    try:
        with open(os.path.join(WORKDIR, "scan_result.json")) as f:
            return json.load(f)
    except:
        return []

_scan_lock = threading.Lock()
_last_scan_time = 0

def run_scan_background():
    """Run scan worker in background, update scan_result.json.
    Tries async_worker first (faster), falls back to sync worker."""
    global _last_scan_time
    with _scan_lock:
        now = time.time()
        if now - _last_scan_time < 30:
            return  # debounce: max one scan per 30s
        _last_scan_time = now

    out_file = os.path.join(WORKDIR, "scan_result.json")
    workers = [
        (os.path.join(WORKDIR, "async_worker.py"), "async"),
        (os.path.join(WORKDIR, "scan_worker.py"), "sync"),
    ]

    for worker_path, label in workers:
        if not os.path.exists(worker_path):
            continue
        try:
            result = subprocess.run(
                [sys.executable, worker_path],
                capture_output=True, text=True, timeout=120,
                cwd=WORKDIR
            )
            if result.returncode == 0 and result.stdout.strip():
                with open(out_file, "w") as f:
                    f.write(result.stdout.strip())
                return
            elif result.stderr:
                print(f"[server] {label} worker stderr: {result.stderr[:200]}", file=sys.stderr)
        except Exception as e:
            print(f"[server] {label} worker failed: {e}", file=sys.stderr)

    print("[server] all workers failed", file=sys.stderr)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, d, code=200):
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(b)))
        self.send_header("Access-Control-Allow-Origin","*")
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        try:
            if self.path == "/":
                b = open(os.path.join(WORKDIR,"templates","dashboard.html"),"rb").read()
                self.send_response(200)
                self.send_header("Content-Type","text/html; charset=utf-8")
                self.send_header("Cache-Control","no-cache")
                self.send_header("Content-Length",str(len(b)))
                self.end_headers(); self.wfile.write(b)
            elif self.path == "/test":
                b = open(os.path.join(WORKDIR,"test.html"),"rb").read()
                self.send_response(200)
                self.send_header("Content-Type","text/html; charset=utf-8")
                self.send_header("Content-Length",str(len(b)))
                self.end_headers(); self.wfile.write(b)
            elif self.path == "/api/latest":
                data = load_data()
                self._json({"data":data,"count":len(data),"scan_time":""})
            elif self.path == "/api/scan" and self.command == "POST":
                t = threading.Thread(target=run_scan_background, daemon=True)
                t.start()
                self._json({"status": "scanning"})
            elif self.path == "/api/scan" and self.command == "GET":
                self._json({"status": "use POST to trigger scan"})
            elif self.path == "/health":
                last = 0
                p = os.path.join(WORKDIR, "scan_result.json")
                if os.path.exists(p):
                    last = os.path.getmtime(p)
                self._json({"status": "ok", "last_scan": last})
            elif self.path == "/api/export/csv":
                data = load_data()
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["Symbol","Price","MC","OI","OI/MC%","Funding%","APR%","Countdown","L/S","24h%","Src"])
                for c in data:
                    w.writerow([c.get("symbol"),c.get("mark_price"),c.get("market_cap"),c.get("open_interest_usd"),
                               c.get("oi_mc_pct"),c.get("funding_rate_pct"),c.get("apr"),c.get("countdown"),
                               c.get("ls_ratio"),c.get("price_change_pct"),c.get("mc_source")])
                b = buf.getvalue().encode()
                self.send_response(200)
                self.send_header("Content-Type","text/csv")
                self.send_header("Content-Disposition","attachment;filename=funding_scan.csv")
                self.send_header("Content-Length",str(len(b)))
                self.end_headers(); self.wfile.write(b)
            else:
                self.send_response(404); self.end_headers()
        except Exception as e:
            self.send_response(500); self.end_headers()

print("Server: http://localhost:8080")
HTTPServer(("0.0.0.0",8080), H).serve_forever()
