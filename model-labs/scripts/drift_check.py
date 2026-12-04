#!/usr/bin/env python
"""数据漂移检测：用 PSI 判断线上输入分布有没有偏离训练时。

用法：
    python scripts/drift_check.py --ref train.csv --cur today.csv
    python scripts/drift_check.py --ref train.csv --cur today.csv --threshold 0.2

不给 --ref/--cur 时，用两份合成数据演示（一份模拟"整体涨价"，一份模拟"新增一批低活跃用户"）。

注意：PSI 只能发现"输入分布变了"，不能告诉你"模型效果掉了"。
效果监控必须等标签回来做回算，通常滞后几天到几周。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, synth_tabular, dim  # noqa: E402


def psi_numeric(ref, cur, bins=10):
    """按参考集的分位数切箱，再比较两边的占比。"""
    import numpy as np

    qs = np.quantile(ref, np.linspace(0, 1, bins + 1))
    qs[0], qs[-1] = -np.inf, np.inf
    qs = np.unique(qs)                       # 常量列会产生重复分位点
    if len(qs) < 3:
        return 0.0
    r = np.histogram(ref, qs)[0] / max(1, len(ref))
    c = np.histogram(cur, qs)[0] / max(1, len(cur))
    r = np.clip(r, 1e-6, None)
    c = np.clip(c, 1e-6, None)
    return float(np.sum((c - r) * np.log(c / r)))


def psi_categorical(ref, cur):
    import numpy as np

    vals = list(dict.fromkeys(list(ref.dropna().unique()) + list(cur.dropna().unique())))
    if len(vals) > 50:                       # 高基数列不适合算 PSI
        return None
    r = ref.value_counts(normalize=True)
    c = cur.value_counts(normalize=True)
    total = 0.0
    for v in vals:
        pr = max(1e-6, float(r.get(v, 0)))
        pc = max(1e-6, float(c.get(v, 0)))
        total += (pc - pr) * np.log(pc / pr)
    return float(total)


def judge(v):
    if v is None:
        return "跳过", "取值过多，建议先做目标编码"
    if v < 0.1:
        return "稳定", ""
    if v < 0.25:
        return "有变化", "观察，检查上游数据源"
    return "显著漂移", "排查原因，考虑重训"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", help="参考集（训练数据）CSV")
    ap.add_argument("--cur", help="当前集（最近数据）CSV")
    ap.add_argument("--threshold", type=float, default=0.25)
    ap.add_argument("--bins", type=int, default=10)
    args = ap.parse_args()

    need("numpy", "pandas")
    import numpy as np
    import pandas as pd

    if args.ref and args.cur:
        ref = pd.read_csv(args.ref)
        cur = pd.read_csv(args.cur)
    else:
        print(dim("未指定文件，用合成数据演示两种典型漂移"))
        ref = synth_tabular(3000, seed=1)
        cur = synth_tabular(800, seed=2).copy()
        rng = np.random.default_rng(3)
        # 漂移 1：整体涨价 35%
        cur["monthly_fee"] = cur["monthly_fee"] * 1.35
        # 漂移 2：新增一批几乎不登录的用户
        cur.loc[rng.choice(len(cur), 200, replace=False), "logins_30d"] = rng.integers(0, 3, 200)

    common = [c for c in ref.columns if c in cur.columns]
    if not common:
        err("两份数据没有共同列")
        return 1

    head("字段概况")
    print(f"参考集 {len(ref)} 行，当前集 {len(cur)} 行，共同列 {len(common)} 个")

    head("PSI 排序（Population Stability Index）")
    rows, drifted = [], []
    for c in common:
        if c in ("user_id", "churn", "cancel_reason"):
            continue
        if pd.api.types.is_numeric_dtype(ref[c]):
            v = psi_numeric(ref[c].dropna().values, cur[c].dropna().values, args.bins)
        else:
            v = psi_categorical(ref[c], cur[c])
        state, action = judge(v)
        if v is not None:
            rows.append([c, f"{v:.4f}", state, action])
            if v >= args.threshold:
                drifted.append((c, v))
        else:
            rows.append([c, "—", state, action])
    rows.sort(key=lambda r: -float(r[1]) if r[1] != "—" else 1e9)
    table(rows, ["列", "PSI", "判断", "建议"])

    head("分布对比（PSI 最高的三列）")
    numeric = [r for r in rows if r[1] != "—"][:3]
    for c, *_ in numeric:
        if not pd.api.types.is_numeric_dtype(ref[c]):
            continue
        a, b = ref[c].dropna(), cur[c].dropna()
        table([[f"均值", f"{a.mean():.2f}", f"{b.mean():.2f}",
                f"{(b.mean()-a.mean())/max(1e-9, a.mean())*100:+.1f}%"],
               ["P50", f"{a.quantile(.5):.2f}", f"{b.quantile(.5):.2f}", ""],
               ["P90", f"{a.quantile(.9):.2f}", f"{b.quantile(.9):.2f}", ""],
               ["P99", f"{a.quantile(.99):.2f}", f"{b.quantile(.99):.2f}", ""]],
              [f"{c}", "参考集", "当前集", "变化"])

    head("结论")
    if drifted:
        warn(f"{len(drifted)} 个特征显著漂移（PSI ≥ {args.threshold}）："
             + "、".join(f"{c}({v:.2f})" for c, v in drifted))
        print(dim("下一步顺序：先确认是「真实业务变化」还是「埋点/采集出错」，"))
        print(dim("前者要考虑重训或调阈值，后者要修数据管道——两件事的处理完全不同。"))
    else:
        ok(f"没有特征超过阈值 {args.threshold}，输入分布稳定")

    print()
    dim("阈值经验：<0.1 稳定，0.1~0.25 观察，>0.25 处理。")
    dim("但别把它当铁律：关键特征 0.15 就该查，边角特征 0.3 也可以先放着。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
