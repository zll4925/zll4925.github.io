# 第 27 章　推理前沿:投机解码、MoE 与长上下文

<!-- part: 第五部分 · 大模型 -->

第 23 章讲了推理优化的基础:KV Cache、量化、连续批处理。这一章讲 2024 年之后真正把延迟和成本压下来的几个技术。

它们的共同特点:**不改模型权重,改的是"怎么跑"**。所以在实际项目里,这些手段往往比重新训一个模型见效快得多。

## 27.1 投机解码:用小模型"猜",用大模型"验"

这是近年最优雅的推理优化,原理一句话能说清:

> **大模型验证 N 个 token 的成本,和生成 1 个 token 差不多。那就让小模型先猜 N 个,大模型一次全验。**

### 为什么验证便宜

```text
生成 1 个 token(decode):
  需要把整个模型跑一遍前向
  耗时 = 读全部权重 + 算 1 个位置

验证 5 个 token:
  还是把整个模型跑一遍前向(batch 内并行了 5 个位置)
  耗时 = 读全部权重 + 算 5 个位置

关键:decode 阶段是"访存受限",算 1 个和算 5 个,
      读权重的时间完全一样!
      → 多算 4 个位置几乎不增加时间
```

```text
时间对比(7B,A100):
  常规解码 5 个 token:  5 × 7.0ms = 35ms
  投机验证 5 个 token:  1 × 7.2ms = 7.2ms   ← 快 4.9 倍

  前提:小模型的 5 个猜测里,有 ≥3 个被接受
```

### 完整算法

```python
@torch.no_grad()
def speculative_decode(draft, target, input_ids, n_draft=5, max_new=100):
    """
    draft:  小模型(草稿模型)
    target: 大模型(目标模型)
    """
    out = input_ids.clone()

    while out.size(1) - input_ids.size(1) < max_new:
        # ① 草稿模型快速生成 K 个候选
        drafts, draft_probs = [], []
        cur = out
        for _ in range(n_draft):
            logits = draft(cur).logits[:, -1, :]
            probs = torch.softmax(logits, dim=-1)
            tok = torch.multinomial(probs, 1)
            draft_probs.append(probs.gather(-1, tok))
            drafts.append(tok)
            cur = torch.cat([cur, tok], dim=-1)
        cand = torch.cat(drafts, dim=-1)            # (1, K)

        # ② 目标模型一次前向,拿到所有位置的 logits
        full = torch.cat([out, cand], dim=-1)
        t_logits = target(full).logits[:, out.size(1)-1:-1, :]   # (1, K, V)
        t_probs = torch.softmax(t_logits, dim=-1)

        # ③ 逐个位置做"接受/拒绝"检验
        accepted = 0
        for i in range(n_draft):
            p = t_probs[0, i, cand[0, i]].item()
            q = draft_probs[i].item()
            # 关键:接受概率 = min(1, p/q)
            # p ≥ q 时一定接受;p < q 时以 p/q 的概率接受
            if torch.rand(1).item() < min(1.0, p / q):
                accepted += 1
            else:
                break

        # ④ 接受的部分拼上,再补一个目标模型自己采的 token
        if accepted > 0:
            out = torch.cat([out, cand[:, :accepted]], dim=-1)
        logits = t_probs[0, accepted] if accepted < n_draft else t_logits[0, -1:].squeeze(0)
        # 注意:如果全被接受,要用最后一个位置的 logits 再采一个
        nxt = torch.multinomial(logits, 1).view(1, 1)
        out = torch.cat([out, nxt], dim=-1)

    return out
```

那个接受判据 `min(1, p/q)` 是这套算法的数学核心:**它保证了最终输出的分布和纯用大模型采样完全一致。** 这叫 **无偏性(unbiasedness)**——投机解码不是近似,它是精确等价的加速。

::: warn
**投机解码的三个实践陷阱:**

1. **草稿模型和目标模型必须同 tokenizer。** 不同词表根本没法对齐候选。用同一个模型系列的"小号"(比如 7B 配 0.5B)最稳。

2. **接受率低就毫无收益。** 接受率 < 50% 时,额外开销抵消了收益。**接受率取决于两个模型的"一致度"**,代码类任务通常 70~80%,创意写作只有 40%。**必须按业务场景实测。**

3. **高并发下收益消失。** 投机解码省的是延迟(latency),不是吞吐。批量大了之后 GPU 本来就不是访存受限,投机反而增加无效计算。**只适合低并发、低延迟场景。**
:::

### 不用草稿模型的版本

维护两个模型很麻烦,所以有了几种变体:

| 方案 | 思路 | 额外显存 |
|---|---|---|
| **Medusa** | 在目标模型上加几个额外的预测头,一次预测多个未来 token | 小 |
| **EAGLE** | 用一个轻量网络预测"隐状态",速度比草稿模型快 | 小 |
| **Lookahead** | 用 n-gram 缓存做草稿(不用模型) | 无 |
| **Prompt lookup** | 直接从 prompt 里复制片段当草稿 | 无 |

**`Prompt lookup` 是最被低估的一个**:如果输出和输入高度重叠(RAG 摘要、代码改写、翻译),直接从 prompt 里找匹配的 n-gram 当草稿,零成本,加速 2~3 倍。

```python
def lookup_draft(prompt_ids, generated, max_draft=5):
    """从 prompt 里找"刚才生成内容"的延续,当草稿"""
    if len(generated) < 2:
        return []

    # 用最后 n 个 token 在 prompt 里查
    for n in range(min(4, len(generated)), 1, -1):
        suffix = generated[-n:]
        # 在 prompt 里找这个后缀出现的位置
        for i in range(len(prompt_ids) - n, -1, -1):
            if prompt_ids[i:i+n] == suffix:
                # 找到就把它后面的一段当草稿
                start = i + n
                return prompt_ids[start:start + max_draft]
    return []


# vLLM 里开启(不需要额外模型)
# --speculative-model [ngram] --num-speculative-tokens 5
```

什么时候 Prompt lookup 有效?**输出和输入高度重叠的场景:**

```text
✓ 代码改写:  "把这段 Python 改成用 pandas"  → 输出大部分是原代码的结构
✓ RAG 摘要:  输出经常直接引用原文句子
✓ 翻译:      专有名词、数字、格式标记会原样保留
✓ 格式化:    JSON → YAML,键名重复出现
✗ 创意写作:  输出和输入几乎不重叠,命中率接近 0
```

### 算一下值不值得开

投机解码的收益不是必然的,动手前先算:

```text
加速比 ≈ (接受率 × K + 1) / (草稿成本 × K + 1)

K = 草稿长度,接受率 = 每次被接受的比例
草稿成本 = 小模型时间 / 大模型时间

例:7B(7ms) + 0.5B 草稿(0.8ms),K=5,接受率 α
  加速比 = (α×5 + 1) / (0.8/7×5 + 1) = (5α+1) / 1.57

  α = 0.8 → (4+1)/1.57 = 3.2×
  α = 0.6 → (3+1)/1.57 = 2.5×
  α = 0.4 → (2+1)/1.57 = 1.9×
  α = 0.2 → (1+1)/1.57 = 1.27×   ← 几乎白干
```

**这条公式的实用价值:上线前先测接受率,低于 0.5 就别费劲了。** 测接受率很简单——让草稿模型生成、目标模型验证,统计命中比例即可,不用完整实现。

## 27.2 前缀缓存:重复的 prefill 一次都不该做

**场景**:同一个 system prompt(2000 token),每天被 100 万次请求复用。每次都要重新算 2000 token 的 prefill,纯浪费。

```text
无缓存:
  请求 1: prefill 2000(system) + 200(user) + decode 500
  请求 2: prefill 2000(system) + 200(user) + decode 500
  ...
  100 万次 × 2000 token = 20 亿 token 的重复 prefill

有前缀缓存:
  请求 1: prefill 2000 + 200,然后缓存这 2200 个 token 的 KV
  请求 2: 直接命中缓存,只算 200
  → prefill 计算量降到 10%
```

**为什么能省到 90%**,因为 prefill 是计算受限的,省掉的 token 就是省掉的计算。

```python
# vLLM:自动开启
# --enable-prefix-caching

# 前提:请求的 prompt 前缀必须完全相同(逐 token 一致)
# 连一个空格不同都不算命中
```

### 命中率的决定因素

```text
命中前提:从第 0 个 token 开始连续匹配

  请求 A: [系统提示 2000 tok][用户问题 A]
  请求 B: [系统提示 2000 tok][用户问题 B]
  → 前 2000 个相同,命中 2000

  请求 C: [用户问题][系统提示 2000 tok]   ← 顺序反了
  → 0 命中!第一个 token 就不同

结论:把所有固定内容放到最前面,动态内容放最后。
```

::: tip
**一句话记住**:前缀缓存只认"从头开始的完全一致"。**把 system prompt 放在最前、把时间戳/用户 ID 这类动态内容移到最末**,命中率能从 0 提到 90%。
:::

**一个常见的反模式**:在 system prompt 里塞当前时间。

```text
✗ "当前时间是 2026-12-04 13:27:41。你是..."
   → 每秒都不同,全军覆没

✓ "你是...[固定内容]...当前时间:{time}"
   → 固定部分可缓存
```

### 缓存的管理成本

前缀缓存不是免费的,它占显存。vLLM 的策略是 **LRU + 引用计数**:

```text
每个缓存块(~16 token 一个块)有引用计数
  引用中的块不能被驱逐
  引用为 0 的块进入 LRU 链,显存紧张时优先驱逐

参数:--num-gpu-blocks-override 控制最多用多少块
```

**在长尾流量下,缓存命中率会很低但仍在占显存。** 所以要监控指标:

```bash
# vLLM 暴露的 Prometheus 指标
vllm:gpu_prefix_cache_hit_rate     # 命中率,目标 > 0.5
vllm:gpu_prefix_cache_queries      # 查询次数
vllm:gpu_prefix_cache_hits         # 命中次数
```

命中率低于 0.2 就别开了——占的显存不如还给 KV Cache 池。

## 27.3 MoE:用"稀疏激活"换参数量

Mixture of Experts 的思路:**模型总参数很大,但每个 token 只激活一小部分。**

```text
稠密 7B:
  每个 token 都要过全部 7B 参数

MoE(总 47B,激活 13B,8 个专家取 2 个):
  每个 token 只过 13B 参数,但模型"见过"的知识是 47B 的
  → 成本像 13B,能力接近 47B
```

```text
Transformer Block 里的 FFN 被替换成:

        ┌── Expert 1 ──┐
   x ──→│  Expert 2    │──→ 加权求和 ──→ y
        │  ...         │      ↑
        └── Expert 8 ──┘   gating 权重
                 ↑
            Router(一个小的线性层)

每个 token:router 算出 8 个专家的权重,取 top-2,只跑这 2 个
```

```python
class MoELayer(torch.nn.Module):
    def __init__(self, dim, n_experts=8, top_k=2):
        super().__init__()
        self.router = torch.nn.Linear(dim, n_experts, bias=False)
        self.experts = torch.nn.ModuleList([FFN(dim) for _ in range(n_experts)])
        self.top_k = top_k

    def forward(self, x):
        # x: (B, L, dim)
        logits = self.router(x)                    # (B, L, E)
        weights, idx = logits.topk(self.top_k, dim=-1)
        weights = torch.softmax(weights, dim=-1)   # 只在 top-k 上归一化

        out = torch.zeros_like(x)
        for k in range(self.top_k):
            w = weights[..., k:k+1]                # (B, L, 1)
            e = idx[..., k]                        # (B, L) 每个位置选哪个专家
            for i, expert in enumerate(self.experts):
                mask = (e == i)
                if mask.any():
                    out[mask] += w[mask] * expert(x[mask])
        return out
```

真实实现会用 **grouped GEMM** 把"同一专家的 token"聚成一批并行算,而不是上面这种 Python 循环。

### MoE 的真正难点:负载均衡

如果 router 学偏了,80% 的 token 都送给同 2 个专家,**那 6 个专家白占显存,而且那 2 个专家成了瓶颈。**

```python
def load_balance_loss(router_logits, n_experts):
    """
    Switch Transformer 的辅助损失
    目标:让每个专家收到的 token 数量尽量平均
    """
    # (B*L, E) → 每个专家被选中的频率
    probs = torch.softmax(router_logits, dim=-1)
    frac = probs.mean(dim=0)                        # 平均路由概率
    counts = (probs.argmax(-1)[:, None] == torch.arange(n_experts, device=probs.device))
    freq = counts.float().mean(dim=0)               # 实际分配频率

    # aux_loss = E × Σ(freq_i × frac_i)
    # 完全均衡时 = 1;越不均衡越大
    return n_experts * (freq * frac).sum()
```

辅助损失系数是个**必须调的旋钮**:

```text
系数太小(0.001)  → 不均衡,某些专家废掉
系数太大(0.1)    → 均衡了,但 router 被强行平均化,变成"假 MoE"
常用:0.01

更隐蔽的问题:专家崩溃(expert collapse)
  某几个专家几乎收不到 token → 它们学不到东西 →
  表现更差 → router 更不会选它们 → 恶性循环
```

::: warn
**MoE 的显存账和稠密模型完全不同。**

```text
DeepSeek-V2: 总参数 236B,激活 21B
  显存需求:236B(全部专家都要装进去!)× 2 字节 = 472 GB
  计算成本:像 21B

结论:MoE 省的是"计算成本",不省"显存"。
      要服务 MoE,你至少需要 8 张 80G 卡(还得量化)。
```

**所以 MoE 适合"有卡但要降成本"的场景,不适合"卡很少"的场景。** 单卡用户别碰 MoE,稠密小模型更实惠。
:::

## 27.4 长上下文:为什么 128K 不等于"能用 128K"

把上下文窗口做到 128K 技术上不难(位置编码改一下,训一训),难的是**保持质量**。

```text
现象:
  模型声称 128K 上下文
  实际测试:把关键信息放在第 50K 位置,模型找不到
  但放在第 1K 或第 120K 位置,能找到

这叫 "lost in the middle"
```

这是 2023 年斯坦福那篇著名论文的结论:**长上下文的检索能力呈 U 形曲线,中间最差。** 到 2024 年后有所改善,但**没有消失**。

```python
def needle_in_haystack(model, context_len, position_ratio):
    """大海捞针测试:在长文中埋一个关键事实,看模型能否找到"""
    haystack = "无关内容。" * (context_len // 5)
    fact = "项目经理的生日是 3 月 17 日。"
    pos = int(len(haystack) * position_ratio)
    prompt = haystack[:pos] + fact + haystack[pos:] + "\n\n项目经理生日是哪天?"

    resp = model(prompt)
    return "3月17" in resp or "3 月 17" in resp
```

**这个测试应该作为长上下文模型上线的必做项。** 跑 10 个位置 × 3 个长度 = 30 次,画成热力图。中间位置成功率明显低的,就是"声称支持但实际不堪用"。

### 真正有效的长度扩展手段

| 手段 | 原理 | 代价 |
|---|---|---|
| **位置插值(PI)** | 把位置 id 压缩到训练范围 | 短文本性能略降 |
| **NTK-aware 缩放** | 按频率调整 RoPE 基频 | 好于 PI |
| **YaRN** | PI + 分频缩放 + 温度补偿 | 目前最平衡 |
| **继续预训练** | 用长文本直接训 | 效果最好,成本最高 |

```python
# transformers 里改 RoPE 缩放(不改权重,但需要"适应"训练)
from transformers import AutoConfig

cfg = AutoConfig.from_pretrained("Qwen/Qwen2.5-7B")
cfg.rope_scaling = {
    "type": "yarn",
    "factor": 4.0,              # 32K → 128K
    "original_max_position_embeddings": 32768,
}
```

::: warn
**"改 rope_scaling 就能扩 4 倍上下文"是个危险的误解。**

只改参数不做训练,模型会出现两个问题:

1. **注意力熵崩溃**:softmax 分布变得极度平,注意力失去焦点。表现是"答得很泛,像没看材料"。
2. **短文本能力下降**:原来 4K 内的任务掉点严重。

必须做至少几亿 token 的长文本继续预训练,才能让模型"适应"新的位置编码。**官方发布的 128K 模型都是训过的,自己改参数的没有。**
:::

## 27.5 结构化输出:让模型吐 JSON 的三种层次

这个需求极其常见(要接下游系统),实现方式差别很大。

```text
① 提示词约束(最弱)
   "只输出 JSON,不要任何其他内容"
   成功率:70~90%,取决于模型听话程度

② 语法约束解码(推荐)
   用 FSM(有限状态机)限制每一步只能采样合法 token
   成功率:100%
   代表:outlines、llama.cpp 的 GBNF、vLLM 的 guided_json

③ 后处理修复(兜底)
   输出坏了就让模型"修一下",或用 json_repair 库
```

```python
# vLLM 的 guided decoding:一行搞定
from pydantic import BaseModel
from vllm import LLM, SamplingParams

class User(BaseModel):
    name: str
    age: int
    city: str

llm = LLM(model="Qwen/Qwen2.5-7B-Instruct", guided_decoding_backend="outlines")
params = SamplingParams(
    guided_json=User.model_json_schema(),
    max_tokens=200,
)
out = llm.generate(["提取:张三,28岁,杭州"], params)
```

**`②` 的原理值得理解**:把 JSON schema 编译成一个状态机,每一步只允许采样"合法前缀的下一批 token",其他 token 的概率置为 -inf。**这保证了 100% 合法,但会略微降低表达质量**(因为排队了一些本来更合理的 token)。

::: tip
**一句话记住**:结构化输出别靠"求"模型听话。**能上语法约束就上语法约束**,100% 成功率的工程价值远大于那一点点质量损失。
:::

**一个具体的失败率数据**:同一个模型、同一份 schema,纯 prompt 约束下严格合法率大约 85%(7B)~96%(70B)。看起来还行,但如果每 100 次有 5 次解析失败需要重试,**端到端延迟的 p99 会被这些重试拉高 3 倍**。语法约束把这个不确定性彻底消掉。

## 27.6 vLLM 调优:那些真正重要的参数

推理引擎的参数多到让人放弃,但真正影响结果的只有下面这些。

```bash
vllm serve Qwen/Qwen2.5-7B-Instruct \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.90 \
  --max-num-seqs 128 \
  --max-num-batched-tokens 8192 \
  --enable-prefix-caching \
  --kv-cache-dtype fp8 \
  --enable-chunked-prefill
```

| 参数 | 含义 | 怎么调 |
|---|---|---|
| `max-model-len` | 最大上下文 | **不要设成模型上限**,按实际需求设。设 32K 会占掉大量 KV 空间 |
| `gpu-memory-utilization` | 最多用多少显存 | 0.9 是安全的默认值;独占机器可到 0.95 |
| `max-num-seqs` | 同时跑多少请求 | 大→吞吐高但延迟高;小→延迟低但成本高 |
| `max-num-batched-tokens` | 一次 batch 最多多少 token | 影响 prefill 分块,疯大值会增加 p99 |
| `kv-cache-dtype` | KV 精度 | `fp8` 省一半显存,掉点极小 |

**最关键的两个决策:**

```text
① max-model-len 设太大 → KV Cache 池变小 → 并发上不去
   7B,80G 卡,max-model-len=32768 时:
     单个请求的 KV Cache 最多 524KB/token × 32768 = 17 GB
     加上权重 14GB,只剩 49GB → 只能塞 ~3 个满长请求
   改成 8192 后 → 可以塞 12 个
   → 除非真的需要长上下文,否则别设大

② enable-chunked-prefill → 让长 prompt 的 prefill 切片,
   不阻塞已经在 decode 的请求
   → 大幅改善 p99 延迟,吞吐略降
   → 生产环境必开
```

::: warn
**一个几乎所有人都踩过的坑:`max-model-len` 和模型实际能力不匹配。**

模型训练时是 4K,你设成 32K。vLLM 不报错,但它会在 32K 上下文中"正常工作"——质量崩了而已,而且你会以为这是正常表现。

**正确做法:查模型的 config.json 里的 `max_position_embeddings`,不要超过它。** 那不是建议值,是训练时的硬上限。
:::

## 27.7 本章小结

```text
1. 投机解码:小模型猜、大模型验。验证 N 个 token 的成本≈1 个,
   所以接受率高时能快 3~5 倍。前提是同 tokenizer、接受率 >60%。

2. 投机解码省延迟不省吞吐,高并发场景反而有害。
   Prompt lookup 零模型成本,在 RAG/改写场景最划算。

3. 前缀缓存把重复 prefill 完全省掉,但要求"从头严格一致"。
   把动态内容(时间戳、用户 ID)移到 prompt 最末尾。

4. MoE 省计算不省显存。236B 的 MoE 要装 472GB 权重。
   单卡用户别碰。辅助损失系数 0.01 是关键旋钮。

5. 长上下文有 "lost in the middle",128K 不等于能用 128K。
   上线前必做大海捞针测试,画位置-成功率曲线。

6. rope_scaling 改了必须继续预训练,否则注意力熵崩溃。

7. 结构化输出用语法约束解码(guided decoding),100% 合法。
```

下面进入最后一大部分:模型上线之后的世界。评测、实验、数据栈、安全合规、成本核算——这些决定了模型能不能真正产生价值。
