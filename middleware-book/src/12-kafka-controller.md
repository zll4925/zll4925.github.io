<!-- part: 三、Kafka -->

# 第 12 章　Controller、元数据与集群稳定性

> Kafka 集群里有一个特殊的 broker 叫 controller。它负责分区 leader 选举、副本分配、topic 创建删除。**controller 出问题，整个集群的元数据就乱了**——而这类故障的日志往往只有一行 `Controller moved to another broker`，看不出原因。

## 12.1 Controller 做什么

```text
① 分区 leader 选举
   broker 挂掉时，决定哪个副本成为新 leader

② 副本分配
   新建 topic / 增加分区时，决定副本放在哪些 broker

③ 元数据变更
   topic 的创建、删除、配置修改
   ISR 变更、leader 变更
   把这些变更写入 ZK（旧版）或 __cluster_metadata（KRaft）

④ 向所有 broker 广播元数据更新
```

**关键：所有 broker 都缓存了一份完整元数据。controller 是"唯一的写入者"，其他 broker 只读。**

## 12.2 ZooKeeper 时代 vs KRaft

### ZK 架构（2.x – 3.x 早期）

```text
        ┌──────────────┐
        │  ZooKeeper   │  ← 3 或 5 节点，存所有元数据
        └──────┬───────┘
               │
   ┌───────────┼───────────┐
   │           │           │
┌──▼──┐     ┌──▼──┐     ┌──▼──┐
│ B1  │     │ B2  │     │ B3  │
│(ctl)│     │     │     │     │  ← 只有一个 broker 是 controller
└─────┘     └─────┘     └─────┘
```

```text
问题：
① 分区数上万时，ZK 成为瓶颈（元数据变更要写 ZK，ZK 的写性能有限）
② controller 故障切换慢（要重新从 ZK 加载全部元数据，几分钟）
③ 两套系统要运维（ZK + Kafka）
④ 脑裂风险（ZK 和 Kafka 的会话超时不一致）
```

### KRaft（3.3+ 生产可用）

```text
        ┌─────────────────────────┐
        │  Controller Quorum       │  ← 3 或 5 个 controller
        │  (Raft 协议，自带共识)    │     元数据存在内部的 __cluster_metadata topic
        └───────────┬─────────────┘
                    │
   ┌────────────────┼────────────────┐
┌──▼──┐          ┌──▼──┐          ┌──▼──┐
│ B1  │          │ B2  │          │ B3  │   ← 纯 broker，可以很多
└─────┘          └─────┘          └─────┘
```

```text
优点：
① 元数据变更走 Raft，比 ZK 快很多
② controller 故障切换毫秒级（不用重新加载）
③ 只需运维一套系统
④ 支持百万级分区
```

### KRaft 的关键配置

```properties
# server.properties（combined 模式，controller + broker 同进程）
process.roles=broker,controller
node.id=1
controller.quorum.voters=1@host1:9093,2@host2:9093,3@host3:9093
listeners=PLAINTEXT://:9092,CONTROLLER://:9093
advertised.listeners=PLAINTEXT://host1:9092
controller.listener.names=CONTROLLER
listener.security.protocol.map=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT
```

```properties
# 分离模式（大集群推荐）
# controller 节点
process.roles=controller
node.id=1
controller.quorum.voters=1@c1:9093,2@c2:9093,3@c3:9093
listeners=CONTROLLER://:9093

# broker 节点
process.roles=broker
node.id=11
controller.quorum.voters=1@c1:9093,2@c2:9093,3@c3:9093
listeners=PLAINTEXT://:9092
```

**`controller.quorum.voters` 必须完全一致**——所有 controller 和 broker 上都要是同一个字符串。配错任何一处，集群无法形成 quorum。

```bash
# 检查格式是否正确
kafka-metadata-quorum.sh --bootstrap-server localhost:9092 describe --status
# ClusterId:              abc123...
# LeaderId:               1
# LeaderEpoch:            15
# HighWatermark:          12345
# CurrentVoters:          [1,2,3]
# CurrentObservers:       [11,12,13]
```

## 12.3 Controller 故障切换

### ZK 时代的切换

```text
① controller 所在 broker 挂掉或与 ZK 失联
② ZK 的临时节点（/controller）消失
③ 所有 broker 的 ControllerElection 线程争抢创建这个节点
④ 抢到的成为新 controller
⑤ **新 controller 从 ZK 读取全部元数据并重建内存状态**
   → 分区数 10 万时，这一步要几分钟
⑥ 广播元数据更新给所有 broker
```

```text
这期间：
- 已有的生产消费不受影响（元数据在 broker 本地缓存里）
- 但不能创建/删除 topic、不能修改配置、不能做 leader 选举
- 如果此时有 broker 挂掉 → 分区无 leader → 不可用
```

### KRaft 的切换

```text
① leader controller 失联
② Raft quorum 重新选举 leader（毫秒级）
③ 新 leader 的元数据已经是同步好的（Raft 保证）
④ 立即可以服务
```

**这是 KRaft 最大的收益：controller 切换对业务几乎无感。**

### 切换的日志特征

```bash
# ZK 模式
grep -E 'Controller moved|Broker .* is now the controller|Resigning' /var/log/kafka/controller.log
# [2024-01-01 10:00:00] INFO Controller moved to 10.0.0.2:9092 (id: 2)
# 前后可能有几秒的空档

# KRaft 模式
grep -E 'Notified of new KRaft leader|Became the active controller' /var/log/kafka/server.log
```

**如果切换日志出现频率高（一天几次），说明 controller 不稳定**，要查：

```text
① controller 所在的 broker 是否负载过高（GC 停顿导致会话超时）
② ZK 的连接是否不稳定（网络抖动）
③ zookeeper.session.timeout.ms 是否太短（默认 18000，即 18 秒）
```

```properties
# 大分区集群建议调大
zookeeper.session.timeout.ms=36000    # 36 秒
zookeeper.connection.timeout.ms=18000
```

**调大的代价**：controller 真正挂掉时，要等 36 秒才切换。这期间元数据变更被阻塞。

## 12.4 元数据膨胀的问题

```text
一个分区的元数据约 1–2KB（含副本位置、ISR、配置等）
10 万分区 → 100–200MB 的元数据

ZK 模式下：
  元数据存在 ZK 的多个 znode 里
  controller 切换时要全部加载 → 慢
  broker 也要缓存一份 → 内存压力

KRaft 模式下：
  元数据存在 __cluster_metadata topic 里
  有快照机制（metadata log segment）
  加载快得多
```

**分区数过多的其他后果**：

```text
① broker 启动时要把所有分区的元数据加载到内存
   10 万分区 → 启动要几分钟

② 每个分区都要开文件句柄（3 个文件）
   10 万分区 × 3 = 30 万个 fd → 必须调大到 100 万

③ controller 每次元数据变更要通知所有 broker
   10 万分区 × 每个 broker 一次全量 → 通知风暴

④ 副本同步的线程数有限
   num.replica.fetchers 默认 1 → 10 万分区同步不过来
```

**分区数经验上限**：

| 版本 | 单集群分区数上限（经验值） |
|---|---|
| Kafka 2.x + ZK | 20 万（再多 controller 切换要几分钟） |
| Kafka 3.x + ZK | 20 万 |
| Kafka 3.3+ KRaft | **100 万+**（取决于 broker 数量） |

## 12.5 集群稳定性检查清单

```bash
# ① controller 是否稳定
kafka-metadata-quorum.sh --bootstrap-server localhost:9092 describe --status
# 或 ZK 模式
echo "get /controller" | zookeeper-shell.sh localhost:2181

# ② 有多少分区无 leader
kafka-topics.sh --bootstrap-server localhost:9092 --describe --unavailable-partitions | wc -l

# ③ 有多少分区副本不足
kafka-topics.sh --bootstrap-server localhost:9092 --describe --under-replicated-partitions | wc -l

# ④ 有多少离线分区
kafka-topics.sh --bootstrap-server localhost:9092 --describe --offline-partitions | wc -l

# ⑤ 集群总分区数
kafka-topics.sh --bootstrap-server localhost:9092 --describe | grep -c 'Partition:'

# ⑥ broker 是否全部在线
kafka-broker-api-versions.sh --bootstrap-server localhost:9092 | wc -l
```

写成脚本：

```bash
#!/bin/bash
# /usr/local/bin/kafka-health.sh
BS=${1:-localhost:9092}

echo "=== 集群健康检查 $(date) ==="

URP=$(kafka-topics.sh --bootstrap-server "$BS" --describe --under-replicated-partitions 2>/dev/null | wc -l)
UNAVAIL=$(kafka-topics.sh --bootstrap-server "$BS" --describe --unavailable-partitions 2>/dev/null | wc -l)
PARTS=$(kafka-topics.sh --bootstrap-server "$BS" --describe 2>/dev/null | grep -c 'Partition:')
BROKERS=$(kafka-broker-api-versions.sh --bootstrap-server "$BS" 2>/dev/null | grep -c ':9092')

echo "brokers            : $BROKERS"
echo "partitions         : $PARTS"
echo "under-replicated   : $URP"
echo "unavailable        : $UNAVAIL"

[ "$URP" -gt 0 ] && echo "WARN: 有副本同步不上"
[ "$UNAVAIL" -gt 0 ] && echo "CRIT: 有分区无 leader"

# 非 Stable 的消费组
kafka-consumer-groups.sh --bootstrap-server "$BS" --list 2>/dev/null | while read -r g; do
  st=$(kafka-consumer-groups.sh --bootstrap-server "$BS" --describe --group "$g" --state 2>/dev/null | awk 'NR==2{print $2}')
  [ -n "$st" ] && [ "$st" != "Stable" ] && echo "WARN: group $g -> $st"
done
```

## 12.6 集群扩容与缩容

### 扩容

```text
① 启动新 broker（同版本的 server.properties，改 broker.id、log.dirs、listeners）
② 新 broker 加入集群（自动注册到 ZK/controller）
③ 此时它**不会分到任何已有分区**
④ 需要手动做 reassignment 把部分分区迁过去
```

```bash
# 1. 生成迁移计划：算一个把现有分区尽量均分的方案
cat > topics.json <<'EOF'
{"topics": [{"topic": "orders"}, {"topic": "payments"}], "version": 1}
EOF

kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --topics-to-move-json-file topics.json \
  --broker-list "1,2,3,4,5,6" \
  --generate

# 输出里有 current assignment 和 proposed assignment
# 把 proposed 保存成 plan.json

# 2. 执行
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --reassignment-json-file plan.json --execute

# 3. 查看进度
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --reassignment-json-file plan.json --verify

# 4. 限速（必须！否则迁移会打满网络）
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --reassignment-json-file plan.json --execute \
  --throttle 104857600        # 100 MB/s
```

**不限速的后果**：迁移期间网络打满，正常的生产消费超时，ISR 收缩，甚至触发大面积 rebalance。

**限速的推荐值**：

```text
throttle = 网卡带宽 × 0.5 / broker 数

例：10GbE（1250 MB/s），6 个 broker
   = 1250 × 0.5 / 6 ≈ 100 MB/s
```

### 缩容

```text
① 先把要下线的 broker 上的分区迁走
② 确认该 broker 上没有任何分区
③ 停止 broker
④ 从集群中移除（ZK 模式：delete /brokers/ids/<id>；KRaft：自动）
```

```bash
# 把 broker 6 上的所有分区迁走
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --topics-to-move-json-file all-topics.json \
  --broker-list "1,2,3,4,5" \
  --generate > plan.txt

# 提取 proposed 部分
# ... 手工处理，或者用脚本
```

**一个简化技巧：用 `--broker-list` 排除要下线的 broker，让 Kafka 自己算方案。**

## 12.7 一个 controller 频繁切换的案例

### 现象

```text
监控显示：Controller 每天切换 3–5 次
业务侧：偶尔出现"分区 leader 选举失败"的错误
日志：Controller moved to another broker (id: 2) → (id: 3) → (id: 1) → ...
```

### 排查

```bash
# 1. 看 controller 日志的完整上下文
grep -B5 -A20 'Controller moved' /var/log/kafka/controller.log | head -60

# 发现：
# [10:00:01] INFO [Controller id=1] Resigning
# [10:00:01] INFO [Controller id=1] Shutting down
# [10:00:02] INFO [Controller id=1] Stopped
# → 说明 controller 是被"主动"关闭的，不是失联

# 2. 看 broker 1 的日志，找为什么 shutdown
grep -E 'OutOfMemory|GC overhead|Killed|Shutdown' /var/log/kafka/server.log | tail -20

# 发现：
# java.lang.OutOfMemoryError: Java heap space
# → controller 所在 broker OOM 了

# 3. 看 GC 日志
grep -E 'Full GC' /var/log/kafka/gc.log | tail -20
# [10:00:00] GC(1234) Pause Full (G1 Evacuation Pause) 4096M->4080M(4096M) 8.234s
# → Full GC 8 秒，堆几乎满了
```

### 根因

```text
controller 的堆里存了什么？
① 所有分区的元数据（10 万分区 × 1.5KB ≈ 150MB）
② 所有 broker 的 session 信息
③ 正在进行的 reassignment 状态
④ 每个分区的 ISR、leader epoch 历史

这集群有 30 万分区 → 元数据 ≈ 450MB
加上 GC 需要 2 倍空间 → 堆至少 1.5GB
实际配的是 1GB（默认）→ 必然 OOM
```

### 修复

```properties
# ① 单独部署 controller（不承担 broker 职责）
process.roles=controller

# ② 加大 controller 的堆
KAFKA_HEAP_OPTS="-Xms4g -Xmx4g"

# ③ 减少分区数（合并小 topic）
# ④ 或者升级到 KRaft（元数据存磁盘，堆压力小）
```

改完：

```text
controller 切换从每天 3–5 次降到 0
Full GC 从每小时几次降到一天一次
```

::: tip 一句话记住
**Controller 故障的两个真相：**
① ZK 时代，controller 切换慢是因为要重新加载全部元数据，分区越多越慢。
② 大部分"controller 不稳定"其实是 **controller 所在 broker 的堆不够**，元数据吃满了堆。
:::

::: warn 小心踩坑
- **`controller.quorum.voters` 必须所有节点完全一致**，一个字符不同就组不成 quorum。
- **ZK 模式下 `zookeeper.session.timeout.ms` 太短会误判**，导致频繁切换。
- **reassignment 不限速会打满网络**，触发 ISR 收缩和 rebalance。
- **controller 和 broker 混部时，controller 的堆要额外评估**（元数据占用）。
- **分区数超过 20 万（ZK 模式）就该考虑 KRaft 或拆分集群**。
:::

::: note 补充说明
KRaft 的迁移是单向的：可以从 ZK 迁到 KRaft，不能迁回。迁移步骤（`kafka-storage.sh format --migrate`）要求集群先停所有生产消费，在 3.x 早期版本里这个操作要停机几十分钟。3.6+ 支持在线迁移（`--migrate` 配合滚动重启），但仍有风险，生产环境建议在低峰做，并提前演练。
:::

::: do 动手试试
查看你集群的元数据规模：

```bash
# KRaft 模式
kafka-dump-log.sh --cluster-metadata-decoder \
  --files /var/lib/kafka/data/__cluster_metadata-0/00000000000000000000.log \
  2>/dev/null | wc -l
# 行数约等于元数据记录数（每个分区、副本、配置变更都是一条记录）

# 看元数据快照大小
ls -lh /var/lib/kafka/data/__cluster_metadata-0/*.checkpoint

# ZK 模式
zookeeper-shell.sh localhost:2181 <<< "ls /brokers/topics" | tr ',' '\n' | wc -l
# topic 数

zookeeper-shell.sh localhost:2181 <<< "ls /brokers/topics/orders/partitions" | tr ',' '\n' | wc -l
# 该 topic 的分区数
```
:::
