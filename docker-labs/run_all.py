#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完八个实验，并汇总每个实验的退出码。"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import _w  # noqa: E402

LABS = [
    ("实验一 镜像分层与 whiteout", ["lab1-layers/layers.py"]),
    ("实验二 构建缓存与失效链", ["lab2-cache/cache.py"]),
    ("实验三 写时复制的代价", ["lab3-overlay/overlay.py"]),
    ("实验四 cgroups 的两本账", ["lab4-cgroup/cgroup.py"]),
    ("实验五 端口映射与 iptables", ["lab5-net/net.py"]),
    ("实验六 ndots 与 DNS 放大", ["lab6-dns/dns.py"]),
    ("实验七 镜像瘦身四个杠杆", ["lab7-size/size.py"]),
    ("实验八 退出码诊断", ["lab8-exitcode/exitcode.py"]),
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
        pad = " " * max(2, 26 - _w(name))
        print(f"  {'OK  ' if good else 'FAIL'}  {name}{pad}{dur:6.2f}s")
    bad_n = sum(1 for _, g, _ in results if not g)
    print(f"\n  {len(results) - bad_n}/{len(results)} 通过")
    return 0 if bad_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
