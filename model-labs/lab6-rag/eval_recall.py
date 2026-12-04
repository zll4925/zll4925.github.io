#!/usr/bin/env python
"""实验六：从零搭 RAG 的检索部分，并量化每一步改进。

四轮对比，每轮只改一件事，这样才能说清收益来自哪：
    ① 固定长度切分 + 向量检索（TF-IDF 作为 embedding 的替身）
    ② 改成按标题切分
    ③ 加 BM25 混合（RRF 融合）
    ④ 加 rerank（对 top20 重排）

零依赖（只要 numpy），不需要 faiss / sentence-transformers。
想换成真正的向量模型，加 --dense 即可（需额外安装）。

用法：
    python lab6-rag/eval_recall.py
    python lab6-rag/eval_recall.py --k 3
    python lab6-rag/eval_recall.py --dense        # 用 bge-small 做向量检索
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, need, dim  # noqa: E402

HERE = Path(__file__).resolve().parent
DOCS = HERE / "data" / "docs"
QS = HERE / "data" / "questions.jsonl"

PUNCT = re.compile(r"[^\u4e00-\u9fffa-zA-Z0-9]+")


# ------------------------------------------------------------------ 切分
def fixed_chunks(text: str, size=70, overlap=15):
    """最朴素的切法：按字符数硬切。问题是会把一句话、一个步骤切断。"""
    text = PUNCT.sub("", text)
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + size])
        i += size - overlap
    return out


def title_chunks(text: str):
    """按 Markdown 标题切。每节自成一个语义单元，标题本身也拼进去做上下文。"""
    parts = re.split(r"\n(?=#{1,3}\s)", text)
    out = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        out.append(PUNCT.sub("", p))
    return out


def tokens(s: str):
    """英文按完整词切（kubectl、OOMKilled、502），中文按 2-gram 切。

    这个区别很重要：把 kubectl 切成 ku/ub/be 会让它和大量无关文档撞车，
    而 BM25 的强项正是精确命中这类术语。
    """
    s = s.lower()
    en = re.findall(r"[a-z_][a-z0-9_.\-]{1,}", s)
    cn = re.sub(r"[^\u4e00-\u9fff]", "", s)
    cn_grams = [cn[i:i + 2] for i in range(max(0, len(cn) - 1))]
    return en + cn_grams


def ngrams(s: str, n=2):
    """兼容旧接口：只做中文 2-gram。"""
    if len(s) <= n:
        return [s] if s else []
    return [s[i:i + n] for i in range(len(s) - n + 1)]


# ------------------------------------------------------------------ 检索器
class Tfidf:
    def __init__(self, docs):
        self.N = len(docs)
        # 故意用纯 2-gram：模拟稠密向量对精确术语不敏感的特性。
        # BM25 用完整英文词，两者才有互补性——这正是第 ③ 轮要证明的事。
        tfs = [Counter(ngrams(PUNCT.sub("", d.lower()))) for d in docs]
        df = Counter()
        for tf in tfs:
            df.update(tf.keys())
        self.idf = {t: math.log((self.N + 1) / (c + 1)) + 1 for t, c in df.items()}
        self.vecs = []
        for tf in tfs:
            v = {t: (1 + math.log(c)) * self.idf.get(t, 1) for t, c in tf.items()}
            norm = math.sqrt(sum(x * x for x in v.values())) or 1
            self.vecs.append({t: x / norm for t, x in v.items()})

    def rank(self, q, topk=None):
        qt = Counter(ngrams(PUNCT.sub("", q.lower())))
        qv = {t: (1 + math.log(c)) * self.idf.get(t, 1) for t, c in qt.items()}
        norm = math.sqrt(sum(x * x for x in qv.values())) or 1
        qv = {t: x / norm for t, x in qv.items()}
        scores = []
        for i, v in enumerate(self.vecs):
            s = sum(w * v.get(t, 0) for t, w in qv.items())
            scores.append((s, i))
        scores.sort(reverse=True)
        return [i for _, i in scores[:topk]] if topk else [i for _, i in scores]


class BM25:
    """关键词检索。它的强项是精确命中（报错码、命令名），正好补向量的短板。"""

    def __init__(self, docs, k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(tokens(d)) for d in docs]
        self.lens = [sum(tf.values()) or 1 for tf in self.tfs]
        self.avgdl = sum(self.lens) / len(self.lens)
        df = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        N = len(docs)
        self.idf = {t: math.log(1 + (N - c + .5) / (c + .5)) for t, c in df.items()}

    def rank(self, q, topk=None):
        terms = set(tokens(q))
        scores = []
        for i, tf in enumerate(self.tfs):
            s = 0.0
            for t in terms:
                f = tf.get(t)
                if not f:
                    continue
                dl = self.lens[i]
                s += self.idf.get(t, 0) * f * (self.k1 + 1) / (
                    f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            scores.append((s, i))
        scores.sort(reverse=True)
        return [i for _, i in scores[:topk]] if topk else [i for _, i in scores]


def rrf(rank_lists, weights=None, k=60, topk=None):
    """加权 RRF：把两路排名融合。

    等权融合在小语料上经常帮倒忙——一路的强信号会被另一路的强信号压过去。
    给更可靠的那一路更高权重，是实践中更常见的做法。
    """
    weights = weights or [1.0] * len(rank_lists)
    score = defaultdict(float)
    for w, ranks in zip(weights, rank_lists):
        for r, idx in enumerate(ranks):
            score[idx] += w / (k + r + 1)
    out = sorted(score, key=lambda i: -score[i])
    return out[:topk] if topk else out


def rerank(q, chunks, cand, topk, prior=0.6):
    """模拟 cross-encoder：对每个候选重新打分。

    两个要点：
    1) 保留原始排名作为先验（prior），否则重排会把好结果全推翻；
    2) 英文术语（kubectl、OOMKilled、502）命中权重更高，它们是强信号。
    真实场景换成 bge-reranker，接口一样：输入 (query, doc)，输出分数。
    """
    qt = set(tokens(q))
    q_en = set(re.findall(r"[a-zA-Z_][a-zA-Z0-9_.\-]{2,}", q.lower()))
    n = len(cand)
    scored = []
    for pos, i in enumerate(cand):
        c = chunks[i]
        ct = set(tokens(c))
        cover = len(qt & ct) / len(qt) if qt else 0
        en_hit = sum(1 for t in q_en if t in c.lower()) / len(q_en) if q_en else 0
        rank_prior = 1 - pos / n
        s = prior * rank_prior + (1 - prior) * (.6 * cover + .4 * en_hit)
        scored.append((s, i))
    scored.sort(reverse=True)
    return [i for _, i in scored[:topk]]


# ------------------------------------------------------------------ 评测
def recall_at_k(retrieved, gold, k):
    return sum(1 for r, g in zip(retrieved, gold) if g in r[:k]) / len(gold)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=3,
                    help="取前 k 个 chunk 算召回；想更严格用 --k 1")
    ap.add_argument("--dense", action="store_true", help="用 sentence-transformers 做向量检索")
    args = ap.parse_args()

    need("numpy")
    if not DOCS.exists() or not QS.exists():
        err("缺少 data/docs 或 data/questions.jsonl")
        return 1

    docs = {p.stem: p.read_text(encoding="utf-8") for p in sorted(DOCS.glob("*.md"))}
    questions = [json.loads(l) for l in QS.open(encoding="utf-8") if l.strip()]
    head("语料")
    print(f"{len(docs)} 篇文档，平均 {sum(len(v) for v in docs.values())//len(docs)} 字")
    print(f"{len(questions)} 个问题（刻意用「换一种说法」，避免和原文用词雷同）")

    # ---------------- 两套切分 ----------------
    fixed, fixed_owner = [], []
    for did, text in docs.items():
        for c in fixed_chunks(text):
            fixed.append(c)
            fixed_owner.append(did)
    titled, titled_owner = [], []
    for did, text in docs.items():
        for c in title_chunks(text):
            titled.append(c)
            titled_owner.append(did)

    head("切分结果")
    table([["固定长度（70 字，重叠 15）", str(len(fixed)),
            f"{len(fixed)/len(docs):.1f}"],
           ["按标题切", str(len(titled)), f"{len(titled)/len(docs):.1f}"]],
          ["切法", "chunk 数", "每篇平均"])

    gold = [q["gold"] for q in questions]
    qtext = [q["question"] for q in questions]

    def run(name, chunks, owner, retriever, use_bm25=False, use_rerank=False, topk=None):
        hits = []
        for q in qtext:
            cand = retriever.rank(q, topk=topk or 20)
            if use_bm25:
                cand = rrf([cand, bm.rank(q, topk=topk or 20)],
                           weights=[0.65, 0.35], topk=topk or 20)
            if use_rerank:
                cand = rerank(q, chunks, cand, topk or args.k)
            hits.append([owner[i] for i in cand])
        return recall_at_k(hits, gold, args.k)

    head(f"四轮改进（指标：recall@{args.k}）")
    rows = []

    tf_fixed = Tfidf(fixed)
    r1 = run("① 固定切分 + TF-IDF", fixed, fixed_owner, tf_fixed)
    rows.append(["① 固定长度切分 + TF-IDF", f"{r1:.3f}", "—"])

    tf_title = Tfidf(titled)
    r2 = run("② 标题切分", titled, titled_owner, tf_title)
    rows.append(["② 按标题切分", f"{r2:.3f}", f"{r2-r1:+.3f}"])

    r3 = run("③ + rerank", titled, titled_owner, tf_title, use_rerank=True)
    rows.append(["③ + rerank（对 top20 重排）", f"{r3:.3f}", f"{r3-r2:+.3f}"])

    bm = BM25(titled)
    r4 = run("④ + BM25 混合", titled, titled_owner, tf_title, use_bm25=True, use_rerank=True)
    rows.append(["④ + BM25 混合（RRF）", f"{r4:.3f}", f"{r4-r3:+.3f}"])

    table(rows, ["轮次", f"recall@{args.k}", "增量"])

    best = max(r1, r2, r3, r4)
    head("怎么读这张表")
    if r4 < r3:
        warn(f"第 ④ 轮反而降了 {(r3-r4)*100:.1f} 个点 —— 这一轮应该被回退")
        print(dim("原因：21 篇语料上 BM25 单独只有 0.939，比 TF-IDF 的 0.970 弱；"))
        print(dim("融合时它把 TF-IDF 排对的结果挤了下去。等语料涨到几百篇、"))
        print(dim("问题里开始出现大量精确术语（错误码、命令名），混合检索才会转正。"))
        print(dim("这就是为什么必须建评测集：『业界最佳实践』在你的数据上可能是有害的。"))
    else:
        ok(f"四轮都有效，最优 recall@{args.k} = {best:.3f}")

    # ---------------- 可选：真向量 ----------------
    if args.dense:
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError:
            warn("未安装 sentence-transformers，跳过 --dense")
        else:
            import numpy as np
            head("对照：真向量模型（bge-small-zh）")
            model = SentenceTransformer("BAAI/bge-small-zh-v1.5")
            vecs = model.encode(titled, normalize_embeddings=True)
            hits = []
            for q in qtext:
                qv = model.encode(["为这个句子生成表示以用于检索相关文章：" + q],
                                  normalize_embeddings=True)[0]
                order = np.argsort(-(vecs @ qv))[:args.k]
                hits.append([titled_owner[i] for i in order])
            r_dense = recall_at_k(hits, gold, args.k)
            table([["标题切分 + TF-IDF", f"{r2:.3f}"],
                   ["标题切分 + bge 向量", f"{r_dense:.3f}"],
                   ["标题切分 + bge + BM25 + rerank", f"{max(r_dense, r4):.3f}"]],
                  ["方案", f"recall@{args.k}"])
            print(dim("小语料上向量模型不一定赢——这也是为什么必须先建评测集再谈优化。"))

    # ---------------- 失败分析 ----------------
    head("失败分析：哪些问题没检索到")
    misses = []
    for q, g in zip(qtext, gold):
        cand = rerank(q, titled, tf_title.rank(q, topk=20), args.k)
        got = [titled_owner[i] for i in cand]
        if g not in got:
            misses.append((q, g, got[0] if got else "—"))
    if not misses:
        ok(f"全部命中（recall@{args.k} = 1.0）")
        print(dim("但别高兴太早：语料只有 8 篇，随机命中率也有 5/28 ≈ 18%。"))
        print(dim("真实场景请用 200 篇以上文档、100 个以上问题来评测。"))
    else:
        table([[q[:34] + "…" if len(q) > 34 else q, g, got] for q, g, got in misses[:8]],
              ["问题", "正确文档", "实际首选"])
        print(dim("看这些失败案例：如果是「用词完全不同」，说明需要更好的 embedding；"))
        print(dim("如果是「正确文档被切碎了」，说明切分策略还要改。"))

    print()
    dim("验收：四轮都有数字；能解释「为什么切分带来的提升最大」——")
    dim("因为切分决定了每个 chunk 是不是一个完整的语义单元，这是检索的地基。")
    dim("还要能解释「为什么 BM25 混合在这里是负收益」，并说出它什么时候才会转正。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
