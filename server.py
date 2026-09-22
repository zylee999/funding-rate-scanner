#!/usr/bin/env python3
"""Static server with background scan worker."""
import ipaddress, json, csv, io, os, subprocess, sys, threading, time
from http.server import HTTPServer, BaseHTTPRequestHandler

WORKDIR = os.path.dirname(os.path.abspath(__file__))

# ── 网络暴露面（2026-09-22 安全加固）──────────────────────────────
# 本服务无任何鉴权，因此默认只监听回环地址：同局域网（访客 WiFi、被入侵的
# IoT 设备）不再能读取扫描数据或触发 /api/scan。历史上默认 0.0.0.0 属长期
# 未授权暴露。确需从其它设备访问时，显式传 `--host 0.0.0.0`（并自行承担风险，
# 建议改用 SSH 隧道）。
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080


def _allowed_origins(port):
    """同源白名单：看板由本服务自身在 / 提供，走相对路径请求，因此无需 CORS。
    这里只用于 /api/scan 的跨站来源校验。"""
    return {
        "http://localhost:%d" % port,
        "http://127.0.0.1:%d" % port,
        "http://[::1]:%d" % port,
    }


ALLOWED_ORIGINS = _allowed_origins(DEFAULT_PORT)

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
        # 不再下发 Access-Control-Allow-Origin。看板由本服务在 / 同源提供，
        # 无需 CORS；通配符会让任意第三方页面读取本服务响应。
        self.end_headers(); self.wfile.write(b)

    def _is_loopback(self):
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _origin_ok(self):
        """动作型端点的来源校验。无 Origin/Referer（curl 等非浏览器客户端）
        视为可信；浏览器请求必须命中本机同源白名单。

        必要性：CORS 只阻止**读取**响应，不阻止跨站请求**发出**。因此即便本
        服务不下发 ACAO 头，恶意页面仍可向 http://localhost:8080/api/scan 发出
        POST 并真实触发扫描，故必须在服务端自行校验来源。
        """
        o = self.headers.get("Origin") or self.headers.get("Referer")
        if not o:
            return True
        o = o.rstrip("/")
        return any(o == a or o.startswith(a + "/") for a in ALLOWED_ORIGINS)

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
            elif self.path == "/api/scan":
                # POST 由 do_POST 处理。BaseHTTPRequestHandler 按请求方法分发到
                # do_<METHOD>，所以把 POST 分支写在 do_GET 里是死代码——原实现
                # 因此对 POST 一律返回 501 Unsupported method（2026-09-22 实测）。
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

    def do_POST(self):
        """动作型端点。必须定义成 do_POST 才会被调用（见 do_GET 中的说明）。"""
        try:
            if self.path == "/api/scan":
                # 只接受本机来源，且拒绝跨站 Origin/Referer。
                if not self._is_loopback():
                    self._json({"error": "forbidden: non-loopback client"}, 403)
                elif not self._origin_ok():
                    self._json({"error": "forbidden: cross-site origin"}, 403)
                else:
                    t = threading.Thread(target=run_scan_background, daemon=True)
                    t.start()
                    self._json({"status": "scanning"})
            else:
                self.send_response(404); self.end_headers()
        except Exception as e:
            self.send_response(500); self.end_headers()

def main():
    global ALLOWED_ORIGINS
    host, port = DEFAULT_HOST, DEFAULT_PORT
    argv = sys.argv[1:]
    if "--host" in argv:
        host = argv[argv.index("--host") + 1]
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    ALLOWED_ORIGINS = _allowed_origins(port)
    print("Server: http://%s:%d" % (host, port))
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: bound to %s — this service has NO authentication." % host,
              file=sys.stderr)
        print("WARNING: Docker 部署需显式传 --host 0.0.0.0，并把端口映射写成 "
              "127.0.0.1:8080:8080（不要用 8080:8080，那会发布到 0.0.0.0）。",
              file=sys.stderr)
    HTTPServer((host, port), H).serve_forever()


if __name__ == "__main__":
    main()
