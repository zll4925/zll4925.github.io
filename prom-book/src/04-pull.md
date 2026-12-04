# 第 4 章　拉取模型：数据是怎么进来的

Prometheus 最被误解的设计是"拉"（pull）。新人常问：为什么不能让应用主动推过来？推送不是更简单吗？

答案是：**拉取把"服务是否活着"变成了一件免费的、自动的事情。** 推送做不到这一点 —— 一个已经死掉的进程不会告诉你它死了。

## 4.1 一次抓取（scrape）的全过程

Prometheus 每 `scrape_interval`（默认 15s）对每个 target 做一次 HTTP GET：

```text
GET /metrics HTTP/1.1
Accept: application/openmetrics-text;version=1.0.0,text/plain;version=0.0.4
User-Agent: Prometheus/2.51.0
```

服务返回纯文本：

```text
# HELP http_requests_total Total HTTP requests.
# TYPE http_requests_total counter
http_requests_total{method="GET",status="200"} 1027
http_requests_total{method="GET",status="500"} 3
http_requests_total{method="POST",status="200"} 89

# HELP process_resident_memory_bytes Resident memory size in bytes.
# TYPE process_resident_memory_bytes gauge
process_resident_memory_bytes 5.2432896e+07
```

Prometheus 解析它，给每个样本打上时间戳（**抓取时刻**，不是应用生成时刻），追加到内存里的 head block，同时写 WAL。

这一次抓取会产出两个结果：

1. 上面这些样本；
2. 一条额外的 `up{job="...", instance="..."}` 指标，成功是 1，失败是 0。

第 2 条是整个设计的关键。**"目标是否可达"本身就是一个指标**，不需要额外的心跳机制，不需要 agent 上报"我还活着"，不需要担心"心跳包丢了怎么办"。

::: tip 一句话记住
推模型里，"没收到数据"有两种可能：服务挂了，或者网络断了，或者上报代码有 bug —— 你分不清。拉模型里，这两种情况都会让 `up` 变成 0，**确定性来自主动询问**。
:::

## 4.2 抓取失败的完整后果

假设一个 target 挂了，Prometheus 的行为是：

| 时间 | 发生什么 |
|---|---|
| T+0 | 抓取超时（`scrape_timeout`，默认 10s） |
| T+0 | 写入 `up = 0`，同时写入 `scrape_duration_seconds`、`scrape_samples_scraped = 0` |
| T+0 | 该 target 上一次的所有序列被标记为 **stale**（写入一个特殊值 `staleNaN`） |
| T+15s | 再试一次，还是失败，`up` 继续是 0 |
| T+5m | `rate()` 之类的区间函数开始返回"无数据"，因为区间内没有有效样本了 |

这个 **stale marker** 机制很重要：它让 `rate()` 在目标消失后**停止返回旧值**，而不是一直返回"最后已知的速率"。如果没有它，你会看到一条永远平直的线，误以为服务还在正常跑。

::: warn 一个经典误判
`rate(http_requests_total[5m])` 在 target 挂掉 5 分钟后会变成空。此时如果你在 Grafana 里用 `sum(rate(...))`，图表会显示"下降"—— 但实际是数据消失了，不是流量下降。**永远把 `up` 和业务指标画在一起**，否则你分不清"没流量"和"没数据"。
:::

## 4.3 exporter 模式：不改代码也能有指标

绝大多数存量服务不会为了监控改代码。这时候用 **exporter**：一个独立进程，去读目标的状态，翻译成 Prometheus 格式暴露出来。

```text
┌──────────────┐   /metrics    ┌─────────────┐
│  Prometheus  │ ────────────→ │node_exporter│
└──────────────┘               └──────┬──────┘
                                      │ 读 /proc, /sys
                                      ↓
                                 操作系统
```

常用的 exporter：

| exporter | 采集什么 | 端口 |
|---|---|---|
| `node_exporter` | 主机 CPU/内存/磁盘/网络/文件系统 | 9100 |
| `cadvisor` / `kubelet` | 容器资源 | 8080 / 10250 |
| `mysqld_exporter` | MySQL 状态、复制延迟、连接数 | 9104 |
| `redis_exporter` | Redis 内存、命中率、连接 | 9121 |
| `blackbox_exporter` | 黑盒探测（HTTP/TCP/ICMP/DNS） | 9115 |
| `postgres_exporter` | PG 连接、慢查询、复制 | 9187 |
| `nginx-vts-exporter` | Nginx 请求、状态码 | 9913 |
| `kube-state-metrics` | K8s 对象状态（Deployment 副本数等） | 8080 |

**exporter 的两条使用原则：**

1. **一个 exporter 只干一件事。** 别写一个"万能 exporter"把所有系统的指标都塞进去，那会导致版本耦合、单点故障、升级困难。
2. **exporter 不存储、不聚合、不算业务逻辑。** 它只做"读 → 翻译"。所有计算留给 PromQL。把聚合逻辑写进 exporter 是最常见的反模式 —— 因为你在查询时就失去了灵活切片的可能。

## 4.4 什么时候可以用 push

拉模型有一个天然短板：**短命任务**。一个跑 3 秒的 CronJob，你 15 秒抓一次，永远抓不到。

Prometheus 提供的答案是 **Pushgateway**：

```bash
# 任务结束时推一下
echo "backup_last_success_timestamp $(date +%s)" | \
  curl --data-binary @- http://pushgateway:9091/metrics/job/backup/instance/db01
```

但 Pushgateway 有三个坑，必须知道：

| 坑 | 后果 | 解法 |
|---|---|---|
| 它**永久保存**最后一次推送 | 任务再也不跑了，指标还停在旧值 | 推一个 `*_last_success_timestamp`，用它做告警 |
| 它**不清理** | 旧的 `instance` 标签永远留着 | 任务名固定，用完 `DELETE` 接口清 |
| 它**掩盖了 up 语义** | `up` 永远是 1（因为 Prometheus 抓的是 Pushgateway） | 自己维护一个"最后成功时间"指标 |

::: warn 别把 Pushgateway 当"推送版 Prometheus"
它不是。它是一个"指标暂存架"，只适合**批处理任务的最终结果**。常驻服务用 Pushgateway，等于放弃了拉模型的全部好处（存活检测、抓取延迟、样本数校验）。
:::

判断标准很简单：

```text
任务存活时间 < 2 × scrape_interval ?
├── 是 → 用 Pushgateway（或者用 textfile collector）
└── 否 → 老老实实暴露 /metrics 让 Prometheus 来拉
```

## 4.5 一份能直接用的抓取配置

```yaml
global:
  scrape_interval: 15s          # 抓取间隔
  scrape_timeout: 10s           # 单次超时，必须 < interval
  evaluation_interval: 15s      # 规则求值间隔
  external_labels:              # 远程写/联邦时用于区分集群
    cluster: "prod-shanghai"
    replica: "a"

scrape_configs:
  # 主机指标
  - job_name: "node"
    static_configs:
      - targets: ["10.0.1.11:9100", "10.0.1.12:9100"]
        labels:
          env: "prod"
          role: "app"

  # 应用指标：走服务发现
  - job_name: "order-api"
    kubernetes_sd_configs:
      - role: pod
    relabel_configs:
      - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]
        action: keep
        regex: "true"
      - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_port]
        action: replace
        target_label: __address__
        regex: "(.+)"
        replacement: "${1}"

  # 黑盒探测：探测的是"能不能访问"，不是"服务自己的指标"
  - job_name: "blackbox-http"
    metrics_path: /probe
    params:
      module: [http_2xx]
    static_configs:
      - targets: ["https://example.com/health"]
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_target
      - source_labels: [__param_target]
        target_label: instance
      - target_label: __address__
        replacement: "blackbox-exporter:9115"
```

最后那段 relabel 是黑盒探测的标准套路，值得解释一下：它把"要探测的 URL"从 `__address__` 挪到 `__param_target`（作为查询参数传给 blackbox），再把 `__address__` 改成 blackbox 自己的地址。因为 Prometheus 要抓的是 blackbox，不是目标网站。

## 4.6 抓取间隔怎么定

这是一个经常被拍脑袋决定的参数，但它直接影响三件事：数据精度、存储成本、告警延迟。

| 间隔 | 适用 | 代价 |
|---|---|---|
| 5s | 核心交易链路 | 存储 ×3 |
| 15s | 默认，绝大多数场景 | 基准 |
| 30s | 非核心、大批量 | 告警延迟 +15s |
| 60s | 成本敏感、趋势类 | 短时尖峰看不见 |

有一条硬规则：**`scrape_timeout` 必须小于 `scrape_interval`**，否则抓取会重叠，Prometheus 会记一条 `scrape_timeout` 错误并跳过。默认 10s / 15s 是合理的，但如果你有慢 target（比如一个 `/metrics` 要 8 秒才返回），要么优化它，要么单独给它一个 job 用更长的间隔。

::: do 检查你的抓取健康度
```promql
# 抓取耗时分布（应该远小于 timeout）
histogram_quantile(0.99, sum by (job, le) (rate(scrape_duration_seconds_bucket[5m])))

# 每次抓到的样本数（突然变多 = 基数在涨）
sum by (job) (scrape_samples_scraped)

# 抓取失败率
sum by (job) (rate(up{job!=""}[5m]) == 0)
```
:::

## 4.7 这一章要记住的三件事

1. **拉取的核心价值是 `up`**：存活检测免费、确定、不需要额外机制。
2. **exporter 只做"读 → 翻译"**，不聚合、不算业务逻辑。
3. **Pushgateway 只给短命批处理任务用**，而且必须配"最后成功时间"告警。

下一章讲一个几乎所有人都会配错的东西：relabel。它看起来只是"改个标签"，实际上是 Prometheus 里最反直觉的机制 —— 因为它在**采集之前**执行，操作的是还没成为指标的"元数据"。
