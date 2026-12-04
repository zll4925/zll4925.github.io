# 第 7 章　资源与弹性：从"够用"到"刚好够用"

K8s 集群最常见的一种浪费是：**CPU 利用率 8%，但调度器认为已经满了**。

这一章解决两个问题：requests 到底该设多少，以及自动扩缩容为什么经常不按你想的工作。

## 7.1 先看一组真实数字

某公司的集群，200 个节点，每个 32 核 128G：

- requests 之和：CPU 82%、内存 76%
- 实际用量：CPU 11%、内存 38%

也就是说，**70% 的 CPU 被"预留"了但从未使用**。这不是配置错误，是所有人的 requests 都按"峰值 × 2"设的结果。

K8s 的调度模型是"静态预留"，一旦 requests 被占用，即使 Pod 实际不用，别的 Pod 也进不来。所以**requests 的准确度直接决定成本**。

## 7.2 requests 该设多少：一个可执行的方法

不要拍脑袋，用数据：

**第一步：先不设 limit，观察一周**

```yaml
resources:
  requests: {cpu: 100m, memory: 256Mi}   # 先给个保守值
  # 不设 limits
```

**第二步：取 P95 作为 requests**

```promql
# CPU P95（按 Pod 聚合，7 天）
quantile_over_time(0.95,
  rate(container_cpu_usage_seconds_total{namespace="prod",container!=""}[5m])[7d:5m]
)

# 内存 P95（用 working_set，不是 usage）
quantile_over_time(0.95,
  container_memory_working_set_bytes{namespace="prod",container!=""}[7d:5m]
)
```

**第三步：按 P95 设 requests，内存 limit 设 P99 × 1.2**

```yaml
resources:
  requests:
    cpu: <P95 的 CPU，向上取整到 50m 的倍数>
    memory: <P95 的内存，向上取整到 64Mi>
  limits:
    memory: <P99 × 1.2>       # CPU 不设 limit
```

**第四步：观察两周，用 VPA 的 recommend 模式验证**

VPA 会持续给出建议值，比自己算更准（它考虑了 OOM 和节流）：

```bash
kubectl get vpa web-vpa -o jsonpath='{.status.recommendation.containerRecommendations[0]}'
```

::: note 为什么 CPU 建议不设 limit
CPU 是**可压缩资源**：超了会被节流，不会死。设了 limit 之后，即使节点有空闲 CPU，你的 Pod 也会被 cgroup 限速。

后果是**延迟毛刺**：P50 很漂亮，P99 突然飙到几百毫秒，因为正好卡在节流窗口上。这类问题极难排查，因为 CPU 利用率看起来只有 40%。

如果必须设（多租户隔离），至少设到 requests 的 3～5 倍，或者用 `cpu.cfs_quota_us` 调大周期。
:::

## 7.3 内存 limit 的三个陷阱

**陷阱一：`Mi` 和 `M` 混用。**
`512M` = 512,000,000 字节，`512Mi` = 536,870,912 字节。差 4.6%。Java 应用按 `512M` 算堆大小，实际 limit 是 `512Mi` 时没事；反过来就会 OOM。

**陷阱二：JVM 不认 cgroup limit。**
JDK 8u191 之前，JVM 看不到容器的内存 limit，会按**宿主机内存**算堆大小。结果是"容器 limit 2G，JVM 堆设了 8G"，一启动就 OOMKilled。

修法：用 JDK 11+，或显式设 `-XX:MaxRAMPercentage=75`，或加 `-XX:+UseContainerSupport`。

**陷阱三：page cache 算不算？**
`container_memory_usage_bytes` 包含 page cache，`working_set` 不包含（准确说是减去了可回收部分）。**OOM 判定看 working_set**。

所以会出现"内存用了 1.9G / limit 2G 但没 OOM"——因为那 1.9G 里大部分是文件缓存，可以被回收。

## 7.4 HPA：最简单的自动扩缩容，也是最容易配错的

### 算法

```
期望副本数 = ceil(当前副本数 × 当前指标值 / 目标指标值)
```

举例：3 个副本，CPU 平均 80%，目标 50%：

```
ceil(3 × 80/50) = ceil(4.8) = 5 个副本
```

看起来简单，但有三个隐藏规则：

**① 容忍度（tolerance）默认 0.1**
如果 `当前/目标` 在 0.9～1.1 之间，**不扩容**。这是为了防止指标抖动导致频繁扩缩。

所以目标 50%，实际 54% 时不会扩。要扩到 55% 才动。

**② 取所有 Pod 的平均值，包括还没 Ready 的**
新起的 Pod 指标是 0 或很低，会拉低平均值，导致"扩了但还想扩"。所以 HPA 对"冷启动慢"的应用很不友好。

**③ 扩容有速率限制，缩容有稳定窗口**

```yaml
spec:
  behavior:
    scaleUp:
      stabilizationWindowSeconds: 0        # 立刻扩
      policies:
      - type: Percent
        value: 100                          # 每 15 秒最多翻倍
        periodSeconds: 15
      - type: Pods
        value: 4                            # 或每 15 秒最多加 4 个
        periodSeconds: 15
      selectPolicy: Max                     # 取两者中更激进的
    scaleDown:
      stabilizationWindowSeconds: 300       # 缩容前观察 5 分钟
      policies:
      - type: Percent
        value: 10                           # 每 60 秒最多缩 10%
        periodSeconds: 60
```

**缩容的 `stabilizationWindowSeconds` 极其重要。** 默认 300 秒，意味着"过去 5 分钟内建议的最大副本数"才会被执行。不设的话，流量抖一下就会疯狂扩缩，Pod 反复创建销毁，比不扩还糟。

### 完整示例

```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: web
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: web
  minReplicas: 3
  maxReplicas: 30
  metrics:
  - type: Resource
    resource:
      name: cpu
      target:
        type: Utilization
        averageUtilization: 60
  - type: Resource
    resource:
      name: memory
      target:
        type: Utilization
        averageUtilization: 75
  behavior:
    scaleDown:
      stabilizationWindowSeconds: 300
```

**多个指标时，HPA 取"需要的副本数最大的那个"**。CPU 说要 5 个，内存说要 8 个，就扩到 8 个。

::: warn HPA 不工作的六个原因
1. **没装 metrics-server**：`kubectl top pods` 报错，HPA 显示 `<unknown>`。
2. **Pod 没设 requests**：`Utilization` 是按 requests 算百分比的，没 requests 就没法算。HPA 事件会写 `missing request for cpu`。
3. **目标值设得太高**：目标 80%，实际常年 40%，永远不扩。
4. **已经到 maxReplicas**：看起来"不扩"，其实是被上限挡住了。
5. **Deployment 的 replicas 被别的东西改**：ArgoCD 同步、`kubectl scale`，都会和 HPA 打架。**用 HPA 时要把 YAML 里的 `replicas` 删掉**，否则每次 GitOps 同步都会重置副本数。
6. **指标不可用**：自定义指标（QPS、队列长度）需要 Prometheus Adapter，配错了 HPA 就报 `failed to get custom metric`。
:::

### 基于业务指标的扩缩容

CPU 是最差的扩容指标——它滞后。等 CPU 上来，请求已经堆积了。

更好的指标：**QPS、并发连接数、队列长度、P99 延迟**。

```yaml
  metrics:
  - type: Pods
    pods:
      metric:
        name: http_requests_per_second
      target:
        type: AverageValue
        averageValue: "100"          # 每个 Pod 扛 100 QPS
```

这需要：
1. 应用暴露指标（Prometheus 格式）；
2. 装 **prometheus-adapter**，把 Prometheus 指标转成 K8s metrics API；
3. HPA 引用这个指标。

配置略麻烦，但效果比 CPU 好一个量级。第 16 章会给完整的 adapter 配置。

## 7.5 VPA：调整的是"每个 Pod 多大"，不是"几个 Pod"

| | HPA | VPA |
|---|---|---|
| 改什么 | 副本数 | 单个 Pod 的 requests/limits |
| 解决 | 负载变化 | 配置不准 |
| 生效方式 | 新建/删除 Pod | **重启 Pod**（除 in-place resize） |
| 适用 | 无状态、可水平扩展 | 有状态、无法水平扩展 |

VPA 三种模式：

```yaml
apiVersion: autoscaling.k8s.io/v1
kind: VerticalPodAutoscaler
metadata:
  name: web-vpa
spec:
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: web
  updatePolicy:
    updateMode: "Off"        # Off=只给建议，Initial=只在新 Pod 生效，Auto=自动改（会重启）
```

**生产建议先用 `Off` 模式跑两周**，看它建议什么，再手动改 YAML。`Auto` 模式会**重启 Pod** 来应用新资源，对有状态服务是灾难。

::: warn VPA 和 HPA 不能同时用
两者都基于 CPU/内存做决策，会互相打架：VPA 调大 requests → HPA 认为利用率降低了 → 缩容 → 又不够 → VPA 再调……

**规则：同一个工作负载，CPU/内存指标只用一种。** 常见组合是：
- HPA 用**自定义指标**（QPS）+ VPA 用**内存**（`Off` 或 `Initial` 模式）；
- 或者只用 HPA，requests 手工调。
:::

### in-place resize（原地调整）

1.27 alpha、1.33 beta 的新特性：不重启 Pod 改 resources。

```yaml
spec:
  containers:
  - name: app
    resizePolicy:
    - resourceName: cpu
      restartPolicy: NotRequired      # CPU 可原地调
    - resourceName: memory
      restartPolicy: RestartContainer # 内存缩小时需要重启
```

这个特性一旦 GA，VPA 的体验会好很多。目前（1.30）还需要开 feature gate。

## 7.6 KEDA：事件驱动的扩缩容

HPA 只能"根据指标扩"，KEDA 能"根据事件扩"，最典型的是**队列长度**：

```yaml
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata:
  name: consumer
spec:
  scaleTargetRef:
    name: consumer
  minReplicaCount: 0            # 没消息时缩到 0！
  maxReplicaCount: 50
  triggers:
  - type: kafka
    metadata:
      bootstrapServers: kafka:9092
      consumerGroup: order-consumer
      topic: orders
      lagThreshold: "100"       # 每个副本积压 100 条就扩一个
  - type: cron
    metadata:
      timezone: Asia/Shanghai
      start: "0 8 * * *"
      end: "0 22 * * *"
      desiredReplicas: "3"      # 白天保底 3 个
```

**`minReplicaCount: 0` 是 KEDA 最大的价值**——没有流量时真的缩到 0，省下全部资源。HPA 做不到（最小 1）。

代价是冷启动：从 0 扩到 1 需要几秒到几十秒（拉镜像、启动应用）。所以适合"异步任务、可容忍延迟"的场景，不适合在线 API。

## 7.7 Cluster Autoscaler：节点不够时加机器

HPA 扩 Pod → Pod Pending（节点没资源）→ **Cluster Autoscaler** 检测到 Pending Pod → 调用云厂商 API 加节点 → 新节点加入 → Pod 被调度。

关键行为：

| 场景 | CA 的动作 |
|---|---|
| 有 Pending Pod 且需要新节点 | 扩容 |
| 节点利用率长期低于 50%，且 Pod 能挪走 | 缩容（驱逐 Pod 后删节点） |
| Pod 有 `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` | 不缩这个节点 |
| Pod 有本地存储（emptyDir） | 默认不缩（除非 `--skip-nodes-with-local-storage=false`） |
| Pod 有 PDB 且会违反 | 不缩 |

**CA 的判断依据仍然是 requests**。所以 requests 设得虚高，CA 会不停地加机器——这是云账单爆炸的头号原因。

::: note 扩容延迟有多长
从"Pod Pending"到"Pod Running"，通常需要：

```
检测到 Pending（10～30s）
→ 调用云 API 创建节点（30～90s）
→ 节点注册、装 CNI（30～60s）
→ 拉镜像（10～120s，取决于镜像大小和网络）
→ 启动、Ready（10～60s）
合计：1.5～6 分钟
```

**所以 CA 不能应对突发流量。** 应对突发要靠：
1. 保留缓冲容量（`minReplicas` 设大一点）；
2. 用 `overprovisioning`（跑一批低优先级占位 Pod，需要时被抢占）；
3. 提前扩容（定时扩缩容）。
:::

## 7.8 overprovisioning：一个巧妙的小技巧

跑一批"占位 Pod"，优先级极低，什么都不干，只占资源。真实流量上来时，高优先级 Pod 抢占它们，**立刻拿到资源，不用等 CA 加机器**。

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: overprovisioning
value: -10
preemptionPolicy: Never
globalDefault: false
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: paused
spec:
  replicas: 10
  selector:
    matchLabels: {app: paused}
  template:
    metadata:
      labels: {app: paused}
    spec:
      priorityClassName: overprovisioning
      terminationGracePeriodSeconds: 0
      containers:
      - name: paused
        image: registry.k8s.io/pause:3.9
        resources:
          requests: {cpu: 500m, memory: 1Gi}
```

这 10 个 Pod 占 5 核 10G，随时可以被抢占。代价是这些资源平时"闲置"，但比"扩容等 3 分钟"划算得多。

## 7.9 容量规划：给老板看的算法

```
需要的节点数 = (所有服务 requests 之和 × 冗余系数) / 单节点可分配资源
冗余系数 = 1.3 ~ 1.5（应对突发 + N+1 故障）
```

举例：

- 100 个服务，平均 2 副本，每个 requests 500m/1Gi
- 总 requests：100 × 2 × 0.5 = 100 核，200 Gi
- 单节点 32 核 128G，可分配约 30 核 120G（留 10% 给系统）
- 需要节点：100/30 = 3.3 → 4 台
- 加 N+1 冗余：5 台
- 加突发冗余（×1.3）：**7 台**

如果要省钱，就压 requests（第 7.2 节的方法），或者用**超卖**（requests < 实际可分配，靠 limit 兜底）——但超卖的前提是"峰值不同时来"。

::: tip 一句话记住
**成本和稳定性之间唯一的调节旋钮，是 requests 的准确度。requests 设得准，同样的钱能跑两倍的量；设得虚，一半机器在空转。**
:::

## 7.10 一个完整的弹性方案

把 HPA/VPA/CA 组合成一个能用的架构：

```
① requests 用 VPA(Off) 的建议值，人工审核后写入 YAML
② HPA 按 QPS（自定义指标）扩缩，min 3 / max 30
③ 缩容窗口 300s，扩容立即
④ 节点池开 Cluster Autoscaler，min 3 / max 20
⑤ 跑 10 个 overprovisioning 占位 Pod 应对突发
⑥ PDB minAvailable=2，保证滚动更新和缩容时不掉容量
⑦ 监控：requests/实际用量比值 < 1.5 就告警（浪费），> 3 也告警（可能是 requests 太小）
```

第 ⑦ 条的指标很有用：

```promql
# 集群维度的"资源浪费率"
sum(kube_pod_container_resource_requests{resource="cpu"})
/
sum(rate(container_cpu_usage_seconds_total{container!=""}[5m]))
```

这个比值超过 5，说明你的集群有 80% 的 CPU 是"账面占用"。

::: do 动手试试
搭一套 HPA 并观察完整的扩缩过程：

```bash
# 前提：装了 metrics-server
kubectl create deploy hpa-demo --image=nginx:1.25
kubectl set resources deploy/hpa-demo --requests=cpu=100m
kubectl autoscale deploy/hpa-demo --cpu-percent=50 --min=1 --max=10

# 制造负载
kubectl run load --rm -it --image=busybox -- sh -c \
  "while true; do wget -q -O- http://hpa-demo; done"

# 观察（另一个终端）
watch -n2 'kubectl get hpa; kubectl get pods -l app=hpa-demo'

# 停下负载，观察缩容要多久（默认 5 分钟稳定窗口）
```

你会看到：**扩容很快（几十秒），缩容很慢（5 分钟以上）**。这个不对称是有意的——扩慢了会丢请求，缩快了会抖动。
:::

下一章讲配置管理：ConfigMap 和 Secret 那些"改了不生效"的坑，以及怎么做到配置变更自动滚动更新。
