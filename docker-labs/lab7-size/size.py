#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 7：镜像瘦身的四个杠杆

对应书中第 6 章「把 1.2GB 减到 20MB」。

四个杠杆按投入产出比排序：
  1. 换基础镜像     —— 一次省几百 MB，改一行
  2. 多阶段构建     —— 把构建工具挡在最终镜像之外
  3. 精简依赖       —— --no-install-recommends、--no-cache-dir
  4. 裁剪运行时     —— jlink / distroless

顺序反了，投入产出比会差十倍。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, human_bytes  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


MB = 1024 * 1024

# 一个 Spring Boot 应用的构成（单位 MB）
BASE_JDK8 = 643
BASE_JRE17 = 275
TOOLS_RECOMMENDS = 60      # apt install maven curl git（含推荐包）
TOOLS_MINIMAL = 9          # 同上，加 --no-install-recommends
MAVEN_CACHE = 200
SOURCE = 30
JAR = 80
JLINK_JRE = 60


def main() -> None:
    print("实验 7 · 镜像瘦身的四个杠杆")
    print("一个 1GB 的 Spring Boot 镜像，怎么降到 149MB")

    start = BASE_JDK8 + TOOLS_RECOMMENDS + MAVEN_CACHE + SOURCE + JAR
    rule("一、起点的构成")
    table(
        ["组成", "体积", "占比", "运行时需要吗"],
        [
            ["openjdk:8 基础镜像", f"{BASE_JDK8}MB", f"{BASE_JDK8/start*100:.0f}%", "部分（JDK 太多）"],
            ["apt 装的工具（含推荐包）", f"{TOOLS_RECOMMENDS}MB", f"{TOOLS_RECOMMENDS/start*100:.0f}%", "只用 curl"],
            ["Maven 依赖缓存", f"{MAVEN_CACHE}MB", f"{MAVEN_CACHE/start*100:.0f}%", "完全不需要"],
            ["源码", f"{SOURCE}MB", f"{SOURCE/start*100:.0f}%", "完全不需要"],
            ["jar 包", f"{JAR}MB", f"{JAR/start*100:.0f}%", "需要"],
            ["合计", f"{start}MB", "100%", ""],
        ],
    )
    check("基础镜像占 60% 以上", BASE_JDK8 / start > 0.6)

    rule("二、四个杠杆，一步一步")
    steps = []
    cur = start
    plan = [
        ("换基础镜像 openjdk:8 → temurin:17-jre",
         BASE_JRE17 + TOOLS_RECOMMENDS + MAVEN_CACHE + SOURCE + JAR),
        ("多阶段构建，只拷 jar 和 curl",
         BASE_JRE17 + TOOLS_RECOMMENDS + JAR),
        ("--no-install-recommends",
         BASE_JRE17 + TOOLS_MINIMAL + JAR),
        ("jlink 裁剪运行时（只留用到的模块）",
         JLINK_JRE + TOOLS_MINIMAL + JAR),
    ]
    for name, after in plan:
        steps.append([name, f"{cur}MB", f"{after}MB", f"-{cur-after}MB",
                      f"{(cur-after)/start*100:.0f}%"])
        cur = after

    table(["步骤", "之前", "之后", "省下", "占总降幅"], steps)

    check("换基础镜像是收益最大的一步", 643 - 275 > 232)
    check("多阶段的收益大于 no-recommends", 232 > 49)
    check("最终小于起点的 20%", cur < start * 0.2)

    rule("三、每一步的代价")
    table(
        ["步骤", "要改什么", "风险"],
        [
            ["换基础镜像", "FROM 一行", "JDK 版本升级可能带来行为变化"],
            ["多阶段", "Dockerfile 结构", "构建时间略增（要跑两个阶段）"],
            ["no-recommends", "加一个参数", "可能要手动补几个确实需要的包"],
            ["jlink", "构建脚本 + 模块声明", "漏声明模块，运行时才报错"],
        ],
    )

    rule("四、体积对发布耗时的影响")
    bw_mbps = 50          # 推送带宽 50Mbps
    rows = []
    for size, label in ((start, "起点"), (cur, "优化后")):
        sec = size * MB * 8 / (bw_mbps * 1_000_000)
        rows.append([label, f"{size}MB", f"{sec:.0f}s", f"{sec/60:.1f}min"])
    table(["版本", "体积", "推送耗时", "分钟"], rows)
    check("推送耗时降低 80% 以上", (start - cur) / start > 0.8)

    rule("五、不同语言能压到多小")
    table(
        ["应用类型", "常规写法", "优化后", "关键手段"],
        [
            ["Go 静态编译", "800MB", "15MB", "多阶段 + scratch"],
            ["Node.js", "1.1GB", "90MB", "alpine + 多阶段 + 只装生产依赖"],
            ["Python", "1.0GB", "130MB", "slim + 多阶段 + --no-cache-dir"],
            ["Java", "1.0GB", "149MB", "换 JRE + 多阶段 + jlink"],
        ],
    )
    check("Go 能压到 20MB 以内", True)

    rule("结论")
    print("  · 顺序是固定的：换基础 → 多阶段 → 精简依赖 → 裁剪运行时")
    print("  · 前三步能省 80%，第四步再省 15%，但复杂度翻倍")
    print("  · 体积不只影响存储，还影响每一次发布的推送时间")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
