# 第 14 章　架构家族:CNN、RNN、Transformer

<!-- part: 第四部分 · 深度学习 -->

不同的数据结构需要不同的归纳偏置(Inductive Bias)。这一章讲清三种主流架构"为什么长这样",以及它们各自适合什么数据。

理解归纳偏置,比记住网络结构重要得多——因为**结构只是偏置的实现方式**。

## 14.1 归纳偏置:模型"天生相信"什么

| 架构 | 天生相信 | 适合数据 |
|---|---|---|
| **全连接(MLP)** | 所有输入同等重要 | 表格、无结构特征 |
| **CNN** | 局部性 + 平移不变 | 图像、音频频谱 |
| **RNN** | 顺序性 + 记忆 | 时间序列、短文本 |
| **Transformer** | 任意位置可相关 | 长文本、多模态 |

**"天生相信"意味着:如果数据真的符合这个假设,模型用少量参数就能学好;如果不符合,就要花大量参数去学"这个假设不成立"。**

举例:图像里"猫耳朵"出现在左上角还是右下角,都是猫。CNN 的卷积核在整张图上滑动,天然满足这个性质;而 MLP 要为每个位置单独学一遍,参数多几十倍。

## 14.2 CNN:三个操作解决图像问题

**① 卷积:用一个小窗口在图上滑动**

```python
import torch.nn as nn

conv = nn.Conv2d(in_channels=3, out_channels=64, kernel_size=3, padding=1, stride=1)
# 输入 (B, 3, 224, 224) -> 输出 (B, 64, 224, 224)
```

**参数量 = `out × in × k × k + out`**。3→64、3×3 的卷积只有 1792 个参数,却能处理任意大小的图像——因为它被所有位置共享。

**这就是 CNN 最核心的思想:参数共享。** 一个"边缘检测器"在图像任何位置都适用,不需要为每个位置学一个。

**② 池化:降维,保留主要信息**

```python
pool = nn.MaxPool2d(2)      # 224 -> 112
```

池化让特征图变小,后续层的感受野变大,同时提供一定的平移鲁棒性。

**③ 堆叠:从局部到全局**

```text
第 1 层:看到 3×3 的边和角
第 2 层:看到 7×7 的纹理
第 3 层:看到 15×15 的部件(眼睛、耳朵)
第 4 层:看到整张脸
```

**感受野(Receptive Field)** 是理解 CNN 的关键概念:深层的一个神经元,"看到"原图多大范围。3×3 卷积堆 10 层,感受野是 21×21。

| 层数 | 感受野 | 能识别 |
|---|---|---|
| 1 | 3×3 | 边缘、颜色块 |
| 3 | 7×7 | 角、简单纹理 |
| 5 | 11×11 | 部件 |
| 10+ | 21×21+ | 物体 |

**现代 CNN 的三个改进:**

- **残差连接**(ResNet):解决深层训练(第 12 章讲过);
- **1×1 卷积**:跨通道融合,不改变空间尺寸,用来升降维;
- **深度可分离卷积**:把标准卷积拆成"逐通道卷积 + 1×1 卷积",参数量降到 1/8～1/9。MobileNet 就靠它跑在手机上。

## 14.3 RNN:处理序列的原始方案

RNN 的核心是"带记忆的循环":

```text
h_t = tanh(W_x · x_t + W_h · h_{t-1} + b)
```

每个时刻的隐藏状态 `h_t` 包含了"到此刻为止的所有信息"。

```python
rnn = nn.RNN(input_size=128, hidden_size=256, num_layers=2, batch_first=True)
out, h_n = rnn(x)      # x: (B, T, 128) -> out: (B, T, 256)
```

**RNN 的三个致命问题:**

**① 梯度消失/爆炸。** 反向传播要沿时间轴连乘,序列长 100,梯度就乘 100 次。这就是 LSTM 出现的原因——它用"门控"控制信息流,让梯度能走得更远。

**② 无法并行。** `h_t` 依赖 `h_{t-1}`,必须串行计算。序列长 1000,就要算 1000 步,GPU 完全用不上。

**③ 长距离依赖弱。** 即使有 LSTM,超过几百个 token 的依赖仍然学不好。

**LSTM 的门控机制**值得理解,因为它体现了"用可学习的开关控制信息流"这个通用思想:

```text
遗忘门 f = σ(W_f·[h_{t-1}, x_t])     决定丢掉多少旧记忆
输入门 i = σ(W_i·[h_{t-1}, x_t])     决定写入多少新信息
输出门 o = σ(W_o·[h_{t-1}, x_t])     决定输出多少

c_t = f ⊙ c_{t-1} + i ⊙ tanh(W_c·[h_{t-1}, x_t])
h_t = o ⊙ tanh(c_t)
```

`c_t` 的更新是**加法**而不是乘法,这是梯度能长距离传播的关键——加法不改变梯度尺度。

::: note
**RNN 今天还有用吗?** 在 NLP 上基本被 Transformer 取代了。但在**流式/在线场景**它仍有优势:处理一个 token 只需 O(1) 内存和计算,而 Transformer 要 O(n)。所以语音识别的流式版本、边缘设备上的序列模型,还在用 RNN/GRU 的变体。
:::

## 14.4 Transformer:一次看到所有位置

Transformer 的核心是**自注意力(Self-Attention)**:每个位置都去看所有其他位置,按相关性加权。

```text
Attention(Q, K, V) = softmax(QKᵀ / √d_k) · V
```

三个矩阵的含义,用一个比喻:

- **Q(Query)**:我在找什么
- **K(Key)**:我能提供什么
- **V(Value)**:我实际的内容

`QKᵀ` 算出"每个 query 和每个 key 的匹配度",softmax 归一化成权重,再对 V 加权求和。

```python
import torch, torch.nn as nn, math

class SelfAttention(nn.Module):
    def __init__(self, d_model, n_heads):
        super().__init__()
        self.n_heads = n_heads
        self.d_k = d_model // n_heads
        self.qkv = nn.Linear(d_model, d_model * 3)
        self.proj = nn.Linear(d_model, d_model)

    def forward(self, x, mask=None):
        B, T, C = x.shape
        q, k, v = self.qkv(x).chunk(3, dim=-1)
        # 拆成多头:(B, T, C) -> (B, H, T, d_k)
        q = q.view(B, T, self.n_heads, self.d_k).transpose(1, 2)
        k = k.view(B, T, self.n_heads, self.d_k).transpose(1, 2)
        v = v.view(B, T, self.n_heads, self.d_k).transpose(1, 2)

        att = (q @ k.transpose(-2, -1)) / math.sqrt(self.d_k)
        if mask is not None:
            att = att.masked_fill(mask == 0, float("-inf"))
        att = att.softmax(dim=-1)

        out = (att @ v).transpose(1, 2).contiguous().view(B, T, C)
        return self.proj(out)
```

**为什么要除以 `√d_k`?** 因为 `q·k` 是 `d_k` 个数的点积,方差随 `d_k` 线性增长。`d_k=64` 时,点积的标准差约 8,softmax 会变得极其尖锐(几乎 one-hot),梯度接近 0。除以 `√d_k` 把方差拉回 1。

**多头(Multi-Head)为什么有用?** 一个注意力头只能学一种"相关性模式"。多头让模型同时关注不同类型的关系——有的头关注语法,有的关注指代,有的关注位置邻近。**类似 CNN 的多个卷积核。**

**Transformer 相比 RNN 的三个优势:**

| | RNN | Transformer |
|---|---|---|
| 并行 | 不能(串行) | **能(全部位置同时算)** |
| 长距离依赖 | 弱(梯度衰减) | **强(任意两位置直接相连)** |
| 计算复杂度 | O(T·d²) | O(T²·d) |

**代价是 O(T²)**:序列长度翻倍,注意力计算量翻 4 倍。这就是长上下文昂贵的根本原因(第 23 章讲怎么优化)。

**位置编码**:自注意力本身不关心顺序(打乱输入,输出只是跟着打乱),所以必须显式注入位置信息。

```python
# 经典正弦位置编码
class SinusoidalPE(nn.Module):
    def __init__(self, d_model, max_len=5000):
        super().__init__()
        pe = torch.zeros(max_len, d_model)
        pos = torch.arange(0, max_len).unsqueeze(1).float()
        div = torch.exp(torch.arange(0, d_model, 2).float() * (-math.log(10000.0) / d_model))
        pe[:, 0::2] = torch.sin(pos * div)
        pe[:, 1::2] = torch.cos(pos * div)
        self.register_buffer("pe", pe.unsqueeze(0))

    def forward(self, x):
        return x + self.pe[:, :x.size(1)]
```

现代大模型多用 **RoPE(旋转位置编码)**,它把位置信息编码成旋转角度,天然支持外推到更长序列。LLaMA、Qwen 都用它。

## 14.5 三种架构的选型表

| 数据 | 首选 | 理由 |
|---|---|---|
| 图像分类 | **ViT / ConvNeXt** | 大数据用 ViT,小数据用 CNN |
| 目标检测 | YOLO 系列 / DETR | 实时用 YOLO,精度用 DETR |
| 图像分割 | U-Net / SAM | 医学图像 U-Net 仍主流 |
| 文本分类 | **BERT 类编码器** | 双向,适合理解 |
| 文本生成 | **GPT 类解码器** | 单向,适合生成 |
| 机器翻译 | Encoder-Decoder | T5、BART |
| 时间序列 | **PatchTST / TimesNet** | 或用 GBDT + 滑窗特征 |
| 语音识别 | Conformer | CNN + Transformer 混合 |
| 表格 | **GBDT**(不是深度) | 见第 9 章 |

**一个重要提醒:表格数据不要用 Transformer。** 学术界有一些论文声称 Transformer 在表格上更好,但工业界的实践几乎一致:**在中等规模表格数据上,调好的 GBDT 仍然更强、更快、更便宜。**

## 14.6 迁移学习:不要从零训练

这是深度学习最实用的技巧。**99% 的场景不需要从零训练,只需要在预训练模型上微调。**

```python
import torchvision.models as models
import torch.nn as nn

# 加载预训练权重
model = models.resnet50(weights="IMAGENET1K_V2")

# 冻结主干
for p in model.parameters():
    p.requires_grad = False

# 换掉分类头(新任务可能只有 5 类)
model.fc = nn.Linear(model.fc.in_features, 5)
```

**两种微调策略:**

| 策略 | 做法 | 适用 |
|---|---|---|
| **特征提取** | 冻结主干,只训分类头 | 数据少(< 1000)、任务相似 |
| **全参微调** | 所有层都训,小学习率 | 数据多、任务差异大 |
| **分层学习率** | 底层小 lr,顶层大 lr | 折中,常用 |

```python
# 分层学习率:主干 1e-5,分类头 1e-3
optimizer = torch.optim.AdamW([
    {"params": model.backbone.parameters(), "lr": 1e-5},
    {"params": model.head.parameters(),     "lr": 1e-3},
], weight_decay=0.01)
```

**为什么迁移学习这么有效?** 因为底层特征(边缘、纹理、基础语法)是通用的。ImageNet 上学的"边缘检测器"在医学图像上同样有用。**你只需要学"这个领域特有的高层语义"。**

::: warn
**微调时最常见的错误:学习率设成和从头训练一样大。** 预训练权重已经在一个好的位置,大学习率会把它"冲毁"。经验值:全参微调用 `1e-5 ~ 5e-5`,是预训练学习率的 1/10 ~ 1/100。
:::

::: do
**用迁移学习做一个图像分类器,数据只要 200 张。**

1. 从网上找 5 个类别、每类 40 张图(手机拍都行);
2. 用 `resnet18(weights="IMAGENET1K_V1")`,冻结主干,只训最后一层;
3. 训练 10 个 epoch,记录验证准确率;
4. 再解冻全部,用小学习率(`1e-5`)微调 5 个 epoch,再记录;
5. 对比"从零训练"的结果(把 `weights=None`)。

预期:迁移学习在 200 张图上能到 85%+,从零训练大概只有 40%～60%。**这个差距就是预训练权重的价值。**
:::
