#!/usr/bin/env python
"""实验一：从脏数据到能训的表。

对每一步改动单独打分，让你看见"清洗"到底值多少个点。

用法：
    python lab1-data/pipeline.py                 # 用内置合成数据
    python lab1-data/pipeline.py --csv train.csv  # 用你自己的表（需含目标列）
    python lab1-data/pipeline.py --target churn
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, synth_tabular, need, dim  # noqa: E402

OUT = Path(__file__).resolve().parent / "reports"


# ------------------------------------------------------------------ 体检
def _cat_cols(d):
    """非数值、非时间 = 类别列。

    注意：pandas 3.0 起字符串列的 dtype 是 str，不再是 object，
    所以不能用 `dtype == object` 判断，否则会漏掉全部文本列。
    """
    import pandas as pd

    return [c for c in d.columns
            if not pd.api.types.is_numeric_dtype(d[c])
            and not pd.api.types.is_datetime64_any_dtype(d[c])]


def health_check(df, target: str) -> dict:
    import pandas as pd

    head("第 0 步 · 体检")
    n, m = df.shape
    print(f"行数 {n} · 列数 {m}")

    miss = df.isna().mean().sort_values(ascending=False)
    rows = [[c, f"{r*100:.1f}%", "建议丢弃" if r > .5 else ("需填充" if r > 0 else "完整")]
            for c, r in miss.items() if r > 0]
    if rows:
        table(rows[:10], ["列", "缺失率", "处理"])
    else:
        ok("无缺失值")

    dup = int(df.duplicated().sum())
    (warn if dup else ok)(f"重复行 {dup}")

    # 高基数：类别数 / 行数 > 0.3 且不是 id，做 one-hot 会炸维度
    cat_cols = _cat_cols(df)
    high = [(c, df[c].nunique()) for c in cat_cols
            if df[c].nunique() / n > 0.3 and df[c].nunique() < n]
    for c, k in high:
        warn(f"高基数列 {c}：{k} 个取值（占 {k/n*100:.0f}%），不要 one-hot")
    for c in df.columns:
        if c != target and df[c].nunique() == n:
            print(dim(f"  {c} 每行都不同，是主键，建特征前要丢掉"))

    # 泄漏列：某个取值几乎只出现在一类样本里 → 它是「结果」不是「原因」
    leak_hint = []
    if target in df.columns:
        for c in cat_cols:
            if c == target or df[c].nunique() > 20:
                continue
            ct = df.groupby(target, observed=True)[c].nunique()
            if (ct == 1).any() and df[c].nunique() > 1:
                leak_hint.append(c)
    if leak_hint:
        err("疑似泄漏列：" + ", ".join(leak_hint))
        print("  判断方法：该列的取值几乎只在某一类样本中出现，说明它是「结果」而不是「原因」")

    mem = df.memory_usage(deep=True).sum() / 1e6
    print(dim(f"内存 {mem:.1f} MB"))
    return {"rows": n, "cols": m, "dup": dup, "mem_mb": round(mem, 2),
            "high_card": [c for c, _ in high], "leak": leak_hint}


# ------------------------------------------------------------------ 每一步
def build_steps(df, target: str):
    """返回 [(步骤名, X, 样本数, 说明)]。

    每一步都从原始 df 重新构造，互不污染——否则你无法判断收益来自哪一步。
    """
    import numpy as np
    import pandas as pd

    id_cols = ["user_id"]

    def encode(d):
        """类别列转整数编码。真实项目里高基数列应该用 target/频率编码。"""
        d = d.copy()
        for c in _cat_cols(d):
            d[c] = d[c].astype("category").cat.codes
        return d

    def X_of(d):
        cols = [c for c in d.columns if c != target and c not in id_cols]
        X = encode(d[cols])
        return X.replace([np.inf, -np.inf], 0).fillna(0)

    steps = []

    # ① 原始：只做最基本的数值化，看能到多少
    steps.append(("① 原始数据（缺失当 0）", X_of(df), df[target].astype(int),
                  len(df), "基线，什么都不处理"))

    # ② 去重 + 丢掉缺失超过一半的列
    base = df.drop_duplicates().reset_index(drop=True)
    drop = [c for c in base.columns if c != target and base[c].isna().mean() > .5]
    steps.append((f"② 去重 + 丢高缺失列（-{len(drop)} 列）",
                  X_of(base.drop(columns=drop)), base[target].astype(int), len(base),
                  f"去掉 {len(df)-len(base)} 行重复"))

    # ③ 中位数填充 + 异常值截尾
    d3 = base.copy()
    for c in d3.select_dtypes(include="number").columns:
        if c == target:
            continue
        d3[c] = d3[c].fillna(d3[c].median())
        lo, hi = d3[c].quantile([.001, .999])
        d3[c] = d3[c].clip(lo, hi)
    for c in _cat_cols(d3):
        if c in id_cols:
            continue
        mode = d3[c].mode()
        d3[c] = d3[c].fillna(mode.iloc[0] if len(mode) else "NA")
    steps.append(("③ 中位数填充 + 截尾", X_of(d3), d3[target].astype(int), len(d3),
                  "缺失有语义地补，异常值只压不删"))

    # ④ 加衍生特征（必须在编码之前算，否则 plan 已经变成数字码了）
    d4 = d3.copy()
    added = []
    if {"tickets_30d", "logins_30d"} <= set(d4.columns):
        d4["tickets_per_login"] = d4["tickets_30d"] / (d4["logins_30d"] + 1)
        added.append("tickets_per_login")
    if {"tenure_months", "monthly_fee"} <= set(d4.columns):
        d4["ltv"] = d4["tenure_months"] * d4["monthly_fee"]
        added.append("ltv")
    if {"tickets_30d", "monthly_fee"} <= set(d4.columns):
        # 把领域知识显式写成特征：高价套餐下的工单，杀伤力更大
        d4["tickets_x_highfee"] = d4["tickets_30d"] * (d4["monthly_fee"] > 80).astype(int)
        added.append("tickets_x_highfee")
    if {"monthly_fee", "plan"} <= set(d4.columns):
        med = d4.groupby("plan", observed=True)["monthly_fee"].transform("median")
        d4["fee_vs_plan"] = d4["monthly_fee"] / med.replace(0, np.nan)
        added.append("fee_vs_plan")
    steps.append((f"④ + 衍生特征（{len(added)} 个）", X_of(d4), d4[target].astype(int), len(d4),
                  ", ".join(added)))

    return steps


# ------------------------------------------------------------------ 打分
def evaluate(X, y, seed=42):
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold, cross_val_score
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    X = X.replace([float("inf"), float("-inf")], 0).fillna(0)
    clf = make_pipeline(StandardScaler(),
                        LogisticRegression(max_iter=1000, class_weight="balanced"))
    cv = StratifiedKFold(5, shuffle=True, random_state=seed)
    s = cross_val_score(clf, X, y, cv=cv, scoring="roc_auc")
    return s.mean(), s.std()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", help="输入 CSV；不给则用内置合成数据")
    ap.add_argument("--target", default="churn")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--keep-leak", action="store_true",
                    help="保留泄漏列，亲眼看看 AUC 怎么虚高到 1.0")
    args = ap.parse_args()

    need("numpy", "pandas", "sklearn")
    import pandas as pd

    if args.csv:
        df = pd.read_csv(args.csv)
        ok(f"读取 {args.csv}：{df.shape[0]} 行 {df.shape[1]} 列")
    else:
        df = synth_tabular(1200, args.seed)
        ok(f"生成合成脏表：{df.shape[0]} 行 {df.shape[1]} 列（含缺失/重复/异常/泄漏列）")

    if args.target not in df.columns:
        err(f"目标列 {args.target} 不存在，现有列：{list(df.columns)[:12]}")
        return 1

    info = health_check(df, args.target)

    if info["leak"]:
        if args.keep_leak:
            warn(f"按 --keep-leak 保留泄漏列：{', '.join(info['leak'])}")
            print(dim("  下面的 AUC 会高得不真实——这正是泄漏的可怕之处：它不会报错。"))
        else:
            ok(f"已自动排除泄漏列：{', '.join(info['leak'])}")
            print(dim("  想看泄漏的后果，加 --keep-leak 再跑一次。"))
            df = df.drop(columns=info["leak"])

    head("逐步打分（5 折交叉验证 AUC）")
    rows, prev = [], None
    for name, X, ystep, nrow, note in build_steps(df, args.target):
        mean, std = evaluate(X, ystep, args.seed)
        delta = "" if prev is None else f"{mean-prev:+.3f}"
        rows.append([name, f"{mean:.3f} ± {std:.3f}", delta, str(nrow), f"{X.shape[1]}", note])
        prev = mean
    table(rows, ["步骤", "AUC", "增量", "样本", "维度", "说明"])

    head("换个模型再看：同一份特征，不同模型收益不同")
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.model_selection import cross_val_score
    steps = build_steps(df, args.target)
    gb_rows = []
    for name, X, ystep, nrow, note in steps[-2:]:
        m = HistGradientBoostingClassifier(max_iter=150, random_state=args.seed)
        sc = cross_val_score(m, X, ystep, cv=5, scoring="roc_auc").mean()
        gb_rows.append([name, f"{sc:.3f}"])
    table(gb_rows, ["步骤", "GBDT AUC"])
    print(dim("两个模型都从衍生特征里拿到了分，但路径不同："))
    print(dim("· 线性模型必须由人把「乘积」显式写出来（tickets_x_highfee），否则永远学不到；"))
    print(dim("· 树模型理论上能自己学，但它要靠轴平行切分去逼近乘积关系，1200 条数据还不够。"))
    print(dim("所以这里 GBDT 整体分数反而低于线性模型——不是它弱，是数据量和结构不站在它这边。"))
    print(dim("结论：没有更好的模型，只有更匹配数据结构与数据量的模型。"))

    head("内存优化")
    before = df.memory_usage(deep=True).sum() / 1e6
    d = df.copy()
    for c in _cat_cols(d):
        if d[c].nunique() / len(d) < .5:
            d[c] = d[c].astype("category")
    for c in d.select_dtypes(include="float64").columns:
        d[c] = pd.to_numeric(d[c], downcast="float")
    for c in d.select_dtypes(include="int64").columns:
        d[c] = pd.to_numeric(d[c], downcast="integer")
    after = d.memory_usage(deep=True).sum() / 1e6
    table([["优化前", f"{before:.2f} MB"], ["优化后", f"{after:.2f} MB"],
           ["节省", f"{(1-after/before)*100:.0f}%"]], ["", "内存"])

    OUT.mkdir(exist_ok=True)
    (OUT / "health.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    ok(f"体检报告已写入 {OUT/'health.json'}")
    print()
    dim("验收：正例比例在训练/测试集差异 < 1%；AUC > 0.75；内存下降 60% 以上。")
    dim("注意：真实业务 AUC 在 0.75～0.85 是常态，一上来就 0.95 要先去查泄漏。")
    dim("思考：把 cancel_reason 加进特征，AUC 会跳到 0.99——那不是模型强，是泄漏。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
