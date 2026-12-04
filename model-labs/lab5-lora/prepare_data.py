#!/usr/bin/env python
"""实验五 · 第一步：把数据整理成能喂给训练脚本的样子。

不需要 GPU、不需要 transformers。纯粹的数据体检，但这一步决定了微调成败：
数据里如果有重复、答案雷同、长度超限，训出来的模型只会背答案。

用法：
    python lab5-lora/prepare_data.py
    python lab5-lora/prepare_data.py --data my_data.jsonl --out data/
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, dim  # noqa: E402

HERE = Path(__file__).resolve().parent


def est_tokens(s: str) -> int:
    """粗估 token 数：中文 1 字≈1 token，英文 4 字符≈1 token。

    真实 tokenizer 会略有差异，但用来判断「有没有超长样本」足够了。
    要精确值就装 transformers 调 tokenizer，代价是每次多几秒启动。
    """
    cn = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    other = len(s) - cn
    return cn + other // 4 + 1


def load(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as e:
                err(f"第 {i} 行不是合法 JSON：{e}")
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(HERE / "data" / "sample.jsonl"))
    ap.add_argument("--out", default=str(HERE / "data"))
    ap.add_argument("--val-ratio", type=float, default=0.1)
    ap.add_argument("--max-len", type=int, default=1024)
    args = ap.parse_args()

    need("numpy")
    import random

    src = Path(args.data)
    if not src.exists():
        err(f"找不到 {src}")
        return 1

    rows = load(src)
    head("原始数据")
    print(f"{src.name}：{len(rows)} 条")
    if not rows:
        return 1

    # ---------------- 字段完整性 ----------------
    head("字段校验")
    bad = []
    for i, r in enumerate(rows):
        miss = [k for k in ("instruction", "output") if not str(r.get(k, "")).strip()]
        if miss:
            bad.append((i, ",".join(miss)))
    if bad:
        err(f"{len(bad)} 条缺字段（前 3 条：{bad[:3]}）")
    else:
        ok("instruction / output 均非空")

    # ---------------- 重复检查 ----------------
    head("重复检查")
    inst = Counter(str(r.get("instruction", "")).strip() for r in rows)
    dup_i = {k: v for k, v in inst.items() if v > 1 and k}
    out = Counter(str(r.get("output", "")).strip() for r in rows)
    dup_o = {k: v for k, v in out.items() if v > 1 and k}
    if dup_i:
        warn(f"{len(dup_i)} 个问题重复出现（模型会背题）")
    else:
        ok("问题无重复")
    if dup_o:
        warn(f"{len(dup_o)} 个答案被多条样本共用（会让模型输出趋同）")
    else:
        ok("答案无重复")

    # ---------------- 长度分布 ----------------
    head("长度分布（估算 token）")
    lens = sorted(est_tokens(str(r.get("instruction", "")) + str(r.get("output", ""))) for r in rows)
    import statistics
    p = lambda q: lens[min(len(lens) - 1, int(len(lens) * q))]  # noqa: E731
    table([["最短", str(lens[0])], ["P50", str(p(.5))], ["P90", str(p(.9))],
           ["最长", str(lens[-1])], ["平均", f"{statistics.mean(lens):.0f}"]],
          ["分位", "tokens"])
    over = [i for i, r in enumerate(rows)
            if est_tokens(str(r.get("instruction", "")) + str(r.get("output", ""))) > args.max_len]
    if over:
        warn(f"{len(over)} 条超过 max_seq_len={args.max_len}，会被截断（答案可能被切掉）")
        print(dim(f"  建议：调大 max_seq_len，或把这些样本拆成多轮对话"))
    else:
        ok(f"全部在 max_seq_len={args.max_len} 以内")

    # ---------------- 划分 ----------------
    head("划分训练 / 验证")
    random.seed(0)
    idx = list(range(len(rows)))
    random.shuffle(idx)
    n_val = max(1, int(len(rows) * args.val_ratio))
    val = [rows[i] for i in idx[:n_val]]
    train = [rows[i] for i in idx[n_val:]]
    print(f"训练 {len(train)} 条 / 验证 {len(val)} 条")

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    for name, subset in (("train.jsonl", train), ("val.jsonl", val)):
        with (outdir / name).open("w", encoding="utf-8") as f:
            for r in subset:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    ok(f"已写入 {outdir/'train.jsonl'} 与 {outdir/'val.jsonl'}")

    # ---------------- 样本预览 ----------------
    head("样本预览（前 2 条，训练脚本会套上 system prompt 和 chat 模板）")
    for r in train[:2]:
        print(f"\n[user] {r['instruction']}")
        print(f"[assistant] {str(r['output'])[:160]}…")

    # ---------------- 建议 ----------------
    head("检查结论")
    issues = []
    if len(dup_i):
        issues.append("去重问题与答案完全一致的样本")
    if len(rows) < 50:
        issues.append(f"样本只有 {len(rows)} 条，建议至少 100～200 条再谈效果")
    if over:
        issues.append("处理超长样本")
    if issues:
        warn("还需要处理：" + "；".join(issues))
    else:
        ok("数据可以直接进训练")

    print()
    dim("下一步：python lab5-lora/train_lora.py --config lab5-lora/lora_config.yaml")
    dim("训练完：python lab5-lora/eval_format.py --pred out/preds.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
