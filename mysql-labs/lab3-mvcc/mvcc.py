#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验三：MVCC 版本链与 Read View

对应第 8 章。用 150 行实现 InnoDB 的可见性判断，然后跑四个场景：
1. RR 下两次读结果相同（可重复读）
2. RC 下两次读结果不同（不可重复读）
3. 读不到自己未提交的修改？—— 不，读得到（creator_trx_id 规则）
4. 长事务让 history list 暴涨

重点不是"实现一个 MVCC"，而是**把六条可见性规则变成可断言的代码**。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import bad, kv, ok, rule, table  # noqa: E402


# ------------------------------------------------------------------ 版本链
class Version:
    """一个行版本。对应 InnoDB 里 undo log 中的一条记录。"""
    __slots__ = ("trx_id", "value", "deleted")

    def __init__(self, trx_id: int, value, deleted: bool = False):
        self.trx_id = trx_id
        self.value = value
        self.deleted = deleted

    def __repr__(self):
        return f"v(trx={self.trx_id}, val={self.value!r}{', DEL' if self.deleted else ''})"


class Row:
    """一行数据。versions[0] 是最新版本（链头），往后越旧。"""

    def __init__(self, value, trx_id: int = 0):
        self.versions: list[Version] = [Version(trx_id, value)]

    def chain(self) -> str:
        return " → ".join(repr(v) for v in self.versions)

    def latest(self) -> Version:
        return self.versions[0]


# ------------------------------------------------------------------ Read View
class ReadView:
    """四个字段，六条规则。第 8.3 节逐条对应。"""

    def __init__(self, m_ids: list[int], max_trx_id: int, creator: int):
        self.m_ids = set(m_ids)
        self.min_trx_id = min(m_ids) if m_ids else max_trx_id
        self.max_trx_id = max_trx_id
        self.creator = creator

    def __repr__(self):
        return (f"ReadView(m_ids={sorted(self.m_ids)}, min={self.min_trx_id}, "
                f"max={self.max_trx_id}, creator={self.creator})")

    def visible(self, trx_id: int) -> bool:
        # 规则 1：自己改的，永远可见
        if trx_id == self.creator:
            return True
        # 规则 2：在我开始之前就提交了
        if trx_id < self.min_trx_id:
            return True
        # 规则 3：在我之后才开始的事务
        if trx_id >= self.max_trx_id:
            return False
        # 规则 4：在活跃列表里 → 不可见；否则已提交 → 可见
        return trx_id not in self.m_ids


# ------------------------------------------------------------------ 引擎
class Engine:
    def __init__(self):
        self.next_trx_id = 100
        self.active: set[int] = set()      # 未提交的事务
        self.rows: dict[int, Row] = {}
        self.history: list[int] = []       # 待 purge 的版本数（history list）
        self.log: list[str] = []

    # -------------------------------------------------- 事务
    def begin(self) -> int:
        tid = self.next_trx_id
        self.next_trx_id += 1
        self.active.add(tid)
        return tid

    def commit(self, tid: int) -> None:
        self.active.discard(tid)

    def make_view(self, creator: int) -> ReadView:
        return ReadView(sorted(self.active), self.next_trx_id, creator)

    # -------------------------------------------------- 写
    def update(self, tid: int, key: int, value) -> None:
        row = self.rows.setdefault(key, Row(None, 0))
        # 旧版本进 undo 链
        row.versions.insert(0, Version(tid, value))
        self.history.append(1)

    def delete(self, tid: int, key: int) -> None:
        row = self.rows.get(key)
        if row:
            row.versions.insert(0, Version(tid, None, deleted=True))
            self.history.append(1)

    # -------------------------------------------------- 读
    def read(self, key: int, view: ReadView, trace: bool = False) -> object:
        row = self.rows.get(key)
        if not row:
            return None
        steps = []
        for v in row.versions:
            vis = view.visible(v.trx_id)
            steps.append((v, vis))
            if vis:
                if trace:
                    self.log.extend(self._fmt_steps(steps))
                return None if v.deleted else v.value
        if trace:
            self.log.extend(self._fmt_steps(steps))
        return None       # 链上没有一个可见 → 这行"不存在"

    @staticmethod
    def _fmt_steps(steps) -> list[str]:
        out = []
        for v, vis in steps:
            mark = "可见 ✓" if vis else "不可见 ✗"
            out.append(f"      {v!r:<40} {mark}")
        return out


# ------------------------------------------------------------------ 场景
def scenario_rr_vs_rc() -> list[tuple[str, bool]]:
    rule("场景一：RR 与 RC 的唯一区别")
    print("  T1 开启事务 → 读一次 → T2 改并提交 → T1 再读一次\n")

    results = []
    for iso in ("RR", "RC"):
        e = Engine()
        e.rows[1] = Row(100, trx_id=50)          # 初始值，trx 50 已提交

        t1 = e.begin()                            # 100
        view_first = e.make_view(t1)
        v1 = e.read(1, view_first)

        t2 = e.begin()                            # 101
        e.update(t2, 1, 200)
        e.commit(t2)

        view_second = view_first if iso == "RR" else e.make_view(t1)
        v2 = e.read(1, view_second)

        print(f"  ── {iso} ──")
        print(f"    版本链: {e.rows[1].chain()}")
        print(f"    第一次 View: {view_first}")
        print(f"    第一次读: {v1}")
        print(f"    第二次 View: {view_second}")
        print(f"    第二次读: {v2}")
        print()
        results.append((f"{iso} 下两次读{'相同' if iso == 'RR' else '不同'}",
                        (v1 == v2) if iso == "RR" else (v1 != v2)))
        results.append((f"{iso} 第一次读到 100", v1 == 100))
        results.append((f"{iso} 第二次读到 {100 if iso == 'RR' else 200}",
                        v2 == (100 if iso == "RR" else 200)))
    return results


def scenario_own_write() -> list[tuple[str, bool]]:
    rule("场景二：读得到自己没提交的修改")
    e = Engine()
    e.rows[1] = Row(100, trx_id=50)
    t1 = e.begin()
    view = e.make_view(t1)

    print(f"  初始: {e.rows[1].chain()}")
    print(f"  T1({t1}) 修改为 300（未提交）")
    e.update(t1, 1, 300)

    print(f"  修改后: {e.rows[1].chain()}")
    v = e.read(1, view, trace=True)
    print("\n  可见性推演：")
    for line in e.log:
        print(line)
    print(f"\n  T1 读到: {v}  ← creator_trx_id 规则：自己改的自己看得见")
    return [("自己未提交的修改可见", v == 300)]


def scenario_invisible_row() -> list[tuple[str, bool]]:
    rule("场景三：一行可能「逻辑上不存在」")
    e = Engine()
    e.rows[1] = Row(100, trx_id=50)

    t1 = e.begin()
    view = e.make_view(t1)
    print(f"  T1({t1}) View: {view}")
    print(f"  T1 读到: {e.read(1, view)}")

    # T2 删除并提交
    t2 = e.begin()
    e.delete(t2, 1)
    e.commit(t2)
    print(f"  T2({t2}) 删除并提交")
    print(f"  版本链: {e.rows[1].chain()}")

    v = e.read(1, view, trace=True)
    print("\n  可见性推演：")
    for line in e.log:
        print(line)
    print(f"\n  T1 再读: {v}  ← 删除版本不可见，退回旧版本")
    print("  物理上这行还在页里（所以 DELETE 后文件不变大），")
    print("  但对 T1 来说它「不存在」。")
    return [("删除后 T1 仍读到旧值", v == 100)]


def scenario_long_trx() -> list[tuple[str, bool]]:
    rule("场景四：长事务让 history list 暴涨")
    e = Engine()
    e.rows[1] = Row(0, trx_id=50)

    t_long = e.begin()                       # 长事务，一直不提交
    _ = e.make_view(t_long)                  # 它的 View 会挡住 purge

    # 之后有 5000 个短事务不停更新同一行
    for i in range(5000):
        t = e.begin()
        e.update(t, 1, i)
        e.commit(t)

    print(f"  1 个长事务 + 5000 个短事务更新同一行")
    kv("版本链长度", f"{len(e.rows[1].versions):,}",
       "长事务的 View 让旧版本都不能回收")
    kv("history list length", f"{len(e.history):,}",
       "实际 InnoDB 里这个值超过百万就是事故")

    # 长事务提交后
    e.commit(t_long)
    print("\n  长事务提交后，purge 线程才能回收旧版本。")
    print("  但回收本身也要时间 —— 这期间所有读都要沿长链找可见版本。")

    return [
        ("版本链长度等于短事务数", len(e.rows[1].versions) >= 5000),
        ("history list 同步增长", len(e.history) >= 5000),
    ]


def scenario_phantom() -> list[tuple[str, bool]]:
    rule("场景五：快照读不幻读，当前读会")
    e = Engine()
    e.rows[1] = Row(100, trx_id=50)

    t1 = e.begin()
    view = e.make_view(t1)
    before = [k for k in (1, 2, 3) if e.read(k, view) is not None]
    print(f"  T1({t1}) 第一次范围读: 可见的行 {before}")

    t2 = e.begin()
    e.update(t2, 2, 999)          # 插入 id=2
    e.commit(t2)
    print(f"  T2({t2}) 插入 id=2 并提交")

    after = [k for k in (1, 2, 3) if e.read(k, view) is not None]
    print(f"  T1 第二次范围读（快照）: 可见的行 {after}")

    # 当前读：直接看最新版本，不看 View
    latest = [k for k in (1, 2, 3)
              if k in e.rows and not e.rows[k].latest().deleted]
    print(f"  T1 当前读（FOR UPDATE）:  {latest}  ← 多出了 2")

    return [
        ("快照读两次结果相同（无幻读）", before == after),
        ("当前读看到新插入的行", len(latest) > len(after)),
    ]


def main() -> int:
    rule("实验三：MVCC 版本链与 Read View")
    print("  六条可见性规则（第 8.3 节）全部实现为代码：")
    print("    1. trx_id == creator        → 可见")
    print("    2. trx_id <  min_trx_id     → 可见")
    print("    3. trx_id >= max_trx_id     → 不可见")
    print("    4. min <= trx_id < max：在 m_ids 里则不可见，否则可见")
    print("    5. 不可见 → 顺 ROLL_PTR 找下一个版本")
    print("    6. 找到链尾还不可见 → 这行对当前事务不存在")

    checks: list[tuple[str, bool]] = []
    checks += scenario_rr_vs_rc()
    checks += scenario_own_write()
    checks += scenario_invisible_row()
    checks += scenario_long_trx()
    checks += scenario_phantom()

    rule("验收")
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")

    rule("结论")
    print("  · RR 和 RC 的差别只有一行：Read View 创建一次，还是每次创建。")
    print("  · 六条规则里最容易忽略的是第 1 条（自己的修改可见），")
    print("    它解释了「为什么我读得到自己没提交的写」。")
    print("  · 第 6 条规则让「一行可能逻辑不存在」—— DELETE 后文件不变大的原因。")
    print("  · 长事务的危害不是锁，是让 undo 无法回收，")
    print("    版本链变长后每一次读都要多走几步，全库变慢。")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
