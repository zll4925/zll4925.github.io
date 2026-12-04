#!/usr/bin/env python
"""实验四的 torch 版本：和书里代码一致的「正确写法」。

这个文件是基准。bugs_numpy.py 里的五个 bug，就是往这个骨架上逐个注入错误。
需要 torch（pip install torch）。没有 GPU 也能跑，CPU 上 MNIST 一轮约 20 秒。

用法：
    python lab4-bugs/train_ok.py                  # 正常训练
    python lab4-bugs/train_ok.py --epochs 3       # 少跑几轮
    python lab4-bugs/train_ok.py --checkpoint out.pt
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, table, need, dim  # noqa: E402


def build_model():
    import torch.nn as nn

    return nn.Sequential(
        nn.Flatten(),
        nn.Linear(28 * 28, 256), nn.ReLU(), nn.Dropout(0.3),
        nn.Linear(256, 128), nn.ReLU(), nn.Dropout(0.3),
        nn.Linear(128, 10),          # 注意：这里不接 Softmax，CrossEntropyLoss 内部会做
    )


def get_loaders(bs: int):
    from torch.utils.data import DataLoader
    from torchvision import datasets, transforms

    tf = transforms.Compose([transforms.ToTensor(),
                             transforms.Normalize((0.1307,), (0.3081,))])
    tr = datasets.MNIST("./data", train=True, download=True, transform=tf)
    te = datasets.MNIST("./data", train=False, download=True, transform=tf)
    return (DataLoader(tr, batch_size=bs, shuffle=True, num_workers=0),
            DataLoader(te, batch_size=512, shuffle=False, num_workers=0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs", type=int, default=5)
    ap.add_argument("--bs", type=int, default=64)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--checkpoint", default="")
    args = ap.parse_args()

    need("torch", "torchvision", hint="pip install torch torchvision")
    import torch
    import torch.nn as nn

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    ok(f"device = {dev}")
    tr_loader, te_loader = get_loaders(args.bs)

    model = build_model().to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs)
    lossf = nn.CrossEntropyLoss()

    def evaluate():
        model.eval()                     # 关键：关掉 dropout，BN 用滑动统计量
        correct = total = 0
        total_loss = 0.0
        with torch.no_grad():            # 关键：不建计算图，省显存
            for x, y in te_loader:
                x, y = x.to(dev), y.to(dev)
                out = model(x)
                total_loss += lossf(out, y).item() * len(y)
                correct += (out.argmax(1) == y).sum().item()
                total += len(y)
        return total_loss / total, correct / total

    head("训练")
    hist = []
    t0 = time.time()
    for ep in range(1, args.epochs + 1):
        model.train()                    # 关键：切回训练模式，dropout 才生效
        run_loss = 0.0
        for i, (x, y) in enumerate(tr_loader):
            x, y = x.to(dev), y.to(dev)
            opt.zero_grad(set_to_none=True)   # 关键：清梯度
            out = model(x)
            loss = lossf(out, y)
            loss.backward()
            opt.step()
            run_loss += loss.item()
            if i % 200 == 0:
                print(f"  ep{ep} step{i:4d}  loss {loss.item():.4f}")
        sched.step()
        tl, acc = evaluate()
        hist.append((ep, run_loss / len(tr_loader), tl, acc))
        print(f"  → epoch {ep}: train_loss {run_loss/len(tr_loader):.4f}  "
              f"test_loss {tl:.4f}  test_acc {acc*100:.2f}%")

    head("结果")
    table([[e, f"{trl:.4f}", f"{tel:.4f}", f"{a*100:.2f}%"] for e, trl, tel, a in hist],
          ["epoch", "train loss", "test loss", "test acc"])
    print(dim(f"总耗时 {time.time()-t0:.0f}s"))

    best = max(h[3] for h in hist)
    if best >= 0.97:
        ok(f"达标：最佳准确率 {best*100:.2f}%")
    else:
        warn(f"最佳 {best*100:.2f}%，5 轮通常能到 98%+；检查数据归一化与学习率")

    if args.checkpoint:
        torch.save({"model": model.state_dict(), "epoch": args.epochs}, args.checkpoint)
        ok(f"已保存 {args.checkpoint}")

    print()
    dim("把这五个「关键」逐个删掉，就是 bugs_numpy.py 里的五个 bug：")
    dim("  model.train()/eval()  ← 对应 no-eval")
    dim("  opt.zero_grad()       ← 对应 no-zero-grad")
    dim("  分类头不接 Softmax     ← 对应 double-softmax")
    dim("  lr 合理               ← 对应 lr-huge")
    dim("  loss.item() 存标量     ← 对应 keep-graph")
    return 0


if __name__ == "__main__":
    sys.exit(main())
