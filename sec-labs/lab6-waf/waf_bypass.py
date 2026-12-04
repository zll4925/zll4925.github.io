#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验六：WAF 规则为什么挡不住变形。

不构造可用的注入语句，只研究「同一段关键词有多少种写法」，
以及正则规则能覆盖其中多少。

对应第 13 章。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


# ---------------------------------------------------------------- 规则
# 三条典型的 WAF 规则（简化版，真实 CRS 规则要复杂得多）
RULES = {
    "SQLi-关键词": re.compile(r"(?i)\bunion\s+select\b"),
    "SQLi-布尔": re.compile(r"(?i)\bor\s+1\s*=\s*1\b"),
    "XSS-标签": re.compile(r"(?i)<script"),
}

# 每条规则的「基准样本」——用无害的占位符，只关心字符串形态
BASE = {
    "SQLi-关键词": "union select",
    "SQLi-布尔": "or 1=1",
    "XSS-标签": "<script",
}


# ---------------------------------------------------------------- 变形
def variants(base: str) -> dict[str, str]:
    """生成同一语义的多种写法。都是无害字符串，不构成可执行语句。"""
    out = {}

    # 1. 大小写
    out["大小写"] = base.upper() if base.islower() else base.lower()

    # 2. 空白替换
    if " " in base:
        out["制表符"] = base.replace(" ", "\t")
        out["换行"] = base.replace(" ", "\n")
        out["多空格"] = base.replace(" ", "   ")
        out["注释分隔"] = base.replace(" ", "/**/")
        out["加号"] = base.replace(" ", "+")

    # 3. 关键字双写（部分解析器会做一次替换）
    if base == "union select":
        out["双写 union"] = "ununionion select"
        out["双写 select"] = "union selselectect"

    # 4. 等价语法
    if base == "union select":
        out["UNION ALL"] = "union all select"
        out["UNION 括号"] = "union(select)"

    if base == "or 1=1":
        out["or 2=2"] = "or 2=2"
        out["or 'a'='a'"] = "or 'a'='a'"
        out["or true"] = "or true"

    if base == "<script":
        # 注意：这里只研究「字符串形态」，不构造可执行的页面内容
        out["全大写"] = "<SCRIPT"
        out["大小写混合"] = "<ScRiPt"
        out["HTML 实体编码"] = "&#60;script"
        out["十六进制实体"] = "&#x3c;script"
        out["拆标签"] = "<scr<script>ipt"

    return out


def test_rule(rule_name: str):
    pat = RULES[rule_name]
    base = BASE[rule_name]

    base_hit = bool(pat.search(base))
    vs = variants(base)

    rows = []
    bypassed = 0
    for label, v in vs.items():
        hit = bool(pat.search(v))
        if not hit:
            bypassed += 1
        # 显示时把不可见字符替换掉
        shown = v.replace("\t", "\\t").replace("\n", "\\n")
        rows.append([label, shown, "拦截" if hit else "绕过"])

    return base_hit, rows, bypassed, len(vs)


def main():
    rule("WAF 规则 vs 变形：同一段关键词有多少种写法")
    print("  样本都是无害字符串，只研究「正则能覆盖多少种形态」。\n")

    summary = []
    details = {}

    for name in RULES:
        base_hit, rows, bypassed, total = test_rule(name)
        details[name] = rows
        summary.append([name, f"{total}", f"{bypassed}", f"{bypassed/total*100:.0f}%"])
        print(f"\n  【{name}】基准样本{'被拦截' if base_hit else '未被拦截'}")
        table(["变形方式", "写法", "结果"], rows, aligns=["l", "l", "l"])

    rule("一、绕过率汇总")
    table(["规则", "变体数", "绕过数", "绕过率"], summary,
          aligns=["l", "r", "r", "r"])

    total_v = sum(int(r[1]) for r in summary)
    total_b = sum(int(r[2]) for r in summary)
    print(f"\n  合计：{total_v} 个变体，{total_b} 个绕过，"
          f"整体绕过率 {total_b/total_v*100:.0f}%")

    # ---------- 断言 ----------
    rule("二、验收")
    checks = []

    high_bypass = 0
    for rule_name in RULES:
        base_hit, _rows, bypassed, total = test_rule(rule_name)
        checks.append((f"{rule_name} 基准样本被拦截", base_hit))
        if bypassed / total >= 0.5:
            high_bypass += 1

    checks.append(("至少两条规则的绕过率超过 50%", high_bypass >= 2))
    checks.append(("整体绕过率超过 40%", total_b / total_v >= 0.4))

    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 正则只能匹配「字面形态」。同一段语义的写法有几十种，")
    print("    规则永远落后一步——你补了大小写，他换注释；你补了注释，他换等价语法。")
    print("  · 变形绕过还能靠加规则补，等价语法绕过补不了。")
    print("    「union select」可以换成「union all select」「union(select)」，")
    print("    甚至换一个完全不同的语法达到同样效果。")
    print("  · 所以 WAF 的价值是「挡住扫描器」和「争取修复时间」，")
    print("    不是「保证安全」。根治只能靠参数化查询（第 11 章）。")
    print()
    warn("真实 CRS 规则比这里复杂得多（会做解码、归一化、评分），"
         "但「解析差异」和「语义等价」这两个短板依然存在。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
