<!-- part: 六、生产化 -->

# 第 19 章　部署拓扑：单机房、跨机房与容器化

> 中间件的部署拓扑决定了它能扛什么故障。同一个 Redis，放在一台机器上、放在同机房三台机器上、放在两地三中心，能扛的故障完全不同。

## 18.1 故障域的层级

```text
进程崩溃
  ↓
单机故障（硬件/OS）
  ↓
机柜故障（交换机/电源）
  ↓
机房故障（供电/网络/空调）
  ↓
城市故障（地震/洪水/大范围停电）
```

**部署拓扑的本质：把副本分散到更高层级的故障域。**

```text
3 副本全在一台机器 → 只能扛进程崩溃
3 副本在同一机柜 → 能扛单机故障
3 副本跨机柜 → 能扛机柜故障
3 副本跨机房 → 能扛机房故障
```

## 18.2 Redis 的三种拓扑

### 拓扑一：单机（只用于开发和缓存可丢的场景）

```text
┌─────────┐
│  Redis  │
└─────────┘
```

```text
能扛：进程重启（有 RDB/AOF）
不能扛：机器故障、磁盘故障
适用：本地开发、纯缓存且能接受全站失效
```

### 拓扑二：哨兵 + 一主两从

```text
        ┌────────┐  ┌────────┐  ┌────────┐
        │Sentinel│  │Sentinel│  │Sentinel│
        └───┬────┘  └───┬────┘  └───┬────┘
            └───────────┼───────────┘
                        │
        ┌───────────────┼───────────────┐
        │               │               │
   ┌────▼────┐     ┌────▼────┐     ┌────▼────┐
   │ Master  │────▶│ Slave 1 │     │ Slave 2 │
   └─────────┘     └─────────┘     └─────────┘
```

```text
能扛：主库故障（30 秒内自动切换）、从库故障（读服务降级）
不能扛：机房故障（如果全在同一机房）
适用：内存 < 64GB，QPS < 10 万
```

**关键部署要求**：

```text
① 三个哨兵部署在三台不同物理机上（不能和 Redis 同机）
② 主从也在三台不同物理机上
③ 至少跨两个机柜（如果有条件）
```

**常见错误**：

```text
错误：3 个哨兵都部署在 Redis 所在的 3 台机器上
后果：一台机器挂了 → 那个哨兵也没了 → 只剩 2 个哨兵
      如果再挂一台 → 只剩 1 个哨兵 → 无法选举（需要 2 票）
```

### 拓扑三：Cluster

```text
   ┌───────┐ ┌───────┐ ┌───────┐
   │ M1    │ │ M2    │ │ M3    │   ← 3 主，各负责 5461 个槽
   └───┬───┘ └───┬───┘ └───┬───┘
       │         │         │
   ┌───▼───┐ ┌───▼───┐ ┌───▼───┐
   │ S1    │ │ S2    │ │ S3    │   ← 3 从
   └───────┘ └───────┘ └───────┘
```

```text
能扛：任意 1 个主节点故障（从库自动提升，槽自动接管）
不能扛：同时挂 2 个主（剩下的主无法凑够多数派）
适用：内存 > 64GB，或 QPS > 10 万
```

**Cluster 的部署要求**：

```text
① 至少 3 主 3 从（6 个节点）
② 每对主从在不同物理机
③ cluster-node-timeout 要大于网络抖动（默认 15 秒）
④ 集群总线端口（6379+10000）必须开放
```

## 18.3 Kafka 的部署拓扑

### 最小可用：3 broker，3 副本

```text
broker 1 (rack-a)  broker 2 (rack-b)  broker 3 (rack-c)
   partition-0 leader    replica           replica
   partition-1 replica    leader            replica
   partition-2 replica    replica           leader
```

```properties
# 每个 broker 的 server.properties
broker.id=1
broker.rack=rack-a
```

```text
能扛：任意 1 个 broker 故障（每个分区仍有 2 个副本）
不能扛：2 个 broker 同时故障（部分分区 ISR 不足）
```

### 跨机房：3 机房部署

```text
机房 A (2 broker)    机房 B (2 broker)    机房 C (2 broker)
  b1, b2               b3, b4               b5, b6
```

```properties
# 设置 broker.rack 为机房标识
broker.rack=dc-a
```

```text
Kafka 的副本分配会尽量跨 rack
3 副本 + 3 机房 → 每个分区在 3 个机房各一份

能扛：任意 1 个机房故障（每个分区仍有 2 副本）
      但切换后，剩下 2 个机房之间的延迟会成为瓶颈
```

**跨机房的真实代价**：

```text
同机房 RTT：0.1–0.5ms
同城跨机房 RTT：1–3ms
异地跨机房 RTT：20–50ms

Kafka 的 acks=all 要等所有 ISR 副本写入
→ 跨机房时，每次写入的延迟 = 最慢那个机房的 RTT
→ 20–50ms 的写入延迟，QPS 会掉到几百
```

**所以跨机房部署有一个基本原则**：

```text
acks=all + 跨机房 = 写入延迟不可接受

解法一：min.insync.replicas=2，且 leader 和至少一个副本在同机房
        → 但 Kafka 不保证副本的机房分布（只能靠 broker.rack 让分配时尽量分散）
        
解法二：异地集群用 MirrorMaker 做异步复制
        → 本机房内 acks=all（低延迟）
        → 异地是异步的（能容忍分钟级延迟）
        → 这是主流做法
```

### MirrorMaker 2

```properties
# mm2.properties
clusters = primary, backup
primary.bootstrap.servers = dc-a-kafka1:9092,dc-a-kafka2:9092
backup.bootstrap.servers = dc-b-kafka1:9092,dc-b-kafka2:9092

primary->backup.enabled = true
backup->primary.enabled = false

# 复制所有 topic
primary->backup.topics = .*

# 复制的 topic 名加前缀（便于识别）
replication.policy.class = org.apache.kafka.connect.mirror.IdentityReplicationPolicy
# 或者保留前缀（默认）
# replication.policy.separator = .
```

```text
MirrorMaker 2 的工作原理：
① 用 Kafka Connect 从源集群消费
② 写入目标集群
③ 同时复制 offset（消费者可以从源集群的 offset 继续）
④ 定期同步 topic 配置和 ACL

重要限制：
✗ 不复制消息的原始 offset（目标集群的 offset 不同）
✗ 不保证顺序（除非单分区单线程）
✗ 生产者的 transactional.id 不复制（事务不跨集群）
```

## 18.4 容器化：三个必须解决的问题

### 问题一：内存限制

```yaml
resources:
  limits:
    memory: "16Gi"
  requests:
    memory: "16Gi"
```

```text
Redis 的问题：
  容器内存限制 16Gi，maxmemory 设 10GB
  BGSAVE 时 COW 峰值可能到 18GB
  → OOMKilled（容器被杀）

正确做法：
  limits.memory = maxmemory × 2.5
  例：maxmemory 10GB → limits 25GB
  或者：maxmemory = limits × 0.4
```

```text
Kafka 的问题：
  容器内存 32Gi，堆设了 24GB
  → 页缓存只剩 8GB
  → 读性能暴跌

正确做法：
  堆 6–8GB，剩下留给页缓存
  但容器限制包含页缓存吗？**包含**（cgroup 算的是 RSS + page cache）
  → 所以 limits 要够大（32GB 内存就给 28GB limits）
```

```text
ES 的问题：
  堆 16GB，容器限制 16GB
  → Lucene 页缓存没空间
  → OOMKilled

正确做法：
  堆 = limits / 2
  例：limits 32GB → 堆 16GB
```

### 问题二：JVM 感知容器限制

```bash
# Java 8u191 之前，JVM 看不到 cgroup 限制
# → 会用宿主机的内存作为堆大小依据 → 必然 OOM

# 检查
java -XX:+PrintFlagsFinal -version | grep MaxHeapSize

# 修复（Java 8u191+）
-XX:+UseContainerSupport          # 默认开启
-XX:MaxRAMPercentage=50.0         # 用容器内存的 50% 作为堆

# Java 8 更早版本
-XX:+UnlockExperimentalVMOptions -XX:+UseCGroupMemoryLimitForHeap
```

```dockerfile
# 推荐的 JVM 参数（Kafka / ES / 其他 Java 中间件）
ENV JAVA_OPTS="-XX:+UseContainerSupport \
  -XX:MaxRAMPercentage=50.0 \
  -XX:InitialRAMPercentage=50.0 \
  -XX:+UseG1GC \
  -XX:MaxGCPauseMillis=200 \
  -Xlog:gc*:file=/var/log/gc.log:time,uptime:filecount=5,filesize=50M"
```

### 问题三：存储持久化

```yaml
# 错误：用 emptyDir
volumes:
  - name: data
    emptyDir: {}
# Pod 重启 → 数据全丢

# 正确：用 PVC
volumeClaimTemplates:
  - metadata:
      name: data
    spec:
      accessModes: ["ReadWriteOnce"]
      storageClassName: "ssd"
      resources:
        requests:
          storage: 100Gi
```

**StatefulSet 是中间件的唯一选择**（不用 Deployment）：

```yaml
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: redis
spec:
  serviceName: redis
  replicas: 3
  podManagementPolicy: OrderedReady    # 有序启动
  template:
    spec:
      containers:
        - name: redis
          image: redis:7.2
          resources:
            limits:
              memory: "12Gi"
            requests:
              memory: "12Gi"
          volumeMounts:
            - name: data
              mountPath: /data
          readinessProbe:
            exec:
              command: ["redis-cli", "ping"]
            initialDelaySeconds: 5
            periodSeconds: 5
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: ["ReadWriteOnce"]
        resources:
          requests:
            storage: 50Gi
```

### 有状态应用的 K8s 特有坑

```text
① Pod 重建后 IP 变了
   → Redis 从库的 replicaof 配置、Kafka 的 advertised.listeners 都会失效
   → 必须用 StatefulSet 的稳定 DNS（redis-0.redis.default.svc.cluster.local）

② Kafka 的 advertised.listeners 必须用可解析的地址
   advertised.listeners=PLAINTEXT://kafka-0.kafka-headless:9092
   不能用 Pod IP（重建后变了）

③ 存储性能
   容器里的 PVC 如果是网络存储（NFS/Ceph），IOPS 远低于本地盘
   → Redis 的 fsync、Kafka 的日志写入都会变慢
   → 中间件要用本地 SSD（local PV）或高性能云盘

④ 反亲和性
   3 副本必须分布在 3 个节点
   podAntiAffinity:
     requiredDuringSchedulingIgnoredDuringExecution:
       - labelSelector:
           matchLabels:
             app: redis
         topologyKey: kubernetes.io/hostname
```

## 18.5 一个完整的生产拓扑建议

### 中小规模（单机房，< 50 台服务器）

```text
Redis：3 套独立实例（按业务分），每套 1 主 2 从 + 3 哨兵
       → 共 3 × 6 = 18 个进程，跨 6 台机器

Kafka：3 broker，每个 topic 3 副本
       → 分区数控制在 3000 以内

ES：3 个节点（1 master-eligible + data，2 data）
    → 索引分片总数 < 1000

RabbitMQ：3 节点，Quorum Queue
```

### 中大规模（多机房，50–500 台）

```text
Redis：Cluster（6–12 节点）+ 独立小集群做特殊用途（锁、队列）
Kafka：6–12 broker，跨 2 机房（broker.rack）
ES：专用 master 节点（3 个）+ 专用 data 节点（按 hot/warm 分层）
RabbitMQ：3 节点 Quorum + 独立的延迟队列实例
```

### 大规模（500+ 台，多地域）

```text
Redis：多套 Cluster，按业务/地域分片；关键业务做同城双活
Kafka：多集群 + MirrorMaker 2 做异地复制；或用分层存储降成本
ES：跨集群搜索（CCS）+ 冷热分层 + 快照到对象存储
```

## 18.6 部署检查清单

```text
□ 所有中间件的内存上限都有明确计算依据（不是拍脑袋）
□ 所有 Java 中间件都配了 UseContainerSupport / MaxRAMPercentage
□ Redis 关了 THP，maxmemory 不超过物理内存 60%
□ Kafka 的 ulimit -n ≥ 100000，broker.rack 已配
□ ES 的 bootstrap.memory_lock=true 且 LimitMEMLOCK=infinity
□ 所有有状态服务用 StatefulSet + PVC，不用 emptyDir
□ 副本跨故障域（机柜/可用区）分布，有反亲和性
□ 所有中间件都有 exporter 接入监控
□ 每个中间件都有"手动切换"的演练文档
□ 哨兵/controller/quorum 的节点数是奇数，且不在同一台机器
```

::: tip 一句话记住
**部署拓扑的本质是把副本分散到更高的故障域。**
3 副本全在同一台机器上等于 1 副本；3 个哨兵在同一台机器上等于 1 个哨兵。
:::

::: warn 小心踩坑
- **容器内存限制要包含 COW/页缓存**，Redis 和 Kafka 都要 2–2.5 倍余量。
- **Java 8u191 之前的 JVM 看不到容器限制**，会按宿主机内存算堆。
- **Pod IP 会变**，有状态服务必须用稳定 DNS。
- **跨机房的 `acks=all` 会让写入延迟等于 RTT**，异地用 MirrorMaker。
- **网络存储（NFS）跑中间件性能极差**，用 local PV 或高性能云盘。
:::

::: note 补充说明
Kubernetes 上跑中间件，社区有成熟方案：Redis 用 Bitnami 的 chart 或 Redis Operator；Kafka 用 Strimzi（功能最全，支持 KRaft）；ES 用 ECK（Elastic Cloud on Kubernetes）。自己写 StatefulSet 能跑起来，但滚动升级、扩容、故障恢复这些细节很容易出问题，优先用 Operator。
:::

::: do 动手试试
检查你现有部署的故障域分布：

```bash
# Kafka：检查副本是否跨机架
kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic orders | head -5
# 对比 replica 的 broker id 和 broker.rack

# 用脚本检查
for b in 1 2 3; do
  echo -n "broker $b rack: "
  kafka-configs.sh --bootstrap-server localhost:9092 --describe \
    --entity-type brokers --entity-name $b 2>/dev/null | grep -o 'rack=[^,]*'
done

# Redis Cluster：检查主从是否在不同机器
redis-cli --cluster check 10.0.0.1:6379 | grep -A2 'M:'

# K8s：检查 Pod 分布
kubectl get pods -l app=redis -o wide
# NODE 列应该都不一样
```
:::
