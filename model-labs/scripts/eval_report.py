#!/usr/bin/env python
"""生成一份能直接交给 leader 的模型评测报告。

只看 AUC 会骗人。这份报告补上三件常被漏掉的事：
PR-AUC（不平衡数据）、概率校准（分数能不能当概率用）、阈值扫描（业务该切在哪）。

用法：
    python scripts/eval_report.py --model lab8-serving/artifacts/model.pkl
    python scripts/eval_report.py --model m.pkl --data test.csv --target churn
"""
from __future__ import annotations

import argparse
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, synth_tabular, dim  # noqa: E402

FEATURES = ["age", "tenure_months", "monthly_fee", "tickets_30d", "logins_30d"]


def ks_stat(y, p) -> float:
    """KS：正负样本累积分布的最大距离。风控里常用，比 AUC 更直观地表示区分度。"""
    import numpy as np

    y = np.asarray(y)
    order = np.argsort(p)
    y = y[order]
    n_pos = max(1, (y == 1).sum())
    n_neg = max(1, (y == 0).sum())
    cum_pos = np.cumsum(y == 1) / n_pos
    cum_neg = np.cumsum(y == 0) / n_neg
    return float(np.max(np.abs(cum_pos - cum_neg)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="lab8-serving/artifacts/model.pkl")
    ap.add_argument("--data", help="测试集 CSV；不给则用合成数据")
    ap.add_argument("--target", default="churn")
    ap.add_argument("--bins", type=int, default=10, help="校准曲线的分箱数")
    args = ap.parse_args()

    need("numpy", "pandas", "sklearn")
    import numpy as np
    import pandas as pd
    from sklearn.metrics import (average_precision_score, brier_score_loss,
                                 confusion_matrix, roc_auc_score, roc_curve)

    mp = Path(args.model)
    if not mp.exists():
        err(f"找不到模型 {mp}，先跑 lab8-serving/train_and_dump.py")
        return 1
    with mp.open("rb") as f:
        model = pickle.load(f)
    ok(f"已加载 {mp.name}")

    if args.data:
        df = pd.read_csv(args.data)
    else:
        df = synth_tabular(2000, seed=99)
        print(dim("未指定 --data，用合成测试集（seed=99，与训练集不同）"))

    if args.target not in df.columns:
        err(f"缺少目标列 {args.target}")
        return 1
    feats = [c for c in FEATURES if c in df.columns]
    X = df[feats].fillna(df[feats].median())
    y = df[args.target].astype(int).values
    p = model.predict_proba(X)[:, 1]

    head("一、区分能力")
    auc = roc_auc_score(y, p)
    ap_score = average_precision_score(y, p)
    ks = ks_stat(y, p)
    base = y.mean()
    table([["AUC", f"{auc:.4f}", "整体排序能力；0.5=随机"],
           ["PR-AUC", f"{ap_score:.4f}", f"正例占 {base*100:.1f}%，随机基线 {base:.3f}"],
           ["KS", f"{ks:.4f}", "> 0.3 通常认为可用"]],
          ["指标", "值", "怎么读"])
    if base < 0.15:
        warn(f"正例只占 {base*100:.1f}%：AUC 会被大量负例抬高，务必同时看 PR-AUC")

    head("二、概率校准（分数能不能当概率用）")
    bins = np.linspace(0, 1, args.bins + 1)
    idx = np.clip(np.digitize(p, bins) - 1, 0, args.bins - 1)
    rows, gaps = [], []
    for b in range(args.bins):
        m = idx == b
        if m.sum() == 0:
            continue
        pred_mean, true_rate = p[m].mean(), y[m].mean()
        rows.append([f"{bins[b]:.1f}～{bins[b+1]:.1f}", str(int(m.sum())),
                     f"{pred_mean:.3f}", f"{true_rate:.3f}", f"{true_rate-pred_mean:+.3f}"])
        gaps.append(abs(true_rate - pred_mean))
    table(rows, ["预测区间", "样本数", "预测均值", "实际正例率", "偏差"])
    ece = float(np.average(gaps)) if gaps else 0
    brier = brier_score_loss(y, p)
    print(f"Brier score {brier:.4f}（越小越好，0.25 相当于全猜 0.5）；ECE≈{ece:.3f}")
    if ece > 0.05:
        warn("校准偏差较大：分数不能直接当概率用，需要 isotonic / Platt 校准")
        print(dim("  业务影响：如果模型说 80% 会流失、实际只有 40%，"))
        print(dim("  按 80% 发挽留券就会亏钱。"))

    head("三、阈值扫描（业务该切在哪）")
    rows = []
    for th in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7):
        pred = (p >= th).astype(int)
        tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
        prec = tp / max(1, tp + fp)
        rec = tp / max(1, tp + fn)
        rows.append([f"{th:.1f}", f"{prec:.3f}", f"{rec:.3f}",
                     f"{(tp+fp)/len(y)*100:.1f}%", f"{tp}", f"{fp}"])
    table(rows, ["阈值", "精确率", "召回率", "命中率", "TP", "FP"])
    print(dim("阈值不是调出来的，是按成本算出来的："))
    print(dim("  漏一个（FN）损失 500 元，误杀一个（FP）成本 20 元 → 阈值应该很低，宁可多拦"))

    head("结论")
    verdict = []
    verdict.append(("可用" if auc >= .75 else "偏弱") + f"（AUC {auc:.3f}）")
    verdict.append(("校准良好" if ece <= .05 else "需校准") + f"（ECE {ece:.3f}）")
    verdict.append("正负样本较平衡" if .15 <= base <= .85 else f"不平衡（正例 {base*100:.1f}%）")
    for v in verdict:
        print("  · " + v)

    print()
    dim("这份报告的三段分别回答：排得准不准、分数可不可信、业务切在哪。")
    dim("只报第一段，是不完整的评测。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
