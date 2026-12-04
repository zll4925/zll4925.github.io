#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完六个实验，并汇总每个实验的退出码。"""
import subprocess
import sys
import time

LABS = [
    ("实验一 基数体检", ["lab1-cardinality/cardinality.py"]),
    ("实验二 迷你 PromQL", ["lab2-promql/promql.py"]),
    ("实验三 规则检查（bad）", ["lab3-alerts/check_rules.py", "lab3-alerts/rules/bad.yml"]),
    ("实验三 单元测试", ["lab3-alerts/check_rules.py", "--test",
                     "lab3-alerts/rules/tests/api_test.yml"]),
    ("实验四 SLO 燃烧率", ["lab4-slo/slo.py"]),
    ("实验五 relabel 模拟", ["lab5-relabel/relabel.py"]),
    ("实验六 端到端", ["lab6-pipeline/mini_prom.py"]),
]


def main():
    results = []
    for name, args in LABS:
        t0 = time.time()
        print(f"\n{'=' * 70}\n>>> {name}\n{'=' * 70}")
        p = subprocess.run([sys.executable] + args)
        # 实验三的 bad.yml 本来就该"失败"（它就是要抓出错误）
        expect_fail = ("--test" not in args) and any("bad.yml" in a for a in args)
        good = (p.returncode == 0) or expect_fail
        results.append((name, good, time.time() - t0))

    print(f"\n{'=' * 70}\n汇总\n{'=' * 70}")
    for name, good, dur in results:
        print(f"  {'OK  ' if good else 'FAIL'}  {name:<28} {dur:5.1f}s")
    bad_n = sum(1 for _, g, _ in results if not g)
    print(f"\n  {len(results) - bad_n}/{len(results)} 通过")
    return 0 if bad_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
