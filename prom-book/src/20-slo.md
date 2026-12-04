# 第 20 章　SLO：告警阈值到底该定多少

前面所有章节都绕开了一个问题：**"CPU > 80% 就告警"，这个 80% 是哪来的？**

大多数时候答案是"抄的"、"感觉的"、"上家公司的"。这一章给你一个可推导的答案：SLO。

## 20.1 三个词，一句话分清

| 词 | 定义 | 谁来定 | 例子 |
|---|---|---|---|
| **SLI**（指标） | 你实际测量到的东西 | 工程 | "过去 5 分钟成功请求占比 = 99.95%" |
| **SLO**（目标） | 你给自己定的内部目标 | 工程 + 产品 | "99.9% 的请求在 300ms 内成功" |
| **SLA**（协议） | 对客户的承诺，违反要赔钱 | 商务 + 法务 | "月度可用性 99.5%，否则退款 10%" |

关系是：**SLO 必须比 SLA 严格**。SLA 是 99.5%，SLO 应该是 99.9% —— 中间那 0.4% 是你的缓冲，用来在违约前发现问题。

::: warn 不要把 SLO 当 SLA 对外承诺
SLO 是内部工具，用来做决策（要不要停止发布、要不要加机器）。一旦对外承诺，它就不再是工具，而是法律义务。**这两件事必须分开。**
:::

## 20.2 好的 SLI 长什么样

一个可用的 SLI 必须满足四个条件：

| 条件 | 说明 | 反例 |
|---|---|---|
| 比率，不是绝对值 | 便于跨规模比较 | "错误数 < 100" |
| 从用户视角出发 | 用户感知到的才算 | "CPU < 80%" |
| 有明确的"好"与"坏" | 可二值判定 | "响应比较快" |
| 可测量、低延迟 | 能实时算出来 | "用户满意度"（要调研） |

标准的 SLI 模板：

```text
SLI = 好事件数 / 总事件数
```

比如：

```promql
# 可用性 SLI：非 5xx 的比例
sum(rate(http_requests_total{status!~"5.."}[5m]))
/
sum(rate(http_requests_total[5m]))

# 延迟 SLI：300ms 内完成的比例（用 Histogram 的桶）
sum(rate(http_request_duration_seconds_bucket{le="0.3"}[5m]))
/
sum(rate(http_request_duration_seconds_count[5m]))
```

第二个是**关键技巧**：用 Histogram 的桶直接算"达标比例"，比用 P99 稳定得多（第 12 章讲过原因）。

::: tip 为什么延迟 SLI 要用"比例"而不是"P99"
- P99 需要插值，在桶边界附近会跳变；
- P99 不能聚合（跨实例求平均是错的）；
- "99% 请求 < 300ms" 和 SLO 的表述完全一致，不需要换算。

**P99 适合展示，比例适合定 SLO。**
:::

## 20.3 错误预算：SLO 的另一半

SLO 是 99.9%，意味着**你可以失败 0.1%**。这 0.1% 就是**错误预算（error budget）**。

```text
错误预算 = (1 - SLO) × 时间窗口
```

| SLO | 28 天窗口的预算 | 折算 |
|---|---|---|
| 99% | 6.72 小时 | 约 403 分钟 |
| 99.9% | 40.3 分钟 | |
| 99.95% | 20.2 分钟 | |
| 99.99% | 4.03 分钟 | |

这张表值得盯着看一会儿。**99.99% 意味着一个月只能挂 4 分钟** —— 这需要极高的工程投入，不是"多加两台机器"能做到的。

::: warn 别一上来就定 99.99%
这是最常见的错误。团队定了 99.99%，第一个月就烧完了预算，然后：
- 要么放弃 SLO（SLO 变成摆设）；
- 要么停止所有发布（业务停摆）。

**新服务从 99% 开始，稳定后再往上提。** 让 SLO 成为一个"能达成但需要努力"的目标，而不是一个必然失败的口号。
:::

## 20.4 燃烧率：把预算变成告警

有了预算，就能算"烧得多快"。**燃烧率（burn rate）**的定义是：

```text
burn_rate = 实际错误率 / 允许的错误率
          = error_rate / (1 - SLO)
```

- `burn_rate = 1`：正好在窗口结束时烧完预算。
- `burn_rate = 2`：速度是 2 倍，窗口一半时烧完。
- `burn_rate = 14.4`：1 小时烧掉 2% 的月预算。

**为什么用燃烧率而不是错误率？** 因为同一个错误率，对不同 SLO 的严重程度完全不同。0.5% 的错误率对 99% 的 SLO 是"还有余量"，对 99.9% 的 SLO 是"5 倍超额"。

## 20.5 多窗口多燃烧率：Google 的推荐方案

单一阈值有个两难：**窗口短则误报多，窗口长则发现慢**。

Google SRE Workbook 的方案是**同时用长窗口和短窗口**：

```text
长窗口回答"是否严重"（用足够多的数据避免误判）
短窗口回答"是否还在发生"（避免问题已恢复还报警）
两个都满足才告警。
```

| 长窗口 | 短窗口 | 燃烧率阈值 | 消耗预算 | 动作 |
|---|---|---|---|---|
| 1 小时 | 5 分钟 | 14.4 | 2% | **page**（立即叫人） |
| 6 小时 | 30 分钟 | 6 | 5% | **page** |
| 3 天 | 6 小时 | 1 | 10% | **ticket**（工单） |

为什么是这几个数？因为它们对应"在 1 小时内烧掉月预算的 2%"这类可解释的语义：

```text
burn_rate 14.4 × 1h = 14.4 小时预算
月预算 = 28 × 24 × 0.001 = 0.672 小时
14.4 / 0.672 ≈ 21.4 ... 
```

更准确地说，14.4 的来源是：`1 小时 / 28 天 × 100 / 2 ≈ 14.4`。意思是"如果按这个速度烧 1 小时，相当于烧掉 2% 的月预算"。

## 20.6 PromQL 实现

**第一步：定义 SLI，物化成 Recording Rule。**

```yaml
groups:
  - name: slo
    interval: 30s
    rules:
      # 好事件比例（5 分钟窗口）
      - record: job:sli_availability:ratio5m
        expr: |
          sum by (job) (rate(http_requests_total{status!~"5.."}[5m]))
          /
          sum by (job) (rate(http_requests_total[5m]))

      # 长窗口（1 小时）
      - record: job:sli_availability:ratio1h
        expr: |
          sum by (job) (rate(http_requests_total{status!~"5.."}[1h]))
          /
          sum by (job) (rate(http_requests_total[1h]))

      # 6 小时
      - record: job:sli_availability:ratio6h
        expr: |
          sum by (job) (rate(http_requests_total{status!~"5.."}[6h]))
          /
          sum by (job) (rate(http_requests_total[6h]))

      # 3 天
      - record: job:sli_availability:ratio3d
        expr: |
          sum by (job) (rate(http_requests_total{status!~"5.."}[3d]))
          /
          sum by (job) (rate(http_requests_total[3d]))
```

**第二步：用燃烧率写告警。**

```yaml
  - name: slo-burn
    rules:
      # 快烧：1 小时窗口，燃烧率 > 14.4，且 5 分钟窗口也确认
      - alert: SLOBurnRateCritical
        expr: |
          (1 - job:sli_availability:ratio1h) / (1 - 0.999) > 14.4
          and
          (1 - job:sli_availability:ratio5m) / (1 - 0.999) > 14.4
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "{{ $labels.job }} 正在快速消耗错误预算"
          description: "燃烧率 {{ $value | printf \"%.1f\" }}x，1 小时窗口"

      # 慢烧：3 天窗口，燃烧率 > 1
      - alert: SLOBurnRateSlow
        expr: |
          (1 - job:sli_availability:ratio3d) / (1 - 0.999) > 1
          and
          (1 - job:sli_availability:ratio6h) / (1 - 0.999) > 1
        for: 30m
        labels:
          severity: warning
        annotations:
          summary: "{{ $labels.job }} 预算消耗速度超过可持续水平"
```

注意 `1 - 0.999` 就是"允许的错误率"，这个常数要跟着 SLO 一起改。

::: warn 别在告警里直接用 `rate(...[28d])`
28 天窗口的 `rate` 会扫描 28 天的全部数据，查询极慢。**必须用预设窗口的 Recording Rule**（1h / 6h / 3d），别在告警求值时现算。
:::

## 20.7 一个完整的 SLO 文档模板

SLO 不只是一条告警，它是一份需要被 review 的文档：

```yaml
service: order-api
owner: payments-team
slo:
  - name: availability
    description: "订单创建接口的成功率"
    sli:
      ratio: "非 5xx 请求数 / 总请求数"
      source: "http_requests_total"
    target: 0.999
    window: 28d
    error_budget: "40.3 分钟/28天"
    consequences: |
      预算剩余 < 25%：冻结非紧急发布
      预算耗尽：全部发布需 SRE 审批
  - name: latency
    description: "订单创建接口的响应速度"
    sli:
      ratio: "300ms 内完成的请求数 / 总请求数"
      source: "http_request_duration_seconds_bucket{le=\"0.3\"}"
    target: 0.99
    window: 28d
```

**`consequences` 这一段是 SLO 的灵魂。** 没有后果的 SLO 只是一张图，不会改变任何人的行为。

## 20.8 五个常见错误

| 错误 | 后果 | 改法 |
|---|---|---|
| SLO 定太高（99.99%） | 永远不达标，团队放弃 | 从 99% 起步，逐季提升 |
| 用平均值算 SLI | 掩盖长尾 | 用比率（达标数/总数） |
| 多个 SLI 混成一个 | 无法定位 | 可用性、延迟分开定 |
| SLO 没有 consequences | 不影响决策 | 写清楚预算耗尽后发生什么 |
| 季度不复盘 | SLO 与现实脱节 | 每季度 review 一次 |

## 20.9 这一章要记住的四件事

1. **SLI 用比率**（达标数/总数），不用平均值、不用 P99。
2. **错误预算是 SLO 的另一半**：99.9% 意味着 28 天只能挂 40 分钟。
3. **用燃烧率而不是错误率告警**，因为它和 SLO 绑定，语义清晰。
4. **多窗口（长 + 短）才能兼顾"不误报"和"不漏报"**。

到这里第四部分结束。下一部分讲"看得见"：仪表盘怎么设计、日志怎么组织、链路怎么串起来。这三件事决定了出事时你能多快找到答案。
