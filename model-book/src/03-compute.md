# 第 3 章　算力:显存、精度与"为什么我的模型跑不动"

<!-- part: 第一部分 · 地基 -->

模型开发有个很现实的门槛:代码没错,但跑不起来。报错信息是 `CUDA out of memory`,或者训练慢得像在等水烧开。

这一章讲三件事:显存到底被什么吃掉了、fp16/bf16 这些精度是什么意思、以及一张卡跑不下时怎么办。这些是"能不能干活"的问题,比任何算法都优先。

## 3.1 先搞清楚你手上有什么

```bash
# 显卡型号与显存
$ nvidia-smi

# 更详细:算力等级、驱动、CUDA 版本
$ nvidia-smi --query-gpu=name,memory.total,driver_version,compute_cap \
             --format=csv

# PyTorch 看到的设备
$ python -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.device_count())"
```

`nvidia-smi` 输出里最该看的是三列:

```text
+-----------------------------------------------------------------------------+
| NVIDIA-SMI 550.54       Driver Version: 550.54       CUDA Version: 12.4     |
|-------------------------------+----------------------+----------------------+
| GPU  Name        Persistence-M| Bus-Id        Disp.A | Volatile Uncorr. ECC |
| Fan  Temp  Perf  Pwr:Usage/Cap|         Memory-Usage | GPU-Util  Compute M. |
|===============================+======================+======================|
|   0  NVIDIA A100-SXM4...  On  | 00000000:07:00.0 Off |                    0 |
| N/A   38C    P0    62W / 400W |  38910MiB / 81920MiB |      0%      Default |
+-------------------------------+----------------------+----------------------+
```

- **Memory-Usage**:显存占用。OOM 就看这里。
- **GPU-Util**:计算单元利用率。**这个数字低不代表卡闲着**——如果它在 20%～40% 徘徊而显存打满,通常说明瓶颈在数据加载,不是算力。
- **Pwr:Usage/Cap**:功耗。跑满算力时应该接近上限,远低于上限说明没吃满。

::: warn
**`GPU-Util` 是最容易被误读的指标。** 它表示"在一个采样周期内,有没有 kernel 在跑",而不是"算力用了百分之多少"。小模型 + 小 batch 时,大量时间花在 kernel 启动和数据搬运上,`GPU-Util` 会显示 30%,但实际已经到瓶颈了。要看真实利用率,用 `nvidia-smi dmon` 或 `nsys profile`。
:::

## 3.2 显存被谁吃了:四项开支

训练时的显存占用可以拆成四块,理解这个拆分,你才知道该从哪里省:

```text
总显存 ≈ 模型参数 + 梯度 + 优化器状态 + 激活值
         (weights)  (grads)   (optimizer)  (activations)
```

以 7B 参数模型、混合精度训练为例,算一笔账:

| 项目 | 计算 | 大小 |
|---|---|---|
| 模型权重(fp16) | 7B × 2 字节 | 14 GB |
| 梯度(fp16) | 7B × 2 字节 | 14 GB |
| 优化器状态(Adam,fp32 主权重 + m + v) | 7B × 12 字节 | 84 GB |
| 激活值 | 取决于 batch 和序列长度 | 10～100 GB |
| **合计** | | **> 120 GB** |

**这就是为什么 7B 模型全参训练要 8 张 A100(80G)。** 很多人以为"14GB 权重,一张 24G 卡应该够",忽略了梯度和优化器状态才是大头。

推理时简单得多,只需要权重 + 激活:

| 场景 | 7B 模型显存 |
|---|---|
| fp16 推理 | ~14 GB + KV Cache |
| int8 量化 | ~7 GB |
| int4 量化 | ~4 GB |

**KV Cache 是长文本推理的隐形杀手**,第 23 章会详细算。粗略估计:7B 模型、batch=1、4096 token,约 2 GB;batch=32 就变成 64 GB。

## 3.3 精度:fp32 / fp16 / bf16 / fp8 到底差在哪

浮点数的格式是"符号位 + 指数位 + 尾数位"。位数分配决定了它能表示多大的范围和多少有效数字:

| 格式 | 总位宽 | 指数位 | 尾数位 | 动态范围 | 精度 |
|---|---|---|---|---|---|
| **fp32** | 32 | 8 | 23 | ±3.4e38 | ~7 位十进制 |
| **fp16** | 16 | 5 | 10 | ±65504 | ~3 位十进制 |
| **bf16** | 16 | 8 | 7 | ±3.4e38 | ~2 位十进制 |
| **fp8 (E4M3)** | 8 | 4 | 3 | ±448 | 很低 |

关键区别在**动态范围**:

- `fp16` 的最大值是 65504。梯度一旦超过这个数就变成 `inf`,变成 `inf` 之后就永远是 `inf`——这就是"梯度爆炸后 loss 变 NaN"的物理原因。
- `bf16` 和 `fp32` 有相同的指数位,范围一样大,所以**几乎不会溢出**。代价是尾数只有 7 位,精度低,但对深度学习足够了(因为梯度本身噪声就大)。

**结论:训练优先用 bf16,没有 bf16 支持(比如 V100、部分消费卡)才用 fp16 + loss scaling。**

```python
# 混合精度训练的标准写法
from torch.amp import autocast, GradScaler

scaler = GradScaler("cuda")     # 只有 fp16 需要;bf16 不需要

for xb, yb in dl:
    opt.zero_grad(set_to_none=True)
    with autocast("cuda", dtype=torch.bfloat16):
        loss = criterion(model(xb), yb)
    scaler.scale(loss).backward()      # fp16:放大 loss 防下溢
    scaler.step(opt)
    scaler.update()
```

`GradScaler` 的作用:fp16 能表示的最小正数约 6e-8,小梯度会变成 0(下溢)。它先把 loss 乘一个很大的数(比如 65536),梯度同比例放大,更新前再除回来。

::: note
**bf16 不需要 GradScaler**,因为它的动态范围和 fp32 一样,不存在下溢问题。这是 bf16 比 fp16 省心的核心原因——少了一个需要调的超参数,也少了"scaler 反复跳变导致训练不稳"的故障。
:::

## 3.4 OOM 的六个解法,按代价排序

遇到 `CUDA out of memory`,不要第一反应就是换卡。按这个顺序试:

**① 减小 batch size(最快,但会影响效果)**

```python
batch_size = 32   # 改成 16
```

配合**梯度累积**保持等效 batch:

```python
accum = 4
for i, (xb, yb) in enumerate(dl):
    with autocast("cuda", dtype=torch.bfloat16):
        loss = criterion(model(xb), yb) / accum
    loss.backward()
    if (i + 1) % accum == 0:
        opt.step(); opt.zero_grad(set_to_none=True)
```

等效 batch = `batch_size × accum`。注意 loss 要除以 `accum`,否则梯度会放大 N 倍。

**② 梯度检查点(Gradient Checkpointing):用时间换空间**

正常情况下,前向的所有中间激活都要存下来给反向用。检查点机制只存少数几个,其余在反向时重算:

```python
model.gradient_checkpointing_enable()
```

显存能降 50%～70%,训练速度慢 20%～30%。**这是训练大模型最划算的一笔交易。**

**③ 优化器换掉:Adam → SGD 或 8-bit Adam**

Adam 要为每个参数存两个 fp32 状态(m 和 v),占 8 字节/参数。换成 SGD 只需 0,换 8-bit Adam 只需 2:

```python
import bitsandbytes as bnb
opt = bnb.optim.AdamW8bit(model.parameters(), lr=1e-4)
```

**④ 冻结部分层**

```python
for p in model.base_model.parameters():
    p.requires_grad = False
```

不计算梯度的参数,不占梯度显存,也不需要优化器状态。微调时冻结底层是常规操作。

**⑤ 用 LoRA 代替全参微调**

这是质变级的方案。7B 模型全参微调要 120GB,LoRA(r=16)只要 20GB 左右,因为只训练不到 1% 的参数。第 21 章详述。

**⑥ 分布式:ZeRO / FSDP**

一张卡放不下,就切到多张卡。ZeRO 分三级:

| 级别 | 切什么 | 7B 模型所需显存(近似) |
|---|---|---|
| ZeRO-1 | 优化器状态 | ~35 GB/卡 × 8 |
| ZeRO-2 | + 梯度 | ~20 GB/卡 × 8 |
| ZeRO-3 | + 参数 | ~12 GB/卡 × 8 |

代价是通信量增加。单机 8 卡用 NVLink 影响不大,跨机就要看网络带宽了。

::: tip
**一句话记住**:OOM 时先问"显存被哪一项吃了"。如果是激活值 → 减 batch / 开检查点;如果是优化器状态 → 换 8-bit 或上 ZeRO;如果是权重本身 → 量化或 LoRA。**盲目减 batch 是最笨的做法,因为它牺牲了训练效果却没解决根因。**
:::

## 3.5 训练慢?先分清是"算得慢"还是"喂得慢"

一个 epoch 花 10 分钟,可能有两种完全不同的原因,解法相反:

```text
情况 A:GPU 算得慢         情况 B:GPU 在等数据
  GPU-Util ~95%              GPU-Util ~30%
  显存占用稳定                显存占用稳定
  → 换更快精度/更小模型       → 加 num_workers / 预取 / 缓存
```

判断方法很简单,跑一段看 `nvidia-smi dmon`:

```bash
$ nvidia-smi dmon -s u -d 1
# 看 sm 列(GPU 利用率)是否持续在 90% 以上
```

**情况 B 的四个解法**(按效果排序):

1. **把数据预处理提前做掉**。图像解码、分词是最耗 CPU 的步骤,离线做一次存成 `.npy`/`.arrow`,训练时直接读。
2. **加 `num_workers`**,但不要超过 CPU 核数,否则进程切换开销反而更大。
3. **`persistent_workers=True`**,避免每个 epoch 重启 worker 进程。
4. **`prefetch_factor=2`**,让 worker 提前准备下一批。

```python
dl = DataLoader(ds, batch_size=64, shuffle=True,
                num_workers=8, pin_memory=True,
                persistent_workers=True, prefetch_factor=2)
```

## 3.6 单卡之外:三种并行的区别

模型大到一定程度,就必须并行。三种方式的切分维度不同:

```text
数据并行 (DP/DDP):  每个卡一份完整模型,分不同的数据
  卡0: 模型副本 + batch[0:32]
  卡1: 模型副本 + batch[32:64]
  → 每步同步梯度。适合"模型放得下,数据量大"

张量并行 (TP):      把一层内部的矩阵切开,分到多卡
  一个 Linear(4096→4096) 切成 4 份,每卡算 1024 列
  → 通信极频繁,必须 NVLink。适合"单层就很大"

流水线并行 (PP):    按层切,卡0 跑 1-12 层,卡1 跑 13-24 层
  → 需要 microbatch 填满"气泡"。适合"层数多"
```

实际训练大模型是三者组合(通常叫 3D 并行):8 卡内 TP,跨机 PP,再叠 DP。

对绝大多数人来说,**只需要掌握 DDP**,因为:

```python
# 单卡改多卡,只改这一行启动方式
$ torchrun --nproc_per_node=8 train.py
```

代码里把 `model = DDP(model, device_ids=[local_rank])` 包一层即可。TP 和 PP 通常由框架(DeepSpeed、Megatron)处理,手写容易出错。

## 3.7 成本:训练一次到底多少钱

算力是要花钱的,做方案时必须能报出这个数。公式很简单:

```text
总费用 = GPU 小时数 × 单价
GPU 小时数 = (训练 token 数 × 每 token 计算量) / (GPU 峰值算力 × 利用率)
```

粗略经验值(A100 80G,租金约 ¥8/小时):

| 任务 | 规模 | 大致耗时 | 大致费用 |
|---|---|---|---|
| 微调 BERT-base 做分类 | 10 万条文本 | 0.5 小时 | ¥4 |
| LoRA 微调 7B | 5 万条指令 | 2～4 小时 | ¥20～35 |
| 全参微调 7B | 5 万条指令 | 20～40 小时(8 卡) | ¥1300～2600 |
| 从零预训练 1B | 100B token | 约 3000 GPU 小时 | ¥2.4 万 |
| 从零预训练 7B | 2T token | 约 10 万 GPU 小时 | ¥80 万 |

**这张表最重要的一列是"费用"**——它告诉你为什么工业界几乎不做从零预训练,而是微调开源模型。除了少数大厂,从零训练在经济上完全不成立。

::: do
**做一次显存测算练习**,不要真跑,只算。

场景:用 LoRA 微调一个 7B 模型,`r=16`,`lora_alpha=32`,target_modules 覆盖 q/k/v/o 四个投影层。数据是 1 万条,每条 512 token,batch=4,bf16。

要求:
1. 算出 LoRA 参数量(提示:每层增量 = `r × (d_in + d_out)`,7B 模型约 32 层,隐藏维 4096);
2. 估算权重、梯度、优化器状态、激活值各占多少;
3. 判断一张 24GB 的 4090 够不够,不够的话给出两个调整方案。

算完对照第 21 章的答案,你会发现自己对"显存"的感觉从模糊变成了具体。
:::
