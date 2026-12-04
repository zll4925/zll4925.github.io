#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完八个实验，并汇总每个实验的退出码。"""
import subprocess
import sys
import time

LABS = [
    ("实验一 location 匹配", ["lab1-location/location.py"]),
    ("实验二 十一个阶段", ["lab2-phases/phases.py"]),
    ("实验三 proxy_pass URI", ["lab3-proxy/proxy_uri.py"]),
    ("实验四 负载均衡", ["lab4-balance/balance.py"]),
    ("实验五 限流漏桶", ["lab5-limit/limit.py"]),
    ("实验六 缓存", ["lab6-cache/cache.py"]),
    ("实验七 日志归因", ["lab7-log/analyze.py"]),
    ("实验八 reload 排空", ["lab8-reload/reload.py"]),
]


def main() -> int:
    results = []
    for name, args in LABS:
        t0 = time.time()
        print(f"\n{'=' * 72}\n>>> {name}\n{'=' * 72}")
        p = subprocess.run([sys.executable] + args)
        results.append((name, p.returncode == 0, time.time() - t0))

    print(f"\n{'=' * 72}\n汇总\n{'=' * 72}")
    for name, good, dur in results:
        print(f"  {'OK  ' if good else 'FAIL'}  {name:<22} {dur:6.2f}s")
    bad_n = sum(1 for _, g, _ in results if not g)
    print(f"\n  {len(results) - bad_n}/{len(results)} 通过")
    return 0 if bad_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
