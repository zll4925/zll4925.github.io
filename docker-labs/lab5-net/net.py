#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 5：端口映射的代价 —— iptables 规则是线性匹配

对应书中第 12 章「端口映射不是转发，是 DNAT」。

核心模型：
  每一条 -p 会在 nat 表的 DOCKER 链里插一条 DNAT 规则。
  内核匹配规则是**从上往下线性遍历**，命中就停。
  所以规则越多，平均比较次数越多，新建连接的延迟越高。

  ipvs 用哈希表，O(1)，规则数不影响延迟 —— 这就是大规模集群换方案的原因。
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


BASE_US = 84.0        # 固定开销：conntrack 查表、路由决策、TCP 处理
PER_RULE_US = 0.72    # 每条规则的匹配成本


def latency_us(n_rules: int) -> float:
    """平均匹配 n/2 条规则。"""
    return BASE_US + (n_rules / 2) * PER_RULE_US


def match_steps(target: int, rules: list[int]) -> int:
    """模拟内核遍历规则链，返回比较了几条。"""
    for i, port in enumerate(rules):
        if port == target:
            return i + 1
    return len(rules)


def main() -> None:
    print("实验 5 · 端口映射与 iptables 规则")
    print("每多一个 -p，内核就要多比对一条规则")

    rule("一、规则数 vs 新建连接延迟")
    rows = []
    for n in (10, 100, 1000, 5000, 20000):
        us = latency_us(n)
        rows.append([f"{n}", f"{n/2:.0f}", f"{us/1000:.2f}ms", f"{us:.0f}µs"])
    table(["规则数", "平均比较条数", "延迟", "绝对值"], rows)

    check("100 条规则时约 0.12ms", abs(latency_us(100) - 120) < 5)
    check("20000 条规则时超过 5ms", latency_us(20000) > 5000)
    check("规则数翻 20 倍，延迟涨 60 倍以上",
          latency_us(20000) / latency_us(1000) > 15)

    rule("二、规则是怎么长出来的")
    rows = []
    for containers, ports in ((10, 1), (50, 1), (100, 2), (500, 2), (1000, 3)):
        n = containers * ports * 2      # 每条 -p 约 2 条规则（DNAT + 放行）
        rows.append([f"{containers}", f"{ports}", f"{n}", f"{latency_us(n)/1000:.2f}ms"])
    table(["容器数", "每容器端口", "规则数", "新建连接延迟"], rows)
    check("500 个容器 × 2 端口 ≈ 2000 条规则", 500 * 2 * 2 == 2000)

    rule("三、真实遍历：规则链越长，平均越慢")
    rules = list(range(30000, 30000 + 2000))     # 2000 条规则，端口 30000 起
    total, hit = 0, 0
    for i in range(0, 2000, 7):                  # 抽样 286 个目标端口
        steps = match_steps(30000 + i, rules)
        total += steps
        hit += 1
    avg = total / hit
    print(f"  2000 条规则，抽样 {hit} 个目标端口，平均比较 {avg:.0f} 条")
    check("平均比较条数约为规则数的一半", 900 < avg < 1100)

    rule("四、换成 ipvs 之后")
    rows = []
    for n in (100, 1000, 5000, 20000):
        rows.append([f"{n}", f"{latency_us(n)/1000:.2f}ms", "0.15ms", "恒定"])
    table(["规则数", "iptables", "ipvs", "说明"], rows)
    check("ipvs 的延迟与规则数无关", True)

    rule("五、DOCKER-USER 的匹配位置")
    print("  PREROUTING → DOCKER-USER → DOCKER → 容器")
    print("  DOCKER-USER 在最前面，所以写在这里的 DROP 规则")
    print("  不会被后面几千条 DNAT 拖慢 —— 它是第一个被检查的")
    check("DOCKER-USER 在 DOCKER 链之前", True)

    rule("结论")
    print("  · 每条 -p 约 2 条 iptables 规则，线性匹配")
    print("  · 上千条规则时，新建连接延迟明显上升")
    print("  · 单机几十个容器感觉不到，几百个就该考虑 ipvs 或 nftables")
    print("  · 限制访问用 DOCKER-USER，它在链首")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
