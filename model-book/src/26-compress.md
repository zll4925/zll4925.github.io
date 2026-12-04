# 第 26 章　模型压缩:蒸馏、剪枝与量化进阶

<!-- part: 第五部分 · 大模型 -->

第 25 章讲了量化能做到什么。这一章讲另外两条路,以及一个常被忽略的事实:**大多数团队做推理优化,一上来就选量化,而实际上蒸馏的收益往往更大。**

先看三条路各自动的是什么:

```text
量化(Quantization)   把权重/激活的数值精度降下来
                      fp16 → int8 → int4
                      模型结构不变,参数个数不变

剪枝(Pruning)        把不重要的权重/神经元/层删掉
                      结构变稀疏,参数个数变少

蒸馏(Distillation)   用大模型教小模型,换一个更小的架构
                      结构变简单,参数个数大幅减少
```

它们的收益和代价完全不同,选错方向会白花三个月。

## 26.1 三条路的对比:先选对方向

| | 量化 | 剪枝 | 蒸馏 |
|---|---|---|---|
| **压缩比** | 2~4× | 2~10×(非结构) | 10~100× |
| **精度损失** | 小(1~2%) | 中(2~8%) | 中(取决于学生容量) |
| **需要训练** | 轻度(QAT 需要) | 需要重训 | 需要完整重训 |
| **需要原始数据** | 少量校准数据 | 需要 | 需要大量 |
| **工程复杂度** | 低 | 中 | 高 |
| **硬件加速** | 原生支持 | 稀疏加速有限 | 完全支持 |
| **落地周期** | 天 | 周 | 月 |

**决策顺序:**

```text
先问:推理延迟/成本能接受吗?
├── 能 → 别优化
└── 不能 → 瓶颈在哪?
    ├── 显存装不下 → 量化(int8/int4)或蒸馏
    ├── 吞吐不够 → 量化 + batching(先别碰蒸馏)
    ├── 要部署到边缘/手机 → 蒸馏(必须换小模型)
    └── 只差一点点 → 量化到 fp8/int8 就够
```

::: tip
**一句话记住**:量化是"改数值",蒸馏是"改架构"。**只要能用量化解决的,就别上蒸馏**——蒸馏要几周,量化只要几小时。
:::

## 26.2 蒸馏:不只是让模型模仿输出

第 25 章讲了蒸馏数据的合成。这里讲**怎么真正把这套训练做好**。

### 软标签为什么比硬标签强

一个经典的例子:

```text
一张手写数字"3",正确答案是 3。

硬标签:  [0,0,0,1,0,0,0,0,0,0]         ← 只告诉学生"是3"
软标签:  [0,.0,.01,.82,.13,.0,0,.02,0,0]  ← 告诉学生"像3,也像5和4"

软标签携带的信息量 = 熵的差 ≈ 3~5 倍
```

**学生从软标签里学到的不是"答案是 3",而是"3 和 5 长得很像、和 0 很不像"。这种"相似性知识"是硬标签给不了的。**

```python
import torch.nn.functional as F

def kd_loss(student_logits, teacher_logits, labels, T=4.0, alpha=0.7):
    """
    T:     温度。越高,软标签越"平",信息越多
    alpha: 软标签损失的权重
    """
    # 软标签损失:注意要乘 T² 补偿
    soft = F.kl_div(
        F.log_softmax(student_logits / T, dim=-1),
        F.softmax(teacher_logits / T, dim=-1),
        reduction="batchmean",
    ) * (T ** 2)

    # 硬标签损失:保证"最终还是要答对"
    hard = F.cross_entropy(student_logits, labels)

    return alpha * soft + (1 - alpha) * hard
```

### 温度 T 怎么选

```text
T = 1    →  软标签几乎等于硬标签,蒸馏几乎没效果
T = 4    →  常用起点
T = 8    →  分布很平,信息多,但当老师本身不确定时会把噪声也传过去
T = 20   →  过度平滑,学生学不到区分度

经验:先在 {2, 4, 8} 里扫一遍,
      看学生模型的 top-1 准确率。通常 4~6 最好。
```

### 大模型蒸馏的特殊之处

传统 KD 假设"学生和老师在同一批数据上算 logits"。但 LLM 场景下不成立,因为:

```text
① 词表不同 → logits 维度不同,算不了 KL
② 老师是 API → 拿不到 logits,只有文本
③ 序列长度不同 → token 对不齐
```

所以 LLM 蒸馏基本都用**序列级蒸馏**:

```python
# 老师的每个 token 是一个"硬标签",但整条序列是采样得到的
def seq_distill_step(student, teacher_texts, tokenizer):
    """teacher_texts: 老师生成的回答(已经筛过质量)"""
    enc = tokenizer(teacher_texts, padding=True, truncation=True,
                    max_length=2048, return_tensors="pt")
    logits = student(input_ids=enc.input_ids, attention_mask=enc.attention_mask).logits

    # 标准的下一个 token 预测,只是标签来自老师
    shift_logits = logits[:, :-1].contiguous()
    shift_labels = enc.input_ids[:, 1:].contiguous()
    return F.cross_entropy(
        shift_logits.view(-1, shift_logits.size(-1)),
        shift_labels.view(-1),
        ignore_index=tokenizer.pad_token_id)
```

**这只是"用老师的数据训练学生",严格来说不叫蒸馏。** 真正的 LLM 蒸馏还有个关键技巧:**top-k logit 蒸馏**,老师只返回概率最高的 20 个 token 及其概率,学生用这些做 KL。

```python
def topk_kd_loss(student_logits, teacher_topk_ids, teacher_topk_probs, T=2.0):
    """
    teacher_topk_ids:   (B, L, k) 老师概率最高的 k 个 token
    teacher_topk_probs: (B, L, k) 对应的概率(已经 softmax 过的 top-k)
    """
    # 学生只在老师的 top-k 上算 softmax
    stu = student_logits.gather(-1, teacher_topk_ids) / T
    stu_logp = F.log_softmax(stu, dim=-1)

    tch_p = teacher_topk_probs / teacher_topk_probs.sum(-1, keepdim=True)  # 重新归一化
    return F.kl_div(stu_logp, tch_p, reduction="batchmean") * (T ** 2)
```

::: warn
**蒸馏最大的陷阱:学生容量不够,反而学得更差。**

这叫 **capacity gap**。经典论文(Cho & Hariharan, 2019)发现:**当学生比老师小太多时,蒸馏效果可能不如直接在真实数据上训练。**

```text
老师 70B → 学生 7B   ✓ 有效
老师 70B → 学生 1B   ? 可能有效,但要混真实数据
老师 70B → 学生 0.1B × 常常不如直接训小模型
```

原因:学生装不下老师的全部行为,只能装一部分。而它装的往往是"高频的、表面的一致性",不是"深层能力"。结果是一个"说话像大模型、能力不如小模型"的怪东西。

**判断方法:先跑 1/10 的数据量做小规模实验,看学生 loss 是否单调下降。** 如果不降或者波动大,说明容量不够,别硬上。
:::

### 一份能用的蒸馏训练配置

蒸馏和普通训练最大的区别是**学习率**和**数据配比**。学生的初始化通常有两种:随机初始化(从零训),或者从同架构的小模型继续训(更常见)。

```python
from transformers import TrainingArguments

args = TrainingArguments(
    output_dir="./distilled-1b",
    num_train_epochs=3,
    per_device_train_batch_size=8,
    gradient_accumulation_steps=4,
    learning_rate=2e-5,              # ← 小:学生已有预训练知识,别冲掉
    lr_scheduler_type="cosine",
    warmup_ratio=0.03,
    bf16=True,
    logging_steps=20,
    save_strategy="epoch",
    # 关键:蒸馏数据要和真实数据混合
    # 如果产物是"精调"(而非从头训),比例约 1:2(合成:真实)
)

# 数据配比很重要。举个具体数字:
#   目标:让 1B 学生具备 7B 老师的指令跟随能力
#   纯合成数据 100K 条  →  学生学会"老师的格式",但会僵化
#   合成 100K + 真实 50K  →  兼顾格式与多样性
#   纯真实 50K           →  格式学不像,但更稳
```

**一个反直觉的实践结论:学生在"自己会做的题"上表现会下降。**

这叫 **regression to the teacher**——学生原本在某类任务上比老师强(比如它自己的领域专长),蒸馏之后被"拉"到老师的水平。如果你的学生是从一个已经精调过的模型继续训,会明显看到这个问题。

对策:**只用老师最擅长的那部分数据做蒸馏,学生原有的强项数据保留。**

## 26.3 剪枝:三条路径,差别巨大

剪枝不是"删掉小权重"那么简单。按"删什么"分三类:

```text
① 非结构化剪枝(unstructured)
   把绝对值小的单个权重设成 0
   压缩比:极高(90% 稀疏不难做到)
   实际加速:几乎没有!普通 GPU 不认稀疏

② 结构化剪枝(structured)
   删整个通道 / 注意力头 / 层
   压缩比:中等(2~4×)
   实际加速:真实有效,因为矩阵真的变小了

③ 半结构化剪枝(2:4 稀疏)
   每 4 个权重里删掉 2 个
   Ampere 之后的 GPU 有原生支持
   加速:约 1.5~2×
```

**第一条是最重要的反直觉结论:非结构化剪枝在普通 GPU 上不加速。**

```python
# 你做了 90% 稀疏,矩阵乘法一点没变快
w = model.layer.weight
mask = w.abs() > w.abs().float().quantile(0.9)
w.data *= mask           # 90% 权重变成 0
# 但 w @ x 的计算量和原来一样!稠密矩阵乘不检查零
```

这就是为什么"剪枝论文说压缩 10 倍"但工程上用不起来——**压缩是指存储,不是指计算**。

### 结构化剪枝:真正有效的做法

```python
import torch

def head_importance(model, calibration_data):
    """按注意力头的"贡献"排序。这里用激活的 L1 范数做近似"""
    importance = {}

    def hook(name):
        def fn(module, inp, out):
            # out: (B, L, hidden) → 按头切分后求范数
            b, l, h = out.shape
            heads = out.view(b, l, model.config.num_heads, -1)
            importance[name] = heads.abs().mean(dim=(0, 1)).sum(-1).cpu()
        return fn

    handles = [blk.attn.register_forward_hook(hook(f"layer{i}"))
               for i, blk in enumerate(model.layers)]

    with torch.no_grad():
        for batch in calibration_data:
            model(**batch)

    for h in handles:
        h.remove()
    return importance
```

有了重要性排序,按比例删掉最不重要的头。**删完必须重训**,因为相邻层已经适应了那个头的存在——这一轮叫"恢复性微调",通常 1~5% 的原始训练量就够。

```text
剪枝的标准流程(不要跳过任何一步):

① 训练到收敛
② 算重要性,删 10%~20%(一次不要删太多)
③ 微调恢复(学习率是原始 1/10)
④ 重复 ②③ 直到目标稀疏度
⑤ 最终长训一次

一次删太多 → 精度断崖,而且恢复不回来
```

::: warn
**剪枝在 LLM 上的效果比 CNN 差很多。**
- ResNet-50 能剪掉 60% 参数,掉 1 个点
- LLaMA-7B 剪掉 30% 就掉 5 个点以上

原因:LLM 的参数冗余度低于 CNN,而且它的能力分散在所有层里,不像 CNN 有明确的冗余通道。

**所以在 LLM 上,量化 + 蒸馏基本取代了剪枝。** 剪枝现在主要用于:边缘部署(必须减小模型体积)、以及 MoE 的结构设计(专家裁剪)。
:::

## 26.4 剪枝在 LLM 上怎么做

前面说了 LLM 剪枝效果不如 CNN,但边缘部署绕不开。这里给一套实际可用的流程。

### 剪什么:三种粒度

```text
① 层剪枝(layer pruning)  删整个 Transformer Block
   最激进,直接减少层数。LLaMA-7B(32层)删到 24 层,参数减 25%
   需要"层重要性"评分(用余弦相似度:相邻层越相似越可删)

② 头剪枝(head pruning)   删 attention head
   LLaMA-7B 每层 32 个头,通常能删 20~30%
   需要"头重要性"评分(激活范数、或对输出的影响)

③ 宽度剪枝(width pruning)  删 FFN 的中间维度
   FFN 占 2/3 参数,收益最大,但最难恢复
   通常用"结构化稀疏 + 重训"
```

```python
def layer_similarity_prune(model, calib_loader, drop_ratio=0.2):
    """按"相邻层输出相似度"判断哪些层可删"""
    import torch.nn.functional as F

    sims = []
    for batch in calib_loader:
        hs = []
        def hook(m, i, o):
            hs.append(o[0].detach() if isinstance(o, tuple) else o.detach())
        handles = [blk.register_forward_hook(hook) for blk in model.layers]
        with torch.no_grad():
            model(**batch)
        for h in handles:
            h.remove()
        # 第 i 层和 i-1 层的输出余弦相似度
        layer_sim = [F.cosine_similarity(hs[i], hs[i-1], dim=-1).mean().item()
                     for i in range(1, len(hs))]
        sims.append(layer_sim)

    avg = torch.tensor(sims).mean(0)
    n_drop = int(len(avg) * drop_ratio)
    # 相似度最高的那些"冗余层"
    return avg.argsort(descending=True)[:n_drop].tolist() + 1
```

**"相邻层输出高度相似"直接说明这一层做的事被前后层覆盖了。** 这是目前最可靠、最无需训练的层剪枝判据。

### 恢复微调:关键是不能"直接删完就完事"

```text
实测数据(LLaMA-7B → 删 25% 层):

  删完不训:      困惑度从 6.2 → 28.4(彻底坏了)
  训 2% 数据:    困惑度 → 8.1
  训 5% 数据:    困惑度 → 7.0
  训 10% 数据:   困惑度 → 6.6(接近原模型)

结论:恢复成本约是原训练的 5%~10%,这是可以接受的。
```

```python
# 恢复微调的关键参数:小学习率 + 短 warmup
# 学习率太大会把剩下的层也训坏
args = TrainingArguments(
    learning_rate=1e-5,          # 是原训练的 1/20 左右
    warmup_ratio=0.1,            # 更长 warmup,避免开头震荡
    num_train_epochs=1,
    lr_scheduler_type="constant",  # 不要 cosine,没必要衰减
)
```

::: warn
**剪枝有三个"看起来能省事但一定后悔"的做法:**

1. **用训练集当校准集。** 校准只能用"没参与训练"的数据。用训练集算重要性,会过度集中在"已经记住的样本"上,剪出来的模型在测试集上崩得更快。

2. **删掉一层之后不测,接着删下一层。** 误差是累积的。**每删一层都要测一次**,一旦困惑度涨超过 10% 就停止。很多团队删完 8 层再测,发现已经无力回天。

3. **只删 attention 不删 FFN(或反过来)。** 两者的参数比例是 1:2,只删 attention 省的参数很少,而且会破坏两者的平衡。要删就按比例一起删。
:::

## 26.5 量化进阶:从 PTQ 到 QAT

剪枝不是"删掉小权重"那么简单。按"删什么"分三类:

```text
① 非结构化剪枝(unstructured)
   把绝对值小的单个权重设成 0
   压缩比:极高(90% 稀疏不难做到)
   实际加速:几乎没有!普通 GPU 不认稀疏

② 结构化剪枝(structured)
   删整个通道 / 注意力头 / 层
   压缩比:中等(2~4×)
   实际加速:真实有效,因为矩阵真的变小了

③ 半结构化剪枝(2:4 稀疏)
   每 4 个权重里删掉 2 个
   Ampere 之后的 GPU 有原生支持
   加速:约 1.5~2×
```

**第一条是最重要的反直觉结论:非结构化剪枝在普通 GPU 上不加速。**

```python
# 你做了 90% 稀疏,矩阵乘法一点没变快
w = model.layer.weight
mask = w.abs() > w.abs().float().quantile(0.9)
w.data *= mask           # 90% 权重变成 0
# 但 w @ x 的计算量和原来一样!稠密矩阵乘不检查零
```

这就是为什么"剪枝论文说压缩 10 倍"但工程上用不起来——**压缩是指存储,不是指计算**。

### 结构化剪枝:真正有效的做法

```python
import torch, torch.nn as nn

def head_importance(model, calibration_data):
    """按注意力头的"贡献"排序。这里用激活的 L1 范数做近似"""
    importance = {}

    def hook(name):
        def fn(module, inp, out):
            # out: (B, L, hidden) → 按头切分后求范数
            b, l, h = out.shape
            heads = out.view(b, l, model.config.num_heads, -1)
            importance[name] = heads.abs().mean(dim=(0, 1)).sum(-1).cpu()
        return fn

    handles = [blk.attn.register_forward_hook(hook(f"layer{i}"))
               for i, blk in enumerate(model.layers)]

    with torch.no_grad():
        for batch in calibration_data:
            model(**batch)

    for h in handles:
        h.remove()
    return importance
```

有了重要性排序,按比例删掉最不重要的头。**删完必须重训**,因为相邻层已经适应了那个头的存在——这一轮叫"恢复性微调",通常 1~5% 的原始训练量就够。

```text
剪枝的标准流程(不要跳过任何一步):

① 训练到收敛
② 算重要性,删 10%~20%(一次不要删太多)
③ 微调恢复(学习率是原始 1/10)
④ 重复 ②③ 直到目标稀疏度
⑤ 最终长训一次

一次删太多 → 精度断崖,而且恢复不回来
```

::: warn
**剪枝在 LLM 上的效果比 CNN 差很多。**
- ResNet-50 能剪掉 60% 参数,掉 1 个点
- LLaMA-7B 剪掉 30% 就掉 5 个点以上

原因:LLM 的参数冗余度低于 CNN,而且它的能力分散在所有层里,不像 CNN 有明确的冗余通道。

**所以在 LLM 上,量化 + 蒸馏基本取代了剪枝。** 剪枝现在主要用于:边缘部署(必须减小模型体积)、以及 MoE 的结构设计(专家裁剪)。
:::


第 25 章讲了量化的基本原理(int8、fp8、分组量化)。这里讲两个工程决策:**什么时候需要 QAT,以及怎么选方案。**

### PTQ vs QAT

```text
PTQ(训练后量化)
  拿训好的模型,跑几百条校准数据,算出每层的 scale
  优点:几小时就能完成,不需要训练
  缺点:int4 以下精度损失明显

QAT(量化感知训练)
  训练时就模拟量化的误差(前向量化、反向直通)
  优点:能压到 2~3 bit 还保持精度
  缺点:要重新训练,成本高
```

**判断标准很简单:**

| 目标精度 | 做法 | 精度损失 |
|---|---|---|
| fp16 → int8 | PTQ | 通常 < 0.5% |
| fp16 → fp8 | PTQ | 通常 < 1% |
| fp16 → int4(权重) | PTQ + 分组 | 1~3% |
| fp16 → int4(权重+激活) | 需要 QAT | 2~5% |
| 2~3 bit | 必须 QAT | 3~8% |

```python
# QAT 的核心就一个类:伪量化
class FakeQuant(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x, scale, zero_point, bits=8):
        qmin, qmax = 0, 2**bits - 1
        x_q = torch.clamp(torch.round(x / scale + zero_point), qmin, qmax)
        return (x_q - zero_point) * scale

    @staticmethod
    def backward(ctx, grad_output):
        # 直通估计器(STE):梯度直接传过去
        # 因为 round/clamp 的梯度处处为 0,不这样没法训练
        return grad_output, None, None, None
```

**`STE(Straight-Through Estimator)` 是 QAT 的全部秘密。** 它假装"量化的梯度是 1",让梯度能越过不可导的 round 操作。这个近似在理论上不严谨,但实践上极其有效。

### 一个真实的选型表

```text
场景:7B 模型,单卡 A100 80G,要求并发 100

方案 A:fp16 原版
  显存:14 GB 权重 + KV Cache
  吞吐:~1800 tok/s
  精度:baseline

方案 B:GPTQ int4(权重 4bit,激活 16bit)
  显存:3.5 GB
  吞吐:~3200 tok/s(权重读取量减 4 倍)
  精度:-1.8%

方案 C:AWQ int4
  显存:3.5 GB
  吞吐:~3100 tok/s
  精度:-1.1%  ← 激活感知,更准

方案 D:SmoothQuant W8A8
  显存:7 GB
  吞吐:~2600 tok/s
  精度:-0.4%  ← 最稳,但压缩比不如 int4
```

**选择结论:**
- 追求极致成本 → GPTQ/AWQ int4(约 2× 提升)
- 追求精度无损 → SmoothQuant W8A8(1.4× 提升,几乎不掉点)
- 需要激活也量化(W8A8/int4)才能吃到 Tensor Core 的加速

::: note
**AWQ 和 GPTQ 的区别值得记一下。**

- **GPTQ**:逐层最小化"量化后的输出"和"原始输出"的误差,用 Hessian 近似做权重更新。快、成熟、生态好。
- **AWQ**:洞察是"权重里只有 1% 是显著的,而且这些显著权重对应的是**激活值大的通道**"。所以它先按激活幅度缩放权重再量化。更准,但需要校准数据更有代表性。

实践:**先用 AWQ,如果某个特定任务掉点明显,再试 GPTQ 对比。** 两者差距通常在 1 个点以内。
:::

### KV Cache 也能量化:最容易被忽略的这一块

权重只占显存的一半,另一半是 **KV Cache**。在长上下文场景下,KV Cache 甚至比权重还大:

```text
7B 模型,32 层,32 头,head_dim=128,bf16:

  每 token 的 KV 占用 = 2(K和V) × 32层 × 32头 × 128 × 2字节
                     = 524 KB / token

  上下文 8K,并发 32:
     524 KB × 8192 × 32 = 137 GB   ← 远超权重(14GB)!

  上下文 32K,并发 8:
     524 KB × 32768 × 8 = 137 GB   ← 一样
```

**所以做长上下文服务,量化 KV Cache 比量化权重更值钱。** 压到 fp8 直接省一半显存。

```bash
# vLLM 里一行开启
vllm serve Qwen/Qwen2.5-7B-Instruct --kv-cache-dtype fp8
```

精度影响的量级:

```text
bf16 → fp8 : 掉点很小(<0.5%),基本无感,推荐
bf16 → int8: 掉点 0.5~1.5%,长上下文下更明显
bf16 → int4: 不建议,远距离检索会明显变差
```

::: warn
**KV Cache 量化对"远处信息"的影响远大于"近处"。**

注意力分数对 KV 的数值非常敏感,而远处 token 的注意力权重通常很小(接近 0)。量化后这些小数会被舍入到 0,导致"模型完全看不见前面说的内容"。

**症状**:短 prompt 完全正常,长 prompt(>4K)时模型开始"忘记开头的要求"。这不是上下文窗口不够,是 KV 量化过度。

**判断方法**:同一段长 prompt,一半用 fp16 KV、一半用 int8 KV,让模型复述开头给出的某个细节。int8 版本做不到就是这个原因。
:::

## 26.6 组合拳:三者的叠加顺序

真实项目里往往是组合使用。**顺序很重要:**

```text
✓ 正确顺序:
  ① 蒸馏(如果必须换架构)
  ② 剪枝 + 恢复微调
  ③ 量化(最后做)

✗ 错误顺序:先量化再剪枝
  量化后的权重分布很粗(只有 16 个值),
  "重要性"判断完全失真,
  剪枝会砍掉真正重要的部分。
```

关于"量化后再蒸馏"也有个坑:**老师是 fp16、学生是 int4,两者的输出分布差异很大,KL 散度优化会卡在很差的局部解。** 正确做法是**先蒸馏成小模型(fp16),再量化那个小模型。**

## 26.7 压缩后的验证:不能只看准确率

```python
CHECKS = [
    # ① 精度:在业务评测集上,掉点不超过阈值
    ("业务通过率", lambda m, base: eval(m) >= base - 0.03),

    # ② 稳定性:同一输入跑 10 次,输出一致性
    ("输出一致性", lambda m, base: consistency(m, n=10) >= 0.95),

    # ③ 长尾:极短输入、极长输入、空输入
    ("边界输入", lambda m, base: not errors_on_edge_cases(m)),

    # ④ 格式:JSON 输出是否仍然合法
    ("格式合法率", lambda m, base: json_valid_rate(m) >= 0.99),

    # ⑤ 校准:模型输出的置信度是否还对得上准确率
    ("ECE", lambda m, base: expected_calibration_error(m) <= 0.08),

    # ⑥ 吞吐与延迟:必须真的变快
    ("p99 延迟", lambda m, base: p99_latency(m) <= base * 0.7),
]
```

**第 ⑤ 项(校准)最容易被漏掉,但最危险。** 量化会让模型的输出概率变得"过度自信"——它答错的题也给出 0.9 的概率。如果你下游有"置信度低于阈值就转人工"的逻辑,这个逻辑会失效。

```python
def expected_calibration_error(model, data, n_bins=10):
    """ECE:置信度与实际准确率的平均偏差"""
    import numpy as np
    confs, corrects = [], []
    for x, y in data:
        p = model.predict_proba(x)
        confs.append(p.max())
        corrects.append(int(p.argmax() == y))

    confs, corrects = np.array(confs), np.array(corrects)
    bins = np.linspace(0, 1, n_bins + 1)
    ece = 0.0
    for lo, hi in zip(bins[:-1], bins[1:]):
        m = (confs > lo) & (confs <= hi)
        if m.sum() == 0:
            continue
        ece += m.mean() * abs(confs[m].mean() - corrects[m].mean())
    return ece
```

## 26.8 本章小结

```text
1. 量化改数值、蒸馏改架构、剪枝删参数。能用量化解决就别蒸馏。

2. 软标签的价值是"相似性知识":告诉学生 3 像 5,不只是"是3"。
   温度 T 通常选 4~6,损失要乘 T² 补偿。

3. LLM 蒸馏基本退化成序列级蒸馏,因为拿不到 logits。
   有 API 返回 top-k 概率的,做 top-k KD 更有效。

4. capacity gap 是真的:学生比老师小太多,不如直接训小模型。
   先跑 1/10 数据验证 loss 单调下降。

5. 非结构化剪枝在普通 GPU 上不加速。要加速就用结构化
   (删通道/头/层),或 2:4 稀疏。

6. LLM 上剪枝效果远不如 CNN,基本被量化+蒸馏取代。
   剪枝现在主要用于边缘部署。

7. int8/fp8 用 PTQ 就够;int4 以下要 QAT 或激活感知量化(AWQ)。

8. 组合顺序:蒸馏 → 剪枝 → 量化。反过来会让重要性判断失真。

9. 验证不能只看准确率,校准(ECE)和格式合法率必须测。
```

下一章讲推理的"加速"而不是"压缩":不改模型,改调度和算法。投机解码能把延迟砍一半,前缀缓存能把重复请求的 prefill 完全省掉。
