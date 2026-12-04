# 第 45 章　速查表

<!-- part: 第十一部分 · 实战与速查 -->

这一章是"卡住时翻一页"用的。建议打印出来贴在显示器旁边。

## 45.1 模型选型决策树

```text
你的数据是什么?
│
├─ 表格(数值 + 类别混合)
│   ├─ 样本 < 1000        → 逻辑回归 / 简单树
│   ├─ 样本 1000～100万    → LightGBM / CatBoost  ★默认
│   └─ 样本 > 100万        → LightGBM(分布式)
│
├─ 文本
│   ├─ 分类 / 抽取        → BERT 类编码器(微调)
│   ├─ 生成 / 对话        → GPT 类解码器(微调 / RAG)
│   └─ 只需要关键词匹配    → TF-IDF + 线性模型
│
├─ 图像
│   ├─ 数据 < 1万          → 预训练 CNN 微调(ResNet/EfficientNet)
│   ├─ 数据 > 10万         → ViT / ConvNeXt
│   └─ 需要实时(< 30ms)    → MobileNet / YOLO-nano
│
└─ 时间序列
    ├─ 有强周期性          → 季节性分解 + GBDT
    ├─ 多变量、长序列      → PatchTST / TimesNet
    └─ 只是简单趋势        → 线性回归 / Prophet
```

## 45.2 超参数默认值速查

| 场景 | lr | batch | epochs | weight_decay | 其他 |
|---|---|---|---|---|---|
| 逻辑回归 | 0.01～0.1 | 全量 | 100～1000 | 1e-4～1e-2 | `C=1/λ` |
| LightGBM | 0.05 | 全量 | 早停 | — | `num_leaves=31, min_data=50` |
| 从零训 CNN | 0.1(SGD) | 128～256 | 100～300 | 5e-4 | `momentum=0.9` |
| 微调 CNN | 1e-4(Adam) | 32 | 10～30 | 1e-4 | 冻结主干先训头 |
| 训 Transformer | 3e-4 | 按显存 | 按 token | 0.1 | warmup 5% |
| LoRA 微调 | 2e-4 | 1～4×累积 | 1～3 | 0.01 | `r=16, alpha=32` |
| 全参微调 7B | 1e-5～2e-5 | 1～2×累积 | 1～3 | 0.01 | 必开 checkpointing |
| DPO | 5e-6 | 1～2×累积 | 1 | 0.01 | `beta=0.1` |

## 45.3 显存估算公式

```text
训练显存 ≈ 权重 + 梯度 + 优化器状态 + 激活值

权重:        N × 精度字节(fp16=2, fp32=4)
梯度:        N × 精度字节(只有 requires_grad 的)
优化器状态:  N × 8(Adam fp32 的 m+v)或 N × 12(含主权重)
激活值:      batch × seq × hidden × layers × 系数(约 10～20)

推理显存 ≈ 权重 + KV Cache
KV Cache = 2 × layers × kv_heads × head_dim × seq × batch × 字节
```

**7B 模型速查:**

| 场景 | 显存 |
|---|---|
| fp16 推理 | 14 GB + KV |
| int8 推理 | 7 GB + KV |
| int4 推理 | 3.5 GB + KV |
| LoRA 训练(r=16) | 20 GB |
| QLoRA 训练 | 8～12 GB |
| 全参训练 | 120 GB |

## 45.4 损失函数对照

| 任务 | 损失 | 最后一层 | 标签格式 |
|---|---|---|---|
| 二分类 | `BCEWithLogitsLoss` | 无(输出 logit) | float 0/1 |
| 多分类 | `CrossEntropyLoss` | 无 | long,0..C-1 |
| 多标签 | `BCEWithLogitsLoss` | 无 | float,多维 0/1 |
| 回归 | `MSELoss` / `HuberLoss` | 无 | float |
| 语言模型 | `CrossEntropyLoss(ignore_index=-100)` | 无 | long |
| 对比学习 | `NTXentLoss` / `TripletMarginLoss` | L2 归一化 | 配对 |

## 45.5 指标选择速查

| 场景 | 主指标 | 辅助指标 |
|---|---|---|
| 平衡二分类 | AUC | F1、准确率 |
| 极不平衡(> 1:100) | **PR-AUC** | Precision@K |
| 只处理 Top K | Precision@K | Recall@K |
| 需要概率决策 | **LogLoss / Brier** | 校准曲线 |
| 多分类 | 宏平均 F1 | 混淆矩阵 |
| 回归 | MAE | RMSE、R² |
| 排序/推荐 | NDCG@K | MAP、Hit Rate |
| 生成 | ROUGE / BERTScore | LLM 打分 + 人工 |

## 45.6 常见报错对症表

| 报错 / 现象 | 原因 | 修复 |
|---|---|---|
| `CUDA out of memory` | 显存不够 | 减 batch / 开 checkpointing / 量化 |
| `loss = NaN` | lr 太大 / fp16 溢出 | 降 lr / 换 bf16 / 加裁剪 |
| `loss` 完全不动 | lr 太小 / 梯度断链 | 查 `requires_grad` / 调大 lr |
| 验证指标远低于训练 | 过拟合 / 泄漏 | 加正则 / 查泄漏 |
| 训练指标也很低 | 欠拟合 / 代码 bug | 过拟合单 batch 检查 |
| `Expected all tensors on same device` | 数据/模型不在同一设备 | `.to(device)` |
| `shape mismatch` | 维度不对 | `print(x.shape)` |
| `RuntimeError: element 0 of tensors...` | 对非叶子节点调 `backward` | 用 `.retain_grad()` |
| 指标每次跑都不一样 | 没设种子 / 数据打乱 | 设种子 + 多跑几次看方差 |
| 推理结果和训练不一致 | 忘了 `model.eval()` | 加 `eval()` |
| 显存持续增长 | 存了带计算图的 loss | 用 `loss.item()` |
| `KeyError` 加载权重 | 模型结构变了 | `strict=False` 或对齐结构 |

## 45.7 RAG 参数速查

| 参数 | 推荐值 | 说明 |
|---|---|---|
| chunk size | 300～600 字 | 事实型问答取小,摘要取大 |
| chunk overlap | 10%～15% | 防止切断语义 |
| top_k(粗排) | 20～50 | 向量检索召回数 |
| top_n(精排后) | 3～8 | 给模型的上下文数 |
| embedding 维度 | 768～1024 | 中文推荐 bge-m3 |
| 相似度阈值 | 0.3～0.5 | 低于此值认为不相关 |
| BM25 权重 | 0.3～0.5 | 混合检索中关键词的占比 |

## 45.8 Prompt 模板:四个必备结构

**① 结构化抽取**

```text
从下面的文本中抽取信息,以 JSON 输出。字段缺失填 null。

字段定义:
- name: 人名,字符串
- date: 日期,格式 YYYY-MM-DD
- amount: 金额,数字(单位:元)

文本:
{text}

只输出 JSON,不要任何解释。
```

**② 分类**

```text
把用户问题分到下面五类之一。只输出类别名。

类别:
- 物流:配送、包裹、地址
- 售后:退换、维修、保修
- 支付:付款、退款、发票
- 账户:登录、密码、注册
- 其他:以上都不是

问题:{question}
```

**③ RAG 问答**

```text
根据资料回答问题。规则:
1. 只使用资料中的信息,不要用你的常识补充
2. 资料中没有答案时,回答"资料中未提及"
3. 引用时标注编号,如 [1]

资料:
{context}

问题:{question}
```

**④ 判断/评分**

```text
评估回答质量,1-5 分。只输出数字。

问题:{question}
参考答案:{reference}
待评回答:{answer}

评分标准:
5 = 完全正确,表达清晰
4 = 正确,但表达可优化
3 = 主要信息正确,有遗漏
2 = 部分正确,有明显错误
1 = 错误或答非所问
```

## 45.9 训练排查:五步法

```text
① 能不能过拟合 8 个样本?
   不能 → 代码 bug(标签错、梯度断、损失函数错)
   能   → 继续

② loss 曲线形状对吗?
   不降 → lr 太小 / 数据有问题
   震荡 → lr 太大 / batch 太小
   发散 → lr 太大 / 梯度爆炸

③ 训练和验证的差距?
   都高 → 欠拟合(加容量、加特征)
   训练低验证高 → 过拟合(加正则、加数据)

④ 梯度正常吗?
   打印 grad_norm:正常 1e-3 ～ 10
   < 1e-6 → 梯度消失
   > 100  → 梯度爆炸

⑤ 数据对吗?
   打印一批样本,人工看输入和标签是否对应
```

## 45.10 上线前 30 秒清单

```text
□ 模型在最新数据上评估过?
□ 分群指标都看了?(不只是整体)
□ 输入校验有吗?(维度/类型/NaN/范围)
□ /healthz 和 /readyz 分开?
□ 回滚方案演练过?
□ 降级方案定了?(模型挂了返回什么)
□ 四层监控都有?(系统/服务/模型/业务)
□ 告警能真的发出来?(测过)
```

## 45.11 框架选型速查

```text
【推理】不确定选谁   → vLLM(安全默认)
        前缀重复多   → SGLang(Agent/RAG/多轮,能高 29%)
        愿编译追极致 → TensorRT-LLM(+30%,代价 1~2 周/模型)
        国产卡       → LMDeploy
        CPU/边缘     → llama.cpp
        本地开发     → Ollama(不进生产)

【训练】单卡够       → DDP
        单卡不够     → FSDP(先试)/ DeepSpeed(需 offload 才上)
        单层装不下   → Megatron / NeMo
        想学 3D 并行 → torchtitan

【判断句】
  DeepSpeed/FSDP 解决"显存装不下"
  Megatron       解决"模型一层都装不下"
  Accelerate     解决"不想写 device 判断"

【并发 1 时五个框架差距仅 8%,并发 100 时 16%。
  别在低并发场景为性能排名付迁移成本。】

【换框架必查四处】
  □ 量化格式兼容(AWQ/GPTQ/FP8 各框架支持不一)
  □ 启动参数对应关系
  □ 监控指标名(Prometheus exporter 各不相同)
  □ 固定评测集上跑一遍 + 输出一致性(采样差异)
```

## 45.12 硬件选型速查

```text
【选卡顺序:显存 > 带宽 > 算力。颠倒就买错。】

【主流卡(2026-12 规格)】
  B200   192G HBM3e  8.0 TB/s  FP8 4500    NVLink 1.8T   ~30 万
  H200   141G HBM3e  4.8 TB/s  FP16 1979   NVLink 900G   ~22 万
  H100S   80G HBM3   3.35TB/s  FP16 1979   NVLink 900G   ~20 万
  H100P   80G HBM3   2.0 TB/s  FP16 1330   无 NVLink     ~18 万
  A100    80G HBM2e  2.0 TB/s  FP16  312   NVLink 600G   ~12 万
  L40S    48G GDDR6  864 GB/s  FP8   733   无 NVLink      ~6 万

【显存估算】
  训练 FP16+Adam = 参数 × 12 字节 × 1.4(激活)
  推理 FP16      = 参数 × 2 字节 + KV
  KV/token = 2 × layers × hidden × 2 × 2 字节

  70B: 训练 ~1.2 TB(16×H100)
       推理 FP16 140G(4×H100 / 2×H200)
       推理 INT4  35G(1×H100,KV 紧张)

【连接:比卡更重要】
  TP 必须 NVLink  ── 走 PCIe 会让 MFU 从 45% 掉到 8%
  PP 可以 IB
  DP ZeRO-3 时通信量和 TP 同级,IB 是刚需

【买前先问机房三个问题】
  □ 单机柜能供多少 kW?(8×H100 整机满载 6.5 kW)
  □ 风冷还是液冷?
  □ 供电双路 UPS?

【TCO 五项占比】
  卡 55~65% / 电 10~15% / 机柜制冷 8~12% / 网络 5~15% / 人力 10~20%

【自建 vs API 的盈亏平衡】
  月消耗 10 亿 token 以下 → 自建几乎一定亏
  例外三种:合规不能出域 / 流量超稳且巨大 / TTFT 有硬要求
```

## 45.13 术语表

| 术语 | 含义 |
|---|---|
| **Epoch** | 完整过一遍训练集 |
| **Batch** | 一次前向的样本数 |
| **Step** | 一次参数更新(一个 batch) |
| **LR** | 学习率 |
| **Warmup** | 训练初期用小学习率预热 |
| **Checkpoint** | 保存的模型状态 |
| **Embedding** | 把离散对象映射成稠密向量 |
| **Logits** | softmax 之前的原始输出 |
| **KV Cache** | 缓存的 Key/Value,加速自回归生成 |
| **Prefill** | 处理 prompt 的阶段 |
| **Decode** | 逐个生成 token 的阶段 |
| **TTFT** | 首 token 延迟 |
| **LoRA** | 低秩适配,一种参数高效微调方法 |
| **QLoRA** | 量化底座 + LoRA |
| **SFT** | 监督微调 |
| **RLHF** | 基于人类反馈的强化学习 |
| **DPO** | 直接偏好优化 |
| **RAG** | 检索增强生成 |
| **Chunk** | 文档切分后的片段 |
| **Reranker** | 重排模型,精排检索结果 |
| **Drift** | 数据分布漂移 |
| **PSI** | 群体稳定性指数,衡量分布差异 |
| **Calibration** | 概率校准 |
| **Leakage** | 标签泄漏 |
| **Skew** | 训练与服务的偏差 |
| **Cold Start** | 冷启动 |

## 45.14 一句话总结全书

```text
数据决定上限,模型逼近上限,评估防止自欺,工程让价值落地。

微调教格式,RAG 灌知识,Agent 给手脚,监控保平安。

任何"效果不好"的问题,先问三句:
  数据对吗?
  评估可信吗?
  线上和离线一致吗?
```

::: tip
**最后一句话**:模型开发最难的不是算法,是**在信息不完整的情况下做判断**——判断数据够不够、指标可不可信、该不该上线。**这些判断力,只能靠做完第 43 章那八个实验才能长出来。**
:::
