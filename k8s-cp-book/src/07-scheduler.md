<!-- part: 三、调度与控制器 -->

# 第 7 章　scheduler：为什么这个 Pod 一直 Pending

> `Pending` 是 K8s 最神秘的状态之一。它可能是资源不足、可能是亲和性冲突、可能是污点、可能是 PVC 没绑上、也可能是 scheduler 自己挂了。这一章把调度拆成两个阶段 + 三个插件，让每个 Pending 都能定位到具体原因。

## 7.1 调度的两阶段模型

```text
新 Pod 创建（schedulerName: default-scheduler）
        │
        ▼
  ┌─────────────────────┐
  │  Scheduling Cycle    │  串行，一次调度一个 Pod
  │                      │
  │  ① Pre-filter        │  预处理（算节点集合）
  │  ② Filter            │  过滤出可行的节点（Filter 插件链）
  │  ③ Post-filter       │  没有可行节点时，给 Pending 原因
  │  ④ Pre-score         │
  │  ⑤ Score             │  给可行节点打分（0-100）
  │  ⑥ Normalize score   │
  │  ⑦ Reserve           │  预占资源
  │  ⑧ Permit            │  等待（用于 gang scheduling）
  │                      │
  └─────────┬───────────┘
            │
            ▼
  ┌─────────────────────┐
  │  Binding Cycle       │  异步
  │                      │
  │  ⑨ Bind              │  写 Pod.Spec.NodeName 到 apiserver
  │  ⑩ Post-bind         │
  └─────────────────────┘
```

**关键点**：

```text
Scheduling Cycle 是串行的 —— 整个集群同一时刻只有一个 Pod 在调度
→ 这是为什么大量 Pod 同时创建时会排队
→ 单个 Pod 的调度耗时 通常 < 1ms，但如果插件多（亲和性复杂），能到几十 ms

实测数据：
  简单 Pod（无亲和性）            ~0.3 ms
  带 nodeAffinity + podAffinity   ~3 ms
  带 3 个自定义调度插件            ~15 ms

调度吞吐上限 ≈ 1000 / (单次耗时ms) Pod/秒
  0.3ms → 3000 Pod/s（理论）
  实际瓶颈在 apiserver 的 bind 写入，约 100-300 Pod/s
```

## 7.2 Filter：哪些节点被排除了

Filter 插件按顺序执行，第一个失败的插件决定 Pending 原因。

| 插件 | 检查什么 | 失败后的 Event 关键词 |
|---|---|---|
| `NodeUnschedulable` | `spec.unschedulable` | `node(s) were unschedulable` |
| `NodeName` | Pod 指定的 nodeName 存在 | `node(s) didn't match` |
| `TaintToleration` | 污点与容忍 | `node(s) had untolerated taint` |
| `NodeAffinity` | nodeSelector / nodeAffinity | `node(s) didn't match Pod's node affinity/selector` |
| `NodePorts` | 端口冲突 | `node(s) didn't have free ports` |
| `NodeResourcesFit` | CPU/内存/临时存储 | `Insufficient cpu` / `Insufficient memory` |
| `VolumeBinding` | PVC 能否在该节点绑定 | `node(s) had volume node affinity conflict` |
| `PodTopologySpread` | 拓扑分布约束 | `node(s) didn't match pod topology spread constraints` |
| `InterPodAffinity` | Pod 间亲和/反亲和 | `node(s) didn't match pod anti-affinity rules` |
| `VolumeZone` | PV 的 zone 与节点 zone | `node(s) had volume node affinity conflict` |
| `NodeVolumeLimits` | 云盘的挂载数上限 | `node(s) exceed max volume count` |

**读 Pending 原因的正确姿势**：

```bash
kubectl describe pod mypod | sed -n '/Events:/,$p'
```

```text
Events:
  Type     Reason            Age   From               Message
  ----     ------            ----  ----               -------
  Warning  FailedScheduling  30s   default-scheduler  0/5 nodes are available:
           3 node(s) had untolerated taint {node-role.kubernetes.io/control-plane: },
           2 Insufficient memory. preemption: 0/5 nodes are available:
           2 No preemption victims found for incoming pod,
           3 Preemption is not helpful for scheduling.
```

**这一条 Event 里包含了三层信息**：

```text
① 0/5 nodes are available          → 没有节点通过 filter
② 3 个因为污点 + 2 个因为内存不足    → 每个失败原因及数量
③ preemption: 0/5 ...              → 抢占也失败了，以及为什么
```

::: warn 小心踩坑
- **`Insufficient memory` 说的是 requests 不是实际用量**。节点内存看起来有 50% 空闲但 Pod 还是 Pending，是因为 requests 已经分配满了。
- **`node(s) had volume node affinity conflict` 通常是 PV 和 Pod 在不同可用区**，这在多云/多 AZ 集群极常见。
- **`0/0 nodes are available` 说明没有 Ready 节点**（节点全 NotReady，或者 scheduler 的 node informer 没同步）。
- **`preemption: 0/5 nodes are available: 5 Preemption is not helpful`** 说明抢占也救不了——通常是 Pod 的 requests 比任何节点都大。
:::

## 7.3 Score：为什么选了那个节点

**默认的打分权重**（1.28）：

```text
NodeResourcesFit             weight 1   （LeastAllocated 或 MostAllocated 或 RequestedToCapacityRatio）
ImageLocality                weight 1   （节点上已有镜像的加分）
InterPodAffinity             weight 2
NodeAffinity                 weight 2
PodTopologySpread            weight 2
TaintToleration              weight 3
NodeResourcesBalancedAllocation  weight 1

总分 = Σ(插件得分 × 权重) / Σ权重
```

**默认策略是 `LeastAllocated`**：优先选资源使用率最低的节点。

```text
问题：LeastAllocated 会导致"碎片化"
  3 个节点各 32 核
  调度 10 个 8 核的 Pod：
    → 每个节点各放 3 个（24 核）
    → 剩余 3 个节点各 8 核，但一个 16 核的 Pod 放不下
    → 集群总空闲 24 核，但 16 核的 Pod 却 Pending
```

**改成 `MostAllocated` 或者 `RequestedToCapacityRatio`**：

```yaml
apiVersion: kubescheduler.config.k8s.io/v1
kind: KubeSchedulerConfiguration
profiles:
- schedulerName: default-scheduler
  pluginConfig:
  - name: NodeResourcesFit
    args:
      scoringStrategy:
        type: RequestedToCapacityRatio
        requestedToCapacityRatio:
          shape:
          - utilization: 0
            score: 0
          - utilization: 60
            score: 80
          - utilization: 100
            score: 100
        resources:
        - name: cpu
          weight: 1
        - name: memory
          weight: 1
```

```text
这个配置的意思是：
  利用率 0%   → 0 分
  利用率 60%  → 80 分（鼓励往中等负载的节点放）
  利用率 100% → 100 分（最高，尽量填满）

效果："装箱优先"，减少碎片，但会更不均衡（不适合延迟敏感服务）
```

## 7.4 抢占（Preemption）：高优先级 Pod 怎么挤进来

```text
场景：
  节点资源已满，来了一个高优先级的 Pod
  → Filter 全失败
  → Post-filter 阶段触发抢占
  → 找一组"受害者"（低优先级 Pod），把它们驱逐掉
  → 高优先级 Pod 获得资源
```

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: critical
value: 1000000
globalDefault: false
preemptionPolicy: PreemptLowerPriority   # 默认
description: "核心业务"
---
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: batch
value: 100
preemptionPolicy: Never                  # 不抢占别人
description: "批处理任务"
```

**抢占的四个陷阱**：

```text
陷阱一：不抢占同节点上的 Pod 可能也放不下
  → Event 里显示 "Preemption is not helpful for scheduling"
  → 原因：即使驱逐受害者，节点资源仍然不够

陷阱二：PDB 会阻止抢占
  → 如果所有受害者都被 PodDisruptionBudget 保护
  → 抢占失败
  → Event: "not enough victims, cannot preempt"
  → PDB 只影响"优雅驱逐"，抢占时也会遵守（1.27+）

陷阱三：抢占后不一定立刻调度
  → 抢占只是把受害者标记为删除
  → 实际删除要等 kubelet 处理（grace period）
  → 高优先级 Pod 可能要等几十秒才能被调度

陷阱四：抢占的风暴
  → 大量高优先级 Pod 同时到达
  → 抢占 → 被抢占的 Pod 又重新调度 → 再抢占
  → 集群持续震荡
```

```bash
# 看抢占事件
kubectl get events -A --field-selector reason=Preempted
kubectl get events -A --field-selector reason=Preempting
```

::: warn 小心踩坑
- **不要给所有工作负载都设 priority**。没有 priority 的 Pod 是 0，比任何正数都低，会被任何有 priority 的 Pod 抢占。
- **`system-cluster-critical` 和 `system-node-critical` 是保留的**，不要用在业务上；反过来说，如果业务 Pod 被它们抢占了，说明资源严重不足。
- **抢占不考虑 `terminationGracePeriodSeconds`**，抢占一个 300 秒优雅退出的 Pod，会让高优先级 Pod 等 300 秒。
:::

## 7.5 亲和性与反亲和性的性能陷阱

```yaml
# 反亲和：同一个 service 的 Pod 不要在同一节点
affinity:
  podAntiAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
    - labelSelector:
        matchLabels:
          app: nginx
      topologyKey: kubernetes.io/hostname
```

**`requiredDuringScheduling` 的性能代价**：

```text
scheduler 要为每个待调度 Pod 检查：
  每个候选节点上所有 Pod 的标签

复杂度 O(节点数 × 该节点上的 Pod 数)

200 节点 × 每个 50 Pod = 10000 次标签匹配
→ 单次调度从 0.3ms 涨到 5ms
→ 如果有 100 个 Pod 同时创建，要 500ms 才能调度完
```

**用 `topologySpreadConstraints` 替代 `podAntiAffinity`**（1.19+ GA，性能好很多）：

```yaml
topologySpreadConstraints:
- maxSkew: 1
  topologyKey: topology.kubernetes.io/zone
  whenUnsatisfiable: DoNotSchedule
  labelSelector:
    matchLabels:
      app: nginx
  minDomains: 3              # 1.28 beta，至少分布在 3 个域
  nodeAffinityPolicy: Honor
  nodeTaintsPolicy: Honor
```

```text
两者区别：
  podAntiAffinity：绝对约束，"不要和同类在同一节点"
  topologySpread：相对约束，"各个域的数量差不超过 maxSkew"

topologySpread 的优势：
① 更灵活（允许一定的不均衡，避免无效调度）
② scheduler 内部有优化，性能更好
③ 能表达"尽量分散但不强求"
```

## 7.6 Pending 的十种原因与对应动作

| # | Event 关键词 | 根因 | 动作 |
|---|---|---|---|
| 1 | `Insufficient cpu/memory` | requests 超过节点可分配 | 减 requests / 扩容 / 看碎片 |
| 2 | `untolerated taint` | 污点不匹配 | 加 toleration / 去污点 |
| 3 | `didn't match Pod's node affinity` | 节点选择器错 | 检查 label |
| 4 | `didn't match pod anti-affinity` | 反亲和太严 | 改 preferred 或放宽 |
| 5 | `volume node affinity conflict` | PV 在别的 AZ | 改 PV 或加 nodeSelector |
| 6 | `didn't have free ports` | hostPort 冲突 | 去掉 hostPort |
| 7 | `exceed max volume count` | 云盘挂载数上限 | 换机型 / 减 PV 数 |
| 8 | `topology spread constraint` | 分布约束不满足 | 改成 `ScheduleAnyway` |
| 9 | `0/0 nodes are available` | 没有 Ready 节点 | 查节点状态 |
| 10 | 没有任何 Event | scheduler 挂了 / schedulerName 错 | `kubectl get pod -n kube-system -l component=kube-scheduler` |

**第 10 种最难查**，专门说一下：

```bash
# ① Pod 的 schedulerName 是不是 default-scheduler
kubectl get pod mypod -o jsonpath='{.spec.schedulerName}'

# ② scheduler 有没有在跑、是不是 leader
kubectl -n kube-system logs kube-scheduler-<node> | grep -i 'leader\|elected'

# ③ scheduler 的队列深度
kubectl get --raw /metrics | grep 'scheduler_pending_pods'
# scheduler_pending_pods{queue="active"} 0
# scheduler_pending_pods{queue="backoff"} 12    ← 这个不是 0 就是有问题
# scheduler_pending_pods{queue="unschedulable"} 340   ← 这个才是 Pending 的数量

# ④ scheduler 的调度延迟
kubectl get --raw /metrics | grep 'scheduler_scheduling_attempt_duration_seconds'
```

## 7.7 调度容量规划

```text
scheduler 的极限在哪？

指标：scheduler_schedule_attempts_total{result="scheduled"}
告警阈值：> 100 Pod/s 持续 5 分钟 → 调度成为瓶颈

调度不是集群规模的主要瓶颈，主要瓶颈是：
① apiserver 的 bind 写入（写 etcd）
② kubelet 的 Pod 启动速度（拉镜像、挂盘）
③ 实际上 Pod Pending 大多不是"调度慢"而是"调度不出去"
```

```promql
# 调度吞吐
rate(scheduler_schedule_attempts_total{result="scheduled"}[5m])

# 调度延迟 P99
histogram_quantile(0.99,
  rate(scheduler_pod_scheduling_attempt_duration_seconds_bucket[5m]))

# 不可调度的 Pod 数（真正的 Pending）
scheduler_pending_pods{queue="unschedulable"}

# 反调度（backoff）的 Pod 数
scheduler_pending_pods{queue="backoff"}
```

::: tip 一句话记住
Pending 的排查就是**读那一条 Event**。`0/5 nodes are available` 后面的每一段都是原因和数量，
按数量最多的那个原因去排查，一次就准。
:::

::: note 补充说明
1.28 引入了 `scheduler_pod_max_scheduling_attempts`（默认 16），一个 Pod 调度失败 16 次后不再尝试，直到集群状态有变化（有节点变化、有 Pod 完成）才会重试。这解决了几千个不可调度 Pod 反复重试打爆 scheduler 的问题——但也意味着"集群看起来没变化时，Pod 不会自动重试"。
:::

::: do 动手试试
```bash
# 1. 造一个不可能调度的 Pod，看 Event 长什么样
kubectl create deployment bad --image=nginx --replicas=1 --dry-run=client -o yaml | \
  sed 's|image: nginx|image: nginx\n        resources:\n          requests:\n            memory: 900Gi|' | \
  kubectl apply -f -

sleep 5
kubectl describe pod -l app=bad | sed -n '/Events:/,$p'
kubectl delete deployment bad

# 2. 看 scheduler 的实时队列
kubectl get --raw /metrics | grep -E '^scheduler_pending_pods'

# 3. 看调度延迟分布
kubectl get --raw /metrics | grep 'scheduler_pod_scheduling_attempt_duration_seconds_bucket' | head
```
:::
