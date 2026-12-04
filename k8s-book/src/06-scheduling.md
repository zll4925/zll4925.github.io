# 第 6 章　调度：Pod 为什么去了那台机器

"明明节点还有 8G 内存，为什么 Pod 一直 Pending？"

因为调度看的是 **requests 之和**，不是实际用量。这一章把调度器完整拆开，让你能从 Event 里一句话读出答案。

## 6.1 调度器在做什么

一个 Pod 从创建到绑定节点，调度器只做两件事：

```
Filter（过滤）→ 剩下 N 个可用节点
Score（打分）→ 选一个分最高的
Bind（绑定）→ 写 spec.nodeName
```

**只有通过所有 Filter 的节点才进入打分**。一个都不过，Pod 就 Pending，并且把原因写进 Event。

Filter 阶段的关键插件（按排除概率从高到低）：

| 插件 | 检查什么 | Event 里的关键词 |
|---|---|---|
| `NodeResourcesFit` | CPU/内存/Pod 数/ephemeral-storage 够不够 | `Insufficient cpu` / `Insufficient memory` |
| `TaintToleration` | 节点污点能不能容忍 | `had taint {...}, that the pod didn't tolerate` |
| `NodeAffinity` | nodeSelector / nodeAffinity 是否满足 | `node(s) didn't match Pod's node affinity/selector` |
| `VolumeBinding` | PVC 能不能在这个节点挂上 | `node(s) had volume node affinity conflict` |
| `InterPodAffinity` | 反亲和有没有冲突 | `node(s) didn't match pod anti-affinity rules` |
| `PodTopologySpread` | 拓扑分布会不会超限 | `node(s) didn't match pod topology spread constraints` |
| `NodeUnschedulable` | 节点是否 cordon 了 | `node(s) were unschedulable` |

::: tip 一句话记住
**Pod Pending 时，`kubectl describe pod` 最后那段 Events 里的那句话，就是完整答案。不需要猜，也不需要搜。**
:::

## 6.2 第一层：把 Pod 钉到特定节点

### nodeSelector（最简单）

```yaml
spec:
  nodeSelector:
    disktype: ssd
```

节点要有 `disktype=ssd` 这个 label 才能被选中。**不满足就 Pending，没有回退。** 常用于"必须跑在 GPU 节点""必须跑在 SSD 节点"。

### nodeAffinity（更灵活）

```yaml
spec:
  affinity:
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:     # 硬性要求
        nodeSelectorTerms:
        - matchExpressions:
          - key: topology.kubernetes.io/zone
            operator: In
            values: ["az-a", "az-b"]
          - key: node-type
            operator: NotIn
            values: ["spot"]
      preferredDuringSchedulingIgnoredDuringExecution:    # 软性偏好
      - weight: 80
        preference:
          matchExpressions:
          - key: disktype
            operator: In
            values: ["ssd"]
```

名字很长，但拆开看就三段：

- `requiredDuringScheduling`：调度时必须满足；
- `preferredDuringScheduling`：能满足更好，不满足也能跑（带权重 1～100）；
- `IgnoredDuringExecution`：**运行中节点 label 变了，不会驱逐 Pod**。

最后这一段很关键：如果你把节点 label 从 `ssd` 改成 `hdd`，已经跑在上面的 Pod 不会动。K8s 目前没有 `RequiredDuringExecution` 的实现（曾经有过设计，没落地）。

支持的 operator：`In`、`NotIn`、`Exists`、`DoesNotExist`、`Gt`、`Lt`。

## 6.3 第二层：污点与容忍

污点是**节点拒绝 Pod** 的机制，方向和亲和性相反：

```bash
# 给节点打污点
kubectl taint node gpu-01 gpu=true:NoSchedule
# 去掉
kubectl taint node gpu-01 gpu=true:NoSchedule-
```

三种 effect：

| effect | 含义 |
|---|---|
| `NoSchedule` | 新 Pod 不能调度上来，**已有的不动** |
| `PreferNoSchedule` | 尽量不调度，但没别的地方还是会来 |
| `NoExecute` | 新 Pod 不能来，**已有的也会被驱逐**（除非容忍） |

Pod 侧写容忍：

```yaml
spec:
  tolerations:
  - key: gpu
    operator: Equal
    value: "true"
    effect: NoSchedule
  - key: node.kubernetes.io/not-ready      # 容忍节点未就绪
    operator: Exists
    effect: NoExecute
    tolerationSeconds: 300
```

**容忍 ≠ 绑定**。一个带 `tolerations` 的 Pod 也可以被调度到没有污点的节点。如果想"只能去 GPU 节点"，必须**同时**加 nodeAffinity：

```yaml
  tolerations:
  - {key: gpu, operator: Exists, effect: NoSchedule}
  affinity:
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
        - matchExpressions:
          - {key: gpu, operator: Exists}
```

这是"专用节点池"的标准写法，很多团队只写了 toleration，结果核心服务跑到了普通节点上。

内置的污点：

| 污点 | 谁打的 | 效果 |
|---|---|---|
| `node.kubernetes.io/not-ready` | node controller | 节点 NotReady 时自动加，触发驱逐 |
| `node.kubernetes.io/unreachable` | node controller | 节点失联 |
| `node.kubernetes.io/memory-pressure` | kubelet | 内存紧张 |
| `node.kubernetes.io/disk-pressure` | kubelet | 磁盘紧张 |
| `node.kubernetes.io/pid-pressure` | kubelet | PID 耗尽 |
| `node.kubernetes.io/unschedulable` | `kubectl cordon` | 禁止调度 |
| `node.kubernetes.io/network-unavailable` | 云厂商 | 网络没配好 |

::: warn 节点 NotReady 后的驱逐时间
默认 `--node-monitor-grace-period=40s`（判定失联）→ 打 `unreachable` 污点 → `tolerationSeconds` 默认 300s → **总共约 5 分 40 秒后开始驱逐 Pod**。

这个时间可以调（在 Pod 的 toleration 里设 `tolerationSeconds`），但调太短会导致"网络抖一下，全集群 Pod 大迁移"。**生产建议保持 300s，用多副本 + 反亲和来兜底。**
:::

## 6.4 第三层：Pod 之间互相吸引/排斥

### podAffinity：我要和谁在一起

```yaml
  affinity:
    podAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
      - labelSelector:
          matchLabels: {app: redis}
        topologyKey: kubernetes.io/hostname    # 同一个节点
```

典型场景：应用和它的本地缓存（同节点，走 localhost 或低延迟）。

### podAntiAffinity：我不要和谁在一起

```yaml
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:   # 硬反亲和
      - labelSelector:
          matchLabels: {app: web}
        topologyKey: kubernetes.io/hostname
```

典型场景：同一个服务的多个副本必须分散到不同节点。

**`topologyKey` 决定"分散到哪一级"**：

| topologyKey | 效果 |
|---|---|
| `kubernetes.io/hostname` | 不同节点 |
| `topology.kubernetes.io/zone` | 不同可用区 |
| `topology.kubernetes.io/region` | 不同地域 |

::: warn 硬反亲和的死锁
`replicas: 5` + `requiredDuringScheduling` 按 hostname 反亲和，但集群只有 3 个节点 → **永远有 2 个 Pod Pending**。

更糟的情况：滚动更新时 `maxSurge: 1`，新 Pod 需要新节点，但反亲和不允许，于是新 Pod Pending，旧 Pod 不删，发布卡死。

**生产上几乎永远用 `preferredDuringScheduling`（软反亲和），而不是 `required`。** 除非你能保证节点数 > 副本数。
:::

### 性能警告

`InterPodAffinity` 插件是调度器里**最慢的**。它要遍历节点上所有 Pod 的 label。在 5000 Pod 的集群里，带 podAffinity 的 Pod 调度耗时可能是普通 Pod 的 10 倍。

**大规模集群建议用 `topologySpreadConstraints` 替代 podAntiAffinity**，前者是 1.19+ 的原生实现，性能好得多。

## 6.5 拓扑分布：比反亲和更好用的方案

```yaml
spec:
  topologySpreadConstraints:
  - maxSkew: 1                                  # 各拓扑域之间数量差最大 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule            # 或 ScheduleAnyway（软）
    labelSelector:
      matchLabels: {app: web}
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: ScheduleAnyway
    labelSelector:
      matchLabels: {app: web}
```

理解 `maxSkew`：假设有 3 个可用区，`replicas: 6`，`maxSkew: 1`。

- 合法分布：`2/2/2`、`3/2/1`
- 非法分布：`4/1/1`（差 3 > 1）

和反亲和的区别：

| | podAntiAffinity | topologySpread |
|---|---|---|
| 表达 | "不要和它同节点" | "各域数量要均衡" |
| 节点数 > 副本数时 | 可以，但多余节点浪费 | 自动挑选最空的域 |
| 滚动更新 | 容易出现 Surge Pod 无处可去 | 更平滑 |
| 性能 | 差 | 好 |

**新项目建议直接用 `topologySpreadConstraints`。**

## 6.6 优先级与抢占

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: critical
value: 1000000
globalDefault: false
preemptionPolicy: PreemptLowerPriority
---
spec:
  priorityClassName: critical
```

高优先级 Pod 调度不上时，会**驱逐**低优先级 Pod 腾位置。这解决了"核心服务扩容时没资源"的问题。

K8s 内置两个：

| PriorityClass | value | 用途 |
|---|---|---|
| `system-cluster-critical` | 2000000000 | 控制面组件 |
| `system-node-critical` | 2000001000 | 节点级组件（CNI、kube-proxy） |

::: warn 抢占不是万能的
被抢占的 Pod 会进入 `Terminating`，需要走完优雅退出（可能 30 秒），所以**抢占之后新 Pod 还是要等**。

而且如果被抢占的是 StatefulSet 的 Pod，或者有 PDB 保护，抢占会失败。

另外，`preemptionPolicy: Never` 可以让高优先级 Pod "只优先排队，不抢占"，适合"重要但不紧急"的服务。
:::

## 6.7 为什么"有资源却 Pending"

这是最常见的困惑，四个原因：

**① 资源碎片**
节点 A 剩 3G，节点 B 剩 3G，但你的 Pod 要 4G。总量够，单节点不够。这叫**碎片**。

解法：让 Pod 的 requests 更小（拆分）、或者用 `descheduler` 整理、或者让大 Pod 有专属节点池。

**② requests 之和已满，但实际用量很低**
节点 16G，requests 之和 15.5G，实际用量 4G。调度器认为"没空间了"。

解法：重新校准 requests（按 P50 设），或者开 **in-place pod resize**（1.27 alpha / 1.33 beta）动态调整。

**③ 端口冲突（hostNetwork/hostPort）**
用了 `hostPort` 的 Pod，同节点同端口只能有一个。Event 会写 `node(s) didn't have free ports for the requested pod ports`。

**④ PVC 的节点亲和**
PVC 背后的 PV 在 `az-a`，但那个区的节点满了。Event 写 `node(s) had volume node affinity conflict`。这是**跨可用区集群最容易踩的坑**：Pod 被调度到别的区，但云盘挂不上。

## 6.8 手动干预调度

有时候需要强制：

```bash
# ① cordon：标记不可调度（不影响已运行的）
kubectl cordon node1
kubectl uncordon node1

# ② drain：驱逐 + 标记不可调度（维护用）
kubectl drain node1 --ignore-daemonsets --delete-emptydir-data --timeout=300s
# 用完记得 uncordon！

# ③ 直接指定节点（跳过调度器）
kubectl patch pod mypod -p '{"spec":{"nodeName":"node1"}}'
# 注意：只能创建时指定，且不会检查资源
```

::: warn drain 之后忘记 uncordon
这是运维事故的常见起因：维护完节点，`kubectl drain` 的节点忘了 `uncordon`，集群实际可用容量少了一台。几个月后容量不够才发现。

**建议把 drain/uncordon 写成一个脚本，drain 时在群里发个提醒，或者用 taint 临时标记。**
:::

## 6.9 descheduler：让集群自己整理

调度是一次性决策，跑久了会失衡：新节点空着、老节点挤满。

**descheduler** 是社区项目，定期检查并驱逐"位置不合理"的 Pod，让调度器重新安排：

```yaml
apiVersion: descheduler/v1alpha1
kind: DeschedulerPolicy
strategies:
  LowNodeUtilization:
    enabled: true
    params:
      nodeResourceUtilizationThresholds:
        thresholds: {cpu: 20, memory: 20, pods: 20}       # 低于这个算"空"
        targetThresholds: {cpu: 50, memory: 50, pods: 50} # 高于这个算"挤"
  RemoveDuplicates:
    enabled: true
  PodLifeTime:
    enabled: true
    params:
      maxPodLifeTimeSeconds: 604800    # 超过 7 天的 Pod 滚动一次
```

它**只驱逐，不调度**——驱逐后由调度器重新安排。所以必须配合 PDB，否则会把服务打挂。

## 6.10 调度失败速查表

| Event 关键词 | 根因 | 修法 |
|---|---|---|
| `Insufficient cpu` | requests 总和超了 | 降 requests / 加节点 / 查是否有大 Pod 占坑 |
| `Insufficient memory` | 同上 | 同上，注意看是不是 limit 太大 |
| `had taint ..., that the pod didn't tolerate` | 节点有污点 | 加 toleration，或换节点池 |
| `didn't match Pod's node affinity/selector` | label 不匹配 | `kubectl get node --show-labels` 核对 |
| `didn't match pod anti-affinity rules` | 反亲和冲突 | 改软反亲和，或加节点 |
| `volume node affinity conflict` | PV 在别的区 | 用 WaitForFirstConsumer 的 SC，或固定区 |
| `were unschedulable` | 节点被 cordon | `uncordon` |
| `didn't have free ports` | hostPort 冲突 | 换端口，或用 Service |
| `exceeded quota` | Namespace 配额满 | 提配额，或清理无用 Pod |
| `pod has unbound immediate PersistentVolumeClaims` | PVC 没绑定 | 查 SC、查存储容量 |

## 6.11 一个高可用调度的标准配置

把这一章的内容组合成生产模板：

```yaml
spec:
  replicas: 6
  template:
    spec:
      topologySpreadConstraints:
      # 优先跨可用区
      - maxSkew: 1
        topologyKey: topology.kubernetes.io/zone
        whenUnsatisfiable: ScheduleAnyway
        labelSelector:
          matchLabels: {app: web}
      # 其次跨节点
      - maxSkew: 1
        topologyKey: kubernetes.io/hostname
        whenUnsatisfiable: ScheduleAnyway
        labelSelector:
          matchLabels: {app: web}
      affinity:
        nodeAffinity:
          preferredDuringSchedulingIgnoredDuringExecution:
          - weight: 100
            preference:
              matchExpressions:
              - {key: node-pool, operator: In, values: ["general"]}
      priorityClassName: business-critical
      terminationGracePeriodSeconds: 45
```

这个配置的含义：**尽量跨区、尽量跨节点、优先普通节点池、资源紧张时优先保我**。四个约束全是软的，所以永远不会因为约束导致 Pending——这是生产配置的基本原则。

::: do 动手试试
故意制造四种 Pending，并读懂 Event：

```bash
# ① 资源不够
kubectl run big --image=nginx --requests=cpu=100 --restart=Never
kubectl describe pod big | tail -5

# ② 污点不匹配
kubectl taint node <node> test=1:NoSchedule
kubectl run t1 --image=nginx --restart=Never
kubectl describe pod t1 | tail -5
kubectl taint node <node> test=1:NoSchedule-

# ③ nodeSelector 不匹配
kubectl run t2 --image=nginx --restart=Never --overrides='{"spec":{"nodeSelector":{"no":"such"}}}'
kubectl describe pod t2 | tail -5

# ④ 硬反亲和超过节点数
kubectl create deploy anti --image=nginx --replicas=10
kubectl patch deploy anti --type=merge -p '{"spec":{"template":{"spec":{
  "affinity":{"podAntiAffinity":{"requiredDuringSchedulingIgnoredDuringExecution":[
    {"labelSelector":{"matchLabels":{"app":"anti"}},"topologyKey":"kubernetes.io/hostname"}
  ]}}}}}}'
kubectl get pods -l app=anti    # 只有节点数个 Running，其余 Pending
```

四个 Event 的措辞都记下来。**值班时看到 Pending，先读 Event，不要先重启。**
:::

下一章讲资源与弹性：requests 到底该设多少、HPA 为什么"不扩"或"乱扩"、以及集群自动扩缩容的边界。
