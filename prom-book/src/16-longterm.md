# 第 16 章　长期存储：单机 Prometheus 的两个天花板

单机 Prometheus 有两个硬限制：

1. **保留期短** —— 本地磁盘放不下 90 天。
2. **没有高可用** —— 一台机器挂了，监控就瞎了。

这一章讲四种突破方式，以及怎么选。

## 16.1 先分清"扩展"和"长期存储"是两件事

很多人混着谈，其实要分开：

| 需求 | 解法 |
|---|---|
| 数据留更久（90 天 / 1 年） | 长期存储（对象存储） |
| 写入量太大，单机扛不住 | 分片 / 水平扩展 |
| 查询要跨多个 Prometheus | 全局查询视图 |
| 高可用（一台挂了不丢） | 双副本 + 去重 |

四种方案的差别就在它们各自覆盖了哪几项。

## 16.2 remote_write：所有方案的共同基础

Prometheus 支持把数据实时推给远端：

```yaml
remote_write:
  - url: "http://mimir:9009/api/v1/push"
    queue_config:
      capacity: 10000          # 每个分片的缓冲样本数
      max_shards: 50           # 最大并发分片
      max_samples_per_send: 2000
      batch_send_deadline: 5s
    write_relabel_configs:
      # 只推需要的指标，别全推
      - source_labels: [__name__]
        regex: "go_.*|process_.*"
        action: drop
```

**关键机制：**

- 数据先进入内存队列，按 series 哈希分片，多个 goroutine 并发推送。
- 远端慢了，队列堆积；队列满了，**丢弃最旧的数据**（并增加 `prometheus_remote_storage_samples_dropped_total`）。
- 远端挂了，Prometheus **继续本地写入**，只是 remote_write 积压。

::: warn 三个必须监控的 remote_write 指标
```promql
# 1. 队列是否在堆积
prometheus_remote_storage_queue_highest_sent_timestamp_seconds

# 2. 是否在丢数据（> 0 就是事故）
rate(prometheus_remote_storage_samples_dropped_total[5m])

# 3. 推送失败率
rate(prometheus_remote_storage_samples_failed_total[5m])
```

第一条如果长期落后于当前时间，说明远端处理不过来，接下来就是丢数据。
:::

`write_relabel_configs` 特别重要：**不要把全部指标都推到远端**。本地保留 15 天的高频数据，远端只存"需要长期看"的那部分（通常是聚合后的 Recording Rule 结果）。这能把远端成本降一个数量级。

## 16.3 方案一：Thanos（最流行）

```text
┌─────────────┐   ┌─────────────┐
│ Prometheus  │   │ Prometheus  │   每个都带 sidecar
│  + sidecar  │   │  + sidecar  │
└──────┬──────┘   └──────┬──────┘
       │ 每 2h 上传 block  │
       ↓                  ↓
   ┌──────────────────────────┐
   │   对象存储（S3/OSS）      │
   └────────────┬─────────────┘
                │
      ┌─────────┴─────────┐
      ↓                   ↓
┌────────────┐     ┌────────────┐
│Store Gateway│     │  Compactor │
└─────┬──────┘     └────────────┘
      │
      ↓
┌────────────┐
│  Querier   │ ← 全局查询入口（同时查本地 + 对象存储）
└────────────┘
```

**核心思路：** Prometheus 只管采集和近期查询，把 2 小时 block 上传到对象存储；查询时由 Querier 把"本地实时数据"和"对象存储历史数据"合并。

| 组件 | 职责 |
|---|---|
| Sidecar | 上传 block、实现 StoreAPI |
| Store Gateway | 从对象存储读 block，供查询 |
| Querier | 聚合多个数据源，去重 |
| Compactor | 合并小 block、降采样（5m/1h） |
| Ruler | 跨集群的告警规则 |

**优点：** 生态成熟、和 Prometheus 完全兼容、对象存储便宜。
**缺点：** 组件多（5 个）、运维复杂、查询延迟比本地高（尤其跨 region）。

## 16.4 方案二：Grafana Mimir（大规模首选）

Mimir 是 Cortex 的后继，走的是"完全水平扩展"路线：

```text
Prometheus → distributor → ingester（内存 + 定期落盘）
                ↓
           object storage（长期）
                ↓
        querier / store-gateway（查询）
```

特点：

- **多租户原生支持**（`X-Scope-OrgID` 头）；
- 每个组件都能独立扩缩容；
- 支持"split-and-merge"查询，大查询自动拆分并行；
- 单集群可以处理上亿 series。

**代价：** 需要 Kubernetes、需要对象存储、需要懂它的架构。中小规模用它是"杀鸡用牛刀"。

## 16.5 方案三：VictoriaMetrics（单机也能用）

VictoriaMetrics 用 Go 重写了整个 TSDB，主打"高性能 + 低资源"：

| | Prometheus | VictoriaMetrics |
|---|---|---|
| 压缩率 | 1～2 字节/样本 | 0.4～0.8 字节/样本 |
| 内存 | 较高 | 明显更低 |
| 部署 | 单二进制 | 单二进制（`victoria-metrics-prod`） |
| 查询语言 | PromQL | MetricsQL（PromQL 超集） |
| 集群模式 | 需 Thanos/Mimir | 内置（`vmcluster`） |

**最大的吸引力：** 一个二进制文件，加上 `-retentionPeriod=1y` 就能留一年，不需要对象存储、不需要 5 个组件。

::: warn MetricsQL 是超集，不是子集
它兼容 PromQL，但有一些"改进"会让迁移出现意外。比如 `rate()` 在 VM 里对不连续数据的处理更宽容，同一个查询可能返回不同的数字。**迁移前一定要用 `vmselect` 的兼容模式跑一遍关键告警。**
:::

## 16.6 方案四：联邦（Federation）

最原始的方式，用一台 Prometheus 抓其他 Prometheus 的聚合结果：

```yaml
scrape_configs:
  - job_name: "federate"
    honor_labels: true
    metrics_path: /federate
    params:
      "match[]":
        - '{__name__=~"job:.*"}'          # 只抓 Recording Rule 产生的指标
    static_configs:
      - targets: ["prom-1:9090", "prom-2:9090"]
```

**关键点：只抓聚合后的指标（`job:*`），不要抓原始指标。** 否则数据量会翻倍，而且联邦的 Prometheus 会变成瓶颈。

联邦适合：**多集群汇总到一个全局视图，只看聚合数据。** 不适合做长期存储（它没有降采样、没有去重）。

## 16.7 怎么选：一张决策表

```text
你的规模是？
├── 单集群，< 100 万 series
│   ├── 只要留久一点 ──────────────→ VictoriaMetrics 单机（最省事）
│   └── 已经有 K8s + 对象存储 ─────→ Thanos（生态最成熟）
├── 多集群，需要全局视图
│   ├── 团队小、想少运维 ──────────→ Thanos + 对象存储
│   └── 有平台团队 ────────────────→ Mimir
└── 超大规模（> 5000 万 series）
    └──────────────────────────────→ Mimir 或 VM Cluster
```

再加一条现实建议：**如果只是想"数据留久一点"，先试 VictoriaMetrics 单机。** 它的迁移成本最低（改个 remote_write URL），跑一周看效果，不行再换。

## 16.8 高可用：双副本 + 去重

长期存储解决"留得久"，高可用解决"不丢"。

标准做法是**两个 Prometheus 抓同一批 target**，各自 remote_write 到同一个后端，查询时去重：

```yaml
# 两个实例配置相同，只有 external_labels 不同
global:
  external_labels:
    replica: "a"      # 另一个是 "b"
    cluster: "prod"
```

后端（Thanos Querier / Mimir）按 `replica` 标签去重，只保留一份。

::: note 为什么不用"一个抓、一个备"
因为主备切换有间隙，间隙内的数据就丢了。双活抓取虽然浪费一倍采集资源，但**没有任何数据缺口**，这是监控系统的正确取舍 —— 采集本身很便宜，缺数据很贵。
:::

## 16.9 三个迁移时必踩的坑

**坑一：标签冲突。** 本地 Prometheus 有 `external_labels`，远端也有，合并时可能冲突。用 `honor_labels` 和 `write_relabel_configs` 明确处理。

**坑二：时间戳乱序。** 多个副本推同一份数据，时间戳可能有毫秒级差异。后端需要支持"乱序写入"（Mimir 支持，老版本 Thanos 需要 `--tsdb.allow-overlapping-blocks`）。

**坑三：查询语义变化。** 远端存储的 `rate()` 可能对"数据缺口"处理不同（比如 Thanos 的降采样数据只有 5 分钟精度，`rate(x[1m])` 会返回空）。**迁移后必须重新校准所有告警阈值。**

## 16.10 这一章要记住的四件事

1. **remote_write 是共同基础**，用 `write_relabel_configs` 只推需要的指标。
2. **Thanos 组件多但成熟，VM 单机最省事，Mimir 适合超大规模**。
3. **高可用靠双副本抓取 + 后端去重**，不要用主备。
4. **迁移后必须重新校准阈值**，因为降采样会改变 `rate()` 的行为。

下一章算账：一个 series 到底值多少内存、多少磁盘，以及怎么在容量不够时优雅地扩容。
