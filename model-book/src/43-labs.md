# 第 43 章　十个实验:从数据到上线走一遍

<!-- part: 第十一部分 · 实战与速查 -->

这一章的八个实验按难度递进,每个都有明确的**验收标准**。做完这八个,你就完整走过了一遍模型开发的全流程。

> **配套代码仓库**:`model-labs/`。每个实验一个目录,有完整的数据、配置、自检脚本和 README。
> 本章给的是片段和思路,仓库里的是能直接 `python xxx.py` 跑起来的项目。
> 建议顺序:**先按本章读懂在做什么 → 去仓库跑一遍 → 回来对答案**。
> 六个实验不需要 GPU,8GB 内存的笔记本就能全部做完。

**准备工作**(所有实验共用):

```bash
$ python -m venv ml && source ml/bin/activate    # Windows: ml\Scripts\activate
$ pip install numpy pandas scikit-learn matplotlib
$ pip install torch --index-url https://download.pytorch.org/whl/cu121
$ pip install lightgbm transformers peft datasets accelerate
$ pip install sentence-transformers faiss-cpu fastapi uvicorn mlflow
```

**硬件要求**:实验 1～4 有 CPU 就能做;5～6 建议有 GPU(或 Colab);7～8 用 CPU + 小模型即可。

---

## 实验一:从脏数据到能训的表

**目标**:走完"数据体检 → 清洗 → 特征 → 划分"全流程,并量化每一步的影响。

**数据**:Kaggle 的 Titanic 或任意带缺失值的表格数据。

**步骤**:

```python
import pandas as pd, numpy as np
from sklearn.model_selection import train_test_split

df = pd.read_csv("train.csv")

# 1) 体检报告
def health_check(df):
    print(f"行数 {len(df)}, 列数 {df.shape[1]}")
    print("\n缺失率 top5:")
    print(df.isna().mean().sort_values(ascending=False).head())
    print("\n类型分布:")
    print(df.dtypes.value_counts())
    print("\n重复行:", df.duplicated().sum())
    print("\n内存:", df.memory_usage(deep=True).sum() / 1e6, "MB")

health_check(df)

# 2) 清洗
df["Age"] = df["Age"].fillna(df["Age"].median())
df["Embarked"] = df["Embarked"].fillna(df["Embarked"].mode()[0])
df = df.drop(columns=["Cabin"])          # 缺失 77%,直接丢

# 3) 特征
df["FamilySize"] = df["SibSp"] + df["Parch"] + 1
df["IsAlone"] = (df["FamilySize"] == 1).astype(int)
df["Fare_log"] = np.log1p(df["Fare"])

# 4) 编码
df = pd.get_dummies(df, columns=["Sex", "Embarked"], drop_first=True)

# 5) 划分(分层)
feats = [c for c in df.columns if c not in ["PassengerId", "Name", "Ticket", "Survived"]]
Xtr, Xte, ytr, yte = train_test_split(
    df[feats], df["Survived"], test_size=0.2, stratify=df["Survived"], random_state=42)
```

**验收标准**:

1. 能说出这份数据有几个字段缺失超过 50%,为什么丢;
2. 训练集和测试集的正例比例差异 < 1%;
3. 用逻辑回归跑出 AUC > 0.75(合成数据)或 > 0.80(Titanic);
4. 内存占用比原始降低(通过 `category` 和 `downcast`)。

**要思考的问题**:`Name` 字段看起来没用,但它包含"称谓"(Mr/Mrs/Miss),这个信息有价值吗?试着提取出来,看 AUC 变化。

---

## 实验二:过拟合与正则化

**目标**:亲手制造过拟合,再用三种手段解决,观察指标变化。

**数据**:用 `sklearn.datasets.make_classification`,`n_samples=200, n_features=100`(样本少、特征多,必然过拟合)。

```python
from sklearn.datasets import make_classification
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import roc_auc_score

X, y = make_classification(n_samples=200, n_features=100,
                           n_informative=10, random_state=0)
Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=0.3, random_state=0)

def evaluate(**kwargs):
    m = RandomForestClassifier(random_state=0, **kwargs).fit(Xtr, ytr)
    tr = roc_auc_score(ytr, m.predict_proba(Xtr)[:, 1])
    te = roc_auc_score(yte, m.predict_proba(Xte)[:, 1])
    print(f"{kwargs}  训练 {tr:.3f}  测试 {te:.3f}  差距 {tr-te:.3f}")

# ① 不加限制:必然过拟合
evaluate(n_estimators=200)

# ② 限制深度
evaluate(n_estimators=200, max_depth=5)

# ③ 限制叶子样本数
evaluate(n_estimators=200, min_samples_leaf=10)

# ④ 减少特征
evaluate(n_estimators=200, max_features=0.3)
```

**验收标准**:

1. 不加限制时,训练 AUC > 0.99,测试 AUC < 0.75(差距 > 0.25);
2. 加上限制后,差距缩小到 0.05 以内;
3. 能解释"为什么 `min_samples_leaf` 比 `max_depth` 更有效"(提示:它直接限制了叶子能记住的样本数)。

**要思考的问题**:如果测试 AUC 反而下降了(欠拟合),说明限制过头了。怎么找到"刚刚好"的点?用交叉验证。

---

## 实验三:手写反向传播

**目标**:不用 autograd,手推两层网络,在 MNIST 上跑到 95%。

```python
import numpy as np
from sklearn.datasets import fetch_openml

X, y = fetch_openml("mnist_784", version=1, return_X_y=True, as_frame=False)
X = X.astype("float32") / 255.0
Xtr, Xte, ytr, yte = X[:60000], X[60000:], y[:60000].astype(int), y[60000:].astype(int)

def init(d_in=784, h=256, d_out=10):
    return {
        "W1": np.random.randn(d_in, h) * np.sqrt(2/d_in),
        "b1": np.zeros(h),
        "W2": np.random.randn(h, d_out) * np.sqrt(2/h),
        "b2": np.zeros(d_out),
    }

def forward(p, X):
    z1 = X @ p["W1"] + p["b1"]
    h = np.maximum(0, z1)
    z2 = h @ p["W2"] + p["b2"]
    z2 -= z2.max(1, keepdims=True)
    e = np.exp(z2)
    return e / e.sum(1, keepdims=True), (z1, h)

def step(p, X, y, lr=0.1):
    n = len(X)
    prob, (z1, h) = forward(p, X)
    loss = -np.log(prob[np.arange(n), y] + 1e-9).mean()

    dz2 = prob.copy(); dz2[np.arange(n), y] -= 1; dz2 /= n
    dW2 = h.T @ dz2; db2 = dz2.sum(0)
    dz1 = (dz2 @ p["W2"].T) * (z1 > 0)
    dW1 = X.T @ dz1; db1 = dz1.sum(0)

    for k, g in [("W1", dW1), ("b1", db1), ("W2", dW2), ("b2", db2)]:
        p[k] -= lr * g
    return loss

p = init()
for ep in range(20):
    idx = np.random.permutation(len(Xtr))
    for i in range(0, len(Xtr), 128):
        b = idx[i:i+128]
        loss = step(p, Xtr[b], ytr[b])
    prob, _ = forward(p, Xte)
    acc = (prob.argmax(1) == yte).mean()
    print(f"epoch {ep}  loss {loss:.4f}  test_acc {acc:.4f}")
```

**验收标准**:

1. 默认配置(sklearn 内置 digits,8×8,1797 张)测试准确率 > 90%;加 `--mnist` 换 6 万张可到 95% 以上;
2. 把初始化改成全 0,确认完全学不动(准确率停在 10%);
3. 把 ReLU 换成 sigmoid,观察收敛慢多少;
4. 学习率设成 10,确认 loss 变 NaN。

**要思考的问题**:为什么 `z2 -= z2.max()` 这一行不能省?试着去掉,看会不会溢出。

---

## 实验四:PyTorch 训练循环的五个 bug

**目标**:故意制造 bug,观察现象,建立"症状 → 原因"的直觉。

在一个能跑通的 MNIST 脚本上,依次做以下改动:

| # | 改动 | 预期现象 | 原因 |
|---|---|---|---|
| 1 | 删掉 `optimizer.zero_grad()` | loss 震荡/发散 | 梯度累加 |
| 2 | 验证时忘了 `model.eval()` | 指标偏低且抖动 | dropout 还在生效 |
| 3 | 分类头前加 `nn.Softmax()` | loss 几乎不动 | 做了两次 softmax |
| 4 | `lr = 10` | loss 变 NaN | 步子太大 |
| 5 | 把 `loss` 而非 `loss.item()` 存进 list | 显存持续增长 | 计算图没释放 |

**验收标准**:

1. 每个 bug 都能复现出预期现象;
2. 能写出"如何从现象反推原因"的判断逻辑;
3. 修复后,准确率回到正常水平(> 97%)。

**要思考的问题**:第 3 个 bug 为什么"loss 几乎不动"而不是报错?因为 softmax 之后再算交叉熵,数学上仍然成立,只是梯度被压得极小。

---

## 实验五:LoRA 微调一个小模型

**目标**:用 200 条数据,让通用模型学会你的领域问答。

```python
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, TrainingArguments
from peft import LoraConfig, get_peft_model
from trl import SFTTrainer
from datasets import Dataset

name = "Qwen/Qwen2.5-1.5B-Instruct"
tok = AutoTokenizer.from_pretrained(name)
model = AutoModelForCausalLM.from_pretrained(name, torch_dtype=torch.bfloat16, device_map="auto")

lora = LoraConfig(
    r=16, lora_alpha=32, lora_dropout=0.05,
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
    task_type="CAUSAL_LM",
)
model = get_peft_model(model, lora)
model.print_trainable_parameters()

# 数据:200 条 instruction/input/output
import json
samples = [json.loads(l) for l in open("my_data.jsonl", encoding="utf-8")]

def to_text(s):
    msgs = [
        {"role": "system", "content": "你是一个运维专家,回答简洁准确。"},
        {"role": "user", "content": s["instruction"] + ("\n" + s["input"] if s.get("input") else "")},
        {"role": "assistant", "content": s["output"]},
    ]
    return tok.apply_chat_template(msgs, tokenize=False)

ds = Dataset.from_list([{"text": to_text(s)} for s in samples])

args = TrainingArguments(
    output_dir="out/lora", num_train_epochs=3,
    per_device_train_batch_size=2, gradient_accumulation_steps=8,
    learning_rate=2e-4, lr_scheduler_type="cosine", warmup_ratio=0.03,
    bf16=True, logging_steps=10, save_strategy="epoch",
    gradient_checkpointing=True, report_to="none",
)

trainer = SFTTrainer(model=model, args=args, train_dataset=ds,
                     dataset_text_field="text", max_seq_length=1024)
trainer.train()
trainer.save_model("out/lora-final")
```

**验收标准**:

1. 可训练参数占比 < 1%;
2. 训练 loss 从 ~2.0 降到 ~0.8;
3. 在 50 条测试集上,微调后比微调前的"格式正确率"提升 > 20 个点;
4. 微调后模型仍能正常回答通用问题(没退化)。

**要思考的问题**:如果你的输出全是训练集原句,说明什么?——过拟合,需要减 epoch 或加数据多样性。

---

## 实验六:搭一个 RAG,并量化每步改进

**目标**:从零搭 RAG,并用召回率量化每一步优化的收益。

```python
from sentence_transformers import SentenceTransformer, CrossEncoder
import faiss, numpy as np

# 1) 建库
docs = [open(f"docs/{f}", encoding="utf-8").read() for f in os.listdir("docs")]
chunks = []
for d in docs:
    chunks += semantic_chunks(d, max_len=500)     # 用第 28 章的切分函数

embed = SentenceTransformer("BAAI/bge-m3")
vecs = embed.encode(chunks, normalize_embeddings=True, batch_size=32)
index = faiss.IndexFlatIP(vecs.shape[1])
index.add(vecs.astype("float32"))

# 2) 检索
def retrieve(q, k=20):
    qv = embed.encode(["为这个句子生成表示以用于检索相关文章:" + q],
                      normalize_embeddings=True).astype("float32")
    _, idx = index.search(qv, k)
    return [chunks[i] for i in idx[0]]

# 3) 评估召回率
def recall_at_k(questions, gold_docs, k=5):
    hit = 0
    for q, gold in zip(questions, gold_docs):
        got = retrieve(q, k)
        if any(g[:50] in c for c in got for g in gold):
            hit += 1
    return hit / len(questions)
```

**四轮改进,每轮记录召回率:**

| 轮次 | 改动 | 实测 recall@3(21 篇语料) |
|---|---|---|
| ① | 固定长度切分 + 向量检索 | 0.879 |
| ② | 按标题切分 | 0.970 |
| ③ | + rerank | 0.970 |
| ④ | + BM25 混合 | **0.939** |

**第 ④ 轮是负收益,这是这个实验最值钱的地方。**

在 21 篇的小语料上,BM25 单独只有 0.939,比 TF-IDF 的 0.970 弱;融合时它把排对的结果挤了下去。
等语料涨到几百篇、问题里开始出现大量精确术语(错误码、命令名),混合检索才会转正。

**"业界最佳实践"在你的数据上可能是有害的。这就是为什么必须先建评测集,再谈优化。**

**验收标准**:

1. 准备 20 个以上问题,人工标注正确答案所在文档,并刻意使用"换一种说法";
2. 四轮都跑出召回率数字;
3. 能解释"为什么切分带来的提升最大"——它决定每个 chunk 是不是一个完整的语义单元,这是检索的地基;
4. 能解释"为什么 BM25 混合在这里是负收益",并说出它什么时候才会转正。

**要思考的问题**:如果基线召回率就很高(> 0.85),说明什么?——你的测试问题太简单,和文档用词太接近。**好的测试集应该包含"换一种说法"的问题。**

---

## 实验七:做一个带工具调用的 Agent

**目标**:实现一个能查监控、能看日志的运维助手,并处理错误。

```python
import json

TOOLS = [
    {"type": "function", "function": {
        "name": "list_services",
        "description": "列出所有服务名称。当你不确定服务名时先调用这个。",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "get_metrics",
        "description": "查询指定服务的监控指标,用于排查性能问题。",
        "parameters": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "服务名"},
                "metric": {"type": "string", "enum": ["cpu", "memory", "qps", "latency_p99", "error_rate"]},
                "minutes": {"type": "integer", "description": "回溯分钟数,默认 30"},
            },
            "required": ["service", "metric"],
        },
    }},
]

SERVICES = {"api-gateway": {"cpu": 45, "memory": 62, "qps": 1200, "latency_p99": 85, "error_rate": 0.2},
            "order-service": {"cpu": 88, "memory": 71, "qps": 340, "latency_p99": 420, "error_rate": 3.1}}

def list_services():
    return {"services": list(SERVICES)}

def get_metrics(service, metric, minutes=30):
    if service not in SERVICES:
        return {"error": "service_not_found",
                "hint": f"服务 {service} 不存在,请先调用 list_services 获取有效名称"}
    return {"service": service, "metric": metric,
            "value": SERVICES[service][metric], "window_minutes": minutes}
```

**验收标准**:

1. 问"order-service 的 CPU 是多少",能正确调用工具并回答;
2. 问"orderservice 的 CPU 是多少"(拼写错),能先调 `list_services` 自查,或至少给出有用的错误提示;
3. 问"帮我重启服务",能明确拒绝(没有这个工具);
4. 有 `max_steps` 限制,不会无限循环。

**要思考的问题**:如果把 `get_metrics` 的 `description` 改成"查询数据",成功率会掉多少?试一下——**工具描述的质量直接决定 Agent 的可靠性。**

---

## 实验八:部署、压测与灰度

**目标**:把模型包成服务,压测,并做一次回滚演练。

```python
# app.py
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import numpy as np, time, pickle

app = FastAPI()
model = None

@app.on_event("startup")
def load():
    global model
    model = pickle.load(open("model.pkl", "rb"))

class Req(BaseModel):
    features: list[float]

@app.post("/predict")
def predict(req: Req):
    if model is None:
        raise HTTPException(503, "not ready")
    x = np.array(req.features, dtype="float32").reshape(1, -1)
    if not np.isfinite(x).all():
        raise HTTPException(400, "bad input")
    return {"score": float(model.predict_proba(x)[0, 1])}

@app.get("/healthz")
def health(): return {"ok": True}

@app.get("/readyz")
def ready():
    if model is None: raise HTTPException(503)
    return {"ok": True}
```

```bash
$ uvicorn app:app --host 0.0.0.0 --port 8000 --workers 4

# 压测
$ pip install locust
$ locust -f loadtest.py --headless -u 50 -r 5 -t 60s --host http://localhost:8000
```

**验收标准**:

1. 压测 QPS > 200,P99 延迟 < 100ms(单机);
2. 模型加载失败时,`/readyz` 返回 503 而 `/healthz` 仍 200;
3. 模拟"新版本错误率翻倍",自动回滚到旧版本;
4. 拔掉模型文件重启,确认服务不会无限重启(探针配置正确)。

**要思考的问题**:如果 P99 是 500ms 但 P50 只有 20ms,可能是什么原因?——通常是少数请求触发了慢路径(大数据量、缓存未命中、GC),要单独分析长尾。

---

## 实验九:三个推理框架压测对比

**目标:亲手验证"框架差距是条件性的"这个论断(第 37 章)。**

```text
准备:一台 4×H100(或 1 张 80G 卡跑 7B),同一个模型,三个框架
  vLLM、SGLang、TGI(有 GPU 都能装)

步骤:
  1. 每个框架起服务,统一用 OpenAI 兼容接口
  2. 用固定 prompt 集(100 条,长度分布和线上一致)
  3. 测四个并发点:1 / 8 / 32 / 128
  4. 每个点跑 60 秒,记录:
       吞吐(tok/s)、TTFT P50/P99、TPOT、显存占用
  5. 做两组负载:
       A 组:prompt 各不相同(通用场景)
       B 组:所有请求共享同一段 2000 token 的 system prompt(Agent/RAG 场景)
  6. 记录每个框架的启动参数(这是可复现的关键)
```

```python
# bench.py —— 只依赖标准库,复制即用
import time, statistics, threading, json
from openai import OpenAI

def bench(base_url, prompts, model, concurrency, seconds=60):
    results, lock = [], threading.Lock()
    stop = time.time() + seconds

    def worker(idx):
        cli = OpenAI(base_url=base_url, api_key="none")
        while time.time() < stop:
            p = prompts[idx % len(prompts)]
            t0 = time.time()
            first = None
            ntok = 0
            stream = cli.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": p}],
                max_tokens=256, temperature=0,
                stream=True,
            )
            for ch in stream:
                d = ch.choices[0].delta.content
                if d:
                    if first is None:
                        first = time.time()
                    ntok += 1
            with lock:
                results.append({
                    "ttft": (first - t0) if first else None,
                    "total": time.time() - t0,
                    "ntok": ntok,
                })

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    [t.start() for t in ts]; [t.join() for t in ts]

    ttft = sorted(r["ttft"] for r in results if r["ttft"])
    total_tok = sum(r["ntok"] for r in results)
    return {
        "concurrency": concurrency,
        "throughput": round(total_tok / seconds, 1),
        "ttft_p50": round(statistics.median(ttft) * 1000, 1),
        "ttft_p99": round(ttft[int(len(ttft) * 0.99)] * 1000, 1),
        "requests": len(results),
    }

if __name__ == "__main__":
    prompts = [json.loads(l)["text"] for l in open("prompts.jsonl", encoding="utf-8")]
    for c in (1, 8, 32, 128):
        print(bench("http://localhost:8000/v1", prompts, "your-model", c))
```

**要观察的三件事:**

```text
① 并发 1 时三个框架的差距,是不是远小于并发 128 时的差距?
   如果是 → 印证"低并发为性能排名付迁移成本不值得"

② B 组(共享前缀)下,SGLang 是不是明显领先?
   差距应该能到 20~30%,这是 RadixAttention 的收益

③ 你的数字和本章表格差多少?
   如果差 30% 以上,先检查:是不是 PCIe 版卡?是不是没开
   chunked prefill?是不是 batch 被框架自己限制了?
```

**交付物:** 一张三框架 × 两负载 × 四并发的表格,以及一句结论:**"在我的场景下,换框架值不值?"**

---

## 实验十:成本核算与优化

**目标:把"一次推理到底花多少钱"算到分,并找出最省的那一刀(第 36、38 章)。**

```text
步骤:
  1. 从线上日志抽 200 条真实请求(含输入、输出、耗时)
  2. 算基线成本:
       token 成本 + 并发效率成本 + 固定成本(机器折旧/月请求数)
  3. 做三个优化,每次只改一处,重算:
       a. 输出长度上限从 512 降到 200
       b. 在 system prompt 里加"请用不超过 3 句话回答"
       c. 把 30% 的高频重复问题走语义缓存
  4. 每一项同时记录"成本变化"和"质量变化"(用 20 条人工抽查)
```

```python
# 成本核算表,填完就清楚钱花在哪
def cost_breakdown(requests, price_in=2.0, price_out=6.0,
                   gpu_cost_month=27000, req_per_month=30000):
    tok_in = sum(r["prompt_tokens"] for r in requests)
    tok_out = sum(r["completion_tokens"] for r in requests)
    api = tok_in / 1e6 * price_in + tok_out / 1e6 * price_out

    # 自建的固定成本摊到每次请求
    fixed = gpu_cost_month / req_per_month

    return {
        "平均输入 token": round(tok_in / len(requests)),
        "平均输出 token": round(tok_out / len(requests)),
        "API 单次成本": round(api / len(requests), 5),
        "固定成本单次": round(fixed, 5),
        "总单次成本": round(api / len(requests) + fixed, 5),
        "固定成本占比": f"{fixed / (api/len(requests) + fixed):.0%}",
    }
```

::: warn
**这个实验最容易得出的结论是:"固定成本占比 80%,优化 token 没用。"**

如果真是这样,**正确动作不是继续压缩 prompt,而是提高 GPU 利用率**——把 QPS 提上去,或把多个小模型合并到一台机器。这也是第 36 章反复讲的:先找瓶颈,再优化。
:::

**交付物:** 一张"优化前 / 三个优化后"的成本-质量对照表,外加一句判断:**我的成本瓶颈在 token,还是在利用率?**

---

## 做完之后

十个实验做完,你应该有一份完整的"作品集":

```text
lab1/   数据清洗脚本 + 体检报告
lab2/   过拟合对比实验 + 曲线图
lab3/   手写反向传播(单文件,可复现)
lab4/   bug 复现记录(症状 → 原因 → 修复)
lab5/   LoRA 微调的模型 + 数据 + 训练日志
lab6/   RAG 系统 + 召回率对比表
lab7/   Agent 实现 + 工具定义
lab8/   推理服务 + 压测报告 + 回滚演练记录
lab9/   三框架压测对比表 + 结论
lab10/  成本核算表 + 优化前后对照
```

**这份作品集比任何证书都有说服力**,因为它证明你走完了全流程,而不只是会调库。
