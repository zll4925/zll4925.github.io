<!-- part: 第四部分　告警与 SLO -->
# 第 18 章　告警规则工程：从写表达式到写测试

写一条告警表达式只需要 30 秒。写一条**不误报、不漏报、能定位、能被处理**的告警，需要设计。

这一章把告警当成工程来做：结构、命名、`for` 的语义、模板、以及最被忽略的部分 —— **单元测试**。

## 18.1 一条告警的完整结构

```yaml
groups:
  - name: api-availability
    interval: 30s
    rules:
      - alert: ApiHighErrorRate
        expr: |
          sum by (job) (rate(http_requests_total{status=~"5.."}[5m]))
          /
          sum by (job) (rate(http_requests_total[5m]))
          > 0.05
        for: 5m
        keep_firing_for: 2m
        labels:
          severity: critical
          team: payments
          runbook: "https://wiki/runbook/api-error"
        annotations:
          summary: "{{ $labels.job }} 错误率 {{ $value | humanizePercentage }}"
          description: |
            过去 5 分钟 5xx 占比超过 5%。
            当前值：{{ $value | humanizePercentage }}
            实例：{{ $labels.instance }}
```

六个字段，每个都有讲究：

| 字段 | 作用 | 常见错误 |
|---|---|---|
| `expr` | 触发条件 | 没有 `by`，告警无法定位 |
| `for` | 持续多久才触发 | 省略（等于 0，任何抖动都报） |
| `keep_firing_for` | 恢复后继续保持多久 | 不设，导致告警反复横跳 |
| `labels` | 附加上下文 | 没有 `severity`，无法分级路由 |
| `annotations` | 人看的信息 | 只写"错误率高"，没说多高、在哪 |
| `runbook` | 处理手册链接 | 不写，新人值班只能干看 |

## 18.2 告警的三个状态

```text
        条件满足                持续 for 时长
inactive ────────→ pending ──────────────────→ firing
   ↑                  │                          │
   └──────────────────┴──────────────────────────┘
              条件不再满足（firing 时受 keep_firing_for 影响）
```

- **inactive**：条件不满足。
- **pending**：条件满足，但还没到 `for` 的时长。**这个状态是防误报的唯一手段。**
- **firing**：持续满足，已发送通知。

`for: 5m` 意味着：一个瞬时尖峰不会触发，必须持续 5 分钟。这 5 分钟就是"抖动过滤窗口"。

::: warn `for` 和窗口的关系
如果 `expr` 用了 `[5m]` 窗口，`for` 又是 `5m`，那么告警最快在问题开始 10 分钟后才触发（5 分钟填满窗口 + 5 分钟持续）。

所以：**窗口越平滑，`for` 可以越短。** 常见组合：

| 窗口 | `for` | 总延迟 |
|---|---|---|
| `[1m]` | `5m` | 6m（抖动多） |
| `[5m]` | `2m` | 7m（平衡） |
| `[10m]` | `1m` | 11m（最稳，延迟大） |
:::

## 18.3 `keep_firing_for`：治告警横跳

这个字段是 Prometheus 2.42 加的，解决一个老问题：

```text
T1: 错误率 6% → 触发
T2: 错误率 4% → 恢复
T3: 错误率 7% → 再次触发
```

在 `T2`，告警会发一条"已恢复"，`T3` 又发一条"触发"。值班的人在 5 分钟内收到四条通知，其中两条是噪音。

`keep_firing_for: 5m` 表示：条件恢复后，继续保持 firing 状态 5 分钟。如果 5 分钟内又满足，就当没恢复过。

**这条配置能减少 30%～50% 的告警噪音。** 建议所有 `critical` 告警都配上。

## 18.4 告警命名规范

一条告警名字应该在通知里就说明"什么东西坏了"：

```text
<组件><问题><程度>
ApiHighErrorRate        ✅
InstanceDown            ✅
DiskWillFillIn4Hours    ✅
alert_1                 ❌
HighCPU                 ❌（哪个 CPU？多高算高？）
```

推荐模式：`<对象><症状>`，用 CamelCase。避免用"warning"、"critical"这种带级别的词（级别在 `labels.severity` 里）。

## 18.5 一个能直接用的规则文件

下面这份覆盖了 90% 的常见场景，可以当作模板：

```yaml
groups:
  # ---------- 可用性 ----------
  - name: availability
    rules:
      - alert: InstanceDown
        expr: up == 0
        for: 2m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }} 不可达"
          description: "job={{ $labels.job }} 已连续 2 分钟抓取失败"

      - alert: TargetMissing
        expr: absent(up{job=~"node|api"})
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.job }} 的采集目标完全消失"
          description: "可能是配置被删或服务发现失效"

  # ---------- 资源 ----------
  - name: resource
    rules:
      - alert: DiskWillFillIn4Hours
        expr: |
          predict_linear(node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"}[6h], 4*3600) < 0
          and
          node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"} > 0
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} {{ $labels.mountpoint }} 预计 4 小时内写满"
          description: "当前剩余 {{ $value | humanize1024 }}B"

      - alert: MemoryPressure
        expr: |
          (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) > 0.95
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} 内存使用率 > 95%"

  # ---------- 应用 ----------
  - name: application
    rules:
      - alert: ApiHighErrorRate
        expr: |
          (
            sum by (job) (rate(http_requests_total{status=~"5.."}[5m]))
            or
            sum by (job) (rate(http_requests_total[5m])) * 0
          )
          /
          sum by (job) (rate(http_requests_total[5m]))
          > 0.05
        for: 3m
        keep_firing_for: 3m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.job }} 5xx 占比 {{ $value | humanizePercentage }}"
          description: "超过阈值 5%，持续 3 分钟"

      - alert: ApiLatencyHigh
        expr: |
          histogram_quantile(0.99,
            sum by (job, le) (rate(http_request_duration_seconds_bucket[5m]))
          ) > 1
        for: 5m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.job }} P99 延迟 {{ $value }}s"

      - alert: NoTraffic
        expr: |
          sum by (job) (rate(http_requests_total[10m])) == 0
          and
          sum by (job) (rate(http_requests_total[1h] offset 1d)) > 0
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.job }} 没有流量了"
          description: "昨天同期有流量，现在为 0 —— 可能是上游断了或路由错了"
```

最后一条 `NoTraffic` 值得单独说：**"没有流量"比"错误率高"更难发现**，因为所有基于比率的指标都变成 0/0。这个查询用"昨天同期有流量"做对比，能抓到"服务还在但没人访问"的情况。

## 18.6 告警的单元测试（最被忽略的部分）

Prometheus 提供了 `promtool test rules`，可以像写单测一样测告警：

```yaml
# tests/api_alerts.yml
rule_files:
  - ../rules/api.yml

evaluation_interval: 1m

tests:
  - interval: 1m
    input_series:
      # 格式：series_name{labels} 值序列
      # 0+10x10 表示从 0 开始，每次加 10，共 10 次
      - series: 'http_requests_total{job="api",status="200"}'
        values: "0+100x30"
      - series: 'http_requests_total{job="api",status="500"}'
        values: "0+10x30"     # 错误率 10/110 ≈ 9%

    alert_rule_test:
      - eval_time: 10m
        alertname: ApiHighErrorRate
        exp_alerts:
          - exp_labels:
              severity: critical
              job: api
            exp_annotations:
              summary: "api 5xx 占比 9.09%"
```

跑测试：

```bash
promtool test rules tests/api_alerts.yml
```

::: tip 为什么告警必须写测试
因为告警的错误**不会立刻暴露**。一条写错的告警，可能三个月不触发，然后在真正出事的那天也不触发 —— 而你因为"有这个告警"而没有做别的准备。

测试能覆盖三类错误：
1. 表达式永远为假（阈值写错、标签写错）；
2. `for` 时长不对（该报的没报，或报得太晚）；
3. 标签缺失（告警无法定位到具体实例）。

这三类只要测一次，就能永久防住。
:::

测试还能验证"不该报的时候没报"：

```yaml
      - eval_time: 10m
        alertname: ApiHighErrorRate
        exp_alerts: []          # 期望没有告警
```

## 18.7 告警质量的自检清单

上线前逐条问：

| 问题 | 不合格的例子 |
|---|---|
| 收到这条告警，我知道该做什么吗？ | "CPU 高" —— 然后呢？ |
| 它指向一个具体对象吗？ | 没有 `by`，只说"某个服务有问题" |
| 它有明确的阈值来源吗？ | 阈值是抄的 |
| 它的误报率可接受吗？ | 每天报 3 次假警 |
| 它和别的告警重复吗？ | 同时报"实例挂了"和"服务不可用" |
| 它够快吗？ | 出事 30 分钟才报 |
| 它有 runbook 吗？ | 新人值班只能干看 |

**"收到这条告警，我知道该做什么吗？"** 这一条是分水岭。答不上来的告警，不应该存在。

## 18.8 这一章要记住的四件事

1. **`for` 是防误报的核心**，`keep_firing_for` 是治横跳的核心，两个都要配。
2. **告警必须有 `by` 到可定位粒度**，否则收到也不知道去哪看。
3. **"没流量"要单独告警**，比率类指标在零流量时会变成 0/0。
4. **告警要写测试**，否则错误会潜伏到出事那天。

下一章讲降噪。告警写对了只是第一步，**怎么让它们不把值班的人逼疯**是另一门手艺。
