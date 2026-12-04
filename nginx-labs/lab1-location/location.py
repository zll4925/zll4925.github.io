#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验一：location 匹配引擎

复刻 Nginx 的 ngx_http_core_find_location：
  1. 精确匹配 =，命中即返回
  2. 前缀匹配，记录最长的一个
  3. 最长前缀带 ^~ → 直接用，跳过正则
  4. 正则 ~ / ~*，按配置顺序，第一个命中即返回
  5. 正则全不命中 → 用最长前缀
  6. 都没有 → 404

输出每一步的中间状态，用来解释「为什么命中的不是我预期的那个」。
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402


class Location:
    def __init__(self, mod: str, pattern: str, name: str, note: str = ""):
        self.mod = mod          # "=", "^~", "~", "~*", "" (普通前缀), "@" (命名)
        self.pattern = pattern
        self.name = name
        self.note = note
        self.rx = re.compile(pattern, re.I if mod == "~*" else 0) if mod in ("~", "~*") else None

    def __repr__(self):
        return f"{self.mod} {self.pattern}".strip()


def match(uri: str, locs: list[Location]):
    """返回 (命中的 Location 或 None, 步骤说明列表)。"""
    steps = []

    # ① 精确
    for L in locs:
        if L.mod == "=" and uri == L.pattern:
            steps.append(f"① 精确 ={L.pattern} 命中 → 立即返回")
            return L, steps
    steps.append("① 精确匹配：无")

    # ② 前缀（含 ^~），取最长
    best = None
    for L in locs:
        if L.mod in ("", "^~") and uri.startswith(L.pattern):
            if best is None or len(L.pattern) > len(best.pattern):
                best = L
    if best:
        steps.append(f"② 最长前缀：{best.mod} {best.pattern}（len={len(best.pattern)}）")
    else:
        steps.append("② 前缀匹配：无")

    # ③ ^~ 直接返回
    if best and best.mod == "^~":
        steps.append("③ 最长前缀带 ^~ → 跳过正则")
        return best, steps
    steps.append("③ 最长前缀无 ^~ → 继续试正则")

    # ④ 正则，按顺序
    for L in locs:
        if L.mod in ("~", "~*") and L.rx.search(uri):
            steps.append(f"④ 正则 {L.mod} {L.pattern} 命中 → 立即返回")
            return L, steps
    steps.append("④ 正则：全部不命中")

    # ⑤ 回退到最长前缀
    if best:
        steps.append("⑤ 回退到最长前缀")
        return best, steps

    steps.append("⑤ 无任何匹配 → 404")
    return None, steps


# ----------------------------------------------------------------- 场景
LOCS = [
    Location("=", "/exact", "A", "精确匹配"),
    Location("^~", "/static/", "B", "静态资源，禁止正则覆盖"),
    Location("", "/static/images/", "C", "更长的普通前缀"),
    Location("~*", r"\.(js|css)$", "D", "静态文件长缓存"),
    Location("", "/api/", "E", "API 反向代理"),
    Location("~", r"^/api/v(\d+)/", "F", "API 版本号正则"),
    Location("", "/", "G", "兜底"),
]

CASES = [
    ("/exact",              "A", "精确匹配优先级最高，即使 / 也匹配"),
    ("/exact/sub",          "G", "精确只匹配完全相等，子路径落到 /"),
    ("/static/app.js",      "B", "^~ 是最长前缀，跳过正则"),
    ("/static/images/a.js", "D", "最长前缀是 C（无 ^~），正则 D 命中"),
    ("/static/images/a.png","C", "正则不命中，回退到最长前缀 C"),
    ("/api/users",          "E", "前缀匹配"),
    ("/api/v2/orders",      "F", "正则 F 先于前缀 E 被检查（前缀只是候选）"),
    ("/apix",               "G", "/api/ 不匹配 /apix（要求斜杠）"),
    ("/",                   "G", "兜底"),
]


def run() -> bool:
    rule("location 匹配引擎")
    print("  配置：")
    for L in LOCS:
        print(f"    location {L.mod + ' ' if L.mod else ''}{L.pattern:<20} → {L.name}  ({L.note})")

    rule("逐条 URI 的匹配过程")
    passed = 0
    rows = []
    for uri, want, why in CASES:
        got, steps = match(uri, LOCS)
        gname = got.name if got else "404"
        good = gname == want
        passed += good
        rows.append([uri, gname, want, "✓" if good else "✗"])
        print(f"\n  {uri}")
        for s in steps:
            print(f"      {s}")
        print(f"      => {gname}  {'✓' if good else '✗ 期望 ' + want}")
        if not good:
            bad(f"{uri} 期望 {want}，实际 {gname}")

    rule("汇总")
    table(["URI", "命中", "期望", ""], rows)
    print()
    kv("通过", f"{passed}/{len(CASES)}")

    rule("三个反直觉的结论")
    print("  · 「最长前缀」只是候选，不是结果：/static/images/a.js 的最长前缀是 C，")
    print("    但它没有 ^~，所以继续试正则，最终命中 D。")
    print("  · ^~ 只有在它同时是「最长前缀」时才生效。给一个短前缀加 ^~，")
    print("    会被更长的普通前缀盖过。")
    print("  · 正则的检查顺序是「配置里的书写顺序」，不是「匹配长度」。")
    print("    把宽泛的正则写在前面，后面更精确的永远轮不到。")

    # 断言：把上面三条也变成可验证的
    checks = [
        ("精确匹配优先于一切", match("/exact", LOCS)[0].name == "A"),
        ("^~ 且最长 → 跳过正则", match("/static/app.js", LOCS)[0].name == "B"),
        ("最长前缀无 ^~ → 正则优先", match("/static/images/a.js", LOCS)[0].name == "D"),
        ("正则全不中 → 回退最长前缀", match("/static/images/a.png", LOCS)[0].name == "C"),
        ("/apix 不匹配 /api/", match("/apix", LOCS)[0].name == "G"),
        ("正则顺序决定结果", match("/api/v2/orders", LOCS)[0].name == "F"),
    ]
    rule("验收")
    allok = True
    for desc, cond in checks:
        if cond:
            ok(desc)
        else:
            bad(desc)
            allok = False

    return allok and passed == len(CASES)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
