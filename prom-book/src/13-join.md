# 第 13 章　向量匹配：为什么你的除法报错

几乎每个写 PromQL 的人都撞过这个报错：

```text
Error executing query: many-to-many matching not allowed: matching labels must be unique on one side
```

它出现在你写了一个很自然的查询时：

```promql
rate(http_requests_total{status=~"5.."}[5m])
  /
rate(http_requests_total[5m])
```

分子有 `status` 标签，分母没有（因为分母聚合了所有 status）。两边标签集不同，Prometheus 不知道该怎么配对。

这一章讲清楚向量匹配的规则，以及三种正确的写法。

## 13.1 一对一匹配：默认行为

当两个瞬时向量做算术运算时，Prometheus 默认按 **标签集完全相同** 来配对：

```promql
node_filesystem_size_bytes / node_filesystem_avail_bytes
```

两边都有 `{instance, job, mountpoint, device}`，标签完全一致，所以逐条配对。这没问题。

问题出在标签**不完全一致**时。两种处理方式：

| 修饰符 | 含义 |
|---|---|
| `ignoring(l1, l2)` | 比较时**忽略**这些标签 |
| `on(l1, l2)` | 比较时**只看**这些标签 |

```promql
# 忽略 instance，只按 mountpoint 配对
node_filesystem_size_bytes / ignoring(instance) node_filesystem_avail_bytes

# 只看 instance 和 mountpoint
node_filesystem_size_bytes / on(instance, mountpoint) node_filesystem_avail_bytes
```

::: warn `ignoring` 的危险
如果忽略之后，左边有多条序列映射到同一个标签集，就会报 "duplicate series"。而且 `ignoring` 是黑名单，你漏写一个标签，匹配结果就可能不对。**优先用 `on`。**
:::

## 13.2 多对一 / 一对多：`group_left` 和 `group_right`

回到错误率的例子。分子是"每个 status 的速率"，分母是"所有 status 合计的速率"。

```text
分子（左）: {job="api", status="500"} → 5
           {job="api", status="200"} → 95
分母（右）: {job="api"} → 100
```

这是典型的**多对一**：左边多条，右边一条。用 `group_left` 声明"左边是多的一方"：

```promql
sum by (job, status) (rate(http_requests_total{status=~"5.."}[5m]))
  /
  on(job) group_left
sum by (job) (rate(http_requests_total[5m]))
```

读法：**"按 job 匹配，右边的值复制给左边所有匹配的行"**。

```text
{job="api", status="500"} 5 / 100 = 0.05
{job="api", status="200"} 95 / 100 = 0.95
```

反过来，如果左边是"一"、右边是"多"，用 `group_right`：

```promql
sum by (job) (rate(http_requests_total[5m]))
  /
  on(job) group_right
sum by (job, status) (rate(http_requests_total[5m]))
```

::: tip 记忆方法
**`group_left` 表示"左边的标签集更丰富"。** 结果会保留左边的全部标签。
:::

`group_left` 还可以**从右边搬运标签**：

```promql
# 把右侧的 team 标签搬到结果上
sum by (job) (rate(http_requests_total[5m]))
  * on(job) group_left(team)
kube_deployment_labels{team!=""}
```

这在"按团队汇总成本/流量"时特别有用 —— 指标里没有 `team`，但 K8s 的 label 指标里有，可以这样"关联"过来。

## 13.3 三种写错误率的方法对比

同一个需求，三种写法，质量差很多：

**写法 A：过滤式（最常见，有问题）**

```promql
sum by (job) (rate(http_requests_total{status=~"5.."}[5m]))
  /
sum by (job) (rate(http_requests_total[5m]))
```

问题：当某个 job 完全没有 5xx 时，分子为空，整个除法结果为空 —— 图上断线，告警里 `absent`。而"0 个错误"和"没有数据"是两件事。

**写法 B：先除后聚（数学正确，但标签对不上）**

```promql
rate(http_requests_total{status=~"5.."}[5m])
  / ignoring(status) group_left
sum without (status) (rate(http_requests_total[5m]))
```

这个写法保留了 `status` 以外的标签，分子分母能配上。但如果一个实例只发了 200 没发 500，分子还是没有这条序列。

**写法 C：用 `or` 补零（最稳）**

```promql
(
  sum by (job) (rate(http_requests_total{status=~"5.."}[5m]))
  or
  sum by (job) (rate(http_requests_total[5m])) * 0
)
/
sum by (job) (rate(http_requests_total[5m]))
```

`or` 的语义是"左边的有就用左边的，没有就用右边的"。第二行生成一组值为 0 的序列，保证分母里有的 job 分子里也有。

**推荐写法 C。** 它的曲线不会断，`absent` 检测也正常工作。

## 13.4 `and` / `or` / `unless` 的标签行为

这三个逻辑运算符的匹配规则和算术运算一样（默认要求标签集完全相同），但结果保留谁很重要：

| 运算符 | 结果 | 标签来源 |
|---|---|---|
| `and` | 两边都有的序列 | **左**边 |
| `or` | 左边全部 + 右边独有的 | 各自 |
| `unless` | 左边有、右边没有的 | **左**边 |

```promql
# 只保留"有 Pod 在跑"的服务（用 K8s 指标做过滤）
http_requests_total
  and on(job) group_left
count by (job) (kube_pod_status_ready == 1)
```

::: warn `and` 不会过滤值
`and` 只做"存在性判断"，不比较值。如果你想"值也满足条件"，先把条件写成过滤：

```promql
# 错：这不比较值
http_requests_total and (up == 1)

# 对：先过滤再 and（或者直接相乘）
http_requests_total and on(job) (up == 1)
```
:::

## 13.5 一个完整的实战：按团队算 SLO

需求：每个团队的错误率，但错误率指标里没有 `team` 标签，团队信息在 K8s 的 Deployment label 里。

```promql
# 第一步：把 team 标签关联到 job 上
# kube_deployment_labels 有 {deployment, namespace, label_team}
# 但指标里是 {job, namespace}，需要把 job 和 deployment 对应起来

label_replace(
  sum by (job) (rate(http_requests_total[5m])),
  "deployment", "$1", "job", "(.+)-[a-z0-9]+$"
)
```

这里假设 job 名形如 `order-api-7d8f9`。然后用 `on(deployment)` 关联：

```promql
(
  sum by (job) (rate(http_requests_total[5m]))
    * on(job) group_left(team)
  label_replace(kube_deployment_labels, "job", "$1", "deployment", "(.+)")
)
```

这个查询有点绕，但思路是通用的：**先把两边的"连接键"统一，再用 `group_left` 搬标签**。

::: note 生产环境更简单的做法
在采集侧用 relabel 的 `labelmap` 把 K8s label 直接注入到指标上（第 5 章例 3）。这样查询时根本不需要 join。**能在采集侧解决的，不要留到查询时解决。**
:::

## 13.6 匹配失败的三类报错

| 报错 | 含义 | 解法 |
|---|---|---|
| `many-to-many matching not allowed` | 两边都有一对多，无法唯一配对 | 加 `group_left`/`group_right`，或先聚合 |
| `duplicate series in result` | 忽略标签后出现重复 | 检查 `ignoring` 是否漏了标签 |
| 结果为空，无报错 | 两边的标签值对不上（比如一边 `job="api"`，一边 `job="API"`） | 用 `label_replace` 归一化，或先查两边的标签值 |

第三类最难查，因为它不报错。**排查方法：分别查左右两边，把结果导出到表格，肉眼对比标签值。**

## 13.7 这一章要记住的四件事

1. **默认按完整标签集配对**，标签不一致就用 `on()` / `ignoring()`。
2. **`group_left` = 左边是多的一方**，结果保留左边标签。
3. **错误率用 `or` 补零**，否则"零错误"会变成"无数据"。
4. **能在采集侧 join 的，不要在查询时 join** —— 采集侧一次，查询侧每次。

下一章是 PromQL 部分的收尾：20 条反模式。每一条都是真实踩过的坑，对照检查你的现有查询，大概率能找出几条。
