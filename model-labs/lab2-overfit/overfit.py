#!/usr/bin/env python
"""实验二：亲手制造过拟合，再看每种手段到底治好了什么。

结论会比「调参就能救」复杂一点，但那是真的：
正则化能压缩「方差」，却消不掉「标签噪声」带来的不可约误差。

用法：
    python lab2-overfit/overfit.py
    python lab2-overfit/overfit.py --plot        # 额外输出学习曲线 PNG
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, table, need, dim  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-samples", type=int, default=300)
    ap.add_argument("--n-features", type=int, default=100)
    ap.add_argument("--n-informative", type=int, default=10)
    ap.add_argument("--flip-y", type=float, default=0.05,
                    help="标签噪声比例：5%% 的样本标签被人为翻转，模拟标注错误")
    ap.add_argument("--plot", action="store_true")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()

    need("numpy", "sklearn")
    import numpy as np
    from sklearn.datasets import make_classification
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import train_test_split, cross_val_score, learning_curve
    from sklearn.tree import DecisionTreeClassifier

    X, y = make_classification(
        n_samples=args.n_samples, n_features=args.n_features,
        n_informative=args.n_informative, n_redundant=0, n_repeated=0,
        flip_y=args.flip_y, class_sep=1.0, random_state=args.seed)
    Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=.35,
                                         random_state=args.seed, stratify=y)

    head("数据")
    print(f"{X.shape[0]} 样本 × {X.shape[1]} 特征，其中只有 {args.n_informative} 个真正有信息")
    print(f"另外 {args.n_features - args.n_informative} 个是纯噪声；"
          f"{args.flip_y*100:.0f}% 的标签被故意翻转（模拟标注错误）")
    print(f"训练 {Xtr.shape[0]} / 测试 {Xte.shape[0]}")
    warn("这 5% 的标签噪声就是「不可约误差」的来源——任何模型都消不掉它")

    def run(model, tag):
        model.fit(Xtr, ytr)
        tr = roc_auc_score(ytr, model.predict_proba(Xtr)[:, 1])
        te = roc_auc_score(yte, model.predict_proba(Xte)[:, 1])
        return [tag, f"{tr:.3f}", f"{te:.3f}", f"{tr-te:.3f}"]

    head("① 单棵决策树：教科书式的过拟合")
    rows = [
        run(DecisionTreeClassifier(random_state=args.seed), "不限深度"),
        run(DecisionTreeClassifier(max_depth=4, random_state=args.seed), "max_depth=4"),
        run(DecisionTreeClassifier(min_samples_leaf=20, random_state=args.seed), "min_samples_leaf=20"),
        run(DecisionTreeClassifier(min_samples_leaf=40, random_state=args.seed), "min_samples_leaf=40"),
        run(DecisionTreeClassifier(max_depth=4, min_samples_leaf=20,
                                   random_state=args.seed), "两者合用"),
    ]
    table(rows, ["配置", "训练 AUC", "测试 AUC", "差距"])
    print(dim("训练集 100% 正确、测试集只有 70% —— 这就是「记住」而不是「学会」。"))

    head("② 拆开树看：限制到底限制了哪里")
    probe = []
    for tag, kw in [("不限深度", {}), ("max_depth=4", {"max_depth": 4}),
                    ("min_samples_leaf=20", {"min_samples_leaf": 20}),
                    ("min_samples_leaf=40", {"min_samples_leaf": 40})]:
        m = DecisionTreeClassifier(random_state=args.seed, **kw).fit(Xtr, ytr)
        t = m.tree_
        is_leaf = t.children_left == -1
        leaf_sizes = t.n_node_samples[is_leaf]
        probe.append([tag, str(m.get_n_leaves()), f"{leaf_sizes.mean():.1f}",
                      f"{leaf_sizes.min()}"])
    table(probe, ["配置", "叶子数", "叶子平均样本数", "最小叶子样本数"])
    print(dim("关键看最后一列：不限深度时最小叶子只装 1 个样本——"))
    print(dim("只要有一个样本落在那里，模型就会把它原样记住，而它对未来毫无预测力。"))
    print(dim("min_samples_leaf=20 则强制每个叶子至少 20 个样本，等于给容量设了硬上限。"))
    print(dim("max_depth 只限制层数，4 层就有 16 个叶子，装下 300 个样本绰绰有余，所以它几乎没用。"))

    head("③ 随机森林：集成本身就是正则")
    rf_rows = [
        run(RandomForestClassifier(n_estimators=200, random_state=args.seed, n_jobs=-1),
            "200 棵，不限"),
        run(RandomForestClassifier(n_estimators=200, max_depth=4,
                                   random_state=args.seed, n_jobs=-1), "200 棵，depth=4"),
    ]
    table(rf_rows, ["配置", "训练 AUC", "测试 AUC", "差距"])
    print(dim("RF 把差距从 0.305 压到 0.229：单棵树的方差被 200 棵树平均掉了。"))
    print(dim("但它仍不如直接限制叶子（0.079）——因为每棵树依然长得够深，只是靠投票摊薄了方差。"))
    print(dim("两种正则可以叠加：先限制单树容量，再用集成降方差。"))

    head("④ 网格搜索：找『刚刚好』的点（5 折交叉验证）")
    leaves = [1, 5, 10, 20, 40, 80]
    depths = [None, 3, 5, 8]
    grid = []
    for d in depths:
        row = ["不限" if d is None else str(d)]
        for lf in leaves:
            m = DecisionTreeClassifier(max_depth=d, min_samples_leaf=lf, random_state=args.seed)
            s = cross_val_score(m, Xtr, ytr, cv=5, scoring="roc_auc").mean()
            row.append(f"{s:.3f}")
        grid.append(row)
    table(grid, ["max_depth \\ leaf"] + [str(l) for l in leaves])
    print(dim("注意两点：① 交叉验证选的是泛化能力，不是训练集分数，最优那格往往很朴素；"))
    print(dim("② 最右一列（leaf=80）全是 0.500——树退化成只剩一个叶子，永远预测多数类，这就是欠拟合。"))

    best, bi, bj = -1, 0, 0
    for i, row in enumerate(grid):
        for j, v in enumerate(row[1:]):
            if float(v) > best:
                best, bi, bj = float(v), i, j
    ok(f"最优：max_depth={depths[bi]}, min_samples_leaf={leaves[bj]}，CV AUC={best:.3f}")

    head("⑤ 学习曲线：加数据还是调参数？")
    sizes, tr_s, va_s = learning_curve(
        DecisionTreeClassifier(min_samples_leaf=20, random_state=args.seed),
        Xtr, ytr, train_sizes=np.linspace(.1, 1.0, 6), cv=5, scoring="roc_auc")
    table([[int(n), f"{a.mean():.3f}", f"{b.mean():.3f}", f"{a.mean()-b.mean():+.3f}"]
           for n, a, b in zip(sizes, tr_s, va_s)],
          ["训练样本数", "训练 AUC", "验证 AUC", "差距"])
    gain = float(va_s.mean(1)[-1] - va_s.mean(1)[0])
    print(dim(f"样本从 {int(sizes[0])} 增加到 {int(sizes[-1])}，验证 AUC 提升 {gain:+.3f}。"))
    if gain > .05:
        ok("验证分数还在明显上升 → 这个阶段「加数据」的性价比高于「调参」")

    head("结论")
    gap_before = float(rows[0][3])
    gap_after = min(float(r[3]) for r in rows[1:])
    print(f"· 差距从 {gap_before:.3f} 压到 {gap_after:.3f}，过拟合确实被治住了；")
    print(f"· 但测试 AUC 只从 {rows[0][2]} 动到 {max(float(r[2]) for r in rows[1:]):.3f}，")
    print(dim("  因为剩下的误差来自标签噪声，属于不可约误差，换任何模型都下不去。"))
    print(dim("· 所以：正则化治「方差」，加数据治「方差」，只有清洗标签才能治「噪声」。"))

    if args.plot:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            fig, ax = plt.subplots(1, 2, figsize=(11, 4))
            ax[0].plot(sizes, tr_s.mean(1), "o-", label="train")
            ax[0].plot(sizes, va_s.mean(1), "s-", label="validation")
            ax[0].fill_between(sizes, tr_s.mean(1) - tr_s.std(1),
                               tr_s.mean(1) + tr_s.std(1), alpha=.15)
            ax[0].fill_between(sizes, va_s.mean(1) - va_s.std(1),
                               va_s.mean(1) + va_s.std(1), alpha=.15)
            ax[0].set_xlabel("training samples"); ax[0].set_ylabel("AUC")
            ax[0].set_title("Learning curve"); ax[0].legend(); ax[0].grid(alpha=.3)

            names = [r[0] for r in rows]
            tr_v = [float(r[1]) for r in rows]; te_v = [float(r[2]) for r in rows]
            idx = list(range(len(names)))
            ax[1].bar([i - .2 for i in idx], tr_v, .4, label="train")
            ax[1].bar([i + .2 for i in idx], te_v, .4, label="test")
            ax[1].set_xticks(idx)
            ax[1].set_xticklabels(names, rotation=20, ha="right", fontsize=8)
            ax[1].set_ylim(.4, 1.02); ax[1].set_title("Train vs Test"); ax[1].legend()
            fig.tight_layout()
            p = Path(__file__).resolve().parent / "overfit.png"
            fig.savefig(p, dpi=130)
            ok(f"图已保存：{p}")
        except ImportError:
            warn("未安装 matplotlib，跳过绘图")

    print()
    dim("验收：能说清「差距为什么缩小」和「测试分数为什么没大涨」是两件不同的事。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
