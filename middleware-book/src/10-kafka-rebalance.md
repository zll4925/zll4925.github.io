<!-- part: 三、Kafka -->

# 第 10 章　Rebalance：消费者组的重新洗牌

> Kafka 运维里最难处理的问题，八成和 rebalance 有关。而 rebalance 的本质很简单：**消费者组的成员或订阅关系变了，所有消费者停下来重新分配分区。**

## 10.1 什么时候会 rebalance

```text
① 新消费者加入组
② 消费者主动离开（close() / 进程退出）
③ 消费者被认为已死
   - 超过 session.timeout.ms 没发心跳
   - 超过 max.poll.interval.ms 没 poll
④ 订阅的 topic 数变化（正则订阅时）
⑤ 分区数增加
⑥ 消费者订阅了不存在的 topic（先报错，后来 topic 出现了）
```

**其中最容易被忽略的是第 ③ 项的第二条：`max.poll.interval.ms`。**

```text
心跳是由后台线程发的（heartbeat.thread）
poll 是由业务线程调用的

如果业务线程卡在一条消息的处理上（比如调用第三方接口超时 5 分钟）
→ 心跳线程还在正常发心跳，session 不会超时
→ 但 coordinator 发现这个消费者长时间没 poll
→ 判定为"卡住了"，踢出组 → rebalance
```

**这个设计的用意**：心跳正常但 poll 不动，说明消费者"活着但不干活"，应该把分区交给别人。

## 10.2 三种 rebalance 协议

### 协议一：Eager（Stop-the-World）

```text
所有消费者：
  ① 收到 rebalance 通知
  ② **立刻放弃所有分区**（包括还在处理的）
  ③ 等待新分配
  ④ 拿到新分区，继续消费

整个过程：
  ┌──── 全体暂停 ────┐
  │  Revoke all      │
  │  Rejoin group    │
  │  Assign          │
  └──────────────────┘
```

**问题**：消费者数量多时，这个过程要几十秒到几分钟。期间整个 consumer group 完全停止消费。

### 协议二：Cooperative（增量式，2.4+）

```text
所有消费者：
  ① 收到 rebalance 通知
  ② 只放弃**需要交出的**分区（保留自己继续用的）
  ③ 重新加入组
  ④ 拿到新增的分区，继续消费

好处：
  - 单个消费者只暂停自己需要交出的分区
  - 未受影响的分区继续消费，不会全局停顿
```

```properties
# 消费者配置
partition.assignment.strategy=org.apache.kafka.clients.consumer.CooperativeStickyAssignor
```

**必须所有消费者都用 Cooperative 才能生效**（混用会退回 Eager）。

### 协议三：Static Membership（2.3+）

```text
问题：消费者重启（比如滚动发布）会被认为"离开组" → rebalance
解决：给每个消费者一个固定的 group.instance.id
      重启后带着同一个 ID 回来，coordinator 认出它
      → 在 session.timeout.ms 内回来，不触发 rebalance
```

```properties
group.instance.id=consumer-pod-0
session.timeout.ms=30000
```

**Static Membership 是滚动发布的救星**：

```text
无 static membership：
  10 个消费者滚动重启 → 10 次 rebalance
  每次 30 秒 → 5 分钟不可用

有 static membership：
  10 个消费者滚动重启 → 0 次 rebalance（只要每个都在 30 秒内回来）
  期间分区暂时无人消费，回来后接着消费
```

### 协议四：KIP-848（3.7+，新一代协议）

```text
核心改动：把"分配决策"从消费者移到 broker（Group Coordinator）
  → 消费者不再需要全组同步"谁分到哪些分区"
  → 增量分配在服务端完成，通知到消费者

效果：
  - 消费者数从几十到上千，rebalance 时间几乎不变
  - 减少全组通信
```

```properties
# broker 端
group.coordinator.rebalance.protocols=classic,consumer

# 消费者端
group.protocol=consumer
```

**注意**：这是 3.7 的新特性，生产环境用之前要确认客户端版本和稳定性。

## 10.3 分区分配策略

```properties
partition.assignment.strategy=RangeAssignor,RoundRobinAssignor,StickyAssignor,CooperativeStickyAssignor
```

| 策略 | 原理 | 问题 |
|---|---|---|
| `RangeAssignor` | topic 的分区按范围均分给消费者 | 多 topic 时第一个消费者总是多分 |
| `RoundRobinAssignor` | 所有分区轮询分配 | 订阅不同 topic 时分配不均 |
| `StickyAssignor` | 尽量均匀 + 尽量保持上次分配 | 还是有 Stop-the-World |
| `CooperativeStickyAssignor` | 同上 + 增量 revoke | **推荐** |

### RangeAssignor 的问题

```text
2 个 topic（orders 3 分区、payments 3 分区），2 个消费者

RangeAssignor：
  consumer-1: orders-0, orders-1, payments-0, payments-1     ← 4 个
  consumer-2: orders-2, payments-2                            ← 2 个

RoundRobinAssignor：
  consumer-1: orders-0, orders-2, payments-1
  consumer-2: orders-1, payments-0, payments-2
  （均匀）
```

**这是 Kafka 默认策略从 Range 改为...其实默认还是 `[RangeAssignor, CooperativeStickyAssignor]`**（2.4+ 的默认值）。新版本建议显式配成 `CooperativeStickyAssignor`。

## 10.4 rebalance 的完整流程

```text
① 触发
   消费者加入/离开，或者 coordinator 检测到超时

② JoinGroup 请求
   所有消费者向 coordinator 发 JoinGroup
   coordinator 选出 group leader（第一个发请求的）

③ SyncGroup
   leader 计算分配方案（用 partition.assignment.strategy）
   把方案发给 coordinator
   coordinator 分发给所有成员

④ 消费者拿到分配，开始消费
```

**关键点：分配方案是消费者自己算的，不是 broker 算的**（KIP-848 之前）。所以：

```text
风险：如果 leader 消费者所在的机器性能差、或者它的 jar 包版本不一致
      → 它算出来的方案可能有问题（比如分区重叠）
      → 整个组消费异常
```

## 10.5 rebalance 风暴：一个真实的案例

### 现象

```text
14:00  运维做了一次滚动发布
14:02  监控报警：消费 lag 从 5 万暴涨到 200 万
14:05  rebalance 日志持续刷屏
14:20  lag 不再增长，但也不下降
14:35  人工介入
```

### 排查

```bash
# 1. 看消费者组状态
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group order-consumer
# 状态显示：PreparingRebalance，持续了十几分钟

# 2. 看组的详细信息
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group order-consumer --state
# 输出 group 状态、成员数、assignment

# 3. 看 broker 日志
grep -i 'rebalance' /var/log/kafka/server.log | tail -50
# 发现每 3-5 秒就有一次 rebalance 完成和新一轮开始

# 4. 看消费者的日志
grep -E 'JoinGroup|SyncGroup|Revoke|Heartbeat' app.log | tail -50
```

### 根因

```text
三个因素叠加：

① 消费者处理慢
   max.poll.interval.ms=300000（5 分钟），但一批 500 条、每条 800ms
   → 一批要 400 秒 → 超时 → 被踢出组 → rebalance

② 滚动发布期间有多个消费者同时上下线
   10 个实例滚动重启，一次有 2 个在重启
   → 每次重启都触发 rebalance

③ partition.assignment.strategy 用的是 Eager
   每次 rebalance 全员暂停
   → 暂停期间消费者的 poll 又超时 → 又触发 rebalance
   → 死循环
```

**这三个因素形成了正反馈：rebalance → 暂停 → poll 超时 → 被踢 → 又 rebalance。**

### 修复

```properties
# ① 缩批
max.poll.records=100                    # 500 → 100

# ② 延长 poll 间隔
max.poll.interval.ms=600000             # 5 分钟 → 10 分钟

# ③ 改用增量协议
partition.assignment.strategy=org.apache.kafka.clients.consumer.CooperativeStickyAssignor

# ④ 静态成员
group.instance.id=${HOSTNAME}           # 每个 Pod 唯一

# ⑤ 缩短 session 超时（让真正的死消费者快速被踢，而不是拖 45 秒）
session.timeout.ms=15000
heartbeat.interval.ms=3000              # session 的 1/3
```

改完后：

```text
滚动发布 → 0 次 rebalance（static membership 生效）
单批处理 → 80 秒 < 600 秒（不会超时）
即使触发 rebalance → 增量式，未受影响的分区不停
```

## 10.6 监控 rebalance

```promql
# ① 单位时间 rebalance 次数（正常应该接近 0）
rate(kafka_consumer_group_rebalance_total[10m]) > 0.01

# ② 消费者组成员数变化（频繁变化说明不稳定）
changes(kafka_consumer_group_members[10m]) > 2

# ③ 每个消费者的 lag
kafka_consumer_group_lag{group="order-consumer"} > 100000

# ④ max.poll.interval 相关的错误
increase(kafka_consumer_poll_interval_avg_ms[10m]) 
```

**JMX 指标**：

```text
kafka.consumer:type=consumer-metrics,client-id=*
  - poll-interval-avg
  - poll-interval-max
  - commit-latency-avg
  - last-poll-seconds-ago        ← 接近 max.poll.interval 就危险了

kafka.coordinator.group:type=GroupMetadataManager,group=*
  - NumGroups
  - NumGroupsPreparingRebalance         ← 这个 > 0 就是有问题
  - NumGroupsCompletingRebalance
  - NumGroupsStable
```

```bash
# 快速查看所有组的状态
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --list | while read g; do
  state=$(kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group "$g" --state 2>/dev/null | awk '{print $2}')
  [ "$state" != "Stable" ] && echo "$g -> $state"
done
```

## 10.7 消费 lag 与 rebalance 的关系

**lag 涨了不一定是 rebalance 的错，但 rebalance 一定会让 lag 涨。**

```text
lag 增长的三种情况：
─────────────────────────────────────────────
① 生产快了，消费没变
   lag 单调增长，消费速率稳定
   → 需要扩容消费者（但受分区数限制）

② 消费慢了（处理变慢、下游变慢）
   lag 增长，消费速率下降
   → 查下游、查消费者资源

③ 反复 rebalance
   lag 阶梯式跳涨，间隔和 rebalance 次数吻合
   → 修 rebalance 问题
```

**区分方法**：

```bash
# 连续采样，看 lag 曲线形状
for i in $(seq 1 30); do
  kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
    --describe --group order-consumer 2>/dev/null | \
    awk 'NR>1 {sum+=$6} END {print strftime("%H:%M:%S"), sum}'
  sleep 10
done
```

```text
曲线形状：
  直线上升           → ① 或 ②
  阶梯状（突然跳一块）→ ③
  锯齿状（涨了又降）  → 消费正常但有周期性积压
```

## 10.8 消费者数量与分区数

```text
铁律：同一时刻，一个分区只能被一个消费者消费
→ 消费者数 > 分区数时，多余的消费者空闲

例：3 分区，5 个消费者
  consumer-1: p0
  consumer-2: p1
  consumer-3: p2
  consumer-4: 空闲
  consumer-5: 空闲
```

**设计要点**：

```text
① 分区数 = 期望的最大并行度
   如果业务峰值需要 20 个消费者，就开 20 个分区

② 分区数只能增不能减
   kafka-topics.sh --alter --partitions 20
   ⚠️ 增加分区会改变 key 的分区映射 → 同一 key 的新消息可能去不同分区
   → 影响"同一 key 有序"的假设

③ 分区数增加也会触发 rebalance
   → 所以"突发扩容"不是好方案，要提前规划
```

**经验值**：

```text
单分区消费速率：1–10 MB/s（取决于处理逻辑）
分区数 = 峰值吞吐 / 单分区吞吐 × 1.5（留余量）

如果不确定，先估：
  业务 A：日 100 万消息，峰值 1000/s，每条 1KB → 1 MB/s
        → 1-2 个分区就够，但为了扩展性开 6 个
  业务 B：日 10 亿消息，峰值 50 万/s → 500 MB/s
        → 至少 50-100 个分区
```

::: tip 一句话记住
**Rebalance 的三大元凶：`max.poll.interval.ms` 超时、Eager 协议、无 static membership。**
三个一起改，滚动发布就能做到零 rebalance。
:::

::: warn 小心踩坑
- **心跳正常 ≠ 消费者健康**，`max.poll.interval.ms` 才是真正的判据。
- **CooperativeStickyAssignor 必须全员升级**，混用会退回 Eager。
- **增加分区会破坏 key 到分区的映射**，有序性假设要重新评估。
- **`session.timeout.ms` 太大会让真死的消费者拖 45 秒**，太长；太小会误判。
- **滚动发布前先确认 static membership 配好**，否则每次发布都是 rebalance 风暴。
:::

::: note 补充说明
Kafka 3.x 的一个改进：如果消费者组里所有成员都用 Cooperative 协议，且分组是空的（没有活跃成员），组会保持 `Empty` 状态一段时间（`group.initial.rebalance.delay.ms` 默认 3 秒）再触发首次 rebalance。这个延迟是为了避免“第一个消费者刚加入就开始分配，第二个加入又重分配”的浪费，但在快速扩缩容场景下会拖慢启动。
:::

::: do 动手试试
观察一次 rebalance 的完整过程：

```bash
# 1. 起一个 consumer group（2 个实例）
kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic orders --group test-g --property print.partition=true &

kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic orders --group test-g --property print.partition=true &

# 2. 看分配情况
kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
  --describe --group test-g --members --verbose

# 3. 再起第三个实例，观察 rebalance
kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic orders --group test-g --property print.partition=true &

# 4. 立刻再看分配（分区重新洗牌，前两个实例的分区有一部分给了第三个）

# 5. 换成 CooperativeStickyAssignor 重复实验，观察差异
#    需要用 Java 客户端，或者修改 console-consumer 的配置

# 6. 看 coordinator 的指标
kafka-run-class.sh kafka.tools.JmxTool \
  --object-name 'kafka.coordinator.group:type=GroupMetadataManager,group=test-g' \
  --jmx-url service:jmx:rmi:///jndi/rmi://localhost:9999/jmxrmi
```
:::
