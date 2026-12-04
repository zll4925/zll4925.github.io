<!-- part: 四、中间件与依赖故障 -->
# 第 10 章　消息队列与 RPC 的故障注入

> 同步调用的故障会立刻爆出来，异步链路的故障会**慢慢地、悄悄地**爆出来——以积压、以延迟、以"数据不一致"的形式。这一章讲异步系统的故障注入：消息队列的四种故障、RPC 的五种故障，以及为什么"消费端不报错但消息没了"是最难发现的问题。

## 10.1 异步系统的故障为什么更危险

先看一个场景。订单服务下单后发一条消息到 Kafka，库存服务消费后扣减库存。

同步链路下，下单失败会立刻返回 500，用户看到红色提示，客服接到投诉，监控报警——**故障是可见的**。

异步链路下，Kafka 挂了，生产者发消息失败，但订单已经写进主库了。如果生产者配置了 `acks=all` + 重试 + 本地消息表，那还好；如果只是 `producer.send()` 然后不检查回调（这是最常见的写法），消息**静默丢失**。订单创建成功，库存没扣，卖了超卖，直到有人投诉"我买的商品没货了"才被发现。

时间差可能是**几小时到几天**。这就是异步系统故障的本质：

> **故障的发生时间和显现时间被解耦了。解耦得越长，定位越难。**

异步链路的故障类型和同步链路也不一样。同步链路只有"成功/失败/慢"三态；异步链路有六态：

| 状态 | 现象 | 隐蔽度 |
|---|---|---|
| 消息没发出去 | 生产者报错 | 低（有日志） |
| 消息发了但没到 | 生产者以为成功 | **极高** |
| 消息到了但重复 | 消费端处理两次 | 中 |
| 消息到了但顺序错 | 状态机乱掉 | 中 |
| 消息到了但消费慢 | 积压增长 | 低（有 Lag 指标） |
| 消息消费了但业务失败 | 消息被 ack 丢失 | **极高** |

所以异步系统的演练设计，不能只测"队列能不能扛住"，必须测**每个环节的失败会被谁发现、多久发现**。

::: warn 演练异步链路时最常犯的错
只注入"Kafka 挂掉"这一种故障。这类故障会立刻被生产者感知，监控会响，其实是最好处理的一种。真正危险的是"**消息发出去了但没人消费**"——消费者挂了、消费组 rebalance 卡住、topic 被误删——这些不会触发任何生产者侧的报警。
:::

## 10.2 Kafka 的故障注入

Kafka 的故障形态比其他 MQ 更"分布式"，因为它的可用性依赖 ISR（In-Sync Replicas）机制。

### 10.2.1 先搞清 acks 和 min.insync.replicas 的乘法关系

这是 Kafka 唯一必须背下来的东西，因为它直接决定**消息会不会丢**：

```
实际可靠性 = min(acks 配置, min.insync.replicas 是否满足)
```

| `acks` | `min.insync.replicas` | 副本数 | 结果 |
|---|---|---|---|
| `0` | 任意 | 任意 | **发出去就不管**，Broker 挂了消息就丢 |
| `1` | 任意 | 任意 | leader 写入即返回，leader 挂了可能丢 |
| `all` (`-1`) | 1 | 3 | 写入 2 个副本（含 leader），可容忍 1 个 broker 挂 |
| `all` | 2 | 3 | 同上，但明确声明"至少 2 个同步副本" |
| `all` | 2 | 2 | **没有容错能力**，任何 1 个 broker 挂就无法写入 |

```bash
# ═══ 查看 topic 的关键配置 ═══
kafka-configs.sh --bootstrap-server kafka1:9092 --describe \
  --entity-type topics --entity-name orders

# 输出：
#   min.insync.replicas=2  sensitive=false  synonyms={...}
#   cleanup.policy=delete
#   retention.ms=604800000
```

::: tip 一句话记住
`acks=all` + `min.insync.replicas=2` + `replication.factor=3` 是标准配置。少任何一个，你的"高可用"都是有洞的。
:::

### 10.2.2 故障一：杀掉一个 broker（最常见也最该练）

```bash
# ═══ 找到某个 partition 的 leader 在哪个 broker ═══
kafka-topics.sh --bootstrap-server kafka1:9092 --describe --topic orders
# Topic: orders  Partition: 3  Leader: 2  Replicas: 2,3,1  Isr: 2,3,1

# ═══ 杀掉 broker 2 ═══
# 方式 1：停进程（优雅退出，会触发 controlled shutdown）
ssh kafka2 'systemctl stop kafka'

# 方式 2：直接 kill（模拟崩溃）
ssh kafka2 'kill -9 $(pgrep -f kafka.Kafka)'
```

**观察时间线**（这是演练最该记录的东西）：

```bash
# ═══ T+0：杀掉 broker ═══
# ═══ T+0~10s：controller 还没感知，客户端开始报错 ═══
watch -n1 'kafka-topics.sh --bootstrap-server kafka1:9092 --describe --topic orders | grep "Partition: 3 "'

# T+0   Leader: 2  Isr: 2,3,1
# T+3   Leader: 2  Isr: 3,1        ← 被踢出 ISR
# T+8   Leader: 3  Isr: 3,1        ← 新 leader 选出
```

关键参数决定这个时间：

| 参数 | 默认 | 作用 |
|---|---|---|
| `replica.lag.time.max.ms` | 30000 | 多久没跟进就踢出 ISR |
| `replica.fetch.wait.max.ms` | 500 | follower 拉取等待 |
| `zookeeper.session.timeout.ms` | 18000 | ZK 会话超时（KRaft 下无此项） |
| `controlled.shutdown.enable` | true | 优雅关机时是否转移 leader |

```bash
# ═══ 生产建议：缩短 ISR 剔除时间 ═══
replica.lag.time.max.ms=10000    # 30s → 10s，更快选主，但容易误踢

# ═══ 生产建议：关闭非优雅退出的等待 ═══
unclean.leader.election.enable=false   # 绝不允许落后副本当 leader（会丢数据）
```

::: warn `unclean.leader.election.enable=true` 是一个巨大的坑
如果所有 ISR 副本都挂了，这个参数决定：
- `false`（默认）：分区不可用，等待原副本回来
- `true`：让落后的副本（OSR）当 leader，分区恢复但**丢数据**

很多"Kafka 用了很多年从来没丢过消息"的团队，其实是因为从未遇到"全部 ISR 挂掉"的场景。演练时要专门测这个：**把所有副本全杀掉，看恢复后的数据缺口有多大**。
:::

### 10.2.3 故障二：让消费者卡住（积压增长）

这比杀 broker 更接近真实事故。消费者不报错，只是变慢或者卡死。

```bash
# ═══ 看当前 lag ═══
kafka-consumer-groups.sh --bootstrap-server kafka1:9092 \
  --describe --group order-processor

# GROUP            TOPIC   PARTITION  CURRENT-OFFSET  LOG-END-OFFSET  LAG
# order-processor  orders  0          1023841         1023899         58
# order-processor  orders  1          998231          998231          0
# order-processor  orders  2          1102944         1102998         54
```

**注入手段**：

```bash
# ═══ 方法 A：SIGSTOP 冻结消费进程（最干净）═══
# 在消费者 Pod 内：
kill -STOP 1       # 如果 PID 1 是 java 进程
# 或
kill -STOP $(pgrep -f 'order-processor')

# 观察：lag 持续增长，但消费者不报错、CPU 为 0
sleep 120
kill -CONT $(pgrep -f 'order-processor')

# ═══ 方法 B：在消费逻辑里插入延迟（更真实的"变慢"）═══
# 通过 chaos-mesh JVMChaos 给消费方法加延迟
# 见 10.4 节

# ═══ 方法 C：阻断消费者到 broker 的网络 ═══
# 消费者会触发 rebalance，这是一次"更真实"的故障
iptables -A OUTPUT -p tcp --dport 9092 -j DROP
sleep 60
iptables -D OUTPUT -p tcp --dport 9092 -j DROP
```

**方法 C 的价值在于它触发了 rebalance**。消费者掉线 → 消费组 rebalance → 所有分区重新分配 → 期间**整个消费组停止消费**（取决于 rebalance 协议）。这是一次放大效应：一个消费者出问题，整个组停摆。

```bash
# ═══ 观察 rebalance ═══
kafka-consumer-groups.sh --bootstrap-server kafka1:9092 \
  --describe --group order-processor --state
# State: Stable          ← 正常
# State: PreparingRebalance  ← 正在 rebalance，此时全部停消费
# State: CompletingRebalance
# State: Stable

# ═══ 看 rebalance 次数（这个数字应该很低）═══
# JMX: kafka.consumer:type=consumer-coordinator-metrics,client-id=*/rebalance-rate-per-hour
```

::: tip 一句话记住
Kafka 消费组的 rebalance 是"全员停摆"事件。一次不必要的 rebalance，代价是几十秒的全组停机。演练要看的是：你的 `session.timeout.ms`、`max.poll.interval.ms`、`heartbeat.interval.ms` 是否合理。
:::

三个参数的关系：

```
heartbeat.interval.ms  <  session.timeout.ms / 3
session.timeout.ms     <  max.poll.interval.ms
```

典型坑：`max.poll.interval.ms` 默认 5 分钟。如果你的消费逻辑处理一批 500 条消息需要 6 分钟，消费者会被踢出组，触发 rebalance，重新分配后**这批消息又被别的消费者拿一遍**（如果没提交 offset），造成重复消费。

**演练必做**：

```bash
# ═══ 制造"处理时间 > max.poll.interval.ms" ═══
# 把 max.poll.interval.ms 设小，然后注入消费延迟
kafka-configs.sh --bootstrap-server kafka1:9092 --alter \
  --entity-type clients --entity-name order-processor \
  --add-config max.poll.interval.ms=30000

# 然后在消费端用 chaos-mesh JVMChaos 加 40 秒延迟
# 预期：消费者被踢出、rebalance、重复消费

# ═══ 验证重复消费 ═══
# 在消费逻辑里记录 message offset，事后统计有没有重复
grep "offset=" consumer.log | awk -F'offset=' '{print $2}' | \
  cut -d' ' -f1 | sort | uniq -d | wc -l
# 这个数字就是重复消费的条数
```

### 10.2.4 故障三：磁盘写满（Kafka 的"优雅死亡"）

Kafka 对磁盘满的处理比大多数系统"优雅"——它会拒绝写入，但不会崩溃。不过后果很严重：

```bash
# ═══ 注入：把 Kafka 数据盘灌到 100% ═══
ssh kafka1 'fallocate -l 20G /data/kafka/chaos-fill.img'

# ═══ 观察 ═══
# 1. broker 日志：
#    ERROR [ReplicaManager broker=1] Error processing append operation
#      on partition orders-0 (kafka.server.LogDirFailureChannel)
#    java.io.IOException: No space left on device

# 2. broker 把该目录标记为 offline
# 3. topic 的 partition 变成 under-replicated
kafka-topics.sh --describe --under-replicated-partitions --bootstrap-server kafka1:9092

# 4. 如果 ISR 降到 < min.insync.replicas，生产者开始报错：
#    org.apache.kafka.common.errors.NotEnoughReplicasException:
#      Messages are rejected since there are fewer in-sync replicas than required
```

**注意第 4 步**——这才是"正确"的行为。如果 `min.insync.replicas=1`，生产者会一直"成功"，但数据只在 leader 上，一旦 leader 挂了就全丢。

```bash
# ═══ 恢复 ═══
ssh kafka1 'rm -f /data/kafka/chaos-fill.img'
# broker 需要重新上线：
kafka-topics.sh --bootstrap-server kafka1:9092 --describe --topic orders
# 观察 Isr 是否恢复到 3 个
```

### 10.2.5 故障四：controller 选举（控制面故障）

Kafka 的 controller 负责分区 leader 选举、副本分配。controller 挂了会有短暂的管理面不可用，但**数据面正常**（已有的 leader 继续服务）。

```bash
# ═══ 找当前 controller ═══
zookeeper-shell.sh zk1:2181 get /controller
# {"version":1,"brokerid":2,"timestamp":"1733212345678"}

# ═══ 杀掉 controller ═══
ssh kafka2 'kill -9 $(pgrep -f kafka.Kafka)'

# ═══ 观察 ═══
# 1. 新的 controller 在几秒内选出
zookeeper-shell.sh zk1:2181 get /controller   # brokerid 变了

# 2. 期间无法创建 topic、无法做分区重分配
kafka-topics.sh --create --topic chaos-test --partitions 3 --replication-factor 3 \
  --bootstrap-server kafka1:9092
# 可能报：TimeoutException: Timed out waiting for a node assignment

# 3. 数据面不受影响：生产消费继续
```

KRaft 模式下 controller 是独立的 quorum，故障形态不同（更接近 Raft）。那套 quorum 概念在《K8s 控制面与 etcd 运维手册》第 1 章讲过，这里不重复。

## 10.3 RabbitMQ 的故障注入

RabbitMQ 的模型和 Kafka 完全不同：Kafka 是"日志 + 消费者拉取"，RabbitMQ 是"队列 + broker 推送"。所以故障形态也不同。

### 10.3.1 队列堆积导致的连锁反应

RabbitMQ 最危险的故障是**队列堆积把内存打满**，触发 `memory alarm`，然后**所有生产者被阻塞**（blocking）。这是 RabbitMQ 特有的"反压"机制：

```bash
# ═══ 看当前状态 ═══
rabbitmqctl status | grep -A20 'Alarms\|Memory'
rabbitmqctl list_queues name messages messages_ready messages_unacknowledged

# 输出：
# order.queue  1250000  1250000  0
# 说明：125 万条待消费，0 条正在处理 → 消费者完全没在工作
```

```bash
# ═══ 注入：停止消费者，让队列堆积 ═══
ssh consumer1 'systemctl stop order-consumer'

# ═══ 观察内存增长 ═══
watch -n2 'rabbitmqctl status | grep -A3 "Memory"'

# ═══ 达到高水位后（默认 40% 物理内存）═══
rabbitmqctl status | grep -i alarm
# {alarms,[{resource_limit,memory,'rabbit@rabbit1'}]}

# 此时所有生产者被阻塞（不会报错，只是卡住）
# 应用侧看到的是：publish 调用不返回，线程池耗尽
```

::: warn RabbitMQ 的 blocking 比报错更难处理
内存告警触发后，RabbitMQ **不会拒绝连接、不会返回错误**，而是让 `basic.publish` 的 TCP 连接停止读取（TCP 反压）。客户端表现为"publish 卡住"。如果你的应用是同步发布，发布线程池会被占满，然后整个服务不可用。

演练必须测：**内存告警时，应用会不会把自己拖死？** 正确的做法是设置发布超时（比如 1 秒），超时后降级到本地磁盘/直接丢弃。
:::

```bash
# ═══ 恢复 ═══
ssh consumer1 'systemctl start order-consumer'
# 但注意：堆积的 125 万条消息要消化很久
rabbitmqctl list_queues name messages | awk '{print $2}'
# 每秒消费速率约 500 条 → 需要 40 分钟
```

**关键设计问题**：堆积 40 分钟期间，新产生的消息排在队尾。如果业务依赖消息的时效性（比如"下单后 15 分钟未支付自动取消"），这些消息在堆积后全部失效。所以 RabbitMQ 的堆积不只是"慢"，是**改变了业务语义**。

### 10.3.2 死信队列与消息丢失

RabbitMQ 有三种"消息消失"的方式，每一种都需要专门演练：

**方式一：TTL 过期，没有配死信队列**

```bash
# ═══ 声明一个带 TTL 但没有 DLX 的队列 ═══
rabbitmqadmin declare queue name=chaos.ttl durable=true \
  arguments='{"x-message-ttl":5000}'

# 发一条消息，不消费
rabbitmqadmin publish exchange=amq.default routing_key=chaos.ttl \
  payload='{"orderId":"8823"}'

# 5 秒后：消息直接从队列消失，什么都没留下
sleep 6
rabbitmqctl list_queues name messages
# chaos.ttl  0     ← 消息没了，日志里也没有
```

**这是最常见的"消息静默丢失"**。没有任何日志、没有告警，消息就这么消失了。

**方式二：`auto-ack` 模式下消费者崩溃**

```java
// ═══ 错误写法：自动 ack ═══
channel.basicConsume("order.queue", true, consumer);   // autoAck 必须是 false
```

`autoAck=true` 意味着 broker 把消息推给消费者就认为"已消费"。如果消费者处理到一半崩了，消息**永久丢失**。

```bash
# ═══ 注入：autoAck=true 时杀掉消费者 ═══
# 1. 发送 1000 条消息
# 2. 启动一个 autoAck=true 的消费者，处理 100 条后 kill -9
# 3. 重启消费者
# 4. 统计：剩余消息 = 900（那 100 条里的未处理部分全丢了）
```

**方式三：`requeue=false` 时异常**

```java
// ═══ 消费失败，且不重新入队，也不进死信 ═══
channel.basicNack(deliveryTag, false, false);   // requeue = false
// 如果没有配置 x-dead-letter-exchange，消息直接被丢弃
```

```bash
# ═══ 正确的队列声明（必须配死信）═══
rabbitmqadmin declare exchange name=chaos.dlx type=direct durable=true
rabbitmqadmin declare queue name=chaos.dlq durable=true
rabbitmqadmin declare binding source=chaos.dlx destination=chaos.dlq \
  routing_key=dead

rabbitmqadmin declare queue name=order.queue durable=true \
  arguments='{
    "x-dead-letter-exchange":"chaos.dlx",
    "x-dead-letter-routing-key":"dead",
    "x-message-ttl":600000,
    "x-max-length":1000000,
    "x-overflow":"reject-publish"
  }'
```

::: tip 一句话记住
任何队列都必须同时配 `x-dead-letter-exchange` 和告警。死信队列没告警，等于没有。死信堆积说明消息在反复失败，这是最早的故障信号。
:::

### 10.3.3 镜像队列 / Quorum 队列的脑裂

RabbitMQ 3.8 之后推荐 Quorum 队列（Raft 协议），镜像队列（mirror queue）逐步淘汰。

```bash
# ═══ 声明 Quorum 队列 ═══
rabbitmqadmin declare queue name=chaos.quorum durable=true \
  arguments='{"x-queue-type":"quorum"}'

# ═══ 看队列的 Raft 状态 ═══
rabbitmq-queues quorum_status chaos.quorum
```

```
Status of quorum queue chaos.quorum on node rabbit@rabbit1 ...
  Raft state: leader
  Members:
    rabbit@rabbit1 (leader)
    rabbit@rabbit2 (follower)
    rabbit@rabbit3 (follower)
```

```bash
# ═══ 注入：杀掉两个节点（丢失 quorum）═══
ssh rabbit2 'systemctl stop rabbitmq-server'
ssh rabbit3 'systemctl stop rabbitmq-server'

# ═══ 观察 ═══
rabbitmqadmin publish exchange=amq.default routing_key=chaos.quorum payload='test'
# Error: {error,<<"nodedown">>} 或连接被关闭

# 队列状态：
rabbitmq-queues quorum_status chaos.quorum
# Raft state: leader  ← 但只有 1 个 member，无法提交
```

一个关键行为差异：**Quorum 队列丢失 quorum 时，消费者也无法消费**（因为读也要经过 Raft 确认）。这和 Kafka 的"消费不需要 quorum"完全不同。

## 10.4 RPC 的故障注入

RPC 的故障看起来比 MQ 简单（同步、有返回值），但注入起来有独特的难点：**你不能简单地"让调用失败"**，因为失败的位置不同，业务的表现完全不同。

### 10.4.1 五种 RPC 故障点

| 故障点 | 表现 | 注入方式 |
|---|---|---|
| 连接建立失败 | `Connection refused` | 目标端口无监听 |
| 连接建立超时 | `connect timeout` | iptables DROP SYN |
| 请求发出但响应丢失 | `read timeout` | iptables DROP 回程 |
| 响应慢但正确 | 延迟高，无错误 | tc netem delay |
| 响应快但错误 | 业务异常 | 混沌注入返回值 |

**这五种对业务的影响完全不同**，尤其下面两个：

- **`connect timeout`**：请求还没到达服务端。重试是安全的（服务端没收到过）。
- **`read timeout`**：请求**已经到达服务端并被处理了**，但响应丢了。重试会导致**重复执行**。

::: warn 这个区别决定了你的重试逻辑对不对
很多团队给所有 RPC 都配了"超时重试 3 次"。这在 `connect timeout` 下是对的，在 `read timeout` 下是**灾难**——一次下单会变成 4 次下单。

演练必做：用 iptables 只 DROP 回程包（响应丢失），看业务是否产生重复数据。这是唯一能发现"重试不幂等"的方法。
:::

### 10.4.2 gRPC 的故障注入

```bash
# ═══ 注入点 1：连接建立超时 ═══
# 在客户端侧 DROP SYN 包（不是 DROP 所有包）
iptables -A OUTPUT -p tcp --dport 9090 --tcp-flags SYN,RST,ACK SYN -j DROP
# 表现：DeadlineExceeded (context deadline exceeded)
# 关键：服务端完全不知道有请求来过

# ═══ 注入点 2：响应丢失 ═══
# 在服务端侧 DROP 出向包（只影响响应，不影响请求）
# 服务端 10.0.3.11 上：
iptables -A OUTPUT -p tcp --sport 9090 -j DROP
# 表现：同样是 DeadlineExceeded
# 但关键区别：服务端日志显示请求已处理完成！

# ═══ 注入点 3：单向延迟 ═══
tc qdisc add dev eth0 root netem delay 500ms 100ms
# 表现：延迟高但成功
```

**怎么区分 1 和 2？** 这是演练的核心技巧：

```bash
# 服务端日志里有这条记录 → 是情况 2（响应丢了）
grep 'order_id=8823' /var/log/order-service/app.log
# 服务端有记录，但客户端超时 → 请求被处理了，重试危险
```

### 10.4.3 用 chaos-mesh 做 HTTP/gRPC 层注入

```yaml
# ═══ HTTPChaos：在 HTTP 层做更精细的注入 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata:
  name: order-api-abort
  namespace: chaos-testing
spec:
  mode: one
  selector:
    namespaces: [app]
    labelSelectors: { app: order-service }
  target: Request          # Request / Response
  port: 8080
  path: "/api/v1/orders/*" # 只打订单接口，不影响健康检查
  method: POST
  abort: true              # 直接断开连接（不是返回错误码）
  duration: "2m"
```

`abort: true` 的行为是**关闭 TCP 连接**，客户端看到的是 `Connection reset by peer`。这比返回 500 更真实——真实网络故障就是断连。

```yaml
# ═══ 返回指定的错误码 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata:
  name: order-api-503
spec:
  mode: one
  selector: { namespaces: [app], labelSelectors: { app: order-service } }
  target: Response
  port: 8080
  path: "/api/v1/inventory/*"
  patch:
    headers:
      - op: replace
        key: Content-Type
        value: "application/json"
  replace:
    code: 503
    body: '{"error":"service_unavailable"}'
  duration: "5m"
```

```yaml
# ═══ 延迟 + 抖动（模拟慢下游）═══
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata:
  name: inventory-slow
spec:
  mode: one
  selector: { namespaces: [app], labelSelectors: { app: inventory-service } }
  target: Request
  port: 8080
  delay: "800ms"
  duration: "5m"
```

### 10.4.4 熔断器验证：最该练的 RPC 实验

熔断器（Hystrix / Resilience4j / Sentinel）配了不等于有效。演练要验证三件事：

**第一，熔断会不会真的打开**

```bash
# ═══ 注入：让下游 100% 失败 ═══
kubectl patch chaos HTTPChaos order-api-503 --type merge \
  -p '{"spec":{"duration":"10m"}}'

# ═══ 观察熔断器状态 ═══
# Resilience4j 暴露的指标：
curl -s http://order-service:8080/actuator/health | jq '.components.circuitBreakers'
# {"inventoryService":{"status":"CIRCUIT_OPEN", ...}}

# 或者看 metrics：
curl -s http://order-service:8080/actuator/prometheus | \
  grep resilience4j_circuitbreaker_state
# resilience4j_circuitbreaker_state{name="inventory",state="closed"} 0
# resilience4j_circuitbreaker_state{name="inventory",state="open"} 1   ← 打开了
```

**第二，熔断打开后会不会快速失败**

这是关键——熔断打开的意义是"不要再等了"。

```bash
# ═══ 测响应时间 ═══
time curl -s http://order-service:8080/api/v1/orders/8823
# 熔断前（下游挂了但没熔断）：2.0s（超时）
# 熔断后：0.003s（立刻返回降级结果）
```

如果熔断后响应时间还是 2 秒，说明熔断器配置错了（可能只配了 `failureRateThreshold` 没配 `slowCallDurationThreshold`，或者 fallback 里又去调了下游）。

**第三，熔断会不会自动恢复**

```bash
# ═══ 移除故障 ═══
kubectl delete chaos HTTPChaos order-api-503

# ═══ 观察半开状态 ═══
watch -n2 'curl -s http://order-service:8080/actuator/prometheus | \
  grep resilience4j_circuitbreaker_state'
# open → half_open → closed
```

::: tip 一句话记住
熔断器演练要看三个数：**打开耗时、打开后的响应时间、恢复到 closed 的耗时**。这三个数决定了故障期间用户的实际体验。
:::

### 10.4.5 重试风暴

这是分布式系统里最典型的"故障放大器"：

```
一个下游实例变慢 → 上游超时重试 → 下游压力翻倍 → 更多实例变慢 → 更多重试 → 雪崩
```

演练方法：

```bash
# ═══ 1. 配一个"正常"的重试（3 次，指数退避）═══
# 2. 让下游 30% 的请求超时
# 3. 观察下游 QPS 的变化
```

```bash
# ═══ 下游监控的关键指标 ═══
# 如果在故障期间 QPS 反而上升了 3 倍，说明有重试放大
curl -s 'http://prometheus:9090/api/v1/query?query=
sum(rate(http_requests_total{service="inventory"}[1m]))'
```

**正确的重试设计**：

| 要素 | 推荐值 | 原因 |
|---|---|---|
| 重试次数 | 2–3 次 | 超过 3 次基本无效 |
| 退避 | 指数 + 抖动 | 避免同步重试 |
| 重试预算 | 全局 ≤ 10% 流量 | 防止全量重试 |
| 只重试幂等方法 | GET/PUT/DELETE | POST 重试必须靠幂等键 |
| 熔断联动 | 熔断打开时禁止重试 | 否则重试全部打向已挂的服务 |

```yaml
# ═══ Sentinel 的重试预算配置示例 ═══
# 但没有开箱即用的"全局重试预算"，需要自己实现
# 一种做法：在网关层统一限流 + 让重试走独立的连接池
```

## 10.5 一次完整的异步链路演练

### 10.5.1 演练设计

**链路**：下单 → MySQL 落库 → 发 Kafka → 库存服务消费扣减 → 发 RocketMQ → 发货服务消费

**假设**：

> 当 Kafka 的 2/3 broker 不可用（持续 60 秒）时，下单接口成功率保持 99% 以上（消息落本地表），且库存不出现超卖或漏扣。

**注入**：

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: Workflow
metadata:
  name: kafka-partial-outage
  namespace: chaos-testing
spec:
  entry: entry
  templates:
    - name: entry
      templateType: Serial
      deadline: 20m
      children: [baseline, kill-two-brokers, hold, recover, verify]

    - name: baseline
      templateType: Task
      task:
        container:
          image: bitnami/kubectl:1.28
          command: [sh, -c, "echo baseline captured"]

    - name: kill-two-brokers
      templateType: Serial
      children: [kill1, wait5, kill2]

    - name: kill1
      templateType: PodChaos
      podChaos:
        action: pod-kill
        mode: one
        gracePeriod: 0
        selector: { namespaces: [mq], labelSelectors: { app: kafka } }

    - name: wait5
      templateType: Suspend
      suspend: { duration: "5s" }

    - name: kill2
      templateType: PodChaos
      podChaos:
        action: pod-kill
        mode: one
        gracePeriod: 0
        selector: { namespaces: [mq], labelSelectors: { app: kafka } }

    - name: hold
      templateType: Suspend
      suspend: { duration: "60s" }

    - name: recover
      templateType: Task
      task:
        container:
          image: bitnami/kubectl:1.28
          command:
            - sh
            - -c
            - |
              # 等 broker 恢复
              kubectl wait --for=condition=Ready pod -l app=kafka -n mq --timeout=300s
              # 等 ISR 恢复
              sleep 30

    - name: verify
      templateType: Task
      task:
        container:
          image: bitnami/kubectl:1.28
          command:
            - sh
            - -c
            - |
              kafka-topics.sh --bootstrap-server kafka-0:9092 \
                --describe --under-replicated-partitions
              # 应该输出空
```

### 10.5.2 观测要点

```
┌──────────────────┬──────────────────┬──────────────────┐
│ 下单成功率        │ Kafka 生产失败数   │ 库存超卖/漏扣     │
│ 实时 __%          │ 实时 __           │ 实时 __          │
├──────────────────┼──────────────────┼──────────────────┤
│ 消费 Lag          │ 本地消息表积压     │ 补偿任务执行数    │
│ 实时 __           │ 实时 __           │ 实时 __          │
└──────────────────┴──────────────────┴──────────────────┘
```

### 10.5.3 预期暴露的问题

1. **生产者的 `acks` 配置不对**。如果配的是 `acks=1`，Kafka 只挂了 2/3，但 leader 恰好是被杀的，消息全丢。
2. **没有本地消息表**。Kafka 不可用时，下单成功了但消息发不出去，事务回滚不掉，产生"幽灵订单"。
3. **消费者重复消费**。rebalance 后 offset 未提交，一批消息被重新消费，库存被扣两次。
4. **消费顺序错乱**。同一个订单的"创建"和"取消"消息发到不同分区，并行消费导致顺序反了。
5. **补偿任务重复执行**。补偿任务没有幂等保护，一条消息补了三次。

## 10.6 本章小结

异步系统的故障注入，核心是理解三件事：

1. **异步链路把"故障发生"和"故障显现"解耦了**。这既是它的优点（可以重试、可以缓冲），也是它最难排查的原因。演练必须专门设计"多久能发现"这个指标。
2. **消息丢失有六种形态**，其中三种完全静默（生产者以为成功、TTL 过期无 DLX、autoAck）。这三种只能靠演练发现。
3. **RPC 的 `connect timeout` 和 `read timeout` 语义完全不同**。前者可以安全重试，后者重试会导致重复执行。演练必须精确制造这两种，不能只做"让调用失败"。

下一章把视角从"中间件自己"转向"依赖故障下应用怎么退化"——因为大多数故障的最终受害者不是中间件，而是**调用它的应用**。
