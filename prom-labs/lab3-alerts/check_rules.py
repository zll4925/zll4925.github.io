#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验三：告警规则检查器 + 单元测试运行器

对应第 18 章。两个能力：

  1) 静态检查（默认）：扫规则文件里的反模式
       python lab3-alerts/check_rules.py rules/
     —— 12 条规则，对应书里第 14 章的反模式清单

  2) 跑单元测试：
       python lab3-alerts/check_rules.py --test rules/tests/api_test.yml
     —— 用迷你引擎真正求值，验证"该报的报、不该报的不报"
        （等价于 promtool test rules 的一个子集）

依赖：pyyaml
"""
from __future__ import annotations

import argparse
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lab2-promql"))

from _common import TSDB, bad, ok, rule, table, warn  # noqa: E402
from promql import Engine, Parser          # noqa: E402


# ================================================================ 静态检查
RULES = [
    # (编号, 级别, 名称, 判定函数(alert) -> 命中说明 or None)
    ("C01", "error", "缺少 for", lambda a: None if a.get("for") else "没有 for，任何抖动都会触发"),
    ("C02", "error", "缺少 severity",
     lambda a: None if (a.get("labels") or {}).get("severity") else "没有 labels.severity，无法分级路由"),
    ("C03", "error", "缺少 summary",
     lambda a: None if (a.get("annotations") or {}).get("summary") else "没有 annotations.summary，通知里看不出问题"),
    ("C04", "error", "用了 irate",
     lambda a: "irate() 抖动大，告警会反复横跳" if re.search(r"\birate\s*\(", a["expr"]) else None),
    ("C05", "error", "用了 topk 做阈值",
     lambda a: "topk() 排名会变，for 计时被重置，告警永不触发"
     if re.search(r"\btopk\s*\(", a["expr"]) and re.search(r"[<>]", a["expr"]) else None),
    ("C06", "error", "histogram_quantile 没按 le 聚合",
     lambda a: "histogram_quantile 必须 sum by (le)，否则每个实例各算各的"
     if "histogram_quantile" in a["expr"] and not _grouped_by_le(a["expr"]) else None),
    ("C07", "error", "先 sum 后 rate",
     lambda a: "sum() 之后 rate() 会在重启时凭空多算增量"
     if re.search(r"rate\s*\(\s*sum", a["expr"]) else None),
    ("C08", "warn", "对 gauge 用了 rate",
     lambda a: "疑似对 Gauge 求速率（指标名像容量/比率）"
     if re.search(r"rate\s*\([^)]*(_bytes|_ratio|_percent|_usage|_free|_available)\w*(\{|\[)",
                  a["expr"]) else None),
    ("C09", "warn", "聚合没有 by，告警无法定位",
     lambda a: "sum/avg 没有 by(...)，一条告警覆盖所有实例"
     if re.search(r"\b(sum|avg|max|min)\s*\(", a["expr"]) and " by " not in a["expr"] else None),
    ("C10", "warn", "缺少 runbook",
     lambda a: "critical 告警没有 runbook（labels.runbook 或 annotations.runbook_url）"
     if (a.get("labels") or {}).get("severity") == "critical"
     and not _has_runbook(a) else None),
    ("C11", "warn", "缺少 keep_firing_for",
     lambda a: "critical 告警建议加 keep_firing_for，治横跳"
     if (a.get("labels") or {}).get("severity") == "critical" and not a.get("keep_firing_for") else None),
    ("C12", "warn", "severity 取值不规范",
     lambda a: f"severity={sev!r} 不在 critical/warning/info 内"
     if (sev := (a.get("labels") or {}).get("severity")) and sev not in
     ("critical", "warning", "info") else None),
]


def _has_runbook(a: dict) -> bool:
    for where in ("labels", "annotations"):
        d = a.get(where) or {}
        for k in ("runbook", "runbook_url"):
            if "." in str(d.get(k, "")):
                return True
    return False


def _grouped_by_le(expr: str) -> bool:
    """是否真的按 le 分组（不能用子串匹配 —— histogram_quantile 本身就含 "le"）。"""
    for grp in re.findall(r"by\s*\(([^)]*)\)", expr):
        if "le" in [x.strip() for x in grp.split(",")]:
            return True
    return False


def _for_seconds(s) -> int:
    m = re.fullmatch(r"(\d+)(ms|s|m|h|d)?", str(s).strip())
    if not m:
        return 0
    n = int(m.group(1))
    return n * {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2) or "s"]


def _max_window(expr: str) -> int:
    wins = [int(n) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[u]
            for n, u in re.findall(r"\[(\d+)([smhd])\]", expr)]
    return max(wins) if wins else 0


def load_rules(path: str):
    """读规则目录下所有 yml，返回 [(文件名, alert 字典)]。"""
    files = []
    if os.path.isdir(path):
        for f in sorted(os.listdir(path)):
            if f.endswith((".yml", ".yaml")):
                files.append(os.path.join(path, f))
    else:
        files.append(path)

    out = []
    for f in files:
        with open(f, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        for g in doc.get("groups", []):
            for r in g.get("rules", []):
                if "alert" in r:
                    out.append((os.path.basename(f), g.get("name", "?"), r))
    return out


def check(path: str) -> int:
    rule("实验三 · 静态检查")
    alerts = load_rules(path)
    if not alerts:
        warn(f"{path} 里没有找到 alert 规则")
        return 1

    print(f"  共 {len(alerts)} 条告警规则\n")
    findings = []
    for fname, group, a in alerts:
        expr = str(a.get("expr", "")).strip()
        a["expr"] = expr
        try:
            Parser(expr).parse()
            parse_err = None
        except NotImplementedError as e:      # 引擎不支持，不算错
            parse_err = f"（引擎不支持，跳过语法校验：{e}）"
        except SyntaxError as e:
            parse_err = f"表达式语法错误：{e}"

        hit = []
        if parse_err and "语法错误" in parse_err:
            hit.append(("C00", "error", parse_err))
        for code, level, name, fn in RULES:
            try:
                msg = fn(a)
            except Exception as e:            # noqa: BLE001
                msg = f"检查器异常：{e}"
            if msg:
                hit.append((code, level, msg))
        if parse_err and "跳过" in parse_err:
            hit.append(("C99", "info", parse_err))

        for code, level, msg in hit:
            findings.append([fname, a["alert"], code, level, msg])

    seen = {}
    for fname, group, a in alerts:
        seen.setdefault(a["alert"], []).append(fname)
    for name, files in seen.items():
        if len(files) > 1:
            findings.append([",".join(files), name, "C13", "error",
                             f"告警名重复 {len(files)} 次（Alertmanager 会合并成一条，无法区分）"])

    if findings:
        table(["文件", "告警", "编号", "级别", "问题"], findings)
    else:
        ok("没有发现问题")

    errs = sum(1 for f in findings if f[3] == "error")
    wrns = sum(1 for f in findings if f[3] == "warn")
    print(f"\n  error {errs} 条，warn {wrns} 条，共检查 {len(alerts)} 条规则")
    return 0 if errs == 0 else 1


# ================================================================ 单元测试
SERIES_RE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?$')
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"([^"]*)"')


def parse_series(spec: str):
    m = SERIES_RE.match(spec.strip())
    if not m:
        raise ValueError(f"无法解析序列：{spec}")
    name = m.group(1)
    labels = dict(LABEL_RE.findall(m.group(2) or ""))
    return name, labels


def expand_values(spec: str):
    """支持 '0+10x30'、'5x10'、'_x3'（缺数据）、'1 2 3' 三种写法。"""
    spec = str(spec).strip()
    if " " in spec:
        return [float(x) for x in spec.split()]
    m = re.fullmatch(r"([\d.]+)(?:\+([\d.]+))?x(\d+)", spec)
    if m:
        start = float(m.group(1))
        inc = float(m.group(2) or 0)
        n = int(m.group(3))
        return [start + i * inc for i in range(n + 1)]
    if re.fullmatch(r"_x(\d+)", spec):
        return None
    return [float(spec)]


def build_db(test: dict, interval: int) -> TSDB:
    db = TSDB()
    for item in test.get("input_series", []):
        name, labels = parse_series(item["series"])
        vals = expand_values(item["values"])
        if vals is None:
            continue
        for i, v in enumerate(vals):
            db.add(name, labels, i * interval, v)
    return db


def run_tests(path: str) -> int:
    rule("实验三 · 告警单元测试")
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)

    # 载入规则文件（相对测试文件所在目录）
    rule_files = [os.path.join(os.path.dirname(path), f) for f in doc.get("rule_files", [])]
    alerts = {}
    for rf in rule_files:
        for _, _, a in load_rules(rf):
            alerts[a["alert"]] = a
    if not alerts:
        warn("测试文件里没有 rule_files，或规则文件里没有 alert")
        return 1

    default_interval = int(doc.get("evaluation_interval", "1m").rstrip("m")) * 60

    total = failed = 0
    rows = []
    for test in doc.get("tests", []):
        interval = int(str(test.get("interval", "1m")).rstrip("m")) * 60 or default_interval
        db = build_db(test, interval)
        eng = Engine(db, lookback=5 * 60)

        for case in test.get("alert_rule_test", []):
            total += 1
            name = case["alertname"]
            eval_time = _for_seconds(case["eval_time"])
            expect = case.get("exp_alerts", [])
            a = alerts.get(name)
            if a is None:
                rows.append([name, "规则不存在", "FAIL"])
                failed += 1
                continue

            got = _evaluate_alert(eng, a, interval, eval_time)
            okk = _same_alerts(got, expect)
            failed += not okk
            rows.append([name,
                         f"期望 {len(expect)} 条 / 实际 {len(got)} 条" + ("" if okk else f" {got}"),
                         "OK" if okk else "FAIL"])

    table(["告警", "核对", "结果"], rows)
    print(f"\n  通过 {total - failed} / {total}")
    return 0 if failed == 0 else 1


def _evaluate_alert(eng: Engine, alert: dict, interval: int, eval_time: int):
    """从 1 个 interval 开始逐点求值，模拟 for 的累加过程。"""
    for_dur = _for_seconds(alert.get("for", "0s"))
    rule_labels = {k: str(v) for k, v in (alert.get("labels") or {}).items()}
    since = {}
    firing = set()
    t = interval
    while t <= eval_time:
        try:
            res = eng.query(str(alert["expr"]).strip(), t)
        except Exception:                     # noqa: BLE001
            res = []
        now = set()
        if isinstance(res, list):
            for s in res:
                if s.value and s.value == s.value:      # 排除 NaN / 0
                    now.add(tuple(sorted((k, v) for k, v in s.labels.items() if k != "__name__")))
        for key in now:
            since.setdefault(key, t)
            if t - since[key] >= for_dur:
                firing.add(key)
        for key in list(since):
            if key not in now:
                since.pop(key, None)
                firing.discard(key)
        t += interval
    # 规则自身的 labels 会附加到告警上（promtool 的 exp_labels 也含这些）
    return {tuple(sorted({**dict(k), **rule_labels}.items())) for k in firing}


def _same_alerts(got: set, expect: list) -> bool:
    want = set()
    for e in expect:
        labels = dict(e.get("exp_labels", {}))
        want.add(tuple(sorted(labels.items())))
    if not want:
        return not got
    # 期望的标签是"子集"语义：实际可以多出 instance 等
    for w in want:
        if not any(all(kv in g for kv in w) for g in got):
            return False
    return True


def main():
    ap = argparse.ArgumentParser(description="告警规则检查器")
    ap.add_argument("path", nargs="?", default=os.path.join(HERE, "rules"),
                    help="规则目录或文件（默认 rules/）")
    ap.add_argument("--test", help="运行单元测试文件")
    args = ap.parse_args()

    if args.test:
        return run_tests(args.test)
    return check(args.path)


if __name__ == "__main__":
    sys.exit(main())
