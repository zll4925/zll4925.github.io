# 第 23 章　链路追踪：一次请求的完整路径

指标说"P99 从 120ms 涨到 800ms"，但你有 8 个微服务、3 个数据库、2 个缓存。**时间花在哪了？**

日志能给出一部分的答案，但日志是分散的 —— 你得在 8 个服务的日志里靠 `trace_id` 手工拼。链路追踪把这件事自动化了。

## 23.1 三个概念：Trace、Span、Context

```text
Trace（一次完整请求）
├── Span A: gateway           [0 ─────────────────────── 800ms]
│   ├── Span B: auth          [5 ── 15ms]
│   ├── Span C: order-api     [20 ───────────── 700ms]
│   │   ├── Span D: mysql     [25 ──── 225ms]
│   │   └── Span E: redis     [260 ─ 5ms]
│   └── Span F: render        [730 ─ 60ms]
```

| 概念 | 说明 |
|---|---|
| **Trace** | 一次端到端请求的完整调用树，用 `trace_id` 标识 |
| **Span** | 树上的一个节点（一次操作），有 `span_id`、`parent_span_id`、起止时间、属性 |
| **Context** | 在服务间传递的"身份证"，包含 `trace_id` 和当前 `span_id` |

关键：**Context 必须显式传播。** 服务 A 调服务 B 时，要把 `trace_id` 放进 HTTP Header（或消息头），B 才能接上同一棵树。这一步没做，链路就断了，你会看到很多"孤立的小树"。

## 23.2 传播协议：W3C Trace Context

现在的事实标准是 W3C 的 `traceparent` 头：

```text
traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01
             │  │                                │                │
             │  │                                │                └─ flags（01 = sampled）
             │  │                                └─ parent span id
             │  └─ trace id（32 位十六进制）
             └─ version
```

**用 W3C 标准，不要用私有格式。** 因为它是跨语言、跨厂商的，Jaeger/Zipkin/Tempo 都能读。

::: warn 一个常见的断链原因
如果你的网关（Nginx / Envoy / API Gateway）不转发 `traceparent` 头，链路会在网关处断掉。

检查方法：在网关日志里打印所有 `traceparent` 头，看有没有。修复通常是加一行配置：

```nginx
proxy_set_header traceparent $http_traceparent;
```
:::

## 23.3 埋点：自动 vs 手动

**自动埋点（推荐起点）：**

OpenTelemetry 的自动埋点能覆盖 HTTP 客户端/服务端、数据库、消息队列、gRPC —— 通常不需要改业务代码：

```python
# Python
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

FlaskInstrumentor().instrument_app(app)
RequestsInstrumentor().instrument()
SQLAlchemyInstrumentor().instrument(engine=engine)
```

这三行就能得到"HTTP 入口 + 出站调用 + SQL"三层 span，覆盖 80% 的排查需求。

**手动埋点（补充关键路径）：**

自动埋点看不到"业务步骤"。比如一个下单请求内部有"校验库存 → 扣减 → 创建订单 → 发消息"，这四步需要手动加 span：

```python
from opentelemetry import trace

tracer = trace.get_tracer(__name__)

def create_order(req):
    with tracer.start_as_current_span("validate_stock") as span:
        span.set_attribute("sku", req.sku)
        span.set_attribute("qty", req.qty)
        stock = check_stock(req.sku)
        span.set_attribute("available", stock)

    with tracer.start_as_current_span("deduct_stock"):
        deduct(req.sku, req.qty)
    # ...
```

**只给"可能慢"和"可能失败"的步骤加 span。** 给每一行代码加 span 会让追踪数据爆炸，而且读起来更乱。

## 23.4 采样：追踪成本控制的唯一手段

一次请求产生几十个 span，QPS 1000 就是每秒几万个 span。**全量采集不现实**，必须采样。

三种策略，差别很大：

| 策略 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| **头部采样**（head） | 请求开始时决定采不采 | 实现简单、开销低 | 采不到"罕见的错误" |
| **尾部采样**（tail） | 请求结束后根据结果决定 | 能保留所有错误和慢请求 | 需要缓冲，实现复杂 |
| **自适应采样** | 按 QPS 动态调整比例 | 成本可控 | 调参麻烦 |

**头部采样的问题：**

```text
采样率 1%：
  1000 个正常请求 → 采 10 个
  1 个错误请求   → 有 99% 概率被丢掉
```

你最想看的那些 trace（出错的、慢的）恰好最容易被丢。

**尾部采样解决了这个问题：**

```text
规则：
  - 有 error 的 → 100% 保留
  - 耗时 > 1s 的 → 100% 保留
  - 其余 → 1% 采样
```

代价是需要一个"收集器"先缓冲所有 span（通常是 `otel-collector`），等 trace 结束再决定。这也意味着收集器需要不小的内存。

::: tip 实践建议
**中小规模用头部采样 + 提高错误请求的采样率**：

```python
# 自定义采样器：正常 1%，出错 100%
class ErrorBiasedSampler(Sampler):
    def should_sample(self, parent_context, trace_id, name, kind, attributes, links):
        if attributes.get("http.status_code", 0) >= 500:
            return SamplingResult(Decision.RECORD_AND_SAMPLE)
        return SamplingResult(Decision.RECORD_AND_SAMPLE if random.random() < 0.01 else Decision.DROP)
```

不过这只能在"请求结束时才知道状态"的场景用。真正的解法还是上 `otel-collector` 做尾部采样。
:::

## 23.5 Exemplar：把指标和链路连起来

这是 Prometheus 2.26 之后的一个重要特性，也是"三支柱关联"的关键。

**问题：** 你看到 P99 延迟尖峰，想知道"那几个慢请求的 trace 是什么"。但指标里没有 `trace_id`（也不该有，基数爆炸）。

**解法：** Exemplar —— 在指标样本上附带一个"样例 trace_id"：

```text
http_request_duration_seconds_bucket{le="1"} 1520 # {trace_id="a1b2c3"} 0.87 1735689600
                                                ↑ 这就是 exemplar
```

客户端在记录 Histogram 时附带 trace_id：

```go
// Go 客户端
observer := histogram.WithLabelValues("GET", "200")
if span := trace.SpanFromContext(ctx); span.SpanContext().IsValid() {
    observer.(prometheus.ExemplarObserver).ObserveWithExemplar(
        duration.Seconds(),
        prometheus.Labels{"trace_id": span.SpanContext().TraceID().String()},
    )
}
```

Grafana 里点一下延迟图上的那个点，就能直接跳到对应的 trace。

::: note Exemplar 的容量限制
每个桶最多保留几个 exemplar（默认 1 个最近），所以它只能用于"抽样跳转"，不能用于统计。别指望用它做精确关联。
:::

## 23.6 一个 OTel Collector 配置

```yaml
receivers:
  otlp:
    protocols:
      grpc: { endpoint: 0.0.0.0:4317 }
      http: { endpoint: 0.0.0.0:4318 }

processors:
  # 批量发送，减少网络开销
  batch:
    timeout: 5s
    send_batch_size: 1024

  # 尾部采样：保留所有错误和慢请求
  tail_sampling:
    decision_wait: 10s
    policies:
      - name: errors
        type: status_code
        status_code: { status_codes: [ERROR] }
      - name: slow
        type: latency
        latency: { threshold_ms: 1000 }
      - name: baseline
        type: probabilistic
        probabilistic: { sampling_percentage: 1 }

  # 删掉不需要的属性，降低存储成本
  attributes:
    actions:
      - key: http.user_agent
        action: delete
      - key: net.peer.ip
        action: delete

exporters:
  otlp/tempo:
    endpoint: tempo:4317
    tls: { insecure: true }

  # 同时导出指标到 Prometheus
  prometheus:
    endpoint: 0.0.0.0:8889

service:
  pipelines:
    traces:
      receivers: [otlp]
      processors: [tail_sampling, attributes, batch]
      exporters: [otlp/tempo]
    metrics:
      receivers: [otlp]
      processors: [batch]
      exporters: [prometheus]
```

这个配置的关键是 `tail_sampling` 的三条策略：**错误全留、慢请求全留、其余 1%**。这样既控制了成本，又保证了"出事时一定有 trace"。

## 23.7 怎么用 trace 排障

拿到一条慢 trace，看三个东西：

**第一，看"最长的 span"，不是"最深的 span"。**

```text
Span A: 800ms
├── Span B: 15ms
├── Span C: 700ms   ← 看这个
│   ├── Span D: 225ms
│   └── Span E: 5ms
```

C 占了 87% 的时间，但 C 内部 D + E 只有 230ms。剩下的 470ms 在 C 自己身上（可能是 CPU 计算、可能是 GC、可能是等锁）。

**第二，看"空隙"。** 如果 C 在 20ms 开始、700ms 结束，但 D 在 25ms 开始、250ms 结束，那 250ms 到 700ms 之间 C 什么也没干 —— 这就是"等待"，通常是锁、连接池、或 GC。

**第三，看"跨度重复"。** 如果同一次请求里 `SELECT * FROM orders` 出现了 50 次，那是 N+1 查询问题。这种模式在 trace 里一眼就能看出来，在日志里几乎不可能发现。

## 23.8 这一章要记住的四件事

1. **Context 必须显式传播**，用 W3C `traceparent`，检查网关有没有转发。
2. **自动埋点覆盖 80%**，手动埋点只加"可能慢/可能失败"的关键步骤。
3. **头部采样会丢掉你最想看的错误 trace**，重要系统要上尾部采样。
4. **Exemplar 是指标到 trace 的桥梁**，让"看到尖峰 → 点开 trace"成为一步。

到这里第五部分结束。最后一部分讲生产化：怎么让 Prometheus 自己可靠、六个实验怎么做、以及一份值班时能翻的速查表。
