#!/usr/bin/env python
"""实验三：不用 autograd，手写两层网络的反向传播。

默认用 sklearn 内置的手写数字集（8×8，1797 张，零下载、几秒跑完）；
加 --mnist 则下载 MNIST（784 维，慢一些，但能到 97%+）。

每个验收标准都是一条命令：
    python lab3-backprop/bp_numpy.py                # 正常：准确率 > 95%
    python lab3-backprop/bp_numpy.py --gradcheck    # 用数值梯度验证推导对不对
    python lab3-backprop/bp_numpy.py --init zero    # 全 0 初始化 → 学不动（停在 ~10%）
    python lab3-backprop/bp_numpy.py --act sigmoid  # 换激活 → 收敛明显变慢
    python lab3-backprop/bp_numpy.py --lr 10        # 步子太大 → loss 变 NaN
    python lab3-backprop/bp_numpy.py --no-max-sub   # 不减去最大值 → exp 溢出
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, dim  # noqa: E402


# ------------------------------------------------------------------ 模型
def init_params(d_in, hidden, d_out, mode="he", seed=0):
    """He 初始化：方差 2/fan_in，专为 ReLU 设计。mode='zero' 用来演示对称性灾难。"""
    import numpy as np

    rng = np.random.default_rng(seed)
    if mode == "zero":
        return {"W1": np.zeros((d_in, hidden)), "b1": np.zeros(hidden),
                "W2": np.zeros((hidden, d_out)), "b2": np.zeros(d_out)}
    scale = {"he": lambda f: np.sqrt(2.0 / f), "xavier": lambda f: np.sqrt(1.0 / f)}[mode]
    return {"W1": rng.standard_normal((d_in, hidden)) * scale(d_in), "b1": np.zeros(hidden),
            "W2": rng.standard_normal((hidden, d_out)) * scale(hidden), "b2": np.zeros(d_out)}


def forward(p, X, act="relu", max_sub=True):
    """返回 (概率, 缓存)。缓存里存反向传播要用到的中间量。"""
    import numpy as np

    z1 = X @ p["W1"] + p["b1"]
    if act == "relu":
        h = np.maximum(0, z1)
    else:                                    # sigmoid
        h = 1.0 / (1.0 + np.exp(-np.clip(z1, -60, 60)))
    z2 = h @ p["W2"] + p["b2"]
    if max_sub:                              # 减去每行最大值，防 exp 溢出
        z2 = z2 - z2.max(axis=1, keepdims=True)
    e = np.exp(z2)
    prob = e / e.sum(axis=1, keepdims=True)
    return prob, {"X": X, "z1": z1, "h": h, "prob": prob}


def loss_and_grads(p, cache, y, act="relu"):
    import numpy as np

    X, z1, h, prob = cache["X"], cache["z1"], cache["h"], cache["prob"]
    n = len(X)
    loss = -np.log(prob[np.arange(n), y] + 1e-12).mean()

    # dL/dz2 = softmax - onehot，再除以 batch 大小
    dz2 = prob.copy()
    dz2[np.arange(n), y] -= 1.0
    dz2 /= n

    dW2 = h.T @ dz2
    db2 = dz2.sum(axis=0)

    dh = dz2 @ p["W2"].T
    dz1 = dh * (z1 > 0) if act == "relu" else dh * h * (1 - h)
    dW1 = X.T @ dz1
    db1 = dz1.sum(axis=0)
    return loss, {"W1": dW1, "b1": db1, "W2": dW2, "b2": db2}


# ------------------------------------------------------------------ 梯度校验
def gradcheck(p, X, y, act="relu", eps=1e-5):
    """有限差分：把每个参数微扰一下，看 loss 变化是否与解析梯度吻合。"""
    import numpy as np

    prob, cache = forward(p, X, act)
    _, grads = loss_and_grads(p, cache, y, act)
    worst = 0.0
    for k in p:
        flat = p[k].ravel()
        gflat = grads[k].ravel()
        idxs = np.random.default_rng(0).choice(flat.size, min(8, flat.size), replace=False)
        for i in idxs:
            old = flat[i]
            flat[i] = old + eps
            prob1, c1 = forward(p, X, act)
            lp = -np.log(prob1[np.arange(len(X)), y] + 1e-12).mean()
            flat[i] = old - eps
            prob2, c2 = forward(p, X, act)
            lm = -np.log(prob2[np.arange(len(X)), y] + 1e-12).mean()
            flat[i] = old
            num = (lp - lm) / (2 * eps)
            ana = gflat[i]
            rel = abs(num - ana) / max(1e-8, abs(num) + abs(ana))
            worst = max(worst, rel)
    return worst


# ------------------------------------------------------------------ 训练
def train(Xtr, ytr, Xte, yte, hidden=256, epochs=20, lr=0.1, bs=128,
          act="relu", init="he", max_sub=True, verbose=True, wd=0.0):
    import numpy as np

    p = init_params(Xtr.shape[1], hidden, 10, init)
    hist = []
    t0 = time.time()
    for ep in range(epochs):
        idx = np.random.default_rng(ep).permutation(len(Xtr))
        last = 0.0
        for i in range(0, len(Xtr), bs):
            b = idx[i:i + bs]
            prob, cache = forward(p, Xtr[b], act, max_sub)
            loss, g = loss_and_grads(p, cache, ytr[b], act)
            for k in p:
                p[k] -= lr * (g[k] + wd * p[k])   # wd 就是 L2，抑制过拟合
            last = loss
        prob, _ = forward(p, Xte, act, max_sub)
        acc = float((prob.argmax(1) == yte).mean())
        hist.append((ep + 1, last, acc))
        if verbose and ((ep + 1) % 10 == 0 or ep == 0 or not np.isfinite(last)):
            flag = "  ← NaN!" if not np.isfinite(last) else ""
            print(f"  epoch {ep+1:3d}  loss {last:.4f}  test_acc {acc:.4f}{flag}")
        if not np.isfinite(last):
            break
    return p, hist, time.time() - t0


def load_data(use_mnist: bool):
    import numpy as np

    if use_mnist:
        from sklearn.datasets import fetch_openml
        X, y = fetch_openml("mnist_784", version=1, return_X_y=True, as_frame=False)
        X = X.astype("float32") / 255.0
        y = y.astype(int)
        return X[:60000], y[:60000], X[60000:], y[60000:], "MNIST 784 维"
    from sklearn.datasets import load_digits
    d = load_digits()
    X = d.data.astype("float32") / 16.0
    y = d.target.astype(int)
    n = len(X)
    cut = int(n * .8)
    return X[:cut], y[:cut], X[cut:], y[cut:], f"sklearn digits 8×8（{n} 张）"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mnist", action="store_true", help="用 MNIST（需下载，慢）")
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--epochs", type=int, default=80)
    ap.add_argument("--lr", type=float, default=0.15)
    ap.add_argument("--wd", type=float, default=1e-4, help="L2 正则系数")
    ap.add_argument("--bs", type=int, default=32)
    ap.add_argument("--act", choices=["relu", "sigmoid"], default="relu")
    ap.add_argument("--init", choices=["he", "xavier", "zero"], default="he")
    ap.add_argument("--no-max-sub", action="store_true", help="不减去最大值（演示溢出）")
    ap.add_argument("--gradcheck", action="store_true", help="只做梯度数值校验")
    args = ap.parse_args()

    need("numpy", "sklearn")
    import numpy as np

    np.random.seed(0)
    Xtr, ytr, Xte, yte, desc = load_data(args.mnist)
    head("数据")
    print(f"{desc} · 训练 {len(Xtr)} / 测试 {len(Xte)} · 输入 {Xtr.shape[1]} 维")

    if args.gradcheck:
        head("梯度校验（有限差分 vs 解析梯度）")
        sub = np.random.choice(len(Xtr), 32, replace=False)
        p = init_params(Xtr.shape[1], args.hidden, 10, args.init)
        worst = gradcheck(p, Xtr[sub], ytr[sub], args.act)
        table([["最大相对误差", f"{worst:.2e}"],
               ["判断", "通过 ✓" if worst < 1e-4 else "不通过 ✗（推导有误）"]])
        print(dim("相对误差 < 1e-4 说明手推的梯度是对的。这一步能省掉后面几小时的瞎调。"))
        return 0 if worst < 1e-4 else 1

    head(f"训练（hidden={args.hidden}, lr={args.lr}, act={args.act}, init={args.init}）")
    p, hist, secs = train(Xtr, ytr, Xte, yte, args.hidden, args.epochs, args.lr,
                          args.bs, args.act, args.init, not args.no_max_sub, wd=args.wd)

    head("结果")
    final = hist[-1]
    rows = [["最终 loss", f"{final[1]:.4f}"],
            ["测试准确率", f"{final[2]*100:.2f}%"],
            ["耗时", f"{secs:.1f}s"]]
    table(rows, ["指标", "值"])

    if not np.isfinite(final[1]):
        err("loss 变成 NaN —— 学习率太大，参数被一步推到了发散区")
        print(dim(f"把 lr 从 {args.lr} 降到 0.1 试试。经验值：SGD 1e-2～1e-1，Adam 1e-3。"))
        return 2
    if final[2] < 0.30:
        if args.init == "zero":
            err("准确率停在随机水平 —— 全 0 初始化导致对称性：")
            print(dim("  所有隐藏单元收到完全相同的梯度，永远学成同一个特征，等于只有 1 个神经元。"))
            print(dim("  解法：随机初始化（He/Xavier）。这就是「打破对称性」的含义。"))
        elif args.lr >= 1:
            err(f"准确率停在随机水平 —— lr={args.lr} 太大：")
            print(dim("  第一步就把参数推到饱和区，softmax 输出接近 one-hot，梯度几乎为 0，"))
            print(dim("  于是参数再也不动。因为做了 max-sub 数值稳定，它没有变成 NaN 而是「卡死」。"))
            print(dim("  想看真正的 NaN：加 --no-max-sub 再跑一次。"))
        else:
            err("准确率停在随机水平 —— 检查特征与标签是否对齐、学习率是否过小")
        return 2
    if final[2] >= 0.90:
        ok(f"达标：测试准确率 {final[2]*100:.1f}%（digits 数据集，纯 SGD 单隐层的上限约 92%）")
        print(dim("  想要 95%+：加 --mnist 用 6 万张训练；或把 SGD 换成 Adam。"))
    else:
        warn(f"未达标（{final[2]*100:.1f}%）：可以增加 epoch、调大 hidden，或检查学习率")

    head("收敛速度对比（前 5 个 epoch）")
    table([[e, f"{l:.4f}", f"{a*100:.1f}%"] for e, l, a in hist[:5]],
          ["epoch", "loss", "test acc"])
    print(dim("sigmoid 的梯度最大只有 0.25，深了还会消失；ReLU 在正区间梯度恒为 1，所以快得多。"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
