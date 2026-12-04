#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境自检：告诉你这台机器能跑哪几个实验。"""
import os
import platform
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from _common import kv, ok, rule, table, warn  # noqa: E402


def main() -> int:
    rule("环境自检")
    kv("Python", f"{platform.python_version()}  ({platform.system()} {platform.machine()})")
    kv("解释器", sys.executable)

    py_ok = sys.version_info >= (3, 9)

    rule("依赖")
    table(["依赖", "状态", "说明"], [
        ["Python >= 3.9", "OK" if py_ok else "缺失",
         "全部实验" if py_ok else "请升级 Python"],
        ["标准库", "OK", "hashlib / re / collections 等"],
        ["第三方库", "不需要", "八个实验全部零依赖"],
        ["MySQL 服务", "不需要", "模拟器复现机制，不连真实库"],
    ])

    rule("可跑的实验")
    rows = []
    for no, name, secs in (
        (1, "页分裂（自增 vs UUID）", 2),
        (2, "索引成本估算", 1),
        (3, "MVCC 版本链", 1),
        (4, "锁与死锁检测", 1),
        (5, "复制延迟模拟", 4),
        (6, "慢日志分析", 2),
        (7, "备份与 PITR", 1),
        (8, "分片扩容迁移", 6),
    ):
        rows.append([f"实验 {no}", name, "可跑" if py_ok else "缺 Python 3.9+",
                     f"约 {secs}s"])
    table(["#", "名称", "状态", "耗时"], rows)

    print()
    if py_ok:
        ok(f"全部 {len(rows)} 个实验都可以跑，总耗时约 20 秒")
    else:
        warn("请升级到 Python 3.9 以上")

    print("\n  下一步：python run_all.py\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
