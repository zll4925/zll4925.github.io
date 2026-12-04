# 第 17 章　大规模数据工程:TB 级语料怎么喂进模型

<!-- part: 第四部分 · 深度学习 -->

前面的数据章节讲的都是"数据该长什么样"。这一章讲"数据太大怎么办"。

数字先摆出来,你才知道量级差异:训练一个 7B 模型,常见语料规模是 **2 万亿 token**。按中文平均 1.5 字/token 算,约 3 万亿字。纯文本存下来约 **6 TB**。如果每条数据都过一遍 Python 的 `for` 循环,即使每条只要 1 毫秒,也要跑 **23 天**。

这一章讲的就是:怎么把这个数字压到几小时,以及在此过程中哪些"看起来正确"的做法其实是错的。

## 17.1 单机能做什么,什么时候必须上集群

先给一张判断表,避免过度设计。

| 数据量 | 工具 | 单次处理耗时 | 建议 |
|---|---|---|---|
| < 1 GB | pandas | 秒级 | 随便写 |
| 1–20 GB | pandas / Polars | 分钟级 | 注意字符串和 object 类型 |
| 20–200 GB | Polars / DuckDB | 十分钟级 | **单机够用,别上集群** |
| 200 GB–2 TB | DuckDB + Parquet | 小时级 | 单机 64 核 + NVMe 能扛 |
| > 2 TB | Spark / Ray | 小时级 | 或分片多机并行 |

**关键认知:2 TB 以内的数据,单机现代硬件完全够用。** 很多团队一上来搭 Spark 集群,花了两个月搭环境,发现单机 DuckDB 跑 40 分钟就完事了。

DuckDB 之所以快,因为它**直接读 Parquet、列式、向量化执行、多线程**,不需要 JVM,不需要数据搬运:

```python
import duckdb

# 读 200 个 Parquet 文件(共 80GB),跑聚合
con = duckdb.connect()
con.execute("SET threads = 32")
con.execute("SET memory_limit = '120GB'")

df = con.execute("""
    SELECT
        date_trunc('month', created_at) AS mon,
        count(*)                        AS n,
        avg(length(text))               AS avg_len,
        sum(CASE WHEN lang = 'zh' THEN 1 ELSE 0 END) AS zh_n
    FROM read_parquet('corpus/*.parquet')
    WHERE created_at >= '2024-01-01'
    GROUP BY 1
    ORDER BY 1
""").fetchdf()
```

同样的查询 pandas 会 OOM,Spark 要起集群,DuckDB 单机 3 分钟。

::: tip
**一句话记住**:数据工程的第一原则是"先看有多大"。**没有 2 TB 就别考虑分布式**,单机工具的上限比你想象的高得多。
:::

## 17.2 流式处理:为什么不能先 load 再处理

这是新手最常犯的错:

```python
# ✗ 致命写法:必须把所有数据读进内存
data = json.load(open("corpus_800GB.json"))    # 直接 OOM

# ✗ 次致命:虽然分文件了,但每个文件全量读入
for f in glob("corpus/*.jsonl"):
    rows = [json.loads(l) for l in open(f)]    # 一个文件 2GB,内存翻倍
    process(rows)
```

正确做法是**逐条流式**,内存占用与数据量无关:

```python
import json, gzip

def stream_jsonl(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                # 关键:坏行要计数,不能静默跳过
                STATS["bad_json"] += 1
                if STATS["bad_json"] <= 10:
                    print(f"[坏行] {path}:{line_no}")
```

处理 800GB 的完整骨架:

```python
import os, json, gzip
from collections import Counter

STATS = Counter()

def process_file(path, out):
    for rec in stream_jsonl(path):
        STATS["seen"] += 1
        text = rec.get("text", "")
        if len(text) < 200:
            STATS["too_short"] += 1
            continue
        if not lang_ok(text):
            STATS["wrong_lang"] += 1
            continue
        cleaned = clean(text)
        out.write(json.dumps({"text": cleaned}, ensure_ascii=False) + "\n")
        STATS["kept"] += 1

# 分片处理,每个产出独立文件,天然可并行
def shard(file_list, shard_id, total_shards):
    mine = [f for i, f in enumerate(sorted(file_list)) if i % total_shards == shard_id]
    with gzip.open(f"out/shard_{shard_id:04d}.jsonl.gz", "wt", encoding="utf-8") as out:
        for p in mine:
            process_file(p, out)

if __name__ == "__main__":
    files = glob_all("raw/")
    rid, n = int(os.environ["SHARD"]), int(os.environ["NSHARD"])
    shard(files, rid, n)
```

这个骨架的三个要点:

1. **按文件分片**(`i % total_shards == shard_id`),不是按行分片。按行分片需要先扫一遍数行数,多花一次全量 I/O。
2. **每个分片独立输出文件**,天然可并行,失败只影响一个分片。
3. **`STATS` 覆盖全流程**,最后汇总才知道"到底丢了多少、为什么丢"。

```bash
# 32 核机器,起 32 个进程(IO 密集可以更多)
seq 0 31 | xargs -P 32 -I{} sh -c 'SHARD={} NSHARD=32 python process.py'
```

## 17.3 去重:MinHash + LSH,而不是 hash 比对

第 5 章讲了"三种重复",这里讲**怎么在 TB 级数据上做到**。

精确去重很简单:算 `md5(全文)`,放进 set。但语料里的重复绝大多数是**近似重复**——同一篇新闻被 200 个站转载,加了不同的广告、改了标题、删了一段。md5 完全认不出来。

朴素做法两两比对是 O(n²),10 亿条之间比是 5×10¹⁷ 次,永远跑不完。**MinHash + LSH 把这个降到 O(n)。**

### 原理:用"签名"代替"全文"

MinHash 的想法很巧:

```text
① 把文档切成 5-gram 的集合(字符级或词级)
   "今天天气很好" → {"今天天气很", "天天气很好"}

② 用 k 个不同的 hash 函数,每个算出集合里的最小值
   得到 k 维签名(k=128 或 256)

③ 数学性质:P(两个文档某一位签名相同) == Jaccard 相似度
   所以签名相同位数 / k  ≈  Jaccard 相似度
```

于是"比较两份 10KB 文本"变成"比较两个 256 维的 int 数组"。而且可以**分桶**:

```text
LSH 分桶(b=16 个 band,每个 band r=16 行):
  签名矩阵 256 行 × N 列
  切成 16 个 band,每个 band 把 16 行拼成元组,做哈希
  只要有一个 band 相同的两篇文档,就进入候选对

  概率分析:
    相似度 0.8 的文档 → 被检出概率 1-(1-0.8^16)^16 ≈ 0.999
    相似度 0.5 的文档 → 被检出概率 1-(1-0.5^16)^16 ≈ 0.0005
  → 天然形成一个"只抓高相似"的过滤器
```

### 实现在手

```python
from datasketch import MinHash, MinHashLSH
import re

def tokenize(text):
    # 字符 5-gram,对中文效果好;英文可考虑词级 + 字符级混合
    text = re.sub(r"\s+", " ", text)
    return [text[i:i+5] for i in range(len(text) - 4)]

def make_minhash(text, num_perm=128):
    m = MinHash(num_perm=num_perm)
    for tok in tokenize(text):
        m.update(tok.encode("utf-8"))
    return m

# 建索引并去重
lsh = MinHashLSH(threshold=0.8, num_perm=128)
kept = []

for i, rec in enumerate(stream_jsonl("corpus.jsonl")):
    m = make_minhash(rec["text"])
    dup = lsh.query(m)
    if dup:
        STATS["dup"] += 1
        continue
    lsh.insert(str(i), m)
    kept.append(rec)
```

### 生产规模的写法

`datasketch` 是纯 Python,单机处理 TB 级太慢。生产上有两条路:

```python
# 路线 A:Spark + MinHashLSH(百万级到十亿级)
from pyspark.ml.feature import MinHashLSH, NGram
from pyspark.ml import Pipeline

ngram = NGram(n=5, inputCol="text", outputCol="ngrams")
minhash = MinHashLSH(inputCol="ngrams", outputCol="hashes", numHashTables=16)

model = Pipeline(stages=[ngram, minhash]).fit(df)
similar = model.stages[-1].approxSimilarityJoin(model.transform(df), model.transform(df), 0.8)
dups = similar.filter("datasetA.id < datasetB.id").select("datasetA.id")

# 路线 B:只用一个 hash 函数近似(更糙但快 100 倍)
# 用 xxhash 对 5-gram 集合算 128 个最小值,自己实现 LSH
```

::: warn
**去重必须在训练集/测试集划分之前做,而且跨集合做。**

最常见的泄漏:训练集内部去了重,但测试集里有同一篇文章的转载版本。模型在测试集上表现极好,上线就崩。**正确顺序:先全量去重 → 再划分。**

另一个隐蔽问题:**去重过度也会掉点。** 有些团队把阈值设到 0.7,把"同一主题的不同报道"也合并了,导致样本多样性大幅下降。LLM 训练语料通常用 **0.8~0.9**,而且会保留一定比例的重复(重复能强化记忆,但超过某个比例会导致 verbatim memorization)。
:::

## 17.4 Tokenize:预处理阶段最大的瓶颈

模型训练要的是 token id 序列。把 6TB 文本全部 tokenize 一遍,是最容易低估预算的一步。

先看性能差异:

```python
from transformers import AutoTokenizer
import time

tok = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-7B")

texts = ["北京大学的研究团队在今天发布了一项新成果。" * 20] * 1000

# ① 逐条调用(最慢)
t0 = time.time()
for t in texts:
    tok(t, add_special_tokens=False)
print(f"逐条:      {time.time()-t0:.2f}s")

# ② 批量调用(快 3~5 倍)
t0 = time.time()
tok(texts, add_special_tokens=False)
print(f"批量:      {time.time()-t0:.2f}s")
```

单条 200 字的中文,`tok()` 一次约 0.3~1 ms。6TB 文本按每 200 字算,是 300 亿条 → **3000 亿毫秒 = 9.5 年**。即使 32 进程并行也还是三个月。

三个必须做的优化:

### ① 用 Rust 实现的分词器

```python
# tokenizers(HF)的底层就是 Rust,别用 Python 版本
from tokenizers import Tokenizer

tk = Tokenizer.from_file("tokenizer.json")
tk.enable_truncation(max_length=4096)

# 批量 + 多线程(注意:tokenizers 自己有线程池)
encoded = tk.encode_batch(texts)
tokens = [e.ids for e in encoded]
```

HF `tokenizers` 库单核可达 **1~2 MB/s**,32 核并行 = 30~60 MB/s。6TB / 40MB/s ≈ **42 小时**。这才是可接受的数字。

### ② 提前把分词器换成 fast 版本

```python
tok = AutoTokenizer.from_pretrained("...", use_fast=True)
print(type(tok))          # PreTrainedTokenizerFast ← 对
# 如果是 PreTrainedTokenizer(慢版本),检查是否缺 tokenizer.json
```

`use_fast=False` 在某些老模型上会被迫使用,速度差 **10~50 倍**。这是一个纯配置问题,却能决定整个预训练流程是 2 天还是 2 个月。

### ③ 输出格式:别用 JSON

```python
# ✗ 每条一个 JSON,解析开销大,体积膨胀 3 倍
{"ids": [1234, 5678, ...], "text": "..."}

# ✗ 存 Python pickle,不通用且不安全

# ✓ 定长 dtype 的二进制,numpy 直接 mmap
import numpy as np

ids = np.array(all_ids, dtype=np.uint32)     # uint32 够用(V<2^32)
ids.tofile("tokens.bin")

# 训练时直接 mmap,零拷贝
train_ids = np.memmap("tokens.bin", dtype=np.uint32, mode="r")
batch = train_ids[i : i + n_ctx + 1]
```

nanoGPT 就是这个方案。一个 10B token 的语料是 40 GB,mmap 之后训练时按需读页,内存占用极小,还能被操作系统页面缓存加速——比任何 Python 数据加载器都快。

## 17.5 打包(packing):把短样本拼成长序列

预训练时要把序列凑到固定长度(比如 4096)。若按样本原始长度喂,大量样本只有 200 token,batch 里大部分位置是 padding,**算力利用率可能只有 20%**。

**packing 的做法:把多个短样本首尾相接,填满 4096,用注意力掩码隔开。**

```text
未 packing(batch=4, 每样本平均 800 token):
  [800][pad 3296]
  [800][pad 3296]
  [800][pad 3296]
  [800][pad 3296]
  → 有效算力 19.5%

packing 后:
  [===== 4096 token,内含 5 个文档边界 =====]
  [===== 4096 token,内含 6 个文档边界 =====]
  [===== 4096 token,内含 4 个文档边界 =====]
  [===== 4096 token,内含 5 个文档边界 =====]
  → 有效算力 100%(代价:要做块对角注意力掩码)
```

```python
def pack_sequences(stream, max_len=4096):
    """把文档流打包成定长序列,返回 ids 和文档边界位置"""
    buf, bounds = [], []
    for doc_ids in stream:
        if len(buf) + len(doc_ids) > max_len:
            # 填满当前序列再开新的
            buf = buf[:max_len]
            yield buf, bounds
            buf, bounds = [], []
        bounds.append(len(buf))
        buf.extend(doc_ids)
    if buf:
        yield buf, bounds


# 训练时的块对角注意力掩码
def packed_attn_mask(seq_len, bounds, device):
    """同一文档内可见,跨文档不可见"""
    doc_id = torch.zeros(seq_len, dtype=torch.long)
    for i, b in enumerate(bounds):
        doc_id[b:] = i
    same_doc = doc_id[:, None] == doc_id[None, :]
    causal = torch.tril(torch.ones(seq_len, seq_len, dtype=torch.bool))
    return (same_doc & causal).to(device)
```

::: warn
**packing 做错会静默掉点,这比报错更可怕。**

最常见的错:**忘了做文档间隔离**,让模型看到"上一篇文章的结尾 → 下一篇的开头"这种无意义连接。模型会学到一个错误规律——"文本突然跳到另一个话题"是正常的。这个错误在 loss 曲线上完全看不出来(loss 反而更低,因为它多了上下文),只有下游评测才暴露。

第二个错:**`attention_mask` 传了但没用**。HF 的 `attention_mask` 语义是"忽略 padding",**不是"块对角隔离"**。要实现文档隔离,必须自己构造二维 mask 并传给 `attn_mask` 参数,或使用 `position_ids` 重置。
:::

另一个选择是 **`best-fit packing`**:用贪心算法把文档填到最接近 4096,减少浪费。实测比顺序拼接的浪费率能从 15% 降到 3%。

## 17.6 质量过滤:决定语料成败的一步

语料里 60%~80% 是垃圾——导航栏、免责声明、SEO 堆砌、机器翻译腔、重复模板。**过滤掉什么,直接决定模型的天花板。**

三种主流方法,各有适用场景:

### ① 规则过滤:便宜、可控、召回高

```python
import re

def rule_score(text):
    """返回 (是否保留, 命中的规则列表)"""
    bad = []
    n = len(text)
    if n == 0:
        return False, ["empty"]

    # 平均行长过短 → 多为网页导航、目录
    lines = text.split("\n")
    if sum(len(l) for l in lines) / max(len(lines), 1) < 30:
        bad.append("short_lines")

    # 符号/数字占比过高 → 代码、表格、乱码
    sym = sum(1 for c in text if not c.isalnum() and not c.isspace())
    if sym / n > 0.3:
        bad.append("high_symbol")

    # 重复 n-gram 过多 → 模板页、爬虫死循环
    words = text.split()
    if len(words) > 100:
        grams = [tuple(words[i:i+5]) for i in range(len(words)-4)]
        uniq = len(set(grams)) / len(grams)
        if uniq < 0.6:
            bad.append("low_diversity")

    # 常见垃圾特征
    for pat, tag in [
        (r"(关注我们|点击查看|版权声明|版权所有|免责声明)", "boilerplate"),
        (r"(登录|注册|购物车|加入会员)", "nav_ui"),
        (r"(\.{6,}|-{10,}|={10,})", "separator"),
    ]:
        if re.search(pat, text):
            bad.append(tag)

    return len(bad) == 0, bad
```

规则过滤的优点是**可解释**——每条被丢弃的数据都能说出为什么。缺点是写不全,新出现的垃圾形态要补规则。

### ② 困惑度过滤:用一个小模型判断"像不像人话"

```python
import torch
from transformers import AutoTokenizer, AutoModelForCausalLM

ref_tok = AutoTokenizer.from_pretrained("gpt2")
ref_model = AutoModelForCausalLM.from_pretrained("gpt2").cuda().eval()

@torch.no_grad()
def perplexity(text, max_len=512):
    """用参考模型算困惑度。越像人话,困惑度越低"""
    ids = ref_tok(text, return_tensors="pt", truncation=True,
                  max_length=max_len).input_ids.cuda()
    if ids.size(1) < 10:
        return float("inf")
    loss = ref_model(ids, labels=ids).loss
    return torch.exp(loss).item()


# 经验阈值:GPT-2 上中文正常文本约 20~80,
# 机器翻译腔 > 150,乱码 > 500
def ppl_filter(texts):
    return [t for t in texts if perplexity(t) < 200]
```

这条规则来自 CCNet(Gopher 论文里用过类似方法)。**核心洞察:高质量文本有"可预测的结构",垃圾文本不可预测。**

但有个反直觉的坑:

::: warn
**困惑度过滤会系统性歧视特定领域。** 用一个在通用网页上训练的模型去算,法律条文、医学文献、数学推导的困惑度天然偏高——它们的用词和句式本来就不"像普通网页"。一刀切设阈值 200,会把整个专业语料砍掉。

正确做法:**分领域设阈值**,或者用**相对排序**而不是绝对阈值——每个领域内取困惑度最低的 70%,而不是全局卡一个数。

更隐蔽的问题:**用目标模型自己的分词器算困惑度会自我强化**。如果分词器在小语料上训练得好,它会觉得自己的语料困惑度低,形成正反馈。用独立的参考模型。
:::

### ③ 分类器打分:效果最好,成本最高

```python
# 用一个小模型对"高质量"打二分类分
from transformers import AutoModelForSequenceClassification

clf = AutoModelForSequenceClassification.from_pretrained("quality-clf").cuda().eval()

@torch.no_grad()
def quality_score(texts, bs=64):
    scores = []
    for i in range(0, len(texts), bs):
        batch = texts[i:i+bs]
        inp = clf_tok(batch, padding=True, truncation=True,
                      max_length=512, return_tensors="pt").to("cuda")
        logits = clf(**inp).logits
        scores.extend(torch.softmax(logits, -1)[:, 1].cpu().tolist())
    return scores
```

分类器怎么来?**用大模型给一批样本打分,再用这些分数蒸馏出一个小分类器**。这个思路在 FineWeb-Edu 里被验证有效——用 Llama-3-70B 给 45 万个网页打"教育价值"分,训出一个轻量分类器,再拿它过滤 15 万亿 token。**推理成本从"每条过 70B"降到"每条过 0.1B",快了 700 倍。**

三种方法怎么选:

| 方法 | 成本 | 可解释 | 效果 | 什么时候用 |
|---|---|---|---|---|
| 规则 | 极低(CPU 即可) | 高 | 中 | 永远先用,过滤明显的垃圾 |
| 困惑度 | 低(GPT-2 级别) | 中 | 中 | 有明确"语言质量"诉求 |
| 分类器 | 中 | 低 | 高 | 追求效果上限 |

**实践顺序永远是:规则 → 困惑度 → 分类器。** 前面两步滤掉的东西,后面不用再算,能省 60% 的成本。

## 17.7 增广:数据不够时的四种手段

数据量上不去,或者某类样本太少,就要增广。文本增广比图像难得多——改一个词可能就改变了语义。

| 方法 | 做法 | 适用 | 风险 |
|---|---|---|---|
| **回译** | 中→英→中,或用 paraphrase 模型 | 分类、相似度 | 数字和专有名词会变,标签可能失效 |
| **同义替换** | 用词向量近邻替换 | 鲁棒性增强 | 破坏专业术语,"浮点"换"漂浮" |
| **大模型改写** | 让它换个说法重写 | 指令微调、风格迁移 | 会引入幻觉和偏差,必须过滤 |
| **拼接/混切** | 把两个样本的前后拼接 | 预训练、长文本 | 逻辑断裂,标签无法继承 |

```python
# 回译的一个坑:数字和实体
def safe_backtranslate(text, en_model, zh_model):
    en = en_model(text)
    back = zh_model(en)
    # 比对原文和回译里的数字,不一致就丢弃
    if set(re.findall(r"\d+", text)) != set(re.findall(r"\d+", back)):
        return None
    return back
```

::: warn
**增广在预训练里几乎没用,在微调里很有用。**

预训练已经看过万亿 token,几千条增广数据毫无意义。但微调阶段只有几百到几万条,增广能显著提升泛化——尤其是分类任务。

还有一个反直觉结论:**增广对"鲁棒性"的提升大于对"准确率"的提升。** 如果你在测试集上评估,增广可能看不出效果;但真上线后,用户输入千奇百怪,增广过的模型明显更稳。
:::

## 17.8 数据流水线的端到端编排

把上面这些串起来,一个完整的语料生产流水线:

```text
raw/                     原始数据(HTML、PDF、JSONL 混杂)
  │ ① 抽取      去掉 HTML 标签、PDF 转文字
  ▼
extracted/               纯文本,保留元数据(url、时间、来源)
  │ ② 语言识别   fasttext 分类,阈值 0.65
  ▼
lang_filtered/           
  │ ③ 质量过滤   困惑度过滤 / 规则过滤 / 分类器打分
  ▼
quality_filtered/        通常只留下 20%~40%
  │ ④ 去重       MinHash-LSH(在全部数据上做,含测试集)
  ▼
deduped/                 
  │ ⑤ 敏感过滤   PII 脱敏、违法内容过滤
  ▼
clean/                   最终语料,→ 数据卡
  │ ⑥ tokenize   多进程 + Rust tokenizer
  ▼
tokens/                  .bin 分片
  │ ⑦ packing
  ▼
packed/                  训练可直接 mmap
```

每一步都要产出**统计报表**:进多少、出多少、丢多少、按什么规则丢。

```python
REPORT = {
    "step": "quality_filter",
    "input": 1_284_390_221,
    "output": 412_887_003,
    "dropped": {
        "too_short": 391_002_884,
        "low_ppl": 302_441_120,
        "too_many_repeat": 178_059_214,
    },
    "elapsed_sec": 8421,
}
```

**这张报表比流水线本身更有价值。** 当模型效果不达预期时,你唯一能追溯的就是"到底喂了什么进去"。没有这个报表,一切讨论都是猜。

::: tip
**一句话记住**:数据流水线的价值不在"跑得快",在"每一步都能解释"。**能说出"我丢了 68% 的数据,因为其中 23% 太短、18% 困惑度过高、13% 是重复",你才真正掌握了语料。**
:::

## 17.7 本章小结

```text
1. 2 TB 以内单机就够。DuckDB + Parquet 是 2020 年代最被低估的组合,
   别动不动上 Spark。

2. 一切处理都要流式,内存占用与数据量无关。按文件分片而非按行,
   每个分片独立输出。

3. 近似去重用 MinHash + LSH:签名代替全文,分桶避免 O(n²)。
   阈值 0.8~0.9,必须在划分训练测试集之前做。

4. Tokenize 是隐藏的最大瓶颈。必须用 use_fast=True 的 Rust 分词器
   加批量调用,输出用 numpy memmap 二进制而非 JSON。

5. Packing 把算力利用率从 20% 提到 100%,但必须做块对角注意力掩码。
   漏做会静默掉点,loss 曲线看不出异常。

6. 每一步都要有出入对账的统计报表。这是后期排查效果问题的唯一线索。
```

下一章换个模态:前面所有内容都在处理文本,而真实世界的数据是图像、音频、视频。多模态模型怎么把"图"和"文"对齐到同一个空间,这里有一套完全不同的方法。
