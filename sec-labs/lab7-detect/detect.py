#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验七：从日志里捞出那三条。

生成一份模拟登录日志（正常用户 + 三类攻击者），跑三个检测器，
统计检出率和误报率——以及那个绕不开的权衡。

对应第 22 章。
"""
from __future__ import annotations

import random
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


random.seed(20261203)
T0 = datetime(2026, 12, 3, 0, 0, 0)

CITIES = {
    "北京": (39.90, 116.41),
    "上海": (31.23, 121.47),
    "深圳": (22.54, 114.06),
    "成都": (30.57, 104.07),
    "纽约": (40.71, -74.01),
    "伦敦": (51.51, -0.13),
}


def ip(prefix: str, n: int) -> str:
    return f"{prefix}.{(n >> 8) & 255}.{n & 255}"


# ---------------------------------------------------------------- 生成日志
def build_log():
    """返回 [(ts, ip, user, result, city)]"""
    events = []
    users = [f"u{i:03d}" for i in range(200)]

    # ---- 正常用户：每人 1–3 次登录，偶尔输错一次 ----
    for i, u in enumerate(users):
        base = T0 + timedelta(minutes=random.randint(0, 1200))
        city = "北京" if u == "u050" else random.choice(["北京", "上海", "深圳", "成都"])
        client_ip = ip("203.0.113", i)
        for k in range(random.randint(1, 3)):
            ts = base + timedelta(minutes=random.randint(0, 30) * k)
            if random.random() < 0.12:
                events.append((ts, client_ip, u, "fail", city))
            events.append((ts + timedelta(seconds=20), client_ip, u, "success", city))

    # ---- 场景 A：公司 NAT，同一出口 IP 登录 18 个账号 ----
    nat_ip = "198.51.100.7"
    for i in range(18):
        u = f"u{i:03d}"
        ts = T0 + timedelta(hours=9, minutes=i)
        events.append((ts, nat_ip, u, "success", "北京"))

    # ---- 场景 B：暴力破解，同一 IP 打 admin 60 次 ----
    bf_ip = "45.148.10.83"
    for i in range(60):
        ts = T0 + timedelta(hours=3, seconds=i * 4)
        events.append((ts, bf_ip, "admin", "fail", "未知"))

    # ---- 场景 C：撞库，同一 IP 尝试 30 个账号，7 个成功 ----
    # 真实撞库一定伴随大量失败——否则不叫撞库，叫「拿着正确密码登录」
    st_ip = "185.220.101.4"
    for i in range(30):
        u = f"u{100 + i:03d}"
        ts = T0 + timedelta(hours=4, minutes=i * 2)
        result = "success" if i < 7 else "fail"
        events.append((ts, st_ip, u, result, "未知"))

    # ---- 场景 D：不可能旅行，同一账号北京→纽约 ----
    it_user = "u050"
    events.append((T0 + timedelta(hours=8, minutes=0), "203.0.113.50",
                   it_user, "success", "北京"))
    events.append((T0 + timedelta(hours=8, minutes=40), "203.0.113.51",
                   it_user, "success", "纽约"))

    events.sort(key=lambda e: e[0])
    return events


# ---------------------------------------------------------------- 检测器
def detect_bruteforce(events, window=300, threshold=10):
    """同一 (ip, user) 在窗口内失败 >= threshold。"""
    buckets = defaultdict(list)
    for ts, client_ip, user, result, _ in events:
        if result == "fail":
            buckets[(client_ip, user)].append(ts)

    hits = []
    for (client_ip, user), times in buckets.items():
        times.sort()
        for i in range(len(times)):
            end = times[i] + timedelta(seconds=window)
            cnt = sum(1 for t in times[i:] if t <= end)
            if cnt >= threshold:
                hits.append({"ip": client_ip, "user": user, "count": cnt})
                break
    return hits


def detect_stuffing(events, window=3600, distinct=5):
    """同一 IP 在窗口内成功登录 >= distinct 个不同账号。"""
    by_ip = defaultdict(list)
    for ts, client_ip, user, result, _ in events:
        if result == "success":
            by_ip[client_ip].append((ts, user))

    hits = []
    for client_ip, items in by_ip.items():
        items.sort()
        for i in range(len(items)):
            end = items[i][0] + timedelta(seconds=window)
            users = {u for t, u in items[i:] if t <= end}
            if len(users) >= distinct:
                hits.append({"ip": client_ip, "accounts": len(users),
                             "sample": sorted(users)[:3]})
                break
    return hits


def haversine(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, asin, sqrt
    R = 6371.0
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * R * asin(sqrt(a))


def detect_impossible_travel(events, max_kmh=900):
    by_user = defaultdict(list)
    for ts, client_ip, user, result, city in events:
        if result == "success":
            by_user[user].append((ts, city, client_ip))

    hits = []
    for user, items in by_user.items():
        items.sort()
        for a, b in zip(items, items[1:]):
            dt = (b[0] - a[0]).total_seconds() / 3600
            if dt <= 0:
                continue
            # 攻击者的来源地是「未知」，没有坐标，跳过
            if a[1] not in CITIES or b[1] not in CITIES:
                continue
            d = haversine(*CITIES[a[1]], *CITIES[b[1]])
            if d / dt > max_kmh:
                hits.append({"user": user, "from": a[1], "to": b[1],
                             "km": round(d), "min": round(dt * 60),
                             "kmh": round(d / dt)})
                break
    return hits


# ---------------------------------------------------------------- 主流程
def main():
    rule("检测规则：三个攻击场景，三个检测器")
    events = build_log()
    print(f"  日志共 {len(events)} 条，时间跨度 "
          f"{(events[-1][0]-events[0][0]).total_seconds()/3600:.0f} 小时\n")

    # ---------- 跑检测 ----------
    bf = detect_bruteforce(events)
    st = detect_stuffing(events)
    it = detect_impossible_travel(events)

    rule("一、检出结果")

    print(f"  【暴力破解】{len(bf)} 条")
    for h in bf:
        print(f"    {h['ip']} 对 {h['user']} 失败 {h['count']} 次")

    print(f"\n  【撞库】{len(st)} 条")
    for h in st:
        print(f"    {h['ip']} 登录了 {h['accounts']} 个不同账号 {h['sample']}…")

    print(f"\n  【不可能旅行】{len(it)} 条")
    for h in it:
        print(f"    {h['user']}：{h['from']} → {h['to']}，"
              f"{h['km']}km / {h['min']}分钟 = {h['kmh']} km/h")

    # ---------- 误报分析 ----------
    rule("二、误报：哪一条是「正常的」")

    nat_hits = [h for h in st if h["ip"] == "198.51.100.7"]
    print(f"  · 撞库检测命中了 198.51.100.7（公司 NAT 出口）")
    if nat_hits:
        print(f"    它有 {nat_hits[0]['accounts']} 个账号登录成功——但这是 18 个同事")
        print(f"    在同一个办公室上网。这是**误报**。")
    print(f"\n  · 暴力破解检测没有命中任何正常用户")
    print(f"    因为正常用户最多输错 1–2 次，远低于阈值 10。")

    # ---------- 降误报 ----------
    rule("三、怎么把 NAT 的误报降下来")

    # 思路：撞库的账号分布是「彼此无关的新账号」，
    # NAT 的账号分布是「同一批人反复出现」。用「失败率」区分。
    def stuffing_with_failrate(events, window=3600, distinct=5, min_fail_ratio=0.0):
        by_ip = defaultdict(list)
        for ts, client_ip, user, result, _ in events:
            by_ip[client_ip].append((ts, user, result))

        out = []
        for client_ip, items in by_ip.items():
            items.sort()
            for i in range(len(items)):
                end = items[i][0] + timedelta(seconds=window)
                win = [x for x in items[i:] if x[0] <= end]
                users = {u for _, u, _ in win}
                if len(users) < distinct:
                    continue
                fails = sum(1 for _, _, r in win if r == "fail")
                ratio = fails / len(win)
                if ratio >= min_fail_ratio:
                    out.append({"ip": client_ip, "accounts": len(users),
                                "fail_ratio": ratio})
                    break
        return out

    rows = []
    for label, thr in [("不加失败率条件", 0.0), ("要求失败率 >= 20%", 0.2)]:
        res = stuffing_with_failrate(events, min_fail_ratio=thr)
        rows.append([label, len(res), ", ".join(h["ip"] for h in res) or "—"])
    table(["条件", "命中数", "命中的 IP"], rows, aligns=["l", "r", "l"])

    print("\n  加一条「窗口内失败率 >= 20%」，NAT 就被排除了——")
    print("  因为同事登录基本不会失败，而撞库必然伴随大量失败尝试。")

    # ---------- 断言 ----------
    rule("四、验收")
    checks = [
        ("暴力破解检出 1 条", len(bf) == 1 and bf[0]["user"] == "admin"),
        ("撞库检出至少 2 条（含 NAT 误报）", len(st) >= 2),
        ("不可能旅行检出 1 条", len(it) == 1 and it[0]["user"] == "u050"),
        ("不可能旅行的速度超过 900 km/h", it and it[0]["kmh"] > 900),
        ("暴力破解没有误报", all(h["user"] == "admin" for h in bf)),
        ("加失败率条件后 NAT 被排除",
            len(stuffing_with_failrate(events, min_fail_ratio=0.2)) < len(st)),
    ]
    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 暴力破解和不可能旅行的误报很低，因为特征足够「不像人」。")
    print("    撞库的误报高，因为「一个 IP 多个账号」在 NAT 环境下是常态。")
    print("  · 降误报的正确方式是**加条件**，不是**降阈值**。")
    print("    加「失败率」之后，NAT（全是成功）被排除，撞库（大量失败）保留。")
    print("  · 检出率不是唯一指标。一条 100% 检出、每天 500 条误报的规则，")
    print("    实际效果等于 0——因为没人会看。")
    print()
    warn("真实环境还要考虑：代理池、IPv6、移动网络出口、VPN。"
         "单一维度的检测一定会误报，要多维度组合。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
