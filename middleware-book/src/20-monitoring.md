<!-- part: 六、生产化 -->

# 第 20 章　监控：哪些指标真的有用

> 中间件的监控指标有几百个，但真正能提前发现故障的不超过十个。这一章只讲这些，以及为什么其他指标可以不管。

## 19.1 判断“有用”的标准

```text
一个指标有用，需要同时满足：
① 它变化时，业务会受影响（有因果）
② 它变化得比业务指标早（有提前量）
③ 它的正常范围是明确的（可设阈值）
④ 它变化时你有明确的动作（可处置）

四项缺一，这个指标就只是"看着安心"
```

**例：`used_memory` 不满足 ② 和 ④**

```text
内存从 60% 涨到 80%，业务毫无影响（还没到 maxmemory）
你不知道该不该处理（可能是正常增长）
→ 有用的是 evicted_keys（一涨就是已经在丢数据）和 used_memory / maxmemory 的剩余时间
```

## 19.2 Redis：六个指标

### 指标一：evicted_keys（淘汰速率）

```promql
rate(redis_evicted_keys_total[5m]) > 0
```

```text
为什么最重要：
  > 0 说明 Redis 已经在"丢数据换内存"
  此时命中率会跌，数据库压力会涨
  → 这是"雪崩"的第一块多米诺

处理：
  立刻找大 key、确认 TTL 是否合理、准备扩容
```

### 指标二：命中率

```promql
sum(rate(redis_keyspace_hits_total[5m]))
/ (sum(rate(redis_keyspace_hits_total[5m])) + sum(rate(redis_keyspace_misses_total[5m])))
< 0.9
```

```text
正常：> 0.95（视业务）
降了说明：热数据被淘汰、或缓存穿透
注意：命中率要看绝对值，不同业务基线不同
     更要看"环比下降"（跌 10% 就是异常）
```

### 指标三：内存剩余时间

```promql
# 按最近 1 小时的增长速率外推
(redis_memory_max_bytes - redis_memory_used_bytes)
/ (deriv(redis_memory_used_bytes[1h]) > 0 or 1)
< 86400 * 3
```

```text
比"内存使用率 85%"有用得多
因为它回答的是"还有几天"，而不是"现在多少"

例：内存使用率 70% 但每天涨 8% → 还有 4 天
   内存使用率 90% 但很平稳 → 不需要处理
```

### 指标四：阻塞的客户端

```promql
redis_blocked_clients > 50
```

```text
blocked_clients 是执行了 BLPOP / BRPOP / WAIT 等阻塞命令的客户端数

突然升高说明：
① 业务在用阻塞队列，但生产者没投递
② 或者有大量 WAIT 命令（主从同步在等）

持续升高 = 有队列消费不掉
```

### 指标五：fork 耗时

```promql
redis_latest_fork_usec > 200000      # 200ms
```

```text
fork 耗时直接对应 BGSAVE 期间的请求延迟尖峰
大内存实例（32GB+）通常会到 100–200ms
超过 500ms 说明必须处理：
  → 关 THP
  → 降低 save 频率
  → 拆分实例
```

### 指标六：慢日志

```promql
rate(redis_slowlog_length[5m]) > 0
```

```text
slowlog 长度在增长 = 有慢命令在执行
这一条能直接对应到"请求变慢"的根因

注意：slowlog-log-slower-than 默认 10ms，可能太宽松
      建议设 5ms
```

### 六个指标的 Grafana 布局

```text
┌──────────────┬──────────────┬──────────────┐
│ 淘汰速率      │ 命中率        │ 内存剩余天数  │
│ (应该 0)      │ (应该 > 95%)  │ (应该 > 7天) │
├──────────────┼──────────────┼──────────────┤
│ 阻塞客户端    │ fork 耗时     │ 慢日志增长    │
│ (应该 0)      │ (< 100ms)    │ (应该 0)     │
└──────────────┴──────────────┴──────────────┘
下方：连接数、QPS、网络出入、碎片率
```

## 19.3 Kafka：五个指标

### 指标一：UnderReplicatedPartitions

```promql
kafka_server_replicamanager_underreplicatedpartitions > 0
```

```text
> 0 说明有分区的 ISR 少于副本数
持续 > 0 = 副本同步不上（网络、磁盘、broker 负载）

这是"数据冗余正在减少"的最直接信号
```

### 指标二：分区无 leader

```promql
kafka_controller_kafkacontroller_offlinepartitionscount > 0
```

```text
> 0 = 有分区完全不可用（读写都不行）
这是最高优先级告警

常见原因：所有 ISR 副本的 broker 都挂了
```

### 指标三：请求队列长度

```promql
kafka_network_requestchannel_requestqueuesize > 100
```

```text
> 100 且持续 = broker 处理不过来
原因：
  - num.io.threads 不够
  - 磁盘慢
  - 某个大请求阻塞了

这一条比 CPU 使用率更能反映"Kafka 忙不忙"
```

### 指标四：ISR 收缩速率

```promql
rate(kafka_server_replicamanager_isrshrinks_total[5m]) > 0.1
```

```text
ISR 收缩 = 有副本被踢出同步集合
频繁收缩说明副本在"边缘状态"（一会儿追上、一会儿落后）

这是比 UnderReplicatedPartitions 更早期的信号
```

### 指标五：消费 lag（按组）

```promql
# 用 kafka_exporter 或 kminion
sum(kafka_consumergroup_lag) by (consumergroup) > 100000

# 更好的：按"预计消化时间"
sum(kafka_consumergroup_lag) by (consumergroup)
/ (sum(rate(kafka_consumergroup_current_offset[5m])) by (consumergroup) + 1)
> 1800          # 超过 30 分钟才能消化完
```

```text
lag 的绝对值阈值很难定（不同业务量级差很多）
用"消化时间"就统一了：不管是 100 万还是 100 条，
30 分钟消化不完就要看

这个写法还有一个好处：如果消费完全停止（rate=0），
lag / 1 = lag，直接报超大值
```

### 一个必须加的指标：磁盘剩余

```promql
(kafka_log_log_size / node_filesystem_size_bytes) > 0.85
# 或者直接
node_filesystem_avail_bytes{mountpoint="/var/lib/kafka"} < 50e9
```

```text
Kafka 磁盘满是最常见的故障之一
而且从"满"到"broker 挂掉"只有几分钟
必须有绝对值的告警（不是百分比）
```

## 19.4 Elasticsearch：四个指标

### 指标一：集群状态

```promql
elasticsearch_cluster_health_status{color="red"} == 1
elasticsearch_cluster_health_status{color="yellow"} == 1
```

```text
red：有主分片未分配 → 部分数据不可读 → P1
yellow：副本未分配 → 可用但无冗余 → P2（持续超过 1 小时要处理）
```

### 指标二：未分配分片

```promql
elasticsearch_cluster_health_unassigned_shards > 0
```

```text
> 0 时用 _cluster/allocation/explain 查原因
常见：磁盘水位、分片数上限、节点属性不匹配
```

### 指标三：JVM 老年代使用率

```promql
elasticsearch_jvm_memory_used_bytes{area="heap"}
/ elasticsearch_jvm_memory_max_bytes{area="heap"} > 0.85
```

```text
> 85% 后 Full GC 会开始频繁
> 90% 随时可能 OOM 或长时间 GC

注意：要看"老年代"而不是整个堆
     年轻代经常到 80% 是正常的
```

### 指标四：线程池拒绝

```promql
rate(elasticsearch_thread_pool_rejected_count{type="search"}[5m]) > 0
rate(elasticsearch_thread_pool_rejected_count{type="write"}[5m]) > 0
```

```text
rejected > 0 = 有请求被拒绝（返回 429）
search 拒绝 = 查询太多或太慢
write 拒绝 = 写入太快，队列满了

这是"ES 过载"的最直接指标
```

### 加一条：慢查询

```bash
# 开启慢查询日志（必须开，否则只能靠猜）
PUT /_all/_settings
{
  "index.search.slowlog.threshold.query.warn": "2s",
  "index.search.slowlog.threshold.query.info": "500ms",
  "index.search.slowlog.threshold.fetch.warn": "1s"
}
```

## 19.5 三个"看着有用其实没用"的指标

### 无用指标一：CPU 使用率

```text
Redis CPU 90% 可能是正常的（单线程跑满一个核，8 核机器只到 12.5%）
Redis CPU 12% 可能是致命的（单线程跑满了，其他核闲着）

→ 要看单核饱和，不是整体使用率
```

```promql
# 正确：Redis 的主线程 CPU（用 redis_exporter 的指标）
rate(redis_cpu_sys_seconds_total[5m]) + rate(redis_cpu_user_seconds_total[5m])
> 1.0      # 单核饱和
```

### 无用指标二：内存使用率（单独看）

```text
Redis 内存 90% 但没淘汰 → 也许完全正常
Redis 内存 60% 但碎片率 2.5 → 实际占用了 150% 的物理内存

→ 要看 used_memory / maxmemory（不是 rss / 物理内存）
  还要看 mem_fragmentation_ratio
```

### 无用指标三：消息数总量

```text
Kafka 有 1000 万条消息积压，但消费速率也是 100 万/秒
→ 10 秒就消化完，不是问题

Kafka 有 1 万条消息积压，但消费速率 1 条/秒
→ 要 3 小时，是大问题

→ 要看 lag 和消费速率的比值（消化时间）
```

## 19.6 告警分级

```text
P0（立刻处理，可能影响业务）
  - Redis evicted_keys 增长 + 命中率跌破基线
  - Kafka 分区无 leader
  - ES 集群 red
  - 任何中间件进程不可达
  - 任何中间件磁盘 > 95%

P1（1 小时内处理）
  - Redis 内存剩余 < 3 天
  - Kafka UnderReplicatedPartitions 持续 > 0 超过 5 分钟
  - ES yellow 持续 > 1 小时
  - 消费 lag 消化时间 > 30 分钟
  - 慢查询突增

P2（当天处理）
  - Redis 碎片率 > 1.5
  - Kafka ISR 收缩频繁
  - ES 线程池有少量拒绝
  - 连接数接近上限

P3（周报级别）
  - 容量增长趋势
  - 慢查询 Top 10
  - 副本分布均衡度
```

**告警设计的三条原则**：

```text
① 每条告警都要有"处置动作"写在告警内容里
   否则值班的人看到告警不知道做什么

② 每条告警都要能"自愈或人工关闭"
   不能自愈又没有关闭条件的告警会变成噪音

③ 告警数量要控制
   一个团队一天超过 20 条告警，就会开始忽略
```

## 19.7 监控部署清单

```text
Redis：
  □ redis_exporter（每实例一个）
  □ 采集 info 全量 + slowlog
  □ 大盘：QPS、命中率、内存、连接、淘汰、fork

Kafka：
  □ kafka_exporter 或 kminion（后者指标更全）
  □ JMX exporter（如果需要细粒度）
  □ 大盘：broker 状态、URP、请求队列、lag、磁盘

ES：
  □ elasticsearch_exporter
  □ 或者用 metricbeat 的 ES module
  □ 大盘：cluster health、分片、堆、线程池、索引大小

RabbitMQ：
  □ rabbitmq_prometheus 插件（官方，3.8+）
  □ 大盘：队列深度、消费者数、消息速率、内存/磁盘水位
```

::: tip 一句话记住
**有用指标的四条标准：有因果、有提前量、有正常范围、有处置动作。**
Redis 记住 `evicted_keys` 和“内存剩余天数”，Kafka 记住 `URP` 和“消化时间”，ES 记住 `red/yellow` 和“线程池拒绝”。
其他的都是辅助。
:::

::: warn 小心踩坑
- **Redis 的 CPU 使用率不能看整体**，要看单核饱和。
- **lag 的绝对值没意义**，要看消化时间。
- **ES 的 yellow 不是小事**，持续 yellow 意味着没有冗余，下一个节点挂就是 red。
- **告警没有处置动作 = 噪音**，一周后团队就会全部静音。
- **`evicted_keys > 0` 是最性的信号**，比内存使用率早得多。
:::

::: note 补充说明
中间件的监控有一个共同的坑：exporter 本身的采集开销。`redis_exporter` 每次采集会执行 `INFO`（很快）和 `CONFIG GET`（也快），但如果开了 `--check-single-keys` 或者采集大 key 的信息，开销会非常大。Kafka 的 JMX exporter 在分区数上万时有明显的 CPU 开销。采集间隔不要低于 15 秒。
:::

::: do 动手试试
给你现在的监控加一条“消化时间”告警：

```promql
# 消费组消化时间（秒）
sum by (consumergroup) (kafka_consumergroup_lag)
/
clamp_min(
  sum by (consumergroup) (rate(kafka_consumergroup_current_offset[10m])),
  0.001
)
> 1800
```

然后在 Grafana 上加一个排行面板，按消化时间排序，一眼看到哪个组最危险。

再试试把 Redis 的内存告警从“使用率”改成“剩余天数”：

```promql
# 剩余天数（负值表示已经满了）
clamp_min(
  (redis_memory_max_bytes - redis_memory_used_bytes)
  / clamp_min(deriv(redis_memory_used_bytes[6h]), 1)
  / 86400,
  -1
)
< 3
```
:::
