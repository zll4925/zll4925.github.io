# 第 5 章　控制器：谁在替你管 Pod

直接创建 Pod 有三个致命问题：挂了没人管、不能扩缩容、不能滚动更新。所以生产上你几乎不会直接写 `kind: Pod`，而是写控制器。

K8s 的控制器都遵循同一个模式：**watch 期望状态 → 读实际状态 → 调谐**。理解了这个模式，所有控制器（包括你自己写的 Operator）都是同一个东西的不同参数。

## 5.1 Deployment：无状态服务的事实标准

三层结构：

```
Deployment（管版本和策略）
    └── ReplicaSet（管副本数，每个版本一个）
            └── Pod
```

为什么要多一层 RS？因为要**同时存在多个版本**，才能做滚动更新和回滚。`kubectl rollout history` 看到的就是历史 RS。

### 滚动更新的数学

```yaml
spec:
  replicas: 10
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 1          # 最多超出 replicas 多少个
      maxUnavailable: 0    # 最多有多少个不可用
```

这两个参数决定了更新的**速度和风险**：

| maxSurge | maxUnavailable | 效果 | 适用 |
|---|---|---|---|
| 1 | 0 | 先起新的，等 Ready 再删旧的。**容量不降**，最慢 | 核心服务，不能掉容量 |
| 0 | 1 | 先删旧的，再起新的。**容量会降**，省资源 | 资源紧张、可接受短暂降级 |
| 25%（默认） | 25%（默认） | 混合，快 | 一般服务 |
| 1 | 1 | 一进一出，速度中等 | 折中 |

`maxSurge: 1` + `maxUnavailable: 0` + `replicas: 10` 的更新过程：

```
初始：[v1 v1 v1 v1 v1 v1 v1 v1 v1 v1]
step1: 起 1 个 v2，等 Ready   → 11 个 Pod（超了 1 个）
step2: 删 1 个 v1             → 10 个（1 v2 + 9 v1）
step3: 再起 1 个 v2           → 11 个
...
step10: 全 v2
```

**关键点：`maxUnavailable: 0` 时，新 Pod 必须 Ready 才会继续。** 所以如果你的 readiness 探针配错了（永远不 Ready），发布会**永久卡住**，而且集群里会多出一堆 Pending 或 CrashLoop 的 Pod。

```bash
kubectl rollout status deploy/web --timeout=300s
kubectl rollout pause deploy/web     # 暂停，做金丝雀
kubectl rollout resume deploy/web
kubectl rollout undo deploy/web      # 回滚到上一版
kubectl rollout undo deploy/web --to-revision=3
kubectl rollout history deploy/web --revision=3
```

### revisionHistoryLimit

```yaml
spec:
  revisionHistoryLimit: 3     # 默认 10
```

保留多少个旧 RS。设太大会让 etcd 里堆积大量无用的 RS 对象（每个 RS 还带着完整的 Pod 模板），在大集群里这是真实的 etcd 压力来源。**建议 3～5。**

::: warn 回滚不是万能的
`kubectl rollout undo` 只回滚**镜像和 Pod 模板**。它不会回滚：
- 数据库 schema 变更（这个最要命）
- ConfigMap/Secret 的改动（除非你用了带 hash 的引用，见第 8 章）
- CRD 的变更
- 已经发出的消息

所以"回滚"能救的只是"代码 bug"，救不了"数据已经被改坏"。这就是为什么数据库变更必须**向前兼容**（先加字段，再发代码，最后删旧字段）。
:::

## 5.2 StatefulSet：有状态服务的正确姿势

StatefulSet 和 Deployment 的差别，全部来自一个前提：**每个副本是不一样的**。

| 维度 | Deployment | StatefulSet |
|---|---|---|
| Pod 名字 | `web-7d4b9-x2k1p`（随机） | `db-0`、`db-1`、`db-2`（有序） |
| 网络标识 | 无（靠 Service 负载均衡） | `db-0.svc-name.ns.svc.cluster.local`（稳定 DNS） |
| 存储 | 共享或不用 | 每个 Pod 独立的 PVC |
| 启动顺序 | 并行 | **串行**（0 → 1 → 2，前一个 Ready 才起下一个） |
| 删除顺序 | 并行 | **逆序**（2 → 1 → 0） |
| 扩缩容 | 任意 | 只能逐个 |

### 稳定网络标识：Headless Service

```yaml
apiVersion: v1
kind: Service
metadata:
  name: db-headless
spec:
  clusterIP: None          # 这就是 headless
  selector: {app: mysql}
  ports: [{port: 3306}]
```

`clusterIP: None` 意味着**不做负载均衡**，DNS 直接返回所有 Pod IP。配合 StatefulSet，每个 Pod 会得到：

```
db-0.db-headless.default.svc.cluster.local → 10.244.1.5
db-1.db-headless.default.svc.cluster.local → 10.244.2.7
```

MySQL 主从、Kafka broker、ZooKeeper、etcd 这类需要"互相认识"的集群，全靠这个。

### 存储模板

```yaml
  volumeClaimTemplates:
  - metadata:
      name: data
    spec:
      accessModes: ["ReadWriteOnce"]
      storageClassName: ssd
      resources:
        requests:
          storage: 100Gi
```

每个 Pod 会创建一个 PVC：`data-db-0`、`data-db-1`、`data-db-2`。

**关键行为：删 Pod 不删 PVC。** 这是有意的——数据不能因为一次重启就没了。所以：

```bash
kubectl delete sts db            # PVC 还在！需要手动删
kubectl delete pvc -l app=mysql
```

::: warn StatefulSet 无法"扩容后缩容再扩容"保留数据
`db-0` 缩到 0 再扩回 3，`db-0` 会重新挂上原来的 PVC（数据在），但 `db-1`/`db-2` 的数据取决于你删没删 PVC。这个行为经常让人误以为"数据丢了"。

**记住：StatefulSet 的 PVC 生命周期和 Pod 是解耦的，删 Pod 不等于删数据。**
:::

### partition：StatefulSet 的金丝雀

```yaml
spec:
  updateStrategy:
    type: RollingUpdate
    rollingUpdate:
      partition: 2       # 只更新序号 >= 2 的 Pod
```

`replicas: 5` + `partition: 2` 时，只有 `db-2`、`db-3`、`db-4` 会更新，`db-0`/`db-1` 保持旧版本。等验证没问题，把 `partition` 改成 0，全部更新。

这是**有状态服务唯一安全的灰度方式**——因为 StatefulSet 的更新是逆序的（从大到小），`partition` 恰好让你先动"最不重要"的那几个。

## 5.3 DaemonSet：每个节点一个

日志采集（fluent-bit）、监控 agent（node-exporter）、网络插件（calico-node）、存储插件（csi-node）都用它。

```yaml
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: node-exporter
spec:
  selector:
    matchLabels: {app: node-exporter}
  updateStrategy:
    type: RollingUpdate
    rollingUpdate:
      maxUnavailable: 10%      # 1.22+ 支持百分比
  template:
    spec:
      hostNetwork: true
      hostPID: true
      tolerations:             # 关键：容忍所有污点，否则控制面节点不会有
      - operator: Exists
      containers:
      - name: exporter
        image: prom/node-exporter:v1.7.0
        resources:
          requests: {cpu: 50m, memory: 64Mi}
          limits:   {memory: 128Mi}
```

三个高频问题：

**① 控制面节点上没有 DaemonSet Pod。**
因为控制面有 `node-role.kubernetes.io/control-plane:NoSchedule` 污点。需要加 `tolerations: [{operator: Exists}]`。

**② 新节点加入后 DaemonSet 没起来。**
检查节点是否 Ready、是否有 `node.kubernetes.io/unschedulable` 污点、资源是否够（DaemonSet 也要过调度器）。

**③ 更新 DaemonSet 时业务抖动。**
`maxUnavailable: 1` 是一个一个滚动，`10%` 在大集群里可能一次更新几十个节点。**日志/监控 agent 更新时，建议 `maxUnavailable: 1` 或 `5%`**。

## 5.4 Job 与 CronJob

### Job：跑一次就结束

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: migrate
spec:
  completions: 1          # 需要成功几次
  parallelism: 1          # 同时跑几个
  backoffLimit: 3         # 失败重试次数（总重试，不是并发）
  activeDeadlineSeconds: 600   # 整个 Job 超时，超了直接 Failed
  ttlSecondsAfterFinished: 3600 # 完成后 1 小时自动删（1.23+）
  template:
    spec:
      restartPolicy: Never     # Job 必须是 Never 或 OnFailure
      containers:
      - name: migrate
        image: myapp:1.0
        command: ["/app/migrate"]
```

`completions` 和 `parallelism` 的组合决定模式：

| completions | parallelism | 模式 |
|---|---|---|
| 1 | 1 | 单次任务 |
| N | 1 | 串行跑 N 次 |
| N | M | 并行跑，总共 N 次成功（工作队列模式） |
| 不设 | 不设 | 只要有一个成功就完成（1.24+ 用 `completionMode: Indexed` 做分片） |

::: warn Job 的 `restartPolicy` 不能是 Always
写了会直接被 apiserver 拒绝：`spec.template.spec.restartPolicy: Unsupported value: "Always"`。

原因是 Job 需要知道"容器退出了"才算完成，而 `Always` 意味着"永远重启"，语义冲突。
:::

**`backoffLimit` 的坑**：它是**总重试次数**，不是"连续失败次数"。如果 Job 有 10 个 Pod，每个失败 3 次，`backoffLimit: 3` 会让整个 Job 在第一个 Pod 失败 3 次后就 Failed，剩下的都不跑了。

### CronJob：定时任务

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: backup
spec:
  schedule: "0 2 * * *"              # 每天 2 点（UTC！）
  timeZone: "Asia/Shanghai"          # 1.27+ 支持时区，强烈建议加
  concurrencyPolicy: Forbid          # Allow / Forbid / Replace
  startingDeadlineSeconds: 300       # 错过多久内还补跑
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  suspend: false
  jobTemplate:
    spec:
      backoffLimit: 2
      template:
        spec:
          restartPolicy: OnFailure
          containers:
          - name: backup
            image: mysql:8.0
            command: ["/bin/sh","-c","mysqldump ... | gzip > /backup/$(date +%F).sql.gz"]
```

四个必须理解的参数：

**`schedule` 默认是 UTC**。`0 2 * * *` 在 UTC 时区是北京时间 10 点。不加 `timeZone` 的定时任务，时区错了就是"半夜备份变成了上午备份，把生产库拖慢"。

**`concurrencyPolicy`**：
- `Allow`（默认）：上一次没跑完，下一次照跑 → **可能并发跑两个备份，把磁盘打满**；
- `Forbid`：上一次没跑完，跳过这一次；
- `Replace`：杀掉上一次，跑新的。

**`startingDeadlineSeconds`**：控制器因故停机（比如 apiserver 挂了）错过了执行时间，超过这个秒数就不再补跑。不设的话，K8s 会在恢复后**一次性补跑所有错过的任务**——如果你有 100 个错过的备份，会瞬间起 100 个 Job。

**`successfulJobsHistoryLimit`**：不设的话 Job 对象会一直堆着，几周后 etcd 里几千个 Completed 的 Job，`kubectl get jobs` 卡半天。

::: tip 一句话记住
**CronJob 三件套：`timeZone` 不写就是 UTC、`concurrencyPolicy: Forbid` 防并发、`startingDeadlineSeconds` 防补跑风暴。**
:::

## 5.5 PDB：驱逐时的保底

节点维护（`kubectl drain`）时，K8s 会驱逐节点上的 Pod。如果这个服务只有 3 个副本全在这台机器上，驱逐完就全没了。

**PodDisruptionBudget** 就是给"自愿中断"设个下限：

```yaml
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: web-pdb
spec:
  minAvailable: 2            # 至少保留 2 个
  # maxUnavailable: 1        # 或者：最多不可用 1 个（二选一）
  selector:
    matchLabels: {app: web}
```

效果：`kubectl drain` 时，如果驱逐会导致可用副本 < 2，**drain 会卡住并等待**，直到有 Pod 在别的节点起来。

::: warn PDB 会导致 drain 永久卡住
如果 `minAvailable` 等于 `replicas`（比如 3 副本设 `minAvailable: 3`），那么**永远无法驱逐任何一个 Pod**，drain 会一直等。

同理，如果副本全在同一节点，且集群资源不够起新 Pod，drain 也会卡死。

修法：`kubectl drain --disable-eviction` 跳过 PDB（危险），或者先扩容、先反亲和打散。**PDB 必须配合 `topologySpreadConstraints` 用，否则形同虚设。**
:::

PDB 只保护**自愿中断**（drain、升级）。节点宕机、OOM 驱逐这些**非自愿中断**不受 PDB 约束——这点很多人误解。

## 5.6 怎么选：一张决策表

| 你的服务特征 | 用什么 |
|---|---|
| 无状态 HTTP 服务 | **Deployment** |
| 有状态（数据库、MQ、ZK） | **StatefulSet** |
| 每个节点都要跑一份 | **DaemonSet** |
| 跑完就结束 | **Job** |
| 定时跑 | **CronJob** |
| 需要固定 IP / 固定节点 | StatefulSet + headless，或 NodePort |
| 只需要一个实例且不能并发 | Deployment + `replicas: 1` + `strategy: Recreate` |

最后一行值得展开：有些老应用不支持多实例（比如用了本地文件锁），必须 `Recreate` 策略——**先杀掉旧的，再起新的**。用 `RollingUpdate` 会出现两个实例抢同一个锁，第二个起不来，滚动更新卡死。

```yaml
spec:
  strategy:
    type: Recreate      # 会有一段完全不可用的时间
```

## 5.7 控制器不工作的排查顺序

"我改了 Deployment，但 Pod 没变"——按这个顺序查：

```
① kubectl get deploy web -o jsonpath='{.metadata.generation}/{.status.observedGeneration}'
   不相等 → 控制器没处理 → 查 controller-manager 是否健康、webhook 是否卡住

② kubectl describe deploy web | tail -20
   看 Events 有没有 ReplicaFailure / FailedCreate

③ kubectl get rs -l app=web
   有没有新 RS？新 RS 的 DESIRED 是多少？
   新 RS 存在但 DESIRED=0 → 可能是 quota 不够

④ kubectl get events --sort-by=.lastTimestamp | tail -20
   看 FailedCreate: exceeded quota / forbidden

⑤ kubectl get pod -l app=web -o wide
   Pod 起来了但一直 Pending → 调度问题（第 6 章）
   Pod 起来了但 CrashLoop → 应用问题（第 18 章）
```

这五步能覆盖 95% 的"发布没生效"。

::: do 动手试试
观察滚动更新的全过程，并故意让它卡住：

```bash
kubectl create deploy roll --image=nginx:1.25 --replicas=4
kubectl rollout status deploy/roll

# 换一个不存在的镜像，看卡在哪
kubectl set image deploy/roll nginx=nginx:not-exist
kubectl rollout status deploy/roll --timeout=30s
kubectl get rs
kubectl describe pod -l app=roll | grep -A3 Events

# 回滚
kubectl rollout undo deploy/roll
kubectl rollout status deploy/roll
```

观察重点：**新 RS 创建了但 Pod 一直 ImagePullBackOff，旧 RS 的副本数没有减少**——因为 `maxUnavailable` 允许它为 0 时，K8s 不会在"新 Pod 没 Ready"的情况下删旧 Pod。这就是"发布卡住但服务没挂"的原因，也是滚动更新的安全边界。
:::

下一章讲调度：Pod 到底被放到哪台机器上，以及为什么有时候"明明有资源却 Pending"。
