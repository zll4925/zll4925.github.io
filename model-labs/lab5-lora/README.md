# 实验五 · LoRA 微调

对应第 18 章。用 20 条领域数据，让通用模型学会你的问答风格。

## 跑起来

```bash
# 第一步：数据体检（不需要 GPU）
python lab5-lora/prepare_data.py

# 第二步：校验配置
python lab5-lora/train_lora.py --dry-run

# 第三步：训练（需要 GPU）
python lab5-lora/train_lora.py --config lab5-lora/lora_config.yaml

# 第四步：评测
python lab5-lora/eval_format.py --pred before.jsonl --pred2 after.jsonl --ref lab5-lora/data/val.jsonl
```

依赖：`pip install torch transformers peft datasets accelerate pyyaml`

## 文件说明

| 文件 | 作用 |
|---|---|
| `data/sample.jsonl` | 20 条运维领域问答，格式 `{instruction, input, output}` |
| `lora_config.yaml` | 所有超参都在这里，改配置不用改代码 |
| `prepare_data.py` | 校验字段、查重、长度分布、划分 train/val |
| `train_lora.py` | 训练。**自己写 label mask**，不用 SFTTrainer，为了让你看清哪些 token 参与 loss |
| `eval_format.py` | 离线评测：格式正确率、关键词召回、长度对比 |

## 你会看到

- 数据体检：20 条样本、P50 长度 107 token、无重复
- 可训练参数占比（通常 0.1%～1%）
- **label mask 比例**（通常 40%～70%）：如果是 0%，说明 mask 没生效，模型会去学"复述问题"
- 训练 loss 曲线
- 微调前后的格式正确率对比

## 验收标准

- 可训练参数 < 1%
- loss 从 ~2.0 降到 ~0.8
- 50 条测试集上格式正确率提升 > 20 个点
- 微调后仍能正常回答通用问题（没退化）

## 思考题

1. `lora_config.yaml` 里 `alpha` 为什么通常取 `2r`？
2. 如果把 `target_modules` 改成 `["q_proj"]`，可训练参数降到多少？效果会掉吗？
3. 输出全是训练集原句，说明什么？该怎么调？

> 显存不够：把 `base_model` 换成 `Qwen/Qwen2.5-0.5B-Instruct`，或打开 4bit 量化。
