#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验四：四种负载均衡算法在扩容时的表现

对比：
  · round-robin      加权轮询（平滑）
  · ip_hash          按客户端 IP 的 /24 取模
  · hash (取模)       hash $key，不带 consistent
  · hash consistent  一致性哈希（Nginx 的实现：每节点一个点，无虚拟节点）

核心指标不是「平时分得均不均」，而是「节点变化时，多少请求要换地方」。
对有状态服务，换地方 = 会话失效 = 用户重新登录。

一致性哈希的迁移率方差很大（取决于新节点落在环上的位置），
所以这里跑 30 次不同的新节点，看分布而不是单次结果。
"""
from __future__ import annotations

import os
import random
import statistics
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402

random.seed(20261203)

BASE = ["10.0.0.1:8080", "10.0.0.2:8080", "10.0.0.3:8080"]


def make_clients(n=1000):
    """模拟真实分布：大量用户集中在少数 /24 网段（NAT、公司出口）。"""
    nets = [f"203.0.{i}" for i in range(12)] + [f"10.1.{i}" for i in range(4)]
    return [f"{random.choice(nets)}.{random.randint(1, 254)}" for _ in range(n)]


def h(s: str) -> int:
    return zlib.crc32(s.encode())


class Ring:
    """一致性哈希环。vnodes=1 即 Nginx 的 hash ... consistent。"""

    def __init__(self, nodes, vnodes=1):
        self.points = sorted((h(f"{n}#{i}" if vnodes > 1 else n), n)
                             for n in nodes for i in range(vnodes))
        self.hashes = [p[0] for p in self.points]

    def pick(self, key: str):
        hv = h(key)
        lo, hi = 0, len(self.hashes)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.hashes[mid] < hv:
                lo = mid + 1
            else:
                hi = mid
        return self.points[lo % len(self.points)][1]


def assign(clients, fn):
    return {c: fn(c) for c in clients}


def migrate(before, after):
    return sum(1 for c in before if before[c] != after[c]) / len(before)


def skew(after):
    cnt = {}
    for n in after.values():
        cnt[n] = cnt.get(n, 0) + 1
    sizes = list(cnt.values())
    return max(sizes) / (sum(sizes) / len(sizes))


def run() -> bool:
    clients = make_clients()
    rule("四种负载均衡：3 台扩到 4 台，1000 个客户端")
    kv("客户端", len(clients))
    kv("/24 网段数", len(set(".".join(c.split(".")[:3]) for c in clients)))

    rows = []
    data = {}

    # 轮询：按请求序号，3→4 时有 3/4 的位置换了后端（LCM=12）
    d3 = assign(clients, lambda c: BASE[clients.index(c) % 3])
    d4 = assign(clients, lambda c: (BASE + ["10.0.0.4:8080"])[clients.index(c) % 4])
    mv = migrate(d3, d4)
    data["round-robin"] = (mv, skew(d4))
    rows.append(["round-robin", f"{mv * 100:.1f}%", "1.00", "无粘性"])

    # ip_hash：/24 取模
    ip3 = lambda c: BASE[h(".".join(c.split(".")[:3])) % 3]        # noqa: E731
    ip4 = lambda c: (BASE + ["10.0.0.4:8080"])[h(".".join(c.split(".")[:3])) % 4]  # noqa: E731
    a, b = assign(clients, ip3), assign(clients, ip4)
    mv = migrate(a, b)
    data["ip_hash"] = (mv, skew(b))
    rows.append(["ip_hash", f"{mv * 100:.1f}%", f"{skew(b):.2f}", "/24 聚合"])

    # hash 取模
    m3 = lambda c: BASE[h(c) % 3]                                   # noqa: E731
    m4 = lambda c: (BASE + ["10.0.0.4:8080"])[h(c) % 4]             # noqa: E731
    a, b = assign(clients, m3), assign(clients, m4)
    mv = migrate(a, b)
    data["hash (取模)"] = (mv, skew(b))
    rows.append(["hash (取模)", f"{mv * 100:.1f}%", f"{skew(b):.2f}", "基数一变全变"])

    # 一致性哈希：跑 30 次不同的新节点
    ring_b = Ring(BASE)
    before = assign(clients, ring_b.pick)
    mvs, skews = [], []
    for t in range(30):
        new = BASE + [f"10.9.{t}.1:8080"]
        r = Ring(new)
        after = assign(clients, r.pick)
        mvs.append(migrate(before, after))
        skews.append(skew(after))
    mean_mv = statistics.mean(mvs)
    data["hash consistent"] = (mean_mv, statistics.mean(skews))
    rows.append(["hash consistent", f"{mean_mv * 100:.1f}%", f"{statistics.mean(skews):.2f}",
                 f"单次 {min(mvs) * 100:.0f}%–{max(mvs) * 100:.0f}%"])

    # 虚拟节点版（Ketama 的做法，Nginx 不提供）
    vb, va = Ring(BASE, 100), Ring(BASE + ["10.0.0.4:8080"], 100)
    ab, aa = assign(clients, vb.pick), assign(clients, va.pick)
    vmv = migrate(ab, aa)
    rows.append(["一致哈希 + 100 虚拟节点", f"{vmv * 100:.1f}%", f"{skew(aa):.2f}", "仅作对比"])

    rule("结果")
    table(["算法", "扩容后迁移", "倾斜", "备注"], rows, aligns=["l", "r", "r", "l"])
    print("\n  迁移 = 换了节点的客户端占比；倾斜 = 最大节点负载 ÷ 平均负载（1.00 最均衡）")

    rule("一致性哈希的迁移率分布（30 次）")
    kv("最小", f"{min(mvs) * 100:.1f}%")
    kv("中位数", f"{statistics.median(mvs) * 100:.1f}%")
    kv("平均", f"{mean_mv * 100:.1f}%")
    kv("最大", f"{max(mvs) * 100:.1f}%")
    print(f"\n  理论期望是 1/(N+1) = 25%，实测均值 {mean_mv * 100:.1f}%，")
    print(f"  30 次里从 {min(mvs) * 100:.1f}% 到 {max(mvs) * 100:.1f}% —— 新节点落在环上的位置是随机的。")
    print("  节点越少，这个方差越大：三台机器时，一致性哈希并不「稳定」，只是「平均更好」。")

    rule("三个结论")
    print("  · 取模最差：3→4 时约 75% 的 key 换节点（理论值 1 - 1/4）。")
    print("    加一台机器，四分之三的会话失效——「扩容等于全站重新登录」。")
    print("  · 一致性哈希把迁移量降到 1/(N+1) 附近，但 Nginx 的实现每节点只有一个点，")
    print(f"    负载倾斜明显（实测 {statistics.mean(skews):.2f}）。加 100 个虚拟节点能压到 {skew(aa):.2f}。")
    print("  · ip_hash 的问题不在迁移率，在聚合：同一个 /24 的人全落一台。")
    print("    公司出口、运营商 NAT 后面的几百个用户，会压在同一台实例上。")

    rule("验收")
    checks = [
        ("取模迁移率 > 70%", data["hash (取模)"][0] > 0.70),
        ("一致性哈希平均迁移率在 15%–35%（理论 25%）", 0.15 <= mean_mv <= 0.35),
        ("一致性哈希迁移量 < 取模的一半", mean_mv < data["hash (取模)"][0] / 2),
        ("轮询在 3→4 时有 3/4 的位置换后端", 0.70 < data["round-robin"][0] < 0.80),
        ("ip_hash 存在明显倾斜", data["ip_hash"][1] > 1.1),
        ("虚拟节点显著改善倾斜", skew(aa) < statistics.mean(skews) - 0.3),
    ]
    allok = True
    for desc, cond in checks:
        if cond:
            ok(desc)
        else:
            bad(desc)
            allok = False
    return allok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
