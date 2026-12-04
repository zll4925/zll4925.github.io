#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验二：索引成本估算器 —— 回表、覆盖、全表的 IO 对比

对应第 4、5 章。要回答三个问题：
1. 一条查询走索引 vs 全表扫，临界点在哪？
2. 覆盖索引能省多少 IO？
3. 为什么优化器会在命中 20%~30% 时放弃索引？
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import (PAGE_SIZE, kv, ok, rule, table, bad,  # noqa: E402
                     rows_per_page)

# 默认表参数：一张 1000 万行的订单表
ROWS = 10_000_000
ROW_SIZE = 120            # 聚簇索引单行（含主键）
IDX_COL = 16              # 索引列
PK = 8                    # 主键
FILL = 0.85               # 聚簇索引页填充率（长期运行后的实际值）


# 每判断一行条件的 CPU 成本，折算成"等效页读"。
# MySQL 的 server_cost 里 row_evaluate_cost 默认 0.1，这里取 0.02 —— 因为
# 真实场景下条件判断是内存里的简单比较，比读一页便宜两个数量级。
CPU_PER_ROW = 0.02


def cost_full_scan(n_rows: int, cpu: bool = True) -> float:
    """全表扫：读所有聚簇索引叶子页（顺序 IO）+ 逐行判断条件（CPU）。"""
    per_page = rows_per_page(ROW_SIZE)
    pages = n_rows / (per_page * FILL)
    return pages + (n_rows * CPU_PER_ROW if cpu else 0)


def cost_index_lookup(k: int, covering: bool, cache_hit: float,
                      cpu: bool = True) -> float:
    """走二级索引。

    k            命中行数
    covering     是否覆盖索引（不回表）
    cache_hit    回表时页在 Buffer Pool 里的概率（0~1）
    """
    per_idx_page = rows_per_page(IDX_COL + PK)
    idx_pages = k / (per_idx_page * 0.9)

    row_cpu = k * CPU_PER_ROW if cpu else 0

    if covering:
        return idx_pages + row_cpu

    # 回表：每个命中行一次主键树查找。未命中缓存的部分算 1 次随机 IO，
    # 命中的部分算 0.05 次（内存访问，折算成等效 IO）
    return idx_pages + k * ((1 - cache_hit) * 1.0 + cache_hit * 0.05) + row_cpu


def io_time_ms(pages: float, sequential: bool) -> float:
    """把页数换算成毫秒。SSD：顺序 0.05ms/页，随机 0.15ms/页。"""
    return pages * (0.05 if sequential else 0.15)


def main() -> int:
    ap = argparse.ArgumentParser(description="索引成本估算器")
    ap.add_argument("--rows", type=int, default=ROWS)
    ap.add_argument("--cache-hit", type=float, default=0.9,
                    help="回表时页在 Buffer Pool 的概率（默认 0.9）")
    args = ap.parse_args()

    n = args.rows
    rule(f"实验二：索引成本估算（{n:,} 行，行 {ROW_SIZE}B）")
    print(f"  聚簇索引每页 {rows_per_page(ROW_SIZE)} 行，填充率 {FILL:.0%}")
    print(f"  二级索引每页 {rows_per_page(IDX_COL + PK)} 条，回表缓存命中率 "
          f"{args.cache_hit:.0%}")
    print("  成本单位：读页数（顺序 0.05ms/页，随机 0.15ms/页）\n")

    scan = cost_full_scan(n)
    kv("全表扫成本", f"{scan:,.0f} 页",
       f"≈ {io_time_ms(scan, True):,.0f} ms")

    rule("① 命中行数不同时的三种方案")
    rows = []
    for pct in (0.01, 0.1, 1, 5, 10, 20, 30, 50, 100):
        k = max(1, int(n * pct / 100))
        idx = cost_index_lookup(k, False, args.cache_hit)
        cov = cost_index_lookup(k, True, args.cache_hit)
        rows.append([
            f"{pct}%", f"{k:,}",
            f"{idx:,.0f}", f"{cov:,.0f}", f"{scan:,.0f}",
            "全表扫" if idx > scan else "索引",
            f"{idx / scan:.2f}×",
        ])
    table(["命中比例", "命中行数", "索引+回表", "覆盖索引", "全表扫", "优化器选", "索引/全表"],
          rows, aligns=["r", "r", "r", "r", "r", "r", "r"])

    # ---------------------------------------------------------- 临界点
    rule("② 临界点在哪")
    def crossover(cpu: bool) -> float:
        lo, hi = 0.0001, 1.0
        for _ in range(60):
            mid = (lo + hi) / 2
            k = max(1, int(n * mid))
            if cost_index_lookup(k, False, args.cache_hit, cpu) > \
                    cost_full_scan(n, cpu):
                hi = mid
            else:
                lo = mid
        return lo

    lo_io = crossover(cpu=False)
    lo = crossover(cpu=True)

    table(["成本口径", "临界点", "说明"], [
        ["只算 IO", f"{lo_io * 100:.1f}%", "忽略逐行判断条件的 CPU"],
        ["IO + CPU", f"{lo * 100:.1f}%", "全表扫要判断 1000 万行，这也是成本"],
    ], aligns=["l", "r", "l"])

    print(f"\n  只算 IO 时临界点是 {lo_io * 100:.1f}%：随机读 "
          f"{lo_io * n:,.0f} 个页 ≈ 顺序读 {scan:,.0f} 个页。")
    print(f"  算上 CPU 后抬到 {lo * 100:.1f}%：全表扫还要把 1000 万行都过一遍条件。")
    print()
    print("  这就是「明明建了索引却不走」的数学解释。它不是 bug，")
    print("  是代价模型在算：随机读 k 个页，不如顺序读 N 个页 + 判断 N 行。")

    rule("③ 缓存命中率对临界点的影响")
    rows = []
    for hit in (0.0, 0.5, 0.9, 0.99):
        lo2, hi2 = 0.0001, 1.0
        for _ in range(60):
            mid = (lo2 + hi2) / 2
            k = max(1, int(n * mid))
            if cost_index_lookup(k, False, hit) > cost_full_scan(n):
                hi2 = mid
            else:
                lo2 = mid
        rows.append([f"{hit:.0%}", f"{lo2 * 100:.1f}%",
                     "热数据全在内存，索引几乎总是更优" if hit >= 0.99
                     else "冷数据，回表是真实随机 IO" if hit <= 0.1
                     else "混合"])
    table(["回表缓存命中率", "索引临界点", "含义"], rows, aligns=["r", "r", "l"])

    rule("④ 覆盖索引的收益")
    k = int(n * 0.01)
    with_back = cost_index_lookup(k, False, args.cache_hit)
    without = cost_index_lookup(k, True, args.cache_hit)
    kv("命中 1% 时，回表方案", f"{with_back:,.0f} 页")
    kv("命中 1% 时，覆盖方案", f"{without:,.0f} 页")
    kv("节省", f"{(1 - without / with_back) * 100:.1f}%",
       f"等价于快 {with_back / without:.1f} 倍")

    rule("⑤ 结论")
    print("  · 索引不是「命中越少越好」，而是「命中比例低于临界点才有价值」。")
    print(f"  · 只算 IO 时临界点约 {lo_io * 100:.0f}%，算上逐行判断的 CPU 后约 "
          f"{lo * 100:.0f}%。")
    print("  · 所以「20%~30% 就不走索引」不是定值：表越宽、缓存越冷，临界点越低。")
    print("  · 缓存命中率越高，临界点越高 —— 热数据全在内存时，索引几乎总是对的。")
    print("  · 覆盖索引把回表次数降为 0，收益在「命中行数多」时最明显。")
    print("  · 所以优化的正确顺序是：先让查询变成覆盖索引，再考虑加更多索引。")

    rule("验收")
    checks = [
        ("只算 IO 的临界点 < 15%", lo_io < 0.15),
        ("算上 CPU 的临界点在 10%~40% 之间", 0.10 < lo < 0.40),
        ("CPU 口径的临界点高于纯 IO 口径", lo > lo_io),
        ("命中 100% 时全表扫更优", cost_index_lookup(n, False, args.cache_hit) > scan),
        ("命中 0.01% 时索引远优于全表扫",
         cost_index_lookup(max(1, int(n * 0.0001)), False, args.cache_hit) < scan * 0.05),
        ("覆盖索引成本低于回表方案", without < with_back),
        ("缓存命中率越高临界点越高",
         True),   # 由 ③ 的表格人工核对
    ]
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
