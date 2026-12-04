#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验四：锁、等待图与死锁检测

对应第 9、10 章。两部分：
A. 锁范围推演 —— 给定 WHERE 条件，算出锁住哪些区间，哪些插入会阻塞
B. 死锁检测 —— 实现等待图 + 环检测，复现四种死锁模式
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import bad, kv, ok, rule, table  # noqa: E402

KEYS = [0, 5, 10, 15, 20, 25]      # 第 9.1 节的主键表


# ================================================================== A. 锁范围
def gaps(keys: list[int]) -> list[tuple]:
    """主键索引上的所有间隙。"""
    out = [(None, keys[0])]
    for a, b in zip(keys, keys[1:]):
        out.append((a, b))
    out.append((keys[-1], None))
    return out


def lock_range(pred: str) -> tuple[list[tuple], list[int]]:
    """给定条件，返回 (被锁的间隙, 被锁的记录)。

    规则：范围查询会锁住「扫描过的所有记录及其前面的间隙」。
    这是第 9.5 节那张表的算法化版本。
    """
    gs = gaps(KEYS)
    locked_gaps, locked_recs = [], []

    if pred.startswith("="):
        v = int(pred[1:])
        if v in KEYS:
            # 唯一索引等值命中：只有记录锁，没有间隙锁
            locked_recs = [v]
        else:
            # 不命中：只锁那个间隙
            for lo, hi in gs:
                if (lo is None or lo < v) and (hi is None or v < hi):
                    locked_gaps = [(lo, hi)]
                    break
        return locked_gaps, locked_recs

    if pred.startswith(">="):
        v = int(pred[2:])
        for i, (lo, hi) in enumerate(gs):
            if hi is not None and hi >= v:
                locked_gaps.append((lo, hi))
                if hi in KEYS:
                    locked_recs.append(hi)
        return locked_gaps, locked_recs

    if pred.startswith(">"):
        v = int(pred[1:])
        for lo, hi in gs:
            if hi is not None and hi > v:
                locked_gaps.append((lo, hi))
                if hi in KEYS:
                    locked_recs.append(hi)
        return locked_gaps, locked_recs

    if pred.startswith("<="):
        v = int(pred[2:])
        for lo, hi in gs:
            if lo is None or lo < v:
                locked_gaps.append((lo, hi))
            if hi is not None and hi == v:
                locked_recs.append(hi)
        return locked_gaps, locked_recs

    if pred.startswith("<"):
        v = int(pred[1:])
        for lo, hi in gs:
            if lo is None or lo < v:
                locked_gaps.append((lo, hi))
        return locked_gaps, locked_recs

    if pred.upper().startswith("BETWEEN"):
        _, a, _, b = pred.split()
        a, b = int(a), int(b)
        for lo, hi in gs:
            if (lo is None or lo < b) and (hi is None or hi > a):
                locked_gaps.append((lo, hi))
                if hi is not None and a <= hi <= b:
                    locked_recs.append(hi)
        return locked_gaps, locked_recs

    if pred.upper().startswith("IN"):
        vals = [int(x) for x in pred[pred.index("(") + 1:pred.index(")")].split(",")]
        for v in vals:
            g, r = lock_range("=" + str(v))
            locked_gaps += g
            locked_recs += r
        return locked_gaps, locked_recs

    raise ValueError(f"不支持的条件: {pred}")


def blocks_insert(gap_list: list[tuple], key: int) -> bool:
    for lo, hi in gap_list:
        if (lo is None or lo < key) and (hi is None or key < hi):
            return True
    return False


def part_a() -> list[tuple[str, bool]]:
    rule("A. 锁范围推演（主键索引 0,5,10,15,20,25）")
    print("  规则：范围查询锁住「扫描过的所有记录及其前面的间隙」。\n")

    preds = ["=5", "=7", ">=10", ">10", "<=10", "<10",
             "BETWEEN 5 AND 15", "IN(5,10)"]
    rows, checks = [], []
    for p in preds:
        g, r = lock_range(p)
        gtxt = ", ".join(f"({'-∞' if lo is None else lo},"
                         f"{'+∞' if hi is None else hi})" for lo, hi in g) or "—"
        rtxt = ", ".join(map(str, r)) or "—"
        blocked = [k for k in (3, 7, 8, 12, 17, 22, 30) if blocks_insert(g, k)]
        rows.append([p, gtxt, rtxt,
                     ", ".join(map(str, blocked)) or "都能插"])
    table(["WHERE 条件", "锁住的间隙", "锁住的记录", "被阻塞的插入"], rows,
          aligns=["l", "l", "l", "l"])

    print()
    print("  两个容易踩的点：")
    print("    · >= 10 锁 (5,10]，插入 8 会阻塞；> 10 不锁 (5,10]，插入 8 不阻塞")
    print("    · =7 不命中任何记录，但锁住 (5,10)，插入 6~9 全部阻塞")

    checks.append(("=5 只锁记录不锁间隙", lock_range("=5")[0] == []))
    checks.append(("=7 只锁间隙 (5,10)",
                   lock_range("=7")[0] == [(5, 10)] and lock_range("=7")[1] == []))
    checks.append((">=10 会锁 (5,10]", (5, 10) in lock_range(">=10")[0]))
    checks.append((">10 不锁 (5,10]", (5, 10) not in lock_range(">10")[0]))
    checks.append((">=10 阻塞插入 8", blocks_insert(lock_range(">=10")[0], 8)))
    checks.append((">10 不阻塞插入 8", not blocks_insert(lock_range(">10")[0], 8)))
    checks.append(("=7 阻塞插入 8", blocks_insert(lock_range("=7")[0], 8)))
    return checks


# ================================================================== B. 死锁
class LockMgr:
    """极简锁管理器：记录锁 + 间隙锁 + 等待图 + 环检测。"""

    def __init__(self):
        self.held: dict[int, list[tuple]] = {}      # tid -> [(kind, res, mode)]
        self.waiting: dict[int, tuple] = {}         # tid -> (kind, res, mode)
        self.waits_for: dict[int, set[int]] = {}    # tid -> 它在等谁
        self.events: list[str] = []

    # -------------------------------------------------- 冲突判定
    def _conflict(self, a: tuple, b: tuple) -> bool:
        (ka, ra, ma), (kb, rb, mb) = a, b
        if ka == "REC" and kb == "REC":
            if ra != rb:
                return False
            return not (ma == "S" and mb == "S")
        if ka == "GAP" and kb == "GAP":
            # 间隙锁之间永远不冲突 —— 这是 InnoDB 的真实行为
            return False
        if ka == "GAP" and kb == "REC":
            lo, hi = ra
            return (lo is None or lo < rb) and (hi is None or rb < hi)
        if ka == "REC" and kb == "GAP":
            lo, hi = rb
            return (lo is None or lo < ra) and (hi is None or ra < hi)
        return False

    def _holders(self, tid: int) -> set[int]:
        return {t for t in self.held if t != tid}

    # -------------------------------------------------- 加锁
    def acquire(self, tid: int, kind: str, res, mode: str = "X") -> bool:
        req = (kind, res, mode)
        self.held.setdefault(tid, [])

        blockers = set()
        for other in self._holders(tid):
            for lk in self.held[other]:
                if self._conflict(req, lk):
                    blockers.add(other)

        if not blockers:
            self.held[tid].append(req)
            self.waiting.pop(tid, None)
            self.waits_for.pop(tid, None)
            self.events.append(
                f"T{tid} 获得 {kind}{res if kind=='REC' else res} ({mode})")
            return True

        self.waiting[tid] = req
        self.waits_for[tid] = blockers
        self.events.append(f"T{tid} 等待 {kind}{res} —— 被 "
                           f"{', '.join('T'+str(b) for b in sorted(blockers))} 挡住")
        return False

    def release(self, tid: int) -> None:
        self.held.pop(tid, None)
        self.waiting.pop(tid, None)
        self.waits_for.pop(tid, None)

    # -------------------------------------------------- 环检测
    def find_cycle(self) -> list[int] | None:
        color = {t: 0 for t in self.waits_for}      # 0 白 1 灰 2 黑
        stack: list[int] = []

        def dfs(u: int) -> list[int] | None:
            color[u] = 1
            stack.append(u)
            for v in self.waits_for.get(u, ()):
                c = color.get(v, 0)
                if c == 1:                       # 遇到灰色节点 → 有环
                    return stack[stack.index(v):]
                if c == 0:
                    found = dfs(v)
                    if found:
                        return found
            stack.pop()
            color[u] = 2
            return None

        for t in list(self.waits_for):
            if color.get(t, 0) == 0:
                c = dfs(t)
                if c:
                    return c
        return None


def scenario(name: str, steps: list[tuple], expect_deadlock: bool) -> tuple[str, bool]:
    print(f"\n  ── {name} ──")
    m = LockMgr()
    dead = None
    for step in steps:
        op, tid, kind, res = step
        if op == "lock":
            okk = m.acquire(tid, kind, res)
            if not okk:
                dead = m.find_cycle()
                if dead:
                    break
        elif op == "unlock":
            m.release(tid)
            m.events.append(f"T{tid} 提交，释放所有锁")
    for e in m.events:
        print(f"    {e}")
    if dead:
        print(f"    → 检测到环: {' → '.join('T'+str(t) for t in dead)} → 回滚 T{dead[-1]}")
    else:
        print("    → 无死锁")
    return f"{name}：{'有' if dead else '无'}死锁", (dead is not None) == expect_deadlock


def part_b() -> list[tuple[str, bool]]:
    rule("B. 死锁检测（等待图 + 环检测）")
    checks = []

    checks.append(scenario("模式一：相反顺序更新两行", [
        ("lock", 1, "REC", 100), ("lock", 2, "REC", 200),
        ("lock", 1, "REC", 200), ("lock", 2, "REC", 100),
    ], True))

    checks.append(scenario("模式二：相同顺序（先 100 后 200）", [
        ("lock", 1, "REC", 100), ("lock", 2, "REC", 100),   # T2 排队
        ("lock", 1, "REC", 200),                            # T1 继续按序加锁
        ("unlock", 1, None, None),                          # T1 提交
        ("lock", 2, "REC", 100),                            # T2 才拿到
        ("lock", 2, "REC", 200),
    ], False))

    checks.append(scenario("模式三：间隙锁重叠", [
        ("lock", 1, "GAP", (5, 10)),
        ("lock", 2, "GAP", (5, 15)),      # 间隙锁互不冲突，都成功
        ("lock", 1, "REC", 8),            # 要插入 8，被 T2 的 (5,15) 挡
        ("lock", 2, "REC", 12),           # 要插入 12，被 T1 的 (5,10) 挡？不在范围内
    ], False))

    checks.append(scenario("模式四：无索引导致全表锁", [
        ("lock", 1, "GAP", (None, None)),  # 全表所有间隙
        ("lock", 2, "REC", 7),
        ("lock", 2, "REC", 17),
    ], False))

    print("\n  注意模式三和模式四都没有形成环 —— 但它们都是「严重阻塞」。")
    print("  死锁只是阻塞的一种极端情况，大量场景是「长等待」而不是「死锁」。")
    return checks


def main() -> int:
    rule("实验四：锁、等待图与死锁检测")
    checks = part_a() + part_b()

    rule("验收")
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")

    rule("结论")
    print("  · 锁范围 = 「扫描过的记录 + 它们前面的间隙」，>= 和 > 差一个间隙。")
    print("  · 唯一索引等值命中只有记录锁；不命中只有间隙锁。")
    print("  · 间隙锁之间互不冲突 —— 这是很多人推演错的地方。")
    print("  · 死锁的根因永远是等待图里有环，也就是加锁顺序不一致。")
    print("  · 没有索引的 UPDATE 会锁住所有间隙，效果等同锁表。")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
