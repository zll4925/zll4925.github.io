<!-- part: 三、Kafka -->

# 第 13 章　事务与 Exactly-Once

> Kafka 的“恰好一次”是一个很有限的能力：它只在“Kafka 到 Kafka”的链路里成立。一旦涉及数据库，就回到了“至少一次 + 幂等”。

## 13.1 三种消息语义

```text
At most once（最多一次）
  提交 offset 在业务处理之前，或者 acks=0
  → 可能丢，不会重复

At least once（至少一次）
  业务处理成功后再提交 offset，acks=all
  → 不会丢，可能重复
  → **Kafka 的默认语义**

Exactly once（恰好一次）
  通过事务 + 幂等 + 消费端过滤实现
  → 不丢不重（有条件）
```

## 13.2 幂等生产者

```properties
enable.idempotence=true
```

**它解决的是“生产者重试导致的重复”：**

```text
问题：
  生产者发送 msg1（sequence=0）
  → broker 写入成功
  → 响应在网络中丢失
  → 生产者超时，重试 msg1（sequence=0）
  → broker 又写一次 → 消息重复

解决：
  每个生产者有唯一的 PID（Producer ID）
  每条消息有 (PID, partition, sequence)
  broker 记录每个 (PID, partition) 的最大 sequence

  broker 收到 sequence=0（已处理过）
  → 返回成功，但不再写入
  → 幂等
```

### 幂等性的边界

```text
✓ 同一个生产者会话内
✓ 同一个分区
✓ 重试导致的重复

✗ 生产者重启（PID 变了）
✗ 跨分区（不同分区独立计数）
✗ 业务逻辑自己产生重复（比如发了两次不同的消息内容相同）
```

**序列号回收**：如果生产者长时间（`transaction.timeout.ms`）无消息，PID 会被回收，重建后计数归零。这时如果还有旧消息在途，可能被误认为新消息。

## 13.3 事务：跨分区、跨 topic 的原子写

```java
Properties props = new Properties();
props.put("bootstrap.servers", "localhost:9092");
props.put("transactional.id", "order-tx-1");        // 必须唯一且稳定
props.put("enable.idempotence", "true");
props.put("acks", "all");

KafkaProducer<String, String> producer = new KafkaProducer<>(props);
producer.initTransactions();                         // 必须调用

try {
    producer.beginTransaction();
    producer.send(new ProducerRecord<>("orders", key, orderJson));
    producer.send(new ProducerRecord<>("order-events", key, eventJson));
    producer.send(new ProducerRecord<>("inventory", key, deductJson));
    producer.commitTransaction();                    // 三条要么全成功，要么全失败
} catch (Exception e) {
    producer.abortTransaction();
    throw e;
}
```

### 事务的实现机制

```text
① 事务协调器（Transaction Coordinator）
   broker 上的一个组件，管理事务状态
   由 transactional.id 的哈希决定在哪个 broker 上

② 事务日志（__transaction_state）
   记录每个事务的状态：Ongoing / PrepareCommit / CompleteCommit / Abort

③ 控制消息（Control Record）
   写入每个涉及的分区，标记"这个事务提交/中止了"

④ 消费者的 isolation.level
   read_uncommitted：读到控制消息之前的所有消息（包括未提交的）
   read_committed：只读到已提交的，遇到未提交的跳过
```

### 消费者的配合

```properties
isolation.level=read_committed
```

**没有这一项，事务等于没做**——消费者会读到未提交的消息。

```text
读 read_committed 时，消费者的实际行为：
① 正常读数据
② 遇到控制消息（COMMIT / ABORT）
   - COMMIT：之前读到的消息确认有效
   - ABORT：之前读到的消息作废（但已经返回给应用了！）

⚠️ 关键：消费者会"先读到再作废"
   Kafka 的做法是：consumer 只在能读到所有 leader 的 LSO（Last Stable Offset）以内
   LSO = 所有未完成事务的最小 offset
   → 未完成事务之前的消息才能读
```

```text
举例：
  offset 100: 事务 A 的第一条（进行中）
  offset 101: 事务 B 的第一条（已提交）
  offset 102: 事务 A 的第二条

  LSO = 100（事务 A 还没完成）
  消费者只能读到 0..99
  101 和 102 都读不到（即使 101 的事务已提交）
```

**这就是事务的代价：一个慢事务会阻塞它之后的所有消息的读取。**

```properties
transaction.max.timeout.ms=900000     # 事务最大时长，15 分钟
transaction.timeout.ms=60000          # 生产者端，必须 ≤ 上面的值
```

**如果事务超时（15 分钟），coordinator 会强制 abort**，之后的消息才能被读。这也意味着：**长时间运行的事务会造成消费延迟**。

## 13.4 Exactly-Once 的真实边界

### 场景一：Kafka → Kafka（流处理）

```text
Kafka Streams / Flink 的 exactly-once：

读 A topic → 处理 → 写 B topic
通过事务把"消费 offset 的提交"和"写 B 的消息"绑定在一起
→ 要么都成功（offset 提交 + 消息写入）
→ 要么都失败（offset 不提交 + 消息不写入）
→ 下次重来，因为事务回滚了，不会重复

这个场景 exactly-once 是成立的
```

### 场景二：Kafka → 数据库

```text
读 Kafka → 写 MySQL

问题：
  ① 写 MySQL 成功
  ② 提交 offset 失败（网络问题 / 消费者崩溃）
  ③ 重启后重新消费这条消息
  ④ 又写了一次 MySQL → **重复**

Kafka 的事务管不了 MySQL。
→ 必须有业务幂等
```

**业务幂等的三种实现**：

```sql
-- ① 唯一键（最简单，最推荐）
CREATE TABLE orders (
  id BIGINT PRIMARY KEY,
  msg_id VARCHAR(64) NOT NULL,
  ...
  UNIQUE KEY uk_msg_id (msg_id)
);
-- 插入重复时抛异常，捕获后跳过

-- ② 状态机（只允许特定状态转换）
UPDATE orders SET status='paid' WHERE id=? AND status='pending';
-- 影响行数 = 0 说明已处理过

-- ③ 去重表
INSERT INTO processed_msgs (msg_id, processed_at) VALUES (?, NOW());
-- 主键冲突说明重复
```

### 场景三：Kafka 事务 + 外部副作用

```text
读 Kafka → 发 HTTP 请求（扣款）→ 提交 offset

如果事务回滚：
  offset 不提交 → 下次重新处理
  但 HTTP 请求已经发出去了 → 钱已经扣了

→ **事务无法回滚外部副作用**
→ 必须用业务补偿（对账、退款）或者让下游提供幂等接口
```

**这就是“exactly-once 只在两端都支持事务时成立”的含义。**

## 13.5 事务的常见错误

### 错误一：transactional.id 不唯一

```properties
transactional.id=order-tx
```

```text
10 个生产者实例都用同一个 transactional.id
→ 后来的实例会"fence"（围栏）掉前面的
→ 前面的实例所有写操作都被拒绝
→ ProducerFencedException
```

```java
// 错误日志
org.apache.kafka.common.errors.ProducerFencedException:
  Producer with transactionalId 'order-tx' and producerId 12345
  has been fenced by a newer producer with the same transactionalId
```

**正确做法**：

```properties
# 每个实例唯一
transactional.id=order-tx-${POD_NAME}

# 或者用有语义的值
transactional.id=order-tx-shard-0
```

**但注意**：`transactional.id` 要**稳定**。如果每次重启都换新 ID，旧事务的清理会滞后。

### 错误二：忘了 initTransactions

```java
producer.initTransactions();      // 这一行必须有
producer.beginTransaction();
```

**不调用的后果**：第一次 `beginTransaction` 会抛 `IllegalStateException`。

### 错误三：在事务里做非幂等操作

```java
producer.beginTransaction();
producer.send(record1);
int count = redis.incr("counter");    // ← 这不是事务的一部分！
producer.commitTransaction();
// 如果事务 abort，redis 的 incr 不会回滚
```

### 错误四：事务太长

```text
一个事务处理 10 万条消息，耗时 8 分钟

后果：
① LSO 卡住 → 之后的所有消息都读不到
② 消费者 lag 暴涨
③ 如果超过 transaction.max.timeout.ms → 强制 abort
④ 生产者的 buffer 被占满 → 后续发送阻塞
```

**事务的大小应该控制在“几秒内完成”**，通常是一批 100–1000 条消息。

## 13.6 什么时候该用事务

| 场景 | 需要事务吗 | 替代方案 |
|---|---|---|
| 单 topic 单分区，只是别重复 | 不需要 | 幂等生产者 |
| 多条消息要么全写要么全不写（同 topic 不同分区） | **需要** | — |
| 消费 A 写 B，要求不重不丢 | **需要** | 业务幂等 |
| 写 Kafka + 写数据库 | 事务无用 | **业务幂等 / 本地消息表** |
| 日志/埋点，重复无所谓 | 不需要 | 关掉幂等换性能 |

### 本地消息表（事务性消息的经典解法）

```sql
-- 业务表和消息表在同一个数据库事务里
BEGIN;
INSERT INTO orders (id, ...) VALUES (1, ...);
INSERT INTO outbox (msg_id, topic, payload, status) VALUES ('m1', 'orders', '...', 'pending');
COMMIT;

-- 另一个进程轮询 outbox，发送到 Kafka，成功后标记 sent
-- 如果发送失败，重试（可能重复，但消费者幂等）
```

```text
优点：
  ✓ 不依赖 Kafka 事务
  ✓ 数据库事务保证"业务数据 + 消息"的原子性
  ✓ 实现简单，容易理解

缺点：
  ✗ 多一次数据库写入
  ✗ 有一个轮询进程（或者用 CDC）
  ✗ 消息发送有延迟（轮询间隔）
```

**这是绝大多数业务系统在用的方案**，因为不需要 Kafka 事务，也不需要业务改造成 exactly-once。

## 13.7 事务的性能代价

```text
① 生产者端
   - 每个事务要发 begin/commit 请求（2 次额外往返）
   - 事务协调器要写 __transaction_state（3 副本）
   - 实测：事务模式比非事务模式吞吐低 20–40%

② 消费者端
   - read_committed 要跟踪 LSO
   - 遇到进行中的事务要缓冲（fetch 的结果可能为空）
   - 实测：read_committed 比 read_uncommitted 吞吐低 5–15%

③ 存储
   - 每个分区多写控制消息（每个事务 1 条）
   - __transaction_state 有额外存储
```

**所以：不需要 exactly-once 的场景不要开事务。**

::: tip 一句话记住
Kafka 的 exactly-once 只在**“生产者也支持事务”**时成立。
一旦涉及数据库或 HTTP 调用，就回到 **“至少一次 + 业务幂等”**——这不是退步，这是现实。
:::

::: warn 小心踩坑
- **`isolation.level` 不设 `read_committed`，事务等于没做**，消费者照样读未提交消息。
- **`transactional.id` 不唯一会 fencing**，多实例部署必须加唯一后缀。
- **长事务会卡住 LSO**，之后的消息全部读不到，lag 暴涨。
- **事务不覆盖外部副作用**（HTTP、Redis、数据库），必须业务补偿。
- **`transaction.timeout.ms` 必须 ≤ `transaction.max.timeout.ms`**，否则启动就报错。
:::

::: note 补充说明
Kafka 3.0 之后事务的性能有明显改善（KIP-447 改进了 LSO 的计算方式，减少了对未完成事务的阻塞）。但基础代价仍然存在：事务协调器的写入、控制消息的存储。评估是否开启时，用真实业务压测，不要看官方 benchmark。
:::

::: do 动手试试
观察一次事务提交与回滚：

```bash
# 1. 创建 topic，开 read_committed 和 read_uncommitted 两个消费者
kafka-topics.sh --bootstrap-server localhost:9092 --create --topic tx-test \
  --partitions 1 --replication-factor 1

# 终端 A：读未提交
kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic tx-test --isolation-level read_uncommitted --from-beginning

# 终端 B：读已提交
kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic tx-test --isolation-level read_committed --from-beginning

# 2. 用 Java 客户端写一个事务：发送 3 条，然后 abort
#    观察 A 能看到 3 条，B 看不到任何东西

# 3. 再写一个事务：发送 3 条，commit
#    观察 B 也能看到 3 条了

# 4. 看事务日志
kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic __transaction_state --from-beginning --property print.key=true
```
:::
