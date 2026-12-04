#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验八：reload 时旧 worker 的优雅退出

reload 的过程：
  master 收到 HUP → 校验配置 → fork 新 worker → 向旧 worker 发 QUIT
  旧 worker：停止 accept 新连接，处理完「在途请求」后退出

关键问题：在途请求要多久才能处理完？
  · 普通请求：几百毫秒
  · WebSocket / SSE：可能几小时

没有 worker_shutdown_timeout 时，旧 worker 会一直活着——内存不释放，
配置也一直是旧的。设了 timeout，超时的连接会被强制切断。

这个实验量化这个取舍：等多久 vs 切多少。
"""
from __future__ import annotations

import os
import random
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402

random.seed(20261203)

CONNS = 1000            # 每个 worker 的在途连接数
NORMAL_MEAN = 0.30      # 普通请求剩余时间的均值（秒）
WS_RATIO = 0.05         # 长连接占比
WS_MAX = 300.0          # 长连接最长再活 300 秒
TRIALS = 200


def sample_remaining(ws_ratio):
    """生成一批「reload 瞬间的在途连接」的剩余时间。"""
    out = []
    for _ in range(CONNS):
        if random.random() < ws_ratio:
            out.append(("ws", random.uniform(0, WS_MAX)))
        else:
            out.append(("req", random.expovariate(1.0 / NORMAL_MEAN)))
    return out


def drain(conns, timeout=None):
    """返回 (排空耗时, 被强制中断的连接数)。"""
    if timeout is None:
        return max(r for _, r in conns), 0
    killed = sum(1 for _, r in conns if r > timeout)
    return min(max(r for _, r in conns), timeout), killed


def run() -> bool:
    rule("reload 的优雅退出：1000 个在途连接")

    scenarios = [
        ("无长连接，不设 timeout", 0.0, None),
        ("5% 长连接，不设 timeout", WS_RATIO, None),
        ("5% 长连接，timeout=30s", WS_RATIO, 30.0),
        ("5% 长连接，timeout=1s", WS_RATIO, 1.0),
        ("无长连接，timeout=1s", 0.0, 1.0),
    ]

    rows = []
    data = {}
    for label, ws, tmo in scenarios:
        durs, kills = [], []
        for _ in range(TRIALS):
            c = sample_remaining(ws)
            d, k = drain(c, tmo)
            durs.append(d)
            kills.append(k)
        avg_d = statistics.mean(durs)
        avg_k = statistics.mean(kills)
        data[label] = (avg_d, avg_k)
        rows.append([label, f"{avg_d:.1f}s" if avg_d < 60 else f"{avg_d / 60:.1f}min",
                     f"{avg_k:.0f}", f"{avg_k / CONNS * 100:.1f}%"])

    table(["场景", "旧 worker 存活", "被切断", "占比"], rows,
          aligns=["l", "r", "r", "r"])
    print("\n  「旧 worker 存活」= 从 reload 到最后一个在途请求结束的时间")

    rule("新 worker 接管的空窗")
    fork_ms = 20
    kv("fork 新 worker", f"{fork_ms}ms")
    kv("期间的新连接", "进 backlog 排队，不丢失")
    kv("服务中断窗口", "≈ 0", "只要 listen backlog 没满")

    d0 = data["无长连接，不设 timeout"]
    d1 = data["5% 长连接，不设 timeout"]
    d2 = data["5% 长连接，timeout=30s"]
    d3 = data["5% 长连接，timeout=1s"]
    d4 = data["无长连接，timeout=1s"]

    rule("三个结论")
    print("  · 没有长连接时，旧 worker 几百毫秒就退干净了，reload 是无感的。")
    print("  · 有 5% 长连接且不设 timeout，旧 worker 会活几分钟到几小时：")
    print("    内存不释放、配置不更新、ps 里一堆 is shutting down。")
    print("  · 设 timeout 是在「等」和「切」之间做交易。timeout 太短，")
    print(f"    正常请求也会被切断（最后一个场景：{d4[1] / CONNS * 100:.1f}% 被误杀，它们本来只要几百毫秒）。")

    rule("验收")
    checks = [
        ("无长连接时排空 < 5s", d0[0] < 5),
        ("无长连接时零切断", d0[1] == 0),
        ("有长连接且无 timeout 时排空 > 60s", d1[0] > 60),
        ("timeout=30s 把排空压到 30s", abs(d2[0] - 30) < 0.5),
        ("timeout=30s 只切断少数连接", 0 < d2[1] < CONNS * 0.05),
        ("timeout=1s 切断数明显增加", d3[1] > d2[1] * 1.5),
        ("timeout 太短会误杀普通请求", d4[1] > 0),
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
