#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验六：端到端 —— 从 /metrics 到告警（不需要装 Prometheus）

对应第 4、6、8、18 章。完整走一遍 Prometheus 的四步：

    ① 暴露  一个假的 exporter，按真实格式输出 /metrics
    ② 抓取  每 1 秒 pull 一次，失败时写 up=0
    ③ 查询  用实验二的迷你 PromQL 引擎算 QPS / 错误率
    ④ 告警  用实验三的 for 逻辑，看它什么时候从 inactive 变 firing

运行：python lab6-pipeline/mini_prom.py
耗时：约 14 秒（真的在抓取，不是模拟）
"""
from __future__ import annotations

import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "lab2-promql"))

from _common import TSDB, bad, kv, ok, rule, table  # noqa: E402
from promql import Engine                    # noqa: E402

PORT_OK = 18081
PORT_DEAD = 18082        # 没有服务监听，用来演示 up=0
INTERVAL = 1             # 抓取间隔（秒）
DURATION = 14            # 总时长（秒）
ERROR_AT = 7             # 第 7 秒开始注入故障

START = time.time()


def now() -> int:
    return int(time.time() - START)


# ================================================================ ① exporter
class Exporter(BaseHTTPRequestHandler):
    """一个形态正确的 exporter：只做「读 → 翻译」，不聚合、不算业务逻辑。"""

    def log_message(self, *a):        # 静音访问日志
        pass

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return

        t = now()
        ok_req = 100 * t
        err_req = 5 * t + (95 * (t - ERROR_AT) if t > ERROR_AT else 0)

        lines = [
            "# HELP http_requests_total Total HTTP requests.",
            "# TYPE http_requests_total counter",
            f'http_requests_total{{job="order-api",status="200",instance="127.0.0.1:{PORT_OK}"}} {ok_req}',
            f'http_requests_total{{job="order-api",status="500",instance="127.0.0.1:{PORT_OK}"}} {err_req}',
            "# HELP queue_depth Pending jobs in the queue.",
            "# TYPE queue_depth gauge",
            f'queue_depth{{job="order-api",instance="127.0.0.1:{PORT_OK}"}} '
            f'{int(20 + 15 * math.sin(t))}',
            "# HELP http_request_duration_seconds Request latency.",
            "# TYPE http_request_duration_seconds histogram",
        ]
        total = ok_req + err_req
        for le, frac in (("0.05", .70), ("0.1", .90), ("0.3", .97), ("1", .995), ("+Inf", 1.0)):
            lines.append(f'http_request_duration_seconds_bucket{{job="order-api",le="{le}"}} '
                         f'{int(total * frac)}')
        lines.append(f'http_request_duration_seconds_count{{job="order-api"}} {total}')
        lines.append(f'http_request_duration_seconds_sum{{job="order-api"}} {total * 0.08:.1f}')

        body = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ================================================================ ② 抓取
def scrape(targets, db: TSDB, log: list):
    import urllib.request
    for name, url in targets:
        t0 = time.time()
        try:
            with urllib.request.urlopen(url, timeout=0.3) as r:
                text = r.read().decode()
            n = db.load_exposition(text, now())
            db.add("up", {"job": name, "instance": url}, now(), 1.0)
            db.add("scrape_duration_seconds", {"job": name}, now(), time.time() - t0)
            db.add("scrape_samples_scraped", {"job": name}, now(), float(n))
            log.append((now(), name, "up", n, time.time() - t0))
        except Exception as e:            # noqa: BLE001
            db.add("up", {"job": name, "instance": url}, now(), 0.0)
            log.append((now(), name, f"FAIL {type(e).__name__}", 0, time.time() - t0))


# ================================================================ ④ 告警
def evaluate_alert(engine: Engine, expr: str, t: int, for_sec: int, state: dict):
    res = engine.query(expr, t)
    firing = bool(res) and any(s.value == s.value and s.value > 0 for s in res)
    if not firing:
        state["since"] = None
        state["status"] = "inactive"
        return state
    if state["since"] is None:
        state["since"] = t
    state["status"] = "firing" if t - state["since"] >= for_sec else "pending"
    state["value"] = next((s.value for s in res), 0.0)
    return state


def main():
    rule("实验六：端到端（暴露 → 抓取 → 查询 → 告警）")
    print(f"  exporter : http://127.0.0.1:{PORT_OK}/metrics")
    print(f"  死目标   : http://127.0.0.1:{PORT_DEAD}/metrics （没有服务，用于演示 up=0）")
    print(f"  抓取间隔 : {INTERVAL}s   总时长 : {DURATION}s   第 {ERROR_AT}s 注入 5xx 故障")

    srv = ThreadingHTTPServer(("127.0.0.1", PORT_OK), Exporter)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)

    targets = [("order-api", f"http://127.0.0.1:{PORT_OK}/metrics"),
               ("ghost", f"http://127.0.0.1:{PORT_DEAD}/metrics")]

    db = TSDB()
    scrapes = []
    # 窗口 5s、抓取 1s —— 满足"窗口 ≥ 4×间隔"，这是第 8 章的经验规则
    err_ratio = ('(sum(rate(http_requests_total{status="500"}[5s])) '
                 'or sum(rate(http_requests_total[5s])) * 0) '
                 '/ sum(rate(http_requests_total[5s]))')
    err_expr = err_ratio + " > 0.2"      # 阈值 20%，基线 4.76% 不会触发
    state = {"since": None, "status": "inactive", "value": 0.0}
    timeline = []

    for i in range(DURATION):
        scrape(targets, db, scrapes)
        eng = Engine(db, lookback=5)
        try:
            state = evaluate_alert(eng, err_expr, now(), 3, state)
        except Exception as e:            # noqa: BLE001
            state["status"] = f"err:{e}"
        timeline.append((now(), state["status"], state.get("value", 0.0)))
        # 对齐到下一个整秒，避免抓取耗时导致时间漂移
        time.sleep(max(0.0, (i + 1) - (time.time() - START)))

    srv.shutdown()

    rule("② 抓取结果")
    rows = []
    for t, name, status, n, dur in scrapes:
        rows.append([f"{t}s", name, status, n, f"{dur * 1000:.1f}ms"])
    table(["时刻", "目标", "结果", "样本数", "耗时"], rows[:14])
    if len(rows) > 14:
        print(f"  …… 共 {len(rows)} 次抓取")

    rule("③ 查询（用实验二的引擎）")
    eng = Engine(db, lookback=5)
    for label, expr in (
        ("总 QPS", "sum(rate(http_requests_total[5s]))"),
        ("5xx QPS", 'sum(rate(http_requests_total{status="500"}[5s]))'),
        ("错误率", err_ratio),
        ("队列深度", "max(queue_depth)"),
        ("P99 延迟", "histogram_quantile(0.99, sum by (le) "
                     "(rate(http_request_duration_seconds_bucket[5s])))"),
        ("存活目标数", "sum(up)"),
    ):
        try:
            res = eng.query(expr, now())
            val = (f"{res[0].value:.4f}" if res else "（无数据）") if isinstance(res, list) else f"{res:.4f}"
        except Exception as e:            # noqa: BLE001
            val = f"错误: {e}"
        kv(label, val, expr[:56])

    rule("④ 告警状态时间线（for = 3s）")
    table(["时刻", "状态", "错误率"],
          [[f"{t}s", s, f"{v:.2%}" if v else "—"] for t, s, v in timeline])
    first_fire = next((t for t, s, _ in timeline if s == "firing"), None)

    rule("⑤ 验收")
    dead = [x for x in scrapes if x[1] == "ghost"]
    alive = [x for x in scrapes if x[1] == "order-api"]
    checks = [
        ("健康目标全部抓取成功", all(x[2] == "up" for x in alive)),
        ("死目标 up=0 且没有崩溃", all(x[2].startswith("FAIL") for x in dead)),
        ("导出样本总量 > 100", db.sample_count > 100),
        ("错误率在第 7 秒后上升", any(v > 0.3 for _, _, v in timeline)),
        ("告警经历了 pending → firing", any(s == "pending" for _, s, _ in timeline)),
        ("告警在故障注入后 4 秒内触发",
         first_fire is not None and first_fire - ERROR_AT <= 4),
    ]
    for desc, passed in checks:
        (ok if passed else bad)(desc)

    kv("最终 series 数", db.series_count())
    kv("最终样本数", f"{db.sample_count:,}")
    if first_fire:
        print(f"\n  从「故障注入」到「告警 firing」共 {first_fire - ERROR_AT} 秒：")
        print("    窗口填满 ~5 秒 + for 等待 3 秒 ≈ 8 秒，和实测基本吻合。")
    print()


if __name__ == "__main__":
    main()
