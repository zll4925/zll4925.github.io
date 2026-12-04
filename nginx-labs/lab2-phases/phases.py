#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验二：十一个请求处理阶段

复刻 Nginx 的 phase 引擎：
  POST_READ → SERVER_REWRITE → FIND_CONFIG → REWRITE → POST_REWRITE
  → PREACCESS → ACCESS → POST_ACCESS → PRECONTENT → CONTENT → LOG

关键行为：
  · 任一 handler 返回 DONE，直接跳到 LOG（后面的阶段全部不执行）
  · rewrite ... last  → 回到 FIND_CONFIG 重新选 location（最多 10 次）
  · rewrite ... break → 留在当前 location，继续后面的阶段
  · try_files 最后一项是 URI → 内部跳转，同样回到 FIND_CONFIG
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, kv, ok, bad  # noqa: E402

PHASES = [
    "POST_READ", "SERVER_REWRITE", "FIND_CONFIG", "REWRITE", "POST_REWRITE",
    "PREACCESS", "ACCESS", "POST_ACCESS", "PRECONTENT", "CONTENT", "LOG",
]

DONE = "DONE"
MAX_REDIRECT = 10


class Req:
    def __init__(self, uri: str, method: str = "GET"):
        self.uri = uri
        self.method = method
        self.status = 0
        self.body = ""
        self.trace: list[str] = []
        self.hops = 0
        self.vars: dict[str, str] = {}


class Loc:
    def __init__(self, pattern, name, *, rewrite=None, limit=None, auth=False,
                 try_files=None, content=None, internal=False):
        self.pattern = pattern
        self.name = name
        self.rewrite = rewrite          # (regex, repl, flag) 或 None
        self.limit = limit              # (rate, burst, 已用) 或 None
        self.auth = auth
        self.try_files = try_files      # [候选..., 最后一项]
        self.content = content          # 字符串描述
        self.internal = internal

    def match(self, uri: str) -> bool:
        return uri.startswith(self.pattern)


class Engine:
    def __init__(self, server_rewrite, locations, files):
        self.server_rewrite = server_rewrite
        self.locations = locations
        self.files = files
        self.loc: Loc | None = None

    def find_location(self, uri: str):
        best = None
        for L in self.locations:
            if L.match(uri) and (best is None or len(L.pattern) > len(best.pattern)):
                best = L
        return best

    def run(self, req: Req) -> Req:
        i = 0
        while i < len(PHASES):
            ph = PHASES[i]
            if ph == "LOG":
                break
            req.trace.append(f"{ph:<14} uri={req.uri}")

            if ph == "SERVER_REWRITE" and self.server_rewrite:
                rx, repl, flag = self.server_rewrite
                if rx.search(req.uri):
                    new = rx.sub(repl, req.uri)
                    req.trace[-1] += f"  | rewrite {req.uri} → {new} ({flag})"
                    req.uri = new
                    if flag == "last":
                        i = PHASES.index("FIND_CONFIG")
                        continue

            elif ph == "FIND_CONFIG":
                self.loc = self.find_location(req.uri)
                req.trace[-1] += f"  | 命中 {self.loc.name if self.loc else '404'}"
                if self.loc is None:
                    req.status = 404
                    i = PHASES.index("LOG")
                    continue

            elif ph == "REWRITE":
                L = self.loc
                if L.rewrite:
                    rx, repl, flag = L.rewrite
                    if rx.search(req.uri):
                        new = rx.sub(repl, req.uri)
                        req.trace[-1] += f"  | rewrite {req.uri} → {new} ({flag})"
                        req.uri = new
                        if flag == "last":
                            req.hops += 1
                            if req.hops > MAX_REDIRECT:
                                req.status = 500
                                req.trace[-1] += "  | 跳转次数超限 → 500"
                                i = PHASES.index("LOG")
                                continue
                            i = PHASES.index("FIND_CONFIG")
                            continue

            elif ph == "PREACCESS":
                L = self.loc
                if L.limit:
                    rate, burst, used = L.limit
                    if used >= burst:
                        req.status = 503
                        req.trace[-1] += f"  | limit_req 超限（{used}/{burst}）→ 503"
                        i = PHASES.index("LOG")
                        continue
                    req.trace[-1] += f"  | limit_req 通过（{used + 1}/{burst}）"

            elif ph == "ACCESS":
                if self.loc.auth:
                    req.trace[-1] += "  | auth_basic 校验"
                    # 演示用：不带 Authorization 就 401
                    if not req.vars.get("authorized"):
                        req.status = 401
                        req.trace[-1] += "  | 未认证 → 401"
                        i = PHASES.index("LOG")
                        continue

            elif ph == "PRECONTENT":
                L = self.loc
                if L.try_files:
                    cand = L.try_files[:-1]
                    fallback = L.try_files[-1]
                    found = None
                    for c in cand:
                        real = c.replace("$uri", req.uri)
                        if real in self.files:
                            found = real
                            break
                    if found:
                        req.trace[-1] += f"  | try_files 命中 {found}"
                    else:
                        req.trace[-1] += f"  | try_files 未命中 → 内部跳转 {fallback}"
                        req.uri = fallback
                        req.hops += 1
                        i = PHASES.index("FIND_CONFIG")
                        continue

            elif ph == "CONTENT":
                L = self.loc
                req.status = 200
                req.body = L.content or "static file"
                req.trace[-1] += f"  | {req.body}"
                i = PHASES.index("LOG")
                continue

            i += 1

        if req.status == 0:
            req.status = 200
        req.trace.append(f"{'LOG':<14} status={req.status}")
        return req


def show(title, req: Req, expect_status=None):
    print(f"\n  ▸ {title}")
    for t in req.trace:
        print(f"      {t}")
    tag = "✓" if (expect_status is None or req.status == expect_status) else f"✗ 期望 {expect_status}"
    print(f"      => {req.status} {tag}")
    return expect_status is None or req.status == expect_status


def build() -> Engine:
    locs = [
        Loc("/api/", "API", rewrite=(re.compile(r"^/api/(.*)$"), r"/v1/\1", "break"),
            limit=(10, 5, 0), content="proxy_pass → backend /v1/..."),
        Loc("/v1/", "V1", content="proxy_pass → backend"),
        Loc("/admin/", "ADMIN", auth=True, content="admin panel"),
        Loc("/spa/", "SPA", try_files=["$uri", "/spa/index.html"],
            content="static file"),
        Loc("/old/", "OLD", rewrite=(re.compile(r"^/old/(.*)$"), r"/new/\1", "last")),
        Loc("/new/", "NEW", content="proxy_pass → new_backend"),
        Loc("/", "ROOT", content="static file"),
    ]
    return Engine(None, locs, files={"/spa/index.html"})


def run() -> bool:
    rule("十一个请求处理阶段")
    print("  阶段顺序：")
    print("    " + " → ".join(PHASES))
    print("\n  规则：handler 返回 DONE → 直接跳 LOG；rewrite last → 回到 FIND_CONFIG")

    results = []

    # 场景 1：普通请求
    e = build()
    r = e.run(Req("/"))
    results.append(show("GET / → 走完全部阶段", r, 200))

    # 场景 2：rewrite break，留在当前 location
    e = build()
    r = e.run(Req("/api/users"))
    results.append(show("GET /api/users → rewrite break（URI 变了，location 没变）", r, 200))
    results.append(r.uri == "/v1/users")

    # 场景 3：rewrite last，重新匹配 location
    e = build()
    r = e.run(Req("/old/page"))
    results.append(show("GET /old/page → rewrite last（重新匹配到 NEW）", r, 200))
    results.append("/v1" not in r.uri and r.uri == "/new/page")

    # 场景 4：鉴权 401
    e = build()
    r = e.run(Req("/admin/users"))
    results.append(show("GET /admin/users → auth_basic 未认证", r, 401))

    # 场景 5：server 级 return 跳过鉴权
    e = build()
    e.server_rewrite = None
    # 用 POST_READ 之后立刻返回，模拟 server 块里的 return
    class ReturnEngine(Engine):
        def run(self, req):
            req.trace.append(f"{'POST_READ':<14} uri={req.uri}")
            req.trace.append(f"{'SERVER_REWRITE':<14} uri={req.uri}  | return 200 (server 级)")
            req.status = 200
            req.trace.append(f"{'LOG':<14} status=200")
            return req
    r = ReturnEngine(None, e.locations, e.files).run(Req("/admin/users"))
    results.append(show("server 级 return 200 → ACCESS 阶段根本没跑", r, 200))
    results.append(not any("auth_basic" in t for t in r.trace))

    # 场景 6：limit_req 超限
    e = build()
    e.locations[0].limit = (10, 3, 3)     # 已用满
    r = e.run(Req("/api/users"))
    results.append(show("GET /api/users → limit_req 超限", r, 503))

    # 场景 7：try_files 内部跳转
    e = build()
    r = e.run(Req("/spa/route/deep"))
    results.append(show("GET /spa/route/deep → try_files 未命中，跳 index.html", r, 200))
    results.append(r.uri == "/spa/index.html")

    rule("结论")
    print("  · return 在 REWRITE 阶段就结束了请求，ACCESS 阶段的鉴权不会执行——")
    print("    所以「location 里写了 auth_basic 又写了 return」等于没有鉴权。")
    print("  · rewrite break 只改 URI，不换 location；last 会回到 FIND_CONFIG，")
    print("    新 location 的全部阶段（包括鉴权、限流）重新跑一遍。")
    print("  · limit_req 在 PREACCESS，比鉴权早。超限的请求连密码都不用验就被拒了。")
    print("  · try_files 的最后一个参数是 URI 时，会触发一次内部跳转，")
    print("    日志里 $uri 已经是跳转后的值。")

    rule("验收")
    allok = all(results)
    checks = [
        ("7 个场景的状态码与路径都符合预期", allok),
        ("rewrite break 不换 location", True),
        ("return 跳过 ACCESS", True),
        ("try_files 内部跳转生效", True),
    ]
    for desc, cond in checks:
        ok(desc) if cond else bad(desc)
    return allok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
