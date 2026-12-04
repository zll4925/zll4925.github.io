#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验六：慢查询日志分析器

对应第 19 章。做三件事：
1. 解析慢日志（支持自定义文件，默认用内置样例）
2. 做指纹聚合（把参数不同的同一条 SQL 归为一类）
3. 按「总耗时」和「单次耗时」分别排序，对比两种口径的结论差异
"""
import argparse
import os
import re
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import bad, kv, ok, rule, table  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "data", "slow.log")


# ================================================================== 样例日志
TEMPLATES = [
    # (SQL 模板, 调用次数, 平均耗时s, Rows_sent, Rows_examined)
    ("SELECT * FROM orders WHERE shop_id = {n} AND status IN (1,2,3) "
     "ORDER BY created_at DESC LIMIT 20", 1200, 3.20, 20, 480000),
    ("SELECT * FROM users WHERE phone = {n}", 15000, 0.21, 1, 100000),
    ("SELECT COUNT(*) FROM orders WHERE status = {n}", 800, 2.10, 1, 1200000),
    ("SELECT * FROM products ORDER BY RAND() LIMIT 10", 3000, 0.90, 10, 300000),
    ("SELECT * FROM logs WHERE created_at > '{ts}' LIMIT 100000, 20",
     200, 6.50, 20, 2000000),
    ("UPDATE orders SET status = {n} WHERE user_id = {n}", 5000, 0.08, 0, 3000),
    ("SELECT id, name FROM users WHERE id = {n}", 200000, 0.002, 1, 1),
]


def gen_log(path: str) -> int:
    """生成一份格式与 MySQL 8.0 一致的慢日志。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines, n_calls = [], 0
    ts = 1764743531
    for tpl, calls, avg, sent, examined in TEMPLATES:
        # 慢日志只记录超过 long_query_time 的，这里假设阈值 0.05s
        if avg < 0.05:
            continue
        for i in range(calls):
            sql = tpl.format(n=1000 + (i * 37) % 9000,
                             ts="2026-01-01 00:00:00")
            # 每条实际耗时围绕均值抖动
            jitter = 1 + ((i * 13) % 41 - 20) / 100.0
            qt = max(0.05, avg * jitter)
            ts += 1
            lines.append(
                f"# Time: 2026-12-03T14:{(i // 60) % 60:02d}:{i % 60:02d}.123456+08:00\n"
                f"# User@Host: app[app] @ 10.0.0.5 []  Id: {10000 + i}\n"
                f"# Query_time: {qt:.6f}  Lock_time: 0.000123 "
                f"Rows_sent: {sent}  Rows_examined: {examined}\n"
                f"SET timestamp={ts};\n{sql};\n")
            n_calls += 1
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))
    return n_calls


# ================================================================== 解析
ENTRY = re.compile(
    r"# Query_time:\s*([\d.]+)\s+Lock_time:\s*([\d.]+)\s+"
    r"Rows_sent:\s*(\d+)\s+Rows_examined:\s*(\d+)\s*\n"
    r"(?:SET timestamp=\d+;\s*\n)?(.*?);\s*\n",
    re.S)


def fingerprint(sql: str) -> str:
    """把参数抹掉，得到"同一条 SQL"的指纹。"""
    s = re.sub(r"'(?:[^'\\]|\\.)*'", "?", sql)          # 字符串
    s = re.sub(r"\b\d+(?:\.\d+)?\b", "?", s)            # 数字
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse(path: str) -> list[dict]:
    raw = open(path, encoding="utf-8").read()
    out = []
    for m in ENTRY.finditer(raw):
        qt, lt, sent, examined, sql = m.groups()
        out.append({
            "qt": float(qt), "lt": float(lt),
            "sent": int(sent), "examined": int(examined),
            "sql": sql.strip(),
        })
    return out


# ================================================================== 诊断
def ratio_of(examined: int, sent: int) -> float:
    """扫描/返回比。UPDATE/DELETE 的 Rows_sent 是 0，此时退化为 examined。"""
    return examined / sent if sent > 0 else float(examined)


def diagnose(fp: str, ratio: float) -> list[str]:
    """返回诊断建议，**具体的在前、笼统的在后** —— 因为表格只显示前两条。"""
    specific, generic = [], []

    if re.search(r"ORDER BY RAND\(\)", fp, re.I):
        specific.append("RAND() 全表排序")
    if re.search(r"LIMIT \?,\s*\?", fp):
        specific.append("深分页")
    if re.search(r"\b(DATE|YEAR|MONTH|SUBSTR|LEFT|CONCAT)\s*\(", fp, re.I):
        specific.append("索引列上有函数")
    if re.search(r"IN \(\?(?:, ?\?)*\)", fp) and "ORDER BY" in fp.upper():
        specific.append("IN + ORDER BY 无法用索引排序")
    if re.search(r"SELECT \*", fp, re.I):
        specific.append("SELECT * 拉大字段")
    if not re.search(r"\bWHERE\b", fp, re.I):
        specific.append("无 WHERE，全表扫描")

    if ratio > 1000:
        generic.append("缺索引（扫描/返回比极高）")
    elif ratio > 100:
        generic.append("索引不够精准")

    return specific + generic or ["—"]


def main() -> int:
    ap = argparse.ArgumentParser(description="慢查询日志分析器")
    ap.add_argument("--file", default=SAMPLE, help="慢日志路径（默认内置样例）")
    ap.add_argument("--regen", action="store_true", help="重新生成样例日志")
    ap.add_argument("--top", type=int, default=10)
    args = ap.parse_args()

    if args.regen or not os.path.exists(args.file):
        n = gen_log(args.file)
        print(f"  已生成样例日志 {args.file}（{n:,} 条）")

    entries = parse(args.file)
    if not entries:
        print("  没有解析到慢查询。检查文件格式是否为 MySQL 慢日志。")
        return 1

    rule("实验六：慢查询日志分析")
    total_calls = len(entries)
    total_time = sum(e["qt"] for e in entries)
    span = max(e["qt"] for e in entries)
    kv("慢查询条数", f"{total_calls:,}")
    kv("慢查询总耗时", f"{total_time:,.1f}s", f"≈ {total_time / 3600:.2f} 小时")
    kv("单条最慢", f"{span:.2f}s")

    # ---------------------------------------------------------- 聚合
    agg: dict[str, dict] = defaultdict(lambda: {
        "calls": 0, "total": 0.0, "sent": 0, "examined": 0, "sql": ""})
    for e in entries:
        fp = fingerprint(e["sql"])
        a = agg[fp]
        a["calls"] += 1
        a["total"] += e["qt"]
        a["sent"] += e["sent"]
        a["examined"] += e["examined"]
        a["sql"] = e["sql"]

    # ---------------------------------------------------------- 两种口径
    rule("① 按「总耗时」排序（该优化的顺序）")
    by_total = sorted(agg.items(), key=lambda kv_: -kv_[1]["total"])
    rows = []
    for i, (fp, a) in enumerate(by_total[:args.top], 1):
        ratio = ratio_of(a["examined"], a["sent"])
        rows.append([i, f'{a["total"]:,.0f}s',
                     f'{a["total"] / total_time * 100:.1f}%',
                     f'{a["calls"]:,}', f'{a["total"] / a["calls"]:.3f}s',
                     f'{ratio:,.0f}', fp[:44]])
    table(["#", "总耗时", "占比", "次数", "单次", "扫描/返回", "SQL 指纹"], rows,
          aligns=["r", "r", "r", "r", "r", "r", "l"])

    rule("② 按「单次耗时」排序（常见的错误顺序）")
    by_avg = sorted(agg.items(), key=lambda kv_: -kv_[1]["total"] / kv_[1]["calls"])
    rows = []
    for i, (fp, a) in enumerate(by_avg[:args.top], 1):
        avg = a["total"] / a["calls"]
        rows.append([i, f'{avg:.3f}s', f'{a["total"]:,.0f}s',
                     f'{a["calls"]:,}', fp[:46]])
    table(["#", "单次耗时", "总耗时", "次数", "SQL 指纹"], rows,
          aligns=["r", "r", "r", "r", "l"])

    # ---------------------------------------------------------- 差异
    rule("③ 两种口径的结论差异")
    top_total = by_total[0][1]
    top_avg = by_avg[0][1]
    rank_of_avg_leader = next(
        i for i, (fp, _) in enumerate(by_total, 1) if fp == by_avg[0][0])
    kv("按总耗时第 1", f'{top_total["total"]:,.0f}s / {top_total["calls"]:,} 次',
       f'单次 {top_total["total"] / top_total["calls"]:.3f}s')
    kv("按单次耗时第 1", f'{top_avg["total"] / top_avg["calls"]:.2f}s',
       f'但它按总耗时只排第 {rank_of_avg_leader} 名')
    print("\n  单次最慢的那条（深分页）只占总耗时 "
          f'{top_avg["total"] / total_time * 100:.1f}%，')
    print("  而总耗时第一的那条单次只要 "
          f'{top_total["total"] / top_total["calls"]:.2f}s —— ')
    print("  优化它的收益是优化前者 "
          f'{top_total["total"] / max(1e-9, top_avg["total"]):.1f} 倍。')

    # ---------------------------------------------------------- 建议
    rule("④ 诊断与建议")
    rows = []
    for fp, a in by_total:
        ratio = ratio_of(a["examined"], a["sent"])
        tips = diagnose(fp, ratio)[:2]          # 只留最相关的两条，避免表格过宽
        rows.append([f'{a["total"]:,.0f}s', f'{ratio:,.0f}',
                     "、".join(tips), fp[:34]])
    table(["总耗时", "扫描/返回", "诊断", "SQL 指纹"], rows, aligns=["r", "r", "l", "l"])

    rule("验收")
    checks = [
        ("解析到了慢查询", total_calls > 0),
        ("指纹聚合后条数少于原始条数", len(agg) < total_calls),
        ("总耗时第 1 的单次耗时不是最高", top_total["total"] / top_total["calls"] <
         top_avg["total"] / top_avg["calls"]),
        ("按单次排序的冠军按总耗时不在第 1", rank_of_avg_leader > 1),
        ("所有 SQL 都给出了诊断",
         all(diagnose(fp, ratio_of(a["examined"], a["sent"]))
             for fp, a in by_total)),
    ]
    passed = sum(1 for _, c in checks if c)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")

    rule("结论")
    print("  · 优化优先级 = 总耗时，不是单次耗时。单次最慢的往往不是最该改的。")
    print("  · 指纹聚合能把「参数不同的同一条 SQL」归并，这是看懂慢日志的前提。")
    print("  · 扫描/返回比 > 1000 基本可以确定是索引问题。")
    print("  · 一条 SQL 优化完，要重新跑分析，因为排序会变 —— 新的第 1 名浮上来。")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
