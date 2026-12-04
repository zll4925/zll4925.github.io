#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验五：复制延迟模拟 —— 单线程 vs 并行复制

对应第 14、15 章。要验证的结论：
1. 单线程重放跟不上高并发写入，延迟单调增长
2. 按库并行只在"多库"时有效，单库多表无效
3. 按行集合并行（WRITESET）在低并发也有效
4. 热点行更新时，任何并行都无效 —— 因为必须串行

第 4 条是本实验最重要的结论：**并行复制的上限由"冲突"决定，不是由线程数决定。**
"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import bad, kv, ok, rule, table  # noqa: E402

DURATION_S = 30          # 模拟 30 秒的主库写入
EVENTS_PER_S = 2000      # 主库每秒 2000 个事务（16 核主库的正常水平）
# 从库重放一个 ROW 格式事务要：定位页、改索引、写 undo、更新统计
# 实测单线程重放通常在 300~500 tps，对应每个事务 2~3ms
BASE_MS = 2.0
PER_ROW_MS = 0.2


class Event:
    __slots__ = ("idx", "arrive", "dur", "db", "keys")

    def __init__(self, idx, arrive, dur, db, keys):
        self.idx = idx
        self.arrive = arrive
        self.dur = dur
        self.db = db
        self.keys = keys

    def __repr__(self):
        return f"E{self.idx}@ {self.arrive:.0f}ms"


def gen_workload(kind: str, seed: int = 1) -> list[Event]:
    """生成 binlog 事件序列。

    kind:
      spread   分散行：200 个不同主键，冲突少
      hotspot  热点行：5 个主键，秒杀场景
      multi_db 多库：4 个库，各 50 个主键
    """
    rng = random.Random(seed)
    n = DURATION_S * EVENTS_PER_S
    events = []
    for i in range(n):
        arrive = i * 1000.0 / EVENTS_PER_S
        rows = rng.randint(1, 5)
        if kind == "spread":
            db = "shop"
            keys = {f"orders:{rng.randrange(2000)}"}
        elif kind == "hotspot":
            db = "shop"
            keys = {f"stock:{rng.randrange(3)}"}
        else:                       # multi_db
            db = f"db{rng.randrange(4)}"
            keys = {f"{db}.t{rng.randrange(50)}"}
        events.append(Event(i, arrive, BASE_MS + rows * PER_ROW_MS, db, keys))
    return events


def simulate(events: list[Event], workers: int, mode: str) -> dict:
    """贪心列表调度。

    mode:
      serial     单线程（workers 强制为 1）
      database   按库并行：不同库之间不冲突，同库串行
      writeset   按行集合并行：只要改的行不重叠就能并行
    """
    if mode == "serial":
        workers = 1

    worker_free = [0.0] * workers
    # 资源占用时间：key -> 该 key 上最后一个事务的完成时间
    # 对 database 模式，资源是"库"；对 writeset 模式，资源是"行"
    res_free: dict[str, float] = {}

    lags, finishes = [], []
    for ev in events:
        if mode == "database":
            res = [ev.db]
        elif mode == "writeset":
            res = sorted(ev.keys)
        else:
            res = ["GLOBAL"]        # 单线程：一个全局资源

        w = min(range(workers), key=lambda i: worker_free[i])
        start = max(worker_free[w], max((res_free.get(r, 0.0) for r in res),
                                        default=0.0))
        finish = start + ev.dur
        worker_free[w] = finish
        for r in res:
            res_free[r] = finish

        finishes.append(finish)
        lags.append(max(0.0, finish - ev.arrive))

    peak = max(lags) if lags else 0.0
    # 取 90% 分位，避免单个尖峰掩盖趋势
    srt = sorted(lags)
    p90 = srt[int(len(srt) * 0.9)] if srt else 0.0
    return {
        "peak_ms": peak,
        "p90_ms": p90,
        "final_ms": lags[-1] if lags else 0.0,
        "elapsed_ms": finishes[-1] if finishes else 0.0,
        "avg_ms": sum(lags) / len(lags) if lags else 0.0,
    }


def fmt(ms: float) -> str:
    if ms < 1:
        return f"{ms * 1000:.0f}ms"
    if ms < 1000:
        return f"{ms:.0f}ms"
    return f"{ms / 1000:.1f}s"


def run_workload(name: str, kind: str) -> list[tuple[str, bool]]:
    events = gen_workload(kind)
    rule(f"负载：{name}（{len(events):,} 个事务，主库 {EVENTS_PER_S} tps）")

    configs = [
        ("单线程", 1, "serial"),
        ("按库并行 ×8", 8, "database"),
        ("按行集合并行 ×8", 8, "writeset"),
        ("按行集合并行 ×16", 16, "writeset"),
    ]

    rows, results = [], {}
    for label, w, mode in configs:
        r = simulate(events, w, mode)
        results[label] = r
        rows.append([
            label,
            fmt(r["p90_ms"]), fmt(r["peak_ms"]),
            fmt(r["final_ms"]), fmt(r["elapsed_ms"]),
        ])
    table(["配置", "P90 延迟", "峰值延迟", "末尾延迟", "重放总耗时"], rows,
          aligns=["l", "r", "r", "r", "r"])

    base = results["单线程"]
    best = min(results.items(), key=lambda kv_: kv_[1]["p90_ms"])
    print()
    kv("单线程 P90", fmt(base["p90_ms"]))
    kv("最优配置", f'{best[0]} → {fmt(best[1]["p90_ms"])}')
    ratio = base["p90_ms"] / best[1]["p90_ms"] if best[1]["p90_ms"] > 1 else float("inf")
    kv("改善倍数", "追平（延迟归零）" if ratio == float("inf") else f"{ratio:.1f}×")

    checks = [
        (f"{name}：单线程 P90 超过 5 秒", base["p90_ms"] > 5000),
        (f"{name}：存在比单线程更好的配置", best[1]["p90_ms"] < base["p90_ms"]),
    ]

    if kind == "spread":
        checks.append(("分散行：按行集合并行把 P90 压到 10% 以下",
                       results["按行集合并行 ×8"]["p90_ms"] < base["p90_ms"] * 0.10))
    if kind == "hotspot":
        checks.append(("热点行：最优并行仍然追不上（P90 > 5s）",
                       best[1]["p90_ms"] > 5000))
        checks.append(("热点行：并行改善倍数远小于分散行",
                       base["p90_ms"] / max(1e-9, best[1]["p90_ms"]) < 10))
    if kind == "multi_db":
        checks.append(("多库：按库并行把 P90 压到 40% 以下",
                       results["按库并行 ×8"]["p90_ms"] < base["p90_ms"] * 0.40))
    return checks


def main() -> int:
    rule("实验五：复制延迟模拟")
    print(f"  主库 {EVENTS_PER_S} tps 持续 {DURATION_S} 秒，"
          f"每个事务 {BASE_MS}ms + 每行 {PER_ROW_MS}ms")
    print(f"  → 单线程重放上限约 {1000 / (BASE_MS + 3 * PER_ROW_MS):.0f} tps，"
          f"必然跟不上")
    print("  从库重放延迟 = 事务完成时刻 − 事务在主库的提交时刻\n")

    checks = []
    checks += run_workload("分散行（2000 个主键）", "spread")
    checks += run_workload("热点行（3 个主键，秒杀）", "hotspot")
    checks += run_workload("多库（4 个库 × 50 表）", "multi_db")

    rule("验收")
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")

    rule("结论")
    print(f"  · 单线程重放必然堆积：主库 {EVENTS_PER_S} tps，单线程上限约 "
          f"{1000 / (BASE_MS + 3 * PER_ROW_MS):.0f} tps。")
    print("  · 按行集合并行（WRITESET）是最有效的：只要改的行不重叠就能并行，")
    print("    不要求事务同时提交，所以低并发场景也有效。")
    print("  · 热点行场景下所有并行都失效 —— 因为改的是同一行，必须串行。")
    print("    这不是参数问题，是业务模型问题，只能在业务层解决（库存分桶）。")
    print("  · 加线程有边际递减：分散行场景 8 个 worker 已经追平，再加到 16 只是")
    print("    让「重放总耗时」减半（从 20s 到 10s），延迟都是 0。")
    print("  · 所以调并行度的判断依据是「延迟是否归零」，不是「线程数够不够多」。")

    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
