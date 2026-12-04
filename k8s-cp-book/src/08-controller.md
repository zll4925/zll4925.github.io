# 第 8 章　controller-manager：自愈是怎么失效的

> K8s 的自愈能力全在 controller 里。它一旦出问题，症状非常隐蔽：**没有报错、没有告警，只是“该做的事没做”**。Pod 挂了不重建、ReplicaSet 不补副本、Endpoints 不更新——这些都不会产生错误日志。

## 8.1 一切皆 reconcile

```text
controller 的核心循环：

  for {
    ① 从 workqueue 取一个 key（namespace/name）
    ② 从 informer 缓存读取对象的"期望状态"
    ③ 读取集群的"实际状态"
    ④ 计算差异
    ⑤ 执行动作让实际状态靠近期望状态
    ⑥ 成功 → Forget(key)
       失败 → AddRateLimited(key)（指数退避重试）
  }
```

**三个关键组件**：

```text
Informer
  → 与 apiserver 建立 watch，把对象缓存在本地（store）
  → 提供 List/Watch 语义，避免每次都查 apiserver
  → 用 reflector + DeltaFIFO 实现，断连后自动 resync

Workqueue
  → 去重的队列（同一个 key 只会排队一次）
  → 支持 rate limiter（失败重试的退避）
  → 支持延迟入队（AddAfter）

Reconciler
  → 业务逻辑，读期望状态、改实际状态
  → 必须幂等
```

```text
为什么用 workqueue 而不是直接处理事件：
① 去重：一个 Pod 在 1 秒内变化 5 次，只需要 reconcile 一次（拿最新的）
② 退避：失败后不立即重试，避免打爆 apiserver
③ 限速：全局的 QPS 上限保护 apiserver
④ 并发：多个 worker 并行处理不同的 key（同一个 key 不会并行）
```

## 8.2 一个 Deployment 更新的完整链路

```text
kubectl set image deploy/nginx nginx=nginx:1.25.4
        │
        ▼
① apiserver 写入 Deployment（spec.template 变了，generation 从 3 → 4）
        │
        ▼
② deployment-controller 收到事件，reconcile
    ├─ 创建新的 ReplicaSet（名字带 template hash）
    ├─ 标记旧 RS 的 replicas 要缩减
    └─ 更新 Deployment.status（observedGeneration=4）
        │
        ▼
③ replicaset-controller 收到新 RS 事件，reconcile
    └─ 创建一个 Pod（初始 replicas=1，逐步增加）
        │
        ▼
④ scheduler 给 Pod 分配 nodeName
        │
        ▼
⑤ kubelet 收到 Pod 的绑定，开始拉镜像、起容器
        │
        ▼
⑥ kubelet 更新 Pod.status（phase=Running, containerStatuses[].ready=true）
        │
        ▼
⑦ endpoint-controller 看到 Pod ready，把它加进 Endpoints/EndpointSlice
        │
        ▼
⑧ deployment-controller 看到新 RS 的 availableReplicas 达标
    → 缩减旧 RS 一个副本
    → 循环回到 ③，直到旧 RS 归零
```

**这条链路上任何一环卡住，表现都是“滚动更新卡住了”**：

```bash
kubectl rollout status deploy/nginx
# Waiting for deployment "nginx" rollout to finish:
#   1 out of 3 new replicas have been updated...
```

```text
定位方法：看每一层的实际数字

kubectl get deploy nginx -o wide
# NAME    READY   UP-TO-DATE   AVAILABLE   AGE
# nginx   3/3     1            3           10d
#         ↑       ↑            ↑
#         ready   spec 已更新的  available
#                 副本数

kubectl get rs -l app=nginx
# NAME               DESIRED   CURRENT   READY   AGE
# nginx-7d8f9c6b5    1         1         1       5s    ← 新 RS
# nginx-5b4a3d2e1    2         2         2       10d   ← 旧 RS

kubectl get pods -l app=nginx
# 如果新 Pod 是 Pending → 调度问题
# 如果新 Pod 是 ImagePullBackOff → 镜像问题
# 如果新 Pod 是 Running 但不 Ready → readinessProbe 失败
```

## 8.3 自愈失效的六种原因

### 原因一：controller-manager 挂了

```bash
kubectl -n kube-system get pod -l component=kube-controller-manager
# NAME                                    READY   STATUS
# kube-controller-manager-master-1        1/1     Running
# kube-controller-manager-master-2        0/1     CrashLoopBackOff   ←
```

```text
症状：
  Pod 挂了不重建
  Service 的 Endpoints 不更新
  Node 变 NotReady 后不驱逐 Pod（1.13+ 默认不再驱逐，靠 taint）

检查：
kubectl -n kube-system logs kube-controller-manager-<node> --tail=100
# 常见错误：
#   "leaderelection: failed to acquire lease"  → 选举失败（多副本时）
#   "the server was unable to return a response" → apiserver 问题
#   "timed out waiting for the condition"        → 卡在某处
```

### 原因二：leader election 出问题

```bash
# 多副本 controller-manager，只有一个在干活（leader）
kubectl -n kube-system get lease kube-controller-manager -o yaml
# spec:
#   holderIdentity: master-1_xxxxx
#   leaseDurationSeconds: 15
#   renewTime: "2024-11-20T06:12:33.421831Z"
```

```text
如果 renewTime 停止更新超过 15 秒 → 其他副本会尝试抢 leader
抢到之后接管的空档期（约 5-15 秒），集群"没人管"：
  → 这期间的 Pod 故障不会被修复
  → 但集群看起来一切正常

这就是"自愈有 15 秒的盲区"。
```

```promql
# 告警：leader 切换次数
increase(leader_election_master_status{name="kube-controller-manager"}[10m])

# 或者更直接：controller 的协调延迟
histogram_quantile(0.99,
  rate(workqueue_queue_duration_seconds_bucket{name="deployment"}[5m]))
```

### 原因三：workqueue 堆积

```bash
kubectl -n kube-system exec kube-controller-manager-<node> -- \
  curl -s localhost:10257/metrics | grep workqueue_depth
# workqueue_depth{name="deployment"} 3
# workqueue_depth{name="replicaset"} 210     ← 堆了 210 个待处理
# workqueue_depth{name="endpoint"}  890     ←
```

```promql
# 队列深度
workqueue_depth > 100

# 消费者跟不上（处理速度 < 入队速度）
rate(workqueue_adds_total[5m]) > rate(workqueue_depth[5m]) * 10
```

```text
原因：
① 集群对象太多，controller 处理不过来（需要调 --concurrent-xxx-syncs）
② 某个 reconcile 特别慢（比如 webhook 调用超时）
③ apiserver 慢，controller 的每次读写都要等

调整并发（默认值）：
  --concurrent-deployment-syncs=5
  --concurrent-replicaset-syncs=5
  --concurrent-endpoint-syncs=5
  --concurrent-service-syncs=1
  --concurrent-gc-syncs=20
  --concurrent-namespace-syncs=2
  --kube-api-qps=20           ← 默认只有 20！大集群必须调
  --kube-api-burst=30
```

::: warn 小心踩坑
- **`--kube-api-qps=20` 是 controller-manager 的默认值**，这是 K8s 最坑的默认值之一。5000 Pod 的集群扩容时会因为 QPS 只有 20 而极慢。生产环境应该设成 100-300。
- **`--concurrent-endpoint-syncs` 提高能让 Endpoints 更新更快，但会打爆 apiserver**。要同时提 `--kube-api-qps`。
:::

### 原因四：informer 缓存过期（resync 问题）

```bash
# 看 informer 的最后同步时间
kubectl get --raw /metrics | grep reflector_last_resource_version
```

```text
watch 断连后，reflector 会重新 list（全量拉一次）
在重新 list 的这段时间（大集群可能几十秒），controller 用的是旧缓存

症状：
  "我明明改了 Deployment，但 Pod 没变"
  "过了 30 秒才变"

这是 watch 断了在重连，不是 bug。
可以通过 apiserver 指标确认：
  apiserver_longrunning_requests 突然下降又上升
```

### 原因五：finalizer 阻塞

```bash
kubectl get ns -o json | jq -r '.items[] | select(.status.phase=="Terminating") | .metadata.name'
kubectl get deploy -A -o json | jq -r '.items[] | select(.metadata.deletionTimestamp) | .metadata.name'
```

```text
controller 挂了 → finalizer 没人清 → 对象永远 Terminating

最常见：删 namespace 时
  → namespace-controller 要删里面的所有资源
  → 某个 CR 的 finalizer 没人处理
  → namespace 卡在 Terminating 几天

排查：
kubectl get ns myns -o json | jq '.status.conditions'
```

### 原因六：垃圾回收（GC）延迟

```bash
kubectl get --raw /metrics | grep garbage_collector
# garbage_collector_attempt_to_delete_duration_seconds
```

```text
GC 的默认间隔是 --gc-frequency（如果配置）或事件驱动
孤儿对象（OwnerReference 指向不存在的对象的资源）可能要很久才被清理

症状：
  etcd 里有一堆孤儿 ReplicaSet / Pod
  etcd 空间慢慢涨
```

```bash
# 找孤儿对象（示例：找没有 owner 的 Pod）
kubectl get pods -A -o json | jq -r '
  .items[] | select(.metadata.ownerReferences == null) |
  "\(.metadata.namespace)/\(.metadata.name)"' | head -20
```

## 8.4 kubelet：节点级 controller

kubelet 本身也是一个大 controller，它的循环是：

```text
  for {
    ① 从 apiserver watch 本节点上的 Pod
    ② 对比 desired（Pod.Spec）与 actual（容器运行时）
    ③ 
       - 有 Pod 没容器 → 创建 sandbox → 拉镜像 → 起容器
       - 有容器没 Pod → 停止容器
       - 容器状态不一致 → 重启容器
    ④ 上报状态（Pod.status、Node.status、心跳 Lease）
  }
```

**kubelet 的四种"卡住"**：

```text
① 卡在 PLEG（Pod Lifecycle Event Generator）
   kubelet 每 1 秒问一次容器运行时"现在有哪些容器"
   运行时（containerd/dockerd）响应慢 → PLEG 超时
   → 日志："PLEG is not healthy"
   → 节点变 NotReady

② 卡在拉镜像
   → ImagePullBackOff
   → 节点磁盘满 / 镜像仓库慢 / 认证失败

③ 卡在挂盘
   → 卷挂载（CSI）超时
   → Pod 一直 ContainerCreating
   → 日志："MountVolume.SetUp failed for volume ... timed out"

④ 卡在写 apiserver
   → kubelet 上报状态失败
   → 节点 NotReady
   → 但容器在本地跑得好好的（业务不受影响，只是"看起来"不健康）
```

```bash
# 判断是哪种：看 kubelet 日志的四个关键词
journalctl -u kubelet --since '10 min ago' | grep -iE \
  'pleg|image pull|mountvolume|failed to update node status' | tail -20
```

::: warn 小心踩坑
- **节点 NotReady 但业务正常**——多半是 kubelet 上报失败（apiserver 慢或证书问题），不是容器问题。不要急着重启 kubelet，先看 apiserver。
- **`node-status-update-frequency` 默认 10 秒**，`node-monitor-grace-period` 默认 40 秒。节点真正被标记 NotReady 需要 40 秒，加上 controller 处理，实际 45-50 秒。这个延迟是设计的，不要试图调到很小（会打爆 apiserver）。
- **PLEG 的 `--housekeeping-interval` 默认 10 秒**，容器多的节点（>200）应该调到 30 秒。
:::

## 8.5 三个必看的 controller 指标

```promql
# ① 队列深度（最直接的健康指标）
sum by (name) (workqueue_depth) > 50

# ② 协调延迟（P99，从入队到处理完的时间）
histogram_quantile(0.99,
  sum by (name, le) (rate(workqueue_work_duration_seconds_bucket[5m])))

# ③ 重试次数（失败率）
sum by (name) (rate(workqueue_retries_total[5m])) > 0
```

```text
判读方法：

workqueue_depth 持续上涨
  → 处理速度跟不上产生速度
  → 动作：提高并发 / 提高 kube-api-qps / 找慢 reconcile

workqueue_work_duration P99 > 1s
  → 单个 reconcile 太慢
  → 通常是调用了 webhook 或有外部 API 调用（不该在 reconcile 里做）

workqueue_retries 持续 > 0
  → reconcile 在失败重试
  → 查 controller 日志里的错误
```

## 8.6 一个真实的"自愈失效"案例

```text
现象：
  某个 Deployment 有 5 个副本，其中 2 个 Pod 被删除后没有重建
  集群其他一切正常，没有告警

排查：
① kubectl get deploy → READY 3/5，AVAILABLE 3
② kubectl describe deploy → 没有异常 Event
③ kubectl get rs → DESIRED 3，但 spec.replicas=5
④ 看 controller-manager 日志：
     "Failed to update ReplicaSet status: Operation cannot be fulfilled
      on replicasets.apps/xxx: the object has been modified"
⑤ 看 workqueue_depth{name="replicaset"} = 187，一直在涨
⑥ 看 controller-manager 的 kube-api-qps 配置 → 20（默认）
⑦ 集群有 3000 个 ReplicaSet，每次同步都要 list 一遍

根因：
  一个 Operator 创建了 2800 个 ReplicaSet（每个都是单副本的临时任务）
  → replicaset-controller 的 5 个 worker 全被这些 RS 占满
  → 正常业务的 RS 排在队列后面
  → 队列越来越长，看起来"没人管"

修复：
  ① 立即：--concurrent-replicaset-syncs 5 → 20，--kube-api-qps 20 → 100
  ② 根治：那个 Operator 改成用 Job 而不是 ReplicaSet
  ③ 监控：加 workqueue_depth 告警

教训：
  自愈失效不会有任何报错。
  必须监控 workqueue_depth —— 这是"自愈能力是否还在"的唯一可见指标。
```

::: tip 一句话记住
controller 的故障是**静默的**。它不会报错，只会"不做"。
判断自愈能力是否健康，只看一个指标：**`workqueue_depth`**。它一直不涨、或者涨了能回落，就是健康的。
:::

::: note 补充说明
1.20 之后 controller-manager 默认用 `leader-elect`，在托管 K8s 里你只能看到 `--leader-elect=true` 而看不到具体副本。如果云上出现"自愈变慢"，先查云厂商的 controller-manager 是否在频繁切主（部分厂商的控制面指标里有 `leader_election_master_status`）。
:::

::: do 动手试试
```bash
# 1. 模拟自愈：删掉一个 Pod，计时看多久被重建
kubectl get pods -l app=nginx
POD=$(kubectl get pods -l app=nginx -o jsonpath='{.items[0].metadata.name}')
kubectl delete pod $POD
time (while [ "$(kubectl get pods -l app=nginx --no-headers | wc -l)" -lt 3 ]; do sleep 0.5; done)
# 正常应该在 5-15 秒内

# 2. 看 controller 的队列深度（需要在 master 上直连 metrics 端口）
kubectl -n kube-system get pod -l component=kube-controller-manager -o wide
# 然后在 master 上：
# curl -k --cert /etc/kubernetes/pki/... https://127.0.0.1:10257/metrics | \
#   grep workqueue_depth

# 3. 通过 proxy 查（如果开了 --bind-address=0.0.0.0）
kubectl get --raw '/api/v1/namespaces/kube-system/services/kube-controller-manager:https/proxy/metrics' 2>/dev/null | \
  grep -E 'workqueue_depth|workqueue_retries' | head -20

# 4. 检查 headless service 的 endpoints 更新是否及时（endpoint 感知的延迟）
kubectl get endpointslice -l kubernetes.io/service-name=my-svc -o wide
```
:::
