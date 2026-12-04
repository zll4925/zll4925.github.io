#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验一：基数体检与治理

对应第 3 章。做三件事：
1. 造一批"看起来正常"的指标，量出它们的 series 数；
2. 找出把基数炸上天的那个标签，并验证"基数是乘法"；
3. 用两种治理手段（path 归一化、labeldrop），量出各自收益。

运行：python lab1-cardinality/cardinality.py
"""
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import (TSDB, bad, disk_bytes, human_bytes, kv, memory_bytes,  # noqa: E402
                     ok, rule, table)

PATHS = 400
METHODS = ("GET", "POST", "PUT", "DELETE")
STATUSES = ("200", "201", "400", "404", "500", "503")
INSTANCES = ("10.1.0.1:8080", "10.1.0.2:8080", "10.1.0.3:8080")
PODS = 20
GENERATIONS = 6     # 发布 6 次后，同一个 Pod 名有 6 个 container_id


# ----------------------------------------------------------------- 造数据
def build_exposition() -> str:
    """生成一份"典型但有毒"的 /metrics 输出。"""
    lines = []
    rnd = random.Random(7)

    # 1) 主机指标：正常基数
    for h in range(40):
        inst = f"10.0.{h // 250}.{h % 250}:9100"
        for mode in ("idle", "user", "system"):
            lines.append(f'node_cpu_seconds_total{{instance="{inst}",job="node",'
                         f'mode="{mode}"}} {1000 + h}')
        for m in ("node_memory_MemAvailable_bytes", "node_filesystem_avail_bytes"):
            lines.append(f'{m}{{instance="{inst}",job="node"}} {rnd.random() * 1e9:.0f}')

    # 2) 容器指标：container_id 每次重建都变，pod 名不变
    for gen in range(GENERATIONS):
        for p in range(PODS):
            cid = "%016x" % rnd.getrandbits(64)
            pod = f"app-{p:02d}"
            for m in ("container_cpu_usage_seconds_total", "container_memory_working_set_bytes"):
                lines.append(f'{m}{{container_id="{cid}",namespace="prod",pod="{pod}"}} '
                             f'{rnd.random() * 1e6:.0f}')

    # 3) HTTP 指标：path 没归一化 —— 灾难
    for p in range(PATHS):
        path = f"/api/order/{100000 + p}" if p % 3 else f"/api/user/{100000 + p}/profile"
        for method in METHODS:
            for status in STATUSES:
                for inst in INSTANCES:
                    lines.append(
                        f'http_requests_total{{instance="{inst}",job="order-api",'
                        f'method="{method}",path="{path}",status="{status}"}} '
                        f'{int(rnd.random() * 10000)}')

    # 4) 延迟直方图：11 个桶 × 2 个状态，正常
    for status in ("200", "500"):
        for b in ("0.005", "0.01", "0.025", "0.05", "0.1", "0.25", "0.5", "1", "2.5", "5", "10", "+Inf"):
            lines.append(f'http_request_duration_seconds_bucket{{job="order-api",'
                         f'status="{status}",le="{b}"}} {rnd.randint(1000, 100000)}')

    return "\n".join(lines)


# ----------------------------------------------------------------- 体检
def label_cardinality(db: TSDB) -> dict:
    """每个指标：series 数 + 各标签的取值集合。"""
    stat = {}
    for s in db.all():
        d = stat.setdefault(s.name, {"series": 0, "labels": {}})
        d["series"] += 1
        for k, v in s.labels.items():
            d["labels"].setdefault(k, set()).add(v)
    return stat


def series_after_labeldrop(db: TSDB, label: str) -> int:
    """模拟 labeldrop：删掉某标签后，映射到同一 key 的序列会合并成一条。"""
    keys = set()
    for s in db.all():
        labels = {k: v for k, v in s.labels.items() if k != label}
        keys.add((s.name, tuple(sorted(labels.items()))))
    return len(keys)


def series_after_path_normalize(db: TSDB, name: str) -> int:
    """模拟 path 归一化：/api/order/123456 -> /api/order/:id。"""
    keys = set()
    for s in db.select(name):
        labels = dict(s.labels)
        if "path" in labels:
            labels["path"] = re.sub(r"/\d+", "/:id", labels["path"])
        keys.add((name, tuple(sorted(labels.items()))))
    return len(keys)


def main():
    rule("实验一：基数体检")
    print("  目标：找出把 series 数炸上天的标签，并量出治理收益。")

    text = build_exposition()
    db = TSDB()
    db.load_exposition(text, ts=0)

    rule("① 全景")
    kv("exposition 文本大小", human_bytes(len(text.encode())))
    kv("解析出的样本数", f"{db.sample_count:,}")
    kv("实际 series 数", f"{db.series_count():,}")
    kv("估算内存（4KB×1.5）", human_bytes(memory_bytes(db.series_count())))
    kv("估算磁盘/15天/15s", human_bytes(disk_bytes(db.series_count(), 15, 15)))

    stat = label_cardinality(db)
    rows = sorted(stat.items(), key=lambda x: -x[1]["series"])[:5]
    print()
    table(["指标", "series", "标签数", "占全部"],
          [[n, f"{d['series']:,}", len(d["labels"]),
            f"{d['series'] / db.series_count() * 100:.1f}%"] for n, d in rows])

    rule("② 「基数是乘法」—— 但乘积是上界，不是精确值")
    rows = []
    for n, d in sorted(stat.items(), key=lambda x: -x[1]["series"])[:4]:
        prod = 1
        for vals in d["labels"].values():
            prod *= len(vals)
        rows.append([n, f"{d['series']:,}", f"{prod:,}",
                     "精确" if prod == d["series"] else f"上界（{prod / d['series']:.0f}×）"])
    table(["指标", "实际 series", "各标签取值数相乘", "结论"], rows)
    print("\n  → 标签之间独立时，乘积是精确的（如 http_requests_total）。")
    print("  → 标签 1:1 关联时（container_id ↔ pod），乘积只是上界。")
    print("  → 容量规划用上界是安全的：宁可高估。")

    rule("③ 抓元凶")
    rows = []
    for n, d in sorted(stat.items(), key=lambda x: -x[1]["series"])[:4]:
        label = max(d["labels"].items(), key=lambda x: len(x[1]))
        after = len({tuple(sorted({k: v for k, v in s.labels.items() if k != label[0]}.items()))
                     for s in db.select(n)})
        rows.append([n, label[0], f"{len(label[1]):,}", f"{after:,}",
                     f"{(1 - after / d['series']) * 100:.1f}%"])
    table(["指标", "元凶标签", "取值数", "删掉后 series", "降幅"], rows)
    print("\n  → path 和 container_id：两个教科书级的高基数字段。")

    rule("④ 两种治理手段的收益")
    http_before = len(db.select("http_requests_total"))
    http_after = series_after_path_normalize(db, "http_requests_total")
    all_after = series_after_labeldrop(db, "container_id")
    cont_before = sum(1 for s in db.all() if s.name.startswith("container_"))
    cont_after = cont_before - (db.series_count() - all_after)

    table(["手段", "治理前", "治理后", "降幅"], [
        ["path 归一化（应用改一行）", f"{http_before:,}", f"{http_after:,}",
         f"{(1 - http_after / http_before) * 100:.1f}%"],
        ["labeldrop container_id（容器指标）", f"{cont_before:,}", f"{cont_after:,}",
         f"{(1 - cont_after / cont_before) * 100:.1f}%"],
    ])

    # 两个都做：全局先丢 container_id，再把 path 归一化
    total_after = all_after - http_before + http_after
    print()
    kv("治理前 series", f"{db.series_count():,}")
    kv("治理后 series", f"{total_after:,}",
       f"降幅 {(1 - total_after / db.series_count()) * 100:.1f}%")
    kv("内存 前 → 后", f"{human_bytes(memory_bytes(db.series_count()))} → "
                       f"{human_bytes(memory_bytes(total_after))}")
    kv("磁盘 前 → 后", f"{human_bytes(disk_bytes(db.series_count(), 15, 15))} → "
                       f"{human_bytes(disk_bytes(total_after, 15, 15))}")

    rule("⑤ 验收")
    checks = [
        ("path 归一化后 series 降幅 > 95%", http_after < http_before * 0.05),
        ("labeldrop container_id 后容器指标降幅 > 50%", cont_after < cont_before * 0.5),
        ("两招合用后总 series 降幅 > 90%", total_after < db.series_count() * 0.1),
    ]
    for desc, passed in checks:
        (ok if passed else bad)(desc)

    print(f"\n  结论：两处改动、零业务损失，series 降了 "
          f"{(1 - total_after / db.series_count()) * 100:.0f}%。")
    print("  两处都在「采集前」生效 —— 应用改一行，或 relabel 加三条规则。\n")


if __name__ == "__main__":
    main()
