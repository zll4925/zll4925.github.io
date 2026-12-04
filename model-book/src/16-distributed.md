# 第 16 章　分布式训练:一张卡装不下之后

<!-- part: 第四部分 · 深度学习 -->

到这里你已经能训一个模型了。但真实工作里常见的局面是:模型 7B,手上一张 24G 卡;或者模型能装下,但要训一个月。

多卡能解决这两个问题的方向不一样——**前者要省显存,后者要省时间**。搞混了,就会做出"加了 8 张卡发现显存还是不够"或者"8 张卡只快了 1.2 倍"这种事。

这一章讲清四种并行各自省什么,以及在 PyTorch 里怎么用它们、怎么排查它们卡死。

## 16.1 四种并行,先分清各自解决什么

```text
数据并行 (DP / DDP)
  每张卡一份完整模型,喂不同的数据,梯度求和
  → 显存不变,吞吐 × N

张量并行 (TP)
  把一层矩阵按列/行切开,分到多张卡,算完再拼
  → 显存 ÷ N,通信频繁,必须在同一台机器内

流水线并行 (PP)
  把不同层放到不同卡,像流水线一样传激活值
  → 显存 ÷ N,有气泡,适合超深模型

序列/上下文并行 (SP / CP)
  把长序列切段,注意力跨段通信
  → 显存 ÷ N,专治长上下文
```

四者的组合叫做 **3D 并行**(数据 + 张量 + 流水线),Megatron-LM 训 GPT-3 用的就是它。

关键判断:**先看你缺什么。**

| 你的处境 | 用什么 |
|---|---|
| 单卡能装下,但训练太慢 | **DDP**,最简单,几乎线性加速 |
| 单卡装不下参数 | **ZeRO-2 / ZeRO-3 / FSDP** |
| 层太深,FSDP 通信也扛不住 | **PP** |
| 单层就装不下(70B 以上) | **TP**(必须 NVLink) |
| 序列 32K 以上,激活爆显存 | **SP / 序列并行** |

## 16.2 DDP:最该先用上的那个

PyTorch 的 `DistributedDataParallel` 做的事情很简单:每张卡有完整模型副本,各自跑一个 micro-batch 前向反向,**反向传播算完自己那份梯度后,立刻做一次 all-reduce 把各卡梯度求平均**。

```python
# train_ddp.py
import os, torch, torch.distributed as dist
from torch.nn.parallel import DistributedDataParallel as DDP

def main():
    dist.init_process_group("nccl")          # nccl 是 NVIDIA 的集合通信库
    rank = dist.get_rank()
    local_rank = int(os.environ["LOCAL_RANK"])
    torch.cuda.set_device(local_rank)

    model = MyModel().to(local_rank)
    model = DDP(model, device_ids=[local_rank])

    # 关键:每个 rank 必须拿到不同的数据分片
    dataset = MyDataset()
    sampler = torch.utils.data.DistributedSampler(
        dataset, num_replicas=dist.get_world_size(), rank=rank, shuffle=True)

    loader = torch.utils.data.DataLoader(
        dataset, batch_size=32, sampler=sampler,
        num_workers=8, pin_memory=True, persistent_workers=True)

    for epoch in range(epochs):
        sampler.set_epoch(epoch)             # 必须调!否则每个 epoch 打乱顺序一样
        for x, y in loader:
            x, y = x.to(local_rank, non_blocking=True), y.to(local_rank, non_blocking=True)
            loss = model(x).loss
            loss.backward()
            opt.step(); opt.zero_grad(set_to_none=True)

    dist.destroy_process_group()
```

启动:

```bash
# 单机 8 卡
torchrun --nproc_per_node=8 train_ddp.py

# 多机:节点0
torchrun --nnodes=2 --nproc_per_node=8 --node_rank=0 \
         --master_addr=10.0.0.1 --master_port=29500 train_ddp.py
```

::: warn
**DDP 的三个必踩坑:**

1. **`sampler.set_epoch(epoch)` 不调** → 每个 epoch 的顺序完全相同。`DistributedSampler` 的 shuffle 种子由 `epoch` 和 `rank` 共同决定,epoch 不变种子就不变。结果是:8 张卡内部打乱是随机的,但**每轮的打乱方式一模一样**。不报错,不卡死,只是模型看到的数据顺序高度重复,几轮之后泛化明显变差。这个 bug 能藏一个月。

2. **所有 rank 都写同一个 checkpoint** → 8 个进程同时 `torch.save` 到 `best.pt`,文件被并发截断,存下来是个坏包,而且往往要等到某天真的需要回滚时才发现。写法:

   ```python
   if dist.get_rank() == 0:
       torch.save(state, "ckpt.pt")      # 只在主进程写
       dist.barrier()                     # 其他 rank 等它写完
   ```

3. **`BatchNorm` 在多卡下统计量不对** → DDP 只同步梯度,不同步 BN 的 running stats。每张卡的 BN 只看自己那份数据,如果每卡 batch 只有 8,算出来的是"8 个样本的均值方差",而推理时要用全体数据的统计量,两者差很远。两个解法:

   ```python
   # 解法 A:同步 BN(有通信开销)
   model = torch.nn.SyncBatchNorm.convert_sync_batchnorm(model)

   # 解法 B:换成 LayerNorm(不依赖 batch 维度)
   # 这也是为什么 Transformer 全都用 LayerNorm —— 与 batch 组成无关
   ```
:::

### DDP 的通信到底发生在哪

理解这个,才知道优化空间在哪。PyTorch 的 DDP 并不是"反向传播结束后才开始通信",而是**边算梯度边通信**:

```text
反向传播是从后往前的:
  loss → 最后一层梯度算完 → 立刻发起这一层的 all-reduce(异步)
        → 同时继续算前一层的梯度
        → 前一层梯度算完 → 发它的 all-reduce
        ...

  结果:通信和计算完全重叠,总时间 ≈ max(计算, 通信)
```

这依赖一个前提:**梯度 bucket**。DDP 把所有参数按约 25MB 一个桶分组,一个桶里所有梯度都算完了才发一次 all-reduce,而不是每个参数发一次(那样延迟会爆炸)。

```python
# 桶大小可调,默认 25MB
model = DDP(model, bucket_cap_mb=100)   # 大桶少通信次数,但重叠度变差

# 检查哪些参数没参与计算(会导致 bucket 凑不齐、通信被迫等待)
model = DDP(model, find_unused_parameters=True)   # 但会拖慢 20%~30%
```

`find_unused_parameters=True` 是个典型的"为了跑通牺牲性能"。如果模型里有条件分支(比如某些层在某些输入下不参与计算),它能让 DDP 正常工作,代价是每个 backward 都要多走一遍图找未用参数。**能改模型结构就别用它。**

### 为什么 8 张卡不是 8 倍

理论加速比 = N ÷ (1 + 通信开销占比)。常见的实际数字:

| 模型 | 8 卡 DDP 实测加速 | 原因 |
|---|---|---|
| ResNet-50 小 batch | 4.5× | 计算太少,通信占比高 |
| ResNet-50 batch=256/卡 | 7.6× | 计算够了 |
| BERT-base | 6.8× | 中等 |
| 7B LLM | 7.4× | 计算密集,通信占比低 |

**规律:模型越大、每卡 batch 越大,加速比越接近线性。** 小模型多卡是最亏的配置。

还有个隐形成本:**有效 batch size = 每卡 batch × 卡数**,学习率要跟着调。

```text
经验规则(线性缩放):
  卡数 ×4  →  lr ×4(或 ×2 再配 warmup)
  
更稳的做法:平方根缩放
  卡数 ×4  →  lr ×2
```

学习率需要 warmup 的步数也要按比例增加,否则前几百步会震荡。

::: warn
**大 batch 不是免费的。** batch 放大 4 倍,理论上梯度噪声降低 2 倍,可以走更大的步子;但实际上超过某个临界点(通常 8K~32K tokens)之后,再放大 batch 收益急剧递减,而且会掉点。

这就是 **critical batch size** 现象。LAMB 优化器那篇论文给的判断方法很实用:固定 lr 扫一遍不同 batch size,看"达到同样 loss 需要的总步数";当 batch 再翻倍而步数减少不足一半时,就到临界点了。工业界常说的"batch size 不要超过 4M tokens",就是经验上临界点的保守取值。
:::

## 16.3 DDP 撑不住:ZeRO 的三次革命

DDP 的问题很直接:**每张卡都存一份完整的梯度 + 优化器状态。**

```text
7B 模型,bf16 混合精度训练,单卡显存:
  参数(bf16)        14 GB
  梯度(fp32)        28 GB      ← DDP 要求每卡都有完整的一份
  优化器状态(Adam)   56 GB     ← m 28G + v 28G,加 fp32 master 28G
  ──────────────────────
  静态部分          98 GB      ← 一张 80G 卡直接装不下
```

**ZeRO(Zero Redundancy Optimizer)的洞察:E2E 显存需求里,这三块大部分是可以切分的。**

```text
ZeRO-1:  只切优化器状态   → 98GB / N
ZeRO-2:  再切梯度         → (14 + 28/N + 56/N) GB
ZeRO-3:  再切参数         → (14 + 28 + 56) / N GB

8 卡 N=8 时:
  ZeRO-1:  14 + 28 + 7    = 49 GB
  ZeRO-2:  14 + 3.5 + 7   = 24.5 GB
  ZeRO-3:  (14+28+56)/8   = 12.25 GB  ← 但每层用时才通信拉取
```

ZeRO-3 的代价:**每次前向都要从别的卡把参数取过来**,通信量剧增。

```python
# PyTorch 原生的 FSDP = ZeRO-3 的等价物
from torch.distributed.fsdp import FullyShardedDataParallel as FSDP, ShardingStrategy

model = FSDP(
    model,
    sharding_strategy=ShardingStrategy.FULL_SHARD,     # ZeRO-3
    # ShardingStrategy.SHARD_GRAD_OP                   # ZeRO-2
    # ShardingStrategy.NO_SHARD                        # DDP
    mixed_precision=MixedPrecision(
        param_dtype=torch.bfloat16,
        reduce_dtype=torch.bfloat16,
        buffer_dtype=torch.bfloat16,
    ),
    auto_wrap_policy=size_based_auto_wrap_policy,      # 关键!
    device_id=torch.cuda.current_device(),
)
```

`auto_wrap_policy` 是 FSDP 最重要的参数,它决定"以什么粒度切分"。**粒度太粗 → 通信和计算无法重叠,性能差;太细 → 通信次数爆炸。**

```python
from torch.distributed.fsdp.wrap import size_based_auto_wrap_policy
import functools

# 按参数量切:每个 wrap 单元约 1e6 参数
policy = functools.partial(size_based_auto_wrap_policy, min_num_params=1_000_000)

# 或者按 Transformer 层切(更常用)
from torch.distributed.fsdp.wrap import transformer_auto_wrap_policy
from mymodel import TransformerBlock

policy = functools.partial(
    transformer_auto_wrap_policy,
    transformer_layer_cls={TransformerBlock},
)
```

::: tip
**一句话记住**:ZeRO-1 省优化器,ZeRO-2 再省梯度,ZeRO-3 连参数也省。**每多省一层,通信就多一层。** 8 卡以内、模型能装下,用 DDP 就好——它最快。
:::

## 16.4 DeepSpeed:配置驱动的训练

DeepSpeed 把 ZeRO 做成了 JSON 配置,不用改模型代码。这在工业界用得极广。

```json
{
  "train_batch_size": 256,
  "gradient_accumulation_steps": 4,
  "fp16": { "enabled": false },
  "bf16": { "enabled": true },
  "zero_optimization": {
    "stage": 2,
    "offload_optimizer": { "device": "cpu", "pin_memory": true },
    "overlap_comm": true,
    "contiguous_gradients": true,
    "reduce_bucket_size": 5e8
  },
  "gradient_clipping": 1.0,
  "steps_per_print": 50
}
```

```python
import deepspeed

ds_config = json.load(open("ds_config.json"))
model_engine, opt, loader, sched = deepspeed.initialize(
    model=model, model_parameters=model.parameters(),
    training_data=dataset, config=ds_config)

for step, batch in enumerate(loader):
    loss = model_engine(batch)
    model_engine.backward(loss)
    model_engine.step()
```

**`offload_optimizer` 是 ZeRO-Infinity 的核心**:把优化器状态放到 CPU 内存,甚至 NVMe。这样一张 24G 消费卡也能"训"7B——代价是速度。

| 配置 | 7B 全参所需显存 | 相对速度 |
|---|---|---|
| DDP 单卡 | 98 GB | 只能多卡 |
| ZeRO-2, 8×A100 | 24.5 GB/卡 | 1.0× |
| ZeRO-3, 8×A100 | 12.3 GB/卡 | 0.85× |
| ZeRO-3 + CPU offload, 1×A100 | ~30 GB | 0.15× |
| ZeRO-3 + NVMe offload, 1×24G | ~14 GB | 0.03× |

**代价非常真实:offload 到 CPU 慢 6 倍,到 NVMe 慢 30 倍。** 如果只是想跑通,可以;如果要正经训,还是得买卡或租卡。

::: warn
**`offload` 到 CPU 时,PCIe 带宽成了唯一瓶颈。** 8 卡机器如果 PCIe 只有 x8 通道,offload 会慢到无法使用。先跑 `nvidia-smi topo -m` 看拓扑,确认 GPU 和 CPU 之间不是 `SYS`(跨 NUMA 节点)。

```text
$ nvidia-smi topo -m

        GPU0  GPU1  GPU2  GPU3  CPU Affinity
GPU0     X    NV12  NV12  NV12  0-31
GPU1    NV12   X    NV12  NV12  0-31
GPU2    NV12  NV12   X    NV12  32-63
GPU3    NV12  NV12  NV12   X    32-63

图例:
  NV12  = 同一 NVSwitch 下,全互联(好)
  PIX   = 同一 PCIe 交换机
  PHB   = 同一 PCIe 主桥
  SYS   = 跨 NUMA 节点(坏,带宽减半)
```
:::

### 一个真实的配置失误

有人在 8×A100 上训 7B,用 ZeRO-2,发现只有 1.5× 加速。排查过程值得记:

```text
① nvidia-smi 看 8 张卡都 100%  →  看起来在干活
② nvidia-smi dmon 看 sm 只有 30%  →  矛盾!说明在等
③ py-spy 抓栈,所有 rank 都在 all_reduce  →  通信是瓶颈
④ 算出通信量:7B × 2B(bf16) × 2(梯度) = 28GB/步
   NVLink 单卡带宽 300GB/s,8 卡环状 all-reduce 有效带宽 ≈ 300/2 = 150GB/s
   28GB / 150GB/s = 187ms
⑤ 实测算力时间:7B × 每卡 batch 4 × 2048 tokens 
   ≈ 2 × 7e9 × 8192 = 115 TFLOP / 卡
   / 312 TFLOPS × 40% 利用率 = 920ms
```

理论上是 920/(920+187) = 83% 效率。实测只有 1.5×/8 = 19%。**差得离谱。**

最终发现是 `bucket_cap_mb` 用了默认值 25MB,而 ZeRO-2 切分后每个 rank 参数量小、单次通信量小,**通信次数暴涨到每步上千次**,每次都有几十微秒的固定延迟,累计把时间吃掉。

```python
# 改成 200MB 一个桶后,通信次数下降 8 倍
model = DDP(model, bucket_cap_mb=200)
# 或者 DeepSpeed 里
# "reduce_bucket_size": 5e8
```

**教训:通信的瓶颈往往不是带宽,是次数。** 小包多发的场景下,固定开销(约 20~50µs/次)会主导总时间。

## 16.5 张量并行:单层装不下时

当模型大到**一层就装不下**(通常 70B 以上),数据并行和 ZeRO 都无能为力,必须把一层本身切开。

```text
列并行(Column Parallel):
  W = [W1 | W2]  切成两个 [K, N/2]
  卡0: Y1 = X @ W1    卡1: Y2 = X @ W2
  → 输入 X 两卡都有(其实要复制),输出各拿一半,无需通信

行并行(Row Parallel):
  W = [W1; W2]  切成两个 [K/2, N]
  卡0: Z1 = X1 @ W1   卡1: Z2 = X2 @ W2
  → 输出要 all-reduce 相加
```

**Megatron 的经典做法是"列并行 + 行并行"配对使用**:第一层列并行不通信,第二层行并行只在末尾做一次 all-reduce。整个 FFN 只在进出口各通信一次。

```python
# 手写一个张量并行线性层(概念版)
import torch.distributed as dist

class ColumnParallelLinear(torch.nn.Module):
    def __init__(self, in_f, out_f, world_size, rank):
        super().__init__()
        assert out_f % world_size == 0
        self.out_per = out_f // world_size
        self.w = torch.nn.Parameter(
            torch.empty(in_f, self.out_per))
        self.rank = rank

    def forward(self, x):
        # 每张卡只算自己那部分输出列
        return x @ self.w


class RowParallelLinear(torch.nn.Module):
    def __init__(self, in_f, out_f, world_size, rank):
        super().__init__()
        assert in_f % world_size == 0
        self.in_per = in_f // world_size
        self.w = torch.nn.Parameter(torch.empty(self.in_per, out_f))

    def forward(self, x):
        partial = x @ self.w
        dist.all_reduce(partial, op=dist.ReduceOp.SUM)   # 通信!
        return partial
```

::: warn
**张量并行必须用 NVLink。** 每层前后向都有 2 次 all-reduce,如果跨 PCIe(甚至跨机器),通信会把计算完全淹没。经验值:**TP 组大小 ≤ 单机 GPU 数(通常是 8)**,且要求 NVLink 全互联。

拿数字感受一下为什么:一个 (4096, 4096) 的线性层,bf16,单个 token 的计算量是 33 MFLOP,权重是 33 MB。走 PCIe 4.0 x16(约 25 GB/s),传一次 33MB 要 1.3ms;而算这点量只要 0.1ms。**通信比计算慢 13 倍。** 走 NVLink(300 GB/s)则是 0.11ms,勉强打平。这就是"TP 离不开 NVLink"的全部理由。
:::

### TP 在真实代码里长什么样

手写 TP 层主要是为了理解,实际项目会用现成的:

```python
# 方式一:直接用 vLLM / Megatron 的实现
from vllm.model_executor.layers.linear import (
    ColumnParallelLinear, RowParallelLinear, MergedColumnParallelLinear)

# 方式二:transformers 里的 TP 计划(PyTorch 原生)
from torch.distributed.tensor.parallel import (
    parallelize_module, ColwiseParallel, RowwiseParallel)

tp_plan = {
    "layers.*.attn.q_proj": ColwiseParallel(),
    "layers.*.attn.k_proj": ColwiseParallel(),
    "layers.*.attn.v_proj": ColwiseParallel(),
    "layers.*.attn.o_proj": RowwiseParallel(),
    "layers.*.mlp.gate_proj": ColwiseParallel(),
    "layers.*.mlp.up_proj": ColwiseParallel(),
    "layers.*.mlp.down_proj": RowwiseParallel(),
}
parallelize_module(model, tp_mesh, tp_plan)
```

注意这个分工:**Q/K/V 是列并行(输出切分),O 是行并行(输入切分)**。这样 QKV 的切分天然对应"每个头分到一张卡",而 O 层的行并行正好把各头的结果加起来,只需要一次 all-reduce。

**同一个 attention 块里,通信只发生在 O 层出口这一次。** 这是列/行配对设计的精妙之处——如果 QKV 也用行并行,那就要在每个 QKV 后都通信,开销翻三倍。

## 16.6 流水线并行:用"深度"换显存

把第 0-11 层放卡 0,第 12-23 层放卡 1,依次类推。卡 0 算完把激活值传给卡 1。

```text
朴素流水线(有大量气泡):
  卡0: [F0][F1][F2][F3]............................
  卡1: ........[F0][F1][F2][F3]....................
  卡2: ................[F0][F1][F2][F3]............
  卡3: ........................[F0][F1][F2][F3]....
       ↑ 后面三张卡在前 3 个时段完全空闲(气泡)

1F1B 调度(交错填充,气泡大幅缩小):
  卡0: [F0][F1][F2][F3][B0][B1][B2][B3][F4]...
  卡1: ....[F0][F1][F2][F3][B0][B1][B2][B3]...
       ↑ 前向和反向交错,气泡比例从 (P-1)/P 降到 (P-1)/(P+micro_batch)
```

气泡比例公式很关键:

```text
气泡时间占比 ≈ (流水线级数 - 1) / (微批次数 + 流水线级数 - 1)

8 级流水线,micro_batch = 32:
  气泡 = 7 / (32 + 7) = 18%

8 级流水线,micro_batch = 64:
  气泡 = 7 / (64 + 7) = 10%
```

**所以要尽量增大 micro_batch 数。** 但 micro_batch 多了显存又不够,这是个必须调的平衡。

```python
# 用 PyTorch 原生的 PP 接口,8 级流水线、每个 stage 2 层
from torch.distributed.pipelining import pipeline, SplitPoint

stage = pipeline(
    module=model,
    mb_args=(example_input,),
    split_spec={
        f"layers.{i}": SplitPoint.BEGINNING
        for i in (2, 4, 6, 8, 10, 12, 14)
    },
)

# 关键调度参数
schedule = ScheduleGPipe(stage, n_microbatches=8)   # micro_batch 越多气泡越小
losses = []
if stage.is_last:
    output = schedule.step(*mb_args)
```

::: warn
**流水线并行的三个坑:**

1. **micro_batch 太小 → 气泡吃掉一半性能。** 4 级流水线只给 4 个 micro_batch,效率只剩 4/(4+3)=57%。宁可缩小 micro_batch 的单个体积,也要保证数量 ≥ 8。

2. **`LayerNorm`/`Dropout` 的随机性在不同 stage 不一致。** 每个 stage 独立初始化随机种子,如果 Dropout 在切分边界前后行为不同,reproducibility 会莫名其妙地失效。

3. **PP 和 ZeRO-3 一起用会重复通信。** PP 的 stage 之间本来就传激活值,ZeRO-3 又在组内 all-gather 参数,两条通信流打架。常见做法是 **PP 组内用 ZeRO-1,PP 组间用 DP**。
:::

### 3D 并行的一个真实配比

8×A100 训 7B,如果非要全用上所有手段,典型配置是:

```text
TP = 2  ×  PP = 4  ×  DP = 1     (2×4×1 = 8 卡)
   或
TP = 1  ×  PP = 1  ×  DP = 8     ← 这个就是纯 DDP,更快

结论:7B 在 8×A100 上,纯 DDP + ZeRO-1 是最快的。
     3D 并行是给 70B+ 准备的,不是"越复杂越专业"。
```

Megatron 训 GPT-3 175B 用 1024 张 A100,配比是 TP=8, PP=8, DP=16。**TP 卡在 8(单机 NVLink 上限),PP 和 DP 分剩下的。** 这个规律很稳。

## 16.7 NCCL 卡死:分布式最烦人的故障

多卡训练最典型的事故:**程序挂住不报错,`nvidia-smi` 显示 GPU 占用 100%,但 loss 不动。**

根因几乎总是:**不同 rank 执行了不同的集合通信序列。** NCCL 是"集体"操作,所有 rank 必须按相同顺序调用相同的 all-reduce;一旦错位,就永远等下去。

```text
rank 0: all_reduce(A) → all_reduce(B)
rank 1: all_reduce(B) → all_reduce(A)
   ↓
双方都在等对方发自己期待的数据 → 死锁
```

最常见的触发方式:

```python
# ✗ 错误:loss 在一部分卡上是 None,条件分支导致通信次数不同
if loss is not None:
    loss.backward()

# ✗ 错误:只在 rank 0 上算的指标也用了 all_reduce
if rank == 0:
    dist.all_reduce(metric)

# ✗ 错误:动态层数(如 MoE 的专家选择),各卡走的分支不同
for i in range(num_active_experts):    # num 各卡不同!
    dist.all_reduce(...)
```

排查工具箱:

```bash
# ① 抓现场:看每个 rank 卡在哪个函数
py-spy dump --pid <pid>          # 每个 rank 都抓一次,对比栈

# ② 打开 NCCL 调试日志,看谁在等谁
export NCCL_DEBUG=INFO
export NCCL_DEBUG_SUBSYS=ALL
export NCCL_DEBUG_FILE=/tmp/nccl_%h_%p.log

# ③ 加超时,让它报错而不是永远挂着
export NCCL_ASYNC_ERROR_HANDLING=1
export TORCH_NCCL_BLOCKING_WAIT=1
```

::: tip
**一句话记住**:NCCL 死锁 = 各卡走了不同的通信路径。**排查只需要对比各 rank 的调用栈,不用看显存不用看网络。**
:::

### 其他高频 NCCL 问题

| 报错 | 原因 | 解法 |
|---|---|---|
| `unhandled cuda error` | 某个 rank 先挂了,其他在等它 | 看哪个 rank 最先报错,那才是真凶 |
| `NCCL timeout` | 通信卡住,常因网络或错位 | `NCCL_IB_DISABLE=1` 试试走 TCP 排除 IB 问题 |
| `socketStartConnect` 失败 | 防火墙/端口不通 | 所有节点互相 `telnet <ip> 29500` 验证 |
| 单机正常多机卡死 | 机器间时钟/网卡不一致 | 检查 `NCCL_SOCKET_IFNAME` 指定了正确网卡 |

## 16.8 选型决策表

```text
模型能单卡装下?
├── 是 → 训练太慢? → DDP(最简单,线性加速最好)
│         └── 不慢 → 别折腾,单卡
└── 否 → 几张大卡?
      ├── 2~8 张,同机 → FSDP / ZeRO-3(够用,2 小时内能跑通)
      ├── 8~64 张,多机 → FSDP + PP,或 DeepSpeed ZeRO-3
      └── 64 张以上 / 70B+ → Megatron-LM(TP+PP+DP 3D 并行)

序列长度 > 16K?
└── 是 → 加序列并行(SP/CP),或直接用 FlashAttention + 分块
```

## 16.9 本章小结

```text
1. 四种并行分工明确:DP 提吞吐,TP 拆单层,PP 拆深度,SP 拆序列。
   先判断自己缺显存还是缺速度,再选。

2. DDP 是默认选项,前提是模型能装下。加速比对小模型不友好,
   8 卡小模型跑出 4.5× 是正常的。

3. ZeRO-1/2/3 逐层切优化器/梯度/参数,每切一层多一层通信。
   8 卡以内能用 DDP 就别上 FSDP。

4. offload 到 CPU 慢 6 倍,到 NVMe 慢 30 倍。能跑通 ≠ 能训。

5. TP 必须 NVLink,组大小不超过单机卡数。

6. PP 的气泡率 = (级数-1)/(微批次数+级数-1),
   想减少气泡就加 micro_batch。

7. NCCL 卡死几乎总是"各卡通信序列错位"。
   py-spy 对比栈 + NCCL_DEBUG=INFO,十分钟能定位。
```

::: note
**这一章讲的是"分布式训练的机制"。如果你要回答的是"该用哪个框架、该买什么卡"这种选型问题,直接跳到第 37 章(框架对比)和第 38 章(硬件配置)。**

那两章不重复这里的原理,只给决策表和价格。**先读完本章再来选型,你会看得懂表里的每一个参数为什么那样标。**
:::

下一章往上游走:模型饿不饿,取决于数据。TB 级的语料怎么处理、怎么去重、怎么打包成 batch——这些"脏活"往往比调模型更影响最终效果。
