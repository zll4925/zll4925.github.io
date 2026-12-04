# 第 23 章　推理优化:让模型跑得又快又便宜

<!-- part: 第五部分 · 大模型 -->

模型训出来只是开始,真正烧钱的是推理。一次调用 0.01 元看起来不多,一天 100 万次就是 1 万元。

这一章讲清四件事:推理慢在哪、KV Cache 怎么省、量化怎么选、以及 vLLM 为什么快。

## 23.1 先定位瓶颈:prefill 和 decode

推理分两个阶段,瓶颈完全不同:

```text
① Prefill(预填充):处理整个 prompt
   一次性算完所有输入 token
   计算密集(compute-bound),GPU 利用率高
   时间与 prompt 长度成正比

② Decode(解码):逐个生成输出 token
   每次只生成 1 个 token
   显存带宽密集(memory-bound),GPU 利用率低
   时间与输出长度成正比
```

**关键数据:decode 阶段,GPU 的计算单元大部分是空闲的。** 因为每生成一个 token,都要把整个模型的权重从显存读一遍,但只做了 1 个 token 的计算。瓶颈在"搬运权重"而不是"计算"。

```text
decode 一步:
  读 7B 参数 × 2 字节 = 14 GB
  算 2 × 7B FLOPs(约 14 GFLOP)
  A100 带宽 2 TB/s → 读 14GB 需 7ms
  A100 算力 312 TFLOPS → 算 14GFLOP 需 0.045ms

  → 带宽耗时是计算的 150 倍
```

**这就是为什么 batch 对吞吐影响巨大**:一次读权重,可以同时给 32 个请求算,吞吐提升 32 倍,而耗时几乎不变。**推理优化的核心思路,就是"让每次读权重干更多活"。**

## 23.2 KV Cache:省掉重复计算

第 18 章讲过原理,这里算清成本。

```python
# KV Cache 大小
def kv_cache_bytes(n_layers, n_kv_heads, d_head, seq_len, batch, dtype_bytes=2):
    return 2 * n_layers * n_kv_heads * d_head * seq_len * batch * dtype_bytes

# LLaMA-2 7B(fp16, MHA)
print(kv_cache_bytes(32, 32, 128, 4096, 1) / 1e9, "GB")   # 2.1 GB
print(kv_cache_bytes(32, 32, 128, 4096, 32) / 1e9, "GB")  # 68.7 GB ← 爆了
```

**GQA(分组查询注意力)是解决这个问题的关键:**

```text
MHA(多头):     32 个 Q 头,32 个 KV 头 → KV Cache 最大
GQA(分组):     32 个 Q 头,8 个 KV 头  → KV Cache 小 4 倍
MQA(多查询):   32 个 Q 头,1 个 KV 头  → KV Cache 小 32 倍,但效果下降
```

```text
MHA:  Q Q Q Q Q Q Q Q
      | | | | | | | |
      K K K K K K K K
      V V V V V V V V

GQA:  Q Q Q Q Q Q Q Q
      |  |  |  |
      K  K  K  K          ← 每 2 个 Q 共享 1 组 KV
      V  V  V  V
```

LLaMA-2 70B、LLaMA-3、Qwen2 全都用 GQA。**它把 70B 模型的 KV Cache 从"不可用"降到"可用"。**

**另外两个省 KV Cache 的技术:**

| 技术 | 做法 | 效果 |
|---|---|---|
| **PagedAttention** | 把 KV Cache 分页管理,像操作系统管理内存 | 碎片率从 60% 降到 4% |
| **KV Cache 量化** | 存成 int8/fp8 | 省 50%,精度损失很小 |
| **滑动窗口** | 只保留最近 N 个 token | 长对话省很多,但会丢远距离信息 |

## 23.3 量化:用精度换速度和显存

| 精度 | 7B 模型大小 | 相对速度 | 质量损失 |
|---|---|---|---|
| fp16 / bf16 | 14 GB | 1.0× | 无 |
| int8 | 7 GB | 1.5～2× | 极小 |
| **int4 (GPTQ/AWQ)** | 3.5 GB | 2～3× | 小 |
| int4 (GGUF Q4_K_M) | 4.1 GB | CPU 可用 | 小 |
| int2 | 1.8 GB | 快 | **明显** |

**四种主流量化方案:**

**① GPTQ**:训练后量化,用校准数据逐层最小化重构误差。适合 GPU 推理。

```bash
$ pip install auto-gptq
$ python -c "
from auto_gptq import AutoGPTQForCausalLM
model = AutoGPTQForCausalLM.from_quantized('Qwen/Qwen2.5-7B-Instruct-GPTQ-Int4')
"
```

**② AWQ**:激活感知的权重量化,只保护 1% 的关键权重,效果通常优于 GPTQ。

**③ GGUF**:llama.cpp 的格式,支持 CPU/混合推理。**Mac 和没有 GPU 的机器首选。**

```bash
$ ./llama-cli -m qwen2.5-7b-q4_k_m.gguf -p "你好" -n 128
```

**④ FP8**:H100 原生支持,几乎无损,速度接近 int8。

| 场景 | 推荐 |
|---|---|
| GPU 服务,追求吞吐 | AWQ int4 或 FP8 |
| 单卡消费级(4090/3090) | GPTQ int4 |
| Mac / 无 GPU | GGUF Q4_K_M |
| 质量要求极高 | fp16 / bf16 |

::: warn
**量化会放大模型的"坏习惯"。** 一个本来就爱幻觉的模型,量化后幻觉可能更多。**上线前必须用同一套评测集对比量化前后的效果**,不能只看"能跑"。
:::

## 23.4 连续批处理:吞吐提升的关键

传统批处理是"静态"的:一批请求同时开始,等最长的那个生成完才一起返回。

```text
静态批处理:
请求A (生成长度 20)  ████████████████████
请求B (生成长度 100) ████████████████████████████████████████████████████
请求C (生成长度 5)   █████
                     ↑ B 生成期间,A 和 C 的槽位一直空着 → 浪费
```

**连续批处理(Continuous Batching)** 是"谁生成完谁就走,新请求立刻补进来":

```text
连续批处理:
槽位1: A████████C████D██████...
槽位2: B████████████████████████...
槽位3: E████F████████...
        ↑ 每个槽位一直在工作
```

**效果:吞吐提升 5～20 倍**,这是 vLLM 相比 HuggingFace `generate` 最大的优势。

## 23.5 vLLM:为什么它快

vLLM 的三个核心优化:

**① PagedAttention**

把 KV Cache 切成固定大小的 block(比如 16 个 token),用页表管理。好处:

- **没有内存碎片**:不用预分配最大长度;
- **可以共享**:同一个 prompt 的多个采样共享 KV(parallel sampling 省 50% 显存)。

```text
传统:每个请求预分配 max_len 的空间 → 用不完就浪费
Paged:按需分配 block,用完的立即回收
```

**② 连续批处理**(上面讲过)

**③ CUDA Graph / 算子融合**

把多个小算子合并成一个大 kernel,减少启动开销。

```python
from vllm import LLM, SamplingParams

llm = LLM(
    model="Qwen/Qwen2.5-7B-Instruct",
    tensor_parallel_size=1,
    gpu_memory_utilization=0.9,
    max_model_len=8192,
    quantization="awq",
)

params = SamplingParams(temperature=0.7, top_p=0.9, max_tokens=512)
outputs = llm.generate(["你好,介绍一下自己"], params)
print(outputs[0].outputs[0].text)
```

**性能对比(7B 模型,A100):**

| 方案 | 吞吐(token/s) | 首 token 延迟 |
|---|---|---|
| HF `generate`(batch=1) | ~40 | ~200ms |
| HF `generate`(batch=32) | ~600 | ~2s |
| **vLLM(连续批处理)** | **~2500** | **~150ms** |

**这就是为什么生产环境几乎都用 vLLM / TGI / SGLang,而不是 `model.generate()`。**

## 23.6 三个延迟指标:别只看平均值

用户感知的延迟不是一个数,而是三个:

```text
TTFT (Time To First Token):  从发出请求到收到第一个字
  决定"感觉快不快"。受 prefill 影响,和 prompt 长度强相关

TPOT (Time Per Output Token): 每个后续 token 的间隔
  决定"读起来流不流畅"。受 decode 速度影响

E2E (End to End): 总耗时
  = TTFT + TPOT × 输出长度
```

| 场景 | 关键指标 | 目标 |
|---|---|---|
| 聊天(流式) | **TTFT** | < 500ms |
| 聊天(非流式) | E2E | < 3s |
| 批量处理 | 吞吐 | 越高越好 |
| 代码补全 | TTFT + TPOT | 都要低 |

**优化手段和指标对应:**

| 想优化 | 手段 |
|---|---|
| TTFT | 减 prompt 长度、prefix caching、更快的 prefill |
| TPOT | 量化、GQA、更小的模型 |
| 吞吐 | 连续批处理、增大 batch、TP 并行 |

**Prefix Caching** 特别值得提:如果大量请求共享同一个 system prompt,可以缓存这段的 KV,跳过重复的 prefill:

```python
llm = LLM(model="...", enable_prefix_caching=True)
```

**在 RAG 场景下,这能省 30%～50% 的 prefill 时间**,因为 system prompt 和检索到的文档前缀经常重复。

## 23.7 成本优化的优先级

按 ROI 从高到低:

| 优先级 | 手段 | 典型收益 | 代价 |
|---|---|---|---|
| 1 | **换更小的模型** | 成本降 5～10 倍 | 需要验证效果 |
| 2 | **减少输出长度** | 线性降本 | 改 prompt |
| 3 | **Prefix caching** | 省 30%～50% prefill | 无 |
| 4 | **量化 int4** | 省 50% 显存,快 2 倍 | 轻微质量损失 |
| 5 | **连续批处理** | 吞吐 5～20 倍 | 需要换框架 |
| 6 | **投机解码** | 快 2～3 倍 | 需要小模型配合 |
| 7 | 自建 vs API | 视规模而定 | 运维成本 |

**第 1 项永远先做。** 很多团队用 70B 模型做简单分类,换成 7B 甚至 BERT 效果一样,成本降 10 倍。**在优化推理之前,先确认"这个任务真的需要这么大的模型吗"。**

**投机解码(Speculative Decoding)** 值得一提:用一个小模型快速"猜"几个 token,大模型一次性验证。猜对的直接用,猜错的回退。

```text
小模型: 我 今 天 很 开 心     (快速生成 5 个草稿)
大模型: ✓ ✓ ✓ ✓ ✗           (一次前向验证)
结果:   我 今 天 很 [重算]    (4 个被接受)
```

**关键:验证 5 个 token 和生成 1 个 token 的耗时差不多**(因为瓶颈是读权重),所以只要有 60% 的接受率,就能加速 2～3 倍。

::: tip
**一句话记住**:推理优化的本质是"**让每次读权重的计算量更大**"。batch、连续批处理、投机解码,都是在做这件事。而 KV Cache 和量化,是在减少"要搬运的东西"。
:::

::: do
**测一次真实的推理性能,并做三个优化。**

1. 用 vLLM 起一个 7B 模型(量化版),测单请求的 TTFT、TPOT、吞吐;
2. 并发 32 个请求,再测一次,观察吞吐变化;
3. 打开 `enable_prefix_caching`,用相同的 system prompt 发 100 个请求,对比开启前后的 TTFT;
4. 把输出长度从 512 降到 128,算成本变化;
5. 写下:你的场景下,最值得做的一个优化是什么?

第 5 步的答案通常不是"换更快的框架",而是"把输出变短"或"换个更小的模型"。
:::

::: note
**本章讲"怎么优化",第 37 章讲"优化之前先选对框架"。**

如果你还没选型,建议先看第 37.2 节的六维特性矩阵——**有些优化项(vLLM 的 chunked prefill、SGLang 的 RadixAttention)在你选框架的那一刻就已经决定了**,换了框架才能关掉/打开。选错框架以后,再在本章里调参数是有上限的。
:::
