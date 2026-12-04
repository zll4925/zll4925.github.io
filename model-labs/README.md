# model-labs · 模型开发八个实验

配套《AI 模型开发深度手册》的可运行代码。书里讲原理，这里让你亲手把它跑出来、把它搞坏、再修好。

**八个实验都能跑，其中六个不需要 GPU**。实验 5～7 需要 GPU 或较多时间，但代码、数据、配置都是完整的，可以直接拿到 Colab 上跑。

---

## 快速开始

```bash
git clone <this-repo> && cd model-labs

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -r requirements.txt
python 00-setup/check-env.py       # 告诉你这台机器能跑哪几个实验
```

`check-env.py` 会打印 Python 版本、核心库、GPU 显存，并直接告诉你每个实验能不能跑。先跑它，能省掉后面一半的报错。

---

## 八个实验

| # | 目录 | 你会做什么 | 关键产出 | 需要 GPU |
|---|---|---|---|---|
| 1 | `lab1-data/` | 从脏数据到能训的表，量化每一步清洗的收益 | 逐步 AUC 对比、体检报告、内存优化 | 否 |
| 2 | `lab2-overfit/` | 亲手制造过拟合，再看每种正则化治好了什么 | 训练/测试差距表、树结构拆解、学习曲线 | 否 |
| 3 | `lab3-backprop/` | 不用 autograd，手推两层网络的反向传播 | 梯度数值校验（相对误差 1e-9）| 否 |
| 4 | `lab4-bugs/` | 复现五个训练 bug，建立「症状 → 原因」直觉 | 六种情况的对比表（纯 numpy，无需 torch）| 否 |
| 5 | `lab5-lora/` | 用 20 条领域数据做 LoRA 微调 | 数据体检、label mask 比例、格式评测 | 是 |
| 6 | `lab6-rag/` | 从零搭 RAG 检索，量化每步改进 | 四轮 recall 对比、失败分析 | 否 |
| 7 | `lab7-agent/` | 做一个能查监控、会拒绝越权的 Agent | 四个验收场景、工具描述质量对比 | 否 |
| 8 | `lab8-serving/` | 部署、压测、灰度回滚 | QPS/分位延迟、Docker 镜像、健康检查 | 否 |

---

## 每个实验怎么跑

### 实验一 · 数据清洗

```bash
python lab1-data/pipeline.py
python lab1-data/pipeline.py --keep-leak    # 保留泄漏列，看 AUC 怎么虚高到 1.0
```

会输出四步的 AUC 对比（原始 → 去重丢列 → 填充截尾 → 衍生特征），以及一份内存优化报告。

**验收**：AUC > 0.75；内存下降 60% 以上；能解释 `cancel_reason` 为什么必须丢。

### 实验二 · 过拟合

```bash
python lab2-overfit/overfit.py
python lab2-overfit/overfit.py --plot       # 额外输出学习曲线 PNG
```

**验收**：能说清「差距为什么缩小」和「测试分数为什么没大涨」是两件不同的事——后者是标签噪声（不可约误差），换任何模型都下不去。

### 实验三 · 手写反向传播

```bash
python lab3-backprop/bp_numpy.py                # 正常训练，准确率 ~92%
python lab3-backprop/bp_numpy.py --gradcheck    # 数值梯度校验
python lab3-backprop/bp_numpy.py --init zero    # 全 0 初始化 → 停在 10%
python lab3-backprop/bp_numpy.py --lr 10        # 大学习率 → 卡死或 NaN
python lab3-backprop/bp_numpy.py --no-max-sub   # 不减去最大值 → exp 溢出
```

**验收**：梯度校验相对误差 < 1e-4；四个失败模式都能复现并解释。

> 默认用 sklearn 内置的 8×8 手写数字（零下载，几秒跑完）。想上 95% 加 `--mnist`，会下载 6 万张，CPU 上约几分钟。

### 实验四 · 五个训练 bug

```bash
python lab4-bugs/bugs_numpy.py                 # 正常基线（准确率 94%）
python lab4-bugs/bugs_numpy.py --bug all       # 六种情况一张表
python lab4-bugs/bugs_numpy.py --bug keep-graph
```

纯 numpy 实现，**不需要装 torch**。五个 bug 分别是不清零梯度、验证没关 dropout、双重 softmax、学习率过大、保存了未释放的激活。

有 GPU 想看 torch 版本（与书里代码一致）：`python lab4-bugs/train_ok.py`。

**验收**：只凭现象就能判断是哪个 bug，而不是靠猜。

### 实验五 · LoRA 微调

```bash
python lab5-lora/prepare_data.py                     # 数据体检（无需 GPU）
python lab5-lora/train_lora.py --dry-run             # 校验配置
python lab5-lora/train_lora.py                       # 真正训练（需要 GPU）
python lab5-lora/eval_format.py --pred before.jsonl --pred2 after.jsonl --ref data/val.jsonl
```

`data/sample.jsonl` 里有 20 条运维领域问答。把它换成你自己的数据，就是一次真实的领域微调。

**验收**：可训练参数 < 1%；loss 从 ~2.0 降到 ~0.8；格式正确率提升 20 个点以上。

> 显存不够就改 `lora_config.yaml` 里的 `base_model` 为 `Qwen/Qwen2.5-0.5B-Instruct`。

### 实验六 · RAG 检索

```bash
python lab6-rag/eval_recall.py           # 四轮对比，默认 recall@3
python lab6-rag/eval_recall.py --k 1     # 更严格
```

21 篇运维文档、33 个「换一种说法」的问题。四轮改进全部用 numpy 实现，不装 faiss 也能跑。

**验收**：四轮都有数字；能解释切分为什么收益最大；能解释 BM25 混合在这里为什么是负收益（以及它什么时候会转正）。

### 实验七 · Agent

```bash
python lab7-agent/agent.py                              # 跑四个验收场景
python lab7-agent/agent.py -q "order-service 的 CPU 是多少"
python lab7-agent/agent.py --backend openai             # 接真实模型
```

`mock` 后端用规则模拟决策，离线可跑，用来验证 Agent 的骨架（工具选择、错误处理、步数上限、越权拒绝）。换成 `openai` 就是真实模型，代码路径完全一样。

**验收**：四个场景全过；能说清「权限边界靠工具清单，不靠 prompt 里的叮嘱」。

### 实验八 · 部署与压测

```bash
python lab8-serving/train_and_dump.py
cd lab8-serving && uvicorn app:app --port 8000
python lab8-serving/loadtest.py -n 2000 -c 20

# 容器化
docker build -t churn-svc:0.1 lab8-serving/
docker run -p 8000:8000 churn-svc:0.1
```

**验收**：`/readyz` 在模型缺失时返回 503 而 `/healthz` 仍 200；压测能看出吞吐上限；能解释 P99 是 P50 的几倍意味着什么。

---

## 目录结构

```
model-labs/
├── _common.py              公共工具：着色、依赖检查、合成数据（各实验共用）
├── requirements.txt
├── 00-setup/check-env.py   环境自检：告诉你哪个实验能跑
├── lab1-data/              数据清洗    → pipeline.py
├── lab2-overfit/           过拟合      → overfit.py
├── lab3-backprop/          反向传播    → bp_numpy.py
├── lab4-bugs/              训练 bug    → bugs_numpy.py, train_ok.py
├── lab5-lora/              LoRA        → prepare_data.py, train_lora.py, eval_format.py
├── lab6-rag/               RAG         → eval_recall.py, data/docs, data/questions.jsonl
├── lab7-agent/             Agent       → agent.py, tools.py
├── lab8-serving/           服务化      → app.py, loadtest.py, Dockerfile
└── scripts/                两个通用工具：评测报告、漂移检测
```

## 硬件要求

| 实验 | CPU | 内存 | 时间 |
|---|---|---|---|
| 1、2、4、6、7 | 任意 | 2 GB | 每个 < 30 秒 |
| 3 | 任意 | 2 GB | digits 约 1 秒；MNIST 约 5 分钟 |
| 8 | 任意 | 2 GB | 训练秒级，压测看规模 |
| 5 | 建议有 GPU | 16 GB（1.5B 模型）| 20 条数据约 2 分钟 |

实验 1～4、8 在 8GB 内存的笔记本上能完整跑完，不需要 GPU。

## 一点设计说明

这些脚本刻意**不追求最短**，而是把中间结果都打印出来。比如实验一不直接给你一个 `clean_data()`，而是把「体检 → 去重 → 填充 → 衍生」拆成四步，每步单独打分。

因为调包谁都会，**能说清每一步值多少个点**才是工程师和调包侠的区别。

## 与书的关系

主线内容见《AI 模型开发深度手册》第 25 章。每个实验开头的注释里都标了对应章节，卡住时可以回去看原理。

书里的实验是代码片段，这里是完整的项目：有数据、有验收标准、有失败案例。**建议先自己跑一遍，再回来看书里的解释**——先有体感，概念才挂得住。
