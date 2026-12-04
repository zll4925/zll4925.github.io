# 第 17 章　容量：一个 series 值多少钱

"我们的 Prometheus 要多少内存？"—— 这个问题有确定答案，只要你会算。

这一章给三个公式、一个完整算例，以及容量不够时的四种扩法。

## 17.1 三个公式

### 公式一：样本速率

```text
samples/s = active_series × (1 / scrape_interval) × 2
```

最后一个 ×2 是经验系数：Histogram 的每个桶是一条独立序列，而且写入时 WAL 和 head 各存一份。保守估计用 2。

### 公式二：内存

```text
mem ≈ active_series × 4 KB × 1.5
```

- 4 KB 是每条序列的"标签集 + 索引 + head chunk"的平均开销；
- 1.5 是查询缓存、规则求值、HTTP 缓冲的余量。

### 公式三：磁盘

```text
disk ≈ samples_per_second × 86400 × retention_days × 1.5 bytes
```

1.5 字节/样本是压缩后的经验值（规律采样可以到 1.2，混乱采样可能到 2.5）。

## 17.2 一个完整算例

假设一个中等规模的集群：

| 项 | 数量 |
|---|---|
| Node exporter | 50 台 × 600 指标 = 30,000 序列 |
| cAdvisor | 300 个 Pod × 60 指标 = 18,000 序列 |
| kube-state-metrics | 8,000 序列 |
| 业务应用 | 20 个服务 × 800 序列 = 16,000 序列 |
| Prometheus 自身 | 2,000 序列 |
| **合计** | **74,000 序列** |

抓取间隔 15 秒，保留 15 天。

**样本速率：**

```text
74,000 / 15 × 2 = 9,867 samples/s
```

**内存：**

```text
74,000 × 4 KB × 1.5 = 444 MB
```

实际跑起来通常在 600 MB ～ 1 GB（因为还有 block 索引、规则文件、查询峰值）。

**磁盘：**

```text
9,867 × 86,400 × 15 × 1.5 B ≈ 19 GB
```

**结论：一台 4 vCPU / 8 GB / 50 GB SSD 的机器完全够。**

::: tip 一个可以抄的配置基线
| 规模 | series | CPU | 内存 | 磁盘 |
|---|---|---|---|---|
| 小 | < 10 万 | 2 核 | 4 GB | 50 GB |
| 中 | 10～50 万 | 4 核 | 8～16 GB | 100 GB |
| 大 | 50～200 万 | 8 核 | 32 GB | 200 GB |
| 超大 | > 200 万 | — | — | 该分片了 |

**单实例经验上限是 200 万 active series。** 超过之后不是"跑不动"，而是"跑得动但每次查询都可能超时"。
:::

## 17.3 实际观测：怎么验证算得对不对

算完之后，一定要实测校准。三条查询：

```promql
# 1. 当前 active series（最重要的容量指标）
prometheus_tsdb_head_series

# 2. 每秒摄入样本数
rate(prometheus_tsdb_head_samples_appended_total[5m])

# 3. 各组件内存占用
process_resident_memory_bytes{job="prometheus"}
```

如果 `head_series` 比你的估算高很多，说明有指标的基数被低估了 —— 回到第 3 章的方法查 `topk`。

::: warn 容量规划最常见的错误：只看平均值
`head_series` 在工作时间可能比凌晨高 30%（因为 HPA 扩了 Pod）。规划要按**峰值**算，不是平均。

建议取"过去 30 天的最大值"：

```promql
max_over_time(prometheus_tsdb_head_series[30d])
```
:::

## 17.4 什么时候该扩容：四条信号

不要等 OOM 才扩容。这四条指标任意一条越线，就该动手：

| 信号 | 查询 | 阈值 |
|---|---|---|
| series 接近上限 | `prometheus_tsdb_head_series` | > 150 万 |
| 查询变慢 | `histogram_quantile(0.99, rate(prometheus_engine_query_duration_seconds_bucket[5m]))` | > 10s |
| 抓取超时 | `rate(prometheus_target_scrapes_exceeded_timeout[5m])` | > 0 |
| 规则求值延迟 | `prometheus_rule_group_last_duration_seconds` vs `interval` | > 50% |

第四条经常被忽略：如果规则组的求值时间接近它的 `interval`，说明规则算不过来了，告警会有延迟。

## 17.5 四种扩法，按代价排序

### 扩法一：砍指标（最便宜，效果最好）

在扩容之前，先问"这些指标真的需要吗"。常见的削减对象：

```yaml
metric_relabel_configs:
  # 1. 丢掉 go_* 运行时指标的细节，只留关键几个
  - source_labels: [__name__]
    regex: "go_memstats_.*|go_gc_.*"
    action: drop

  # 2. 丢掉不需要的 HTTP 状态码细节
  - source_labels: [__name__, status]
    regex: "http_requests_total;4.."
    action: drop

  # 3. 丢掉高频但没用的指标
  - source_labels: [__name__]
    regex: "node_cpu_guest_seconds_total|node_network_.*_compressed"
    action: drop
```

一个真实案例：某团队通过 `labeldrop` 去掉 `container_id` 标签，series 从 180 万降到 40 万，内存从 24 GB 降到 6 GB。**没有任何业务损失**，因为没人按 container_id 查询。

### 扩法二：加大抓取间隔

15s → 30s，样本量直接减半。

代价：短时尖峰看不见，告警延迟 +15s。对非核心指标完全可接受。

```yaml
  - job_name: "node"
    scrape_interval: 30s      # 主机指标不需要 15s
  - job_name: "business"
    scrape_interval: 15s      # 业务指标保持
```

### 扩法三：垂直扩容

加内存最直接。但要注意：**Prometheus 是单进程，加 CPU 核数的收益递减**（除了查询并发）。加内存的收益是线性的，直到超过单机上限。

### 扩法四：分片（hashmod）

按 target 分配到多个 Prometheus 实例：

```yaml
# 实例 0（共 3 个分片）
relabel_configs:
  - source_labels: [__address__]
    modulus: 3
    target_label: __tmp_hash
    action: hashmod
  - source_labels: [__tmp_hash]
    regex: "0"
    action: keep
```

然后用 Thanos Querier 或 Mimir 做全局查询。

::: warn 分片会让"跨实例聚合"变难
分片之后，`sum(rate(x[5m]))` 不能在一个实例上算 —— 因为它只看到 1/3 的数据。必须靠全局查询层。

这意味着：**分片之前，先把所有跨实例的告警规则改成"在全局层求值"**（Thanos Ruler 或 Mimir Ruler）。否则分片当天，一半告警会失效。
:::

## 17.6 查询侧的保护

除了扩容，还要防止"一个查询拖死整个实例"：

```yaml
# 启动参数
--query.timeout=2m                    # 单查询超时
--query.max-samples=50000000          # 单查询最多处理 5000 万样本
--query.max-concurrency=20            # 并发查询数
```

`--query.max-samples` 是最有效的保护。它会让"扫 30 天全部序列"这类查询直接失败，而不是拖垮实例。

::: note 失败也是一种保护
很多团队不敢设限制，怕"业务查不了"。但没有限制的结果是：**一个人查崩，所有人不能用**。设一个合理上限，报错比全站不可用要好得多。
:::

## 17.7 这一章要记住的四件事

1. **`samples/s = series / interval × 2`，`mem ≈ series × 4KB × 1.5`**，两个公式够用。
2. **单实例经验上限 200 万 series**，规划要按峰值不是平均。
3. **扩容前先砍指标**，收益最大、代价最低。
4. **分片之前先改告警规则**，否则跨实例聚合会失效。

下一部分进入告警。这是可观测性里"最影响人的生活质量"的部分 —— 写得好，值班能睡觉；写得差，团队会集体离职。
