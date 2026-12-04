# 第 9 章　聚合：先算 rate 还是先 sum

聚合函数有十来个，但真正决定查询质量的不是"用哪个函数"，而是**在哪一层聚合**。

这一章的核心问题是这个：

```promql
# 写法 A
sum(rate(http_requests_total[5m]))

# 写法 B
rate(sum(http_requests_total)[5m])
```

两个都能算出"总 QPS"，但**只有一个是语义正确的**。而且它的错误方式很隐蔽 —— 平时看起来一样，出事时才不一样。

## 9.1 八个聚合函数

| 函数 | 作用 | 输出 |
|---|---|---|
| `sum` | 求和 | 一条（或按 by 分组后每组一条） |
| `avg` | 平均 | 同上 |
| `min` / `max` | 最小 / 最大 | 同上 |
| `count` | 计数（序列条数，不是值的和） | 同上 |
| `stddev` / `stdvar` | 标准差 / 方差 | 同上 |
| `group` | 只保留标签，值恒为 1 | 用于"列出有哪些组合" |
| `count_values` | 按**值**分组计数 | 标签是值，值是出现次数 |
| `topk` / `bottomk` | 每组取前/后 k 条 | **保留原始标签** |
| `quantile` | 分位数（对值集合，不是对时间） | 同上 |

```promql
# 语法：聚合函数 [by|without (标签列表)] (表达式)
sum by (job) (rate(http_requests_total[5m]))
sum without (instance, pod) (rate(http_requests_total[5m]))
```

`by` 和 `without` 是互补的：`by` 保留指定标签，`without` 去掉指定标签、保留其余。

::: tip 实践建议
**优先用 `by`，不用 `without`。** 因为 `by` 是"白名单"，新增标签不会意外混进结果；`without` 是"黑名单"，你漏写一个标签，结果就会多出一堆你不想要的分组。
:::

## 9.2 为什么必须"先 rate 后 sum"

回到开头那个问题。区别在于 **counter reset 的检测粒度**：

```text
实例 A: 1000 → 1030 → 0（重启）→ 12 → 30
实例 B: 500  → 515  → 530 → 545 → 560

# 写法 B 先 sum：
sum = 1500 → 1545 → 530 → 557 → 590
                           ↑ 这里从 1545 掉到 530

# rate 看到的是"总和下降"，认为发生了 reset，
# 于是把 1545 + 530 都算成增量 —— 凭空多出 1500 次请求
```

而写法 A 是先对每个实例 `rate`（各自正确处理 reset），再相加，结果是对的。

**结论：`rate` 必须先于 `sum`。** 这条规则适用于所有 Counter：先算速率/增量，再聚合。反过来只在一种情况下成立：你确定所有实例都不会重启（比如一个纯计算的批处理），但即便如此也不值得赌。

同理，Histogram 的分位数也必须先聚合桶再算分位数：

```promql
# 对：先 sum 桶，再算分位
histogram_quantile(0.99, sum by (le) (rate(http_duration_bucket[5m])))

# 错：先算每个实例的分位，再平均 —— 数学上不成立
avg(histogram_quantile(0.99, rate(http_duration_bucket[5m])))
```

## 9.3 聚合会丢标签，这可能是你最大的损失

`sum by (job)` 之后，结果只剩 `job` 一个标签。`instance`、`path`、`status` 全没了。

这意味着：

```promql
# 你看到 "order-api 的 QPS 是 500"
sum by (job) (rate(http_requests_total[5m]))
```

但你看不到"其中 200 是 500 错误"。如果这张图是你唯一的监控，事故发生时你将完全不知道错误率在涨。

::: warn 聚合的维度选择，等于你监控的"分辨率"
**只保留 `job` 的仪表盘，相当于把 4K 照片压成 100 像素。** 你只能看出"整体在动"，看不出"哪里在动"。

实践原则：聚合到**能定位到责任单元**的那一层，再往上收。比如：`job` → `job + status` → `job + path + status`，按排查需要逐层展开。
:::

一个常用的折中：**同时保留"总量"和"关键切片"两条曲线**。

```promql
# 总量（用于看趋势）
sum by (job) (rate(http_requests_total[5m]))

# 错误切片（用于看质量）
sum by (job, status) (rate(http_requests_total{status=~"5.."}[5m]))
```

## 9.4 topk：只保留原始标签的聚合

`topk` 和 `bottomk` 很特殊：**它们不做真正的"聚合"，而是从每个分组里挑出 k 条原始序列。**

```promql
# 每个 job 里 QPS 最高的 3 个实例
topk by (job) (3, rate(http_requests_total[5m]))
```

结果会保留 `instance` 标签 —— 这正是你要的（否则你不知道是哪台）。

但 `topk` 有个著名的坑：**它是在每个求值时刻独立计算的，所以图上的线会"跳"。**

```text
T1: 前 3 名是 A, B, C
T2: 前 3 名是 A, B, D   ← C 掉出，D 进入
```

在 Grafana 上，你会看到一条线突然消失、另一条线突然出现。如果开了堆叠图，还会出现总量突变。这不是 bug，是 `topk` 的本质。

破解办法：

| 办法 | 写法 | 代价 |
|---|---|---|
| 用 `topk` + 固定时间范围 | `topk(5, sum by (pod)(rate(x[1h])))` | 只看长期排名，丢了实时性 |
| 用 `sort_desc` + `limit`（Grafana 侧） | 查询返回全部，图表只显示前 N | 查询更重 |
| 给 `topk` 加 `by` 分组 | `topk by (job)(3, ...)` | 每组都有 3 条，总数会变 |

**告警里不要用 `topk`**。因为排名变了，告警对象就变了，`for` 计时会重置，导致告警永远不触发。

## 9.5 `count` 和 `count_values`：两个常被混淆的函数

```promql
# count：有多少条序列
count by (job) (up)

# count_values：把"值"当作标签来分组计数
count_values("code", http_response_status)
```

`count_values("code", x)` 会把每条序列的**值**变成一个标签叫 `code`，然后统计每个值出现了多少次。它适合回答"有多少个实例处于某个状态"：

```promql
# 有多少个 Pod 处于 Pending 状态（按 phase 分组）
count_values("phase", kube_pod_status_phase == 1)
```

注意 `count_values` 的输出标签值是**数值**，所以你会看到 `phase="1"` 这种，需要配合 `label_replace` 才能变成可读的状态名。实践中更常用的是直接按标签过滤：

```promql
count(kube_pod_status_phase{phase="Pending"} == 1)
```

## 9.6 `group`：一个被低估的函数

```promql
# 列出所有存在的 (job, instance) 组合，值恒为 1
group by (job, instance) (up)
```

它不关心值，只关心"这些标签组合存在不存在"。用途：

- 做"清单"，比如"现在有哪些实例在报数据"；
- 作为 `join` 的左侧（向量匹配）；
- 计算"有多少个不同的组合"：`count(group by (a,b)(x))`。

## 9.7 聚合的链式写法

实际查询经常需要多层聚合，写法是从内到外：

```promql
# 每个服务的错误率，再按团队汇总
sum by (team) (
  sum by (team, job, status) (rate(http_requests_total[5m]))
  /
  sum by (team, job) (rate(http_requests_total[5m]))
)
```

这个查询有个问题：分子的 `status` 只在分子里有，分母没有，除法时标签不匹配会报错。正确写法：

```promql
sum by (team) (
  sum by (team, job) (rate(http_requests_total{status=~"5.."}[5m]))
  /
  sum by (team, job) (rate(http_requests_total[5m]))
)
```

先各自聚到相同的标签集（`team, job`），再做除法，最后再聚到 `team`。**除法两边的标签集必须一致**，这是向量匹配的铁律，第 13 章会详细讲。

## 9.8 这一章要记住的四件事

1. **Counter 必须先 `rate` 再 `sum`**，反过来会在重启时凭空多算。
2. **`by` 是白名单，`without` 是黑名单**，优先用 `by`。
3. **聚合维度决定监控分辨率**，只留 `job` 等于放弃了定位能力。
4. **`topk` 的线会跳，且不能用于告警**。

下一章给一张"函数地图"：不用背全部 70 多个函数，掌握 20 个就能覆盖 95% 的场景。
