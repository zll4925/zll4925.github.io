#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mysql-labs 公共内核：终端输出工具 + 一个够用的 B+ 树页模拟器。

设计原则：
1. 零第三方依赖，只用标准库；
2. 所有"常量"都写成可解释的函数，方便对照书里的公式；
3. 模拟器的目标是"复现现象"，不是"复刻 InnoDB 源码"。
"""
from __future__ import annotations

import math


# ----------------------------------------------------------------- 输出工具
def rule(title: str = "", width: int = 74) -> None:
    if title:
        pad = max(0, width - len(title) - 3)
        print("\n" + "─" * 2 + f" {title} " + "─" * pad)
    else:
        print("\n" + "─" * width)


def _w(s) -> int:
    """中文按 2 字符宽计算。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s))


def table(headers, rows, aligns=None) -> None:
    cells = [[str(c) for c in r] for r in rows]
    widths = [_w(h) for h in headers]
    for r in cells:
        for i, c in enumerate(r):
            if i < len(widths):
                widths[i] = max(widths[i], _w(c))

    def line(r, sep=" │ "):
        out = []
        for i, c in enumerate(r):
            pad = widths[i] - _w(c)
            if aligns and i < len(aligns) and aligns[i] == "r":
                out.append(" " * pad + c)
            else:
                out.append(c + " " * pad)
        return sep.join(out).rstrip()

    print(line(headers))
    print("─" * (sum(widths) + 3 * (len(widths) - 1)))
    for r in cells:
        print(line(r))


def kv(label: str, value, note: str = "") -> None:
    tail = f"  {note}" if note else ""
    print(f"  {label:<26} {value}{tail}")


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def bad(msg: str) -> None:
    print(f"  [FAIL] {msg}")


def warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


# ----------------------------------------------------------------- 页与行
PAGE_SIZE = 16 * 1024          # 16KB，InnoDB 默认
PAGE_OVERHEAD = 200            # 页头 + 页目录 + 空闲空间的固定开销


def rows_per_page(row_size: int) -> int:
    """一页能放多少行（按行大小估算，不含填充率）。"""
    return max(1, (PAGE_SIZE - PAGE_OVERHEAD) // row_size)


def fanout(key_size: int, ptr_size: int = 6) -> int:
    """非叶子节点的扇出：一页能放多少个 (key, page_no)。"""
    return max(2, (PAGE_SIZE - PAGE_OVERHEAD) // (key_size + ptr_size))


def tree_height(leaf_pages: int, fan: int) -> int:
    """B+ 树高度（含叶子层）。"""
    h, n = 1, leaf_pages
    while n > 1:
        n = math.ceil(n / fan)
        h += 1
    return h


# ----------------------------------------------------------------- B+ 树模拟
class Leaf:
    __slots__ = ("keys", "next")

    def __init__(self):
        self.keys: list = []
        self.next: Leaf | None = None


class BPlusTree:
    """只模拟叶子层分裂，内部节点按扇出算页数。

    分裂策略刻意区分两种情况，这是本模拟器的核心：
    - 尾部追加（自增主键）：左页保持满，新页只放新记录 → 填充率接近 100%
    - 中间插入（随机主键）：50/50 分裂 → 填充率趋近 ln2 ≈ 69%
    """

    def __init__(self, leaf_cap: int, key_size: int = 8):
        self.cap = leaf_cap
        self.key_size = key_size
        self.leaves: list[Leaf] = [Leaf()]
        self.splits = 0
        self.moves = 0          # 分裂时移动的记录数
        self.inserts = 0

    # -------------------------------------------------- 插入
    def insert(self, key) -> None:
        self.inserts += 1
        last = self.leaves[-1]

        # 尾部追加：不动老页
        if not last.keys or key > last.keys[-1]:
            if len(last.keys) >= self.cap:
                nl = Leaf()
                nl.keys.append(key)
                last.next = nl
                self.leaves.append(nl)
                self.splits += 1
            else:
                last.keys.append(key)
            return

        # 找目标页
        idx = self._find_leaf(key)
        leaf = self.leaves[idx]
        if len(leaf.keys) < self.cap:
            self._insort(leaf.keys, key)
            return

        # 中间插入且页满 → 50/50 分裂
        self._insort(leaf.keys, key)
        mid = len(leaf.keys) // 2
        right = Leaf()
        right.keys = leaf.keys[mid:]
        self.moves += len(right.keys)
        leaf.keys = leaf.keys[:mid]
        right.next = leaf.next
        leaf.next = right
        self.leaves.insert(idx + 1, right)
        self.splits += 1

    def _find_leaf(self, key) -> int:
        lo, hi = 0, len(self.leaves) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if self.leaves[mid].keys and key > self.leaves[mid].keys[-1]:
                lo = mid + 1
            else:
                hi = mid
        return lo

    @staticmethod
    def _insort(lst, key) -> None:
        lo, hi = 0, len(lst)
        while lo < hi:
            mid = (lo + hi) // 2
            if lst[mid] < key:
                lo = mid + 1
            else:
                hi = mid
        lst.insert(lo, key)

    # -------------------------------------------------- 统计
    @property
    def leaf_pages(self) -> int:
        return len(self.leaves)

    @property
    def fill_rate(self) -> float:
        if not self.leaves:
            return 0.0
        return self.inserts / (len(self.leaves) * self.cap)

    def total_pages(self) -> int:
        fan = fanout(self.key_size)
        n = self.leaf_pages
        total = n
        while n > 1:
            n = math.ceil(n / fan)
            total += n
        return total

    def stats(self) -> dict:
        return {
            "rows": self.inserts,
            "leaf_pages": self.leaf_pages,
            "fill": self.fill_rate,
            "splits": self.splits,
            "moves": self.moves,
            "height": tree_height(self.leaf_pages, fanout(self.key_size)),
            "total_pages": self.total_pages(),
        }


# ----------------------------------------------------------------- 键生成
def auto_inc_keys(n: int, start: int = 1):
    """自增主键：严格递增。"""
    for i in range(n):
        yield start + i


def random_keys(n: int, seed: int = 42, space: int = 10 ** 12):
    """随机主键：模拟 UUID 的散列分布（近似均匀）。"""
    import random
    rng = random.Random(seed)
    for _ in range(n):
        yield rng.randrange(space)


def ordered_uuid_keys(n: int, seed: int = 42):
    """有序 UUID（v7/ULID 风格）：高 48 位是时间戳，低 80 位随机。

    表现介于"完全顺序"和"完全随机"之间：同一毫秒内乱序，跨毫秒有序。
    """
    import random
    rng = random.Random(seed)
    per_ms = 4                      # 假设每毫秒 4 条
    for i in range(n):
        ts = i // per_ms
        yield (ts << 20) + rng.randrange(1 << 20)
