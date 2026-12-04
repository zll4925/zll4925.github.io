# 第 23 章　规模化与成本：集群长大了会怎样

10 个节点的集群和 500 个节点的集群，是两种不同的系统。很多"小集群里跑得好好的"配置，在大集群会突然失效——而且原因往往很反直觉。

这一章讲两件事：**规模化会遇到什么瓶颈，以及怎么把账单降下来。**

## 23.1 官方压测数据与真实上限

K8s 官方的规模化目标（SLO）：

| 指标 | 目标 |
|---|---|
| 节点数 | 5,000 |
| Pod 总数 | 150,000 |
| 每节点 Pod | 110（默认，可调） |
| Service 数 | 10,000 |
| Namespace 数 | 10,000 |
| 每秒 API 请求 | 读 5000 / 写 1000 |

**这是"理想条件下的上限"，实际生产建议控制在 1/3 以内**（比如 1000～2000 节点），留出故障时的调度余量。

## 23.2 五个会先坏的组件

### ① etcd：第一个瓶颈

etcd 的写入延迟决定了**整个集群的变更速度**。它的瓶颈在磁盘 fsync（每次写要落盘）。

| 规模 | etcd 压力来源 |
|---|---|
| 小集群 | 基本无感 |
| 1000 节点 | Pod 状态更新（每个 kubelet 每 10s 汇报一次） |
| 3000 节点 | Events 洪水、Lease 心跳 |
| 5000+ | 需要调优参数、独立磁盘、甚至分片 |

**优化手段**：

```yaml
# etcd 启动参数
--quota-backend-bytes=8589934592      # 8G，默认 2G 太小
--auto-compaction-mode=periodic
--auto-compaction-retention=1h         # 每小时压缩历史版本
--max-request-bytes=33554432
```

```bash
# 定期 defrag（必须逐节点做，会阻塞）
etcdctl defrag --cluster
```

**关键指标**：

```promql
# fsync P99，超过 100ms 就要关注
histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))
# DB 大小，超过 quota 的 80% 会告警
etcd_mvcc_db_total_size_in_bytes
```

### ② apiserver：第二个瓶颈

apiserver 是**无状态**的，可以水平扩容。但有两个限制：

- **每个 apiserver 都要和 etcd 保持 watch**，apiserver 越多，etcd 压力越大；
- **LIST 请求会放大**（一次 LIST 可能返回几万对象）。

**最大的杀手是"LIST 风暴"**——某个控制器写错了，每秒 LIST 一次所有 Pod：

```bash
# 找到 LIST 最多的客户端
kubectl get --raw='/metrics' | grep 'apiserver_request_total.*list' | sort -k2 -rn | head -10
```

**优化手段**：

- 用 `--watch-cache-sizes` 缓存高频资源；
- 强制客户端用 `resourceVersion=0` 的 LIST（走缓存，不穿透到 etcd）；
- 用 **API Priority and Fairness（APF）** 限流，防止一个客户端打爆 apiserver：

```yaml
apiVersion: flowcontrol.apiserver.k8s.io/v1
kind: FlowSchema
metadata:
  name: restrict-operator
spec:
  priorityLevelConfiguration:
    name: workload-low
  rules:
  - subjects:
    - kind: ServiceAccount
      serviceAccount:
        name: broken-operator
        namespace: ops
    resourceRules:
    - verbs: ["*"]
      apiGroups: ["*"]
      resources: ["*"]
```

### ③ kube-proxy / iptables：规则爆炸

每个 Service 在 iptables 里对应一组规则。**1000 个 Service 就是几万条规则**，每个包都要线性遍历。

**判断**：

```bash
iptables -t nat -L | wc -l
# 超过 20000 行就该切 IPVS 了
```

**解法**：切 IPVS（第 10 章），或者用 Cilium 的 eBPF 完全替代 kube-proxy。

### ④ CoreDNS：查询风暴

每个 Pod 的 DNS 查询都打到 CoreDNS。5000 Pod × 每秒 10 次查询 = 5 万 QPS。

**解法**：

1. **NodeLocal DNSCache**（第 11 章）——能减少 80% 的跨节点查询；
2. **扩容 CoreDNS**，并用反亲和打散；
3. **调 `ndots:2`**，减少无效查询。

```bash
# CoreDNS 的关键指标
coredns_dns_request_duration_seconds{quantile="0.99"}
coredns_dns_responses_total{rcode="SERVFAIL"}
```

### ⑤ 调度器：大量 Pending 时

调度器是**单实例**（默认），大集群里会发生：

- 一次扩容 1000 个 Pod，调度排队几分钟；
- 带 `podAffinity` 的 Pod 调度极慢（第 6 章讲过）；
- 资源碎片导致"明明有空间但调度不上"。

**解法**：

- 用 `topologySpreadConstraints` 替代 `podAffinity`；
- 开 **scheduler 的性能调优参数**：

```yaml
--percentage-of-nodes-to-score=30      # 只给 30% 节点打分（默认 50%）
--kube-api-qps=200
--kube-api-burst=300
```

- 超大集群用**多调度器分片**（按 Namespace 或标签分）。

## 23.3 节点池设计

大集群不该用"一种节点"。按工作负载分池：

| 池 | 机型 | 污点 | 放什么 |
|---|---|---|---|
| **system** | 小规格 | `CriticalAddonsOnly` | CoreDNS、CNI、监控 |
| **general** | 通用 | 无 | 普通业务 |
| **memory** | 大内存 | 无 | 缓存、JVM |
| **compute** | 高 CPU | 无 | 计算密集 |
| **gpu** | GPU | `nvidia.com/gpu` | AI 训练/推理 |
| **spot** | 竞价实例 | `spot=true:NoSchedule` | 可中断任务 |

```yaml
# spot 节点的典型配置
spec:
  tolerations:
  - {key: spot, operator: Equal, value: "true", effect: NoSchedule}
  nodeSelector: {node-pool: spot}
  terminationGracePeriodSeconds: 30     # 竞价实例只有 2 分钟通知，要快退
```

**关键点：system 池要独立**。如果把 CoreDNS 和业务混在一起，业务把节点打满时 DNS 就挂了，然后整个集群雪崩。

## 23.4 成本的四个来源

一张图看清钱花在哪：

```
总成本
├── 计算（60~70%）   ← 主要优化对象
├── 存储（15~25%）
├── 网络（5~15%）    ← 跨区流量是隐形杀手
└── 控制面（5%）     ← 托管集群的管理费
```

### 优化一：把 requests 调准（收益最大）

第 7 章讲过：**大部分集群的 requests 占用是实际用量的 5～10 倍**。

```promql
# 集群浪费率
sum(kube_pod_container_resource_requests{resource="cpu"})
/
sum(rate(container_cpu_usage_seconds_total{container!=""}[7d]))
```

如果这个值 > 5，说明有一半以上的机器在白跑。

**操作步骤**：

1. 用 VPA 的 `Off` 模式跑两周，收集建议值；
2. 按 Namespace 汇总，找出"requests 虚高"的服务；
3. 逐个调低，观察一周（看有没有 OOM、有没有 Pending）；
4. 重复。

**这一步通常能省 30～40% 的计算成本**，而且不降低稳定性（因为只是把"预留"改成"实际需要"）。

### 优化二：提高装箱率（bin packing）

同样的资源，装得更满就省钱。三个手段：

**① 用 `LeastAllocated` 之外的打分策略**
默认的 `LeastAllocated` 会把 Pod 打散（每个节点都用一点），装箱率低。改成 `MostAllocated` 会尽量填满节点：

```yaml
# 调度器配置
profiles:
- schedulerName: binpack
  plugins:
    score:
      enabled:
      - name: NodeResourcesFit
        weight: 1
      pluginConfig:
      - name: NodeResourcesFit
        args:
          scoringStrategy:
            type: MostAllocated
            resources: [{name: cpu, weight: 1}, {name: memory, weight: 1}]
```

**② 用大一点的节点**
3 台 32 核 的装箱率通常低于 2 台 64 核（碎片少）。但节点太大故障影响面也大，一般 32～64 核是平衡点。

**③ 避免"钉子 Pod"**
一个 requests 特别大的 Pod，会把节点切成很多碎片。给它单独一个池。

### 优化三：用竞价实例（spot）

云上的 spot 实例通常便宜 60～90%。适合：

- 无状态、可重试的任务；
- 批处理、CI runner；
- 有 PDB 保护的多副本服务。

**不适合**：数据库、单实例服务、有本地状态的服务。

配合 **Karpenter**（AWS）或 **Cluster Autoscaler 的多实例类型**，可以自动选择最便宜的可用规格。

### 优化四：清理僵尸资源

这三类东西经常被忘：

```bash
# ① 未绑定的 PV（Released 状态，但云盘还在计费）
kubectl get pv | grep Released

# ② 未使用的 LoadBalancer Service（每个都在烧钱）
kubectl get svc -A | grep LoadBalancer

# ③ 长期 Completed 的 Job
kubectl get job -A --field-selector status.successful=1
```

**一个 LoadBalancer 类型的 Service，在云上每月可能是 20～100 美元**。测试环境经常留下一堆。

## 23.5 一份成本优化清单

按 ROI 排序：

| 措施 | 典型节省 | 风险 | 工作量 |
|---|---|---|---|
| 调准 requests（VPA 建议） | **30～40%** | 低 | 中 |
| 清理僵尸 LB/PV | 5～15% | 低 | 低 |
| 非生产环境定时关机 | 10～20%（整体） | 低 | 低 |
| 用 spot 跑无状态服务 | 20～30% | 中 | 中 |
| 提高装箱率 | 10～20% | 中 | 中 |
| 用 ARM 实例（Graviton/倚天） | 20% | 中（镜像要支持） | 中 |
| 用 Karpenter 动态选型 | 10～15% | 中 | 高 |
| 自建集群换托管 | -（反而贵） | — | — |

::: tip 一句话记住
**成本优化的第一原则不是"省钱"，而是"让 requests 反映真实需求"。所有其他手段都是在这之后才有意义。**
:::

## 23.6 规模化前的检查表

集群要涨到 500 节点之前，先确认这些：

**控制面**
- [ ] etcd 用独立 SSD，quota 调到 8G，开了自动压缩
- [ ] apiserver 至少 3 个，前面有 LB
- [ ] 开了 APF，防止单客户端打爆
- [ ] 关了不必要的 admission webhook

**网络**
- [ ] kube-proxy 切 IPVS（或 Cilium eBPF）
- [ ] CoreDNS 装了 NodeLocal DNSCache
- [ ] `ndots:2`（不是默认的 5）
- [ ] CNI 的 IP 池够用（/16 能撑 6 万 Pod）

**调度**
- [ ] 用 `topologySpreadConstraints`，不用 `podAffinity`
- [ ] 节点分了池，system 池独立
- [ ] 开了 Cluster Autoscaler / Karpenter

**可观测**
- [ ] Prometheus 用了分片或 Thanos/VictoriaMetrics（单机扛不住百万级 series）
- [ ] 日志采集用了采样（不然流量太大）
- [ ] Events 外置了（etcd 里的事件会挤压空间）

**运维**
- [ ] 升级按节点池滚动，有回滚方案
- [ ] 有容量预警（节点剩余 < 20% 告警）
- [ ] 有成本看板（按 Namespace 分摊）

::: do 动手试试
用脚本量化一下你的集群"浪费了多少"：

```bash
#!/usr/bin/env bash
# 需要 Prometheus 可访问（port-forward 或 ingress）
PROM=${PROM:-http://localhost:9090}

echo "=== 集群资源账面占用 vs 实际使用 ==="
Q='sum(kube_pod_container_resource_requests{resource="cpu"})'
A='sum(rate(container_cpu_usage_seconds_total{container!=""}[1h]))'
echo -n "CPU requests: "; curl -s "$PROM/api/v1/query" --data-urlencode "query=$Q" | jq -r '.data.result[0].value[1]'
echo -n "CPU 实际使用: "; curl -s "$PROM/api/v1/query" --data-urlencode "query=$A" | jq -r '.data.result[0].value[1]'

QM='sum(kube_pod_container_resource_requests{resource="memory"})'
AM='sum(container_memory_working_set_bytes{container!=""})'
echo -n "内存 requests: "; curl -s "$PROM/api/v1/query" --data-urlencode "query=$QM" | jq -r '.data.result[0].value[1]'
echo -n "内存实际使用: "; curl -s "$PROM/api/v1/query" --data-urlencode "query=$AM" | jq -r '.data.result[0].value[1]'

echo ""
echo "=== requests 最虚高的 10 个 Namespace ==="
curl -s "$PROM/api/v1/query" --data-urlencode \
  'query=topk(10, sum by (namespace) (kube_pod_container_resource_requests{resource="cpu"}) / sum by (namespace) (rate(container_cpu_usage_seconds_total{container!=""}[1h])))' \
  | jq -r '.data.result[] | "\(.metric.namespace): \(.value[1] | tonumber | floor)x"'
```

输出里"CPU requests 是实际使用的 N 倍"这个数字，就是你的优化空间。**N > 3 就值得动手了。**
:::

下一章是全书最实用的一章：上生产前的检查清单，以及 40 道高频面试题。
