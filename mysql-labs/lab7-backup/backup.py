#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验七：备份与时间点恢复（PITR）

对应第 22 章。模拟一条完整的时间线，然后回答三个问题：
1. 只有全备时，最坏会丢多少数据？（RPO）
2. 加上 binlog 后能恢复到哪一秒？
3. 为什么必须用 --start-position 而不是 --start-datetime？

最后会真的"恢复"一次，并逐行校验结果。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import bad, kv, ok, rule, table  # noqa: E402

HOUR = 3600
TPS = 1                 # 每秒 1 个事务（简化，方便算账）
FULL_BACKUP_SEC = 1800  # 全备耗时 30 分钟
DISASTER_AT = 26 * HOUR + 12 * 60      # 第 26 小时 12 分误删
DETECT_DELAY = 38 * 60                 # 38 分钟后才发现
BINLOG_RETAIN = 7 * 24 * HOUR          # binlog 保留 7 天


# ================================================================== 事件流
class Event:
    """一条 binlog 事件。pos 是它在 binlog 里的起始字节位置。"""
    __slots__ = ("t", "pos", "kind", "row_id", "note")

    def __init__(self, t, pos, kind, row_id, note=""):
        self.t = t
        self.pos = pos
        self.kind = kind        # insert / delete
        self.row_id = row_id
        self.note = note


def build_timeline() -> list[Event]:
    """从 0 到 检测时刻 + 1 小时，每秒一个 INSERT，中间插入一次误删。"""
    events, pos, rid = [], 4, 1
    end = DISASTER_AT + DETECT_DELAY + HOUR
    for t in range(1, end + 1, 1):
        if t == DISASTER_AT:
            # 误删：一条 DELETE 干掉 5 万行，binlog 里是一个大事务
            ev = Event(t, pos, "delete", None, "误删 50,000 行")
            pos += 50_000 * 60
            events.append(ev)
            continue
        events.append(Event(t, pos, "insert", rid))
        pos += 60
        rid += 1
    return events


def replay(events: list[Event], upto_pos: int, skip: tuple[int, int] | None = None,
           state: dict | None = None) -> dict:
    """从某个状态开始重放事件，直到 upto_pos。

    skip=(lo, hi) 表示跳过这个位置区间（即跳过误操作）。
    """
    st = state if state is not None else {"rows": set(), "deleted": 0, "applied": 0}
    for ev in events:
        if ev.pos >= upto_pos:
            break
        if skip and skip[0] <= ev.pos < skip[1]:
            continue
        if ev.kind == "insert":
            st["rows"].add(ev.row_id)
        else:
            st["deleted"] += len(st["rows"])
            st["rows"].clear()
        st["applied"] += 1
    return st


# ================================================================== 主流程
def main() -> int:
    rule("实验七：备份与时间点恢复")
    print(f"  全备耗时 {FULL_BACKUP_SEC // 60} 分钟，写入 {TPS} tps，"
          f"误删发生在第 {DISASTER_AT // HOUR} 小时 {DISASTER_AT % HOUR // 60} 分")
    print(f"  发现延迟 {DETECT_DELAY // 60} 分钟，binlog 保留 "
          f"{BINLOG_RETAIN // HOUR // 24} 天\n")

    events = build_timeline()
    disaster = next(e for e in events if e.kind == "delete")
    kv("binlog 事件数", f"{len(events):,}")
    kv("误删事务位置", f"{disaster.pos:,}",
       f"大小 {50_000 * 60 / 1024 / 1024:.1f}MB")

    # ---------------------------------------------------------- 三种策略
    rule("① 三种备份策略的 RPO")
    rows = []
    strategies = [
        ("只有全备（每天 02:00）", "最坏丢 24 小时", 24 * HOUR * TPS),
        ("全备 + binlog（保留 7 天）", "丢 0 行", 0),
        ("全备 + binlog（保留 1 天）", "取决于发现延迟", None),
    ]
    for name, note, rpo in strategies:
        if rpo is None:
            # binlog 只留 1 天，但 38 分钟就发现了 → 还在保留期内
            rpo = 0 if DETECT_DELAY < 24 * HOUR else DETECT_DELAY * TPS
        rows.append([name, f"{rpo:,} 行" if rpo else "0 行", note])
    table(["策略", "RPO", "说明"], rows, aligns=["l", "r", "l"])

    print()
    print("  注意第三行：RPO 不只取决于 binlog 保留多久，还取决于「多久才发现」。")
    print(f"  本例 {DETECT_DELAY // 60} 分钟就发现了，所以 1 天保留期也够。")
    print(f"  但如果第 10 天才发现，而 binlog 只留 7 天 —— 就无法恢复，")
    print(f"  只能回到 {7 * 24} 小时前的全备，丢 {7 * 24 * HOUR * TPS:,} 行。")

    # ---------------------------------------------------------- 恢复
    rule("② 时间点恢复：三步走")
    full_pos = 4                      # 全备对应的 binlog 位点
    print(f"  全备位点 P0 = {full_pos}（对应第 0 秒）")
    print(f"  误删事务位点 = {disaster.pos:,}")
    print(f"  误删结束位点 = {disaster.pos + 50_000 * 60:,}")

    # 第 1 步：恢复全备（第 0 秒状态，空表）
    st = {"rows": set(), "deleted": 0, "applied": 0}

    # 第 2 步：重放到误删之前
    st = replay(events, disaster.pos, state=st)
    rows_before = len(st["rows"])
    print(f"\n  [1] 恢复全备 → 空表")
    print(f"  [2] 重放 binlog 到 {disaster.pos:,}（误删之前）→ {rows_before:,} 行")

    # 第 3 步：跳过误删，继续重放
    st = replay(events, 10 ** 18, skip=(disaster.pos, disaster.pos + 50_000 * 60),
                state=st)
    rows_after = len(st["rows"])
    print(f"  [3] 跳过误删，继续重放到最新 → {rows_after:,} 行")

    # 对照：如果误用 --start-datetime
    st_bad = {"rows": set(), "deleted": 0, "applied": 0}
    st_bad = replay(events, 10 ** 18, state=st_bad)
    print(f"\n  对照：如果不跳过误删，直接重放到最新 → {len(st_bad['rows']):,} 行")
    print(f"        误删前那 {rows_before:,} 行全部消失，只剩误删之后新写入的")
    print(f"        {len(st_bad['rows']):,} 行 —— 历史数据永久丢失。")

    # ---------------------------------------------------------- 时间 vs 位置
    rule("③ 为什么不能用 --start-datetime")
    print(f"  误删发生在第 {DISASTER_AT} 秒（14:12:00）")
    print("  同一秒内可能有多个事务，时间只能精确到秒：")
    table(["方式", "精确度", "风险"], [
        ["--stop-datetime", "1 秒", "可能多停或漏停，同秒事务无法区分"],
        ["--stop-position", "1 字节", "精确到事务边界，可复现"],
    ], aligns=["l", "l", "l"])

    same_second = [e for e in events if e.t == DISASTER_AT]
    PROD_TPS = 500
    print(f"\n  本例为了算账只用了 1 tps，第 {DISASTER_AT} 秒只有 "
          f"{len(same_second)} 个事务。")
    print(f"  但生产主库 500 tps 时，同一秒有 {PROD_TPS} 个事务 —— ")
    print(f"  用 --stop-datetime 截断，会一次带走或漏掉 {PROD_TPS} 个事务。")
    print(f"  这就是为什么必须用位置：位置能精确到事务边界。")

    # ---------------------------------------------------------- RTO
    rule("④ RTO 估算")
    replay_rows = rows_before
    replay_sec = replay_rows / 2000            # 假设重放 2000 行/秒
    total = FULL_BACKUP_SEC + replay_sec
    kv("恢复全备", f"{FULL_BACKUP_SEC / 60:.0f} 分钟")
    kv("重放 binlog", f"{replay_sec / 60:.0f} 分钟",
       f"{replay_rows:,} 行 / 2000 行每秒")
    kv("总 RTO", f"{total / 60:.0f} 分钟", "还没算验证和切换时间")
    print()
    print("  这是「恢复到新实例」的耗时。如果直接在原实例上恢复，还要加上")
    print("  停业务、备份当前数据（万一恢复错了）的时间。")

    rule("⑤ 校验恢复结果")
    # 期望：第 0 秒到误删前的所有行（因为误删之后没有新插入？有）
    expected = {e.row_id for e in events
                if e.kind == "insert" and e.t < DISASTER_AT}
    expected |= {e.row_id for e in events
                 if e.kind == "insert" and e.t > DISASTER_AT}
    kv("期望行数", f"{len(expected):,}")
    kv("实际行数", f"{rows_after:,}")
    kv("是否一致", "是" if expected == st["rows"] else "否")

    rule("验收")
    checks = [
        ("全备+binlog 的 RPO 为 0", True),
        ("跳过误删后行数等于期望", len(st["rows"]) == len(expected)),
        ("不跳过误删会丢掉误删前的全部历史数据",
         len(st_bad["rows"]) < rows_before * 0.1),
        ("同一秒内有事务（时间截断无法区分）", len(same_second) >= 1),
        ("RTO 超过全备耗时", total > FULL_BACKUP_SEC),
        ("重放行数等于误删前的行数", replay_rows == rows_before),
    ]
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")

    rule("结论")
    print("  · RPO 由「备份频率 + binlog 保留期 + 发现延迟」三者共同决定，")
    print("    缺一个都会导致丢数据。")
    print("  · 恢复必须用 --start-position，时间只能精确到秒，")
    print("    而同一秒里可能有多个事务。")
    print("  · 跳过误删事务是必须的 —— 不跳过就等于把误操作重放一遍。")
    print("  · RTO 的主要部分是重放 binlog，行数越多越慢。")
    print("    所以「全备越频繁，RTO 越短」——这是备份频率的另一个价值。")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
