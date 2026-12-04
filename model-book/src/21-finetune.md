# 第 21 章　微调:让通用模型变成你的专家

<!-- part: 第五部分 · 大模型 -->

这是大多数人真正会做的事。全参微调、LoRA、QLoRA 三种方案的成本差 20 倍,选错了要么烧钱要么效果不够。

这一章讲清:什么时候该微调、三种方案怎么选、数据怎么准备、以及怎么判断"微调失败了"。

## 21.1 先问:真的需要微调吗

微调不是万能药,而且有代价:需要数据、需要算力、会引入"遗忘"、维护成本高。

**决策顺序应该是:**

```text
① 提示工程能解决吗?
   能 → 别微调。改 prompt 成本最低
        ↓ 不能
② RAG 能解决吗?
   能(缺的是知识)→ 用 RAG。知识更新更灵活
        ↓ 不能
③ 缺的是"能力/风格/格式"吗?
   是 → 微调
        ↓
④ 数据够吗(< 500 条)?
   不够 → 先用 few-shot,或合成数据
```

| 需求 | 最佳方案 | 理由 |
|---|---|---|
| 模型不知道最新政策 | **RAG** | 知识会变,微调跟不上 |
| 输出格式总是错 | **微调** | 格式是能力,不是知识 |
| 语气不像我们的客服 | **微调** | 风格难以用 prompt 稳定控制 |
| 领域术语理解差 | **继续预训练 + 微调** | 需要改变底层表示 |
| 推理能力不够 | 换更大的模型 | 微调提升不了推理上限 |
| 单次调用太贵 | 蒸馏到小模型 | 用大模型生成数据训小模型 |

::: warn
**微调最容易被误用的场景:想让它"记住知识"。** 微调是把知识"压缩进参数",效果远不如 RAG——更新一次要重训,而且容易幻觉。**知识用 RAG,能力用微调。**
:::

## 21.2 三种微调方案

| | 全参微调 | LoRA | QLoRA |
|---|---|---|---|
| **训练参数** | 100% | 0.1%～1% | 0.1%～1% |
| **7B 显存** | ~120 GB | ~20 GB | **~8 GB** |
| **效果** | 最好 | 接近全参 | 略低于 LoRA |
| **训练速度** | 慢 | 快 | 中 |
| **可合并** | — | 可合并回原模型 | 可合并 |
| **多任务** | 一个模型一个任务 | **一个底座 + 多个适配器** | 同左 |
| **硬件** | 8×A100 | 1×A100/4090 | **1×3090/4090** |

**选择建议:**

- 有 8 卡 A100、数据量大、追求极致效果 → **全参**
- 单卡、快速迭代、多任务 → **LoRA**(默认首选)
- 只有 24GB 显存、想微调 7B 以上 → **QLoRA**

## 21.3 LoRA:为什么"低秩"就够了

LoRA 的核心假设:**微调时的权重变化是低秩的。**

也就是说,`ΔW`(微调前后权重之差)虽然是个大矩阵,但它的"有效信息量"很小,可以用两个小矩阵的乘积近似:

```text
原始:  W ∈ R^(d×k)          例如 4096 × 4096 = 1670 万参数
LoRA:  ΔW = B·A
       A ∈ R^(r×k)           r=16 时,16 × 4096 = 6.5 万
       B ∈ R^(d×r)           4096 × 16 = 6.5 万
       合计 13 万,是原来的 0.8%
```

```python
import torch, torch.nn as nn

class LoRALinear(nn.Module):
    def __init__(self, base: nn.Linear, r=16, alpha=32, dropout=0.05):
        super().__init__()
        self.base = base
        for p in self.base.parameters():
            p.requires_grad = False

        self.r = r
        self.scale = alpha / r          # 缩放因子
        self.A = nn.Parameter(torch.randn(r, base.in_features) * 0.01)
        self.B = nn.Parameter(torch.zeros(base.out_features, r))   # B 初始为 0
        self.drop = nn.Dropout(dropout)

    def forward(self, x):
        # 原始输出 + 低秩修正
        return self.base(x) + self.drop(x) @ self.A.T @ self.B.T * self.scale
```

**两个关键细节:**

**① B 初始化为 0。** 这样训练开始时 `ΔW = 0`,模型行为和原模型完全一致,不会一上来就破坏预训练权重。

**② `scale = alpha / r`。** 这个缩放让不同 `r` 下的有效学习率保持一致,方便换 `r` 时不用重调学习率。

**`r` 怎么选?**

| r | 参数量 | 适用 |
|---|---|---|
| 4～8 | 极少 | 任务简单、数据少 |
| **16～32** | 少 | **默认推荐** |
| 64～128 | 中 | 任务复杂、数据多 |
| 256+ | 多 | 接近全参,收益递减 |

**经验:先试 r=16,效果不够再翻倍。** 大多数任务 r=16～32 就能达到全参 95% 以上的效果。

**`target_modules` 选哪些层?**

```python
# 最小配置:只加在注意力的 q、v
target_modules = ["q_proj", "v_proj"]

# 推荐配置:注意力 + FFN 的全部线性层
target_modules = ["q_proj", "k_proj", "v_proj", "o_proj",
                  "gate_proj", "up_proj", "down_proj"]
```

**加在 FFN 上收益明显**,因为 FFN 存储了大部分知识。只加 q/v 省参数,但效果会差一些。

## 21.4 QLoRA:4-bit 量化 + LoRA

QLoRA 的思路:把底座模型量化成 4-bit 冻住,只训练 LoRA 部分。

```text
底座:4-bit NF4 量化(7B → 3.5 GB)
LoRA:bf16 训练(约 0.2 GB)
梯度:只算 LoRA 的
```

**三个关键技术:**

1. **NF4 量化**:一种为神经网络权重设计的最优 4-bit 格式,比普通 int4 精度高;
2. **双重量化**:对量化常数再量化一次,每参数省 0.37 bit;
3. **分页优化器**:显存不足时把优化器状态换到 CPU,避免 OOM。

```python
from transformers import AutoModelForCausalLM, BitsAndBytesConfig
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training

bnb = BitsAndBytesConfig(
    load_in_4bit=True,
    bnb_4bit_quant_type="nf4",
    bnb_4bit_compute_dtype=torch.bfloat16,
    bnb_4bit_use_double_quant=True,
)

model = AutoModelForCausalLM.from_pretrained(
    "Qwen/Qwen2.5-7B-Instruct",
    quantization_config=bnb,
    device_map="auto",
)
model = prepare_model_for_kbit_training(model)      # 必须调,处理 LayerNorm 精度

lora = LoraConfig(
    r=16, lora_alpha=32, lora_dropout=0.05,
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                    "gate_proj", "up_proj", "down_proj"],
    task_type="CAUSAL_LM",
)
model = get_peft_model(model, lora)
model.print_trainable_parameters()
# trainable: 40,370,176 || all: 7,655,000,000 || 0.53%
```

**QLoRA 的效果损失有多大?** 原论文的结论是:**在指令跟随任务上,QLoRA 微调的 65B 模型能达到 16-bit 全参微调 99% 以上的效果。** 这个损失在绝大多数业务场景可以接受。

## 21.5 数据:微调成败的 80%

微调的数据格式是"指令-回答"对。质量比数量重要得多。

**一条好样本的标准:**

```json
{
  "instruction": "根据告警信息判断故障类型",
  "input": "磁盘使用率 95%,持续 2 小时,iNode 使用率 12%",
  "output": "容量不足。判断依据:磁盘使用率高但 iNode 正常,说明是文件占用而非小文件过多。建议清理日志或扩容。"
}
```

**注意 output 的三个特征:**

1. **直接给结论**(容量不足),不是绕圈子;
2. **给判断依据**(为什么不是 iNode 问题);
3. **给行动建议**。

**数据准备的五个要点:**

**① 数量:500～5000 条通常够。** 少于 100 条效果不稳,多于 1 万条收益递减(除非任务很复杂)。

**② 多样性比数量重要。** 同一个意图要有多种问法:

```text
"磁盘满了怎么办"
"服务器磁盘空间不足怎么处理"
"df 显示 100% 了"
"/var 分区满了"
```

如果 500 条里有 400 条是同一个模板,模型只会背模板。

**③ 覆盖边界情况。** 包括:

- 该拒绝的请求(超出范围、有害);
- 信息不足时该怎么问;
- 有多种可能时的表达方式。

**④ 格式严格统一。** 训练和推理用同一个 chat template:

```python
def to_text(sample, tok):
    msgs = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": sample["instruction"] + "\n" + sample.get("input", "")},
        {"role": "assistant", "content": sample["output"]},
    ]
    return tok.apply_chat_template(msgs, tokenize=False)
```

**⑤ 只对 output 计算损失。** 这一点极其重要,但很多人做错:

```python
# 把 prompt 部分的 label 设为 -100(忽略)
labels = input_ids.clone()
labels[:, :prompt_len] = -100
```

如果不屏蔽,模型会花大量容量去学"如何生成问题",而不是"如何回答问题",效果明显变差。

## 21.6 训练配置:一份能用的模板

```python
from transformers import TrainingArguments, Trainer
from peft import LoraConfig

args = TrainingArguments(
    output_dir="out/lora-ckpt",
    num_train_epochs=3,
    per_device_train_batch_size=2,
    gradient_accumulation_steps=8,       # 等效 batch = 2×8×卡数
    learning_rate=2e-4,                  # LoRA 常用 1e-4 ~ 3e-4
    lr_scheduler_type="cosine",
    warmup_ratio=0.03,
    weight_decay=0.01,
    bf16=True,
    logging_steps=10,
    save_strategy="epoch",
    eval_strategy="epoch",
    gradient_checkpointing=True,         # 省显存,慢 20%
    optim="paged_adamw_8bit",            # QLoRA 必用
    report_to="none",
)

trainer = Trainer(
    model=model,
    args=args,
    train_dataset=train_ds,
    eval_dataset=val_ds,
    data_collator=DataCollatorForSeq2Seq(tokenizer, padding=True),
)
trainer.train()
```

**关键参数解释:**

| 参数 | 作用 | 建议 |
|---|---|---|
| `learning_rate` | 学习率 | LoRA 用 1e-4～3e-4(比全参大 10 倍) |
| `gradient_accumulation_steps` | 梯度累积 | 显存不够时增大,保持等效 batch |
| `gradient_checkpointing` | 省显存 | 必开,除非显存充裕 |
| `num_train_epochs` | 轮数 | 1～3,超过容易过拟合 |
| `warmup_ratio` | 热身比例 | 0.03～0.1 |

**为什么 LoRA 的学习率比全参大?** 因为 LoRA 参数是从 0 开始学的,需要更大的步长;而全参微调是在已训练好的权重上小步调整。

## 21.7 怎么判断微调成功了

**不能只看 loss。** loss 降了但效果变差的情况非常常见。

**三层评估:**

**① 自动指标:和参考答案的相似度**

```python
import evaluate
rouge = evaluate.load("rouge")
scores = rouge.compute(predictions=preds, references=refs)
```

但 ROUGE 只能衡量字面重叠,对"意思对但说法不同"会误判。

**② LLM 打分:用强模型做裁判**

```python
JUDGE_PROMPT = """请评估回答质量,1-5 分。
问题:{q}
参考答案:{ref}
模型回答:{pred}

评分标准:
5 = 完全正确且表达清晰
3 = 主要信息正确但有遗漏
1 = 错误或答非所问
只输出数字。"""
```

**注意:LLM 裁判有位置偏见和长度偏见**,要随机交换顺序、控制长度。

**③ 人工抽检 50 条。** 这是最可靠的,也是必须做的。看:

- 有没有"背答案"(照抄训练集里的原句);
- 有没有"格式崩坏"(该输出 JSON 却输出散文);
- 有没有"能力退化"(原来会的现在不会了)。

**微调失败的四种典型表现:**

| 表现 | 原因 | 修复 |
|---|---|---|
| 输出和训练集一模一样 | 过拟合 / 数据重复 | 减 epoch、加数据多样性 |
| 格式仍不稳定 | 训练样本格式不统一 | 统一模板 |
| 通用能力下降 | 灾难性遗忘 | 混入 10% 通用数据 |
| 完全不遵循指令 | prompt 部分也算了 loss | 屏蔽 prompt 的 label |

::: tip
**一句话记住**:微调是"教格式和风格",不是"灌知识"。**数据质量 > 数据数量 > 超参数**。500 条精心构造的样本,胜过 5 万条爬来的脏数据。
:::

::: do
**用 LoRA 微调一个小模型,做一次完整的对比。**

1. 选 `Qwen2.5-1.5B-Instruct`,准备 200 条你的领域问答(可以是运维、法律、任何你熟的);
2. 先用**纯 prompt + few-shot** 测 50 条测试集,记录准确率;
3. 用 LoRA(r=16) 微调,再测同样 50 条;
4. 对比:微调提升了多少?哪些 case 反而变差了?
5. 把 LoRA 权重合并回底座,确认推理结果一致。

第 4 步里"变差的 case"最有价值——它们通常暴露了训练数据的偏差。
:::
