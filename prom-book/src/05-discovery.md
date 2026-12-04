# 第 5 章　relabel：Prometheus 里最反直觉的机制

如果只能学一个 Prometheus 配置技巧，就学 relabel。因为它同时承担了三件完全不同的事：**筛选目标、改写标签、给指标瘦身**。而这三件事用的语法一模一样，只是作用在**不同的阶段**。

很多人配不明白 relabel，根本原因是没搞清楚"它到底在处理什么"。这一章从这一点开始。

## 5.1 两个阶段，两种数据

Prometheus 的配置里有两个 `relabel`，名字只差一个词，作用对象完全不同：

| 配置项 | 位置 | 作用对象 | 时机 | 能做什么 |
|---|---|---|---|---|
| `relabel_configs` | `scrape_config` 下 | **target 的元数据** | 抓取**之前** | 决定抓不抓、抓到哪、标签怎么变 |
| `metric_relabel_configs` | `scrape_config` 下 | **已采集的样本** | 抓取**之后** | 丢指标、丢标签、改标签 |

关键区别：`relabel_configs` 看到的是一堆 `__meta_*` 开头的标签（来自服务发现），以及 `__address__`、`__scheme__`、`__metrics_path__` 这类特殊标签。它**看不到**任何真实的指标名。

```text
                ┌─────────────────────┐
服务发现 ──────→ │  target 元数据       │
                │  __meta_*           │  ← relabel_configs 在这里工作
                │  __address__        │
                └──────────┬──────────┘
                           │ 抓取 /metrics
                           ↓
                ┌─────────────────────┐
                │  真实样本            │
                │  http_requests_total│  ← metric_relabel_configs 在这里工作
                └─────────────────────┘
```

::: warn 最常见的错误
在 `relabel_configs` 里写 `source_labels: [job]`，想改 `job` 标签。结果什么也没发生 —— 因为在这个阶段，`job` 还没生成，它是抓取成功后才会被加上的。想改 `job`，要么在 `static_configs.labels` 里写，要么在 `metric_relabel_configs` 里写（但那时它已经进了 WAL，只是被改写）。
:::

## 5.2 十种 action，其实只有三类

relabel 的 action 有十来个，但按语义分只有三类：

**第一类：决定"要不要这个 target"**

| action | 语义 |
|---|---|
| `keep` | 匹配则保留，不匹配则丢弃 |
| `drop` | 匹配则丢弃 |
| `keepequal` / `dropequal` | 比较两个标签是否相等（较少用） |

**第二类：改写标签值**

| action | 语义 |
|---|---|
| `replace` | 默认动作。用 `replacement` 的值替换 `target_label` |
| `lowercase` / `uppercase` | 大小写转换 |
| `hashmod` | 取模，用于分片 |

**第三类：批量操作标签名**

| action | 语义 |
|---|---|
| `labelmap` | 把匹配的标签**名**按规则改名（常用来把 `__meta_kubernetes_pod_label_*` 变成普通标签） |
| `labeldrop` | 删掉匹配的标签 |
| `labelkeep` | 只保留匹配的标签（**用错会删掉 `__name__`，指标直接消失**） |

还有一个隐藏规则必须记住：

::: tip 一句话记住
**`target_label` 的最终值是空字符串，等于删除这个标签。** 这是唯一正确的"删标签"方式（除了 `labeldrop`）。很多人写 `action: drop` 想删标签，结果把整个 target 丢了。
:::

## 5.3 六个能直接抄的例子

### 例 1：只抓带注解的 Pod

Kubernetes 环境里，集群里有几百个 Pod，你只想抓那些显式声明了的：

```yaml
relabel_configs:
  - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]
    action: keep
    regex: "true"
```

对应的 Pod 注解：

```yaml
metadata:
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "8080"
```

**为什么这么写？** `__meta_kubernetes_pod_annotation_prometheus_io_scrape` 是服务发现自动生成的标签，把注解名里的 `.` 和 `/` 换成了 `_`。这是 K8s 服务发现的命名规则，必须记住。

### 例 2：把注解里的端口变成抓取地址

```yaml
relabel_configs:
  - source_labels: [__address__, __meta_kubernetes_pod_annotation_prometheus_io_port]
    action: replace
    regex: "([^:]+)(?::\d+)?;(\d+)"
    replacement: "$1:$2"
    target_label: __address__
```

`__address__` 默认是 `PodIP:容器端口`，但容器端口未必是应用端口。这段用注解里的端口替换它。

注意 `regex` 里的 `;` —— 当 `source_labels` 有多个时，它们的值用 `;` 拼接后再匹配。这个细节坑过无数人。

### 例 3：把 K8s Label 变成 Prometheus 标签

Pod 上有 `app=order-api`、`team=payments`，你想让它们成为指标的标签：

```yaml
relabel_configs:
  - action: labelmap
    regex: __meta_kubernetes_pod_label_(.+)
```

效果：

```text
__meta_kubernetes_pod_label_app="order-api"    → app="order-api"
__meta_kubernetes_pod_label_team="payments"    → team="payments"
```

这是最高性价比的一段配置：**团队、应用、环境这些元数据从此不需要应用代码来打**，全部由 K8s 的 Label 自动注入。

### 例 4：只保留特定 namespace

```yaml
relabel_configs:
  - source_labels: [__meta_kubernetes_namespace]
    action: keep
    regex: "prod-.*|staging"
```

或者反过来，丢掉系统 namespace：

```yaml
  - source_labels: [__meta_kubernetes_namespace]
    action: drop
    regex: "kube-system|monitoring"
```

### 例 5：丢一个高基数指标

```yaml
metric_relabel_configs:
  - source_labels: [__name__]
    action: drop
    regex: "go_gc_duration_seconds.*|go_memstats_.*"
```

注意这里必须用 `__name__`（指标名的特殊标签）。而且要注意：**这是在抓取之后执行的**，样本已经解析进内存了，只是没写进 WAL。所以它能救存储，但救不了抓取时的 CPU。

### 例 6：两个 Prometheus 分片抓取

一个集群太大，一台 Prometheus 抓不完。用 `hashmod` 按 target 取模分片：

```yaml
# 实例 A：只抓 0 号分片
relabel_configs:
  - source_labels: [__address__]
    modulus: 2
    target_label: __tmp_shard
    action: hashmod
  - source_labels: [__tmp_shard]
    regex: "0"
    action: keep

# 实例 B：把上面的 regex 改成 "1"
```

`__tmp_` 前缀的标签是临时标签，抓取结束后自动丢弃，不会进入存储。

## 5.4 relabel 的调试方法

配错了不会报错，只会"什么也没抓到"。三个排查手段：

**手段一：看 Targets 页面。** `http://prometheus:9090/targets` 会显示每个 target 的**最终标签**（经过 relabel 之后）和**被丢弃原因**。这是第一现场。

**手段二：看 Service Discovery 页面。** `/service-discovery` 显示的是 relabel **之前**的原始元数据。对比这两个页面，就能看出哪一步改错了。

**手段三：用 `promtool check config`。**

```bash
promtool check config prometheus.yml
```

它会验证语法、检查规则文件、报告明显错误。**部署前必跑**，这个命令能拦掉一半的低级错误。

::: do 一个练习
拿一台 kind 集群，部署一个 Pod 带 `prometheus.io/scrape: "true"` 注解，然后：

1. 先不写 relabel，看 Prometheus 抓到什么（默认会抓所有 Pod 的 9100 端口，大部分失败）；
2. 加上例 1 的 `keep`，看 Targets 页面从几百个降到几个；
3. 加上例 3 的 `labelmap`，看指标的标签从 3 个变成 8 个。

这三步做完，relabel 就再也不会配错了。
:::

## 5.5 这一章要记住的四件事

1. **`relabel_configs` 处理 target 元数据（抓取前），`metric_relabel_configs` 处理样本（抓取后）**，前者看不到指标名。
2. **`target_label` 置空 = 删除标签**，这是删标签的正确写法。
3. **多个 `source_labels` 用 `;` 拼接后再匹配**，正则里要带上它。
4. **`labelmap` 是性价比最高的配置**：K8s Label 自动变成指标标签，应用代码不用改。

到这里，第一部分结束。你已经知道指标长什么样、有哪些类型、怎么防基数、怎么进来、怎么打标签。下一部分进入 PromQL —— 从这一章开始，"算对"比"写得出来"重要得多。
