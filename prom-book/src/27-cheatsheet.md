# 第 27 章　速查表

值班时可以翻的一页纸。所有内容都在前面章节有详细解释，这里只留"怎么做"。

## 27.1 PromQL：二十条覆盖 90% 的场景

```promql
# ---------- 看现状 ----------
metric{label="v"}                                  # 当前值
metric{label=~"re.*"}                              # 正则（全锚定！）
count by (__name__)({__name__!=""})                # 哪些指标存在
topk(10, count by (__name__)({__name__!=""}))      # 谁的序列最多（基数体检第一条）

# ---------- 速率 ----------
rate(counter[5m])                                  # 每秒速率（窗口 ≥ 4×抓取间隔）
increase(counter[1h])                              # 窗口内增量
irate(counter[5m])                                 # 最后两点的瞬时速率（不看趋势）
delta(gauge[5m])                                   # Gauge 首尾差
deriv(gauge[1h])                                   # Gauge 拟合斜率
predict_linear(gauge[6h], 4*3600)                  # 预测 4 小时后

# ---------- 聚合 ----------
sum by (job)(rate(x[5m]))                          # 按 job 求和（先 rate 后 sum！）
sum without (instance)(x)                          # 黑名单式聚合
count(up == 0)                                     # 有多少目标挂了
topk(3, rate(x[5m]))                               # 前 3 名（保留原始标签）

# ---------- 比率 ----------
sum(rate(x{status=~"5.."}[5m]))
  / sum(rate(x[5m]))                               # 错误率
sum(rate(x_bucket{le="0.3"}[5m]))
  / sum(rate(x_count[5m]))                         # 300ms 内完成的比例（推荐）
avg_over_time(up[1h])                              # 过去 1 小时可用率

# ---------- 分位数 ----------
histogram_quantile(0.99,
  sum by (le)(rate(x_bucket[5m])))                 # P99（必须 by (le)）

# ---------- 缺失 ----------
absent(up{job="api"})                              # 序列完全不存在
absent(rate(x[10m]))                               # 指标停止上报
sum by (job)(rate(x[5m])) or sum by (job)(y) * 0   # 补零，避免断线

# ---------- 时间对比 ----------
rate(x[5m]) - rate(x[5m] offset 1h)                # 与 1 小时前比
rate(x[5m]) / rate(x[5m] @ end())                  # 归一化到图表终点
max_over_time(rate(x[5m])[1h:1m])                  # 子查询：1 小时内的峰值

# ---------- 逻辑 ----------
x and on(job)(up == 1)                             # 只要"有目标在跑"的
x unless on(job)(y)                                # 排除
(x > 0.05)                                         # 过滤（丢序列）
(x > bool 0.05)                                    # 布尔化（保留序列，值 0/1）
```

## 27.2 六个"千万别"

| 别写 | 为什么 | 改写 |
|---|---|---|
| `rate(gauge[5m])` | Gauge 不是累计量 | `deriv()` 或直接看值 |
| `rate(up[5m])` | 0/1 的 Gauge | `avg_over_time(up[5m])` |
| `rate(sum(x)[5m])` | 重启时凭空多算 | `sum(rate(x[5m]))` |
| `avg(histogram_quantile(...))` | 分位数不可平均 | `histogram_quantile(0.99, sum by (le)(...))` |
| `metric == 0` 判断"没有" | 序列不存在时返回空 | `absent(metric)` |
| `{job!="web"}` 想排除 | 会包含"没有 job 标签"的 | 加 `, job!=""` |

## 27.3 配置：一份能跑的最小骨架

```yaml
global:
  scrape_interval: 15s
  scrape_timeout: 10s              # 必须 < interval
  evaluation_interval: 15s
  external_labels:
    cluster: "prod"
    replica: "a"                   # 双副本时区分

scrape_configs:
  - job_name: "node"
    static_configs:
      - targets: ["10.0.1.11:9100"]

  - job_name: "app"
    kubernetes_sd_configs: [{role: pod}]
    relabel_configs:
      # 只抓带注解的
      - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]
        action: keep
        regex: "true"
      # 用注解端口替换地址
      - source_labels: [__address__, __meta_kubernetes_pod_annotation_prometheus_io_port]
        action: replace
        regex: "([^:]+)(?::\d+)?;(\d+)"
        replacement: "$1:$2"
        target_label: __address__
      # K8s Label 变成指标标签
      - action: labelmap
        regex: __meta_kubernetes_pod_label_(.+)

    metric_relabel_configs:
      # 丢无用指标
      - source_labels: [__name__]
        action: drop
        regex: "go_memstats_.*|go_gc_.*"
      # 丢高基数标签
      - regex: "container_id|pod_template_hash"
        action: labeldrop

rule_files:
  - "rules/*.yml"

alerting:
  alertmanagers:
    - static_configs:
        - targets: ["alertmanager:9093"]
```

## 27.4 告警规则模板

```yaml
groups:
  - name: app
    rules:
      - alert: ApiHighErrorRate
        expr: |
          (
            sum by (job)(rate(http_requests_total{status=~"5.."}[5m]))
            or
            sum by (job)(rate(http_requests_total[5m])) * 0
          )
          / sum by (job)(rate(http_requests_total[5m])) > 0.05
        for: 3m                    # 必须有
        keep_firing_for: 3m        # 治横跳
        labels:
          severity: critical       # critical / warning / info
          team: payments
          runbook: "https://wiki/runbook/api-error"
        annotations:
          summary: "{{ $labels.job }} 5xx 占比 {{ $value | humanizePercentage }}"
          description: "持续 3 分钟超过 5%"
```

**上线前检查这七条：**

1. 有 `for` 吗？
2. 有 `labels.severity` 吗？
3. 有 `annotations.summary` 吗？
4. 聚合有 `by` 吗（能定位到具体对象）？
5. 没有用 `irate` / `topk` 吗？
6. `histogram_quantile` 有 `by (le)` 吗？
7. 跑过 `promtool check rules` 和单元测试吗？

## 27.5 SLO 与燃烧率

```text
错误预算 = (1 − SLO) × 窗口
burn_rate = 实际错误率 / (1 − SLO)
```

| SLO | 28 天预算 | 1 小时烧完预算需要的错误率 |
|---|---|---|
| 99% | 6.72 小时 | 100% |
| 99.9% | 40.3 分钟 | 100% |
| 99.95% | 20.2 分钟 | 100% |
| 99.99% | 4.03 分钟 | 100% |

**多窗口告警（Google SRE Workbook）：**

| 长窗口 | 短窗口 | 燃烧率 | 消耗预算 | 动作 |
|---|---|---|---|---|
| 1h | 5m | 14.4 | 2% | page |
| 6h | 30m | 6 | 5% | page |
| 3d | 6h | 1 | 10% | ticket |

```promql
# 快烧（page）
(1 - job:sli:ratio1h) / 0.001 > 14.4
and (1 - job:sli:ratio5m) / 0.001 > 14.4
```

## 27.6 容量公式

```text
样本速率  samples/s ≈ series / scrape_interval × 2
内存      mem ≈ series × 4 KB × 1.5
磁盘      disk ≈ samples/s × 86400 × days × 1.5 B
```

| 规模 | series | CPU | 内存 | 磁盘（15 天） |
|---|---|---|---|---|
| 小 | < 10 万 | 2 核 | 4 GB | 50 GB |
| 中 | 10–50 万 | 4 核 | 8–16 GB | 100 GB |
| 大 | 50–200 万 | 8 核 | 32 GB | 200 GB |
| 超大 | > 200 万 | 分片 | — | — |

**四条扩容信号：**

```promql
prometheus_tsdb_head_series > 1500000                        # 序列接近上限
histogram_quantile(0.99, rate(prometheus_engine_query_duration_seconds_bucket[5m])) > 10   # 查询变慢
rate(prometheus_target_scrapes_exceeded_timeout_total[5m]) > 0                             # 抓取超时
prometheus_rule_group_last_duration_seconds > prometheus_rule_group_interval_seconds * 0.5 # 规则跟不上
```

## 27.7 排查：指标异常时的下钻顺序

```text
① 是不是真的有问题？
   └─ 看 SLI / 错误率 / 可用率，不看 CPU

② 影响谁？多大范围？
   └─ sum by (job)(...)，再 sum by (job, status)(...)

③ 什么时候开始的？
   └─ 看 annotation（发布/配置变更），用 offset 对比昨天同期

④ 是"变慢"还是"变少"还是"变错"？
   ├─ 变慢 → P99 + 直方图热力图 → 定位到服务
   ├─ 变少 → rate 下降 → 上游？路由？Pod 挂了？
   └─ 变错 → 5xx 分类（4xx 是客户端问题，5xx 才是服务问题）

⑤ 定位到服务后
   ├─ 资源：CPU throttling / 内存 / 连接池 / 磁盘 IO
   ├─ 依赖：下游延迟、DB 慢查询、缓存命中率
   └─ 链路：Tempo 里找最长的 span（不是最深的）

⑥ 最后才看日志
   └─ 按 trace_id 精确查，不要全文 grep
```

**五个"看起来是 Prometheus 问题"的假象：**

| 现象 | 真实原因 |
|---|---|
| 图上断线 | 目标挂了 / 超过 lookback delta / 序列消失了 |
| 数值突然翻倍 | 重复采集（两个 job 抓同一个 target） |
| 曲线呈锯齿 | Counter 重启 / 抓取间隔不稳定 |
| `rate` 为空 | 窗口内样本 < 2（窗口太小或抓取失败） |
| 总和小于各部分之和 | 有序列没被采集到（`up=0`） |

## 27.8 出事时 30 秒清单

```text
□ 1. 确认影响面：错误率多少？影响哪些用户？还在恶化吗？
□ 2. 最近 30 分钟有变更吗？（发布、配置、扩缩容、DB 变更）
□ 3. 是单点还是全局？（单点 → 摘掉；全局 → 找共性依赖）
□ 4. 能不能先止损？（回滚 / 限流 / 扩容 / 切流）
□ 5. 止损之后再查根因 —— 顺序不能反
□ 6. 记录时间线：什么时候发现、做了什么、什么时候恢复
```

**前三条决定你能不能快速止血，第 5 条决定你会不会在慌乱中把问题搞大。**

## 27.9 术语表

| 术语 | 一句话 |
|---|---|
| **Series** | 指标名 + 标签集合，唯一确定一条时间线 |
| **Cardinality** | 一个指标包含多少条 series |
| **Scrape** | Prometheus 主动拉取一次 `/metrics` |
| **Exporter** | 把某个系统的状态翻译成 Prometheus 格式的进程 |
| **Relabel** | 抓取前后对标签做增删改 |
| **Recording Rule** | 预计算查询结果，存成新指标 |
| **TSDB** | Prometheus 内置的时序数据库 |
| **WAL** | 预写日志，崩溃恢复用 |
| **Compaction** | 合并小 block、清理墓碑 |
| **SLI / SLO / SLA** | 实际指标 / 内部目标 / 对外承诺 |
| **Error Budget** | `(1 − SLO) × 窗口`，允许的失败量 |
| **Burn Rate** | 错误率 / 允许错误率，预算消耗速度 |
| **Exemplar** | 指标样本上附带的 trace_id，用于跳转 |
| **Tail Sampling** | 请求结束后再决定是否保留 trace |
| **RED** | Rate / Errors / Duration，服务视角 |
| **USE** | Utilization / Saturation / Errors，资源视角 |

## 27.10 一句话总结全书

::: tip 如果只记一句话
**监控的价值不在于"能看到多少"，而在于"出事时能多快定位"。**
所以：指标要少而准，标签要有界，告警要可行动，仪表盘要指向下一步。

工具会换，这四条不会。
:::
