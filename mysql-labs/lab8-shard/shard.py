#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验八：分片路由与扩容迁移量

对应第 23 章。对比四种分片算法在「4 库扩到 5 库」时的代价：
1. 取模            —— 扩容要重算几乎所有键
2. 一致性哈希      —— 只迁移相邻一段
3. 范围分片        —— 迁移一个区间，但写入有热点
4. 预分片（64 片） —— 迁移整片，不重算路由

另外算两件事：分布均匀度、无分片键查询要打几个分片。
"""
import hashlib
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import bad, kv, ok, rule, table  # noqa: E402

N_KEYS = 200_000
OLD_NODES = 4
NEW_NODES = 5
VIRTUAL = 160          # 一致性哈希的虚拟节点数
PRESHARD = 64          # 预分片数


# ================================================================== 路由
def route_mod(key: int, n: int) -> int:
    return key % n


class ConsistentHash:
    def __init__(self, nodes: int, virtual: int = VIRTUAL):
        self.ring = []          # [(hash, node)]
        self.virtual = virtual
        for n in range(nodes):
            for v in range(virtual):
                h = int(hashlib.md5(f"node{n}-{v}".encode()).hexdigest()[:8], 16)
                self.ring.append((h, n))
        self.ring.sort()

    def route(self, key: int) -> int:
        h = int(hashlib.md5(str(key).encode()).hexdigest()[:8], 16)
        lo, hi = 0, len(self.ring)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.ring[mid][0] < h:
                lo = mid + 1
            else:
                hi = mid
        return self.ring[lo % len(self.ring)][1]


def route_range(key: int, n: int, total: int = N_KEYS) -> int:
    """按 key 范围均分（初始状态）。"""
    return min(n - 1, key * n // total)


def route_range_expanded(key: int, total: int = N_KEYS) -> int:
    """范围分片扩容：**只分裂最后一个区间**，不重划所有边界。

    这是真实做法：新增一个库，把最热（或最大）的区间对半分。
    如果重划所有边界（等分成 5 份），会搬走 50% 的数据。
    """
    last_start = total * (OLD_NODES - 1) // OLD_NODES
    mid = (last_start + total) // 2
    if key >= mid:
        return OLD_NODES          # 新库接管后半段
    return route_range(key, OLD_NODES, total)


def shard_table(n: int, moved_to_new: int = 0) -> list[int]:
    """片号 → 库号的映射表。

    初始：64 片按范围均分给 n 个库。
    扩容：**只把最后 moved_to_new 片划给新库，其他片一个都不动**。
    这正是预分片的核心 —— 映射表可以任意改，不需要算术公式。
    """
    base = [min(n - 1, sh * n // PRESHARD) for sh in range(PRESHARD)]
    for sh in range(PRESHARD - moved_to_new, PRESHARD):
        base[sh] = n
    return base


def route_preshard(key: int, table: list[int]) -> int:
    return table[key % PRESHARD]


# ================================================================== 对比
def migration(name: str, route_old, route_new) -> dict:
    moved = 0
    affected_old = set()
    affected_new = set()
    for k in range(N_KEYS):
        a, b = route_old(k), route_new(k)
        if a != b:
            moved += 1
            affected_old.add(a)
            affected_new.add(b)
    return {
        "name": name,
        "moved": moved,
        "pct": moved / N_KEYS,
        "src": len(affected_old),
        "dst": len(affected_new),
    }


def balance(route, n: int) -> tuple[float, int]:
    c = Counter(route(k) for k in range(N_KEYS))
    vals = [c.get(i, 0) for i in range(n)]
    avg = sum(vals) / n
    return max(vals) / avg if avg else 0, min(vals)


def main() -> int:
    rule("实验八：分片路由与扩容迁移量")
    print(f"  {N_KEYS:,} 个键，{OLD_NODES} 个库扩到 {NEW_NODES} 个库")
    print(f"  预分片数 {PRESHARD}，一致性哈希虚拟节点 {VIRTUAL}\n")

    ch_old = ConsistentHash(OLD_NODES)
    ch_new = ConsistentHash(NEW_NODES)
    TBL_OLD = shard_table(OLD_NODES)
    # 新库接走 13 片（64/5 向上取整），其余 51 片原地不动
    TBL_NEW = shard_table(OLD_NODES, moved_to_new=PRESHARD // NEW_NODES + 1)

    cases = [
        migration("取模 (key % N)",
                  lambda k: route_mod(k, OLD_NODES),
                  lambda k: route_mod(k, NEW_NODES)),
        migration("一致性哈希",
                  ch_old.route, ch_new.route),
        migration("范围分片（只裂最后一个区间）",
                  lambda k: route_range(k, OLD_NODES),
                  route_range_expanded),
        migration(f"预分片 ({PRESHARD} 片，搬整片)",
                  lambda k: route_preshard(k, TBL_OLD),
                  lambda k: route_preshard(k, TBL_NEW)),
    ]

    rule("① 扩容时要搬多少数据")
    table(["分片算法", "迁移键数", "占比", "涉及源库", "涉及目标库", "是否需逐键重算"],
          [[c["name"], f'{c["moved"]:,}', f'{c["pct"] * 100:.1f}%',
            c["src"], c["dst"],
            "是" if c["name"].startswith("取模") or c["name"] == "一致性哈希" else "否"]
           for c in cases],
          aligns=["l", "r", "r", "r", "r", "r"])

    print()
    best = min(cases, key=lambda c: c["moved"])
    worst = max(cases, key=lambda c: c["moved"])
    kv("最少迁移", f'{best["name"]} → {best["pct"] * 100:.1f}%')
    kv("最多迁移", f'{worst["name"]} → {worst["pct"] * 100:.1f}%')
    kv("差距", f'{worst["moved"] / max(1, best["moved"]):.1f}×')

    rule("② 分布均匀度（4 个库时）")
    rows = []
    for name, route in [
        ("取模", lambda k: route_mod(k, OLD_NODES)),
        ("一致性哈希", ch_old.route),
        ("范围分片", lambda k: route_range(k, OLD_NODES)),
        ("预分片", lambda k: route_preshard(k, TBL_OLD)),
    ]:
        ratio, mn = balance(route, OLD_NODES)
        rows.append([name, f"{ratio:.3f}", f"{mn:,}",
                     "均匀" if ratio < 1.10 else "有偏斜"])
    table(["算法", "最热/平均", "最冷库键数", "评价"], rows,
          aligns=["l", "r", "r", "l"])

    rule("③ 写入热点（自增 ID 场景）")
    print("  假设新数据的主键单调递增（自增），看新增 10 万个键落在哪些库：")
    rows = []
    for name, route in [
        ("取模", lambda k: route_mod(k, OLD_NODES)),
        ("一致性哈希", ch_old.route),
        ("范围分片", lambda k: route_range(k, OLD_NODES)),
        ("预分片", lambda k: route_preshard(k, TBL_OLD)),
    ]:
        c = Counter(route(k) for k in range(N_KEYS, N_KEYS + 100_000))
        vals = [c.get(i, 0) for i in range(OLD_NODES)]
        hottest = max(vals) / sum(vals) if sum(vals) else 0
        rows.append([name, f"{hottest * 100:.1f}%",
                     "⚠ 单库承压" if hottest > 0.6 else "分散"])
    table(["算法", "最热库占比", "评价"], rows, aligns=["l", "r", "l"])

    rule("④ 无分片键查询要打几个分片")
    print("  `WHERE order_no = ?` 这类不带分片键的查询，必须广播：")
    table(["分片数", "每次查询的分片数", "放大倍数"], [
        [4, 4, "4×"], [8, 8, "8×"], [64, 64, "64×"], [256, 256, "256×"],
    ], aligns=["r", "r", "r"])
    print("\n  这就是为什么分片数不能太多 —— 每个广播查询都乘以分片数。")
    print("  64 片是常见上限，再往上就要建映射表或上搜索引擎。")

    rule("验收")
    checks = [
        ("取模扩容迁移超过 70%", cases[0]["pct"] > 0.70),
        ("一致性哈希迁移约 1/N（15%~30%）", 0.15 < cases[1]["pct"] < 0.30),
        ("范围分片只裂一个区间，迁移约 1/(2N)（10%~20%）",
         0.10 < cases[2]["pct"] < 0.20),
        ("取模的迁移量至少是一致性哈希的 3 倍",
         cases[0]["moved"] > cases[1]["moved"] * 3),
        ("预分片迁移约 1/N（15%~30%）", 0.15 < cases[3]["pct"] < 0.30),
        ("范围分片有写入热点",
         Counter(route_range(k, OLD_NODES)
                 for k in range(N_KEYS, N_KEYS + 100_000)).most_common(1)[0][1]
         > 60_000),
        ("预分片只搬整片，迁移量约 1/N（15%~30%）",
         0.15 < cases[3]["pct"] < 0.30),
    ]
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")

    rule("结论")
    print("  · 取模的问题是「N 一变，几乎全部重算」—— 80% 的数据要搬家。")
    print("  · 一致性哈希搬 1/N；范围分片只裂一个区间，搬 1/(2N)，更少。")
    print("    但如果重划所有边界（等分成 N+1 份），就要搬 50%。")
    print("  · 预分片的价值不是「搬得少」，而是「搬的是整片，不用逐键重算」，")
    print("    可以一片一片在线迁，随时暂停。这是工程上最重要的性质。")
    print("  · 分片数越多，广播查询越贵。64 片是个平衡点。")
    print("  · 所以：分片数一次定够（32/64），扩容只搬片，不改算法。")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
