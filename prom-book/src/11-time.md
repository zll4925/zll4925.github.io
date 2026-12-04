# 第 11 章　时间维度：offset、@ 与子查询

前面所有查询都隐含了一个前提：**在"现在"求值**。但实际工作里，大量需求是"和昨天比""和发布前比""看一周的趋势"。这些需求都需要显式控制时间。

PromQL 提供了三个工具，但它们的分工经常被搞混：

| 工具 | 作用 | 语法 |
|---|---|---|
| `offset` | 把查询**整体平移**一段时间 | `x offset 1h` |
| `@` | 把查询**钉死**在某个时间点 | `x @ 1735689600` |
| 子查询 | 对一段时间的**计算结果**再做区间运算 | `x[1h:1m]` |

## 11.1 offset：相对平移

```promql
# 1 小时前的 QPS
rate(http_requests_total[5m] offset 1h)

# 和 1 小时前相比，涨了多少
rate(http_requests_total[5m])
  - rate(http_requests_total[5m] offset 1h)
```

`offset` 必须紧跟在**选择器或区间**后面，不是整个表达式：

```promql
# 对
rate(http_requests_total[5m] offset 1h)
http_requests_total offset 1h

# 错（语法错误）
rate(http_requests_total[5m]) offset 1h
```

::: warn 图上的 "offset" 会随时间滑动
如果你在 Grafana 上看 24 小时的图，`offset 1d` 意味着"每个点都取它自己 1 天前的值"。这通常正是你想要的（同期对比）。但如果你想"用今天的总量对比昨天的总量"，那就需要 `@`，否则两个数的时间基准是不一样的。
:::

常见用途：

```promql
# 日环比
sum(rate(http_requests_total[5m])) / sum(rate(http_requests_total[5m] offset 1d))

# 周同比（对齐到同一星期几）
sum(rate(http_requests_total[5m])) / sum(rate(http_requests_total[5m] offset 7d))

# 发布前后对比（假设发布在 30 分钟前）
sum(rate(http_requests_total[1m]))
  / sum(rate(http_requests_total[1m] offset 30m))
```

## 11.2 `@`：绝对时间锚点

`offset` 是"相对于求值时刻"，`@` 是"绝对固定"。区别在画图时特别明显：

```text
查询 A: rate(x[5m] offset 1h)
  → 图上每个点，取它自己 1 小时前的值（两条平行曲线）

查询 B: rate(x[5m] @ 1735689600)
  → 图上所有点，都是同一个固定时刻的值（一条水平线）
```

`@` 的三个特殊参数：

```promql
x @ start()      # 图表时间范围的起点
x @ end()        # 图表时间范围的终点
x @ 1735689600   # Unix 时间戳
```

**`@ end()` 是"基准对比"的标准做法**：

```promql
# 当前值 / 图表结束时的值 —— 用来做"归一化曲线"
rate(http_requests_total[5m]) / rate(http_requests_total[5m] @ end())
```

这样每条曲线在图表终点都等于 1，可以直观看出"谁涨得快"。

::: note `@` 和 `offset` 可以叠加，顺序有讲究
```promql
x @ end() offset 1d     # 先取图表终点，再往前推 1 天 → 昨天的同一时刻
x offset 1d @ end()     # 等价，PromQL 内部处理顺序相同
```
两者等价，但写 `@ end() offset 1d` 更直观。**推荐这个顺序**，因为它读起来就是"终点往前一天"。
:::

一个实战：**发布对比面板**。

```promql
# 当前版本错误率
sum(rate(http_requests_total{status=~"5.."}[5m])) by (job)
  / sum(rate(http_requests_total[5m])) by (job)

# 上一个版本的错误率（用固定时间戳，发布时刻）
sum(rate(http_requests_total{status=~"5.."}[5m] @ 1735689600)) by (job)
  / sum(rate(http_requests_total[5m] @ 1735689600)) by (job)
```

把两条画在一起，发布是否引入了回归，一眼就能看出来。

## 11.3 子查询：对"计算结果"再做区间运算

这是 PromQL 里最容易让人困惑的语法。先看一个需求：

> 我想知道"过去 1 小时里，QPS 的最高值是多少"。

直觉写法是 `max_over_time(rate(http_requests_total[5m])[1h])`，但这是**语法错误** —— `rate()` 返回的是瞬时向量，不能加 `[1h]`。

正确写法用**子查询**：

```promql
max_over_time(rate(http_requests_total[5m])[1h:1m])
```

语法是 `表达式[范围:步长]`。它的含义是：

```text
在过去 1 小时内，每隔 1 分钟，
  计算一次 rate(http_requests_total[5m])，
  得到一个瞬时向量，
然后把这一串向量收集起来，交给 max_over_time。
```

也就是：**子查询 = 在时间轴上反复求值一个表达式，把结果当成区间向量。**

```text
时间轴 ──────────────────────────────────→
         T-1h        T-30m        T
          │            │           │
rate()[5m] 的求值点:  ● ● ● ● ● ● ● ● ● ...  （每 1 分钟一个）
          └────── 这些结果构成一个区间向量 ──────┘
                              ↓
                    max_over_time(...) 取最大
```

### 子查询的步长怎么选

| 步长 | 效果 | 代价 |
|---|---|---|
| 等于抓取间隔（15s） | 最精确 | 计算量 ×4 |
| 1m | 推荐默认 | 平衡 |
| 5m | 快，但可能错过尖峰 | 低 |

步长太大会漏掉尖峰（因为只在离散点求值），太小会浪费算力。经验值：**步长 = 抓取间隔 × 4**。

### 三个高频用法

```promql
# 1. 过去 6 小时的 P99 峰值（先算 rate 再取最大）
max_over_time(
  histogram_quantile(0.99, sum by (le) (rate(http_duration_bucket[5m])))[6h:1m]
)

# 2. 一段时间内的平均 QPS（注意不是 rate 的平均，而是先算再平均）
avg_over_time(rate(http_requests_total[5m])[1h:1m])

# 3. 找出"过去 1 小时里有几分钟错误率超过 1%"
count_over_time(
  (sum(rate(http_requests_total{status=~"5.."}[5m]))
   / sum(rate(http_requests_total[5m])) > 0.01)[1h:1m]
) * 1  # 单位是分钟
```

第三个查询是 SLO 计算的基础，第 19 章会用到。

::: warn 子查询很贵
`max_over_time(rate(x[5m])[24h:15s])` 相当于求值 5760 次，每次扫 5 分钟的数据。在几百万序列的实例上，这个查询能跑几分钟甚至超时。

优化手段：加大步长、缩小外层范围、把结果预先用 Recording Rule 算好。
:::

## 11.4 Recording Rule：把子查询"物化"

如果某个复杂查询要反复用（仪表盘、告警），不要每次都算 —— 用 Recording Rule 预先算好，存成一个新指标：

```yaml
groups:
  - name: sli
    interval: 1m
    rules:
      - record: job:http_requests:rate5m
        expr: sum by (job) (rate(http_requests_total[5m]))

      - record: job:http_errors:ratio5m
        expr: |
          sum by (job) (rate(http_requests_total{status=~"5.."}[5m]))
          /
          sum by (job) (rate(http_requests_total[5m]))
```

之后查询就变成 `job:http_errors:ratio5m`，毫秒级返回。

命名约定（社区通用，值得遵守）：

```text
level:metric:operation
  │      │       └── rate5m / ratio / sum
  │      └────────── 原始指标名（去掉 _total）
  └───────────────── 聚合层级（job / instance / cluster）
```

比如 `job:http_requests:rate5m`、`instance:node_cpu:avg_rate5m`。

::: tip Recording Rule 的三条实践
1. **只物化"被反复查询"的指标**，不要给每个查询都建规则，否则 Prometheus 自己算不过来。
2. **规则里加 `by` 时，保留排查需要的维度**，不要一上来就 `sum(...)` 到底。
3. **规则产生的指标也会占基数**，命名要规范，避免和下一条规则冲突。
:::

## 11.5 时区与"今天"

PromQL 的所有时间函数（`hour()`、`day_of_week()`）默认用 **UTC**。如果你的告警要在"北京时间 9 点"触发，需要手动加 8 小时：

```promql
# 北京时间 9:00-18:00
hour() + 8 >= 9 and hour() + 8 < 18
```

或者在 Prometheus 启动参数里设 `--timezone`（较新版本支持）。但更稳妥的做法是**用 UTC 定义业务窗口**，写清楚注释，别依赖时区设置。

## 11.6 这一章要记住的四件事

1. **`offset` 是相对平移，`@` 是绝对锚定**，画图时行为完全不同。
2. **`@ end()` 是做"基准归一化"的标准写法**。
3. **子查询 `expr[1h:1m]` 对计算结果再做区间运算**，步长取抓取间隔的 4 倍。
4. **反复用的复杂查询物化成 Recording Rule**，别让仪表盘每次都算。

下一章专讲 `histogram_quantile`。它是 Prometheus 里"看起来最简单、用起来最容易错"的函数 —— 因为它返回的 P99 是一个**插值估计**，而很多人把它当成了精确值。
