#!/usr/bin/env python
"""实验五 · 第三步：评测微调效果。

不依赖模型，只对比「参考答案」和「模型输出」的文本。
这样你可以先离线跑通评测逻辑，再去接真实模型。

用法：
    # 单次评测
    python lab5-lora/eval_format.py --pred preds.jsonl --ref data/val.jsonl

    # 微调前后对比（最有说服力的用法）
    python lab5-lora/eval_format.py --pred before.jsonl --pred2 after.jsonl --ref data/val.jsonl

pred 文件格式（每行一条）：
    {"instruction": "...", "pred": "模型输出"}
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, dim  # noqa: E402

HERE = Path(__file__).resolve().parent

# 英文技术词：命令、参数、字段名。运维问答里这些最能体现「答得对不对」
TERM_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.\-]{2,}")
STEP_RE = re.compile(r"(^|\n)\s*(\d+[.、)]|[一二三四五六]、|首先|然后|最后)")
BOILER_RE = re.compile(r"(抱歉|作为一个 ?AI|我无法|很高兴为您)")


def load(path: Path) -> list[dict]:
    rows = []
    for line in path.open(encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def terms(s: str) -> set[str]:
    return {t.lower() for t in TERM_RE.findall(s)}


def format_score(text: str) -> tuple[float, list[str]]:
    """四个可解释的子项，各占 0.25。分数低时能直接看出差在哪。"""
    got, why = 0, []
    if STEP_RE.search(text):
        got += 1
        why.append("分步")
    if len(terms(text)) >= 2:
        got += 1
        why.append("含命令/参数")
    if 30 <= len(text) <= 800:
        got += 1
        why.append("长度合适")
    if not BOILER_RE.search(text):
        got += 1
        why.append("无套话")
    return got / 4, why


def evaluate(preds: list[dict], refs: list[dict] | None) -> dict:
    ref_map = {}
    if refs:
        for r in refs:
            ref_map[str(r.get("instruction", "")).strip()] = str(r.get("output", ""))

    fs, kws, lens, empty = [], [], [], 0
    for p in preds:
        text = str(p.get("pred", "")).strip()
        if not text:
            empty += 1
        f, _ = format_score(text)
        fs.append(f)
        lens.append(len(text))
        gold = ref_map.get(str(p.get("instruction", "")).strip())
        if gold:
            gt = terms(gold)
            kws.append(len(gt & terms(text)) / len(gt) if gt else 1.0)

    n = len(preds) or 1
    return {
        "n": len(preds),
        "format": sum(fs) / n,
        "kw_recall": (sum(kws) / len(kws)) if kws else None,
        "avg_len": sum(lens) / n,
        "empty_rate": empty / n,
    }


def show(tag: str, m: dict, base: dict | None = None) -> None:
    rows = [["样本数", str(m["n"]), ""],
            ["格式正确率", f"{m['format']*100:.1f}%",
             f"{(m['format']-base['format'])*100:+.1f} pt" if base else ""],
            ["关键词召回", f"{m['kw_recall']*100:.1f}%" if m["kw_recall"] is not None else "—",
             f"{(m['kw_recall']-base['kw_recall'])*100:+.1f} pt"
             if base and base["kw_recall"] is not None and m["kw_recall"] is not None else ""],
            ["平均长度", f"{m['avg_len']:.0f} 字",
             f"{m['avg_len']-base['avg_len']:+.0f}" if base else ""],
            ["空输出率", f"{m['empty_rate']*100:.1f}%", ""]]
    table(rows, [tag, "值", "相对基线"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred", required=True)
    ap.add_argument("--pred2", help="对比组（通常是微调后）")
    ap.add_argument("--ref", help="参考答案（jsonl，含 instruction/output）")
    args = ap.parse_args()

    p1 = Path(args.pred)
    if not p1.exists():
        err(f"找不到 {p1}")
        return 1
    preds1 = load(p1)
    refs = load(Path(args.ref)) if args.ref else None
    if refs is None:
        warn("没给 --ref，只能算格式分，算不了关键词召回")

    m1 = evaluate(preds1, refs)
    head(f"评测：{p1.name}")
    show("微调前", m1)

    if args.pred2:
        p2 = Path(args.pred2)
        if not p2.exists():
            err(f"找不到 {p2}")
            return 1
        m2 = evaluate(load(p2), refs)
        head(f"评测：{p2.name}")
        show("微调后", m2, base=m1)

        head("结论")
        d_fmt = (m2["format"] - m1["format"]) * 100
        if m2["kw_recall"] is not None and m1["kw_recall"] is not None:
            d_kw = (m2["kw_recall"] - m1["kw_recall"]) * 100
        else:
            d_kw = None
        print(f"格式正确率 {d_fmt:+.1f} 个点" + (f"，关键词召回 {d_kw:+.1f} 个点" if d_kw is not None else ""))
        if d_fmt >= 20:
            ok("达到验收标准（格式提升 > 20 个点）")
        elif d_fmt > 0:
            warn("有提升但不到 20 个点：检查数据量、epoch 数、以及 prompt 模板是否和训练时一致")
        else:
            err("没有提升甚至下降：优先怀疑「训练和推理的 prompt 模板不一致」")
            print(dim("  这是 LoRA 微调最常见的失败原因——训练用 chat template，推理却拼了另一套。"))

        if m2["avg_len"] < m1["avg_len"] * 0.5:
            warn("输出长度骤降，可能过拟合成了极短回答")

    print()
    dim("评测只做「文本层面」的判断。真实业务还要人看 20 条，确认没有胡编。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
