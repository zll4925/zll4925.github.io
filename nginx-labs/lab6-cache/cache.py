#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验六：proxy_cache 的命中、过期与击穿

三个场景：
  A. 正常流量下的命中率（Zipf 分布，热 key 与冷 key 的差别）
  B. 热点 key 过期瞬间的并发（proxy_cache_lock 前后）
  C. 上游故障时的可用性（proxy_cache_use_stale 前后）

缓存的价值不在「平均命中率」，而在「最坏情况下的表现」。
"""
from __future__ import annotations

import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402

random.seed(20261203)


class Cache:
    def __init__(self, ttl=60.0, lock=False, use_stale=False, stale_window=300.0):
        self.ttl = ttl
        self.lock = lock
        self.use_stale = use_stale
        self.stale_window = stale_window
        self.store = {}          # key -> (value, expire_at)
        self.origin_calls = 0
        self.stats = {"HIT": 0, "MISS": 0, "EXPIRED": 0, "STALE": 0, "ERROR": 0}

    def _origin(self, key, fail_rate=0.0):
        self.origin_calls += 1
        if random.random() < fail_rate:
            return None
        return f"v:{key}"

    def burst_get(self, key, n, now):
        """n 个请求在同一瞬间到达，且都在第一次回源完成之前检查缓存。"""
        ent = self.store.get(key)
        if ent and ent[1] > now:
            self.stats["HIT"] += n
            return 0, n

        if self.lock:
            # 只有一个请求穿透到上游，其余等待
            self.origin_calls += 1
            self.stats["MISS"] += 1
            self.stats["HIT"] += n - 1
            self.store[key] = (f"v:{key}", now + self.ttl)
            return 1, n - 1

        # 无锁：n 个请求全部穿透
        self.origin_calls += n
        self.stats["MISS"] += n
        self.store[key] = (f"v:{key}", now + self.ttl)
        return n, 0

    def get(self, key, now, fail_rate=0.0, burst_group=None):
        """burst_group 用来模拟「同一瞬间的并发请求」。"""
        ent = self.store.get(key)

        if ent and ent[1] > now:
            self.stats["HIT"] += 1
            return "HIT", ent[0]

        # 过期或不存在
        if ent:
            self.stats["EXPIRED"] += 1
        else:
            self.stats["MISS"] += 1

        # 击穿保护：同一个 key 只放一个请求去上游
        if self.lock and burst_group is not None:
            if burst_group.get(key, 0) > 0:
                burst_group[key] -= 1
                # 等到第一个请求填完缓存
                if ent:
                    self.stats["STALE"] += 1
                    return "STALE", ent[0]
                self.stats["HIT"] += 1
                return "HIT", f"v:{key}"

        val = self._origin(key, fail_rate)

        if val is None:
            # 上游失败：能不能用旧值兜底
            if self.use_stale and ent and ent[1] + self.stale_window > now:
                self.stats["STALE"] += 1
                return "STALE", ent[0]
            self.stats["ERROR"] += 1
            return "ERROR", None

        self.store[key] = (val, now + self.ttl)
        return "MISS", val


def zipf_keys(n_keys, n_req, alpha=1.2):
    """按幂律生成 key 序列：热 key 反复出现，冷 key 很久才来一次。"""
    weights = [1.0 / (i + 1) ** alpha for i in range(n_keys)]
    total = sum(weights)
    cum, acc = [], 0.0
    for w in weights:
        acc += w / total
        cum.append(acc)
    out = []
    for _ in range(n_req):
        r = random.random()
        lo, hi = 0, n_keys - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if cum[mid] < r:
                lo = mid + 1
            else:
                hi = mid
        out.append(f"/api/item/{lo}")
    return out


def run() -> bool:
    rule("proxy_cache 的三个场景")

    # ---------------------------------------------------------- A
    rule("A. 正常流量：20 个 key，2000 次请求，TTL 60s")
    keys = zipf_keys(20, 2000)
    c = Cache(ttl=60.0)
    t = 0.0
    for k in keys:
        c.get(k, t)
        t += 0.1
    total = sum(c.stats.values())
    hit_rate = c.stats["HIT"] / total
    kv("总请求", total)
    kv("命中", c.stats["HIT"])
    kv("未命中", c.stats["MISS"])
    kv("过期回源", c.stats["EXPIRED"])
    kv("命中率", f"{hit_rate * 100:.1f}%")
    kv("回源次数", c.origin_calls)

    print("\n  按 key 看：热 key 几乎全命中，冷 key 每次都回源")
    per_key = {}
    c2 = Cache(ttl=60.0)
    t = 0.0
    for k in keys:
        before = c2.stats["HIT"]
        c2.get(k, t)
        per_key.setdefault(k, [0, 0])
        per_key[k][1] += 1
        if c2.stats["HIT"] > before:
            per_key[k][0] += 1
        t += 0.1
    top = sorted(per_key.items(), key=lambda x: -x[1][1])[:5]
    table(["key", "请求数", "命中数", "命中率"],
          [[k, v[1], v[0], f"{v[0] / v[1] * 100:.0f}%"] for k, v in top])

    # ---------------------------------------------------------- B
    rule("B. 击穿：热点 key 刚过期，200 个请求同时到达")
    rows = []
    for lock in (False, True):
        c = Cache(ttl=60.0, lock=lock)
        c.get("/hot", 0.0)                       # 先填充
        c.store["/hot"] = ("v:/hot", 10.0)       # 手工让它过期
        before = c.origin_calls
        up, hit = c.burst_get("/hot", 200, 20.0)
        rows.append(["proxy_cache_lock on" if lock else "默认（无锁）", up, hit])
    table(["配置", "回源次数", "命中"], rows, aligns=["l", "r", "r"])

    # ---------------------------------------------------------- C
    rule("C. 上游 30% 失败：2000 次请求，缓存里有旧值")
    rows2 = []
    for stale in (False, True):
        c = Cache(ttl=5.0, use_stale=stale, stale_window=300.0)
        t = 0.0
        err = 0
        for k in keys[:2000]:
            st, _ = c.get(k, t, fail_rate=0.30)
            if st == "ERROR":
                err += 1
            t += 0.1
        avail = 1 - err / 2000
        rows2.append(["use_stale on" if stale else "默认（不用旧值）",
                      err, f"{avail * 100:.1f}%"])
    table(["配置", "5xx 次数", "可用率"], rows2, aligns=["l", "r", "r"])

    rule("三个结论")
    print("  · 命中率是「key 分布」的函数，不是「配置」的函数。")
    print("    热 key 命中率接近 100%，冷 key 接近 0，平均值掩盖了这个差别。")
    print("  · 击穿的本质是「同一个 key 的并发未命中」。proxy_cache_lock 把它")
    print("    从 N 次回源压到 1 次，代价是其余 N-1 个请求要等。")
    print("  · use_stale 不提高命中率，它提高「上游故障时的可用率」——")
    print("    用旧数据换 200，这是缓存最值钱的地方。")

    rule("验收")
    checks = [
        ("正常流量命中率 > 80%", hit_rate > 0.80),
        ("无锁时 200 并发全部回源", rows[0][1] >= 190),
        ("有锁时只回源 1 次", rows[1][1] <= 2),
        ("use_stale 显著降低 5xx", rows2[1][1] < rows2[0][1] * 0.2),
        ("use_stale 可用率 > 99%", float(rows2[1][2].rstrip("%")) > 99),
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
