#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验七：access.log 的归因分析

生成一份带完整字段的日志（模拟真实流量：一个慢实例、少量慢客户端、少量重试），
然后回答四个问题：

  1. 慢在 Nginx↔客户端，还是 Nginx↔上游？
  2. 哪个上游实例最慢？
  3. 有多少请求发生了重试？重试放大了多少耗时？
  4. P99 是被谁拉高的？

日志字段：
  rt=request_time  uct=upstream_connect_time  uht=upstream_header_time
  urt=upstream_response_time  ua=upstream_addr  us=upstream_status  cs=cache_status
"""
from __future__ import annotations

import os
import random
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402

random.seed(20261203)

UPSTREAMS = ["10.0.0.1:8080", "10.0.0.2:8080", "10.0.0.3:8080"]
SLOW_ONE = "10.0.0.2:8080"      # 故意让这一台慢 3 倍
PATHS = ["/api/users", "/api/orders", "/api/search", "/api/detail",
         "/static/app.js", "/api/report"]

HEAD = re.compile(r'"(?P<method>\S+) (?P<path>\S+) [^"]*" (?P<status>\d{3})')
FIELD = re.compile(r'(\w+)=(.*?)(?=\s+\w+=|$)')


def gen(n=5000):
    lines = []
    for i in range(n):
        path = random.choice(PATHS)
        up = random.choice(UPSTREAMS)
        base = random.lognormvariate(-2.3, 0.6)          # 中位数约 100ms
        if up == SLOW_ONE:
            base *= 3.0

        retried = random.random() < 0.04
        if retried:
            up2 = random.choice([u for u in UPSTREAMS if u != up])
            urt = f"{base:.3f}, {base * 0.4:.3f}"
            ua = f"{up}, {up2}"
            us = "504, 200"
            status, rt = 200, base * 1.4
        else:
            urt = f"{base:.3f}"
            ua = up
            us = "200"
            status = 200 if random.random() > 0.03 else random.choice([500, 502])
            rt = base

        # 5% 慢客户端：上游很快，但 Nginx 写给客户端花了很久
        if random.random() < 0.05:
            rt = base + random.uniform(0.5, 3.0)
            status = 200 if random.random() > 0.3 else 499

        cs = "HIT" if path.startswith("/static") else "-"
        lines.append(
            f'10.0.{i % 250}.{(i * 7) % 250} - - [03/Dec/2026:14:{i // 60 % 60:02d}:{i % 60:02d} +0800] '
            f'"GET {path} HTTP/1.1" {status} {random.randint(200, 9000)} "-" "Mozilla/5.0" '
            f'rt={rt:.3f} uct=0.001 uht={base * 0.9:.3f} urt={urt} ua={ua} us={us} cs={cs}'
        )
    return lines


def parse(lines):
    rows = []
    for ln in lines:
        if " rt=" not in ln:
            continue
        head, tail = ln.split(" rt=", 1)
        m = HEAD.search(head)
        if not m:
            continue
        f = dict(FIELD.findall("rt=" + tail))
        urts = [float(x) for x in f.get("urt", "-").split(",") if x.strip() not in ("-", "")]
        rows.append({
            "status": int(m.group("status")),
            "rt": float(f.get("rt", 0)),
            "uct": float(f.get("uct", 0)),
            "uht": float(f.get("uht", 0)),
            "urt": sum(urts),
            "urt_first": urts[0] if urts else 0.0,
            "n_up": len(urts),
            "ua": f.get("ua", "-").split(",")[0].strip(),
            "cs": f.get("cs", "-"),
        })
    return rows


def pct(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, int(len(s) * p))]


def run() -> bool:
    rule("access.log 归因分析")
    lines = gen()
    rows = parse(lines)
    kv("日志行数", len(lines))
    kv("解析成功", len(rows))
    kv("解析失败", len(lines) - len(rows))

    # ① 状态码
    rule("① 状态码分布")
    dist = {}
    for r in rows:
        dist[r["status"]] = dist.get(r["status"], 0) + 1
    table(["状态码", "次数", "占比"],
          [[k, v, f"{v / len(rows) * 100:.1f}%"] for k, v in sorted(dist.items())],
          aligns=["l", "r", "r"])

    # ② 延迟分位
    rule("② 延迟分位（秒）")
    rts = [r["rt"] for r in rows]
    table(["指标", "rt 总耗时", "urt 上游耗时"],
          [["P50", f"{pct(rts, 0.5):.3f}", f"{pct([r['urt'] for r in rows], 0.5):.3f}"],
           ["P95", f"{pct(rts, 0.95):.3f}", f"{pct([r['urt'] for r in rows], 0.95):.3f}"],
           ["P99", f"{pct(rts, 0.99):.3f}", f"{pct([r['urt'] for r in rows], 0.99):.3f}"],
           ["均值", f"{statistics.mean(rts):.3f}", f"{statistics.mean([r['urt'] for r in rows]):.3f}"]],
          aligns=["l", "r", "r"])

    # ③ 按上游实例
    rule("③ 按上游实例归因")
    by_up = {}
    for r in rows:
        by_up.setdefault(r["ua"], []).append(r["urt_first"])
    stats = [(u, len(v), statistics.mean(v), pct(v, 0.95)) for u, v in by_up.items()]
    stats.sort(key=lambda x: -x[2])
    table(["上游", "请求数", "平均 urt", "P95"],
          [[u, n, f"{m:.3f}", f"{p:.3f}"] for u, n, m, p in stats],
          aligns=["l", "r", "r", "r"])
    slowest = stats[0]
    fastest = stats[-1][2]
    kv("最慢实例", f"{slowest[0]}", f"平均 {slowest[2]:.3f}s，是次慢的 {slowest[2] / stats[1][2]:.1f} 倍")

    # ④ 慢客户端
    rule("④ rt 大但 urt 小：慢在客户端")
    slow_client = [r for r in rows if r["rt"] - r["urt"] > 0.5]
    kv("数量", len(slow_client), f"{len(slow_client) / len(rows) * 100:.1f}%")
    kv("这部分贡献的 P99", f"{pct([r['rt'] for r in slow_client], 0.99):.3f}s")

    # ⑤ 重试
    rule("⑤ 重试")
    retried = [r for r in rows if r["n_up"] > 1]
    kv("重试请求", len(retried), f"{len(retried) / len(rows) * 100:.1f}%")
    if retried:
        extra = [r["urt"] - r["urt_first"] for r in retried]
        kv("重试带来的额外上游耗时", f"{statistics.mean(extra) * 1000:.0f}ms",
           f"最大 {max(extra) * 1000:.0f}ms")

    rule("三个结论")
    print("  · 只看 rt 会把「慢客户端」误判成「上游慢」。必须和 urt 对比：")
    print("    rt - urt 大 → 慢在写回客户端；rt ≈ urt → 慢在上游。")
    print("  · 按 upstream_addr 分组，能一眼看出「是不是某台机器的问题」。")
    print("    平均值掩盖不了这个——一台慢 3 倍，均值立刻显形。")
    print("  · 重试是「看不见的延迟放大器」：日志里 ua 有两个地址，")
    print("    urt 是两段之和，但客户端只感知到总时间。")

    rule("验收")
    checks = [
        ("全部日志行都能解析", len(rows) == len(lines)),
        ("P99 > P95 > P50", pct(rts, 0.99) > pct(rts, 0.95) > pct(rts, 0.5)),
        ("能找到明显偏慢的上游实例", slowest[2] > fastest * 2),
        ("慢客户端占比在 3%–10%", 0.03 <= len(slow_client) / len(rows) <= 0.10),
        ("重试占比在 2%–6%", 0.02 <= len(retried) / len(rows) <= 0.06),
    ]
    allok = True
    for desc, cond in checks:
        if cond:
            ok(desc)
        else:
            bad(desc)
            allok = False
    return allok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
