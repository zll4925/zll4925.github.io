#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验三：proxy_pass 的 URI 替换规则

唯一的一条规则：
  proxy_pass 里「有 URI」→ 把请求 URI 中匹配 location 的那部分替换掉
  proxy_pass 里「没 URI」→ 原样透传（连 %2F、// 都保留）

这一个差别能派生出十几种结果，包括一个经典的「双斜杠」坑。
"""
from __future__ import annotations

import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402


def split_target(target: str):
    """拆出 proxy_pass 的主机和 URI 部分。"""
    u = urlsplit(target)
    return f"{u.scheme}://{u.netloc}", u.path      # path 为空 = 没有 URI


def forward(loc_prefix: str, target: str, uri: str, args: str = "", rewritten: bool = False):
    """返回 (转发路径, 说明)。"""
    host, path = split_target(target)
    q = f"?{args}" if args else ""

    # 没有 URI：原样透传（真实 Nginx 连未解码的原始串都保留，这里用规范化后的 uri 近似）
    if path == "":
        return uri + q, "无 URI → 透传原 URI"

    # 有 URI：替换 location 前缀
    if rewritten and not uri.startswith(loc_prefix):
        return path + uri + q, "URI 已被 rewrite 改过，不再以 location 开头 → 替换失效"

    if not uri.startswith(loc_prefix):
        return path + uri + q, "URI 不匹配 location → 替换不发生"

    rest = uri[len(loc_prefix):]
    return path + rest + q, "有 URI → 用 proxy_pass 的路径替换 location 前缀"


CASES = [
    # loc,       target,             uri,            args,  rewritten, 期望
    ("/api/", "http://b",           "/api/users",  "",     False, "/api/users"),
    ("/api/", "http://b/",          "/api/users",  "",     False, "/users"),
    ("/api/", "http://b/v2/",       "/api/users",  "",     False, "/v2/users"),
    ("/api/", "http://b/v2",        "/api/users",  "",     False, "/v2users"),
    ("/api",  "http://b/",          "/api/users",  "",     False, "//users"),
    ("/api/", "http://b/",          "/api/",       "",     False, "/"),
    ("/",     "http://b/",          "/api/users",  "",     False, "/api/users"),
    ("/",     "http://b",           "/api/users",  "",     False, "/api/users"),
    ("/api/", "http://b/",          "/api/users",  "id=1", False, "/users?id=1"),
    ("/api/", "http://b/v1/",       "/internal/x", "",     True,  "/v1//internal/x"),
]

NOTES = [
    "无 URI：透传，location 前缀保留",
    "有 URI：剥掉 location 前缀",
    "替换成新前缀",
    "末尾无斜杠 → 直接粘成 /v2users（少一个 /）",
    "location 少尾斜杠 + proxy_pass 有尾斜杠 → 双斜杠",
    "请求本身以斜杠结尾 → 只剩 /",
    "location / 把整条路径都替换成 /",
    "无 URI：透传",
    "查询串自动附加（proxy_pass 的 URI 里没有 ?）",
    "rewrite 改过 URI → 替换失效，直接拼接出双斜杠",
]


def run() -> bool:
    rule("proxy_pass 的 URI 替换")
    print("  规则：proxy_pass 里有路径 → 替换 location 前缀；没有路径 → 透传")

    rows, passed = [], 0
    for i, (loc, tgt, uri, args, rw, want) in enumerate(CASES):
        got, why = forward(loc, tgt, uri, args, rw)
        good = got == want
        passed += good
        rows.append([loc, tgt.replace("http://b", "b"), uri + (("?" + args) if args else ""),
                     got, "✓" if good else f"✗ {want}"])
        print(f"\n  location {loc:<7} proxy_pass {tgt:<20} 请求 {uri}")
        print(f"      {why}")
        print(f"      => {got}   {NOTES[i]}")
        if not good:
            bad(f"期望 {want}，实际 {got}")

    rule("汇总")
    table(["location", "proxy_pass", "请求", "转发", ""], rows)
    print()
    kv("通过", f"{passed}/{len(CASES)}")

    rule("三个结论")
    print("  · 判断依据只有一个：proxy_pass 后面有没有「路径部分」。")
    print("    http://b 没有 → 透传；http://b/ 有（就是一个斜杠）→ 替换。")
    print("  · location 的尾斜杠和 proxy_pass 的尾斜杠要成对。")
    print("    /api + http://b/ 会拼出 //users，很多上游框架会 404。")
    print("  · rewrite 改过 URI 之后再走带 URI 的 proxy_pass，替换逻辑失效，")
    print("    结果是「前缀 + 完整 URI」，通常还带一个双斜杠，几乎肯定不是你想要的。")

    checks = [
        ("无 URI 透传", forward("/api/", "http://b", "/api/users")[0] == "/api/users"),
        ("有 URI 剥前缀", forward("/api/", "http://b/", "/api/users")[0] == "/users"),
        ("替换成新前缀", forward("/api/", "http://b/v2/", "/api/users")[0] == "/v2/users"),
        ("少斜杠产生双斜杠", forward("/api", "http://b/", "/api/users")[0] == "//users"),
        ("查询串自动附加", forward("/api/", "http://b/", "/api/users", "id=1")[0] == "/users?id=1"),
        ("proxy_pass 末尾无斜杠 → 粘连", forward("/api/", "http://b/v2", "/api/users")[0] == "/v2users"),
        ("rewrite 后替换失效", forward("/api/", "http://b/v1/", "/internal/x", rewritten=True)[0]
         == "/v1//internal/x"),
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
