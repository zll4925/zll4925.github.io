<!-- part: 七、收尾 -->

# 第 22 章　速查表

## 22.1 Redis 快速判断表

| 现象 | 第一检查 | 命令 |
|---|---|---|
| 内存不满但写入报错 | 是否 `noeviction` | `CONFIG GET maxmemory-policy` |
| 内存满了但没淘汰 | 策略是否 `volatile-*` 且 key 无 TTL | `INFO keyspace` 看 `expires` |
| 命中率暴跌 | 是否在淘汰 | `INFO stats \| grep evicted` |
| 延迟尖峰 | fork / 慢命令 / 淘汰 | `INFO stats \| grep fork`、`SLOWLOG GET` |
| 连接被拒 | maxclients | `INFO clients`、`INFO stats \| grep rejected` |
| 从库内存高于主库 | 从库不主动过期 | 对比 `INFO memory` 两边的 `used_memory` |
| 主从延迟大 | backlog 不足或网络 | `INFO replication` 看 offset 差 |
| 切换失败 | 哨兵配置不一致 | `SENTINEL master mymaster` 逐台对比 |
| CROSSSLOT | 跨槽操作 | 加 hash tag `{user:1}:x` |
| 保存失败 | 磁盘满或权限 | `INFO persistence \| grep rdb_last_bgsave_status` |

## 22.2 Redis 关键配置

```conf
# 内存
maxmemory 10gb                        # 物理内存的 60-70%
maxmemory-policy allkeys-lru          # 或 allkeys-lfu；有锁/队列用 noeviction
maxmemory-samples 10                  # 精度

# 持久化
appendonly yes
appendfsync everysec
aof-use-rdb-preamble yes
auto-aof-rewrite-percentage 100
auto-aof-rewrite-min-size 4gb
no-appendfsync-on-rewrite no          # 延迟敏感可设 yes

# 慢日志
slowlog-log-slower-than 5000          # 5ms
slowlog-max-len 256

# 复制
repl-backlog-size 256mb               # 按写入速率 × 断连容忍时间 × 2
repl-diskless-sync yes
repl-diskless-sync-delay 5

# 惰性删除（7.0+）
lazyfree-lazy-eviction yes
lazyfree-lazy-expire yes
lazyfree-lazy-server-del yes
lazyfree-lazy-user-del yes

# 集群
min-replicas-to-write 1
min-replicas-max-lag 10

# 系统
# /sys/kernel/mm/transparent_hugepage/enabled -> never
# /proc/sys/vm/swappiness -> 1
```

## 22.3 Redis 常用命令速记

```bash
# 状态
redis-cli info all | less
redis-cli --stat                          # 实时统计（每秒刷新）
redis-cli --latency-history -i 1          # 延迟历史
redis-cli --intrinsic-latency 100         # 系统固有延迟

# 排查
redis-cli slowlog get 20
redis-cli --bigkeys -i 0.1
redis-cli --memkeys -i 0.1
redis-cli --hotkeys                       # 需要 LFU
redis-cli client list
redis-cli client kill addr 10.0.0.5:12345
redis-cli memory usage <key>
redis-cli object encoding <key>
redis-cli object freq <key>

# 危险操作替代
UNLINK key                                # 代替 DEL（大 key）
SCAN 0 MATCH pattern COUNT 1000           # 代替 KEYS
CLUSTER GETKEYSINSLOT <slot> 100          # 代替全库扫描

# 主从
redis-cli info replication
redis-cli -h slave replicaof host port
redis-cli -h slave replicaof no one       # 提升为主

# 集群
redis-cli --cluster check host:port
redis-cli --cluster reshard host:port
redis-cli -c cluster nodes
redis-cli -c cluster keyslot <key>
redis-cli --cluster fix host:port         # 自动修复
```

## 22.4 Kafka 快速判断表

| 现象 | 第一检查 | 命令 |
|---|---|---|
| 消息发不出去 | ISR 是否够 | `--describe --topic` 看 ISR |
| 消费 lag 涨 | 生产速率 vs 消费速率 | 连续采样 `--describe --group` |
| 消费者空闲 | 消费者数 > 分区数 | 对比两个数 |
| 反复 rebalance | `max.poll.interval.ms` | 消费者日志 |
| 副本同步不上 | URP | `--under-replicated-partitions` |
| 分区无 leader | ISR 空 | `--unavailable-partitions` |
| broker 启动失败 | ulimit / log.dirs | 启动日志 |
| 磁盘暴涨 | retention / 大消息 | `du -sh` + topic 配置 |
| controller 频繁切换 | 堆大小 | controller.log + GC 日志 |
| 消息重复 | 幂等 / 事务配置 | 生产者配置 |

## 22.5 Kafka 关键配置

```properties
# broker
num.network.threads=8
num.io.threads=16
num.replica.fetchers=4
queued.max.requests=1000
log.dirs=/data1/kafka,/data2/kafka,...
log.retention.hours=168
log.segment.bytes=1073741824
log.retention.check.interval.ms=300000
num.partitions=6
default.replication.factor=3
min.insync.replicas=2
unclean.leader.election.enable=false
broker.rack=rack-a
message.max.bytes=1048588
replica.fetch.max.bytes=1048576

# 生产者
acks=all
retries=2147483647
enable.idempotence=true
compression.type=lz4
linger.ms=20
batch.size=32768
max.in.flight.requests.per.connection=5
delivery.timeout.ms=120000

# 消费者
enable.auto.commit=false
auto.offset.reset=earliest
max.poll.records=500
max.poll.interval.ms=300000
session.timeout.ms=15000
heartbeat.interval.ms=3000
fetch.min.bytes=1048576
partition.assignment.strategy=org.apache.kafka.clients.consumer.CooperativeStickyAssignor
group.instance.id=${POD_NAME}

# JVM
# KAFKA_HEAP_OPTS="-Xms6g -Xmx6g"
# 剩下留给页缓存

# 系统
# ulimit -n 100000
```

## 22.6 Kafka 常用命令速记

```bash
# 集群
kafka-broker-api-versions.sh --bootstrap-server HOST:9092
kafka-topics.sh --bootstrap-server HOST:9092 --describe --under-replicated-partitions
kafka-topics.sh --bootstrap-server HOST:9092 --describe --unavailable-partitions
kafka-metadata-quorum.sh --bootstrap-server HOST:9092 describe --status    # KRaft

# topic
kafka-topics.sh --bootstrap-server HOST:9092 --list
kafka-topics.sh --bootstrap-server HOST:9092 --describe --topic orders
kafka-topics.sh --bootstrap-server HOST:9092 --create --topic t --partitions 6 --replication-factor 3
kafka-topics.sh --bootstrap-server HOST:9092 --alter --topic t --partitions 12
kafka-topics.sh --bootstrap-server HOST:9092 --alter --topic t --delete-config retention.ms

# 消费组
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --list
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --describe --group g
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --describe --group g --members --verbose
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --describe --group g --state
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --delete --group g
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --reset-offsets --group g \
  --topic t --to-earliest --execute

# 迁移
kafka-reassign-partitions.sh --bootstrap-server HOST:9092 --generate \
  --topics-to-move-json-file topics.json --broker-list "1,2,3"
kafka-reassign-partitions.sh --bootstrap-server HOST:9092 --execute \
  --reassignment-json-file plan.json --throttle 104857600
kafka-reassign-partitions.sh --bootstrap-server HOST:9092 --verify \
  --reassignment-json-file plan.json

# leader 选举
kafka-leader-election.sh --bootstrap-server HOST:9092 --election-type PREFERRED --all-topic-partitions

# 日志
kafka-dump-log.sh --files xxx.log --print-data-log --deep-iteration
kafka-run-class.sh kafka.tools.GetOffsetShell --bootstrap-server HOST:9092 --topic t --time -1
```

## 22.7 ES 快速判断表

| 现象 | 第一检查 | 命令 |
|---|---|---|
| 集群 red | 哪个主分片没分配 | `_cluster/allocation/explain` |
| 集群 yellow | 副本为什么没分配 | 同上 |
| 写入被拒 | 是否只读 / 线程池满 | `_cat/thread_pool`、`_settings` |
| 查询慢 | 深分页 / 高基数聚合 | 慢日志 |
| 节点掉线 | GC / OOM | `_cat/nodes`、gc.log |
| 分片过多 | 总数 / 每 GB 堆 | `_cat/allocation` |
| 磁盘满 | 水位设置 | `_cat/nodes?h=disk.*` |
| mapping 爆炸 | 字段数 | `_mapping` |
| 索引只读 | flood_stage | `_settings?include_defaults` |

## 22.8 ES 关键配置

```yaml
# elasticsearch.yml
bootstrap.memory_lock: true
cluster.name: prod
node.name: node-1
node.roles: [data, ingest]        # master 节点单独配
discovery.seed_hosts: ["host1", "host2", "host3"]
cluster.initial_master_nodes: ["node-1", "node-2", "node-3"]
path.data: /data1/es,/data2/es

# jvm.options
-Xms16g
-Xmx16g
-XX:+UseG1GC
-XX:MaxGCPauseMillis=200

# systemd
# LimitMEMLOCK=infinity
# LimitNOFILE=65536
```

```json
// 集群设置
PUT _cluster/settings
{
  "persistent": {
    "cluster.routing.allocation.disk.watermark.low": "85%",
    "cluster.routing.allocation.disk.watermark.high": "90%",
    "cluster.routing.allocation.disk.watermark.flood_stage": "95%",
    "cluster.max_shards_per_node": 1000,
    "search.max_buckets": 20000,
    "action.destructive_requires_name": true
  }
}
```

## 22.9 每月巡检清单

```text
Redis
□ evicted_keys 是否有增长（应该 0）
□ 碎片率（应该 < 1.5）
□ 慢日志 top 10 是否有新的
□ 大 key 数量是否有变化
□ 从库 offset 差（应该 < 1MB）
□ fork 耗时（应该 < 100ms）
□ maxmemory 剩余（应该 > 30%）
□ 有无 key 没有 TTL（对缓存类 key 是问题）

Kafka
□ URP（应该 0）
□ 分区无 leader（应该 0）
□ 各 topic 的 retention 与磁盘增长是否匹配
□ 各消费组的 lag 趋势
□ controller 切换次数（应该 0）
□ broker 的 ulimit -n
□ ISR 收缩次数
□ 磁盘剩余（应该 > 20%）

ES
□ 集群状态（应该 green）
□ 未分配分片（应该 0）
□ 堆使用率峰值（应该 < 85%）
□ 线程池拒绝次数
□ 分片总数 / 每 GB 堆
□ 索引大小 TOP 10 是否需要 rollover
□ 快照是否成功
□ pending tasks（应该 0）

通用
□ 所有中间件的备份是否成功
□ exporter 是否正常采集
□ 版本是否有安全更新
□ 证书是否临近过期
```

## 22.10 五分钟定位“中间件慢”

```text
① 中间件活着吗？
   redis-cli ping / curl _cluster/health / kafka-broker-api-versions

② 它在干活吗？
   instantaneous_ops_per_sec / URP / thread_pool active

③ 卡在哪？
   Redis: slowlog、fork_usec
   Kafka: RequestQueueSize
   ES: thread_pool queue

④ 资源够吗？
   memory / CPU(single core) / fd / disk / network

⑤ 和上周同期比一样吗？
   rate(xxx[5m]) / rate(xxx[5m] offset 7d) > 1.5

五个问题，五条命令，五分钟。
```

## 22.11 中间件宿主机检查

```bash
# 一次跑完所有关键项
#!/bin/bash
echo "=== THP ==="
cat /sys/kernel/mm/transparent_hugepage/enabled
echo "=== swappiness ==="
cat /proc/sys/vm/swappiness
echo "=== fd limit ==="
ulimit -n
echo "=== overcommit ==="
cat /proc/sys/vm/overcommit_memory
echo "=== dirty ratio ==="
cat /proc/sys/vm/dirty_ratio /proc/sys/vm/dirty_background_ratio
echo "=== 磁盘 ==="
df -h | grep -E '/data|/var'
echo "=== 内存 ==="
free -m
echo "=== CPU ==="
nproc && uptime
```

```text
期望值：
  THP: never
  swappiness: 1（Redis/Kafka）
  ulimit -n: 100000+
  overcommit_memory: 1（Redis fork 需要）
  dirty_ratio: 10-20 / dirty_background_ratio: 5-10
```

::: tip 一句话记住
速查表的价值不在“记住所有命令”，在于**“出事时能在 30 秒内找到那一行”**。
把这三页打印出来贴在显示器旁边，比收藏一百篇文章有用。
:::
