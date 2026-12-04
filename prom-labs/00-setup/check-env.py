#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境自检：告诉你这台机器能跑哪几个实验。"""
import os
import platform
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from _common import ok, rule, table, warn  # noqa: E402


def main():
    rule("环境自检")
    print(f"  Python  {platform.python_version()}  ({platform.system()} {platform.machine()})")
    print(f"  解释器  {sys.executable}")

    has_yaml = True
    try:
        import yaml  # noqa: F401
    except ImportError:
        has_yaml = False

    py_ok = sys.version_info >= (3, 9)

    rule("依赖")
    table(["依赖", "状态", "影响"], [
        ["Python >= 3.9", "OK" if py_ok else "缺失", "全部实验" if py_ok else "请升级 Python"],
        ["pyyaml", "OK" if has_yaml else "缺失",
         "实验 3、5" if has_yaml else "pip install pyyaml"],
        ["标准库 http.server", "OK", "实验 6"],
        ["网络（仅本地回环）", "OK", "实验 6 抓取 127.0.0.1"],
    ])

    rule("可跑的实验")
    rows = []
    for no, name, need_yaml, secs in (
        (1, "基数体检", False, 2),
        (2, "迷你 PromQL", False, 1),
        (3, "告警规则检查", True, 1),
        (4, "SLO 燃烧率", False, 2),
        (5, "relabel 模拟", True, 1),
        (6, "端到端抓取", False, 16),
    ):
        can = py_ok and (has_yaml or not need_yaml)
        rows.append([f"实验 {no}", name, "可跑" if can else "缺 pyyaml", f"约 {secs}s"])
    table(["#", "名称", "状态", "耗时"], rows)

    can_n = sum(1 for r in rows if r[2] == "可跑")
    print()
    if can_n == len(rows):
        ok(f"全部 {can_n} 个实验都可以跑")
    else:
        warn(f"{can_n}/{len(rows)} 个可跑，其余需要 pyyaml：pip install pyyaml")

    print("\n  下一步：python run_all.py\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
