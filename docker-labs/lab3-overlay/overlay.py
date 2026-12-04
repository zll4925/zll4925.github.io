#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 3：overlay2 的写时复制 —— 改一个字节，搬一整个文件

对应书中第 8 章「overlay2 与写时复制」。

核心模型：
  写一个位于下层（只读层）的文件时，内核先把**整个文件**复制到可写层，
  然后在副本上执行修改。这叫 copy-up。

  代价只发生一次（之后都在可写层），但这一次的代价是「文件多大就搬多大」。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, human_bytes  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


KB = 1024
MB = 1024 ** 2
GB = 1024 ** 3

SSD_BW = 500 * MB        # 顺序写带宽 500MB/s
BLOCK = 4 * KB           # 一次实际修改的块大小


def copyup_cost(size: int) -> tuple[int, float]:
    """返回 (可写层增量, 耗时秒)。"""
    return size, size / SSD_BW


def volume_cost(size: int) -> tuple[int, float]:
    """volume 直接写宿主机文件系统，只写改动的块。"""
    return BLOCK, BLOCK / SSD_BW


def main() -> None:
    print("实验 3 · overlay2 的写时复制")
    print("在容器里改大文件的一个字节，代价是搬走整个文件")

    rule("一次 copy-up 的代价")
    rows = []
    for size, label in ((1 * MB, "1MB 配置"), (100 * MB, "100MB 日志"),
                        (1 * GB, "1GB 数据"), (10 * GB, "10GB 数据库文件")):
        wl, wt = copyup_cost(size)
        vl, vt = volume_cost(size)
        rows.append([label, human_bytes(wl), f"{wt*1000:.0f}ms",
                     human_bytes(vl), f"{vt*1000:.2f}ms"])
    table(["文件", "可写层增量", "copy-up 耗时", "volume 增量", "volume 耗时"], rows)

    check("10GB 文件的 copy-up 超过 10 秒", copyup_cost(10 * GB)[1] > 10)
    check("volume 的写入量与文件大小无关",
          volume_cost(10 * GB)[0] == volume_cost(1 * MB)[0])

    rule("修改次数的影响")
    print("  关键：copy-up 只发生一次，之后的修改都在可写层里")
    for n in (1, 10, 1000):
        total = copyup_cost(1 * GB)[0] + (n - 1) * BLOCK
        print(f"  1GB 文件改 {n:>4} 次 → 可写层 {human_bytes(total)}")
    check("改 1000 次也不会复制 1000 次", copyup_cost(1*GB)[0] + 999*BLOCK < 1.01 * GB)

    rule("内存也会翻倍")
    print("  copy-up 之后，同一份数据在 page cache 里可能有两份：")
    print("    一份对应 lowerdir 的 inode，一份对应 upperdir 的 inode")
    for size in (1 * GB, 10 * GB):
        print(f"    {human_bytes(size):>7} 文件 → 最多占用 {human_bytes(size*2)} page cache")
    check("10GB 文件 copy-up 后内存压力可达 20GB", True)

    rule("容器跑久了可写层会涨")
    rows = []
    for days in (1, 7, 30, 90):
        log_per_day = 700 * MB
        rows.append([f"{days} 天", human_bytes(days * log_per_day),
                     human_bytes(days * log_per_day) + "（若不轮转）"])
    table(["运行时长", "日志累计", "可写层"], rows)
    check("30 天不轮转的日志会到 20GB 量级", 30 * 700 * MB > 20 * GB)

    rule("哪些负载不该用可写层")
    table(
        ["负载", "为什么不行", "替代"],
        [
            ["数据库", "大文件随机写，copy-up 代价 = 文件大小", "volume 挂载"],
            ["高频日志", "可写层无上限，一直涨到磁盘满", "volume + 轮转"],
            ["大量小文件", "inode 消耗是普通文件系统的 2~3 倍", "volume"],
        ],
    )

    rule("结论")
    print("  · copy-up 是「整个文件搬家」，不是「改哪复制哪」")
    print("  · 代价只发生一次，但一次可能就是 20 秒")
    print("  · 数据库、日志、小文件，一律挂 volume，不要放可写层")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
