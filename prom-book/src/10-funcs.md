# 第 10 章　函数地图：先学这 20 个

PromQL 有 70 多个函数。全部背下来既不可能也没必要 —— 生产环境里 95% 的查询只用到 20 个。

这一章按"你要解决什么问题"来组织，而不是按字母顺序。每个函数只讲三件事：**干什么、什么坑、什么时候用**。

## 10.1 第一组：算速率和趋势

| 函数 | 签名 | 用途 | 坑 |
|---|---|---|---|
| `rate` | `rate(counter[5m])` | 每秒平均增长 | 窗口 ≥ 4×抓取间隔 |
| `irate` | `irate(counter[5m])` | 最后两点的瞬时速率 | 抖动大，不能告警 |
| `increase` | `increase(counter[5m])` | 窗口内增长量 | 是估算值，有小数 |
| `delta` | `delta(gauge[5m])` | Gauge 首尾差 | 只反映两端，中间波动看不见 |
| `deriv` | `deriv(gauge[1h])` | Gauge 的拟合斜率 | 噪声敏感，要大窗口 |
| `predict_linear` | `predict_linear(gauge[1h], 3600)` | 预测 N 秒后的值 | 线性假设，非线性场景会错 |

`predict_linear` 是容量告警的利器：

```promql
# 预测 4 小时后磁盘是否会满（返回值 < 0 表示会满）
predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4*3600) < 0
```

它比"磁盘使用率 > 90%"高级得多 —— 后者在磁盘缓慢增长时永远不会触发，等你收到告警时只剩 10 分钟。

::: warn predict_linear 在数据有周期性时会误报
白天涨、晚上降的磁盘，用 6 小时窗口做线性拟合，结果会偏向"涨"。要么用更长的窗口（覆盖完整周期），要么只在特定时段评估。
:::

## 10.2 第二组：处理缺失和异常

| 函数 | 用途 | 典型写法 |
|---|---|---|
| `absent` | 指标**完全不存在**时返回 1 | `absent(up{job="api"})` |
| `absent_over_time` | 一段时间内都没数据时返回 1 | `absent_over_time(up{job="api"}[10m])` |
| `clamp_min` / `clamp_max` | 截断到区间 | `clamp_min(x, 0)` 去掉负值 |
| `clamp` | 双向截断 | `clamp(x, 0, 100)` |
| `absent` + `or` | 给缺失的序列补 0 | 见下 |

`absent` 是**唯一**能检测"指标消失了"的函数，非常重要：

```promql
# 目标消失（连 up 都没了，比如 Prometheus 自己配置被删了）
absent(up{job="order-api"})

# 某个业务指标停了（进程活着但不报数据了）
absent(rate(http_requests_total[10m]))
```

第二种情况用 `up == 0` 是检测不到的 —— 因为 `up` 还在（Prometheus 能连上），只是应用不再上报业务指标。这种情况只能靠 `absent`。

**给缺失序列补 0 的标准写法：**

```promql
sum by (job) (rate(http_requests_total{status="500"}[5m]))
  or
sum by (job) (rate(http_requests_total[5m])) * 0
```

第二行生成一组"值为 0、标签与第一行相同"的序列，`or` 会在第一行缺失时用它们填充。这样图上不会断线。

## 10.3 第三组：时间窗口统计

| 函数 | 输出 | 用途 |
|---|---|---|
| `avg_over_time` | 平均值 | 平滑、算可用率 |
| `max_over_time` | 最大值 | 峰值、水位 |
| `min_over_time` | 最小值 | 谷值 |
| `sum_over_time` | 求和 | 窗口内总量 |
| `count_over_time` | 样本个数 | 判断"有没有数据" |
| `quantile_over_time` | 分位数 | 从原始样本算分位（不需 Histogram） |
| `stddev_over_time` | 标准差 | 判断抖动 |
| `last_over_time` | 最后一个值 | 稀疏指标取值 |

几个高频用法：

```promql
# 过去 1 小时的可用率（0~1）
avg_over_time(up{job="api"}[1h])

# 过去 1 小时的最大内存使用
max_over_time(node_memory_MemAvailable_bytes[1h])

# 直接用原始样本算 P99（指标是 Gauge 时很有用）
quantile_over_time(0.99, http_request_duration_seconds[1h])
```

最后一条值得注意：**如果你上报的是"每个请求的耗时"作为 Gauge（不推荐，但有人这么做），`quantile_over_time` 是唯一能算分位的方法。** 但它只对单条序列有效，跨实例不能聚合（和 Summary 一样的毛病）。

## 10.4 第四组：向量匹配与标签操作

| 函数 | 用途 |
|---|---|
| `label_replace` | 用正则从标签提取值，生成新标签 |
| `label_join` | 多个标签拼接 |
| `vector(n)` | 把标量变成向量 |
| `scalar(v)` | 把单元素向量变成标量 |
| `sort` / `sort_desc` | 排序（只影响表格展示） |

```promql
# 给所有指标加上 cluster 标签（从 instance 里提取）
label_replace(up, "cluster", "$1", "instance", "([^-]+)-.*")

# 把两个标签拼成一个
label_join(up, "id", "-", "job", "instance")
```

## 10.5 第五组：直方图专用

| 函数 | 用途 |
|---|---|
| `histogram_quantile(φ, buckets)` | 从桶算分位数 |
| `histogram_count` / `histogram_sum` | 原生直方图取值 |
| `histogram_fraction` | 落在某区间的比例 |

```promql
# P99 延迟（按服务）
histogram_quantile(0.99,
  sum by (job, le) (rate(http_request_duration_seconds_bucket[5m]))
)
```

第 12 章专门讲这个函数的所有陷阱。

## 10.6 第六组：日期与时间

| 函数 | 用途 |
|---|---|
| `time()` | 当前时间戳（秒） |
| `timestamp(v)` | 样本的时间戳 |
| `day_of_week()` | 星期几（0=周日） |
| `hour()` | 小时（0-23） |
| `days_in_month()` | 当月天数 |

两个实用场景：

```promql
# 服务运行了多久（秒）
time() - process_start_time_seconds

# 只在工作日 9-18 点触发（配合告警规则用）
(hour() >= 9 and hour() < 18) and (day_of_week() >= 1 and day_of_week() <= 5)
```

## 10.7 第七组：类型转换与逻辑

| 运算符 | 用途 | 注意 |
|---|---|---|
| `and` | 交集（两边都有的序列） | 保留左边标签 |
| `or` | 并集 | 左边优先 |
| `unless` | 差集（左边有、右边没有） | 常用于"排除" |
| `==` / `!=` / `>` / `<` | 过滤（不加 `bool`） | **会丢标签值**，只保留匹配的 |
| 加 `bool` 修饰符 | 返回 0/1 | 保留全部序列 |

```promql
# 过滤：只保留错误率 > 5% 的 job
(rate(http_requests_total{status=~"5.."}[5m]) / rate(http_requests_total[5m])) > 0.05

# 布尔化：所有 job 都返回，不满足的是 0
(rate(...) / rate(...)) > bool 0.05
```

这个区别在告警和仪表盘里用途不同：**告警用过滤式（只输出异常的），仪表盘用 bool 式（输出全部，用颜色区分）。**

## 10.8 第八组：`offset` 与 `@`（不是函数，但必学）

```promql
# 与 1 小时前对比
rate(http_requests_total[5m]) - rate(http_requests_total[5m] offset 1h)

# 与上周同一时刻对比（对齐到整点）
rate(http_requests_total[5m] @ end()) / rate(http_requests_total[5m] offset 7d @ end())
```

第 11 章细讲。

## 10.9 一张"什么时候用哪个"的速查

```text
我要算……
├── 每秒多少次 ────────────────→ rate(counter[5m])
├── 总共多少次 ────────────────→ increase(counter[5m])
├── 现在是多少 ────────────────→ 直接用 gauge
├── 过去最高是多少 ────────────→ max_over_time(gauge[1h])
├── 多久会满 ──────────────────→ predict_linear(gauge[6h], 4*3600)
├── P99 是多少 ────────────────→ histogram_quantile(0.99, ...)
├── 错误率 ────────────────────→ 5xx 的 rate / 总 rate
├── 可用率 ────────────────────→ avg_over_time(up[1h])
├── 有没有数据 ────────────────→ absent(metric) / count_over_time
├── 和昨天比涨了多少 ──────────→ x - (x offset 1d)
└── 变化趋势 ──────────────────→ deriv(gauge[1h])
```

## 10.10 这一章要记住的三件事

1. **`absent` 是唯一能检测"指标消失"的函数**，`up == 0` 检测不到应用停止上报。
2. **`predict_linear` 比固定阈值高级**，但要注意周期性数据的误报。
3. **`>` 是过滤（丢序列），`> bool` 是转换（保留序列）**，两者用途完全不同。

下一章讲时间维度：`offset`、`@` 和子查询。这三个东西能把"和昨天比""和发布前比"这类需求一次做对，而不用在 Grafana 里点来点去。
