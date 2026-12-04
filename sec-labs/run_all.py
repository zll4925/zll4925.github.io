#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完八个实验，并汇总每个实验的退出码。"""
import subprocess
import sys
import time

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from _common import _w  # noqa: E402

LABS = [
    ("实验一 密码哈希成本", ["lab1-hash/hash_cost.py"]),
    ("实验二 JWT 验证缺陷", ["lab2-jwt/jwt_verify.py"]),
    ("实验三 TLS 配置评分", ["lab3-tls/tls_grade.py"]),
    ("实验四 RBAC 求值", ["lab4-rbac/rbac.py"]),
    ("实验五 容器逃逸距离", ["lab5-container/escape.py"]),
    ("实验六 WAF 变形绕过", ["lab6-waf/waf_bypass.py"]),
    ("实验七 检测与误报", ["lab7-detect/detect.py"]),
    ("实验八 应急响应代价", ["lab8-ir/incident.py"]),
]


def main() -> int:
    results = []
    for name, args in LABS:
        t0 = time.time()
        print(f"\n{'=' * 74}\n>>> {name}\n{'=' * 74}")
        p = subprocess.run([sys.executable] + args)
        results.append((name, p.returncode == 0, time.time() - t0))

    print(f"\n{'=' * 74}\n汇总\n{'=' * 74}")
    for name, good, dur in results:
        pad = " " * max(2, 24 - _w(name))
        print(f"  {'OK  ' if good else 'FAIL'}  {name}{pad}{dur:6.2f}s")
    bad_n = sum(1 for _, g, _ in results if not g)
    print(f"\n  {len(results) - bad_n}/{len(results)} 通过")
    return 0 if bad_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
