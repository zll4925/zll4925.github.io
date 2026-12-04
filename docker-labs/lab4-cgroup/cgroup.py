#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 4：cgroups 的两本账 —— CPU 配额与内存上限

对应书中第 15 章「CPU：权重和上限是两回事」和第 16 章「内存：limit 与 OOM」。

两个模型：
  CPU：每 100ms 一个周期，容器最多用 quota 毫秒。需求超过配额时，
       请求被强制挂起到下个周期，墙钟时间被拉长 —— 这就是 throttling。
  内存：limit 限制的是 anon + file + kernel 的总和，但只有 anon 不可回收。
       file 超了只是回收，anon 超了才 OOM。
"""
from __future__ import annotations

import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


PERIOD = 100          # ms，cgroup v2 默认 period
MB = 1


# ------------------------------------------------------------------ CPU
def latency(t_ms: float, quota_ms: float, period: int = PERIOD):
    """一个需要 t_ms CPU 的请求，在配额下要多久完成（墙钟）。"""
    if t_ms <= quota_ms:
        return t_ms, 0
    cycles = math.ceil(t_ms / quota_ms)
    wall = (cycles - 1) * period + (t_ms - (cycles - 1) * quota_ms)
    return wall, cycles - 1


def simulate_throttle(qps: float, t_ms: float, quota_ms: float,
                      periods: int = 2000, seed: int = 7):
    """模拟若干周期，统计被限流的周期比例。"""
    rnd = random.Random(seed)
    lam = qps * PERIOD / 1000.0        # 每周期平均到达数
    throttled = 0
    for _ in range(periods):
        # 泊松到达（Knuth 算法）
        L, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= rnd.random()
            if p <= L:
                break
            k += 1
        need = k * t_ms
        if need > quota_ms:
            throttled += 1
    return throttled / periods


# ------------------------------------------------------------------ 内存
def mem_state(limit: int, anon: int, file: int, kernel: int = 8) -> str:
    if anon + kernel > limit:
        return "OOM"
    if anon + file + kernel > limit:
        return "RECLAIM"
    return "OK"


def main() -> None:
    print("实验 4 · cgroups 的两本账")
    print("CPU 配额如何制造延迟毛刺，内存 limit 到底限的是什么")

    rule("一、CPU：配额小于需求时，墙钟被拉长")
    rows = []
    for t in (30, 80, 150, 400):
        for q, label in ((100, "1.0 核"), (50, "0.5 核")):
            wall, waits = latency(t, q)
            rows.append([f"{t}ms", label, f"{wall:.0f}ms",
                         f"{wall - t:+.0f}ms", f"{waits} 次"])
    table(["请求 CPU 需求", "配额", "实际墙钟", "额外等待", "跨周期"], rows)

    check("需求 150ms、配额 1 核时，墙钟正好 150ms（无惩罚）",
          latency(150, 100)[0] == 150)
    check("需求 150ms、配额 0.5 核时，墙钟涨到 250ms",
          latency(150, 50)[0] == 250)

    rule("二、throttling 比例：cpu.stat 里那两个数字")
    rows = []
    for qps, t, q, label in (
        (50, 10, 100, "50 QPS × 10ms，1 核"),
        (50, 10, 40, "50 QPS × 10ms，0.4 核"),
        (10, 5, 100, "10 QPS × 5ms，1 核"),
        (10, 5, 30, "10 QPS × 5ms，0.3 核"),
        (200, 8, 500, "200 QPS × 8ms，5 核"),
    ):
        ratio = simulate_throttle(qps, t, q)
        need = qps * t
        rows.append([label, f"{need:.0f}ms/s", f"{q*10:.0f}ms/s",
                     f"{ratio*100:.1f}%"])
    table(["场景", "每秒 CPU 需求", "每秒可用", "被限流周期"], rows)

    r = simulate_throttle(50, 10, 40)
    check("需求超过可用时，限流比例显著（> 30%）", r > 0.30)
    r2 = simulate_throttle(10, 5, 100)
    check("需求远低于可用时，几乎不限流（< 5%）", r2 < 0.05)

    rule("三、内存：limit 限的是总和，但只有 anon 不可回收")
    rows = []
    for limit, anon, file in (
        (512, 300, 100), (512, 300, 400), (512, 600, 50),
        (1024, 300, 600), (1024, 300, 900), (256, 200, 100),
    ):
        st = mem_state(limit, anon, file)
        total = anon + file + 8
        rows.append([f"{limit}MB", f"{anon}MB", f"{file}MB",
                     f"{total}MB", st])
    table(["limit", "anon", "file", "合计", "判定"], rows)

    check("anon 超过 limit 必然 OOM", mem_state(512, 600, 50) == "OOM")
    check("file 很大但 anon 小，只会回收不会 OOM",
          mem_state(512, 300, 400) == "RECLAIM")
    check("同样用 900MB，limit 1024 时安全", mem_state(1024, 300, 600) == "OK")

    rule("四、为什么「看起来没用满」也会 OOM")
    print("  limit=1024MB，平时 anon=950MB、file=60MB")
    print(f"  memory.current = {950+60+8}MB，监控显示 99% —— 确实快满了")
    print("  但真正危险的是：anon 只剩 74MB 余量，file 那 60MB 是回收不出来的")
    print("  一次 80MB 的分配 → anon 涨到 1030MB → 突破 limit")
    print(f"  → 判定 {mem_state(1024, 1030, 60)}")
    check("anon 逼近 limit 时，一次小分配就能触发 OOM",
          mem_state(1024, 1030, 60) == "OOM")
    check("同样的 current（1008MB），file 占比高就是安全的",
          mem_state(1024, 300, 700) == "OK")

    rule("结论")
    print("  · CPU 配额是硬上限，需求超了就跨周期，延迟出现毛刺")
    print("  · 看 cpu.stat 的 nr_throttled / nr_periods，超过 5% 就有影响")
    print("  · 内存 limit 含 page cache，但只有 anon 不可回收")
    print("  · 「内存没用满却 OOM」= 瞬时峰值 + 回收不及时")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
