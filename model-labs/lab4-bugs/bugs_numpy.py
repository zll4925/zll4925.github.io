#!/usr/bin/env python
"""实验四：五个训练 bug，用纯 numpy 复现，不需要装 torch。

每个 bug 都能单独打开，观察它造成的现象；`--bug all` 会依次跑一遍并输出对比表。

    python lab4-bugs/bugs_numpy.py                    # 正常基线
    python lab4-bugs/bugs_numpy.py --bug no-zero-grad # 不清零梯度
    python lab4-bugs/bugs_numpy.py --bug no-eval      # 验证时没关 dropout
    python lab4-bugs/bugs_numpy.py --bug double-softmax
    python lab4-bugs/bugs_numpy.py --bug lr-huge
    python lab4-bugs/bugs_numpy.py --bug keep-graph
    python lab4-bugs/bugs_numpy.py --bug all          # 六种情况一张表

想看 torch 版本（和书里代码一致）用 train_ok.py。
"""
from __future__ import annotations

import argparse
import sys
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, dim  # noqa: E402

BUGS = ["no-zero-grad", "no-eval", "double-softmax", "lr-huge", "keep-graph"]

# 每个 bug 的「症状 → 原因 → 修法」，最后打印成对照表
EXPLAIN = {
    "no-zero-grad": ("loss 震荡甚至发散，准确率上不去",
                     "梯度一直累加，等效学习率每步都在变大",
                     "每步更新前把梯度缓冲区清零"),
    "no-eval": ("验证指标偏低且每次都不一样",
                "dropout 在验证时仍然随机丢神经元",
                "验证/推理前切到 eval 模式（关掉 dropout 与 BN 更新）"),
    "double-softmax": ("loss 几乎不动，准确率爬得极慢",
                       "softmax 做了两次，概率被压平，梯度接近 0",
                       "分类头只输出 logits，交叉熵内部自己会做 softmax"),
    "lr-huge": ("loss 变 NaN 或直接卡死在随机水平",
                "一步就把参数推到饱和/发散区",
                "先把 lr 降两个数量级，再用学习率范围测试找合适值"),
    "keep-graph": ("内存随训练步数持续增长，最后 OOM",
                   "把带计算图的中间结果存进了 list，图没被释放",
                   "只存 loss.item() 这种标量，或 detach 后再存"),
}


def softmax(z):
    import numpy as np
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def train(bug: str | None, epochs=15, lr=0.1, bs=64, drop=0.3, seed=0):
    import numpy as np
    from sklearn.datasets import load_digits
    from sklearn.model_selection import train_test_split

    d = load_digits()
    X = d.data.astype("float64") / 16.0
    y = d.target.astype(int)
    Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=.2, random_state=seed, stratify=y)

    rng = np.random.default_rng(seed)
    p = {
        "W1": rng.standard_normal((64, 128)) * np.sqrt(2 / 64), "b1": np.zeros(128),
        "W2": rng.standard_normal((128, 10)) * np.sqrt(2 / 128), "b2": np.zeros(10),
    }

    if bug == "lr-huge":
        lr = 10.0

    grad_buf = {k: np.zeros_like(v) for k, v in p.items()}   # 只有 no-zero-grad 才会用到
    losses, val_acc, val_probs = [], [], []
    saved = []          # keep-graph 用来模拟"没释放的计算图"
    nan = False

    if bug == "keep-graph":
        tracemalloc.start()

    for ep in range(epochs):
        idx = rng.permutation(len(Xtr))
        for i in range(0, len(Xtr), bs):
            b = idx[i:i + bs]
            xb, yb = Xtr[b], ytr[b]

            # ---- 前向 ----
            z1 = xb @ p["W1"] + p["b1"]
            h = np.maximum(0, z1)
            mask = None
            if drop > 0:                       # 训练时一定开 dropout
                mask = (rng.random(h.shape) > drop) / (1 - drop)
                h = h * mask
            z2 = h @ p["W2"] + p["b2"]

            if bug == "double-softmax":
                z2 = softmax(z2)               # 错误：先把 logits 变成概率
            prob = softmax(z2)                 # 交叉熵内部本来就会做一次

            n = len(xb)
            loss = -np.log(prob[np.arange(n), yb] + 1e-12).mean()
            if not np.isfinite(loss):
                nan = True
                break

            # ---- 反向 ----
            dz2 = prob.copy()
            dz2[np.arange(n), yb] -= 1
            dz2 /= n
            gW2 = h.T @ dz2
            gb2 = dz2.sum(0)
            dh = dz2 @ p["W2"].T
            if mask is not None:
                dh = dh * mask                 # dropout 的梯度也要乘 mask
            dz1 = dh * (z1 > 0)
            gW1 = xb.T @ dz1
            gb1 = dz1.sum(0)
            grads = {"W1": gW1, "b1": gb1, "W2": gW2, "b2": gb2}

            if bug == "no-zero-grad":
                for k in grads:                # 错误：忘了清零，梯度一直累加
                    grad_buf[k] += grads[k]
                grads = grad_buf
            for k in p:
                p[k] -= lr * grads[k]

            if bug == "keep-graph":
                saved.append(h)                # 错误：把中间激活存下来不释放
            losses.append(float(loss))

        # ---- 验证 ----
        z1 = Xte @ p["W1"] + p["b1"]
        h = np.maximum(0, z1)
        if bug == "no-eval" and drop > 0:
            h = h * ((rng.random(h.shape) > drop) / (1 - drop))   # 错误：验证时还开 dropout
        pr = softmax(h @ p["W2"] + p["b2"])
        val_probs.append(pr[:, 1].copy())
        val_acc.append(float((pr.argmax(1) == yte).mean()))
        if nan:
            break

    peak_mb = 0.0
    if bug == "keep-graph":
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peak_mb = peak / 1e6

    # 验证指标的抖动：同一份测试集，每轮准确率的标准差
    import numpy as np
    jitter = float(np.std(val_acc[-5:])) if len(val_acc) >= 5 else float(np.std(val_acc))
    return {
        "loss": losses[-1] if losses else float("nan"),
        "acc": val_acc[-1] if val_acc else 0.0,
        "jitter": jitter,
        "nan": nan,
        "peak_mb": peak_mb,
        "curves": (losses, val_acc),
        "n_saved": len(saved),
    }


def describe(bug):
    if bug is None:
        return ["正常", "—", "—", "—"]
    sym, cause, fix = EXPLAIN[bug]
    return [bug, sym, cause, fix]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bug", choices=BUGS + ["all"], help="要复现的 bug；不填则跑正常基线")
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    need("numpy", "sklearn")

    if args.bug == "all":
        head("六种情况对比（同一份数据、同一个初始化）")
        rows, details = [], []
        for bug in [None] + BUGS:
            r = train(bug, args.epochs)
            tag = "正常" if bug is None else bug
            loss_txt = "NaN" if (r["nan"] or not (r["loss"] == r["loss"])) else f"{r['loss']:.4f}"
            rows.append([tag, loss_txt, f"{r['acc']*100:.1f}%",
                         f"{r['jitter']*100:.1f}%",
                         f"{r['peak_mb']:.1f} MB" if bug == "keep-graph" else "—"])
            details.append((bug, r))
        table(rows, ["情况", "最终 loss", "测试准确率", "验证抖动", "内存峰值"])

        head("症状 → 原因 → 修法")
        for bug, _ in details:
            if bug is None:
                continue
            sym, cause, fix = EXPLAIN[bug]
            print(f"\n{bug}")
            print(f"  症状：{sym}")
            print(f"  原因：{cause}")
            print(f"  修法：{fix}")

        base = details[0][1]
        head("对照：正常基线 vs 每个 bug")
        print(f"正常基线：loss {base['loss']:.4f}，准确率 {base['acc']*100:.1f}%，"
              f"验证抖动 {base['jitter']*100:.1f}%")
        print(dim("抖动这一列很关键：正常情况验证准确率应该很稳，"))
        print(dim("no-eval 的抖动会明显变大，因为每次验证丢的神经元都不一样。"))
        return 0

    r = train(args.bug, args.epochs)
    head(f"结果：{'正常基线' if args.bug is None else args.bug}")
    rows = [["最终 loss", "NaN" if r["nan"] else f"{r['loss']:.4f}"],
            ["测试准确率", f"{r['acc']*100:.2f}%"],
            ["验证抖动（后 5 轮 std）", f"{r['jitter']*100:.2f}%"]]
    if args.bug == "keep-graph":
        rows.append(["内存峰值", f"{r['peak_mb']:.1f} MB"])
        rows.append(["未释放的激活", f"{r['n_saved']} 个 batch"])
    table(rows, ["指标", "值"])

    losses, accs = r["curves"]
    if losses:
        head("loss 曲线（每 10% 取一个点）")
        step = max(1, len(losses) // 10)
        pts = [(i, losses[i]) for i in range(0, len(losses), step)][:10]
        table([[i, f"{v:.4f}"] for i, v in pts], ["step", "loss"])

    if args.bug:
        sym, cause, fix = EXPLAIN[args.bug]
        head("诊断")
        print(f"症状：{sym}")
        print(f"原因：{cause}")
        print(f"修法：{fix}")
        if args.bug == "keep-graph":
            print(dim(f"本次存了 {r['n_saved']} 个 batch 的激活，峰值 {r['peak_mb']:.1f} MB。"))
            print(dim("真实训练里这个数字会随步数线性增长，几百步后就是 OOM。"))
    else:
        ok(f"基线正常：准确率 {r['acc']*100:.1f}%，loss {r['loss']:.4f}")

    print()
    dim("验收：能只凭「现象」说出是哪个 bug，而不是靠猜。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
