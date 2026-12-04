# 第 18 章　Transformer 解剖:一个 token 的旅程

<!-- part: 第五部分 · 大模型 -->

第 14 章讲了注意力的公式。这一章要回答更实际的问题:**输入一句"今天天气不错",到输出下一个 token,中间到底发生了什么?**

跟着一个 token 走完全程,你会对后面所有优化(微调、量化、推理加速)有直觉。

## 18.1 全景:一次前向的七步

```text
"今天天气不错"
      ↓ ① 分词
[1234, 5678, 9012, 3456]                      4 个 token id
      ↓ ② 嵌入
(4, 4096)                                     每个 token 变成向量
      ↓ ③ 加位置信息(RoPE 在这里注入)
(4, 4096)
      ↓ ④ N 层 Transformer Block(每层:注意力 + FFN)
(4, 4096)  × 32 层
      ↓ ⑤ 最终 LayerNorm
(4, 4096)
      ↓ ⑥ 输出投影到词表
(4, 152064)                                   每个位置对每个词的打分
      ↓ ⑦ 取最后一个位置的分布
152064 维 → softmax → 采样 → 下一个 token
```

**关键点:整个前向只为了预测"下一个 token"。** 训练时,每个位置都在做这个预测(并行);推理时,只关心最后一个位置。

## 18.2 ① 分词:文本变成数字

```python
# 用 transformers 观察分词结果
from transformers import AutoTokenizer
tok = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-1.5B")
print(tok.tokenize("今天天气不错"))
# ['今天', '天气', '不错']
print(tok("今天天气不错").input_ids)
# [101, 2345, 6789, ...]
```

**注意"今天天气不错"被切成了 3 个 token,而不是 6 个字。** 分词器的词表是在大规模语料上统计出来的高频片段,常见词整体成一个 token,罕见词被拆成更小的片段。

这个设计直接决定了三件事:

- **上下文长度是按 token 算的,不是按字**。中文大约 1 字 ≈ 1～1.5 token,英文 1 词 ≈ 1.3 token;
- **计费按 token**;
- **罕见词、专业术语会被拆碎**,这是模型在专业领域表现差的原因之一。

第 19 章专门讲分词。

## 18.3 ② 嵌入:查表

嵌入层就是一张巨大的查找表:`(vocab_size, d_model)`。

```python
embed = nn.Embedding(152064, 4096)     # 152064 个词,每个 4096 维
x = embed(input_ids)                   # (B, T) -> (B, T, 4096)
```

**参数量 = 152064 × 4096 ≈ 6.2 亿。** 对于一个 7B 模型,嵌入层占了近 9%。这也解释了为什么词表大小会影响模型体积。

**嵌入向量的语义性质**是"意外收获":训练目标只是"预测下一个词",但学出来的向量空间里,语义相近的词距离也近。

```text
vec("国王") - vec("男人") + vec("女人") ≈ vec("女王")
```

这个性质后来被发扬光大,成了 RAG 和向量检索的基础(第 28 章)。

## 18.4 ④ Transformer Block:两个子层

每一层由两个子层组成,每个都带残差:

```text
x = x + Attention(LayerNorm(x))      子层 1:token 之间交流
x = x + FFN(LayerNorm(x))            子层 2:每个 token 独立思考
```

```python
class Block(nn.Module):
    def __init__(self, d_model, n_heads, d_ff, dropout=0.1):
        super().__init__()
        self.ln1 = nn.LayerNorm(d_model)
        self.attn = SelfAttention(d_model, n_heads)
        self.ln2 = nn.LayerNorm(d_model)
        self.ffn = nn.Sequential(
            nn.Linear(d_model, d_ff),
            nn.GELU(),
            nn.Linear(d_ff, d_model),
        )
        self.drop = nn.Dropout(dropout)

    def forward(self, x, mask=None):
        x = x + self.drop(self.attn(self.ln1(x), mask))
        x = x + self.drop(self.ffn(self.ln2(x)))
        return x
```

**两个子层的分工非常明确:**

| 子层 | 做什么 | 类比 |
|---|---|---|
| **Attention** | 让 token 之间交换信息 | 开会讨论 |
| **FFN** | 对每个 token 单独做非线性变换 | 各自回去消化 |

**FFN 的中间维度通常是 `4 × d_model`**(LLaMA 用 `8/3 × d_model` 配合 SwiGLU)。它占了模型参数的 **2/3**,是"知识存储"的主要位置。

::: note
**为什么 FFN 这么大?** 一种解释是:FFN 像一个键值记忆库,第一层把输入映射到很多"特征方向",第二层把激活的特征对应的知识读出来。研究表明,模型的事实知识确实主要编码在 FFN 里——这也是模型编辑(Editing)技术作用于 FFN 的原因。
:::

**Pre-LN vs Post-LN**:

```text
Post-LN(原始 Transformer):  x = LayerNorm(x + Sublayer(x))
Pre-LN(现代主流):           x = x + Sublayer(LayerNorm(x))
```

**Pre-LN 训练更稳定**,因为残差路径上没有任何归一化,梯度可以无损传到底层。代价是最后必须再加一个 LayerNorm。GPT-2 之后几乎全部用 Pre-LN。

## 18.5 注意力:因果掩码与 KV Cache

**因果掩码(Causal Mask)**:GPT 是自回归的,预测第 t 个 token 时不能看到 t 之后的内容。所以注意力矩阵要加一个上三角掩码:

```text
允许看的(下三角)          掩码后
  ✓ ✗ ✗ ✗                 1  0  0  0
  ✓ ✓ ✗ ✗          →     1  1  0  0
  ✓ ✓ ✓ ✗                 1  1  1  0
  ✓ ✓ ✓ ✓                 1  1  1  1
```

```python
mask = torch.tril(torch.ones(T, T)).bool()
att = att.masked_fill(~mask, float("-inf"))
```

**这个掩码带来一个巨大的优化机会:KV Cache。**

推理时,生成第 t 个 token 需要前面所有 token 的 K 和 V。如果不缓存,每生成一个 token 都要把前面所有 token 重新算一遍 K、V——生成长度 n,总计算量是 O(n²)。

**缓存之后,前面 token 的 K、V 直接复用**,每步只需算新 token 的 K、V,再和缓存拼接:

```text
步 1: 算 K₁V₁,缓存 [K₁V₁],输出 token 1
步 2: 算 K₂V₂,缓存 [K₁V₁, K₂V₂],输出 token 2
步 3: 算 K₃V₃,缓存 [K₁V₁, K₂V₂, K₃V₃],输出 token 3
```

计算量从 O(n²) 降到 O(n),这是所有推理框架的核心优化。

**代价是显存**。KV Cache 的大小:

```text
KV Cache = 2 × n_layers × n_kv_heads × d_head × seq_len × batch × dtype_bytes
```

以 7B 模型为例(`n_layers=32, n_kv_heads=32, d_head=128, fp16`):

```text
每 token = 2 × 32 × 32 × 128 × 2 字节 = 512 KB
4096 token = 2 GB
batch 32 = 64 GB   ← 超过模型本身
```

**这就是长上下文推理贵的根本原因**,也是 GQA(分组查询注意力)出现的原因——它把 `n_kv_heads` 从 32 降到 8,缓存直接小 4 倍(第 23 章详述)。

## 18.6 ⑥ 输出层:从隐藏状态到词表分布

```python
logits = hidden @ embed.weight.T      # (B, T, 4096) @ (4096, 152064)
```

**注意它复用了嵌入矩阵的转置**(weight tying)。这样能省 6 亿参数,而且效果通常更好——因为"词→向量"和"向量→词"本来就应该是一对互逆的映射。

得到的 logits 是未归一化的分数,经过 softmax 变成概率,再采样出下一个 token。

## 18.7 采样策略:为什么同一个问题答案不一样

```python
def sample(logits, temperature=1.0, top_k=0, top_p=1.0):
    logits = logits / temperature

    if top_k > 0:
        kth = torch.topk(logits, top_k).values[..., -1, None]
        logits = torch.where(logits < kth, float("-inf"), logits)

    if top_p < 1.0:
        sorted_logits, idx = torch.sort(logits, descending=True)
        probs = sorted_logits.softmax(-1)
        cum = probs.cumsum(-1)
        sorted_logits[cum - probs > top_p] = float("-inf")
        logits = torch.zeros_like(logits).scatter_(-1, idx, sorted_logits)

    probs = logits.softmax(-1)
    return torch.multinomial(probs, 1)
```

| 参数 | 作用 | 典型值 |
|---|---|---|
| **temperature** | 控制随机性,越低越确定 | 0(确定) / 0.7(创意) / 1.0+ |
| **top_k** | 只在最可能的 k 个里选 | 20～50 |
| **top_p** | 累积概率达到 p 就截断 | 0.9～0.95 |
| **repetition_penalty** | 惩罚已出现的 token | 1.0～1.2 |

**实践建议:**

- **要确定性输出**(抽取、分类、代码):`temperature=0`;
- **要创意**(写作、头脑风暴):`temperature=0.8, top_p=0.95`;
- **不要同时设 top_k 和 top_p**,选一个就好,否则互相干扰;
- **`temperature=0` 也不是完全确定**,因为浮点运算在 GPU 上不完全可复现。

::: warn
**`temperature` 设得太高会"胡言乱语"。** 温度 > 1.5 时,低概率 token 被大幅提升,模型开始输出不连贯的内容。反过来,温度设 0 做创意任务会得到非常呆板、重复的输出。**温度不是"智能程度"旋钮,是"随机性"旋钮。**
:::

## 18.8 三个规模的架构对比

同样是 Transformer,不同规模的配置差别很大:

| | GPT-2 (1.5B) | LLaMA-2 7B | LLaMA-3 70B |
|---|---|---|---|
| 层数 | 48 | 32 | 80 |
| d_model | 1600 | 4096 | 8192 |
| 注意力头 | 25 | 32 | 64 |
| KV 头 | 25(MHA) | 32(MHA) | 8(GQA) |
| FFN 维度 | 6400 | 11008 | 28672 |
| 词表 | 50257 | 32000 | 128256 |
| 位置编码 | 学习式 | RoPE | RoPE |
| 归一化 | LayerNorm | RMSNorm | RMSNorm |

**三个演进方向值得注意:**

1. **词表变大**(32K → 128K):更多语言、更少 token,推理更快;
2. **GQA 取代 MHA**:KV 头数远少于 Q 头数,大幅降低推理显存;
3. **RMSNorm 取代 LayerNorm**:去掉均值中心化,只做缩放,快 5%～10%,效果相当。

::: tip
**一句话记住**:Transformer 就是"**注意力让 token 交换信息,FFN 让每个 token 消化信息**",重复 N 层。**理解了这句话,你就理解了所有大模型的骨架。**
:::

::: do
**用 100 行实现一个 mini GPT,并在小语料上训练。**

要求:
1. 实现 `SelfAttention`(带因果掩码)、`Block`、`GPT`;
2. 词表就用字符级(中文常用字 3000 个),`d_model=128, n_layers=4`;
3. 找一份 1MB 的中文文本(小说、新闻都行)训练;
4. 训练到 loss < 2.0,然后用 `temperature=0.8` 生成 100 字。

生成的内容会是"语法正确但语义混乱"的——这正是小模型的真实水平。**这个练习的价值在于:你亲手走完了一遍从文本到生成的全流程,后面所有概念都有地方挂了。**
:::
