# 第 15 章　训练技巧:让模型真的收敛

<!-- part: 第四部分 · 深度学习 -->

同样的模型、同样的数据,不同的人训出来能差 10 个点。差别不在算法,在这些技巧上。

这一章讲六件事:学习率怎么找、正则化怎么配、数据增强怎么做、以及训练不收敛时的系统排查方法。

## 15.1 学习率:先找范围,再定策略

学习率是唯一一个"设错了必然失败"的超参数。太大 → loss 震荡或 NaN;太小 → 收敛极慢或卡在局部。

**LR Range Test(学习率范围测试)**:从极小值开始,每个 batch 指数增长学习率,画出 loss 曲线:

```python
import torch, math
from torch.optim.lr_scheduler import LambdaLR

def find_lr(model, loader, criterion, optimizer, start=1e-7, end=1.0, steps=200):
    mult = (end / start) ** (1 / steps)
    lr = start
    sched = LambdaLR(optimizer, lambda _: 1.0)
    history = []

    model.train()
    for i, (xb, yb) in enumerate(loader):
        if i >= steps: break
        for g in optimizer.param_groups:
            g["lr"] = lr
        optimizer.zero_grad(set_to_none=True)
        loss = criterion(model(xb), yb)
        loss.backward()
        optimizer.step()
        history.append((lr, loss.item()))
        lr *= mult
    return history
```

画出来的曲线通常长这样:

```text
loss
 │╲
 │ ╲
 │  ╲
 │   ╲____
 │        ╲___          ← 最优点在这里:loss 下降最快的区间末端
 │            ╲___
 │                ╲___╱  ← 开始震荡上升
 └────────────────────────→ lr (log)
   1e-7            1e-1
```

**取"loss 下降最陡的那段"的末端,除以 3～10** 作为初始学习率。这是最实用的经验。

| 模型类型 | 典型学习率 |
|---|---|
| 从零训练 CNN | 0.01～0.1(SGD) / 1e-3(Adam) |
| 微调预训练模型 | 1e-5～5e-5 |
| 训练 Transformer | 1e-4～3e-4(带 warmup) |
| LoRA 微调 | 1e-4～3e-4 |
| 全参微调大模型 | 1e-5～2e-5 |

## 15.2 正则化:五种手段,别全上

正则化是为了防过拟合。但**手段不是越多越好**,叠加过多会导致欠拟合。

| 手段 | 原理 | 强度 | 副作用 |
|---|---|---|---|
| **L2 / weight decay** | 惩罚大权重 | 弱～中 | 过强会欠拟合 |
| **Dropout** | 随机丢弃神经元 | 中 | 减慢收敛 |
| **数据增强** | 扩充训练分布 | **强** | 可能引入噪声标签 |
| **早停** | 在验证集变差时停 | 中 | 需要可靠的验证集 |
| **标签平滑** | 软化标签 | 弱 | 影响置信度校准 |

**优先级:数据增强 > 早停 > weight decay > dropout > 标签平滑。**

原因很简单:**数据增强是唯一一个"增加信息"的手段**,其他都是在限制模型。有数据增强时,dropout 往往可以关掉。

```python
# 标签平滑:把 1.0 变成 0.9,0 变成 0.1/C
criterion = nn.CrossEntropyLoss(label_smoothing=0.1)
```

**标签平滑为什么有用?** 真实数据里总有标注错误。模型拼命去拟合"100% 确定"的标签,实际上是在拟合噪声。软化标签降低了这种过拟合。副作用是模型输出的概率会偏低,需要校准时要注意。

## 15.3 数据增强:最划算的正则化

**图像增强的标准组合:**

```python
from torchvision import transforms

train_tf = transforms.Compose([
    transforms.RandomResizedCrop(224, scale=(0.7, 1.0)),
    transforms.RandomHorizontalFlip(),
    transforms.ColorJitter(0.2, 0.2, 0.2),
    transforms.RandomRotation(10),
    transforms.ToTensor(),
    transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
])

val_tf = transforms.Compose([
    transforms.Resize(256),
    transforms.CenterCrop(224),
    transforms.ToTensor(),
    transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
])
```

**关键:验证集绝对不能用随机增强。** 用 `CenterCrop` 而不是 `RandomCrop`,否则每次评估结果都不一样。

**更强的方法(需要更多算力):**

- **MixUp**:两张图按比例混合,标签也混合
- **CutMix**:把一张图的一块贴到另一张上
- **RandAugment**:自动搜索增强策略组合

```python
# MixUp 的简化实现
def mixup(x, y, alpha=0.2):
    lam = np.random.beta(alpha, alpha)
    idx = torch.randperm(x.size(0))
    return lam * x + (1 - lam) * x[idx], y, y[idx], lam

# 对应损失
loss = lam * criterion(pred, y_a) + (1 - lam) * criterion(pred, y_b)
```

**文本增强要小心。** 图像增强有明确的语义不变性(翻转一只猫还是猫),文本没有——"我不喜欢"改成"我不讨厌",意思完全变了。文本增强通常用:

- **回译**:中→英→中,得到同义改写;
- **同义词替换**(谨慎,容易改变语义);
- **大模型改写**(效果好,成本高)。

::: warn
**增强过头会伤效果。** 医学图像里,"翻转"可能让左右肺互换,语义就错了;OCR 任务里,"旋转"会让文字不可读。**每加一种增强,都要在验证集上确认它真的有用。**
:::

## 15.4 早停:最省事的正则化

早停的逻辑很简单:验证集指标连续 N 个 epoch 没提升,就停。

```python
class EarlyStopping:
    def __init__(self, patience=5, min_delta=1e-4, mode="max"):
        self.patience, self.min_delta, self.mode = patience, min_delta, mode
        self.best = -float("inf") if mode == "max" else float("inf")
        self.wait = 0
        self.stop = False

    def step(self, metric):
        improved = (metric > self.best + self.min_delta) if self.mode == "max" \
                   else (metric < self.best - self.min_delta)
        if improved:
            self.best, self.wait = metric, 0
        else:
            self.wait += 1
            if self.wait >= self.patience:
                self.stop = True
        return self.stop
```

**`patience` 怎么设?** 太小会过早停止(指标还在波动),太大浪费算力。经验值 5～10。配合学习率调度,有时需要更大(因为学习率降下来后指标还会再涨一波)。

**早停的前提是验证集可靠。** 如果验证集只有 200 条,指标波动很大,早停会误判。这时应该:
- 用交叉验证的平均指标;
- 或者增大 `patience`;
- 或者用平滑后的指标(移动平均)。

## 15.5 训练不收敛:系统排查表

按这个顺序查,90% 的问题能定位:

| 症状 | 最可能的原因 | 验证方法 | 修复 |
|---|---|---|---|
| loss 完全不动 | 学习率太小 / 梯度断链 | 打印梯度范数 | 调大 lr / 检查 `requires_grad` |
| loss 变 NaN | 学习率太大 / 梯度爆炸 | 打印每层梯度 | 降 lr / 加裁剪 / 换 bf16 |
| loss 震荡剧烈 | batch 太小 / lr 太大 | 看 loss 曲线 | 增大 batch / 降 lr |
| 训练 loss 降,验证不降 | 过拟合 | 对比两条曲线 | 加正则 / 加数据 |
| 训练 loss 都不降 | 模型太小 / 数据有问题 | 过拟合单 batch | 加容量 / 查数据 |
| 指标突然崩掉 | 数据中有坏样本 | 检查 loss 最大的样本 | 清洗数据 |
| 前几个 epoch 正常,后面崩 | 学习率调度问题 | 打印 lr | 检查 `scheduler.step()` 位置 |

**"过拟合单 batch"这个检查值得再强调一次**:拿 8 个样本,关掉所有正则,训 200 步,loss 必须接近 0。做不到就是代码 bug,调参无用。

```python
# 打印梯度范数,定位梯度问题
total_norm = 0
for p in model.parameters():
    if p.grad is not None:
        total_norm += p.grad.data.norm(2).item() ** 2
print("grad norm:", total_norm ** 0.5)
```

**正常范围:1e-3 ~ 10。** 小于 1e-6 说明梯度消失,大于 100 说明快爆炸了。

## 15.6 随机种子:可复现性为什么这么难

深度学习有大量随机性来源:

```python
import random, numpy as np, torch

def set_seed(seed=42):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
```

**但即使设了种子,也未必完全可复现**,因为:

- GPU 上的某些算子(如 `atomicAdd`)本身是非确定的;
- 多卡训练的梯度同步顺序不固定;
- 数据加载的多进程顺序可能不同。

**实践建议:**

| 场景 | 做法 |
|---|---|
| 论文/报告 | 固定种子 + 跑 3～5 次报告均值±标准差 |
| 线上训练 | 记录种子,但不追求完全复现 |
| 调试 | 固定种子 + `num_workers=0` + 单卡 |

**"跑 3 次看方差"比"固定种子"更重要。** 一个模型 AUC 0.85±0.001 和 0.85±0.03,可信度完全不同。**只报一次结果的人,通常不知道自己的模型有多不稳。**

## 15.7 一份可用的训练配置模板

把这一章的内容收拢成一个模板,新项目可以直接改:

```python
CONFIG = {
    # 数据
    "batch_size": 64,
    "num_workers": 8,
    "augment": "medium",

    # 优化
    "optimizer": "adamw",
    "lr": 3e-4,
    "weight_decay": 0.01,
    "warmup_ratio": 0.05,
    "scheduler": "cosine",
    "grad_clip": 1.0,

    # 正则
    "dropout": 0.1,
    "label_smoothing": 0.05,

    # 训练
    "epochs": 30,
    "early_stop_patience": 7,
    "amp": "bf16",

    # 复现
    "seed": 42,
}
```

**这个配置在大多数任务上是一个合理的起点。** 它的价值不是"最优",而是"不会明显错"——先跑通,再针对具体问题调整。

::: tip
**一句话记住**:训练调优的顺序是 **先保证能过拟合单 batch → 再找学习率 → 再加正则 → 最后调架构**。**顺序错了,你会在一堆互相干扰的因素里迷失。**
:::

::: do
**做一次学习率范围测试,并对比三种调度。**

1. 用 14.1 的代码跑一次 LR Range Test,画出曲线,标出你选的学习率;
2. 用这个学习率训练三次,分别用:恒定 lr、余弦退火、热身+余弦;
3. 记录三者的最终验证指标和收敛所需的 epoch 数;
4. 再跑一次,把种子改成 43,看指标波动多大。

第 4 步会让你重新审视第 3 步的结论——**如果波动比三种调度的差异还大,那这个对比就没有意义。**
:::
