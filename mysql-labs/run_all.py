#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完八个实验，并汇总每个实验的退出码。"""
import subprocess
import sys
import time

LABS = [
    ("实验一 页分裂", ["lab1-btree/btree.py"]),
    ("实验二 索引成本", ["lab2-index/index_cost.py"]),
    ("实验三 MVCC", ["lab3-mvcc/mvcc.py"]),
    ("实验四 锁与死锁", ["lab4-lock/lock.py"]),
    ("实验五 复制延迟", ["lab5-repl/repl.py"]),
    ("实验六 慢日志分析", ["lab6-slowlog/slowlog.py"]),
    ("实验七 备份恢复", ["lab7-backup/backup.py"]),
    ("实验八 分片扩容", ["lab8-shard/shard.py"]),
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
        print(f"  {'OK  ' if good else 'FAIL'}  {name:<20} {dur:6.2f}s")
    bad_n = sum(1 for _, g, _ in results if not g)
    print(f"\n  {len(results) - bad_n}/{len(results)} 通过")
    return 0 if bad_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
