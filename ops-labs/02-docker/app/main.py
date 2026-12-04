#!/usr/bin/env python3
"""
演示用 API 服务 —— 只用标准库，零依赖，镜像可以做到很小。

接口设计刻意包含了"故障开关"，供后面的 K8s 实验使用：
  GET  /healthz          存活探针
  GET  /readyz           就绪探针（可用 ?fail=1 模拟未就绪）
  GET  /api/items        读数据
  POST /api/items        写数据
  GET  /metrics          Prometheus 指标（手写，不依赖三方库）
  GET  /slow?ms=3000     模拟慢请求（做超时实验）
  GET  /burn?mb=200      分配内存（做 OOM 实验）
  GET  /crash            自杀（做重启实验）
  GET  /env              打印环境变量（做配置注入实验）
"""
import json
import os
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VERSION = os.getenv("APP_VERSION", "1.0.0")
START_TS = time.time()

# ---- 极简"数据库"：内存里的列表 ----
_items = [{"id": i, "name": f"item-{i}", "qty": random.randint(1, 100)} for i in range(1, 6)]
_lock = threading.Lock()

# ---- 极简指标 ----
_metrics = {
    "http_requests_total": 0,
    "http_errors_total": 0,
    "items_created_total": 0,
}
_mem_ballast = []


class Handler(BaseHTTPRequestHandler):
    server_version = "demo-api/" + VERSION

    # ---------- 工具 ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-App-Version", VERSION)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def log_message(self, fmt, *args):
        # 输出结构化日志，方便 Loki 采集
        sys.stdout.write(json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "level": "info",
            "msg": fmt % args,
            "pod": os.getenv("HOSTNAME", "local"),
        }, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    # ---------- 路由 ----------
    def do_GET(self):
        _metrics["http_requests_total"] += 1
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)

        if p == "/":
            self._send(200, f"""<!doctype html><meta charset=utf-8>
<title>Demo API</title>
<style>body{{font-family:system-ui;max-width:640px;margin:60px auto;line-height:1.8}}
code{{background:#f4f4f4;padding:2px 6px;border-radius:4px}}</style>
<h1>Demo API 运行中</h1>
<p>版本 <b>{VERSION}</b> ｜ 主机 <code>{os.getenv('HOSTNAME','local')}</code>
｜ 已运行 {int(time.time()-START_TS)} 秒</p>
<ul>
<li><code>/healthz</code> 存活探针</li>
<li><code>/readyz</code> 就绪探针</li>
<li><code>/api/items</code> 数据接口</li>
<li><code>/metrics</code> Prometheus 指标</li>
</ul>""", "text/html; charset=utf-8")

        elif p == "/healthz":
            self._send(200, "ok", "text/plain")

        elif p == "/readyz":
            if q.get("fail", ["0"])[0] == "1":
                _metrics["http_errors_total"] += 1
                self._send(503, "not ready", "text/plain")
            else:
                self._send(200, "ready", "text/plain")

        elif p == "/api/items":
            with _lock:
                self._json(200, {"count": len(_items), "items": _items})

        elif p == "/metrics":
            up = int(time.time() - START_TS)
            body = f"""# HELP app_info 应用信息
# TYPE app_info gauge
app_info{{version="{VERSION}"}} 1
# HELP app_uptime_seconds 运行时长
# TYPE app_uptime_seconds gauge
app_uptime_seconds {up}
# HELP http_requests_total 请求总数
# TYPE http_requests_total counter
http_requests_total {_metrics['http_requests_total']}
# HELP http_errors_total 错误总数
# TYPE http_errors_total counter
http_errors_total {_metrics['http_errors_total']}
# HELP items_total 数据条数
# TYPE items_total gauge
items_total {len(_items)}
# HELP items_created_total 新建条数
# TYPE items_created_total counter
items_created_total {_metrics['items_created_total']}
"""
            self._send(200, body, "text/plain; version=0.0.4")

        elif p == "/slow":
            ms = int(q.get("ms", ["1000"])[0])
            time.sleep(ms / 1000.0)
            self._json(200, {"slept_ms": ms})

        elif p == "/burn":
            mb = int(q.get("mb", ["100"])[0])
            # 故意占用内存，用来触发 OOMKilled
            _mem_ballast.append(bytearray(mb * 1024 * 1024))
            self._json(200, {"allocated_mb": mb, "blocks": len(_mem_ballast)})

        elif p == "/crash":
            self._json(200, {"msg": "bye"})
            os._exit(1)

        elif p == "/env":
            safe = {k: v for k, v in os.environ.items()
                    if not any(s in k.upper() for s in ("PASS", "SECRET", "TOKEN", "KEY"))}
            self._json(200, safe)

        else:
            _metrics["http_errors_total"] += 1
            self._json(404, {"error": "not found", "path": p})

    def do_POST(self):
        _metrics["http_requests_total"] += 1
        u = urlparse(self.path)
        if u.path != "/api/items":
            self._json(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n) or b"{}")
            item = {
                "id": max((i["id"] for i in _items), default=0) + 1,
                "name": str(payload.get("name", "unnamed"))[:64],
                "qty": int(payload.get("qty", 1)),
            }
            with _lock:
                _items.append(item)
                _metrics["items_created_total"] += 1
            self._json(201, item)
        except Exception as e:
            _metrics["http_errors_total"] += 1
            self._json(400, {"error": str(e)})


def main():
    port = int(os.getenv("PORT", "8000"))
    print(json.dumps({"level": "info", "msg": f"listening on 0.0.0.0:{port}",
                      "version": VERSION}), flush=True)
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print(json.dumps({"level": "info", "msg": "shutting down"}), flush=True)
        srv.shutdown()


if __name__ == "__main__":
    main()
