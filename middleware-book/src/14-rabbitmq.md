<!-- part: 四、其他中间件 -->

# 第 14 章　RabbitMQ：队列、确认与流控

> RabbitMQ 的模型比 Kafka 复杂得多：exchange、binding、queue、vhost、channel。运维上的坑也集中在“消息去哪了”和“内存满了怎么办”。

## 14.1 消息的路由：exchange 四种类型

```text
producer → exchange ──(binding)──→ queue → consumer
```

| 类型 | 路由规则 | 典型用途 |
|---|---|---|
| `direct` | routing key 完全匹配 | 精确投递（按类型分发） |
| `fanout` | 忽略 routing key，广播给所有绑定队列 | 广播通知 |
| `topic` | routing key 模式匹配（`*` 一个词，`#` 多个词） | 按主题订阅 |
| `headers` | 匹配消息头 | 少用（性能差） |

```bash
# 创建一个 topic exchange 并绑定
rabbitmqadmin declare exchange name=orders type=topic durable=true
rabbitmqadmin declare queue name=order-created durable=true
rabbitmqadmin declare binding source=orders destination=order-created \
  routing_key="order.created.*"
```

### 最容易出错的一点：消息进了 exchange 但没有队列

```text
producer 发送到 exchange，但没有任何队列匹配 routing key
→ RabbitMQ **丢弃消息**（默认），producer 认为成功了

这是 RabbitMQ 最常见的"消息丢失"原因
```

**防护：mandatory 标志 + 备用交换机**

```java
// ① mandatory=true：路由失败时返回 basic.return
channel.addReturnListener((replyCode, replyText, exchange, routingKey, props, body) -> {
    log.error("消息路由失败: exchange={}, routingKey={}, reason={}", exchange, routingKey, replyText);
    // 存入兜底存储，等人工处理
});
channel.basicPublish(exchange, routingKey, true, props, body);
```

```bash
# ② 备用交换机（alternate-exchange）：路由不到的消息转到另一个 exchange
rabbitmqadmin declare exchange name=orders type=topic \
  arguments='{"alternate-exchange":"unrouted"}'
rabbitmqadmin declare exchange name=unrouted type=fanout
rabbitmqadmin declare queue name=unrouted-queue durable=true
rabbitmqadmin declare binding source=unrouted destination=unrouted-queue
```

**两种防护都要做**：`mandatory` 让应用能感知失败，`alternate-exchange` 让消息不丢。

## 14.2 确认机制：三个层面的可靠

```text
① 生产者 → exchange：publisher confirm
② exchange → queue：mandatory / alternate-exchange
③ queue → 消费者：consumer ack
④ queue 本身：durable + persistent message
```

### publisher confirm

```java
// 同步确认（慢，但简单）
channel.confirmSelect();
channel.basicPublish(exchange, key, props, body);
if (!channel.waitForConfirms(5000)) {
    // 失败，重发或落库
}

// 异步确认（推荐）
channel.confirmSelect();
channel.addConfirmListener(
    (seq, multiple) -> { /* ack */ },
    (seq, multiple) -> { /* nack，重发 */ }
);
```

**这个只能保证“消息到了 exchange”，不保证到了 queue。**

### consumer ack

```java
// 手动 ack（必做）
channel.basicConsume(queue, false, (tag, msg) -> {
    try {
        process(msg);
        channel.basicAck(msg.getEnvelope().getDeliveryTag(), false);
    } catch (Exception e) {
        // requeue=false 会进死信队列；true 会重新入队（可能死循环）
        channel.basicNack(msg.getEnvelope().getDeliveryTag(), false, false);
    }
});
```

**`basicNack` 的第三个参数 `requeue` 是最大的坑**：

```text
requeue=true：
  消息立刻重新入队，同一个消费者可能马上又拿到它
  → 处理失败 → 重入队 → 又失败 → 无限循环
  → CPU 打满，队列永远消费不掉

requeue=false：
  消息被丢弃或进死信队列（如果配了 DLX）
  → 可控
```

**正确做法**：

```text
① requeue=false，配死信队列（DLX）
② 死信队列上做重试（延迟队列 + 有限次重试）
③ 超过次数进"失败队列"，人工处理
```

### 死信队列（DLX）

```bash
# 声明一个带 DLX 的队列
rabbitmqadmin declare queue name=orders durable=true arguments='{
  "x-dead-letter-exchange": "dlx",
  "x-dead-letter-routing-key": "orders.dead",
  "x-message-ttl": 60000,
  "x-max-length": 100000
}'

# 死信有三种来源：
# ① 消费者 basicNack/reject 且 requeue=false
# ② 消息 TTL 过期
# ③ 队列达到 max-length 被挤出
```

## 14.3 内存与流控：RabbitMQ 独有的机制

```text
RabbitMQ 内存满了不会 OOM，而是**阻塞生产者**
```

```conf
# /etc/rabbitmq/rabbitmq.conf
vm_memory_high_watermark.relative = 0.6         # 物理内存的 60%
vm_memory_high_watermark.absolute = 8GB         # 或者绝对值
vm_memory_high_watermark_paging_ratio = 0.5     # 到水位的 50% 开始 page out
```

### 到水位后发生什么

```text
① 内存达到 watermark（60%）
② RabbitMQ 把所有队列的内容 page out 到磁盘（page out = 把消息从内存换到磁盘）
③ **所有连接的生产者被阻塞**（blocked）
④ 消费者继续工作，消费到内存降下来
⑤ 内存降到水位以下 → 解除阻塞
```

```bash
# 查看状态
rabbitmqctl status | grep -A5 -i 'memory\|alarm'

# 查看被阻塞的连接
rabbitmqctl list_connections name state
# state=blocked 的连接就是在等

# 查看报警
rabbitmq-diagnostics alarms
# {resource_limit,memory,"rabbit@host1"}
```

**这个机制的好处**：不会 OOM，不会崩。
**坏处**：生产者被阻塞，客户端如果没处理会一直 hang。

```java
// 客户端感知阻塞
connection.addBlockedListener(
    reason -> log.warn("连接被阻塞: {}", reason),
    () -> log.info("连接恢复")
);
```

### 磁盘水位

```conf
disk_free_limit.relative = 1.5        # 磁盘剩余低于内存的 1.5 倍时报警
disk_free_limit.absolute = 10GB       # 或者绝对值
```

```text
磁盘水位触发后：同样阻塞生产者
这是比内存更常见的故障：日志把磁盘写满了 → RabbitMQ 停止接收消息
```

```bash
# 检查
rabbitmq-diagnostics check_disk_free
df -h /var/lib/rabbitmq

# 常见原因
# ① 消息堆积在队列里（消费者挂了）
# ② 日志太大
# ③ mnesia 数据目录增长
```

## 14.4 队列堆积的排查

```bash
# 看所有队列的消息数
rabbitmqctl list_queues name messages messages_ready messages_unacknowledged consumers

# messages             总消息数
# messages_ready       待消费的
# messages_unacknowledged  已投递但未 ack 的
# consumers            消费者数量
```

### 三种堆积的区分

```text
① messages_ready 高，messages_unacknowledged 低
   → 消费者不够，或者消费速度慢
   → 加消费者 / 优化处理逻辑

② messages_ready 低，messages_unacknowledged 高
   → 消息都投出去了但没 ack
   → 消费者卡住了（处理慢、死锁、下游超时）
   → 看消费者的线程栈

③ 两者都高
   → 消费者完全跟不上，或者消费者已经挂了
```

```bash
# 查看消费者详情
rabbitmqctl list_consumers queue_name channel_pid ack_required prefetch_count

# 看 channel 状态
rabbitmqctl list_channels connection number consumer_count messages_unacknowledged
```

### prefetch_count：最重要的消费者参数

```java
// 一次只推 10 条给这个消费者
channel.basicQos(10);
```

```text
没有设置 prefetch（默认 0 = 无限）：
  RabbitMQ 把队列里所有消息都推给第一个连上的消费者
  → 这个消费者内存爆炸
  → 其他消费者空闲
  → 负载严重不均
```

**推荐值**：

```text
prefetch = 消费者并发处理能力 × 2 ~ 5

例：单线程处理，每条 100ms → 理论 10 条/秒
    prefetch = 20~50
```

**prefetch 太小的代价**：网络往返增多，吞吐下降。
**prefetch 太大的代价**：负载不均，内存占用高。

## 14.5 集群与镜像队列

### 集群的三种节点类型

```text
① 磁盘节点（Disc node）：元数据持久化到磁盘
② 内存节点（RAM node）：元数据只在内存（重启后从磁盘节点同步）

要求：集群中至少有一个磁盘节点
```

```bash
# 加入集群
rabbitmqctl stop_app
rabbitmqctl reset
rabbitmqctl join_cluster rabbit@host1
rabbitmqctl start_app

# 查看集群状态
rabbitmqctl cluster_status
```

### 队列的复制：Quorum Queue（3.8+）

```text
旧方案：Classic Mirrored Queue（镜像队列）
  问题：网络分区时容易出现"两个主"，数据不一致
  3.9 之后已标记为废弃

新方案：Quorum Queue（基于 Raft）
  推荐用于所有需要持久化的场景
```

```bash
# 声明 Quorum Queue
rabbitmqadmin declare queue name=orders durable=true \
  arguments='{"x-queue-type":"quorum"}'

# 或者全局默认
# rabbitmq.conf
default_queue_type = quorum
```

```text
Quorum Queue 的特点：
✓ Raft 协议保证一致性
✓ 3 副本，1 leader + 2 follower
✓ 不支持的：exclusive、非持久化消息、优先级（3.10 支持了）
✗ 性能比 classic 低（Raft 要多数派确认）
```

### 网络分区处理

```conf
# rabbitmq.conf
cluster_partition_handling = pause_minority
```

| 策略 | 行为 | 适用 |
|---|---|---|
| `ignore` | 忽略分区，可能脑裂 | 不推荐 |
| `pause_minority` | 少数派节点自动暂停 | **推荐（3+ 节点集群）** |
| `autoheal` | 分区恢复后自动合并，丢弃少数派的数据 | 2 节点集群 |
| `pause_if_all_down` | 指定节点不可达时全部暂停 | 特殊场景 |

**`pause_minority` 的前提是节点数为奇数**。2 节点集群用它会两边都停。

```bash
# 检查分区
rabbitmq-diagnostics cluster_status
# 如果看到 partitions 部分有内容，就是有分区

# 手工恢复（谨慎）
rabbitmqctl stop_app
rabbitmqctl reset
rabbitmqctl start_app
rabbitmqctl join_cluster rabbit@primary
```

## 14.6 与 Kafka 的选择

| 维度 | RabbitMQ | Kafka |
|---|---|---|
| 模型 | 队列（消费即删） | 日志（保留，可重放） |
| 单条延迟 | **亚毫秒** | 几毫秒到几十毫秒 |
| 吞吐 | 万级到十万级/秒 | **百万级/秒** |
| 路由能力 | **强（exchange/binding）** | 弱（只有 topic） |
| 消息重放 | 不支持 | **支持（重置 offset）** |
| 优先级 | 支持 | 不支持 |
| 延迟消息 | 支持（TTL + DLX） | 不支持（要自己做） |
| 顺序性 | 单队列有序 | 单分区有序 |
| 运维复杂度 | 中 | 高 |

**选择原则**：

```text
需要"任务分发、RPC 响应、延迟消息、复杂路由"  → RabbitMQ
需要"高吞吐、日志、重放、流处理"              → Kafka
两者都要                                        → 都用（各司其职）
```

**最常见的误用**：用 RabbitMQ 做日志收集（吞吐不够），用 Kafka 做 RPC（延迟太高、没有响应机制）。

::: tip 一句话记住
RabbitMQ 的三条铁律：
**① 消息路由不到队列会静默丢弃**（要配 mandatory + alternate-exchange）
**② 内存/磁盘到水位会阻塞生产者**（不是拒收，是 hang）
**③ `requeue=true` 是死循环的开始**（用死信队列代替）
:::

::: warn 小心踩坑
- **`prefetch_count=0` 会把整个队列推给一个消费者**。
- **镜像队列已被废弃**，新部署用 Quorum Queue。
- **`pause_minority` 需要奇数节点**，2 节点集群会两边全停。
- **`basicNack(requeue=true)` 会立刻重投**，形成 CPU 打满的死循环。
- **磁盘满比内存满更常见**，日志和队列数据都要监控。
:::

::: note 补充说明
RabbitMQ 4.0（2024）移除了 classic mirrored queue，只保留 Quorum Queue 和 classic non-mirrored。同时默认队列类型可能改为 quorum。升级前要确认所有队列类型，`default_queue_type` 的改动会影响新建队列的语义。
:::

::: do 动手试试
复现一次“路由不到队列”的静默丢弃：

```bash
# 1. 声明 exchange 但不绑定任何队列
rabbitmqadmin declare exchange name=test-ex type=direct

# 2. 发送消息（不带 mandatory）
rabbitmqadmin publish exchange=test-ex routing_key=nokey payload="hello"
# 返回成功

# 3. 检查消息去哪了——哪也没有
rabbitmqctl list_queues name messages
# 全 0

# 4. 加 alternate-exchange 再来一次
rabbitmqadmin declare exchange name=unrouted type=fanout
rabbitmqadmin declare queue name=unrouted-q
rabbitmqadmin declare binding source=unrouted destination=unrouted-q
rabbitmqadmin declare exchange name=test-ex2 type=direct \
  arguments='{"alternate-exchange":"unrouted"}'

rabbitmqadmin publish exchange=test-ex2 routing_key=nokey payload="hello"

# 5. 现在消息在 unrouted-q 里
rabbitmqctl list_queues name messages
```
:::
