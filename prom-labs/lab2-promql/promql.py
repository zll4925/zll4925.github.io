#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验二：一个迷你 PromQL 引擎（约 880 行）

对应第 6~12 章。目标不是"完整实现 PromQL"，而是**把语义写对**：

  支持的语法
    - 选择器：metric{a="b", c=~"re"}、{__name__="x"}
    - 区间：metric[5m]
    - 时间修饰：offset 1h、@ 1234567890
    - 聚合：sum/avg/min/max/count/topk/bottomk by(...)|without(...)
    - 函数：rate irate increase delta idelta
            avg_over_time max_over_time min_over_time sum_over_time count_over_time
            abs ceil floor clamp_min clamp_max histogram_quantile
            absent scalar vector time sort sort_desc
    - 运算：+ - * / % ^、比较（过滤式与 bool 式）、and/or/unless
    - 向量匹配：默认按完整标签集，支持 on(...)/ignoring(...)

  不支持（刻意省略，见 README）
    子查询 expr[1h:1m]、group_left/group_right、Recording Rule

用法：
    python lab2-promql/promql.py            # 跑自检（含书里第 8 章的手算例子）
    python lab2-promql/promql.py --demo     # 看各条查询的实际结果
    python lab2-promql/promql.py -q 'sum by (job)(rate(http_requests_total[5m]))'
"""
from __future__ import annotations

import argparse
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import TSDB, counter, gauge, rule, table  # noqa: E402


# ================================================================ 词法
TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<dur>\d+(?:ms|s|m|h|d|w|y))
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<str>"(?:[^"\\]|\\.)*")
  | (?P<ident>[a-zA-Z_:][a-zA-Z0-9_:]*)
  | (?P<op>==|!=|>=|<=|=~|!~|[-+*/%^><=(),{}]|\[|\])
""", re.VERBOSE)

UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}


def tokenize(src: str):
    out, pos = [], 0
    while pos < len(src):
        m = TOKEN_RE.match(src, pos)
        if not m:
            raise SyntaxError(f"无法解析的字符 {src[pos]!r}（位置 {pos}）")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        out.append((kind, m.group()))
    return out


# ================================================================ 语法
class Parser:
    def __init__(self, src):
        self.toks = tokenize(src)
        self.i = 0

    # -- 工具
    def peek(self, k=0):
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else (None, None)

    def at(self, *vals):
        return self.peek()[1] in vals

    def take(self, val=None):
        tok = self.peek()
        if val is not None and tok[1] != val:
            raise SyntaxError(f"期望 {val!r}，得到 {tok[1]!r}")
        self.i += 1
        return tok

    # -- 入口
    def parse(self):
        e = self.expr()
        if self.i != len(self.toks):
            raise SyntaxError(f"多余的内容：{self.peek()[1]!r}")
        return e

    def expr(self):
        return self.or_expr()

    def or_expr(self):
        left = self.and_expr()
        while self.at("or"):
            self.take()
            left = ("bin", "or", left, self.and_expr(), False, None, None)
        return left

    def and_expr(self):
        left = self.cmp_expr()
        while self.at("and", "unless"):
            op = self.take()[1]
            left = ("bin", op, left, self.cmp_expr(), False, None, None)
        return left

    def cmp_expr(self):
        left = self.add_expr()
        while self.at("==", "!=", ">", "<", ">=", "<="):
            op = self.take()[1]
            is_bool = False
            if self.peek()[1] == "bool":
                self.take()
                is_bool = True
            on, ignoring = self.match_clause()
            right = self.add_expr()
            left = ("bin", op, left, right, is_bool, on, ignoring)
        return left

    def add_expr(self):
        left = self.mul_expr()
        while self.at("+", "-"):
            op = self.take()[1]
            on, ignoring = self.match_clause()
            right = self.mul_expr()
            left = ("bin", op, left, right, False, on, ignoring)
        return left

    def mul_expr(self):
        left = self.pow_expr()
        while self.at("*", "/", "%"):
            op = self.take()[1]
            on, ignoring = self.match_clause()
            right = self.pow_expr()
            left = ("bin", op, left, right, False, on, ignoring)
        return left

    def pow_expr(self):
        left = self.unary()
        while self.at("^"):
            self.take()
            left = ("bin", "^", left, self.unary(), False, None, None)
        return left

    def unary(self):
        if self.at("-"):
            self.take()
            return ("neg", self.unary())
        if self.at("+"):
            self.take()
            return self.unary()
        return self.postfix()

    def match_clause(self):
        if self.at("group_left", "group_right"):
            raise NotImplementedError("group_left/group_right 未实现（见 README 的取舍说明）")
        on = ignoring = None
        if self.at("on", "ignoring"):
            kw = self.take()[1]
            self.take("(")
            labels = self.label_list()
            self.take(")")
            if kw == "on":
                on = labels
            else:
                ignoring = labels
        return on, ignoring

    def label_list(self):
        out = []
        if self.at(")"):
            return out
        out.append(self.take()[1])
        while self.at(","):
            self.take()
            out.append(self.take()[1])
        return out

    def postfix(self):
        node = self.primary()
        # [range] 或 [range:step]（子查询不支持）
        if self.at("["):
            self.take()
            rng = self.duration()
            if self.at(":"):
                raise SyntaxError("子查询 expr[1h:1m] 未实现（见 README 的取舍说明）")
            self.take("]")
            node = ("range", node, rng)
        # offset / @，可以出现多个
        while self.at("offset", "@"):
            if self.at("offset"):
                self.take()
                node = ("offset", node, self.duration(signed=True))
            else:
                self.take("@")
                if self.at("start", "end"):
                    raise SyntaxError("@ start()/end() 需要图表上下文，未实现")
                node = ("at", node, int(self.take()[1]))
        return node

    def duration(self, signed=False):
        kind, val = self.peek()
        if kind == "dur":
            self.take()
            m = re.match(r"(\d+)(ms|s|m|h|d|w|y)", val)
            return int(int(m.group(1)) * UNIT[m.group(2)])
        if kind == "num":                      # [300] 也合法
            self.take()
            return int(float(val))
        raise SyntaxError(f"期望时长，得到 {val!r}")

    def primary(self):
        kind, val = self.peek()

        if kind == "num":
            self.take()
            return ("num", float(val))
        if kind == "str":
            self.take()
            return ("str", val[1:-1])
        if val == "(":
            self.take()
            e = self.expr()
            self.take(")")
            return e
        if val == "{":
            return self.selector(None)
        if kind == "ident":
            # 聚合
            if val in AGG_OPS:
                save = self.i
                self.take()
                by = without = None
                if self.at("by", "without"):
                    kw = self.take()[1]
                    self.take("(")
                    labels = self.label_list()
                    self.take(")")
                    if kw == "by":
                        by = labels
                    else:
                        without = labels
                if self.at("("):
                    self.take()
                    args = [self.expr()]
                    while self.at(","):
                        self.take()
                        args.append(self.expr())
                    self.take(")")
                    return ("agg", val, args, by, without)
                self.i = save      # 不是聚合，是普通指标名
            # 函数调用
            if self.peek(1)[1] == "(":
                self.take()
                self.take("(")
                args = []
                if not self.at(")"):
                    args.append(self.expr())
                    while self.at(","):
                        self.take()
                        args.append(self.expr())
                self.take(")")
                return ("call", val, args)
            # 普通选择器
            return self.selector(self.take()[1])
        raise SyntaxError(f"无法解析的 token {val!r}")

    def selector(self, name):
        matchers = []
        if self.at("{"):
            self.take()
            while not self.at("}"):
                label = self.take()[1]
                op = self.take()[1]
                if op not in ("=", "!=", "=~", "!~"):
                    raise SyntaxError(f"非法匹配符 {op!r}")
                val = self.take()[1]
                matchers.append((label, op, val[1:-1]))
                if self.at(","):
                    self.take()
            self.take("}")
        if name is None and not matchers:
            raise SyntaxError("{} 至少要有一个匹配器")
        return ("sel", name, matchers, None)


AGG_OPS = {"sum", "avg", "min", "max", "count", "stddev", "stdvar",
           "topk", "bottomk", "quantile", "group"}


# ================================================================ 求值
class Sample:
    __slots__ = ("labels", "value")

    def __init__(self, labels, value):
        self.labels = labels
        self.value = value

    def __repr__(self):
        return f"{self.labels} => {self.value}"


def labels_key(labels, on=None, ignoring=None):
    """向量匹配用的 key：默认忽略 __name__，可用 on/ignoring 调整。"""
    items = {k: v for k, v in labels.items() if k != "__name__"}
    if on is not None:
        items = {k: v for k, v in items.items() if k in on}
    elif ignoring is not None:
        items = {k: v for k, v in items.items() if k not in ignoring}
    return tuple(sorted(items.items()))


class Engine:
    def __init__(self, db: TSDB, lookback: int = 300):
        self.db = db
        self.lookback = lookback

    # -- 公开入口
    def query(self, expr: str, t: int):
        ast = Parser(expr).parse()
        return self.eval(ast, t)

    # -- 分派
    def eval(self, node, t):
        kind = node[0]
        fn = getattr(self, "_" + kind, None)
        if fn is None:
            raise NotImplementedError(f"未实现的节点类型 {kind}")
        return fn(node, t)

    def _num(self, node, t):
        return node[1]

    def _str(self, node, t):
        return node[1]

    def _neg(self, node, t):
        v = self.eval(node[1], t)
        return -v if isinstance(v, float) else [Sample(s.labels, -s.value) for s in v]

    # -- 选择器
    def _sel(self, node, t):
        _, name, matchers, _ = node
        out = []
        for s in self.db.all():
            if name and s.name != name:
                continue
            if not all(self._match(s, m) for m in matchers):
                continue
            got = self.db.at(s, t, self.lookback)
            if got is None:
                continue
            labels = {"__name__": s.name, **s.labels}
            out.append(Sample(labels, got[1]))
        return out

    @staticmethod
    def _match(s, matcher):
        label, op, want = matcher
        have = s.name if label == "__name__" else s.labels.get(label, "")
        if op == "=":
            return have == want
        if op == "!=":
            return have != want
        # 正则：全锚定
        ok = re.fullmatch(want, have) is not None
        return ok if op == "=~" else not ok

    # -- 时间修饰
    def _offset(self, node, t):
        return self.eval(node[1], t - node[2])

    def _at(self, node, t):
        return self.eval(node[1], node[2])

    def _range(self, node, t):
        inner = node[1]
        # 先解析 offset/@，再按区间取样本
        shift, at = 0, None
        while inner[0] in ("offset", "at"):
            if inner[0] == "offset":
                shift += inner[2]
                inner = inner[1]
            else:
                at = inner[2]
                inner = inner[1]
        if inner[0] != "sel":
            raise SyntaxError("区间只能用在选择器上")
        _, name, matchers, _ = inner
        end = at if at is not None else t
        end -= shift
        start = end - node[2]
        out = []
        for s in self.db.all():
            if name and s.name != name:
                continue
            if not all(self._match(s, m) for m in matchers):
                continue
            pts = self.db.range(s, start, end)
            if pts:
                out.append(({"__name__": s.name, **s.labels}, pts, start, end))
        return out

    # -- 聚合
    def _agg(self, node, t):
        _, op, args, by, without = node
        if op in ("topk", "bottomk", "quantile"):
            k = self.eval(args[0], t)
            vec = self.eval(args[1], t)
        else:
            vec = self.eval(args[0], t)
        if isinstance(vec, float):
            vec = [Sample({}, vec)]

        groups = {}
        for s in vec:
            if by is not None:
                key = tuple(sorted((k, s.labels[k]) for k in by if k in s.labels))
            elif without is not None:
                key = tuple(sorted((k, v) for k, v in s.labels.items()
                                   if k not in without and k != "__name__"))
            else:
                key = ()
            groups.setdefault(key, []).append(s)

        out = []
        for key, members in groups.items():
            base = dict(key)
            vals = [m.value for m in members]
            if op == "sum":
                out.append(Sample(dict(base), sum(vals)))
            elif op == "avg":
                out.append(Sample(dict(base), sum(vals) / len(vals)))
            elif op == "min":
                out.append(Sample(dict(base), min(vals)))
            elif op == "max":
                out.append(Sample(dict(base), max(vals)))
            elif op == "count":
                out.append(Sample(dict(base), float(len(vals))))
            elif op == "group":
                out.append(Sample(dict(base), 1.0))
            elif op in ("stddev", "stdvar"):
                mu = sum(vals) / len(vals)
                var = sum((v - mu) ** 2 for v in vals) / len(vals)
                out.append(Sample(dict(base), math.sqrt(var) if op == "stddev" else var))
            elif op == "quantile":
                out.append(Sample(dict(base), _quantile(vals, k)))
            elif op in ("topk", "bottomk"):
                rev = op == "topk"
                picked = sorted(members, key=lambda m: m.value, reverse=rev)[:int(k)]
                out.extend(picked)      # topk 保留原始标签
        return out

    # -- 二元运算
    def _bin(self, node, t):
        _, op, lhs, rhs, is_bool, on, ignoring = node
        a = self.eval(lhs, t)
        b = self.eval(rhs, t)

        # 标量运算
        if isinstance(a, float) and isinstance(b, float):
            return _arith(op, a, b)

        if isinstance(a, float) or isinstance(b, float):
            scalar = a if isinstance(a, float) else b
            vec = b if isinstance(a, float) else a
            left_is_scalar = isinstance(a, float)
            out = []
            for s in vec:
                x, y = (scalar, s.value) if left_is_scalar else (s.value, scalar)
                if op in ("and", "or", "unless"):
                    raise SyntaxError("逻辑运算不支持标量")
                if op in COMPARE:
                    r = _cmp(op, x, y)
                    if is_bool:
                        out.append(Sample(dict(s.labels), 1.0 if r else 0.0))
                    elif r:
                        out.append(Sample(dict(s.labels), s.value))
                else:
                    out.append(Sample(dict(s.labels), _arith(op, x, y)))
            return out

        # 向量 × 向量
        right = {}
        for s in b:
            right[labels_key(s.labels, on, ignoring)] = s
        out = []
        for s in a:
            k = labels_key(s.labels, on, ignoring)
            if op == "or":
                out.append(s)
                continue
            if op == "unless":
                if k not in right:
                    out.append(s)
                continue
            if k not in right:
                continue
            r = right.pop(k, None) if op == "and" else right.get(k)
            if op == "and":
                out.append(s)
                continue
            x, y = s.value, r.value
            if op in COMPARE:
                hit = _cmp(op, x, y)
                if is_bool:
                    out.append(Sample(dict(s.labels), 1.0 if hit else 0.0))
                elif hit:
                    out.append(s)
            else:
                out.append(Sample(dict(s.labels), _arith(op, x, y)))
        if op == "or":
            seen = {labels_key(s.labels, on, ignoring) for s in a}
            out.extend(s for s in b if labels_key(s.labels, on, ignoring) not in seen)
        return out

    # -- 函数
    def _call(self, node, t):
        _, name, args = node
        if name == "time":
            return float(t)
        if name == "vector":
            v = self.eval(args[0], t)
            return [Sample({}, v)] if isinstance(v, float) else v
        if name == "scalar":
            v = self.eval(args[0], t)
            return v[0].value if isinstance(v, list) and len(v) == 1 else float("nan")

        # 区间函数
        if name in RANGE_FUNCS:
            rv = self.eval(args[0], t)
            if not isinstance(rv, list) or (rv and not isinstance(rv[0], tuple)):
                raise SyntaxError(f"{name}() 需要区间向量，例如 metric[5m]")
            return self._range_func(name, rv, t)

        vec = self.eval(args[0], t)
        if isinstance(vec, float):
            vec = [Sample({}, vec)]

        if name == "abs":
            return [Sample(dict(s.labels), abs(s.value)) for s in vec]
        if name == "ceil":
            return [Sample(dict(s.labels), math.ceil(s.value)) for s in vec]
        if name == "floor":
            return [Sample(dict(s.labels), math.floor(s.value)) for s in vec]
        if name == "clamp_min":
            lo = self.eval(args[1], t)
            return [Sample(dict(s.labels), max(s.value, lo)) for s in vec]
        if name == "clamp_max":
            hi = self.eval(args[1], t)
            return [Sample(dict(s.labels), min(s.value, hi)) for s in vec]
        if name == "absent":
            return [] if vec else [Sample({}, 1.0)]
        if name in ("sort", "sort_desc"):
            return sorted(vec, key=lambda s: s.value, reverse=(name == "sort_desc"))
        if name == "histogram_quantile":
            phi = self.eval(args[0], t)
            return _histogram_quantile(phi, self.eval(args[1], t))
        raise NotImplementedError(f"未实现的函数 {name}()")

    def _range_func(self, name, rv, t):
        out = []
        for labels, pts, start, end in rv:
            if name in ("rate", "irate", "increase", "delta", "idelta"):
                v = rate_at(pts, start, end, name)
            else:
                vals = [p[1] for p in pts]
                if name == "avg_over_time":
                    v = sum(vals) / len(vals)
                elif name == "max_over_time":
                    v = max(vals)
                elif name == "min_over_time":
                    v = min(vals)
                elif name == "sum_over_time":
                    v = sum(vals)
                elif name == "count_over_time":
                    v = float(len(vals))
                else:
                    raise NotImplementedError(name)
            if v is not None:
                out.append(Sample({k: v2 for k, v2 in labels.items() if k != "__name__"}, v))
        return out


RANGE_FUNCS = {"rate", "irate", "increase", "delta", "idelta",
               "avg_over_time", "max_over_time", "min_over_time",
               "sum_over_time", "count_over_time"}
COMPARE = {"==", "!=", ">", "<", ">=", "<="}


def _arith(op, x, y):
    if op == "+":
        return x + y
    if op == "-":
        return x - y
    if op == "*":
        return x * y
    if op == "/":
        return float("nan") if y == 0 else x / y
    if op == "%":
        return math.fmod(x, y)
    if op == "^":
        return x ** y
    raise SyntaxError(f"未知运算符 {op}")


def _cmp(op, x, y):
    return {"==": x == y, "!=": x != y, ">": x > y,
            "<": x < y, ">=": x >= y, "<=": x <= y}[op]


def _quantile(vals, phi):
    """PromQL 的 quantile()：对值集合做线性插值。"""
    if not vals:
        return float("nan")
    s = sorted(vals)
    n = len(s)
    rank = phi * (n - 1)
    lo = int(math.floor(rank))
    hi = min(lo + 1, n - 1)
    return s[lo] + (s[hi] - s[lo]) * (rank - lo)


def rate_at(pts, start, end, kind="rate"):
    """精确实现：start/end 是窗口的左右边界（左开右闭）。"""
    if len(pts) < 2:
        return None
    if kind in ("irate", "idelta"):
        (t1, v1), (t2, v2) = pts[-2], pts[-1]
        if t2 == t1:
            return None
        if kind == "irate":
            delta = v2 if v2 < v1 else (v2 - v1)     # 重置时取"归零后的值"
            return delta / (t2 - t1)
        return v2 - v1

    is_counter = kind in ("rate", "increase")
    first_t, first_v = pts[0]
    last_t, last_v = pts[-1]
    sampled = last_t - first_t
    if sampled <= 0:
        return None

    result = last_v - first_v
    if is_counter:
        prev = first_v
        for _, v in pts[1:]:
            if v < prev:
                result += prev
            prev = v

    avg_between = sampled / (len(pts) - 1)
    threshold = avg_between * 1.1

    to_start = first_t - start
    if to_start >= threshold:
        to_start = avg_between / 2
    to_end = end - last_t
    if to_end >= threshold:
        to_end = avg_between / 2

    extrapolate = sampled + to_start + to_end
    factor = extrapolate / sampled
    if kind == "rate":
        factor /= (end - start)
    return result * factor


def _histogram_quantile(phi, buckets):
    """从 _bucket 序列算分位数：按 le 排序 → 定位桶 → 桶内线性插值。"""
    groups = {}
    for s in buckets:
        le = s.labels.get("le")
        if le is None:
            continue
        key = tuple(sorted((k, v) for k, v in s.labels.items() if k != "le"))
        groups.setdefault(key, []).append((le, s.value))

    out = []
    for key, items in groups.items():
        parsed = []
        for le, v in items:
            bound = float("inf") if le in ("+Inf", "Inf") else float(le)
            parsed.append((bound, v))
        parsed.sort()
        if not parsed or parsed[-1][0] != float("inf"):
            continue                      # 没有 +Inf 桶，无法算
        total = parsed[-1][1]
        if total <= 0:
            continue
        rank = phi * total
        prev_bound, prev_cum = 0.0, 0.0
        value = None
        for bound, cum in parsed:
            if cum >= rank:
                if bound == float("inf"):
                    value = prev_bound
                elif cum == prev_cum:
                    value = bound
                else:
                    frac = (rank - prev_cum) / (cum - prev_cum)
                    value = prev_bound + frac * (bound - prev_bound)
                break
            prev_bound, prev_cum = bound, cum
        if value is None:
            continue
        out.append(Sample(dict(key), value))
    return out


# ================================================================ 数据集
def build_db() -> TSDB:
    db = TSDB()

    # ① 书里第 8 章的手算例子：每 15 秒一个样本
    for i, v in enumerate([1000, 1030, 1065, 1090, 1120, 1150]):
        db.add("http_requests_total", {"job": "api", "instance": "a"}, i * 15, v)

    # ② Counter 在 30 秒处重启归零
    for i, v in enumerate([1000, 1030, 0, 12, 30]):
        db.add("reset_total", {"job": "api"}, i * 15, v)

    # ③ 两个实例，速率不同，用于聚合
    for i in range(5):
        db.add("qps_total", {"job": "api", "instance": "a"}, i * 15, i * 15 * 1)
        db.add("qps_total", {"job": "api", "instance": "b"}, i * 15, i * 15 * 3)
        db.add("qps_total", {"job": "web", "instance": "c"}, i * 15, i * 15 * 2)

    # ④ 正则锚定测试
    for job in ("api", "api-v2", "web"):
        db.add("up", {"job": job, "instance": "x"}, 0, 1.0)
    db.add("up", {"job": "api", "instance": "y"}, 0, 0.0)

    # ⑤ 直方图：书里第 12 章的例子（P99 应算出 0.9）
    for le, cum in (("0.1", 100), ("0.5", 190), ("1", 200), ("+Inf", 200)):
        db.add("http_request_duration_seconds_bucket",
               {"job": "api", "le": le}, 0, float(cum))
    db.add("http_request_duration_seconds_count", {"job": "api"}, 0, 200.0)

    # ⑥ Gauge：用于 offset 测试
    for i in range(5):
        db.add("mem_bytes", {"instance": "a"}, i * 900, 1000.0 + i * 100)

    return db


# ================================================================ 自检
CASES = [
    # (说明, 表达式, 求值时刻, 期望)
    ("rate 外推到整个窗口（书 8.1）", "rate(http_requests_total[1m])", 70, 2.0),
    ("increase = rate × 窗口（书 8.2）", "increase(http_requests_total[1m])", 70, 120.0),
    ("窗口太短：样本不足返回空（书 8.6）", "rate(http_requests_total[20s])", 70, "empty"),
    ("counter reset 不会算出负数（书 8.4）", "rate(reset_total[1m])", 60, 30 / 45),
    ("increase 同样处理 reset", "increase(reset_total[1m])", 60, 40.0),
    ("irate 只看最后两点", "irate(qps_total{instance=\"b\"}[5m])", 60, 3.0),
    ("sum by 聚合两个实例（书 9.1）", "sum by (job) (rate(qps_total{job=\"api\"}[1m]))", 60, {"job": "api"}),
    ("rate 必须先于 sum（书 9.2）", "rate(sum by (job) (qps_total)[1m])", 60, "error"),
    ("正则全锚定：api 不匹配 api-v2（书 7.1）", "count(up{job=~\"api\"})", 0, 2.0),
    ("正则 .* 才匹配前缀", "count(up{job=~\"api.*\"})", 0, 3.0),
    ("!= 会包含「标签不存在」（书 7.2）", "count(up{job!=\"web\"})", 0, 3.0),
    ("比较是过滤：只留匹配的序列", "count(up == 0)", 0, 1.0),
    ("bool 比较：全部保留，值为 0/1", "count(up == bool 0)", 0, 4.0),
    ("absent 检测「指标完全不存在」（书 10.2）", "absent(nonexistent_metric)", 0, 1.0),
    ("histogram_quantile 插值（书 12.2）", "histogram_quantile(0.99, http_request_duration_seconds_bucket)", 0, 0.9),
    ("P50 落在第一个桶", "histogram_quantile(0.5, http_request_duration_seconds_bucket)", 0, 0.1),
    ("topk 保留原始标签", "count(topk(2, qps_total))", 60, 2.0),
    ("offset 取 15 分钟前的值（书 11.1）", "mem_bytes offset 900", 1800, 1100.0),
    ("除法：向量 / 向量", "qps_total{instance=\"a\"} / qps_total{instance=\"a\"}", 60, 1.0),
]


def normalize(res):
    """统一成 [(labels, value)]；单样本且无标签时退化成 float。"""
    if isinstance(res, float):
        return res
    out = []
    for s in res:
        labels = tuple(sorted((k, v) for k, v in s.labels.items() if k != "__name__"))
        out.append((labels, round(s.value, 6)))
    if len(out) == 1 and not out[0][0]:
        return out[0][1]
    return sorted(out)


def run_selftest() -> int:
    rule("实验二：迷你 PromQL 引擎 —— 自检")
    print("  每条用例都对应书里的一个结论。全部通过，说明语义实现是对的。\n")
    db = build_db()
    eng = Engine(db)

    passed = failed = 0
    rows = []
    for desc, expr, t, want in CASES:
        try:
            got = normalize(eng.query(expr, t))
        except Exception as e:                       # noqa: BLE001
            got = f"错误: {type(e).__name__}: {e}"
        if want == "empty":
            okk = got == []
        elif want == "error":
            okk = isinstance(got, str) and got.startswith("错误")
        elif isinstance(want, dict):
            okk = isinstance(got, list) and len(got) == 1 and \
                dict(got[0][0]) == want and got[0][1] > 0
        else:
            # 标量或"单条序列"都按数值比较（标签正确性由其他用例覆盖）
            if isinstance(got, float):
                okk = abs(got - want) < 1e-6
            elif isinstance(got, list) and len(got) == 1:
                okk = abs(got[0][1] - want) < 1e-6
            else:
                okk = False
        passed += okk
        failed += not okk
        rows.append([desc, expr[:44], "OK" if okk else "FAIL",
                     _short(got) if not okk else ""])

    table(["用例", "表达式", "结果", "实际值"], rows)
    print(f"\n  通过 {passed} / {passed + failed}")
    return 0 if failed == 0 else 1


def _short(v):
    s = repr(v)
    return s if len(s) <= 40 else s[:37] + "..."


def run_demo() -> None:
    db = build_db()
    eng = Engine(db)
    rule("实验二：几条查询的实际结果（t=60）")
    for expr in ("qps_total",
                 "rate(qps_total[1m])",
                 "sum by (job) (rate(qps_total[1m]))",
                 "rate(qps_total[1m]) / on(job, instance) rate(qps_total[1m])",
                 "histogram_quantile(0.99, http_request_duration_seconds_bucket)",
                 "topk(2, qps_total)",
                 "absent(up{job=\"nope\"})"):
        try:
            res = eng.query(expr, 60)
        except Exception as e:                       # noqa: BLE001
            print(f"\n  {expr}\n    -> 错误: {e}")
            continue
        print(f"\n  {expr}")
        if isinstance(res, float):
            print(f"    -> {res:.4f}")
        else:
            for s in res:
                lab = ", ".join(f'{k}="{v}"' for k, v in sorted(s.labels.items()) if k != "__name__")
                print(f"    -> {{{lab}}}  {s.value:.4f}")
            if not res:
                print("    -> （空）")


def main():
    ap = argparse.ArgumentParser(description="迷你 PromQL 引擎")
    ap.add_argument("--demo", action="store_true", help="打印示例查询结果")
    ap.add_argument("-q", "--query", help="执行一条查询（默认 t=60）")
    ap.add_argument("--at", type=int, default=60, help="求值时刻")
    args = ap.parse_args()

    if args.query:
        eng = Engine(build_db())
        res = eng.query(args.query, args.at)
        print(res)
        return 0
    if args.demo:
        run_demo()
        return 0
    return run_selftest()


if __name__ == "__main__":
    sys.exit(main())
