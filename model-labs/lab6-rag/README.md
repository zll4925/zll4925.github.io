# 实验六 · RAG 检索与量化改进

对应第 21 章。四轮改进，每轮只改一件事，这样才能说清收益来自哪。

## 跑起来

```bash
python lab6-rag/eval_recall.py            # 默认 recall@3
python lab6-rag/eval_recall.py --k 1      # 更严格
python lab6-rag/eval_recall.py --dense    # 加一组真向量模型对照（需 sentence-transformers）
```

**零依赖（只要 numpy）**，不需要 faiss 或 sentence-transformers。

## 语料

- `data/docs/` 21 篇运维文档，每篇 200～400 字，带 Markdown 标题
- `data/questions.jsonl` 33 个问题，**刻意用"换一种说法"**，避免和原文用词雷同
- 里面有几组故意容易混淆的：`disk-full` / `disk-io` / `log-rotate`，`pod-pending` / `pod-crashloop`，`http-502` / `http-504`

## 你会看到

| 轮次 | recall@3 | 增量 |
|---|---|---|
| ① 固定长度切分 + TF-IDF | 0.879 | — |
| ② 按标题切分 | 0.970 | +0.091 |
| ③ + rerank | 0.970 | +0.000 |
| ④ + BM25 混合 | 0.939 | **−0.030** |

**第 ④ 轮是负收益**，这是本实验最重要的部分：

> 21 篇语料上 BM25 单独只有 0.939，比 TF-IDF 的 0.970 弱。融合时它把排对的结果挤了下去。
> 等语料涨到几百篇、问题里开始出现大量精确术语（错误码、命令名），混合检索才会转正。
>
> **"业界最佳实践"在你的数据上可能是有害的。这就是为什么必须先建评测集。**

## 验收标准

- 四轮都有数字
- 能解释切分为什么收益最大（它决定每个 chunk 是不是完整语义单元）
- 能解释 BM25 混合为什么是负收益，以及它什么时候会转正

## 思考题

1. 用 `--k 1` 再跑，rerank 的收益变成多少？（提示：k=3 时已经命中，看不出重排的价值）
2. 失败案例里那个「健康检查太严格」的问题，为什么首选了 `pod-crashloop`？该改切分还是改 embedding？
3. 如果把 `--dense` 打开，向量模型会赢吗？小语料上为什么不一定？
