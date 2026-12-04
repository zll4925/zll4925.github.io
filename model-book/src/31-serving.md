# 第 31 章　服务化与监控:上线才是开始

<!-- part: 第六部分 · 应用与工程化 -->

模型在 notebook 里跑通,和它在生产环境稳定服务,中间隔着一整个工程学科。

这一章讲四件事:怎么把模型包成服务、怎么保证延迟、怎么监控、以及出问题时怎么回滚。

## 31.1 三种服务形态

| 形态 | 特点 | 适用 |
|---|---|---|
| **在线实时** | 同步请求,毫秒级响应 | 推荐、风控、搜索 |
| **批量离线** | 定时跑全量,结果存表 | 用户画像、日报 |
| **流式** | 消息队列驱动,近实时 | 实时特征、异常检测 |

**选择标准是"业务需不需要即时结果"。** 一个每天更新一次的商品推荐,用批量就够了,没必要上实时——实时系统的复杂度是批量的 3～5 倍。

## 31.2 一个能上线的推理服务

用 FastAPI 是最常见的做法。下面是一个**生产可用**的骨架:

```python
import time, logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
import numpy as np

logger = logging.getLogger("model-server")
model = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global model
    logger.info("loading model...")
    model = load_model("model.pkl")      # 启动时加载一次
    logger.info("model loaded")
    yield
    logger.info("shutting down")

app = FastAPI(lifespan=lifespan)

class PredictRequest(BaseModel):
    features: list[float] = Field(..., min_length=10, max_length=10)
    request_id: str | None = None

class PredictResponse(BaseModel):
    score: float
    label: int
    model_version: str
    latency_ms: float

@app.post("/predict", response_model=PredictResponse)
async def predict(req: PredictRequest):
    t0 = time.perf_counter()
    try:
        x = np.array(req.features, dtype="float32").reshape(1, -1)
        if not np.isfinite(x).all():
            raise HTTPException(400, "features 含 NaN 或 Inf")

        score = float(model.predict_proba(x)[0, 1])
        label = int(score >= 0.5)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("predict failed")
        raise HTTPException(500, "internal error")

    return PredictResponse(
        score=score, label=label, model_version="v17",
        latency_ms=(time.perf_counter() - t0) * 1000,
    )

@app.get("/healthz")
async def health():
    return {"status": "ok", "model_loaded": model is not None}

@app.get("/readyz")
async def ready():
    # 就绪探针:模型没加载好就不接流量
    if model is None:
        raise HTTPException(503, "model not loaded")
    return {"status": "ready"}
```

**四个容易被忽略但必须有的点:**

**① `lifespan` 里加载模型。** 不要在每个请求里加载,那会让延迟变成秒级。

**② `/healthz` 和 `/readyz` 分开。**

- `healthz`(存活探针):进程活着就行,失败就重启;
- `readyz`(就绪探针):能接流量才行,失败只是摘流量,不重启。

**混用会导致"模型加载慢 → 被判定为死亡 → 反复重启 → 永远起不来"。**

**③ 输入校验。** `min_length`/`max_length` 挡住维度错误的请求,`np.isfinite` 挡住 NaN。**这两个检查能挡掉 60% 的线上 500 错误。**

**④ 异常不暴露内部信息。** `raise HTTPException(500, "internal error")`,详细信息写日志,不返回给调用方。

## 31.3 延迟优化:从 800ms 到 50ms

一个真实的优化过程,按收益排序:

| 优化 | 收益 | 代价 |
|---|---|---|
| **批处理** | 吞吐 5～20 倍 | 增加单请求延迟 |
| **模型量化** | 快 2～3 倍 | 轻微精度损失 |
| **特征预计算** | 省 100～500ms | 需要离线任务 |
| **减少特征数** | 线性 | 可能掉点 |
| **换更小模型** | 快 5～10 倍 | 需验证效果 |
| **ONNX / TensorRT** | 快 1.5～3 倍 | 转换成本 |
| **缓存** | 命中时几乎为 0 | 需要设计 key |

**批处理(Batching)是最有效的,但要注意权衡:**

```python
import asyncio
from collections import deque

class BatchServer:
    def __init__(self, model, max_batch=32, max_wait_ms=10):
        self.model = model
        self.queue = deque()
        self.max_batch = max_batch
        self.max_wait = max_wait_ms / 1000

    async def predict(self, x):
        fut = asyncio.get_event_loop().create_future()
        self.queue.append((x, fut))
        return await fut

    async def _worker(self):
        while True:
            if not self.queue:
                await asyncio.sleep(0.001)
                continue
            await asyncio.sleep(self.max_wait)      # 攒一会儿
            batch = [self.queue.popleft() for _ in range(min(len(self.queue), self.max_batch))]
            xs = np.stack([b[0] for b in batch])
            scores = self.model.predict_proba(xs)[:, 1]
            for (_, fut), s in zip(batch, scores):
                fut.set_result(float(s))
```

**`max_wait_ms` 是关键权衡**:设 10ms,延迟增加 10ms 但吞吐提升 10 倍;设 100ms,吞吐更高但用户能感觉到卡。

**经验值:在线服务 5～20ms,离线批量可以到 500ms。**

**特征预计算**往往被忽略但收益巨大。如果某个特征是"用户过去 30 天消费总额",不要在线算——离线每天算一次存 Redis,在线直接读。**这一个改动常常能把延迟从 300ms 降到 20ms。**

## 31.4 监控:四层指标

模型监控和普通服务监控不一样,要多看两层:

```text
① 系统层:CPU、内存、GPU、网络        ← 传统运维
② 服务层:QPS、延迟、错误率、超时      ← 传统运维
③ 模型层:预测分布、置信度、特征漂移    ← ML 特有
④ 业务层:转化率、投诉率、人工复核率    ← ML 特有
```

**③ 和 ④ 是模型特有的,也是最容易被漏掉的。**

**模型层要监控什么:**

```python
def log_prediction(features, score, model_version):
    metrics.observe("prediction_score", score)
    metrics.inc("prediction_count", tags={"version": model_version})

    # 分布监控:按分箱统计
    bucket = int(score * 10) / 10
    metrics.inc("score_bucket", tags={"bucket": str(bucket)})

    # 特征漂移:抽样记录特征值
    if random.random() < 0.01:
        for i, v in enumerate(features):
            metrics.observe(f"feature_{i}", v)
```

**四个必看的模型指标:**

| 指标 | 含义 | 异常信号 |
|---|---|---|
| **预测分布** | 正例比例 | 从 5% 突增到 30% |
| **置信度分布** | 平均置信度 | 从 0.9 掉到 0.7 |
| **特征漂移(PSI)** | 输入分布变化 | PSI > 0.25 |
| **空值率** | 特征缺失比例 | 从 0.1% 涨到 5% |

**"预测分布"是最灵敏的早期信号。** 如果模型突然把 30% 的样本判为正例(平时只有 5%),不用等业务反馈,你就该查了。

**业务层指标**则要看:

- 模型的建议被采纳的比例;
- 人工复核的推翻率;
- 用户投诉/申诉量;
- A/B 实验的转化差异。

::: warn
**只看技术指标会漏掉最严重的问题。** 一个模型可以 P99 延迟 20ms、错误率 0%、预测分布正常,但业务转化率掉了 15%——因为它学到的相关性在业务上不成立。**必须有业务指标做兜底。**
:::

## 31.5 灰度发布:四种策略

| 策略 | 做法 | 风险 | 适用 |
|---|---|---|---|
| **影子(Shadow)** | 新模型跑但不返回结果 | 最低 | 首次上线 |
| **金丝雀(Canary)** | 5% 流量走新模型 | 低 | 常规发布 |
| **A/B** | 按用户分流,对比指标 | 中 | 需要量化收益 |
| **蓝绿** | 两套环境,整体切换 | 中 | 大版本 |

**影子模式最适合"第一次上线"**:新模型接收真实流量,但结果只记录不返回。你可以对比"如果用它,结果会怎样",完全不影响用户。

```python
def route(request):
    # 影子:两份都跑,只返回旧的
    old_result = old_model.predict(request.features)
    if shadow_enabled:
        try:
            shadow_result = new_model.predict(request.features)
            log_comparison(request.id, old_result, shadow_result)
        except Exception:
            logger.exception("shadow failed")     # 影子失败不影响主流程
    return old_result
```

**金丝雀的关键是"自动回滚"**:

```python
def check_canary_health():
    new_err = error_rate("model", version="v18", window="5m")
    old_err = error_rate("model", version="v17", window="5m")
    new_lat = latency_p99("model", version="v18", window="5m")

    if new_err > old_err * 2 + 0.01:
        rollback("v18"); return "rolled back: error rate"
    if new_lat > 200:
        rollback("v18"); return "rolled back: latency"
    return "healthy"
```

**没有自动回滚的灰度,等于没有灰度。**

## 31.6 回滚:必须能在 1 分钟内完成

回滚方案要在**上线之前**就准备好,而不是出事时临时想。

**三种回滚层次:**

| 层次 | 手段 | 速度 |
|---|---|---|
| **流量回滚** | 切回旧版本(改路由/权重) | 秒级 |
| **模型回滚** | 加载上一个模型文件 | 分钟级 |
| **逻辑回滚** | 关掉新特征/新规则 | 秒级 |

**流量回滚最快,应该优先设计。** 保留旧版本实例,只切换流量权重:

```python
# 用权重控制流量
WEIGHTS = {"v17": 100, "v18": 0}      # 回滚就是把 v18 改成 0

def pick_version():
    versions, weights = zip(*WEIGHTS.items())
    return random.choices(versions, weights=weights)[0]
```

**回滚的触发条件要写清楚,并且尽量自动化:**

```text
自动回滚条件(满足任一):
- 错误率 > 基线 2 倍,持续 3 分钟
- P99 延迟 > 200ms,持续 5 分钟
- 预测正例率偏离基线 > 3 倍
- 业务转化率下降 > 10%(需 30 分钟窗口)

人工回滚条件:
- 客服反馈集中出现某类问题
- 发现模型在某个群体上系统性出错
```

## 31.7 一份上线检查清单

上线前逐项打勾,能挡掉大部分事故:

```text
□ 模型
  □ 版本已注册,有完整元数据
  □ 在最新数据上评估过(不是三个月前的测试集)
  □ 分群指标都检查过(新/老用户、各地区)
  □ 量化/压缩后的效果已对比

□ 服务
  □ 加载时间 < 30s
  □ P99 延迟达标
  □ 有 /healthz 和 /readyz
  □ 输入校验完整(维度、类型、范围、NaN)
  □ 异常不暴露内部信息
  □ 并发压测过(目标 QPS 的 2 倍)

□ 监控
  □ 系统/服务/模型/业务四层指标都有
  □ 告警规则已配置并测试过
  □ 日志包含 request_id,可追溯

□ 兜底
  □ 回滚方案已演练
  □ 降级方案(模型挂了返回什么)
  □ 人工兜底通道

□ 文档
  □ 模型卡(能力、限制、适用场景)
  □ 值班手册(常见问题怎么处理)
```

**"降级方案"这一项经常被忽略。** 模型服务挂了,业务应该返回什么?是默认值、规则兜底,还是直接报错?这个决定必须在上线前和业务方确认。

::: tip
**一句话记住**:模型上线不是"部署完成",而是"开始被真实数据检验"。**没有监控的上线,等于把车开上高速却蒙着眼睛。**
:::

::: do
**把一个模型包成服务,并做一次完整的灰度演练。**

1. 用 FastAPI 包一个模型,加 `/predict`、`/healthz`、`/readyz`;
2. 用 `locust` 或 `wrk` 压测,记录 P50/P99 延迟和 QPS;
3. 故意让模型加载失败,确认 `readyz` 返回 503 而 `healthz` 仍 200;
4. 模拟"新版本错误率翻倍",验证自动回滚逻辑;
5. 拔掉模型文件,确认降级方案生效。

第 3 步和第 5 步是最容易出问题的——**很多人第一次做,才发现自己的探针配反了,导致容器无限重启。**
:::
