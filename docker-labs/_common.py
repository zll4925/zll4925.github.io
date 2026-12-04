#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docker-labs 公共内核：终端输出工具。

设计原则：
1. 零第三方依赖，只用标准库；
2. 所有"常量"都写成可解释的函数，方便对照书里的公式；
3. 所有模拟器都是"复现现象"，不是"复刻真实 Docker 实现"。
"""
from __future__ import annotations

import math
import random


# ----------------------------------------------------------------- 输出工具
def rule(title: str = "", width: int = 74) -> None:
    if title:
        pad = max(0, width - len(title) - 3)
        print("\n" + "─" * 2 + f" {title} " + "─" * pad)
    else:
        print("\n" + "─" * width)


def _w(s) -> int:
    """中文按 2 字符宽计算。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s))


def table(headers, rows, aligns=None) -> None:
    cells = [[str(c) for c in r] for r in rows]
    widths = [_w(h) for h in headers]
    for r in cells:
        for i, c in enumerate(r):
            if i < len(widths):
                widths[i] = max(widths[i], _w(c))

    def line(r, sep=" │ "):
        out = []
        for i, c in enumerate(r):
            pad = widths[i] - _w(c)
            if aligns and i < len(aligns) and aligns[i] == "r":
                out.append(" " * pad + c)
            else:
                out.append(c + " " * pad)
        return sep.join(out).rstrip()

    print(line(headers))
    print("─" * (sum(widths) + 3 * (len(widths) - 1)))
    for r in cells:
        print(line(r))


def kv(label: str, value, note: str = "") -> None:
    tail = f"  {note}" if note else ""
    print(f"  {label:<26} {value}{tail}")


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def bad(msg: str) -> None:
    print(f"  [FAIL] {msg}")


def warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


