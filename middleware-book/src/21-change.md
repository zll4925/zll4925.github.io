<!-- part: 六、生产化 -->

# 第 21 章　变更：中间件最危险的时刻

> 中间件的故障有七成发生在变更之后。不是变更本身有问题，而是**中间件的变更是“全局的”**——改一个配置，影响的是整个集群。

## 20.1 中间件变更的五种类型与风险等级

| 变更 | 风险 | 影响范围 | 可回滚 |
|---|---|---|---|
| 改配置（参数调优） | 中 | 全集群 | 通常可以（重启生效的除外） |
| 版本升级 | **高** | 全集群 | 困难（数据格式可能变） |
| 扩容 | 中 | 局部 | 可以 |
| 缩容 | **高** | 局部 | 难（数据已迁走） |
| 数据迁移（槽迁移/分区重分配） | **高** | 局部到全局 | 困难 |

**最高危的两个：版本升级和数据迁移。**

## 20.2 配置变更：哪些能热改

### Redis

```bash
# 能热改的（CONFIG SET 立刻生效）
CONFIG SET maxmemory 12gb
CONFIG SET maxmemory-policy allkeys-lru
CONFIG SET slowlog-log-slower-than 5000
CONFIG SET appendfsync everysec

# 改了立刻生效但要注意的
CONFIG SET appendonly yes      # 会触发一次 AOF 重写（BGSAVE + 写 AOF）
CONFIG SET save ""             # 关掉 RDB（下次重启就没有 RDB 了）
CONFIG SET maxclients 20000    # 立刻生效

# 不能热改的（必须改配置文件 + 重启）
- port
- dir
- logfile
- daemonize
- cluster-enabled
- appendfilename / appenddirname
- unixsocket
```

**`CONFIG SET appendonly yes` 的陷阱**：

```text
从 no 改成 yes 时，Redis 会在后台做一次 AOF 重写
→ 触发 fork（如果内存大，会有延迟尖峰）
→ 期间如果内存不够，可能 OOM

在生产上改这个参数，要选低峰，且先确认内存余量。
```

**`CONFIG REWRITE` 让配置持久化**：

```bash
CONFIG SET maxmemory 12gb
CONFIG REWRITE
# 把当前运行时的配置写回配置文件
# 不执行的话，下次重启会回到文件里的旧值
```

**这是一个巨大的坑**：很多人 `CONFIG SET` 之后就走了，下次重启配置全丢，甚至更糟——重启后配置变回了旧的，行为不一致。

### Kafka

**Kafka 的配置几乎没有热改的**，`kafka-configs.sh` 能改的是：

```bash
# topic 级别（部分可以热改）
kafka-configs.sh --alter --entity-type topics --entity-name orders \
  --add-config retention.ms=604800000,cleanup.policy=compact,segment.bytes=536870912

# broker 级别（部分可以热改）
kafka-configs.sh --alter --entity-type brokers --entity-name 0 \
  --add-config log.retention.check.interval.ms=30000

# 客户端级别（配额，热改）
kafka-configs.sh --alter --entity-type clients --entity-name consumer-1 \
  --add-config 'consumer_byte_rate=10485760'
```

**必须重启才能改的**（在 server.properties 里）：

```properties
broker.id
log.dirs
listeners
advertised.listeners
num.network.threads
num.io.threads
zookeeper.connect
```

**Kafka 重启的正确姿势**（一个一个来，等 ISR 恢复）：

```bash
# 每个 broker 的完整流程
#!/bin/bash
BROKER_ID=$1

echo "1. 停 broker（用受控关闭，让 leader 先迁走）"
kafka-server-stop.sh
# 或者更优雅：先触发 leader 迁移
# kafka-leader-election.sh --bootstrap-server localhost:9092 \
#   --election-type PREFERRED --all-topic-partitions

echo "2. 等 ISR 恢复（其他 broker 接管它的分区）"
sleep 30
kafka-topics.sh --bootstrap-server other-broker:9092 --describe --under-replicated-partitions | wc -l
# 等待这个值回到 0（或与操作前一致）

echo "3. 启动"
kafka-server-start.sh -daemon /etc/kafka/server.properties

echo "4. 等它重新加入 ISR"
watch -n 5 "kafka-topics.sh --bootstrap-server localhost:9092 --describe --under-replicated-partitions | wc -l"

echo "5. 确认后再操作下一个 broker"
```

**关键：不能同时重启两个 broker**（否则有分区会从头到尾失去所有副本）。

### Elasticsearch

```bash
# 集群级别（立刻生效）
PUT _cluster/settings
{
  "persistent": {
    "cluster.routing.allocation.disk.watermark.low": "85%",
    "cluster.routing.allocation.enable": "all",
    "cluster.routing.allocation.cluster_concurrent_rebalance": 2
  }
}
```

```text
persistent vs transient：
  persistent：重启后保留（推荐）
  transient：重启后丢失（不要用）
```

**索引级别**：

```json
PUT /logs/_settings
{
  "index.refresh_interval": "30s",
  "index.number_of_replicas": 1,
  "index.transaction_log.durability": "async"
}
```

**不能热改的**：`number_of_shards`（创建时决定，不能改）。

**ES 滚动重启的正确流程**（官方推荐）：

```bash
# 1. 关闭分片自动分配
PUT _cluster/settings
{ "persistent": { "cluster.routing.allocation.enable": "primaries" } }

# 2. 停 flush（加快恢复）
POST /_flush/synced

# 3. 停一个节点
systemctl stop elasticsearch

# 4. 做升级/配置变更

# 5. 启动节点，等它加入集群
# 6. 再次 flush
POST /_flush/synced

# 7. 重新打开分片分配
PUT _cluster/settings
{ "persistent": { "cluster.routing.allocation.enable": "all" } }

# 8. 等集群 green
curl -s 'localhost:9200/_cluster/health?wait_for_status=green&timeout=120s'

# 9. 重复下一个节点
```

**第 7 步是关键**：不重新打开 `all`，副本永远不会被分配，集群一直是 yellow。

## 20.3 版本升级

### Redis 升级（主从架构）

```text
策略：从库先升，然后手动切换主从，最后升老主

① 升级从库 1
   停 → 换二进制 → 启动 → 确认数据完整（info replication）
② 升级从库 2
③ 手动切换：把主库降为从库
   redis-cli -h master replicaof no one   # 但这样没有主了
   # 正确做法：
   redis-cli -h slave2 replicaof no one   # 提升 slave2
   redis-cli -h slave1 replicaof slave2 6379
   redis-cli -h master upgrade-to slave2 # 实际是 replicaof slave2
④ 升级老主
```

**用哨兵的环境**：

```bash
# 用哨兵做受控切换
redis-cli -p 26379 sentinel failover mymaster
# 哨兵会把从库提升，把老主降级
# 然后升级老主，它会自动以从库身份加入
```

### Kafka 升级

```text
3.x → 3.x（小版本）：滚动升级即可
2.x → 3.x：需要走 inter.broker.protocol.version 的两阶段升级

① 不动 inter.broker.protocol.version，先滚动升级所有 broker
   （此时新旧版本混跑，用旧协议通信）
② 全部升级完，再改 inter.broker.protocol.version 到新版本
③ 再滚动重启一次（让新协议生效）

⚠️ 不能一步到位，否则新的 broker 会用新协议和老 broker 通信失败
```

```properties
# 第一阶段
inter.broker.protocol.version=2.8
log.message.format.version=2.8      # 3.0 之后这个参数已移除

# 第二阶段
inter.broker.protocol.version=3.6
```

### ES 升级

```text
大版本升级（7.x → 8.x）必须走"全部节点停机"或者"滚动升级"：

滚动升级的前提：
✓ 索引的 compatibility version 已设置（7.x 支持）
✓ 插件版本匹配
✓ 快照已做

8.x 的关键变化：
- 默认开启安全（TLS + 认证）
- 移除 mapping types（7.x 已废弃）
- 移除 _doc 之外的类型

升级前必做：
GET /_migration/deprecated      // 找出不兼容项
GET /_cat/indices?v             // 确认所有索引健康
PUT /_snapshot/...              // 做一次快照
```

## 20.4 数据迁移

### Redis Cluster 槽迁移

已在前面的 Cluster 章节讲过，这里补两个运维要点：

```bash
# ① 分批迁移，不要一次迁太多
#    一次迁 100-500 个槽，观察延迟和 CPU

# ② 迁移期间监控
watch -n 2 'redis-cli --cluster check 10.0.0.1:6379 | tail -5'
```

**迁移卡住的排查**：

```bash
# 看槽的迁移状态
redis-cli -p 6379 cluster countkeysinslot 1234
# 如果一直很有多 key → 迁移没进展

# 看 MIGRATE 是否在报错
redis-cli -p 6379 client list | grep -i migrate

# 手工迁一个 key 试试
redis-cli -p 6379 migrate 10.0.0.2 6379 "" 0 5000 KEYS somekey
```

### Kafka 分区重分配

```bash
# 生成 plan
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --topics-to-move-json-file topics.json \
  --broker-list "1,2,3,4" \
  --generate > plan.txt

# 提取 proposed 部分（第二个 JSON）
sed -n '/Proposed partition reassignment configuration/,/^$/p' plan.txt | tail -1 > reassign.json

# 执行（带限速）
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --reassignment-json-file reassign.json \
  --execute --throttle 52428800

# 监控进度
watch -n 10 "kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --reassignment-json-file reassign.json --verify"
```

**限速的坑**：

```text
--throttle 是"每个 broker 的限速"，不是全局
如果 4 个 broker 同时迁移，总带宽 = 4 × throttle

而且 throttle 作用于"副本复制的流量"，不影响正常读写
但网络总带宽是共享的
```

**移除限速（往往被忘记）**：

```bash
# throttle 是动态配置，会一直保留！
kafka-configs.sh --alter --entity-type brokers --entity-name 1 \
  --delete-config leader.replication.throttled.rate,follower.replication.throttled.rate

# 或者用 kafka-reassign-partitions --verify 之后自动清理
```

**忘记清限速的后果**：后续的正常副本复制都被限制在 50MB/s，恢复一个副本要很久。

## 20.5 变更的六个必备动作

```text
① 变更前：记录当前状态
   - 集群健康快照（指标、配置、拓扑）
   - 数据量、分区数、副本分布
   - 用于"变更后对比"和"回滚参照"

② 变更前：确认回滚方案
   - 配置文件备份（cp 到 .bak）
   - 数据备份（Redis RDB、ES 快照）
   - 回滚步骤写清楚（谁执行、执行什么命令、多久）

③ 变更前：确认业务低峰
   - 不只看 QPS，还要看"有没有定时任务"
   - 凌晨 2 点的批量任务往往比白天更危险

④ 变更中：一次只改一个变量
   - 同时改三个参数，出问题不知道是哪个
   - 改完一个，观察 5-10 分钟再改下一个

⑤ 变更中：有明确的"停止条件"
   - 比如"如果 URP > 10，立刻停止"
   - 没有停止条件的变更不是变更，是赌博

⑥ 变更后：验证 + 记录
   - 业务指标是否正常（不只是中间件指标）
   - 记录变更内容到变更日志
```

### 一个变更检查表模板

```markdown
## 变更：Redis 主库内存从 8GB 扩到 12GB

### 当前状态
- 实例：redis-prod-01（10.0.0.5:6379），主库
- 内存：used 7.2G / max 8G（90%），evicted_keys 在增长
- 命中率：89%（基线 96%）
- 从库：redis-prod-02、redis-prod-03，都在 ISR

### 变更内容
CONFIG SET maxmemory 12gb
CONFIG REWRITE
（物理内存 16G，maxmemory 12G 留 4G 给 COW）

### 回滚方案
CONFIG SET maxmemory 8gb
CONFIG REWRITE
（注意：回滚会立刻触发淘汰，可能丢更多热数据）

### 停止条件
- 如果 CONFIG REWRITE 后 Redis 无响应超过 5 秒 → 停止
- 如果 evicted_keys 增长更快 → 停止并排查

### 执行时间
2024-01-15 02:00（周三凌晨，无定时任务）

### 执行人
张三（备份：李四）

### 变更后验证
- CONFIG GET maxmemory 确认是 12gb
- 观察 30 分钟：命中率回升、evicted_keys 停止增长
- 业务指标：订单接口 p99 从 800ms 回落到 200ms
```

## 20.6 一个变更引发的事故

### 背景

```text
某 Kafka 集群的 log.retention.hours 从 168 改成 72（为了节省磁盘）
运维直接用 kafka-configs 改了 topic 级别
```

### 发生了什么

```text
T+0   改配置成功
T+5   磁盘开始释放（log.retention.check.interval.ms=300000）
T+6   磁盘从 88% 降到 70%
T+8   告警：消费 lag 暴涨
T+10  排查发现：某个下游服务在"重放 3 天前的数据"做对账
      而 3 天前的数据刚好被删了 → offset 超界 → 消费报错
T+15  下游服务卡住，lag 持续增长
T+30  手工把 retention 改回 168（但数据已经删了，恢复不了）
T+120 下游改用其他数据源（从数据库重新导）
```

### 根因

```text
① 变更前没查"谁在消费历史数据"
   → 下游的对账任务需要读 7 天前的数据
   → 这个需求没有写在任何文档里

② 一次性改了所有 topic
   → 应该只改日志类的 topic，业务 topic 不动

③ 没有回滚方案
   → retention 改小会立刻删数据，改回去也恢复不了
```

### 改进

```text
① 变更前必查：所有消费组的"最小消费 offset" 对应的消息时间
   → 如果有人在消费 7 天前的数据，retention 就不能小于 7 天

② 分类变更：日志类 topic 单独一个集群/单独的策略

③ 高危变更（减小 retention、删除 topic）需要"数据所有者"确认
```

**查询“谁在消费多早的数据”**：

```bash
# 对每个消费组，算 lag 对应的消息时间
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --list | while read g; do
  kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group "$g" 2>/dev/null | \
    awk -v g="$g" 'NR>1 && $6 ~ /^[0-9]+$/ && $6 > 0 {print g, $1, $3, $6}'
done | head -30

# 然后用 kafka-console-consumer --offset 读最早的消息看时间戳
```

::: tip 一句话记住
中间件的变更有两条铁律：
**① 一次只改一个变量**（否则出问题不知道是谁的错）
**② 任何"减少数据"的变更都要先确认谁需要那些数据**（retention 改小、删 topic、缩容）
:::

::: warn 小心踩坑
- **`CONFIG SET` 不跟 `CONFIG REWRITE`，重启后配置全丢**。
- **Kafka 的 throttle 是动态配置，`--verify` 完成后不会自动清理**。
- **ES 滚动重启时忘了把 `allocation.enable` 改回 `all`**，集群永远 yellow。
- **Kafka 跨版本升级必须两阶段**，一步到位会协议不兼容。
- **减小 retention 会立刻删数据**，改回去也恢复不了。
- **同时重启两个 Kafka broker 可能让分区完全无 leader**。
:::

::: note 补充说明
中间件的变更有个特殊性：很多参数是“全集群生效”的（比如 Kafka 的 broker 默认配置），但实际的承载是逐个节点的。所以“改配置”和“重启生效”之间有一个窗口期，期间集群处于“配置不一致”的状态。这个窗口期越短越安全，但太短又容易同时重启多个节点。经验做法是：一次处理一个节点，等它恢复健康再处理下一个。
:::

::: do 动手试试
给一个中间件做一次“预演”：

```bash
# 1. 记录当前完整状态
{
  echo "=== 时间: $(date) ==="
  echo "--- Redis INFO ---"
  redis-cli info | sort
  echo "--- CONFIG ---"
  redis-cli config get '*' | paste - - | sort
  echo "--- 关键指标 ---"
  redis-cli info stats | grep -E 'evicted|expired|keyspace'
} > /tmp/redis-before-$(date +%s).txt

# 2. 做变更
redis-cli config set maxmemory-policy allkeys-lfu

# 3. 记录变更后状态
{ ... } > /tmp/redis-after-$(date +%s).txt

# 4. diff 对比
diff /tmp/redis-before-*.txt /tmp/redis-after-*.txt

# 5. 确认改动范围在预期内
```
:::
