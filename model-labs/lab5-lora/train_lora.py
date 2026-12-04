#!/usr/bin/env python
"""实验五 · 第二步：LoRA 微调。

刻意不用 trl 的 SFTTrainer，而是自己写 tokenize + label mask，
因为「哪些 token 参与 loss」是微调里最容易搞错、也最值得看清的一步。

依赖（需要 GPU 才能实用）：
    pip install torch transformers peft datasets accelerate pyyaml

用法：
    python lab5-lora/train_lora.py --config lab5-lora/lora_config.yaml
    python lab5-lora/train_lora.py --config lab5-lora/lora_config.yaml --dry-run   # 只检查数据和配置
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, dim  # noqa: E402

HERE = Path(__file__).resolve().parent


def load_cfg(path: Path) -> dict:
    need("yaml")
    import yaml

    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def check_data(path: Path) -> int:
    if not path.exists():
        err(f"找不到数据 {path}，先跑 prepare_data.py")
        return 0
    n = sum(1 for line in path.open(encoding="utf-8") if line.strip())
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "lora_config.yaml"))
    ap.add_argument("--dry-run", action="store_true", help="只校验配置与数据，不加载模型")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        err(f"找不到配置 {cfg_path}")
        return 1
    cfg = load_cfg(cfg_path)

    head("配置")
    table([
        ["基础模型", cfg["base_model"]],
        ["LoRA r / alpha", f"{cfg['lora']['r']} / {cfg['lora']['alpha']}"],
        ["target_modules", ", ".join(cfg["lora"]["target_modules"])],
        ["epochs / lr", f"{cfg['train']['epochs']} / {cfg['train']['lr']}"],
        ["等效 batch", f"{cfg['train']['batch_size']} × {cfg['train']['grad_accum']} = "
                       f"{cfg['train']['batch_size'] * cfg['train']['grad_accum']}"],
        ["max_seq_len", str(cfg["train"]["max_seq_len"])],
    ], ["项", "值"])

    train_path = (cfg_path.parent / cfg["data"]["train"]).resolve()
    n = check_data(train_path)
    if not n:
        return 1
    ok(f"训练数据 {n} 条：{train_path}")
    if n < 50:
        warn(f"只有 {n} 条，微调很容易过拟合（loss 降得很快但泛化差）")

    if args.dry_run:
        print()
        dim("dry-run 通过：配置能解析、数据存在。去掉 --dry-run 开始训练。")
        return 0

    need("torch", "transformers", "peft", "datasets",
         hint="需要 GPU。没有 GPU 可以用 Colab，或先做实验 1～4。")
    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import (AutoModelForCausalLM, AutoTokenizer,
                              DataCollatorForSeq2Seq, Trainer, TrainingArguments)

    head("加载模型")
    name = cfg["base_model"]
    tok = AutoTokenizer.from_pretrained(name, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    dtype = torch.bfloat16 if cfg["train"]["bf16"] else torch.float16
    model = AutoModelForCausalLM.from_pretrained(
        name, torch_dtype=dtype, device_map="auto", trust_remote_code=True)
    ok(f"已加载 {name}（{dtype}）")

    lora = LoraConfig(
        r=cfg["lora"]["r"], lora_alpha=cfg["lora"]["alpha"],
        lora_dropout=cfg["lora"]["dropout"],
        target_modules=cfg["lora"]["target_modules"],
        task_type=cfg["lora"]["task_type"],
    )
    model = get_peft_model(model, lora)

    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    total = sum(p.numel() for p in model.parameters())
    head("可训练参数")
    table([["总参数", f"{total/1e9:.2f} B"],
           ["可训练", f"{trainable/1e6:.2f} M"],
           ["占比", f"{trainable/total*100:.3f}%"]], ["", "值"])
    if trainable / total > 0.01:
        warn("占比超过 1%，检查 target_modules 是不是加多了")

    # ---------------- 数据 ----------------
    head("构造训练样本（只对 assistant 部分算 loss）")
    raw = [json.loads(l) for l in train_path.open(encoding="utf-8") if l.strip()]
    sys_prompt = cfg["data"]["system_prompt"]
    max_len = cfg["train"]["max_seq_len"]

    def encode(ex):
        msgs = [{"role": "system", "content": sys_prompt},
                {"role": "user", "content": ex["instruction"]},
                {"role": "assistant", "content": ex["output"]}]
        prompt_ids = tok.apply_chat_template(
            msgs[:-1], tokenize=True, add_generation_prompt=True)
        full_ids = tok.apply_chat_template(msgs, tokenize=True)
        labels = list(full_ids)
        # 把 prompt 部分的 label 置为 -100：不算 loss，模型只需要学会「怎么答」
        for i in range(min(len(prompt_ids), len(labels))):
            labels[i] = -100
        return {"input_ids": full_ids[:max_len], "labels": labels[:max_len],
                "attention_mask": [1] * min(len(full_ids), max_len)}

    ds = Dataset.from_list([encode(x) for x in raw])
    masked = sum(1 for lab in ds["labels"] for v in lab if v == -100)
    alllab = sum(len(lab) for lab in ds["labels"])
    ok(f"{len(ds)} 条样本，{masked/alllab*100:.1f}% 的 token 被 mask（prompt 部分）")
    print(dim("这个比例通常在 40%～70%。如果是 0%，说明 mask 没生效，模型会去学「复述问题」。"))

    # ---------------- 训练 ----------------
    head("开始训练")
    outdir = (cfg_path.parent / cfg["output"]["dir"]).resolve()
    targs = TrainingArguments(
        output_dir=str(outdir),
        num_train_epochs=cfg["train"]["epochs"],
        per_device_train_batch_size=cfg["train"]["batch_size"],
        gradient_accumulation_steps=cfg["train"]["grad_accum"],
        learning_rate=cfg["train"]["lr"],
        lr_scheduler_type=cfg["train"]["scheduler"],
        warmup_ratio=cfg["train"]["warmup_ratio"],
        bf16=cfg["train"]["bf16"],
        gradient_checkpointing=cfg["train"]["gradient_checkpointing"],
        logging_steps=5,
        save_strategy=cfg["output"]["save_strategy"],
        report_to="none",
        remove_unused_columns=False,
    )
    trainer = Trainer(model=model, args=targs, train_dataset=ds,
                      data_collator=DataCollatorForSeq2Seq(tok, padding=True))
    trainer.train()

    head("保存")
    model.save_pretrained(str(outdir))
    tok.save_pretrained(str(outdir))
    ok(f"adapter 已保存到 {outdir}（只有几十 MB，不是整个模型）")

    print()
    dim("验收：可训练参数 < 1%；loss 从 ~2.0 降到 ~0.8；格式正确率提升 20 个点以上。")
    dim("下一步：python lab5-lora/eval_format.py --pred out/preds.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
