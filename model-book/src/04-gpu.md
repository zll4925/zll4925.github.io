# 第 4 章　GPU 与 CUDA:算力到底落在哪里

<!-- part: 第一部分 · 地基 -->

上一章讲了显存怎么算、精度怎么选,那是"账面上"的算力。这一章往下钻一层:一块 GPU 里面到底是什么结构,你的 `X @ W` 是怎么被拆成几千个线程跑完的,以及为什么有些看起来"算量一样"的操作,速度能差二十倍。

学这一章不是为了让你去写 CUDA kernel——绝大多数模型工程师一辈子不写。**是为了让你在遇到"这一步为什么这么慢"时,能判断出它是算力瓶颈、访存瓶颈,还是根本没并行起来。**

## 4.1 一块 GPU 里有什么

把 GPU 想成一个"几千人的工厂",CPU 是"几十人的精工车间"。两者的差别不在单个人的手艺,在组织方式。

```text
              GPU (A100)                      CPU (典型服务器)
    ┌──────────────────────────┐      ┌──────────────────────┐
    │  108 个 SM               │      │  32~64 个核心         │
    │  ┌────────────────────┐  │      │  ┌────────────────┐  │
    │  │ 每个 SM:           │  │      │  │ 每核:          │  │
    │  │  4 个 warp 调度器  │  │      │  │  乱序执行      │  │
    │  │  64 个 FP32 单元   │  │      │  │  分支预测      │  │
    │  │  32 个 FP64 单元   │  │      │  │  大容量 L1/L2  │  │
    │  │  4 个 Tensor Core  │  │      │  │  256KB 寄存器  │  │
    │  │  192KB 共享内存    │  │      │  └────────────────┘  │
    │  │  65536 个寄存器    │  │      │                      │
    │  └────────────────────┘  │      │  主频 3.5 GHz        │
    │  80GB HBM2e,2 TB/s       │      │  内存 512GB,~0.3TB/s │
    └──────────────────────────┘      └──────────────────────┘
      算力 ~312 TFLOPS (bf16)            算力 ~2 TFLOPS (fp32)
```

三个数字要记住,它们解释了后面所有现象:

- **算力比是 150:1**,带宽比只有 6:1。这个不平衡就是一切优化问题的根源。
- **SM(Streaming Multiprocessor)是真正的执行单元**,108 个 SM 互相独立,靠调度器分配线程块。
- **共享内存只有 192KB,寄存器只有 256KB 一组**。所有"快速"的算法,本质都是想办法把数据搬进这两块小地方反复用。

::: tip
**一句话记住**:GPU 快不是因为单个核快,是因为它能同时让几万个线程做同一件事。**凡是"每个线程做的事不一样"的代码,在 GPU 上都会慢。**
:::

## 4.2 CUDA 编程模型:三层的名字先对上

PyTorch 里那些 `grid`、`block`、`thread` 的概念,平时被封装得看不见,但报错信息和性能分析工具里全是它们。

```text
kernel 启动一次 = 一个 grid
       │
       ├── block 0  ──── 分配给 SM 0
       │     ├── warp 0 (thread 0-31)
       │     ├── warp 1 (thread 32-63)
       │     └── ...
       ├── block 1  ──── 分配给 SM 1
       └── ...
```

对应关系:

| 概念 | 是什么 | 物理映射 |
|---|---|---|
| **thread** | 最小执行单位,一个线程算一个元素 | 一个 CUDA core 的一路 |
| **warp** | 32 个 thread 一组,**硬件调度的最小单位** | 一个 warp 调度器 |
| **block** | 若干 warp,共享一块共享内存 | 一个 SM 上可同时驻留多个 block |
| **grid** | 所有 block | 整个 GPU |

**warp 是 32 这个数字非常关键。** 一个 warp 里的 32 个线程执行**同一条指令**,只是数据不同(SIMT)。如果这 32 个线程在 `if` 分支里走了不同路径,硬件会把两条路都执行一遍,把不该走的那半屏蔽掉——这叫 **warp divergence(分支发散)**,是最典型的性能杀手。

```python
# 这段 PyTorch 代码看起来完全正常
import torch

x = torch.randn(1024, 1024, device='cuda')
# 问题在这里:一半元素走 if,一半走 else
y = torch.where(x > 0, x * 2, torch.sqrt(torch.abs(x)))
```

`torch.where` 的语义是"两个分支都算,再挑"。所以这个写法**没省任何计算**,只是让你少写几行。真正省掉一半计算,得用别的办法(比如先分组再算)。

::: warn
**`torch.where` 不是短路求值。** 很多人以为 `torch.where(cond, a, b)` 只计算被选中的那支,实际上 `a` 和 `b` 都会被完整计算,开销是两个分支之和。如果 `b` 里有 `torch.log(x)`,x 可能为负,你会得到 NaN,即使这些 NaN 最终被丢弃——但反向传播时 NaN 会污染梯度。
:::

## 4.3 一个矩阵乘法是怎么被拆开的

`C = A @ B`,A 是 (M,K),B 是 (K,N)。朴素实现里每个线程算 C 的一个元素:

```python
# 朴素版本(伪 CUDA)
__global__ void matmul(float* A, float* B, float* C, int M, int N, int K) {
    int row = blockIdx.y * blockDim.y + threadIdx.y;
    int col = blockIdx.x * blockDim.x + threadIdx.x;
    float acc = 0.0f;
    for (int k = 0; k < K; k++) {
        acc += A[row * K + k] * B[k * N + col];   // 两次全局内存读!
    }
    C[row * N + col] = acc;
}
```

这个版本的天真之处在于:**每次循环都从全局内存(HBM)读两个数**。A100 的 HBM 带宽 2 TB/s,而算一次乘加只要 1/312T 秒。读完一个数的时间够算上百次乘加——**完全被内存拖死了**。

真实的高性能实现叫 **分块(tiling)**:每个线程块负责算 C 的一个 16×16 小块,把对应的 A 行块和 B 列块搬进共享内存,然后块内反复复用。

```text
朴素版:  每次乘加  →  2 次 HBM 读      访存:计算 ≈ 100 : 1
分块版:  每次乘加  →  2/16 次 HBM 读    访存:计算 ≈ 6 : 1
分块+寄存器:                             访存:计算 ≈ 1 : 4
```

这个优化把矩阵乘从"内存受限"变成"计算受限",性能差 10~30 倍。**cuBLAS 做的就是这件事**,所以你在 PyTorch 里写 `A @ B`,底层跑的是一个经过十几年打磨的分块 kernel。

**这条链路必须记住:**

```text
Python:  A @ B
   ↓  torch.dispatch
ATen:    at::mm_out()
   ↓  按 dtype/device/shape 选择
cuBLAS:  cublasGemmEx()  或  cublasLtMatmul()
   ↓  内部选 kernel、选分块参数、可能拆分
GPU:     __global__ gemm_128x128_...   在几千个 SM 上跑
```

**这就是为什么形状会显著影响速度。** cuBLAS 为特定形状预编译了几百个 kernel,`(4096,4096)@(4096,4096)` 可能落到一个极优的 kernel,而 `(4097,4096)@(4096,4096)` 落到一个平庸的。同一个模型,把 batch size 从 32 改成 33,吞吐掉 15% 是常见的事。

::: do
**测一下形状的威力:**

```python
import torch, time

def bench(m, n, k, iters=50):
    a = torch.randn(m, k, device='cuda', dtype=torch.bfloat16)
    b = torch.randn(k, n, device='cuda', dtype=torch.bfloat16)
    for _ in range(10): a @ b          # warmup
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    for _ in range(iters): a @ b
    torch.cuda.synchronize()
    ms = (time.perf_counter() - t0) / iters * 1000
    flops = 2 * m * n * k
    print(f"{m}x{n}x{k}: {ms:.3f} ms  {flops/ms/1e9:.0f} TFLOPS")

for d in [4096, 4097, 8192, 8193]:
    bench(d, d, d)
```

你会看到 4096 和 4097 的吞吐不一样,有的卡上差 20% 以上。**这不是 PyTorch 的锅,是 kernel 选择的结果。**
:::

## 4.4 访存瓶颈:为什么量化不一定更快

推理优化里有个反直觉现象:**把模型从 fp16 量化到 int8,理论上算力翻倍,实测可能只快 20%。**

原因在 roofline 模型。一次 token 生成(decode 阶段,batch=1):

```text
读一遍全部权重:  7B × 2 bytes = 14 GB
A100 带宽:       2 TB/s   → 耗时 7.0 ms
算一遍:          2 × 7B = 14 GFLOP
A100 算力:       312 TFLOPS → 耗时 0.045 ms
```

**访存是计算的 155 倍。** 这个场景下 GPU 有 99% 的时间在等内存,你把算力提到 10 倍也毫无用处。只有把**字节数减半**才有效——所以 int8 量化确实能快接近 2 倍(14GB → 7GB),但 fp8、int4 的收益就开始打折,因为还有 kernel 启动、反量化、算子衔接等固定开销。

```text
Roofline 判断法:
  算术强度 = FLOPs / Bytes

  A100 的拐点 = 312e12 / 2e12 = 156 FLOP/Byte

  强度 < 156  →  访存受限,优化访存(量化、融合、缓存)
  强度 > 156  →  计算受限,优化算力(TF32、稀疏、更低精度)
```

不同阶段的算术强度差别巨大:

| 阶段 | batch | 算术强度 | 瓶颈 | 该优化什么 |
|---|---|---|---|---|
| prefill | 大 | 高(批量算) | **计算** | 算力利用率、FlashAttention |
| decode | 1 | ~2 | **访存** | 量化、KV Cache、批处理 |
| decode | 256 | ~500 | 计算 | 同上但要重算 |

**这就是为什么连续批处理(continuous batching)对吞吐的提升那么大**:它把 decode 从"访存受限"推到"计算受限"区间,让买来的算力真正用上。

::: warn
**别用"算力利用率的百分比"衡量推理服务。** 单条请求的 decode 阶段算力利用率只有 0.6% 是正常的,不是故障。要看的是 **tokens/s per GPU** 和 **每百万 token 成本**。用 `nvidia-smi` 的 GPU-Util 判断推理服务是否健康,结论几乎总是错的。
:::

## 4.5 FlashAttention:一个纯粹由访存驱动的算法

这是理解"访存决定算法"的最好案例。

标准注意力要算 `S = softmax(QKᵀ)V`,中间矩阵 S 的形状是 (L, L)。L=8192 时,一个头就是 64M 个元素,fp16 下 128MB。加上多头、多层,**中间矩阵根本放不进 SRAM,只能反复写回 HBM**:

```text
朴素实现的内存往返(L=8192, 单个头):
  QKᵀ 写入 HBM:    128 MB
  读回算 softmax:   128 MB
  softmax 写回:     128 MB
  读回乘 V:         128 MB
  ─────────────────────────
  总计每层每头:     512 MB  (实际远超此数,还有中间态)
```

FlashAttention 的做法是**分块 + 不落盘**:把 Q 切成小块,每块在片上 SRAM 里完成 QKᵀ → softmax → 乘 V 的全过程,通过在线 softmax(online softmax)技巧维护正确的归一化因子,中间结果永不写回 HBM。

```text
FlashAttention 的访存:
  只读 Q、K、V 各一遍:  3 × 128MB
  只写输出 O:            128MB
  ──────────────────────
  总计:                  512MB → 但 L 越大差距越悬殊
```

**注意:FlashAttention 的计算量和标准注意力一模一样**,都是 O(L²d)。它只减少访存,速度就提升了 2~4 倍,显存从 O(L²) 降到 O(L)。

```python
# PyTorch 2.x 里已经是默认路径
import torch.nn.functional as F

# 满足条件时会自动走 flash 实现:
#   - dtype 为 fp16/bf16
#   - head_dim <= 256 且是 8 的倍数
#   - 不需要返回注意力权重
out = F.scaled_dot_product_attention(q, k, v, is_causal=True)

# 看实际用了哪个后端
from torch.nn.attention import sdpa_kernel, SDPBackend
with sdpa_kernel(SDPBackend.FLASH_ATTENTION):
    out = F.scaled_dot_product_attention(q, k, v)
```

::: warn
**以下情况会静默退回慢路径,而且不报错:**
- 用了 `attn_mask` 传一个浮点 mask(只有布尔 mask 才走 flash)
- `dtype` 是 fp32
- `head_dim` 不是 8 的倍数
- 调用了 `need_weights=True`

线上服务里 30% 的性能损失,经常是某次重构把 `is_causal` 改成了手动 `attn_mask`。**升级完模型一定要用 profiler 确认 attention 走的是 flash kernel。**
:::

## 4.6 算子融合:省掉的是内存往返,不是计算

上面说的道理可以推广:**相邻的两个小算子,瓶颈几乎总是中间的临时张量。**

```python
# 分开写:4 次 kernel 启动 + 3 个中间张量落到 HBM
h = x @ W1 + b1
h = torch.relu(h)
h = h @ W2 + b2

# 中间张量 h:
#   @ W1 输出   → 写 HBM
#   + b1        → 读 HBM,写 HBM
#   relu        → 读 HBM,写 HBM
#   @ W2        → 读 HBM
```

`torch.compile` 做的事情之一就是**把这些融合成一个 kernel**:

```python
import torch

model = MyModel().cuda()
opt_model = torch.compile(model)         # 首次调用会花 10~60 秒编译
y = opt_model(x)                          # 之后稳定加速

# 看它做了什么
TORCH_LOGS="inductor" python train.py
```

典型融合收益(batch 小、模型小的情况下最明显):

| 场景 | 未融合 | 融合后 | 提升 |
|---|---|---|---|
| MLP 三层(小 batch) | 100% | 55% | 1.8× |
| LayerNorm + 残差 | 100% | 62% | 1.6× |
| Adam 更新 | 100% | 70% | 1.4× |
| 大 batch 矩阵乘 | 100% | 97% | 1.03× |

**规律很清楚:融合省的是"固定开销 + 访存",所以对访存受限的环节收益最大,对纯大矩阵乘几乎没用。**

::: note
**为什么 `torch.compile` 有时候反而变慢?** 三个常见原因:

1. **形状变化触发重编译**。每次 batch size 不同就编译一遍,累计几分钟。解法:`torch.compile(dynamic=True)`,或把 batch 固定下来。
2. **图断裂(graph break)**。遇到 Python 控制流、`.item()`、`.cpu()` 就断图,断点两侧只能分别优化,融合不了。
3. **编译时间不算在收益里**。短任务(几十步就结束)编译成本收不回来。

`TORCH_LOGS="graph_breaks"` 能列出所有断点,这是排查的第一步。
:::

## 4.7 怎么看懂一次 GPU 性能下降

给一套可执行的判断流程,遇到"这一步好慢"照着走。

### 第一步:确认 GPU 到底在干什么

```bash
# 每 1 秒采一次,连续 10 次
nvidia-smi dmon -s pucm -c 10

# 关键列:
#   sm  —— SM 利用率(%)
#   mem —— 显存控制器利用率(%)
#   pwr —— 功耗(W)
```

判读:

```text
sm 高 + mem 中      → 计算受限,正常
sm 低 + mem 高      → 访存受限,考虑量化/融合
sm 低 + mem 低      → 没并行起来,查数据加载或 kernel 太小
sm 高 + mem 高 + pwr 低  → 在自旋等待,查同步/通信
```

### 第二步:找出最热的 kernel

```bash
# 有 Nsight Systems 的话(最准确)
nsys profile -o prof --force-overwrite true python train.py
nsys stats --report cuda_gpu_kern_sum prof.nsys-rep

# 没有的话用 PyTorch 自带的
python -c "
import torch
from torch.profiler import profile, ProfilerActivity
with profile(activities=[ProfilerActivity.CUDA]) as prof:
    train_one_epoch()
print(prof.key_averages().table(sort_by='cuda_time_total', row_limit=15))
"
```

输出的表里看 **`cuda_time_total` 占比**。如果前几名是 `elementwise_kernel`、`vectorized_elementwise` 这类,说明**融合没做好**,有很多小算子各跑一趟。如果是 `ampere_sgemm`、`cutlass` 打头的,说明主计算正常。

### 第三步:看是"卡在算"还是"卡在等"

```text
profiler 里两个关键差值:

  CPU 时间远大于 GPU 时间  →  CPU 喂不饱 GPU,查 dataloader
  GPU 时间里有大量空洞    →  在等同步/通信/内存分配

典型空洞原因:
  · 每个 batch 都 .item() 或 .cpu()  →  强制同步,GPU 空等
  · loss.backward() 里有 torch.cuda.synchronize()
  · 多卡训练里 all-reduce 没和 backward 重叠
```

### 第四步:常见症状对照表

| 症状 | 最可能的原因 | 立刻能做的 |
|---|---|---|
| GPU-Util 30%,显存满 | dataloader 瓶颈 | `num_workers` 加倍、`pin_memory=True`、`persistent_workers=True` |
| 前几个 batch 快,后面变慢 | 内存碎片 / 显存增长 | 检查是否有 list 累积张量、设置 `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` |
| 多卡比单卡还慢 | 通信开销超过收益 | 检查是否小模型多卡、是否用了 `find_unused_parameters=True` |
| 每步时间在跳(周期性慢) | GC 或 checkpoint 保存 | 关掉每步保存、`gc.freeze()` |
| 第一个 batch 特别慢(几十秒) | 编译/kernel 预热 | 正常,但服务化要预热,别让用户撞上 |

::: do
**一个能在任何训练脚本里直接用的诊断片段:**

```python
import time, torch

class Timer:
    def __init__(self, warmup=5):
        self.warmup, self.n = warmup, 0
        self.t = time.perf_counter()

    def tick(self, tag=""):
        torch.cuda.synchronize()
        now = time.perf_counter()
        dt = (now - self.t) * 1000
        self.t = now
        self.n += 1
        if self.n > self.warmup:
            print(f"[{self.n:4d}] {tag:12s} {dt:8.2f} ms")
        return dt

# 用法:卡住哪一段就看哪一段
tm = Timer()
for step, batch in enumerate(loader):
    tm.tick("data")
    x, y = batch[0].cuda(), batch[1].cuda()
    tm.tick("h2d")
    loss = model(x, y)
    tm.tick("fwd")
    loss.backward()
    tm.tick("bwd")
    opt.step(); opt.zero_grad(set_to_none=True)
    tm.tick("step")
    if step > 20: break
```

哪一段最慢,问题就在哪一段。这个 20 行的东西,比大多数性能分析工具更快给出答案。
:::

## 4.8 显存分配器:那个 "reserved but not allocated" 的秘密

`nvidia-smi` 显示用了 40GB,但 `torch.cuda.memory_allocated()` 只有 25GB。这个差值是**缓存**,不是泄漏。

```python
import torch

print(torch.cuda.memory_allocated() / 1e9, "GB  ← 张量实际占用")
print(torch.cuda.memory_reserved() / 1e9,   "GB  ← 分配器向驱动申请的总量")
print(torch.cuda.max_memory_allocated() / 1e9, "GB  ← 峰值")
```

PyTorch 的 caching allocator 行为:**向驱动申请一大块,然后自己切给张量用;张量释放后内存不还给驱动,留在池子里等下次复用。** 这样做是因为 `cudaMalloc` 有毫秒级开销,频繁调用会严重拖慢训练。

但这也带来一个经典问题:**碎片**。

```text
申请顺序:  [4GB] [1GB] [4GB] [1GB] ...
释放中间的小块后:
  [空0.5G][占用][空0.5G][占用]...   ← 池子里总量够,但找不到连续 4GB

结果:OOM,而 memory_allocated 明明没到上限
```

两个解法:

```bash
# ① PyTorch 2.1+ 的可扩展段分配,大幅缓解碎片
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True

# ② 兜底:真的需要时手动清池(会同步,很慢,只在 OOM 边缘用)
```

```python
import torch
torch.cuda.empty_cache()      # 把池子还给驱动,训练循环里不要调
```

::: warn
**`torch.cuda.empty_cache()` 不是 OOM 的解药。** 它只是把**未使用**的缓存还给驱动,正在用的一个字节都不会释放。所有"在训练循环里每步调 empty_cache"的代码,都在给自己制造 5%~15% 的性能损失,什么也没解决。真要省显存,看第 3 章那六个解法(梯度累积、checkpointing、混合精度、ZeRO……)。
:::

## 4.9 什么时候必须写 CUDA(几乎不用)

诚实地说:**模型工程师 99% 的场景不需要写 CUDA。** 需要自己动手的只有这几种:

| 场景 | 为什么现有算子不行 | 现在的替代方案 |
|---|---|---|
| 自定义注意力 mask / 位置编码 | 标准算子表达不了 | Triton,或 `torch.compile` 自动生成 |
| 融合特殊算子链 | 跨算子融合 | Triton(比 CUDA C 简单一个量级) |
| 极致推理内核(int4 GEMM) | 需要手调 tiling | 用现成库:TRT-LLM、vLLM、Marlin |
| 研究新算法结构 | 无实现 | Triton + `torch.library` 注册 |

**Triton 是现在的首选**,它用 Python 写,自动处理 warp 调度和共享内存,能手写性能接近 cuBLAS 的 kernel:

```python
import triton, triton.language as tl

@triton.jit
def add_kernel(x_ptr, y_ptr, out_ptr, n, BLOCK: tl.constexpr):
    pid = tl.program_id(0)
    offs = pid * BLOCK + tl.arange(0, BLOCK)
    mask = offs < n
    x = tl.load(x_ptr + offs, mask=mask)
    y = tl.load(y_ptr + offs, mask=mask)
    tl.store(out_ptr + offs, x + y, mask=mask)

def add(x, y):
    out = torch.empty_like(x)
    n = x.numel()
    add_kernel[(triton.cdiv(n, 1024),)](x, y, out, n, BLOCK=1024)
    return out
```

注意 `BLOCK` 这个参数:它就是 block 的大小,决定了并行粒度。**这也是 Triton 的核心思想——你只管"每块数据怎么算",不管"哪个线程算哪个数"。**

## 4.10 这一章要记住什么

```text
1. GPU 的强项是"几万个线程做同一件事"。分支发散、小 kernel、
   串行逻辑,都是它的死穴。

2. 一切优化先判断 roofline:
     算术强度 < 156 FLOP/Byte → 访存受限 → 量化、融合、复用
     算术强度 > 156           → 计算受限 → 精度、稀疏、更好 kernel

3. decode 阶段 99% 时间在等内存。这就是量化有效的根本原因,
   也是为什么"提升算力"对单请求延迟毫无帮助。

4. FlashAttention 计算量没变,只省访存,就快了 2~4 倍。
   凡是"中间矩阵放不进 SRAM"的算法,都有这个优化空间。

5. 融合省的是固定开销和访存,对大矩阵乘没用。torch.compile
   的收益和模型大小成反比。

6. 性能问题先分清:算得慢 / 喂得慢 / 在空等。
   nvidia-smi dmon + 那个 20 行 Timer,能解决 80% 的问题。

7. 你几乎不需要写 CUDA。要写就用 Triton。
```

下一章回到"工程"层面:一张卡装不下、一张卡训不动的时候,多张卡怎么协作——以及为什么"加了 8 张卡,只快了 4 倍"是正常的甚至算好的。
