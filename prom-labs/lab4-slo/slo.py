#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验四：SLO、错误预算与燃烧率告警

对应第 19~20 章。用同一份 28 天的合成流量，对比三种告警策略：

  A. 静态阈值       错误率 > 1%，持续 5 分钟
  B. 单窗口燃烧率   1 小时窗口，燃烧率 > 14.4
  C. 多窗口燃烧率   1h+5m / 6h+30m / 3d+6h 三档（Google SRE Workbook）

指标：告警次数、误报次数、两次真实故障的检测延迟。

运行：python lab4-slo/slo.py
"""
import os
import math
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import bad, fmt_pct, kv, ok, rule, table  # noqa: E402

DAYS = 28
MINUTES = DAYS * 1440
SLO = 0.999
BUDGET_RATE = 1 - SLO

# 两次真实故障：(开始分钟, 持续分钟, 故障期错误率)
INCIDENTS = [
    (10 * 1440 + 3 * 60, 40, 0.15),     # 第 10 天凌晨：快烧，15%，40 分钟
    (20 * 1440, 360, 0.008),            # 第 20 天整天：慢烧，0.8%，6 小时
]

# 12 次"不是故障"的瞬时抖动：发布预热、缓存穿透、定时任务
NOISE = [(d * 1440 + h * 60 + m, dur, rate)
         for d, h, m, dur, rate in [
             (2, 9, 20, 4, 0.02), (3, 15, 5, 6, 0.015), (5, 11, 40, 3, 0.03),
             (7, 8, 10, 5, 0.018), (8, 20, 30, 7, 0.04), (12, 14, 15, 4, 0.025),
             (14, 9, 50, 5, 0.02), (16, 19, 5, 6, 0.03), (18, 10, 25, 3, 0.035),
             (22, 16, 40, 5, 0.022), (24, 11, 15, 4, 0.028), (26, 15, 30, 6, 0.02),
         ]]


# ----------------------------------------------------------------- 数据
def gen_traffic():
    """返回 (requests[], errors[])：每分钟的请求数与错误数。"""
    rnd = random.Random(20240115)
    req, err = [], []
    for m in range(MINUTES):
        minute_of_day = m % 1440
        base = 800 + 400 * math.sin(2 * math.pi * minute_of_day / 1440)
        r = max(50, int(base + rnd.gauss(0, 40)))
        p = 0.0004 + abs(rnd.gauss(0, 0.0002))          # 基线错误率 ~0.056%
        for start, dur, rate in NOISE:
            if start <= m < start + dur:
                p = rate
        for start, dur, rate in INCIDENTS:
            if start <= m < start + dur:
                p = rate
        e = int(r * min(p, 0.9))
        req.append(r)
        err.append(e)
    return req, err


def prefix(arr):
    out = [0]
    for v in arr:
        out.append(out[-1] + v)
    return out


class Window:
    """O(1) 区间求和。"""

    def __init__(self, arr):
        self.p = prefix(arr)

    def sum(self, start, end):
        """[start, end) 半开区间。"""
        start = max(0, start)
        end = min(len(self.p) - 1, end)
        return self.p[end] - self.p[start]


# ----------------------------------------------------------------- 指标
def err_rate(reqW, errW, t, win):
    r = reqW.sum(t - win, t)
    e = errW.sum(t - win, t)
    return (e / r) if r else 0.0


def burn(reqW, errW, t, win):
    return err_rate(reqW, errW, t, win) / BUDGET_RATE


# ----------------------------------------------------------------- 告警模拟
def simulate(cond, for_min):
    """cond(t) -> bool。返回 [(触发时刻)]，按连续区间去重。"""
    fires, streak_start, on = [], None, False
    for t in range(MINUTES):
        c = cond(t)
        if c:
            if not on:
                on, streak_start = True, t
            if t - streak_start + 1 >= for_min:
                fires.append(t)
        else:
            on = False
    # 合并同一段连续触发：只在每段的第一次计入
    episodes, last = [], None
    for t in fires:
        if last is None or t - last > 120:
            episodes.append(t)
        last = t
    return episodes


def in_incident(t, pad=0):
    for start, dur, _ in INCIDENTS:
        if start - pad <= t < start + dur + pad:
            return True
    return False


def evaluate(name, fires):
    fps = [t for t in fires if not in_incident(t, pad=10)]
    delays = []
    for i, (start, dur, _) in enumerate(INCIDENTS):
        hit = [t for t in fires if start <= t < start + dur + 30]
        delays.append(hit[0] - start if hit else None)
    return {"name": name, "fires": len(fires), "fp": len(fps), "delays": delays}


def main():
    rule("实验四：SLO 与燃烧率告警")
    print(f"  数据：{DAYS} 天，每分钟一条，共 {MINUTES:,} 分钟")
    print(f"  SLO：{SLO:.1%}  错误预算：{(1 - SLO) * DAYS * 24 * 60:.1f} 分钟/28天")

    req, err = gen_traffic()
    reqW, errW = Window(req), Window(err)
    total_req, total_err = sum(req), sum(err)

    rule("① 这个月的 SLI 与预算")
    sli = 1 - total_err / total_req
    budget = BUDGET_RATE * total_req
    kv("总请求数", f"{total_req:,}")
    kv("总错误数", f"{total_err:,}")
    kv("实际 SLI", f"{sli:.5%}", f"SLO {SLO:.1%} → {'达标' if sli >= SLO else '未达标'}")
    kv("错误预算（按事件数）", f"{int(budget):,}")
    kv("已消耗预算", f"{total_err / budget * 100:.1f}%")

    # 逐分钟预算消耗曲线，找"烧完"的时刻
    cum, burnt_at = 0, None
    for m in range(MINUTES):
        cum += err[m]
        if cum > budget and burnt_at is None:
            burnt_at = m
    if burnt_at:
        kv("预算耗尽的时刻", f"第 {burnt_at // 1440} 天 {burnt_at % 1440 // 60:02d}:{burnt_at % 60:02d}",
           f"比 28 天早了 {MINUTES - burnt_at} 分钟")

    rule("② 三种告警策略")
    strategies = []

    strategies.append(evaluate(
        "A 静态阈值 err>1% for 5m",
        simulate(lambda t: err_rate(reqW, errW, t, 5) > 0.01, 5)))

    strategies.append(evaluate(
        "B 燃烧率 1h>14.4 for 2m",
        simulate(lambda t: burn(reqW, errW, t, 60) > 14.4, 2)))

    def cond_c(t):
        fast = burn(reqW, errW, t, 60) > 14.4 and burn(reqW, errW, t, 5) > 14.4
        mid = burn(reqW, errW, t, 360) > 6 and burn(reqW, errW, t, 30) > 6
        slow = burn(reqW, errW, t, 3 * 1440) > 1 and burn(reqW, errW, t, 360) > 1
        return fast or mid or slow

    strategies.append(evaluate("C 多窗口燃烧率", simulate(cond_c, 2)))

    rows = []
    for s in strategies:
        d = ["—" if x is None else f"{x} 分钟" for x in s["delays"]]
        rows.append([s["name"], s["fires"], s["fp"], d[0], d[1]])
    table(["策略", "告警次数", "误报", "故障1 检测", "故障2 检测"], rows)

    print("\n  故障 1：第 10 天 03:00，40 分钟，15% 错误率（快烧，150x）")
    print("  故障 2：第 20 天 00:00，6 小时，0.8% 错误率（慢烧，8x，低于 1% 静态阈值）")
    print("  另有 12 次 2~8 分钟的瞬时抖动（不是故障，但静态阈值会当成故障）")

    rule("③ 逐档燃烧率的实际数值")
    print("  取故障进行中的某一刻，看各窗口算出的燃烧率：")
    print("    故障 1 @ 第 10 天 03:20（已烧 20 分钟）")
    print("    故障 2 @ 第 20 天 04:00（已烧 4 小时）")
    t1 = INCIDENTS[0][0] + 20
    t2 = INCIDENTS[1][0] + 240
    rows = []
    for label, t in (("故障1", t1), ("故障2", t2)):
        rows.append([label] + [f"{burn(reqW, errW, t, w):.2f}x"
                               for w in (5, 60, 360, 3 * 1440)])
    table(["场景", "5m", "1h", "6h", "3d"], rows)
    print("\n  阈值：5m/1h 用 14.4x，6h/30m 用 6x，3d/6h 用 1x（消耗 2% / 5% / 10% 预算）")

    rule("④ 验收")
    a, b, c = strategies
    checks = [
        ("静态阈值误报最多（这是它被弃用的原因）", a["fp"] >= b["fp"] and a["fp"] >= c["fp"]),
        ("策略 B 能抓到快烧（故障1 在 10 分钟内）",
         b["delays"][0] is not None and b["delays"][0] <= 10),
        ("策略 A 漏掉慢烧（0.8% 低于 1% 阈值）", a["delays"][1] is None),
        ("策略 B 也漏掉慢烧（8x < 14.4x）", b["delays"][1] is None),
        ("策略 C 兼顾快烧与慢烧（两故障都报）",
         c["delays"][0] is not None and c["delays"][1] is not None),
        ("策略 C 的告警次数不超过静态阈值", c["fires"] <= a["fires"]),
    ]
    for desc, passed in checks:
        (ok if passed else bad)(desc)

    print("\n  结论：")
    print("  · 静态阈值的问题不是「漏」，而是「吵」—— 它把 1% 的瞬时抖动当成事故。")
    print("  · 燃烧率把「错误率」换算成「预算消耗速度」：0.8% 对 99.9% 是 8 倍超额，")
    print("    对 99% 只是 0.8 倍 —— 同一个数字，严重性自动分级。")
    print("  · 多窗口的价值在慢烧：0.8% 烧 6 小时，短窗口完全看不见，")
    print("    只有 3d/6h 这一档能把它算成「在消耗预算」。代价是慢 —— 这就是")
    print("    Google 把慢烧归为 ticket 而不是 page 的原因。\n")


if __name__ == "__main__":
    main()
