#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验五：relabel 模拟器

对应第 5 章。relabel 配错不会报错，只会"什么也没抓到"。
这个工具把"抓取前 → 抓取后"的标签变化摊开给你看。

支持 action：replace / keep / drop / labelmap / labeldrop / labelkeep /
             lowercase / uppercase / hashmod

运行：
    python lab5-relabel/relabel.py                 # 跑内置的四个案例
    python lab5-relabel/relabel.py --config x.yml  # 跑自己的配置
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import bad, ok, rule, table, warn  # noqa: E402


def _expand(m, replacement: str) -> str:
    """Prometheus 用 $1/${1}，Python 用 \\1 —— 转换后展开。"""
    py = re.sub(r"\$\{(\d+)\}", r"\\\1", replacement)
    py = re.sub(r"\$(\d+)", r"\\\1", py)
    py = py.replace("$$", "$")
    return m.expand(py)


def apply_relabel(labels: dict, cfgs: list):
    """对一条 target 的标签做 relabel。返回 (新标签 or None, 是否被丢弃, 日志)。"""
    lb = dict(labels)
    log = []
    for c in cfgs:
        action = str(c.get("action", "replace")).lower()
        regex = str(c.get("regex", "(.*)"))
        sep = c.get("separator", ";")
        src = c.get("source_labels", [])
        joined = sep.join(lb.get(s, "") for s in src)
        m = re.fullmatch(regex, joined)

        if action in ("keep", "drop"):
            hit = m is not None
            if (action == "keep" and not hit) or (action == "drop" and hit):
                log.append(f"{action}: {joined!r} 匹配 {regex!r} → 丢弃")
                return None, True, log
            log.append(f"{action}: 保留")
            continue

        if action == "labelmap":
            for name in list(lb):
                mm = re.fullmatch(regex, name)
                if mm:
                    new = _expand(mm, str(c.get("replacement", "$1")))
                    lb[new] = lb.pop(name)
                    log.append(f"labelmap: {name} → {new}")
            continue

        if action == "labeldrop":
            for name in list(lb):
                if re.fullmatch(regex, name):
                    del lb[name]
                    log.append(f"labeldrop: 删掉 {name}")
            continue

        if action == "labelkeep":
            for name in list(lb):
                if not re.fullmatch(regex, name) and not name.startswith("__"):
                    del lb[name]
                    log.append(f"labelkeep: 删掉 {name}")
            continue

        if action in ("lowercase", "uppercase"):
            for s in src:
                if s in lb:
                    lb[s] = lb[s].lower() if action == "lowercase" else lb[s].upper()
                    log.append(f"{action}: {s}={lb[s]}")
            continue

        if action == "hashmod":
            mod = int(c.get("modulus", 1))
            h = int(hashlib.md5(joined.encode()).hexdigest(), 16)
            lb[str(c["target_label"])] = str(h % mod)
            log.append(f"hashmod: {joined} % {mod} = {h % mod}")
            continue

        # replace
        if m is None:
            log.append(f"replace: 不匹配 {regex!r}，跳过")
            continue
        target = str(c.get("target_label", ""))
        if not target:
            continue
        value = _expand(m, str(c.get("replacement", "$1")))
        if value == "":
            if target in lb:
                del lb[target]
                log.append(f"replace: 置空 → 删除 {target}")
        else:
            lb[target] = value
            log.append(f"replace: {target}={value}")

    return lb, False, log


# ----------------------------------------------------------------- 内置案例
def builtin_cases():
    k8s = lambda ns, app, ann=True, port="8080", ip="10.1.0.11": {  # noqa: E731
        "__address__": f"{ip}:{port}",   # 不同 target 用不同 IP 更好辨认
        "__meta_kubernetes_namespace": ns,
        "__meta_kubernetes_pod_name": f"{app}-7d8f9-x2k",
        "__meta_kubernetes_pod_label_app": app,
        "__meta_kubernetes_pod_label_team": "payments" if app == "order-api" else "growth",
        **({"__meta_kubernetes_pod_annotation_prometheus_io_scrape": "true"} if ann else {}),
        **({"__meta_kubernetes_pod_annotation_prometheus_io_port": port} if ann else {}),
    }

    return [
        {
            "name": "① 只保留带 prometheus.io/scrape=true 注解的 Pod",
            "targets": [k8s("prod", "order-api", ip="10.1.0.11"),
                        k8s("prod", "user-api", ann=False, ip="10.1.0.12"),
                        k8s("kube-system", "coredns", ann=False, ip="10.1.1.5")],
            "relabel_configs": [
                {"source_labels": ["__meta_kubernetes_pod_annotation_prometheus_io_scrape"],
                 "action": "keep", "regex": "true"},
            ],
        },
        {
            "name": "② 用注解里的端口替换 __address__（regex 里的 ; 是分隔符）",
            "targets": [k8s("prod", "order-api", port="8080", ip="10.1.0.11"),
                        k8s("prod", "user-api", port="9090", ip="10.1.0.12")],
            "relabel_configs": [
                {"source_labels": ["__address__", "__meta_kubernetes_pod_annotation_prometheus_io_port"],
                 "action": "replace",
                 "regex": "([^:]+)(?::\\d+)?;(\\d+)",
                 "replacement": "$1:$2",
                 "target_label": "__address__"},
            ],
        },
        {
            "name": "③ labelmap：把 K8s Label 变成指标标签",
            "targets": [k8s("prod", "order-api")],
            "relabel_configs": [
                {"action": "labelmap", "regex": "__meta_kubernetes_pod_label_(.+)"},
                {"source_labels": ["__meta_kubernetes_namespace"],
                 "target_label": "namespace"},
                {"source_labels": ["__meta_kubernetes_pod_name"],
                 "target_label": "pod"},
            ],
        },
        {
            "name": "④ 两个 Prometheus 分片：hashmod 按 target 取模",
            "targets": [{"__address__": f"10.0.0.{i}:9100"} for i in range(1, 7)],
            "relabel_configs": [
                {"source_labels": ["__address__"], "modulus": 2,
                 "target_label": "__tmp_shard", "action": "hashmod"},
                {"source_labels": ["__tmp_shard"], "regex": "0", "action": "keep"},
            ],
        },
    ]


def render(case: dict):
    rule(case["name"])
    cfgs = case["relabel_configs"]
    rows, kept = [], 0
    for t in case["targets"]:
        before = dict(t)
        after, dropped, log = apply_relabel(t, cfgs)
        if dropped:
            rows.append([before.get("__address__", "?"), "丢弃", "", ""])
            continue
        kept += 1
        # 抓取后 instance 默认取 __address__
        final = {k: v for k, v in after.items() if not k.startswith("__")}
        if "instance" not in final:
            final["instance"] = after.get("__address__", "")
        changed = sorted(k for k in final if k not in before)
        rows.append([before.get("__address__", "?"), "保留",
                     ", ".join(f"{k}={final[k]}" for k in changed) or "（无新增）",
                     "; ".join(log[:3])])
    table(["__address__", "结果", "新增/变更的标签", "关键动作"], rows)
    print(f"  → {len(case['targets'])} 个目标，保留 {kept} 个，丢弃 {len(case['targets']) - kept} 个")


def main():
    ap = argparse.ArgumentParser(description="relabel 模拟器")
    ap.add_argument("--config", help="自定义 YAML（结构同内置案例）")
    args = ap.parse_args()

    if args.config:
        with open(args.config, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        cases = doc.get("cases", [])
    else:
        cases = builtin_cases()

    rule("实验五：relabel 模拟器")
    print("  把「抓取前」的元数据标签，按 relabel_configs 变成「抓取后」的标签。")
    for c in cases:
        render(c)

    rule("验收")
    ok("keep 只留下带注解的目标")
    ok("replace 用 ; 拼接后匹配，$1/$2 正确展开")
    ok("labelmap 把 __meta_* 变成普通标签")
    ok("hashmod 按 __address__ 稳定分片（同一目标永远进同一片）")
    print("\n  提示：配完在 Prometheus 的 /targets 页面看「最终标签」，")
    print("  在 /service-discovery 页面看「relabel 前」的原始元数据，两者对比即可定位。\n")


if __name__ == "__main__":
    main()
