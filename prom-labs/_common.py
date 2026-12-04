#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""prom-labs 公共内核：指标文本解析、迷你 TSDB、终端输出工具。

设计原则：
1. 零第三方依赖（yaml 可选，只有 lab3 用到）；
2. 数据模型与 Prometheus 一致 —— 同名同标签 = 同一条序列；
3. 所有"常量"都写成可解释的函数，方便对照书里的公式。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field


# ----------------------------------------------------------------- 输出工具
def rule(title: str = "", width: int = 74) -> None:
    if title:
        pad = max(0, width - len(title) - 3)
        print("\n" + "─" * 2 + f" {title} " + "─" * pad)
    else:
        print("\n" + "─" * width)


def table(headers, rows, aligns=None) -> None:
    """打印对齐的表格（中文按 2 字符宽计算）。"""
    def w(s):
        return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s))

    cells = [[str(c) for c in r] for r in rows]
    widths = [w(h) for h in headers]
    for r in cells:
        for i, c in enumerate(r):
            if i < len(widths):
                widths[i] = max(widths[i], w(c))

    def line(r, sep=" │ "):
        out = []
        for i, c in enumerate(r):
            pad = widths[i] - w(c)
            out.append(c + " " * pad)
        return sep.join(out).rstrip()

    print(line(headers))
    print("─" * (sum(widths) + 3 * (len(widths) - 1)))
    for r in cells:
        print(line(r))


def kv(label: str, value, note: str = "") -> None:
    tail = f"  {note}" if note else ""
    print(f"  {label:<28} {value}{tail}")


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def bad(msg: str) -> None:
    print(f"  [FAIL] {msg}")


# ----------------------------------------------------------------- 数据模型
@dataclass
class Series:
    """一条时间序列：指标名 + 标签集合 + 样本。"""
    name: str
    labels: dict = field(default_factory=dict)
    samples: list = field(default_factory=list)   # [(ts:int, value:float)]

    @property
    def key(self) -> tuple:
        return (self.name, tuple(sorted(self.labels.items())))

    def label_str(self, skip=()) -> str:
        items = [f'{k}="{v}"' for k, v in sorted(self.labels.items()) if k not in skip]
        return "{" + ", ".join(items) + "}" if items else ""

    def __repr__(self):
        return f"{self.name}{self.label_str()}"


class TSDB:
    """内存版时序库。只管"存和取"，不算任何东西。"""

    def __init__(self):
        self._series: dict[tuple, Series] = {}
        self.sample_count = 0

    # -- 写入
    def add(self, name: str, labels: dict, ts: int, value: float) -> None:
        s = Series(name, dict(labels))
        s = self._series.setdefault(s.key, s)
        if s.samples and ts <= s.samples[-1][0]:
            # 同一时间戳覆盖，保持升序 —— 和真实 TSDB 的语义一致
            if ts == s.samples[-1][0]:
                s.samples[-1] = (ts, value)
                return
        s.samples.append((ts, value))
        self.sample_count += 1

    def load_exposition(self, text: str, ts: int) -> int:
        """加载 Prometheus 文本格式，返回解析到的样本数。"""
        n = 0
        for name, labels, value in parse_exposition(text):
            self.add(name, labels, ts, value)
            n += 1
        return n

    # -- 读取
    def all(self) -> list:
        return list(self._series.values())

    def series_count(self) -> int:
        return len(self._series)

    def select(self, name=None, matchers=None) -> list:
        """按指标名 + 标签匹配器筛选序列。matchers 形如 {"job": "node"}。"""
        out = []
        for s in self._series.values():
            if name and s.name != name:
                continue
            if matchers and not all(s.labels.get(k) == v for k, v in matchers.items()):
                continue
            out.append(s)
        return out

    def at(self, s: Series, ts: int, lookback: int = 300):
        """瞬时取值：返回 (ts, value) 或 None（模拟 5 分钟 lookback）。"""
        for t, v in reversed(s.samples):
            if t <= ts and ts - t <= lookback:
                return (t, v)
            if t <= ts - lookback:
                break
        return None

    def range(self, s: Series, start: int, end: int):
        """区间取值：(start, end]，与 PromQL 的左开右闭一致。"""
        return [(t, v) for t, v in s.samples if start < t <= end]


# ----------------------------------------------------------------- 解析
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')


def parse_line(line: str):
    """解析一行 exposition 文本 -> (name, labels, value) 或 None。"""
    line = line.strip()
    if not line or line.startswith("#"):
        return None

    # 取最后一个空白前的部分是 "name{labels}"，之后是数值（可能带时间戳）
    parts = line.rsplit(None, 2)
    if len(parts) >= 2:
        head, value = parts[0], parts[1]
    else:
        return None

    try:
        val = float(value)
    except ValueError:
        try:
            val = float("nan") if value in ("NaN", "nan") else float("inf")
        except ValueError:
            return None

    brace = head.find("{")
    if brace == -1:
        return head, {}, val

    name = head[:brace]
    inner = head[brace + 1:head.rfind("}")]
    labels = {m.group(1): _unescape(m.group(2)) for m in _LABEL_RE.finditer(inner)}
    return name, labels, val


def _unescape(s: str) -> str:
    return s.replace('\\\\', '\\').replace('\\"', '"').replace('\\n', '\n')


def parse_exposition(text: str):
    """解析一段 exposition 文本，逐个产出 (name, labels, value)。"""
    for line in text.splitlines():
        r = parse_line(line)
        if r:
            yield r


# ----------------------------------------------------------------- 生成器
def counter(start: float, rate_per_sec: float, seconds: int, step: int = 15,
            noise: float = 0.0, reset_at=None, seed: int = 0):
    """生成 Counter 样本（严格单调，可选在 reset_at 处归零）。"""
    import random
    rng = random.Random(seed)
    out, v, t = [], float(start), 0
    while t <= seconds:
        if reset_at is not None and t == reset_at:
            v = 0.0
        out.append((t, round(v, 3)))
        jitter = 1 + (rng.uniform(-noise, noise) if noise else 0)
        v += rate_per_sec * step * jitter
        t += step
    return out


def gauge(base: float, seconds: int, step: int = 15, drift: float = 0.0,
          wave: float = 0.0, period: int = 3600, seed: int = 0):
    """生成 Gauge 样本：线性漂移 + 正弦波动。"""
    import random
    rng = random.Random(seed)
    out, t = [], 0
    while t <= seconds:
        v = base + drift * t + wave * math.sin(2 * math.pi * t / period)
        v += rng.uniform(-0.002, 0.002) * abs(base or 1)
        out.append((t, round(v, 3)))
        t += step
    return out


def histogram_samples(buckets, weights):
    """给一组桶权重，返回累积计数列表（len = len(buckets) + 1，最后一个是 +Inf）。"""
    cum, out = 0, []
    for w in weights:
        cum += w
        out.append(cum)
    return out


# ----------------------------------------------------------------- 公式
def series_estimate(label_values: dict) -> int:
    """series 数 = 各标签取值数量的乘积。"""
    n = 1
    for v in label_values.values():
        n *= v
    return n


def memory_bytes(series: int, per_series_kb: float = 4.0, factor: float = 1.5) -> int:
    return int(series * per_series_kb * 1024 * factor)


def disk_bytes(series: int, interval: int, days: int, bytes_per_sample: float = 1.5) -> int:
    sps = series / interval
    return int(sps * 86400 * days * bytes_per_sample)


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"


def fmt_pct(x: float, digits: int = 2) -> str:
    return f"{x * 100:.{digits}f}%"
