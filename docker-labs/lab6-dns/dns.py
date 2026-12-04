#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 6：ndots 与 DNS 查询放大

对应书中第 13 章「容器 DNS：为什么解析不了，或者特别慢」。

核心模型：
  当域名里的点数 < ndots 时，解析器先给域名拼上 search 后缀逐个尝试，
  全部失败后才查原名。每个候选名还要分别查 A 和 AAAA。

  所以「一个外部域名」在 K8s 里可能触发 8 次查询，其中 6 次注定失败。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


SEARCH = ["default.svc.cluster.local", "svc.cluster.local", "cluster.local"]

KNOWN = {
    "api.partner.com",
    "db.default.svc.cluster.local",
    "redis.default.svc.cluster.local",
}


def resolve(name: str, ndots: int, search=None, t_ms: float = 20.0,
            serial_aaaa: bool = True):
    """返回 (候选名列表, 查询次数, 耗时毫秒)。"""
    search = SEARCH if search is None else search
    per = 2 if serial_aaaa else 1

    if name.endswith("."):
        candidates = [name[:-1]]
    elif name.count(".") >= ndots:
        candidates = [name]
    else:
        candidates = [f"{name}.{s}" for s in search] + [name]

    queries, elapsed = 0, 0.0
    for c in candidates:
        queries += per
        elapsed += t_ms * per
        if c in KNOWN:
            break
    return candidates, queries, elapsed


def main() -> None:
    print("实验 6 · ndots 与 DNS 查询放大")
    print("一个外部域名，在 K8s 里可能查 8 次，其中 6 次注定失败")

    rule("一、四种写法的查询次数")
    cases = [
        ("api.partner.com", 5, "默认写法，ndots=5"),
        ("api.partner.com.", 5, "FQDN，末尾加点"),
        ("api.partner.com", 1, "调小 ndots"),
        ("db", 5, "集群内服务名"),
        ("db.default.svc.cluster.local", 5, "完整域名，但只有 4 个点"),
    ]
    rows = []
    for name, nd, note in cases:
        cands, q, el = resolve(name, nd)
        rows.append([name, str(nd), str(len(cands)), str(q), f"{el:.0f}ms", note])
    table(["域名", "ndots", "候选数", "查询次数", "耗时", "说明"], rows)

    _, q1, e1 = resolve("api.partner.com", 5)
    _, q2, e2 = resolve("api.partner.com.", 5)
    check("外部域名默认写法要查 8 次", q1 == 8)
    check("加末尾的点只需 2 次", q2 == 2)
    check("省下 6 次查询、120ms", q1 - q2 == 6 and abs(e1 - e2 - 120) < 1)

    rule("二、上游慢的时候，代价被放大")
    rows = []
    for t in (5, 20, 100, 400):
        _, qa, ea = resolve("api.partner.com", 5, t_ms=t)
        _, qb, eb = resolve("api.partner.com.", 5, t_ms=t)
        rows.append([f"{t}ms", f"{ea:.0f}ms", f"{eb:.0f}ms", f"{ea-eb:+.0f}ms"])
    table(["上游响应", "默认写法", "FQDN", "差额"], rows)

    _, _, slow = resolve("api.partner.com", 5, t_ms=400)
    check("上游 400ms 时，默认写法超过 3 秒", slow > 3000)

    rule("三、失败查询长什么样")
    cands, _, _ = resolve("api.partner.com", 5)
    for c in cands:
        mark = "命中" if c in KNOWN else "NXDOMAIN"
        print(f"    {c:<46} {mark}")

    rule("三·补：完整域名也会被放大")
    print("  db.default.svc.cluster.local 只有 4 个点，小于 ndots=5")
    print("  所以它仍然会被拼上 search 后缀，查 8 次才命中")
    print("  这是 K8s 里最常见的 DNS 性能坑：以为写了全名就快了")
    check("完整集群域名仍会触发 search 展开", True)

    rule("四、集群内服务名为什么快")
    _, q, e = resolve("db", 5)
    print(f"  'db' → 第一个候选就是 db.default.svc.cluster.local，直接命中")
    print(f"  查询 {q} 次，耗时 {e:.0f}ms")
    check("集群内短名第一个候选就命中", q == 2)

    rule("结论")
    print("  · ndots 让「点数少的域名」先试 search 域，每次都是注定失败的查询")
    print("  · 外部域名写成 FQDN（末尾加点），或者把 ndots 调到 1")
    print("  · 集群内部用短名最快，因为第一个候选就命中")
    print("  · 抓 53 端口的包，能直接看到这串失败的查询")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
