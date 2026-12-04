#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 2：构建缓存 —— 为什么只改一行代码，依赖却重装了

对应书中第 5 章「构建缓存：命中条件与失效链」。

核心模型：
  缓存键 = sha256(父层键 + 指令文本 + 输入文件内容哈希)

  因为键里包含父层的键，所以「父层变了 → 子层必然失效」，
  这叫链式失效。层的顺序决定了失效的传播范围。
"""
from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


def h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


@dataclass
class Step:
    name: str
    instr: str
    inputs: str = ""          # 这一层的「输入文件内容哈希」
    duration: float = 0.0     # 未命中时的执行耗时（秒）
    warm_duration: float = None   # 有 cache mount 时的耗时


@dataclass
class Build:
    name: str
    steps: list[Step]
    cache: dict = field(default_factory=dict)
    warm_caches: set = field(default_factory=set)

    def run(self, changed: str = "") -> tuple[list[tuple[str, str, float]], float]:
        """changed: 哪个输入变了（'code' / 'deps' / ''）"""
        key = "root"
        rows, total = [], 0.0
        for st in self.steps:
            inputs = st.inputs
            if changed == "code" and "code" in inputs:
                inputs += "+changed"
            if changed == "deps" and "deps" in inputs:
                inputs += "+changed"
            key = h(key + st.instr + inputs)

            if key in self.cache:
                rows.append((st.name, "CACHED", 0.0))
                continue

            # 未命中：执行这一层
            dur = st.duration
            if st.warm_duration is not None:
                # cache mount 第一次是空的，跑过之后才有包
                if st.instr in self.warm_caches:
                    dur = st.warm_duration
                else:
                    self.warm_caches.add(st.instr)
            self.cache[key] = True
            total += dur
            rows.append((st.name, "REBUILD", dur))
        return rows, total


CODE = "code_v1"
DEPS = "deps_v1"

STEPS_A = [
    Step("FROM node:20-slim", "FROM node:20-slim", "", 0.5),
    Step("COPY . .", "COPY . .", f"code:{CODE},deps:{DEPS}", 0.3),
    Step("RUN npm ci", "RUN npm ci", "", 90.0),
    Step("RUN npm run build", "RUN npm run build", "", 12.0),
]

STEPS_B = [
    Step("FROM node:20-slim", "FROM node:20-slim", "", 0.5),
    Step("COPY package*.json", "COPY package*.json", f"deps:{DEPS}", 0.1),
    Step("RUN npm ci", "RUN npm ci", "", 90.0),
    Step("COPY . .", "COPY . .", f"code:{CODE}", 0.3),
    Step("RUN npm run build", "RUN npm run build", "", 12.0),
]

STEPS_C = [
    Step("FROM node:20-slim", "FROM node:20-slim", "", 0.5),
    Step("COPY package*.json", "COPY package*.json", f"deps:{DEPS}", 0.1),
    Step("RUN --mount=type=cache npm ci", "RUN --mount=type=cache npm ci",
         "cache_mount", 90.0, warm_duration=3.0),
    Step("COPY . .", "COPY . .", f"code:{CODE}", 0.3),
    Step("RUN npm run build", "RUN npm run build", "", 12.0),
]


def scenario(name: str, steps: list[Step], changed: str):
    b = Build(name, steps)
    b.run("")                       # 首次构建，把缓存填满
    rows, total = b.run(changed)
    return b, rows, total


def main() -> None:
    print("实验 2 · 构建缓存与失效链")
    print("同一份应用，三种 Dockerfile 写法，改一行代码的代价差 8 倍")

    rule("首次构建（缓存为空）")
    first = {}
    for name, steps in (("A 单段", STEPS_A), ("B 两段", STEPS_B), ("C 两段+缓存挂载", STEPS_C)):
        b = Build(name, steps)
        _, total = b.run("")
        first[name] = total
        print(f"  {name:<16} {total:6.1f}s")

    rule("场景一：改一行业务代码")
    bA, rowsA, tA = scenario("A", STEPS_A, "code")
    bB, rowsB, tB = scenario("B", STEPS_B, "code")
    bC, rowsC, tC = scenario("C", STEPS_C, "code")
    table(
        ["方案", "层状态", "重建耗时", "相对 A"],
        [
            ["A 单段", "全部 REBUILD", f"{tA:.1f}s", "1.0x"],
            ["B 两段", "最后两层 REBUILD", f"{tB:.1f}s", f"{tA/tB:.1f}x 更快"],
            ["C 两段+缓存", "最后两层 REBUILD", f"{tC:.1f}s", f"{tA/tC:.1f}x 更快"],
        ],
    )
    print("\n  B 的逐层结果：")
    for nm, st, d in rowsB:
        mark = "  " if st == "CACHED" else "→ "
        print(f"    {mark}{nm:<26} {st:<8} {d:5.1f}s")

    check("改代码时 A 要重装依赖（耗时 > 100s）", tA > 100)
    check("改代码时 B 跳过依赖安装（耗时 < 15s）", tB < 15)
    check("B 比 A 快 7 倍以上", tA / tB > 7)

    rule("场景二：改 package.json")
    _, _, tB2 = scenario("B", STEPS_B, "deps")
    _, _, tC2 = scenario("C", STEPS_C, "deps")
    table(
        ["方案", "依赖层", "重建耗时", "说明"],
        [
            ["B 两段", "REBUILD 90s", f"{tB2:.1f}s", "缓存键变了，全量重装"],
            ["C 两段+缓存挂载", "REBUILD 3s", f"{tC2:.1f}s", "重跑但命中包缓存"],
        ],
    )
    check("cache mount 让改依赖的代价从 90s 降到 3s", tB2 / tC2 > 5)

    rule("为什么父层变了子层一定失效")
    print("  缓存键 = sha256(父层键 + 指令 + 输入哈希)")
    print("  父层键变了 → 子层的输入变了 → 子层的键必然不同")
    print("  这就是「链式失效」：一处改动，后面的全废")

    rule("结论")
    print("  · 依赖清单先拷，代码后拷 —— 这一条能省 90% 的构建时间")
    print("  · 但「改依赖」时仍要全量重装，这是 --mount=type=cache 解决的")
    print("  · 顺序不是风格问题，是性能问题")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
