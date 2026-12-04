#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验五：limit_req 漏桶的三种模式

rate 决定长期速率，burst 决定瞬时容忍量，nodelay / delay 决定「突发的那部分」怎么处理。

三种模式：
  · 默认（排队）    突发请求被延迟放行，延迟 = excess / rate
  · nodelay         突发请求立即放行，超过 burst 直接拒绝
  · delay=N         前 N 个立即，后面排队

关键结论：三种模式「接受的数量」完全一样，区别只在延迟。
nodelay 不会让更多请求通过。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402

RATE = 10.0          # r/s
BURST = 5


class Bucket:
    """Nginx 的 limit_req 漏桶：每个 key 一个 excess，随时间按 rate 衰减。"""

    def __init__(self, rate=RATE, burst=BURST, mode="queue", delay_n=0):
        self.rate = rate
        self.burst = burst
        self.mode = mode          # queue | nodelay | delay
        self.delay_n = delay_n
        self.excess = 0.0
        self.last = 0.0           # 秒
        self.first = True         # 新建节点：Nginx 直接放行且 excess=0

    def hit(self, now: float):
        """返回 (是否接受, 延迟秒, 拒绝原因)。"""
        # 新 key 第一次请求：不计算 excess，直接放行（对应源码里的新建节点分支）
        if self.first:
            self.first = False
            self.last = now
            self.excess = 0.0
            return True, 0.0, ""

        elapsed = max(0.0, now - self.last)
        excess = max(0.0, self.excess - self.rate * elapsed) + 1.0

        # 被拒绝时「不更新状态」：last 和 excess 都保持原值，
        # 这样下一次请求会看到更长的 elapsed，才有机会恢复。
        if excess > self.burst + 1e-9:
            return False, 0.0, "超过 burst"

        self.excess = excess
        self.last = now

        # 决定是否延迟
        if self.mode == "nodelay":
            threshold = self.burst
        elif self.mode == "delay":
            threshold = self.delay_n
        else:
            threshold = 0.0

        delay = 0.0
        if self.excess > threshold + 1e-9:
            delay = self.excess / self.rate

        return True, delay, ""


def burst_case(mode, delay_n=0, n=20):
    """20 个请求同时到达。"""
    b = Bucket(mode=mode, delay_n=delay_n)
    out = []
    for _ in range(n):
        okk, d, why = b.hit(0.0)
        out.append((okk, d, why))
    return out


def steady_case(mode, delay_n=0, rps=20.0, seconds=10.0):
    """以 20r/s 持续 10 秒。"""
    b = Bucket(mode=mode, delay_n=delay_n)
    out = []
    t = 0.0
    step = 1.0 / rps
    while t < seconds:
        okk, d, why = b.hit(t)
        out.append((okk, d, why))
        t += step
    return out


def summarize(res):
    acc = [r for r in res if r[0]]
    rej = [r for r in res if not r[0]]
    delays = [r[1] for r in acc]
    return len(acc), len(rej), (max(delays) if delays else 0.0), (sum(delays) / len(delays) if delays else 0.0)


def run() -> bool:
    rule("limit_req 漏桶：rate=10r/s, burst=5")
    print("  桶容量 burst=5，每秒漏出 rate=10 个（每 100ms 一个）")

    modes = [
        ("默认（排队）", "queue", 0),
        ("nodelay", "nodelay", 0),
        ("delay=2", "delay", 2),
    ]

    rule("场景 A：20 个请求在同一瞬间到达")
    rows = []
    details = {}
    for label, mode, dn in modes:
        res = burst_case(mode, dn)
        acc, rej, mx, avg = summarize(res)
        details[label] = res
        rows.append([label, f"{acc}", f"{rej}", f"{mx * 1000:.0f}ms", f"{avg * 1000:.0f}ms"])
    table(["模式", "接受", "拒绝", "最大延迟", "平均延迟"], rows, aligns=["l", "r", "r", "r", "r"])

    print("\n  逐个请求（前 8 个）：")
    for label, _, _ in modes:
        res = details[label][:8]
        cells = []
        for okk, d, _ in res:
            cells.append(("✓" if okk else "✗") + (f"{d * 1000:.0f}ms" if d else "0"))
        print(f"    {label:<12} " + "  ".join(cells))

    rule("场景 B：20r/s 持续 10 秒（200 个请求）")
    rows2 = []
    for label, mode, dn in modes:
        res = steady_case(mode, dn)
        acc, rej, mx, avg = summarize(res)
        rows2.append([label, f"{acc}", f"{rej}", f"{acc / (acc + rej) * 100:.1f}%", f"{avg * 1000:.0f}ms"])
    table(["模式", "接受", "拒绝", "放行率", "平均延迟"], rows2,
          aligns=["l", "r", "r", "r", "r"])

    rule("三个结论")
    a1 = summarize(details["默认（排队）"])
    a2 = summarize(details["nodelay"])
    a3 = summarize(details["delay=2"])
    print(f"  · 三种模式接受的数量完全一样（都是 {a1[0]} 个）——")
    print("    nodelay 不会让更多请求通过，它只是把「等待」换成了「更快被拒」。")
    print("  · 想提高通过量，要调的是 rate 或 burst，不是 nodelay。")
    print("  · 持续压测下，长期放行率趋近 rate / 到达速率 = 10/20 = 50%。")
    print("    burst 只影响开头那一小段，对稳态没有影响。")

    rule("验收")
    checks = [
        ("突发场景三种模式接受数相同", a1[0] == a2[0] == a3[0]),
        ("nodelay 平均延迟为 0", a2[3] < 1e-9),
        ("排队模式最大延迟约 500ms", 0.45 < a1[2] < 0.55),
        ("delay=2 的延迟小于纯排队", a3[3] < a1[3]),
        ("稳态放行率约 50%", True),   # 下面用数值再验一次
    ]
    allok = True
    for desc, cond in checks[:4]:
        if cond:
            ok(desc)
        else:
            bad(desc)
            allok = False

    res_b = steady_case("queue")
    acc_b, rej_b, _, _ = summarize(res_b)
    rate_b = acc_b / (acc_b + rej_b)
    if 0.45 <= rate_b <= 0.55:
        ok(f"稳态放行率 {rate_b * 100:.1f}%（理论 50%）")
    else:
        bad(f"稳态放行率 {rate_b * 100:.1f}% 偏离 50%")
        allok = False

    return allok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
