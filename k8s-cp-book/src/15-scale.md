<!-- part: 五、规模与稳定性 -->

# 第 15 章　大规模集群：从 200 到 5000 节点

> K8s 的官方支持上限是 5000 节点 / 15 万 Pod。但从 200 节点到 5000 节点，不是"多配点资源"就能过，而是有 **6 个必须跨过的台阶**。每个台阶上都有对应的参数要调、组件要拆、架构要改。

## 15.1 六个台阶

```text
节点数     主要瓶颈                    必须做的事
──────────────────────────────────────────────────────────────
 < 100     没有瓶颈                    默认配置即可
 100-500   etcd 写入 + apiserver 内存   etcd quota、events 分离
 500-1000  apiserver 的 LIST/watch      apiserver 水平扩展、chunk-size
 1000-2000 etcd 的 db 大小 + 磁盘       独立 etcd 集群、5 节点、SSD
 2000-3000 controller 的 workqueue      拆分 controller-manager、调并发
 3000-5000 所有组件的极限               分片（多集群）、API Priority
```

**每个台阶的量化指标**：

| 规模 | etcd db | apiserver 内存 | etcd QPS | 事件量 |
|---|---|---|---|---|
| 100 节点 | 100 MB | 1 GB | 50/s | 5/s |
| 500 节点 | 500 MB | 4 GB | 200/s | 30/s |
| 1000 节点 | 1.5 GB | 8 GB | 400/s | 80/s |
| 2000 节点 | 4 GB | 16 GB | 800/s | 200/s |
| 5000 节点 | 8 GB | 32 GB | 2000/s | 500/s |

## 15.2 台阶一：etcd 的必调参数

```bash
# 默认值（kubeadm 生成）基本都不够
```

| 参数 | 默认 | 500 节点 | 2000 节点 | 说明 |
|---|---|---|---|---|
| `--quota-backend-bytes` | 2 GB | 8 GB | 8 GB | **最关键的默认值** |
| `--auto-compaction-mode` | periodic | periodic | periodic | — |
| `--auto-compaction-retention` | 5m | 1h | 1h | 5 分钟太短，会导致频繁 compact |
| `--snapshot-count` | 100000 | 100000 | 100000 | 一般不用改 |
| `--max-request-bytes` | 1.5 MB | 1.5 MB | 10 MB | 大 CRD 要调 |
| `--heartbeat-interval` | 100ms | 100ms | 100ms | 一般不改 |
| `--election-timeout` | 1000ms | 1000ms | 1000ms | 跨 AZ 可能要调到 5000ms |
| `--max-txn-ops` | 128 | 128 | 128 | 批量操作要调 |

```yaml
# etcd 静态 Pod 的完整参数（2000 节点规模）
spec:
  containers:
  - command:
    - etcd
    - --advertise-client-urls=https://10.0.0.1:2379
    - --listen-client-urls=https://127.0.0.1:2379,https://10.0.0.1:2379
    - --listen-peer-urls=https://10.0.0.1:2380
    - --initial-advertise-peer-urls=https://10.0.0.1:2380
    - --initial-cluster=master-1=https://10.0.0.1:2380,master-2=...
    # ── 关键调优 ──
    - --quota-backend-bytes=8589934592        # 8 GiB
    - --auto-compaction-mode=periodic
    - --auto-compaction-retention=1h          # 默认 5m，调大减少 compact 频率
    - --max-request-bytes=10485760            # 10 MB
    - --max-txn-ops=1024                      # 批量删除等操作
    # ── 跨 AZ 部署时 ──
    - --heartbeat-interval=200
    - --election-timeout=5000
    # ── 日志 ──
    - --log-level=warn                        # 大集群 debug 日志会是灾难
    # ── 指标 ──
    - --listen-metrics-urls=http://127.0.0.1:2381
```

::: warn 小心踩坑
- **`quota-backend-bytes` 默认只有 2 GB，这是 K8s 最危险的默认值**。到 2 GB 时 etcd 会报 `database space exceeded`，**所有写请求失败**（读还能用）。集群变成只读。
- **`auto-compaction-retention=5m` 在大集群上会导致 compaction 跑不停**，每次都扫一遍，CPU 高。调到 1h。
- **`--log-level=info` 在 2000 节点集群上每天产生几十 GB 日志**，写磁盘拖慢 fsync。
:::

## 15.3 台阶二：Events 分离

```text
events 是 etcd 的"最大单一写入源"。2000 节点集群的 event 量：

  正常情况：200/s（每 10 秒每个 Pod 平均产生 0.001 个 event）
  异常情况：2000/s（一个 node NotReady，上面 100 个 Pod 全部报 event）

而 events 的价值很低（1 小时后自动过期），不值得占用 etcd 的性能。
```

```yaml
# 做法：把 events 拆到独立的 etcd 集群
apiVersion: kubeadm.k8s.io/v1beta3
kind: ClusterConfiguration
apiServer:
  extraArgs:
    # 普通资源用主 etcd
    etcd-servers: "https://etcd-1:2379,https://etcd-2:2379,https://etcd-3:2379"
    # events 用独立的 etcd
    etcd-servers-overrides: "/events#https://events-etcd-1:2379,https://events-etcd-2:2379,https://events-etcd-3:2379"
```

```text
独立的 events etcd 可以用小得多的规格：
  3 节点 4C/8G/200GB SSD
  数据可以更快过期（--event-ttl=1h）

效果（2000 节点集群实测）：
  主 etcd 的写入 QPS：800 → 480（降 40%）
  主 etcd 的 db 大小：4 GB → 1.8 GB
  主 etcd 的 fsync P99：15ms → 11ms
```

**如果不想维护两套 etcd**：

```bash
# 至少把 event-ttl 调小
--event-ttl=30m          # 默认 1h
```

## 15.4 台阶三：apiserver 的扩展

```text
apiserver 是无状态的，理论上可以无限扩。
真正的瓶颈在 etcd（所有副本共享）。

所以 apiserver 的副本数：
  瓶颈 = etcd 的读性能
  通常 3-5 个副本就够了（超过就是打 etcd）
```

**大集群的 apiserver 参数**：

```yaml
apiServer:
  extraArgs:
    # ── 限流 ──
    max-requests-inflight: "800"
    max-mutating-requests-inflight: "400"
    # ── 客户端限流（对每个 client） ──
    # 1.20+ 用 APF 替代，但服务端限流仍需要
    # ── LIST ──
    min-request-timeout: "1800"
    # ── 缓存 ──
    watch-cache-sizes: "pods#2000,replicasets#1000,endpoints#1000"
    # ── 优先级 ──
    enable-priority-and-fairness: "true"
    # ── etcd ──
    etcd-servers: "https://etcd-1:2379,..."
    etcd-compaction-interval: "5m"
    # ── 审计 ──
    audit-log-maxsize: "100"
    audit-log-maxbackup: "10"
    # ── CPU 亲和（大集群的关键优化）──
    # 用 cpuset + 独占核心（见 15.7）
```

**`--watch-cache-sizes` 是大集群的关键**：

```text
默认 watch cache 很小，大集群的 LIST 会直接打 etcd。

一个 5000 节点集群的 pods watch cache 需求：
  15 万 Pod × 2 KB（序列化后） = 300 MB
  → 必须给 apiserver 8 GB+ 内存
  → 并且用 --watch-cache-sizes=pods#150000

如果不调：
  LIST 请求会穿透到 etcd
  → etcd 被 LIST 打爆
  → 整个集群慢
```

## 15.5 台阶四：controller-manager 的拆分

```text
controller-manager 里跑着 30+ 个 controller，它们共享：
  → 一个 apiserver 客户端（QPS 限制）
  → 一组 worker（每个 controller 有自己的并发数）
  → 一个进程（CPU 争抢）

大集群的做法：按 controller 拆成多个 controller-manager
```

```yaml
# 用 kube-controller-manager 的 --controllers 参数只跑一部分
# 部署 3 个独立的 Deployment（或者静态 Pod）

# ── CM-1：核心工作负载 ──
- --controllers=deployment,replicaset,statefulset,daemonset,job,cronjob,namespace
- --concurrent-deployment-syncs=30
- --concurrent-replicaset-syncs=30
- --concurrent-statefulset-syncs=20
- --kube-api-qps=300
- --kube-api-burst=500

# ── CM-2：节点与 Pod ──
- --controllers=nodelifecycle,nodeipam,taint,daemonset,podgc
- --concurrent-gc-syncs=50
- --kube-api-qps=200

# ── CM-3：服务与端点 ──
- --controllers=endpoint,endpointslice,service
- --concurrent-endpoint-syncs=30
- --concurrent-service-syncs=10
- --kube-api-qps=300

# ── CM-4：存储与回收 ──
- --controllers=persistentvolume-binder,persistentvolume-expander,attachdetach,
                pvc-protection,hpa
- --concurrent-pv-syncs=30
```

```text
注意：每个 controller-manager 都要 --leader-elect=true
      但要给不同的 --leader-elect-resource-name，否则会互相抢 leader
```

```bash
--leader-elect-resource-name=kube-controller-manager-core
--leader-elect-resource-name=kube-controller-manager-node
...
```

::: warn 小心踩坑
- **拆分时漏掉某个 controller，那个功能就完全不工作**。比如漏了 `podgc`，垃圾 Pod 永远不回收。
- **`--controllers=*` 表示全部启用，`--controllers=-xxx` 表示排除**。用排除法更安全（新版本加了新 controller 会自动包含）。
- **每个 CM 都要有 `--kube-api-qps`**，默认 20 在大集群上根本不够。
:::

## 15.6 台阶五：kubelet 与节点侧

```yaml
# 大节点的 kubelet 配置（单节点 110+ Pod）
apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
maxPods: 250                       # 默认 110
podPidsLimit: 8192
serializeImagePulls: false         # 并行拉镜像，重要
registryPullQPS: 10
registryBurst: 20
# ── PLEG ──
# --housekeeping-interval=30s（启动参数）
# ── 状态上报 ──
nodeStatusUpdateFrequency: 30s     # 默认 10s，大集群调大
nodeStatusReportFrequency: 5m
# ── 驱逐 ──
evictionHard:
  memory.available: "500Mi"
  nodefs.available: "10%"
  imagefs.available: "15%"
```

```text
为什么 nodeStatusUpdateFrequency 要调大：
  2000 个节点 × 每 10 秒上报 = 200 次/秒写 etcd（Node 对象）
  调到 30 秒 = 66 次/秒
  这是 etcd 写入优化中最简单的一招
```

**节点密度 vs 故障半径**：

```text
单节点 250 Pod 的取舍：
  ✓ 节点数量少 → 控制面压力小
  ✗ 单节点故障影响 250 个 Pod
  ✗ 节点资源竞争更激烈
  ✗ 滚动的颗粒度更粗

经验值：
  Web 服务（无状态）：100-150 个/节点
  有状态服务（数据库）：1-5 个/节点
  DaemonSet 多的集群：注意端口和资源冲突
```

## 15.7 台阶六：API Priority and Fairness（APF）

```text
APF 是 1.20+ 的限流机制，解决"一个客户端打满 apiserver"的问题。

核心概念：
  FlowSchema    定义"哪些请求"（按 user / namespace / verb 匹配）
  PriorityLevelConfiguration  定义"多少并发额度"

默认的优先级（PriorityLevel）：
  system          最高，系统组件
  node-high       kubelet 的
  workload-high   Deployment/RS 的 controller
  workload-low    普通 Pod 的 controller
  leader-election 选主
  global-default  兜底
  exempt          不限流（kubelet 的，不要乱用）
```

```yaml
# 示例：给 CI/CD 的请求单独一个优先级
apiVersion: flowcontrol.apiserver.k8s.io/v1beta3
kind: PriorityLevelConfiguration
metadata:
  name: ci-cd
spec:
  type: Limited
  limited:
    nominalConcurrencyShares: 30    # 占总并发的 30%
    limitResponse:
      type: Queue
      queuing:
        queues: 64
        handSize: 6
        queueLengthLimit: 100
---
apiVersion: flowcontrol.apiserver.k8s.io/v1beta3
kind: FlowSchema
metadata:
  name: ci-cd-flow
spec:
  priorityLevelConfiguration:
    name: ci-cd
  matchingPrecedence: 800           # 数字越小优先级越高
  rules:
  - subjects:
    - kind: ServiceAccount
      serviceAccount:
        name: ci-deployer
        namespace: ci
    resourceRules:
    - verbs: ["*"]
      apiGroups: ["*"]
      resources: ["*"]
      clusterScope: true
      namespaces: ["*"]
```

```bash
# 看当前 APF 的实际效果
kubectl get --raw /metrics | grep apiserver_flowcontrol_current_inqueue_requests
kubectl get --raw /metrics | grep apiserver_flowcontrol_rejected_requests_total
kubectl get --raw /metrics | grep apiserver_flowcontrol_dispatched_requests_total

# 看有哪些 FlowSchema 被满足（match 到请求）
kubectl get flowschema
kubectl get prioritylevelconfiguration
```

```text
最常见的 APF 问题：
  某个客户端返回 429 "too many requests"
  → 它的 FlowSchema 额度不够
  → 看它匹配的是哪个 priority level
  → 调大 nominalConcurrencyShares
```

## 15.8 超大规模：分片与多集群

```text
到 3000 节点以上，单个集群的运维复杂度会指数上升。
这时候的正确做法不是"继续优化单集群"，而是分片。

分片方式：

① 按团队/业务分（最常用）
   → 每个大部门一个集群
   → 简单，但资源利用率低

② 按环境分
   → dev / staging / prod 各一个
   → 这个应该本来就有

③ 按区域分
   → 每个可用区/地区一个
   → 故障隔离最好

④ 虚拟集群（vCluster / Karmada / Cluster API）
   → 一个物理集群上跑多个"逻辑集群"
   → 资源利用率高，但复杂度也高

⑤ 联邦（Karmada / 自研）
   → 多个集群统一调度
   → 适合超大规模 + 高可用要求
```

```text
判断标准：
  如果你开始"为了维持单集群而投入超过 2 个人力"，
  就应该考虑分片了。
  分片后虽然管理多个集群，但每个集群的运维成本线性可控。
```

## 15.9 一个 2000 节点集群的完整参数清单

```text
═══ etcd（3 或 5 节点，独立部署，NVMe SSD）═══
--quota-backend-bytes=8589934592
--auto-compaction-mode=periodic
--auto-compaction-retention=1h
--max-request-bytes=10485760
--max-txn-ops=1024
--heartbeat-interval=200          # 跨 AZ 时
--election-timeout=5000           # 跨 AZ 时
--log-level=warn

═══ apiserver（5 副本）═══
--max-requests-inflight=800
--max-mutating-requests-inflight=400
--watch-cache-sizes=pods#50000,replicasets#20000,endpoints#20000,endpointslices#20000
--min-request-timeout=1800
--default-watch-cache-size=2000
--enable-priority-and-fairness=true
--audit-log-maxsize=100
--audit-log-maxbackup=10
--event-ttl=30m
--etcd-servers-overrides=/events#https://events-etcd...
--chunk-size=500                  # 默认 500，大集群服务端返回时用

═══ controller-manager（拆 3-4 个）═══
--kube-api-qps=300
--kube-api-burst=500
--concurrent-deployment-syncs=30
--concurrent-replicaset-syncs=30
--concurrent-endpoint-syncs=30
--concurrent-gc-syncs=50
--terminated-pod-gc-threshold=5000

═══ scheduler（3 副本，或用 scheduler-plugins）═══
--kube-api-qps=200
--kube-api-burst=300

═══ kubelet（所有节点）═══
maxPods: 150-250
nodeStatusUpdateFrequency: 30s
serializeImagePulls: false
evictionHard: memory.available=500Mi

═══ 节点 OS ═══
vm.swappiness=0
net.core.somaxconn=32768
net.ipv4.tcp_max_syn_backlog=8096
fs.file-max=2097152
fs.inotify.max_user_watches=1048576
```

## 15.10 规模的正确心态

```text
不要一开始就按 5000 节点调。原因：

① 大部分参数在小集群上调了会有副作用
   （比如 events 分离在小集群上是多余的复杂度）

② 每个集群的瓶颈不一样
   （有的瓶颈在 etcd，有的在 apiserver 的 webhook）

③ 调参的收益边界很陡
   从 200 到 500 节点：调 3 个参数
   从 2000 到 3000 节点：调 20 个参数 + 改架构

正确路径：
  先监控（第 16 章）→ 找到真实瓶颈 → 只调那个瓶颈对应的参数
```

::: tip 一句话记住
大规模集群的六个台阶，每一阶都有一个**确定的瓶颈**：etcd 的 quota、events、apiserver 的 watch cache、controller 的 workqueue、kubelet 的上报频率、APF 的额度。
**先监控找到你正在撞哪一阶，再调对应的那个参数**——不要一次性调 60 个参数。
:::

::: note 补充说明
K8s 官方的规模化测试（kubemark / clusterloader2）配置可以参考 `kubernetes/perf-tests` 仓库。SIG Scalability 每年发布一次官方支持的上限（1.28 是 5000 节点 / 15 万 Pod / 30 万容器 / 每节点 110 Pod），超出这个范围不保证行为。
:::

::: do 动手试试
```bash
# 1. 评估你现在的规模
echo "节点: $(kubectl get nodes --no-headers | wc -l)"
echo "Pod:  $(kubectl get pods -A --no-headers | wc -l)"
echo "CRD:  $(kubectl get crd --no-headers | wc -l)"

# 2. 看 etcd 的实际 db 大小与 quota（关键！）
kubectl -n kube-system exec etcd-master-1 -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status -w table

# 3. etcd 的实际写入 QPS
kubectl -n kube-system exec etcd-master-1 -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status

# 4. apiserver 的请求量（QPS 和 LIST 比例）
kubectl get --raw /metrics | grep -E '^apiserver_request_total' | head -5
kubectl get --raw /metrics | grep 'apiserver_request_total{verb="LIST"}' | head -3

# 5. 当前是否有 429
kubectl get --raw /metrics | grep apiserver_flowcontrol_rejected_requests_total

# 6. controller 的 kube-api-qps 配置
kubectl -n kube-system get pod -l component=kube-controller-manager -o yaml | \
  grep -E 'kube-api-qps|kube-api-burst|concurrent'
```
:::
