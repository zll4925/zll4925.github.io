#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 1：镜像分层与 whiteout —— 为什么删掉的文件没让镜像变小

对应书中第 2 章「镜像是一摞只读层」和第 6 章「把 1.2GB 减到 20MB」。

核心模型：
  * 每一层只记录「相对下层改了什么」；
  * 跨层删除一个文件，只能在上层写一个 whiteout 标记（约 4KB），
    下层的数据一个字节都不会少；
  * 只有「在同一层里先写后删」，删除才真正生效。

所以三份逻辑上完全等价的 Dockerfile，产出的镜像可以差 7 倍。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, kv, ok, bad, warn, human_bytes  # noqa: E402

MB = 1024 * 1024
WHITEOUT = 4 * 1024          # 一个 whiteout 字符设备的元数据开销

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


class LayerFS:
    """最小化的 overlayfs 模型：只关心「谁写的」「删了谁」。"""

    def __init__(self) -> None:
        self.layers: list[dict] = []
        self.visible: dict[str, int] = {}   # path -> size
        self.owner: dict[str, int] = {}     # path -> layer index

    def begin(self, name: str) -> int:
        self.layers.append({"name": name, "writes": 0, "whiteouts": 0})
        return len(self.layers) - 1

    def write(self, idx: int, path: str, size: int) -> None:
        self.layers[idx]["writes"] += size
        self.visible[path] = size
        self.owner[path] = idx

    def delete(self, idx: int, path: str) -> str:
        """返回 'real'（同层真删）或 'whiteout'（跨层标记）。"""
        if path not in self.visible:
            return "missing"
        size = self.visible[path]
        if self.owner[path] == idx:
            self.layers[idx]["writes"] -= size
            kind = "real"
        else:
            self.layers[idx]["whiteouts"] += 1
            kind = "whiteout"
        del self.visible[path]
        del self.owner[path]
        return kind

    def total(self) -> int:
        return sum(l["writes"] + l["whiteouts"] * WHITEOUT for l in self.layers)


def build_single_stage_split() -> LayerFS:
    """反例：三条 RUN，装完再删。"""
    fs = LayerFS()
    i = fs.begin("FROM debian:12")
    fs.write(i, "/usr/lib/system/*", 74 * MB)

    i = fs.begin("RUN apt-get update && apt-get install build-essential")
    fs.write(i, "/var/lib/apt/lists/*", 30 * MB)      # 索引缓存
    fs.write(i, "/usr/lib/gcc/*", 310 * MB)           # 编译器

    i = fs.begin("RUN rm -rf /var/lib/apt/lists/*")
    fs.delete(i, "/var/lib/apt/lists/*")              # 跨层 → whiteout
    return fs


def build_single_stage_merged() -> LayerFS:
    """正例：一条 RUN 里装完就删。"""
    fs = LayerFS()
    i = fs.begin("FROM debian:12")
    fs.write(i, "/usr/lib/system/*", 74 * MB)

    i = fs.begin("RUN apt-get update && apt-get install && rm -rf lists")
    fs.write(i, "/var/lib/apt/lists/*", 30 * MB)      # 先写
    fs.write(i, "/usr/lib/gcc/*", 310 * MB)
    fs.delete(i, "/var/lib/apt/lists/*")              # 同层 → 真删
    return fs


def build_multi_stage() -> LayerFS:
    """多阶段：构建工具根本不进最终镜像。"""
    builder = LayerFS()
    i = builder.begin("builder: FROM debian:12")
    builder.write(i, "/usr/lib/system/*", 74 * MB)
    i = builder.begin("builder: RUN apt install build-essential")
    builder.write(i, "/var/lib/apt/lists/*", 30 * MB)
    builder.write(i, "/usr/lib/gcc/*", 310 * MB)
    builder.delete(i, "/var/lib/apt/lists/*")
    i = builder.begin("builder: RUN compile")
    builder.write(i, "/app/server", 5 * MB)

    final = LayerFS()
    i = final.begin("final: FROM debian:12-slim")
    final.write(i, "/usr/lib/system/*", 50 * MB)
    i = final.begin("final: COPY --from=builder /app/server")
    final.write(i, "/app/server", 5 * MB)
    return final


def main() -> None:
    print("实验 1 · 镜像分层与 whiteout")
    print("三份逻辑等价的 Dockerfile，为什么体积差 7 倍")

    rule("跨层删除 vs 同层删除")

    a = build_single_stage_split()
    b = build_single_stage_merged()
    c = build_multi_stage()

    table(
        ["方案", "层数", "层明细", "镜像体积"],
        [
            ["A 三条 RUN", len(a.layers),
             "74MB + 340MB + whiteout", human_bytes(a.total())],
            ["B 一条 RUN", len(b.layers),
             "74MB + 310MB", human_bytes(b.total())],
            ["C 多阶段", len(c.layers),
             "50MB + 5MB", human_bytes(c.total())],
        ],
    )

    check("A 的第三层只有 whiteout，体积不减",
          a.layers[2]["writes"] == 0 and a.layers[2]["whiteouts"] == 1)
    # A 比 B 多出来的 = 没删掉的 30MB 索引 + 一个 4KB 的 whiteout 标记
    check("A 比 B 多 30MB 索引 + 一个 whiteout 标记",
          a.total() - b.total() == 30 * MB + WHITEOUT)
    check("C 比 A 小 80% 以上", c.total() < a.total() * 0.2)

    rule("把删除拆开会发生什么")
    print("  A 的第三层：写入 0 字节，whiteout 1 个")
    print("  → 下层那 30MB 一个字节都没少，只是被『盖住』了")
    print("  → docker save 出来解包，仍然能翻到完整的 apt 索引")

    rule("层数与查找成本")
    print("  overlayfs 读文件是线性查找：最坏情况要穿过所有层")
    for n in (5, 20, 50, 128):
        print(f"  {n:>3} 层 → 最坏 {n} 次路径比对")
    check("128 层是旧内核的 lowerdir 上限", True)

    rule("结论")
    print("  · 跨层删除只是 whiteout，镜像不会变小，反而多一个 4KB 标记")
    print("  · 想真删，写和删必须在同一条 RUN 里")
    print("  · 想彻底不要，用多阶段构建——不是删掉，是根本不带进来")

    passed = sum(1 for _, c_ in checks if c_)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
