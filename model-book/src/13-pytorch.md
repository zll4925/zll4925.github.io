# 第 13 章　PyTorch:一个训练循环的解剖

<!-- part: 第四部分 · 深度学习 -->

PyTorch 的代码看起来很模板化,但每一行都有存在的理由。这一章把标准训练循环拆成七块,逐块讲清"为什么这么写、写错会怎样"。

## 13.1 最小可运行骨架

先看一个完整的、能跑的训练脚本。后面所有内容都是对它某一部分的展开:

```python
import torch
import torch.nn as nn
from torch.utils.data import DataLoader

device = "cuda" if torch.cuda.is_available() else "cpu"

model = nn.Sequential(
    nn.Linear(784, 256), nn.ReLU(), nn.Dropout(0.2),
    nn.Linear(256, 10),
).to(device)

criterion = nn.CrossEntropyLoss()
optimizer = torch.optim.AdamW(model.parameters(), lr=3e-4, weight_decay=0.01)
scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=10)

for epoch in range(10):
    model.train()
    for xb, yb in train_loader:
        xb, yb = xb.to(device, non_blocking=True), yb.to(device, non_blocking=True)

        optimizer.zero_grad(set_to_none=True)
        logits = model(xb)
        loss = criterion(logits, yb)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()

    scheduler.step()

    model.eval()
    correct = total = 0
    with torch.no_grad():
        for xb, yb in val_loader:
            xb, yb = xb.to(device), yb.to(device)
            pred = model(xb).argmax(1)
            correct += (pred == yb).sum().item()
            total += len(yb)
    print(f"epoch {epoch}  val_acc {correct/total:.4f}")
```

**这 30 行里有 8 个容易写错的点**,下面逐个说。

## 13.2 七个关键位置

**① `optimizer.zero_grad()`**

PyTorch 的梯度是**累加**的。如果不清零,第二次迭代的梯度会加到第一次上,相当于梯度越来越大,训练直接发散。

```python
optimizer.zero_grad(set_to_none=True)   # 推荐:把 grad 设为 None 而不是 0
```

`set_to_none=True` 比默认的"填 0"更快、更省内存,因为省掉了写 0 的操作。这是 PyTorch 2.0 之后的推荐写法。

**② `model.train()` / `model.eval()`**

这两个不只是开关 Dropout,还影响 BatchNorm 的行为。**忘了切换是最常见的隐蔽 bug**:

- 忘了 `eval()` → 验证时还在 dropout,指标偏低且抖动;
- 忘了 `train()` → 训练时用移动平均统计量,BatchNorm 学不到东西。

**③ `torch.no_grad()`**

验证/推理时不需要建计算图,关掉能省 30%～50% 显存,速度快 20%:

```python
with torch.no_grad():
    pred = model(xb)
```

推理时更彻底的做法是 `model.eval()` + `torch.inference_mode()`,后者比 `no_grad` 更快(不记录版本计数)。

**④ `non_blocking=True`**

配合 `pin_memory=True` 使用,让 CPU→GPU 的拷贝异步进行,不阻塞计算。

**⑤ `clip_grad_norm_`**

梯度裁剪,防止梯度爆炸。**训练 RNN、Transformer、以及任何用 fp16 的场景都应该加。**

```python
torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
```

它把所有参数的梯度拼成一个向量,如果范数超过 `max_norm`,就等比缩小。**注意它必须在 `backward()` 之后、`step()` 之前。**

**⑥ `scheduler.step()`**

学习率调度。**注意位置**:PyTorch 1.1 之后,`scheduler.step()` 应该在每个 epoch 结束后调用(不是每个 batch),除非你用的是 `OneCycleLR` 这种按 step 更新的。

写错位置会导致学习率变化快 N 倍,训练直接崩。

**⑦ `loss.item()`**

取值时必须 `.item()`,否则会把整个计算图留在内存里,显存持续增长直到 OOM。**在日志里写 `loss` 而不是 `loss.item()` 是经典的内存泄漏。**

## 13.3 损失函数怎么选

| 任务 | 损失 | 模型最后一层 | 注意 |
|---|---|---|---|
| 二分类 | `BCEWithLogitsLoss` | 无(直接输出 logit) | 不要加 sigmoid |
| 多分类 | `CrossEntropyLoss` | 无(直接输出 logits) | 内部含 softmax |
| 多标签 | `BCEWithLogitsLoss` | 无 | 每个标签独立 |
| 回归 | `MSELoss` / `L1Loss` / `HuberLoss` | 无 | 看离群点 |
| 排序 | `MarginRankingLoss` / 对比损失 | 无 | 需要构造正负对 |
| 语言模型 | `CrossEntropyLoss(ignore_index=pad)` | 无 | 注意 mask |

```python
# 多分类:标签是整数 0..C-1
criterion = nn.CrossEntropyLoss()

# 带类别权重(处理不平衡)
weights = torch.tensor([1.0, 5.0, 2.0])
criterion = nn.CrossEntropyLoss(weight=weights)

# 忽略 padding 位置(语言模型必用)
criterion = nn.CrossEntropyLoss(ignore_index=-100)
```

::: warn
**`CrossEntropyLoss` 内部已经做了 log_softmax + NLLLoss。** 如果你在模型最后加了 `nn.Softmax()`,等于做了两次,梯度会被压得极小,训练几乎不动。判断方法:打印 logits,如果所有值都在 0～1 之间且和为 1,就是重复了。
:::

## 13.4 优化器:AdamW 为什么比 Adam 好

**Adam 的问题**:它把 L2 正则混进了梯度里,导致正则项也被自适应学习率缩放了。结果是**权重衰减的效果不准确**——大梯度的参数衰减得少,小梯度的参数衰减得多。

**AdamW** 把权重衰减从梯度里拿出来,直接作用于参数:

```text
Adam:   θ ← θ - lr · (grad + λθ) / √v      ← λθ 被 v 缩放
AdamW:  θ ← θ - lr · grad/√v - lr·λ·θ      ← 解耦
```

```python
# 推荐配置
optimizer = torch.optim.AdamW(
    model.parameters(),
    lr=3e-4,
    betas=(0.9, 0.95),        # 大模型常用 0.95,小模型 0.999 也行
    weight_decay=0.01,        # 0.01～0.1,大模型常用 0.1
)
```

| 优化器 | 适用 | 关键参数 |
|---|---|---|
| **SGD + momentum** | CNN,追求极致精度 | `lr=0.1`, `momentum=0.9` |
| **AdamW** | 默认首选,Transformer 标配 | `lr=3e-4`, `wd=0.01` |
| **Lion** | 大模型,省显存 | `lr=1e-4`(比 AdamW 小 3～10 倍) |
| **8-bit AdamW** | 显存紧张 | 同 AdamW,省 75% 优化器显存 |

## 13.5 学习率调度:三种最常用的

**学习率是训练中最重要的超参数**,没有之一。调度策略能让同一个模型的表现差好几个点。

**① 余弦退火(Cosine Annealing)**

```python
scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)
```

学习率从初始值按余弦曲线降到接近 0。**这是目前最通用的方案**,Transformer、视觉模型都用它。

**② 带热身的余弦(最推荐)**

```python
from torch.optim.lr_scheduler import LambdaLR
import math

def warmup_cosine(step, warmup=500, total=10000, base=3e-4, min_lr=1e-6):
    if step < warmup:
        return step / max(1, warmup)
    progress = (step - warmup) / max(1, total - warmup)
    return max(min_lr / base, 0.5 * (1 + math.cos(math.pi * progress)))

scheduler = LambdaLR(optimizer, lambda s: warmup_cosine(s))
```

**热身(warmup)为什么必要?** 训练初期参数是随机的,梯度方向很乱。如果直接用大学习率,可能一步就把参数带到很差的位置。先用小学习率走几百步,等梯度稳定了再放大。

大模型训练**必须**热身,否则几乎一定发散。

**③ 阶梯下降(Step Decay)**

```python
scheduler = torch.optim.lr_scheduler.StepLR(optimizer, step_size=30, gamma=0.1)
```

每 30 个 epoch 学习率乘 0.1。经典但需要手工设节点,现在用得少了。

```text
学习率曲线对比:

lr │
   │╲                      ╱╲
   │ ╲                    ╱  ╲___
   │  ╲___              ╱        ╲___
   │      ╲___        ╱              ╲___
   └────────────────────────────────────→ step
      余弦退火          热身 + 余弦
```

## 13.6 保存与恢复:checkpoint 该存什么

只存 `state_dict()` 是不够的。**恢复训练需要五样东西:**

```python
def save_ckpt(path, model, optimizer, scheduler, epoch, best, scaler=None):
    torch.save({
        "model": model.state_dict(),
        "optimizer": optimizer.state_dict(),
        "scheduler": scheduler.state_dict(),
        "scaler": scaler.state_dict() if scaler else None,
        "epoch": epoch,
        "best": best,
    }, path)

def load_ckpt(path, model, optimizer=None, scheduler=None, scaler=None):
    ck = torch.load(path, map_location="cpu")
    model.load_state_dict(ck["model"])
    if optimizer:  optimizer.load_state_dict(ck["optimizer"])
    if scheduler:  scheduler.load_state_dict(ck["scheduler"])
    if scaler and ck.get("scaler"): scaler.load_state_dict(ck["scaler"])
    return ck["epoch"], ck["best"]
```

**优化器的 state 必须存**,因为 Adam 的 m/v 是训练状态,不恢复会导致重启后 loss 突然跳一下。

**存盘策略**:保存"最近 N 个"+"最好的一个"。只存最好那个,一旦过拟合就没法回退;只存最近,可能错过最佳点。

```python
if val_acc > best:
    best = val_acc
    save_ckpt("best.pt", model, optimizer, scheduler, epoch, best)
save_ckpt(f"last.pt", model, optimizer, scheduler, epoch, best)
```

## 13.7 显存与速度的三个开关

```python
# 1) 混合精度:速度快 1.5～2 倍,显存省 30%～50%
from torch.amp import autocast, GradScaler
scaler = GradScaler("cuda")

with autocast("cuda", dtype=torch.bfloat16):
    loss = criterion(model(xb), yb)
scaler.scale(loss).backward()
scaler.unscale_(optimizer)                    # 裁剪前必须 unscale
torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
scaler.step(optimizer)
scaler.update()

# 2) torch.compile:PyTorch 2.0+,通常快 20%～40%
model = torch.compile(model)

# 3) channels_last:CNN 专用,卷积快 10%～20%
model = model.to(memory_format=torch.channels_last)
xb = xb.to(memory_format=torch.channels_last)
```

**注意 `scaler.unscale_(optimizer)`**:梯度被 scaler 放大过,裁剪前必须先除回来,否则 `max_norm` 实际上变成了 `max_norm × scale`。

::: tip
**一句话记住**:训练循环的七个位置——`zero_grad`、`train/eval`、`no_grad`、`backward`、`clip`、`step`、`scheduler`——**顺序错了不报错,只是效果差**。这是深度学习调试最难受的地方。
:::

## 13.8 调试:loss 不降时按这个顺序查

这是最实用的部分。**loss 不动,不要瞎改,按顺序排查:**

| 步骤 | 检查 | 常见问题 |
|---|---|---|
| 1 | 能不能过拟合 1 个 batch? | 不能 → 代码有 bug(标签错、梯度没传) |
| 2 | 学习率是否合适? | 太大发散(NaN),太小不动 |
| 3 | 数据是否正确? | 标签和输入错位、归一化错 |
| 4 | 损失函数是否匹配任务? | 分类用了 MSE、重复 softmax |
| 5 | 梯度是否正常? | 全 0(断图)、爆炸(需裁剪) |
| 6 | 初始化是否合理? | 全 0、方差过大 |
| 7 | 模型是否太小/太大? | 欠拟合/过拟合 |

**第 1 步是黄金标准:拿 8 个样本,关掉正则,训练 100 步,loss 必须降到接近 0。**

如果做不到,说明代码有 bug,继续调参毫无意义。这个技巧能省掉你几天的瞎试。

```python
# 过拟合单 batch 的检查脚本
xb, yb = next(iter(train_loader))
xb, yb = xb[:8].to(device), yb[:8].to(device)

model.train()
for i in range(200):
    optimizer.zero_grad(set_to_none=True)
    loss = criterion(model(xb), yb)
    loss.backward()
    optimizer.step()
    if i % 50 == 0:
        print(i, loss.item())

# loss 应该降到 < 0.01。降不下去 = 有 bug
```

::: do
**故意制造五个 bug,然后修好它们。**

在标准训练脚本上,依次做以下改动,观察现象并解释原因:

1. 删掉 `optimizer.zero_grad()` → 梯度累加
2. 验证时忘了 `model.eval()` → 指标抖动
3. 在 `CrossEntropyLoss` 前加 `nn.Softmax()` → 学不动
4. 学习率设成 10 → loss 变 NaN
5. 把 `loss` 而不是 `loss.item()` 存进列表 → 显存爆

每一个都亲手复现一次,比读十遍文档管用。
:::
