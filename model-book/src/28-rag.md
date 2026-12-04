# 第 28 章　RAG:让模型用上你的知识

<!-- part: 第六部分 · 应用与工程化 -->

RAG(Retrieval-Augmented Generation,检索增强生成)是当前企业落地大模型最主流的方式。原因很实际:**它解决了微调解决不了的问题——知识会变。**

这一章讲清 RAG 的五个环节,以及每个环节最容易出错的地方。

## 28.1 为什么是 RAG,不是微调

| 需求 | RAG | 微调 |
|---|---|---|
| 知识频繁更新 | **改文档即可** | 要重训 |
| 需要引用来源 | **天然支持** | 做不到 |
| 知识量很大(百万文档) | **能扩展** | 塞不进参数 |
| 权限控制(谁能看什么) | **可按文档控** | 做不到 |
| 改变输出风格 | 弱 | **强** |
| 降低推理成本 | 弱(还增加) | 可蒸馏到小模型 |

**结论:知识用 RAG,能力/风格用微调,两者可以叠加。**

## 28.2 全景:五个环节

```text
离线索引(建库):
  文档 → ① 解析 → ② 切分 → ③ 向量化 → ④ 存入向量库

在线检索(查询):
  问题 → ③ 向量化 → ④ 检索 Top-K → ⑤ 重排 → 拼进 prompt → LLM 生成
```

**五个环节里,最容易出问题的是 ① 和 ②,而不是大家最关注的"换哪个 embedding 模型"。**

一个真实的经验比例:

| 环节 | 对最终效果的影响 |
|---|---|
| 文档解析 | **30%** |
| 切分策略 | **30%** |
| 检索(embedding + 向量库) | 20% |
| 重排 | 15% |
| 生成(prompt + 模型) | 5% |

**很多人把 80% 的精力花在换模型上,收益只有 5%。**

## 28.3 ① 解析:垃圾进,垃圾出

PDF 是最常见的坑。一个 50 页的技术手册,可能包含:

- 双栏排版(解析后顺序错乱);
- 表格(解析成乱码);
- 图片里的文字(直接丢失);
- 页眉页脚(每页重复,污染检索);
- 公式(变成一堆符号)。

```python
# 基础方案:pypdf
from pypdf import PdfReader
text = "\n".join(p.extract_text() for p in PdfReader("manual.pdf").pages)

# 更好:PyMuPDF,对排版处理更好
import pymupdf
doc = pymupdf.open("manual.pdf")
text = "\n".join(page.get_text("text") for page in doc)

# 表格专用:camelot / pdfplumber
import pdfplumber
with pdfplumber.open("manual.pdf") as pdf:
    for page in pdf.pages:
        for table in page.extract_tables():
            print(table)
```

**对复杂文档,应该用专门的解析服务**(如 Unstructured、LlamaParse、或商用 OCR),而不是自己写。**解析质量差 10%,最终回答质量差 30%。**

**解析后必须做的三步清洗:**

```python
import re

def clean(text):
    # 1) 去掉页眉页脚(重复出现的短行)
    lines = text.split("\n")
    from collections import Counter
    cnt = Counter(l.strip() for l in lines if len(l.strip()) < 40)
    repeated = {l for l, c in cnt.items() if c > 5}
    lines = [l for l in lines if l.strip() not in repeated]

    # 2) 合并断行(中文换行不该保留)
    text = "\n".join(lines)
    text = re.sub(r"(?<=[\u4e00-\u9fa5])\n(?=[\u4e00-\u9fa5])", "", text)

    # 3) 压缩多余空白
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
```

**第 2 步的正则很关键**:中文段落被 PDF 硬换行切开后,如果不合并,检索时"机器学\n习"会被当成两个词,匹配不上"机器学习"。

## 28.4 ② 切分:决定检索质量的关键

切分(Chunking)是 RAG 里最被低估的环节。切得不好,检索出来的片段没有完整语义,模型也没法用。

**四种切分策略:**

**① 固定长度切分(最笨但常用)**

```python
def fixed_chunks(text, size=500, overlap=50):
    chunks = []
    for i in range(0, len(text), size - overlap):
        chunks.append(text[i:i + size])
    return chunks
```

问题:会把一句话、一个表格切成两半。`overlap` 能缓解,但增加冗余。

**② 按段落/标题切分(推荐)**

```python
def semantic_chunks(text, max_len=800):
    # 按 markdown 标题切
    sections = re.split(r"\n(?=#{1,4}\s)", text)
    chunks = []
    for sec in sections:
        if len(sec) <= max_len:
            chunks.append(sec)
        else:
            # 太长就按段落再切
            paras = sec.split("\n\n")
            buf = ""
            for p in paras:
                if len(buf) + len(p) > max_len and buf:
                    chunks.append(buf)
                    buf = p
                else:
                    buf += "\n\n" + p if buf else p
            if buf:
                chunks.append(buf)
    return chunks
```

**这是实践中最平衡的方案**:保留语义完整性,又控制长度。

**③ 递归切分(LangChain 的默认)**

按 `["\n\n", "\n", "。", " ", ""]` 的顺序依次尝试,优先在语义边界切。

**④ 父子切分(效果最好,成本最高)**

用小 chunk 做检索(精准),但返回它所属的大 chunk 给模型(上下文完整):

```text
检索时:用 200 字的子块匹配问题
生成时:返回子块所属的 2000 字段落
```

**这个技巧能同时解决"检索不准"和"上下文不足"两个问题。**

**chunk size 怎么定?**

| 场景 | 推荐 size | 理由 |
|---|---|---|
| 问答(事实型) | 200～400 字 | 精准,噪声少 |
| 文档摘要 | 800～1500 字 | 需要完整上下文 |
| 代码 | 按函数切 | 函数是天然语义单元 |
| 表格 | 整表不切 | 切开就失去意义 |

::: warn
**别用固定 512 字符切所有文档。** 技术手册、合同、代码、表格的最优切分方式完全不同。**切分策略应该按文档类型分别配置**,这是 RAG 系统里最值得投入的工程细节。
:::

## 28.5 ③ 向量化:选模型比调参数重要

```python
from sentence_transformers import SentenceTransformer

model = SentenceTransformer("BAAI/bge-m3")     # 中文效果好的开源模型
vecs = model.encode(["如何排查磁盘满", "磁盘空间不足怎么办"], normalize_embeddings=True)
print(vecs.shape)      # (2, 1024)
```

**选 embedding 模型的四个维度:**

| 维度 | 说明 |
|---|---|
| **语言** | 中文必须选中文优化过的(bge、m3e、GTE) |
| **维度** | 384～4096,维度高精度好但存储和检索慢 |
| **最大长度** | 512 / 8192,超过会被截断 |
| **是否支持稀疏** | 混合检索需要 |

**主流选择:**

| 模型 | 维度 | 中文 | 特点 |
|---|---|---|---|
| **BAAI/bge-m3** | 1024 | ★★★★★ | 支持稠密+稀疏+多向量,多语言 |
| BAAI/bge-large-zh | 1024 | ★★★★★ | 纯中文,效果好 |
| 阿里 GTE-large | 1024 | ★★★★☆ | 通用性强 |
| OpenAI text-embedding-3 | 1536/3072 | ★★★☆ | 方便,但要联网 |
| m3e-base | 768 | ★★★★ | 轻量 |

**必须做的两件事:**

**① 归一化。** 归一化后用内积等价于余弦相似度,快很多。

**② 查询加指令前缀。** 很多模型(bge 系列)要求查询加前缀:

```python
q = "为这个句子生成表示以用于检索相关文章:" + question
```

**不加前缀,效果可能差 5～10 个点**,而且不报错。这是最隐蔽的坑之一。

## 28.6 ④ 检索:向量不够,要混合

**纯向量检索的弱点:精确匹配差。** 用户问"错误码 E1024",向量检索可能返回一堆"错误码"相关的文档,但漏掉真正包含 "E1024" 的那一篇。

**解法:混合检索(Hybrid Search)**

```text
向量检索(语义):  擅长"意思相近"
BM25 检索(关键词):擅长"字面匹配"
       ↓
   融合(加权 或 RRF)
       ↓
   最终结果
```

**RRF(Reciprocal Rank Fusion)** 是最常用的融合方法,不需要调权重:

```python
def rrf(results_list, k=60):
    scores = {}
    for results in results_list:
        for rank, doc_id in enumerate(results):
            scores[doc_id] = scores.get(doc_id, 0) + 1 / (k + rank + 1)
    return sorted(scores, key=scores.get, reverse=True)
```

**效果:混合检索通常比纯向量提升 5～15 个点的召回率**,尤其在专业术语多的领域。

**向量库怎么选:**

| 规模 | 推荐 | 理由 |
|---|---|---|
| < 10 万 | **FAISS**(内存) | 简单,快,无需服务 |
| 10 万～1000 万 | **Qdrant / Milvus** | 支持过滤、持久化 |
| > 1000 万 | Milvus 集群 / 云服务 | 分布式 |
| 已有 PG | **pgvector** | 少一个组件 |

**过滤(Filter)很重要。** 实际业务几乎都要"只在某个部门/某个时间段的文档里检索",所以向量库必须支持元数据过滤:

```python
results = client.search(
    collection_name="docs",
    query_vector=vec,
    query_filter={"must": [{"key": "dept", "match": {"value": "运维"}}]},
    limit=20,
)
```

## 28.7 ⑤ 重排:最后一道质量关

检索出 Top-20,用重排模型(Reranker)重新打分,取 Top-5 给模型。

```python
from sentence_transformers import CrossEncoder

reranker = CrossEncoder("BAAI/bge-reranker-large")
pairs = [(question, doc) for doc in candidates]
scores = reranker.predict(pairs)
top5 = [doc for _, doc in sorted(zip(scores, candidates), reverse=True)[:5]]
```

**为什么需要重排?** 因为 embedding 是"双塔"结构——问题和文档分别编码,再算相似度。它快,但精度有限。

重排是"交叉编码"——把问题和文档拼在一起送进模型,能捕捉细粒度的相关性。它准,但慢(不能预计算)。

| | 双塔(Embedding) | 交叉(重排) |
|---|---|---|
| 速度 | 快(可预计算) | 慢(每个 pair 都要算) |
| 精度 | 中 | **高** |
| 用途 | 粗排(万→百) | 精排(百→十) |

**这是标准的"两阶段检索"架构**,几乎所有生产级 RAG 都这么设计。

## 28.8 完整实现:80 行

```python
import numpy as np
from sentence_transformers import SentenceTransformer, CrossEncoder
import faiss

class RAG:
    def __init__(self, embed_name="BAAI/bge-m3", rerank_name="BAAI/bge-reranker-base"):
        self.embed = SentenceTransformer(embed_name)
        self.rerank = CrossEncoder(rerank_name)
        self.index = None
        self.docs = []

    def build(self, chunks):
        self.docs = chunks
        vecs = self.embed.encode(chunks, normalize_embeddings=True,
                                 batch_size=32, show_progress_bar=True)
        self.index = faiss.IndexFlatIP(vecs.shape[1])     # 内积 = 余弦
        self.index.add(vecs.astype("float32"))

    def search(self, query, top_k=20, final_k=5):
        q = self.embed.encode(["为这个句子生成表示以用于检索相关文章:" + query],
                              normalize_embeddings=True).astype("float32")
        scores, idx = self.index.search(q, top_k)
        cands = [self.docs[i] for i in idx[0]]

        # 重排
        pairs = [(query, c) for c in cands]
        rs = self.rerank.predict(pairs)
        order = np.argsort(rs)[::-1][:final_k]
        return [cands[i] for i in order]

    def answer(self, query, llm):
        ctx = self.search(query)
        prompt = f"""根据以下资料回答问题。如果资料中没有答案,请明确说"资料中未提及"。

资料:
{chr(10).join(f"[{i+1}] {c}" for i, c in enumerate(ctx))}

问题:{query}

回答要求:
1. 只使用资料中的信息
2. 引用时标注编号,如 [1]
3. 不要编造"""
        return llm(prompt)
```

**注意 prompt 里的三条约束**:"只用资料""标注引用""不知道就说不知道"。这三条能显著降低幻觉。

## 28.9 RAG 效果差的六个原因

按排查优先级排序:

| 现象 | 最可能的原因 | 检查方法 |
|---|---|---|
| 检索不到相关文档 | 切分太碎 / embedding 不匹配 | 打印 Top-10 看有没有 |
| 检索到了但答错 | 上下文太长,模型抓不住重点 | 减少 chunk 数 |
| 答案编造 | prompt 没约束 / 模型太弱 | 加"不知道就说不知道" |
| 答案不完整 | 只检索到一个片段 | 增大 top_k / 父子切分 |
| 中文效果差 | 用了英文 embedding | 换 bge-m3 |
| 精确词查不到 | 只有向量检索 | 加 BM25 混合 |

**排查的第一步永远是:把检索结果打印出来看。** 如果 Top-10 里根本没有正确答案所在的文档,那问题在检索;如果有但答错了,问题在生成。

::: tip
**一句话记住**:RAG 的效果上限由**检索**决定,不是由生成模型决定。**检索不到的东西,再强的模型也答不出来——它只会编。**
:::

::: do
**搭一个最小可用的 RAG,并做三次改进。**

1. 拿 20 篇你的领域文档(技术手册、制度文件都行),用"按标题切分"建库;
2. 准备 20 个问题,人工标出每个问题的"正确来源文档";
3. 测召回率(检索 Top-5 里有没有正确文档);
4. 改进一:加 BM25 混合检索,再测;
5. 改进二:加 reranker,再测;
6. 改进三:换父子切分,再测。

**每一步都记录数字。** 你会发现"换 embedding 模型"的收益远小于"改切分方式"——这个认知能帮你以后少走很多弯路。
:::

::: note
**本章讲检索,第 40 章讲"检索结果怎么塞进 Prompt 才不浪费"。**

一个常见浪费:把 top-10 全文拼进去,占了 9000 token,而真正有用的是第 2、3 篇的某一段。第 40.4 节的"分隔符 + 指令放最后 + 显式定义不确定",配一个好的重排,通常能在同一 token 预算下把准确率拉上去。
:::
