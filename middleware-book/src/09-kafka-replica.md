<!-- part: 三、Kafka -->

# 第 9 章　副本、ISR 与 acks：可靠性到底怎么来的

> Kafka 的“不丢消息”不是靠刷盘，是靠副本。而副本的可靠性完全取决于三个东西是否配对：`acks`、`min.insync.replicas`、`unclean.leader.election.enable`。

## 9.1 ISR 是什么

```text
ISR（In-Sync Replicas）= 与 leader 保持"足够同步"的副本集合

判定条件（两个都要满足）：
  ① 在 replica.lag.time.max.ms 内（默认 30 秒）向 leader 发过 fetch 请求
  ② fetch 的 offset 落后 leader 不超过 replica.lag.time.max.ms 能追上的量
     （实际上只看"最近是否发过 fetch"，不看具体落后多少）
```

**关键认知：ISR 的判定只看时间，不看落后多少字节。**

```properties
replica.lag.time.max.ms=30000     # 30 秒没 fetch 就踢出 ISR
```

这意味着：

```text
一个 follower 落后 10 万条消息，但只要它每 30 秒内发一次 fetch（并且一直在追）
→ 它仍在 ISR 里

一个 follower 只落后 10 条消息，但卡住了 31 秒
→ 被踢出 ISR
```

### 三个集合

```text
AR（Assigned Replicas）= 所有副本 = ISR ∪ OSR
ISR（In-Sync Replicas）= 同步中的
OSR（Out-of-Sync Replicas）= 落后的

HW（High Watermark）= ISR 中所有副本的最小 LEO
                     = 消费者能看到的最大 offset（不含）
LEO（Log End Offset）= 每个副本自己最后一条消息的下一个 offset
```

```text
分区 orders-0，3 副本：

Leader    LEO=1000  ─┐
Follower1 LEO=1000  ─┼─ ISR = {Leader, F1, F2}, HW = min(1000,1000,998) = 998
Follower2 LEO=998   ─┘

消费者只能读到 0..997（offset 998 之后的还不能读）
```

**为什么消费者只能读到 HW？**

```text
因为如果读到了 998、999，而这两个消息只在 leader 上，
此时 leader 挂了，F2 被选为新 leader（它只有 998 条）
→ 消费者读过的消息消失了 → 违反"消息不会消失"的语义

HW 就是"已经被足够多副本确认"的边界
```

## 9.2 acks 的三个取值

```properties
acks=0      # 生产者发出就返回，不等任何确认
acks=1      # leader 写入本地就返回（不等副本）
acks=all    # leader 等 ISR 全部写入才返回（= acks=-1）
```

### 各自的失败场景

```text
acks=0
  网络丢包 → 消息永久丢失，生产者不知道
  适用：日志、指标这类"丢几条无所谓"的场景
  吞吐最高，可靠性最低

acks=1
  leader 写入成功但还没同步给 follower，leader 挂了
  → 新 leader 没有这条消息 → 丢失
  适用：能容忍少量丢失的一般业务

acks=all
  leader 等所有 ISR 写完
  → 但如果 ISR 只剩 leader 一个，语义退化为 acks=1
  → 必须配 min.insync.replicas
```

### `acks=all` 的真实语义

```properties
acks=all
min.insync.replicas=2
replication.factor=3
```

```text
情况一：ISR = {L, F1, F2}（3 个）
  → leader 等 F1、F2 都写成功才返回
  → 任意一个副本挂了，消息还在 2 个副本上
  → 安全

情况二：F1 挂了，ISR = {L, F2}（2 个）
  → leader 等 F2 写成功才返回
  → 仍有 2 个副本
  → 安全（刚好达到 min.insync.replicas）

情况三：F1、F2 都挂了，ISR = {L}（1 个）
  → 1 < min.insync.replicas(2)
  → **leader 拒绝写入**，生产者收到 NotEnoughReplicasException
  → 不丢数据，但服务不可用

情况四：min.insync.replicas=1（配置错误）
  → 情况三下 leader 仍然接受写入
  → 此时 acks=all 等价于 acks=1
  → **看起来配置了高可靠，实际上没有**
```

**所以 `min.insync.replicas` 才是"防止静默降级"的开关。**

```bash
# 检查所有 topic 的这个配置
kafka-configs.sh --bootstrap-server localhost:9092 \
  --describe --entity-type topics --entity-name orders

# 检查全集群有没有 min.insync.replicas 配错的
kafka-topics.sh --bootstrap-server localhost:9092 --describe | \
  grep -o 'min.insync.replicas=[0-9]*' | sort | uniq -c
```

### 生产者的重试

```properties
retries=2147483647                   # 无限重试
retry.backoff.ms=100
delivery.timeout.ms=120000           # 总共最多等 2 分钟
request.timeout.ms=30000
max.in.flight.requests.per.connection=5
enable.idempotence=true
```

**这几个参数的关系**：

```text
delivery.timeout.ms >= request.timeout.ms + retry.backoff.ms
（否则会抛 ConfigException，Kafka 启动时就检查）

delivery.timeout.ms 是"生产者愿意为一条消息花的最长时间"
超过就放弃并回调失败
```

**幂等性（`enable.idempotence=true`）解决了什么**：

```text
问题：网络超时后重试，可能重复写入
  生产者发送 msg1 → broker 写入成功 → 响应丢失
  生产者超时重试 msg1 → broker 又写入一次
  → 消息重复

解决：生产者有 PID，每条消息有 sequence number
  broker 记录每个 (PID, partition) 的最大 sequence
  重复的 sequence 直接丢弃
```

**开启幂等性的约束**：

```properties
enable.idempotence=true
# 会自动强制：
#   acks=all
#   retries=Integer.MAX_VALUE
#   max.in.flight.requests.per.connection<=5

# 注意：幂等性只是"单生产者单分区单会话"内有效
# 生产者重启后 PID 变了，幂等性失效
```

## 9.3 Leader 选举：谁会成为新 leader

```text
① ISR 中选一个（默认，最安全）
   从 ISR 集合里按顺序选第一个可用的
   → 不会丢数据（ISR 里的都有完整数据）

② 如果 ISR 为空？（所有副本都挂了）
   unclean.leader.election.enable 决定：
     false（默认）：等待 ISR 中的副本恢复 → 分区不可用
     true：选一个 OSR 副本做 leader → 分区可用，但**丢数据**
```

```properties
unclean.leader.election.enable=false     # 默认，必须保持 false
```

**为什么默认是 false**：宁可不可用，不可丢数据。

**但有些场景会开启**：

```text
场景：一个 3 副本的分区，所有副本都在同一批机器上
      机器全挂 → ISR 空 → 分区不可用
      业务影响巨大，但数据其实不那么重要

判断：
  如果"不可用 30 分钟"的损失 > "丢最后 1 万条消息"的损失
  → 可以开
  但更好的方案是：把副本分散到不同机架/可用区，避免同时全挂
```

**全集群级别的配置**：

```properties
# server.properties（broker 端默认值）
unclean.leader.election.enable=false

# topic 级别覆盖（5.0+ 支持，需要显式允许）
kafka-configs.sh --alter --entity-type topics --entity-name orders \
  --add-config unclean.leader.election.enable=true
```

### 分区不可用的处理

```bash
# 找出所有"无 leader"的分区
kafka-topics.sh --bootstrap-server localhost:9092 --describe --unavailable-partitions

# 输出
# Topic: orders  Partition: 5  Leader: none  Replicas: 3,4,5  Isr:
#                                      ↑ 无 leader      ↑ ISR 空

# 原因分析
kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic orders | grep 'Partition: 5'
```

**常见原因**：

```text
① 所有 ISR 副本的 broker 都挂了
② 副本所在磁盘故障且未配置多目录
③ ISR 全部被踢出（长时间同步不上）
④ controller 无法与 broker 通信
```

**处理顺序**：

```text
1. 先把挂掉的 broker 拉起来（最优先，不丢数据）
2. 如果 broker 起不来，检查磁盘、日志
3. 确认无法恢复后，再考虑 unclean 选举（会有数据丢失，需要业务确认）
```

## 9.4 副本同步的完整流程

```text
生产者 ──→ Leader
            │
            ├─→ 写入本地 log（页缓存）
            ├─→ 更新 LEO
            │
            ├←── Follower1 fetch(offset=X)
            │    └→ 写入本地 log，更新自己的 LEO
            ├←── Follower2 fetch(offset=Y)
            │    └→ 写入本地 log
            │
            ├─ 计算 HW = min(所有 ISR 的 LEO)
            ├─ 更新 leader 的 HW
            └─ 响应生产者（acks=all 时等 ISR 都 fetch 到）

Follower 的 HW 更新：
  follower 也维护 HW，取 min(自己的 LEO, leader 返回的 HW)
  → follower 的 HW 永远 ≤ leader 的 HW
```

**一个重要的细节**：`acks=all` 等的是 follower **fetch 到数据**，不是 follower **刷盘**。follower 的 fetch 处理是先写入页缓存再返回，所以 follower 崩溃（进程）可能丢，机器掉电才需要等刷盘。

**Kafka 的取舍**：靠多副本跨机器容错，而不是靠单机刷盘。所以副本必须分布在不同的物理机/机架上。

### follower 落后时会发生什么

```text
① follower 的 fetch 频率降低（网络慢、CPU 高）
② leader 发现 follower 的 LEO 长时间不前进
③ replica.lag.time.max.ms（30s）后，leader 把 follower 踢出 ISR
④ 此时 ISR = {L, F1}，HW 继续前进
⑤ follower 恢复后追赶，追上 HW 后重新加入 ISR
   注意：加入 ISR 的条件是 LEO >= leader 的 HW（不是 LEO == LEO）
```

**`UnderReplicatedPartitions` 指标**：

```bash
# 一行命令看有多少分区副本不足
kafka-topics.sh --bootstrap-server localhost:9092 --describe --under-replicated-partitions

# JMX 指标
kafka.server:type=ReplicaManager,name=UnderReplicatedPartitions
# 期望值：0
# 持续 > 0 = 有副本同步不上
```

## 9.5 副本不同步的五个原因

### 原因一：网络带宽不足

```text
判断：多个 topic 的副本同时落后，且都在同一批 broker 上
      网络流量监控显示接近网卡上限

处理：
  ① 开启压缩（减少传输量）
  ② 增加 broker（分散副本）
  ③ 提升网卡（10GbE → 25GbE）
  ④ 降低 replica.fetch.max.bytes 让 fetch 更细碎（不一定有用）
```

```properties
# 副本 fetch 的调优
replica.fetch.max.bytes=1048576          # 单次 fetch 上限，默认 1MB
replica.fetch.wait.max.ms=500            # 无数据时等多久
replica.fetch.min.bytes=1                # 至少要多少字节才返回
num.replica.fetchers=4                   # 每个 broker 的 fetch 线程数
```

**`num.replica.fetchers` 是关键**：默认 1，在分区多、磁盘慢时是瓶颈。建议设为 CPU 核数的 1/4 ~ 1/2。

### 原因二：磁盘慢

```text
判断：某个 broker 上的所有副本都落后，但网络正常
      该 broker 的 iostat 显示 %util 接近 100、await 很高

处理：
  ① 换 SSD
  ② 减少该 broker 上的分区数
  ③ 检查是否有 RAID 5/6（写惩罚）
```

### 原因三：单个分区过大

```text
判断：只有某几个分区落后，其他正常
      这些分区的消息量远高于其他

处理：
  ① 重新设计分区键（避免热点）
  ② 增加分区数（注意：Kafka 不支持减少分区）
```

### 原因四：broker 在做其他重活

```text
判断：副本落后与某些操作时间吻合
      - 日志清理（log.retention 检查）
      - segment 合并
      - 快照（如果用了 MirrorMaker）
      - 全量 rebalance

处理：
  ① 错峰（log.retention.check.interval.ms 调到低峰）
  ② 限制清理速率
```

### 原因五：TCP 层问题

```text
判断：网络监控正常，但 fetch 频繁超时
      可能是 TCP 重传、窗口太小、MTU 不匹配

处理：
  ss -ti dst :9092 | grep -E 'retrans|rtt'
  # 看 retrans 是否在增长
```

## 9.6 端到端可靠性检查清单

```text
□ 副本数 = 3（replication.factor=3）
□ min.insync.replicas = 2
□ acks = all
□ enable.idempotence = true
□ unclean.leader.election.enable = false
□ retries = 大值（或无限）
□ delivery.timeout.ms 合理（不是 0，也不是几十秒）
□ 副本跨机架/可用区分布（broker.rack 配置）
□ 消费者关闭自动提交，或提交在业务成功后
□ 消费者处理幂等（因为会有重复）

十项里任一项不满足，就不是"至少一次 + 不丢"的语义
```

### broker.rack：机架感知

```properties
# server.properties
broker.rack=rack-a       # broker 1, 2, 3
# broker 4, 5, 6 配 broker.rack=rack-b
```

```text
效果：Kafka 分配副本时，会尽量把副本分散到不同 rack
      3 副本 + 2 个 rack → 至少 1 个在另一个 rack
      一个 rack 整体断电 → 分区仍有 leader 可选举

没有 broker.rack：
  副本可能全部落在同一批机柜 → 机柜断电 = 数据全丢
```

```bash
# 检查副本分布
kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic orders | head -5
# 需要人工比对 replica 所在的 broker 属于哪个 rack

# 或者用脚本
for b in $(kafka-broker-api-versions.sh --bootstrap-server localhost:9092 | awk -F'[(]' '{print $1}'); do
  rack=$(kafka-configs.sh --bootstrap-server localhost:9092 \
    --describe --entity-type brokers --entity-name $(echo $b | cut -d: -f1) 2>/dev/null | grep rack)
  echo "$b -> $rack"
done
```

## 9.7 消费者侧的可靠性

生产者的可靠性只解决"消息进得去"，消费者的可靠性解决"消息处理得了"。

```properties
# 消费者配置
enable.auto.commit=false              # 手动提交（必做）
auto.offset.reset=earliest            # 新组从最早开始（或 latest，按业务）
isolation.level=read_committed        # 事务场景下只读已提交的
max.poll.records=500                  # 单次 poll 的消息数
max.poll.interval.ms=300000           # 两次 poll 的最大间隔（超时会 rebalance）
```

### 手动提交的两种时机

```java
// ① 处理完就提交（at-least-once，可能重复）
while (true) {
    ConsumerRecords<String, String> records = consumer.poll(Duration.ofMillis(1000));
    for (ConsumerRecord<String, String> r : records) {
        process(r);        // 如果这里挂了，下次会重新处理这条
    }
    consumer.commitSync();
}

// ② 批量处理完再提交（性能更好，重复范围更大）
while (true) {
    ConsumerRecords<String, String> records = consumer.poll(Duration.ofMillis(1000));
    List<Result> results = batchProcess(records);
    if (results.allSuccess()) {
        consumer.commitSync();
    }
}
```

**`at-least-once` 是 Kafka 的标准语义**：不丢，但可能重复。所以**消费者必须幂等**。

```java
// 幂等的写法：用业务唯一键去重
void process(ConsumerRecord<String, String> r) {
    String msgId = r.headers().lastHeader("msg-id").value().toString();
    if (!dedupStore.tryAcquire(msgId)) {     // SETNX 或数据库唯一键
        log.info("duplicate message, skip: {}", msgId);
        return;
    }
    doBusiness(r.value());
}
```

### `max.poll.interval.ms` 的坑

```text
场景：消费者一批拉 500 条，每条处理 500ms
      → 处理一 batch 要 250 秒
      → max.poll.interval.ms 默认 300 秒
      → 勉强够，但一旦有几条慢一点就超过

超过之后：
  broker 认为消费者死了 → 踢出组 → 触发 rebalance
  消费者处理完再 poll → 发现已不在组里 → 抛 CommitFailedException
  → 这一批消息被重复消费（因为没提交成功）
  → 如果处理逻辑不幂等 → 业务出错
```

**调优方向**：

```text
① 减少 max.poll.records（500 → 100）
② 提高 max.poll.interval.ms（300 秒 → 600 秒）
③ 加快处理速度（批量化、异步化）
④ 用 pause/resume 控制消费速率（在处理不过来时暂停分区）
```

::: tip 一句话记住
**`acks=all` 必须配 `min.insync.replicas=2`，否则 ISR 只剩一个时会静默降级成 `acks=1`。**
这是 Kafka 可靠性里最容易配错、也最不容易发现的一处。
:::

::: warn 小心踩坑
- **ISR 判定只看时间不看数据量**，落后的 follower 只要还在 fetch 就留在 ISR。
- **`unclean.leader.election.enable=true` 会丢数据**，除非能算清楚代价。
- **`replication.factor=3` 但没配 `broker.rack`**，副本可能全在一个机柜。
- **`enable.auto.commit=true` 时提交时机不可控**，会丢消息或重复。
- **`max.poll.interval.ms` 超时会 rebalance**，处理慢的消费者必然踩这个坑。
:::

::: note 补充说明
Kafka 2.4 引入的 `fetch.min.bytes` 和 `fetch.max.wait.ms` 的配合，让"低流量 topic 的消费者"可以等到攒够数据再返回，避免空转。这一对参数对消费者来说很重要：`fetch.min.bytes=1` + `fetch.max.wait.ms=500` 是默认值，意味着“最多等 500ms 就返回，哪怕只有 1 字节”。要攒批就把 `fetch.min.bytes` 调大。
:::

::: do 动手试试
构造一次 ISR 收缩，观察行为：

```bash
# 1. 创建一个 3 副本的 topic
kafka-topics.sh --bootstrap-server localhost:9092 --create --topic isr-test \
  --partitions 1 --replication-factor 3 \
  --config min.insync.replicas=2

# 2. 确认 ISR 是 3 个
kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic isr-test

# 3. 停掉一个副本所在的 broker（假设是 broker 2）
kafka-server-stop.sh    # 在 broker 2 上执行

# 4. 观察 ISR 变成 2 个（大约 30 秒后）
watch -n 5 "kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic isr-test"

# 5. 再停一个 broker
# → ISR 变成 1 个
# → 生产者发消息会收到 NotEnoughReplicasException
seq 1 10 | kafka-console-producer.sh --bootstrap-server localhost:9092 --topic isr-test
# 观察报错

# 6. 把 broker 拉起来，观察 ISR 恢复
```
:::
