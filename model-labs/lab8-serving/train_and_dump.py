#!/usr/bin/env python
"""实验八 · 第一步：训练模型并落盘。

除了 model.pkl，还会写一份 metadata.json。
生产环境里这份元数据比模型本身还重要——出问题时你要能回答
「线上跑的是哪个版本、用什么数据、什么时候训的、阈值是多少」。

用法：
    python lab8-serving/train_and_dump.py
    python lab8-serving/train_and_dump.py --version v2 --out lab8-serving/artifacts
"""
from __future__ import annotations

import argparse
import json
import pickle
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, table, need, synth_tabular, dim  # noqa: E402

HERE = Path(__file__).resolve().parent
FEATURES = ["age", "tenure_months", "monthly_fee", "tickets_30d", "logins_30d"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(HERE / "artifacts"))
    ap.add_argument("--version", default="v1")
    args = ap.parse_args()

    need("numpy", "pandas", "sklearn")
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import train_test_split
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    head("训练数据")
    df = synth_tabular(2000, seed=7)
    # 只保留数值特征：服务化时接口简单，也避免线上编码不一致
    X = df[FEATURES].fillna(df[FEATURES].median())
    y = df["churn"].astype(int)
    Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=.25, random_state=7, stratify=y)
    print(f"{len(df)} 行，特征 {len(FEATURES)} 个：{', '.join(FEATURES)}")

    head("训练")
    model = Pipeline([
        ("scale", StandardScaler()),
        ("clf", LogisticRegression(max_iter=1000, class_weight="balanced")),
    ])
    t0 = time.time()
    model.fit(Xtr, ytr)
    auc = roc_auc_score(yte, model.predict_proba(Xte)[:, 1])
    print(f"耗时 {time.time()-t0:.1f}s，测试 AUC {auc:.3f}")

    # 阈值：按业务选择。这里取「召回优先」的 0.35——漏掉一个流失用户的成本更高
    proba = model.predict_proba(Xte)[:, 1]
    threshold = 0.35
    from sklearn.metrics import precision_score, recall_score
    pred = (proba >= threshold).astype(int)
    table([["AUC", f"{auc:.3f}"],
           ["阈值", f"{threshold}"],
           ["精确率", f"{precision_score(yte, pred):.3f}"],
           ["召回率", f"{recall_score(yte, pred):.3f}"]],
          ["指标", "值"])

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    model_path = out / "model.pkl"
    with model_path.open("wb") as f:
        pickle.dump(model, f)

    meta = {
        "version": args.version,
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "features": FEATURES,
        "threshold": threshold,
        "metrics": {"auc": round(float(auc), 4),
                    "precision": round(float(precision_score(yte, pred)), 4),
                    "recall": round(float(recall_score(yte, pred)), 4)},
        "train_rows": int(len(Xtr)),
        "framework": "scikit-learn",
        "note": "特征顺序必须与 features 一致，服务端会校验长度",
    }
    (out / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                       encoding="utf-8")

    head("产物")
    size = model_path.stat().st_size / 1024
    table([["model.pkl", f"{size:.0f} KB"], ["metadata.json", "已写入"],
           ["版本", args.version]], ["文件", "说明"])
    ok(f"输出目录：{out}")

    # 一条可以直接 curl 的样例，省得手工拼 JSON
    sample = Xte.iloc[0].tolist()
    print()
    dim("试一下（先启动服务）：")
    print(f'  curl -s localhost:8000/predict -H "Content-Type: application/json" \\\n'
          f'    -d \'{{"features": {json.dumps([round(float(v), 2) for v in sample])}}}\'')
    return 0


if __name__ == "__main__":
    sys.exit(main())
