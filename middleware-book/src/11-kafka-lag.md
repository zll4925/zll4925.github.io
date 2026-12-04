<!-- part: 三、Kafka -->

# 第 11 章　积压排查：从“lag 100 万”到“找到那一行代码”

> 消费积压是最常见的 Kafka 问题，也是最容易越修越糟的——因为大多数人的第一反应是“加消费者”，而加消费者在分区数固定时毫无用处。

## 11.1 先分清：是消费不动，还是生产太快

```bash
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group order-consumer
```

```text
GROUP           TOPIC   PARTITION  CURRENT-OFFSET  LOG-END-OFFSET  LAG     CONSUMER-ID
order-consumer  orders  0          1000000         1250000         250000  consumer-1-xxx
order-consumer  orders  1          999000          1240000         251000  consumer-2-xxx
order-consumer  orders  2          1001000         1252000         251000  consumer-3-xxx
```

**`LAG = LOG-END-OFFSET - CURRENT-OFFSET`**

### 三个关键判断

```text
① lag 是均匀分布的，还是集中在某些分区？
   均匀 → 整体消费能力不足
   集中 → 单个分区有热点（某个 key 的消息特别多）

② 连续采样，lag 曲线是什么形状？
   直线上升 → 生产 > 消费
   平稳高位 → 生产 = 消费，但积压没消化
   缓慢下降 → 正在消化，只是慢
   阶梯跳涨 → rebalance

③ 消费者的 CPU、内存、下游延迟是多少？
   CPU 打满 → 消费者处理能力到顶
   CPU 不高但慢 → 卡在下游（数据库、HTTP 调用）
```

### 一条命令做连续采样

```bash
#!/bin/bash
# /usr/local/bin/kafka-lag-watch.sh
GROUP=${1:-order-consumer}
INTERVAL=${2:-10}

while true; do
  out=$(kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
        --describe --group "$GROUP" 2>/dev/null | awk 'NR>1 && $6 ~ /^[0-9]+$/ {s+=$6; n++}')
  echo "$(date +%H:%M:%S)  lag=$out  partitions=$n"
  sleep "$INTERVAL"
done
```

## 11.2 消费速率计算

```text
消费速率 = Δoffset / Δt

# 两次采样偏移量
T1: CURRENT-OFFSET = 1000000
T2: CURRENT-OFFSET = 1100000  (60 秒后)

消费速率 = 100000 / 60 ≈ 1666 条/秒
剩余 lag = 250000
预计消化时间 = 250000 / (1666 - 生产速率)
```

**如果生产速率 > 消费速率，永远追不上。** 这是最需要先算清楚的。

```bash
# 生产速率（用 kafka-run-class 读 JMX，或者看 broker 的指标）
# kafka.server:type=BrokerTopicMetrics,name=MessagesInPerSec
# OneMinuteRate 就是当前速率
```

## 11.3 加消费者为什么不解决问题

```text
分区数 = 6，消费者数 = 6 → 每人 1 个分区
再加 4 个消费者 → 一共 10 个，但 6 个分区
→ 4 个消费者完全空闲，什么也不干
```

**所以加消费者之前，先确认 `消费者数 < 分区数`。**

```bash
# 看当前组有多少成员
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group order-consumer --members

# 看 topic 有多少分区
kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic orders | head -1
# Topic: orders  PartitionCount: 6  ReplicationFactor: 3
```

**如果消费者数已达到分区数**，只有两个选择：

```text
① 增加分区
   kafka-topics.sh --alter --partitions 12 --topic orders
   ⚠️ 会导致 key 重新映射，破坏"同 key 有序"
   ⚠️ 会触发 rebalance
   ⚠️ 已有的消息不会重新分布（只有新消息按新分区数分配）

② 提高单消费者的处理能力
   - 批量处理（一次处理 100 条而不是 1 条）
   - 异步化（把慢的 IO 放到线程池）
   - 减少每次处理的开销（连接复用、批量写库）
```

## 11.4 单消费者提速的五个手段

### 手段一：批量写数据库

```java
// 慢：逐条 insert，1000 条 = 1000 次网络往返
for (ConsumerRecord<String, String> r : records) {
    jdbc.update("INSERT INTO orders VALUES (?,?)", r.key(), r.value());
}

// 快：批量 insert，1000 条 = 1 次往返（或每 500 条一次）
List<Object[]> batch = records.stream()
    .map(r -> new Object[]{r.key(), r.value()})
    .collect(Collectors.toList());
jdbc.batchUpdate("INSERT INTO orders VALUES (?,?)", batch);
```

```properties
# 批量写的关键 JDBC 参数
rewriteBatchedStatements=true        # MySQL，把多条 INSERT 合并成一条
```

**实测差异**：1000 条单条 insert 约 2 秒，批量约 40 毫秒。**50 倍。**

### 手段二：异步化下游调用

```java
// 慢：同步调用第三方接口，每条 50ms
for (ConsumerRecord<String, String> r : records) {
    String result = httpClient.post(url, r.value());    // 50ms × 1000 = 50 秒
    save(result);
}

// 快：并发调用
ExecutorService pool = Executors.newFixedThreadPool(32);
List<CompletableFuture<String>> futures = records.stream()
    .map(r -> CompletableFuture.supplyAsync(() -> httpClient.post(url, r.value()), pool))
    .collect(Collectors.toList());
CompletableFuture.allOf(futures.toArray(new CompletableFuture[0])).join();
// 1000 条 / 32 并发 × 50ms ≈ 1.6 秒
```

**注意**：并发化之后，**提交 offset 的时机必须等所有异步任务完成**，否则会丢消息。

### 手段三：减少消息体积

```text
如果消息体是 100KB 的 JSON，反序列化本身就要 5ms
→ 换成 Protobuf / Avro，序列化开销降到 0.5ms
→ 或者压缩（gzip 后的 JSON）
```

### 手段四：跳过不必要的工作

```java
// 常见的浪费
① 每条消息都打一条 INFO 日志 → 改成批量打或 DEBUG
② 每条消息都查一次配置（Redis/DB）→ 缓存到本地
③ 每条消息都建一次 HTTP 连接 → 用连接池
④ 每条消息都做一次 JSON→Object 转换，只用其中两个字段
   → 用流式解析只取需要的字段
```

### 手段五：调整 poll 参数

```properties
fetch.min.bytes=1048576        # 一次至少拉 1MB，减少往返
fetch.max.wait.ms=500          # 最多等 500ms
max.partition.fetch.bytes=1048576
max.poll.records=500           # 一次 poll 处理 500 条
```

**`fetch.min.bytes` 从默认 1 调到 1MB，在低延迟场景会带来 500ms 的延迟，但吞吐能提升 2–3 倍。**

## 11.5 完整排查流程

```text
① 确认 lag 的真实性
   kafka-consumer-groups --describe 的 lag 有时不准（尤其是消费者刚重启）
   → 用 kafka-consumer-groups --describe --state 确认组是 Stable
   → 用 kafka-run-class kafka.tools.GetOffsetShell 直接读 offset 对比

② 判断趋势
   → 连续采样 5 分钟，看曲线形状

③ 判断瓶颈位置
   → 消费者 CPU / 内存
   → 下游（数据库连接池、HTTP 延迟）
   → 网络（消费者与 broker 之间的带宽）
   → 磁盘（如果消费者要写本地）

④ 判断分区分布
   → lag 是否集中在某几个分区
   → 如果是，检查这些分区的 key 分布

⑤ 判断 rebalance
   → 组成员数是否在变
   → NumGroupsPreparingRebalance 是否 > 0

⑥ 定位到具体代码
   → 打开消费者的 profile（async-profiler）
   → 或者加耗时打点
```

### 用 GetOffsetShell 精确读 offset

```bash
# 读 topic 的每个分区最新 offset
kafka-run-class.sh kafka.tools.GetOffsetShell \
  --bootstrap-server localhost:9092 --topic orders --time -1

# 读消费者组的提交 offset（用 admin client 或 kafka-consumer-groups）
kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
  --describe --group order-consumer --offsets
```

### 用 async-profiler 抓消费者火焰图

```bash
# 附加到消费者进程，采样 30 秒
./profiler.sh -d 30 -f /tmp/consumer-flame.html $(pgrep -f KafkaConsumerApp)

# 打开火焰图，找最宽的栈
# 常见热点：
#   - JSON 反序列化
#   - 数据库 execute
#   - 日志输出（log.info 里的字符串拼接）
#   - 正则匹配
```

**一个真实发现**：某消费者 CPU 打满但 lag 不降，火焰图显示 60% 时间在 `com.fasterxml.jackson.databind`。原因是有个字段是 1MB 的 base64 图片，每条消息都要反序列化成 `byte[]` 再转 `String` 再转 `byte[]`。改成流式处理后 CPU 降到 15%。

## 11.6 lag 归零之后

lag 归零不代表问题解决，还要看：

```text
① 消费者是否还在 rebalance
   → 如果还在，lag 会再次暴涨

② offset 提交是否正常
   → CURRENT-OFFSET 在增长吗

③ 有没有消息被跳过
   → 如果消费者抛异常但继续提交 offset，消息就丢了
   → 检查日志里的 ERROR，以及是否有"跳过 N 条"的记录

④ 下游是否被打爆
   → 积压消化期间消费速率是平时的 3–5 倍
   → 数据库、下游接口能不能扛

⑤ 有没有重复消费
   → at-least-once 语义下，积压消化时重试会增多
```

**第 ④ 点常被忽略**：某次积压后加消费者，消费速率从 2000/s 涨到 8000/s，直接把下游 MySQL 打挂——**积压消化是一次小型的压力测试**。

```properties
# 消化期限速
# 方法一：消费者侧 sleep
if (records.count() > 0) Thread.sleep(10);

# 方法二：用 pause/resume
if (consumer.metrics().get("records-consumed-rate").metricValue() > 5000) {
    consumer.pause(consumer.assignment());
    Thread.sleep(1000);
    consumer.resume(consumer.assignment());
}
```

## 11.7 一个完整的积压处理案例

### 背景

```text
topic：order-events，12 分区，消费者 12 个
日常：生产 3000/s，消费 3200/s，lag 稳定在 1000 左右
```

### 事故

```text
10:05  一次营销活动开始，生产涨到 12000/s
10:15  lag 从 1000 涨到 30 万
10:20  消费者 CPU 到 85%，无扩容
10:35  lag 到 120 万
10:40  运维加了 6 个消费者（12 → 18）
       → 6 个空闲，lag 继续涨
11:00  人工介入
```

### 处理

```text
① 先确认生产速率的持续性
   活动持续到 12:00，之后回落到 3000/s
   → 单靠消化，等 12:00 后 lag 会自己降下来
   → 但 11:00-12:00 期间，lag 还会涨到 300 万

② 判断消费者瓶颈
   CPU 85% 但不是 100%
   下游 MySQL 的 QPS 到 6000，连接池 200 打满
   → 瓶颈在下游数据库，不在消费者

③ 提速（同步进行）
   - 把逐条 insert 改成批量（rewriteBatchedStatements=true）
   - 把同步的"发通知"改成异步（丢到另一条队列）
   → 单分区消费速率从 267/s 提到 700/s
   → 总消费速率 3200 → 8400

④ 限速保护下游
   - 批量大小 100（原来 500），减少单次事务大小
   - 数据库连接池从 200 提到 300（配合前面削峰）

⑤ 结果
   11:15  消费速率稳定 8400/s
   11:40  lag 从 300 万降到 50 万
   12:10  lag 归零
   12:20  活动结束，生产回落到 3000/s
```

### 复盘要点

```text
① 加消费者无效是因为分区数已满
   → 应该先看 PartitionCount

② 真正的瓶颈在下游数据库，不在 Kafka
   → 加消费者只会让数据库更惨

③ 批量写是最高性价比的优化
   → 50 倍提升，代码改动最小

④ 积压消化期要限速
   → 否则会把下游打挂

⑤ 缺少预警
   → lag 告警阈值是 100 万，太晚
   → 应该按"预计消化时间"告警：lag / 消费速率 > 30 分钟
```

::: tip 一句话记住
**加消费者之前先看分区数，看分区数之前先算消费速率。**
积压不是 Kafka 的问题，是"生产速率 > 消费速率"的数学问题。
:::

::: warn 小心踩坑
- **消费者数 > 分区数时，多余的消费者完全空闲**，加再多也没用。
- **`kafka-consumer-groups --describe` 的 lag 在 rebalance 期间不准**，要用 `--state` 确认组是 Stable。
- **异步化下游后必须等所有任务完成再提交 offset**，否则丢消息。
- **积压消化期是一次压力测试**，要限速，否则打挂下游。
- **增加分区会破坏 key 有序性**，有顺序要求的 topic 要谨慎。
:::

::: note 补充说明
Kafka 3.x 的 `kafka-consumer-groups.sh --describe` 输出里，如果某个消费者的 `CONSUMER-ID` 是 `-`，说明这个分区当前没有消费者（可能是消费者刚离开或还没分配）。这时 lag 数字是"当前提交 offset 到最新 offset 的差"，不代表"正在被消费"。判断积压要看有 ID 的分区的 lag 总和。
:::

::: do 动手试试
做一个"分区数限制"的验证实验：

```bash
# 1. 创建 2 分区的 topic
kafka-topics.sh --bootstrap-server localhost:9092 --create --topic lag-test \
  --partitions 2 --replication-factor 1

# 2. 灌入 10 万条消息
seq 1 100000 | kafka-console-producer.sh --bootstrap-server localhost:9092 --topic lag-test

# 3. 起 4 个消费者（同一组）
for i in 1 2 3 4; do
  kafka-console-consumer.sh --bootstrap-server localhost:9092 \
    --topic lag-test --group lag-g --consumer-property group.instance.id=c$i &
done

# 4. 看成员和分配
kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
  --describe --group lag-g --members --verbose
# 会看到：只有 2 个成员分到分区，另外 2 个分区列表为空

# 5. 增加分区到 4
kafka-topics.sh --bootstrap-server localhost:9092 --alter --topic lag-test --partitions 4

# 6. 观察 rebalance 后 4 个消费者都分到了分区
```
:::
