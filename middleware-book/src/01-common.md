<!-- part: 一、地基 · 通用模型 -->

# 第 1 章　中间件的四个共性

> Redis、Kafka、RabbitMQ、Elasticsearch、ZooKeeper——它们的 API 完全不同，但运维时要看的东西高度一致：连接怎么管、线程怎么分、内存怎么算、数据怎么落盘。

## 1.1 共性一：网络模型决定了“慢”的样子

### 三种模型

| 模型 | 代表 | 一个连接占什么 | 慢的时候表现 |
|---|---|---|---|
| 单线程 + 多路复用 | Redis（网络与命令） | 内存缓冲 + fd | 一个慢命令阻塞所有人 |
| 多线程 + 每连接一线程 | 老版本 Nginx、部分 Java 中间件 | 线程栈（默认 8MB 虚拟） | 线程数打满，新连接被拒 |
| 多 reactor + 线程池 | Kafka、Netty 系 | 固定的 reactor 线程 + 请求队列 | 队列积压，p99 缓慢抬升 |

**为什么这个表重要**：当你说“中间件慢”时，必须先知道它在哪一层慢。

```
Redis 慢 → 大概率是某个 O(n) 命令占了单线程
Kafka 慢 → 大概率是磁盘跟不上，或者请求队列满
ES 慢 → 大概率是线程池满（search / write 队列）
RabbitMQ 慢 → 大概率是某个队列的消费者太少
```

### 连接的隐性成本

中间件几乎都会告诉你“支持上万连接”，但每个连接都有成本：

```text
Redis：每个连接 ≈ 输出缓冲区（默认 16KB 软限）+ client 结构（约 20KB 常驻）
       10000 连接 ≈ 200MB + 缓冲峰值
Kafka：每个连接 ≈ 一个 SocketServer 上下文，主要为内存与 fd
ES：每个连接 ≈ 一个 http worker 线程占用，默认 http.max_content_length 限制
```

一个真实案例：某系统给 Redis 配了 8 个连接池、每个池 200 连接、20 个服务实例 → **32000 个连接**。Redis 侧 `connected_clients` 高位不降，`used_memory` 里有 600MB 是连接缓冲，最后是被 `maxclients` 拒绝而不是被内存拒绝。

**处理原则**：

```bash
# Redis：连接数应该和"并发请求数"同量级，不是和"服务实例数 × 池大小"同量级
redis-cli info clients
# connected_clients:1
# blocked_clients:0
# 如果 connected_clients 长期 > 5000，先怀疑连接池配置过大或没复用
```

::: warn 小心踩坑
**`maxclients` 到了之后 Redis 不会“拒绝新连接”这么简单**——它会先接受连接、再发一条 `-ERR max number of clients reached` 然后关闭。客户端看到的是“连接被重置”，很多连接池会不停重试，形成重连风暴，把 CPU 打满。**监控 `connected_clients` 和 `rejected_connections` 必须一起看。**
:::

## 1.2 共性二：线程模型与阻塞点

中间件都有“关键线程”，关键线程一卡，整个实例不可用。找出每个中间件的关键线程，是运维的第一课。

### Redis：单线程命令执行

```text
主线程：读 socket → 解析命令 → 执行 → 写 socket
       ↑ 这一整条是一个线程，命令执行期间其他所有客户端都在等
后台线程：BIO_CLOSE_FILE、BIO_AOF_FSYNC、BIO_LAZY_FREE（7.x 可以把释放也放后台）
```

**一个 `KEYS *` 在 100 万 key 的库上能跑 800ms，这 800ms 里所有请求都在排队。** 这不是“Redis 慢”，是“你让 Redis 做了不该做的事”。

```bash
# 找出慢命令（Redis 7 慢日志默认只记 >10ms 的）
redis-cli config set slowlog-log-slower-than 5000   # 5ms
redis-cli slowlog get 20
redis-cli slowlog reset
```

### Kafka：三个线程池

```text
network threads（num.network.threads，默认 3）
   ↓ 把请求放进队列
request handler threads（num.io.threads，默认 8）
   ↓ 写日志文件
log flusher / replica fetcher / controller 事件线程
```

**`num.io.threads` 小于磁盘数** 时，IO 再快也用不满；`num.network.threads` 在连接数上万时成为瓶颈。一个常见调优点：

```properties
# 16 核 / 12 块盘 的 broker
num.network.threads=8
num.io.threads=16
queued.max.requests=1000        # 请求队列上限，满了会拒绝
```

监控的关键指标是 `kafka.network:type=RequestChannel,name=RequestQueueSize`，这个值持续 > 100 就说明 handler 线程不够或磁盘慢。

### Elasticsearch：分池隔离

ES 的线程池是分开的，不同池满了后果不同：

| 线程池 | 默认队列 | 满了会怎样 |
|---|---|---|
| `search` | 1000 | 拒绝查询，返回 429 |
| `write` | 10000 | 拒绝写入，返回 429 |
| `bulk` | — | 与 write 共享 |
| `snapshot` | 有限 | 快照失败 |
| `force_merge` | 1 | 排队 |

**`write` 队列的 10000 是个危险的默认值**——它能让你在不知道的情况下堆积 10000 个写请求，然后一次性失败。

## 1.3 共性三：内存怎么算

中间件报的内存数字几乎没有一个是“真实占用”。必须知道每一层差多少。

### Redis 的三本账

```text
used_memory           Redis 自己分配的字节数（含数据结构开销、不含碎片）
used_memory_rss       操作系统看到的物理内存（含碎片、含 COW 复制页）
used_memory_peak      历史峰值
mem_fragmentation_ratio = rss / used_memory
```

**正常的碎片率是 1.0–1.5**。超过 1.5 说明内存被切碎了（大量不同大小的 key 反复分配释放），可以考虑 `activedefrag yes`；**小于 1 说明部分内存被换到 swap 了——这是严重问题**，Redis 一旦被换出，延迟会从 0.1ms 变成 10ms 以上。

```bash
# 一眼判断
redis-cli info memory | grep -E 'used_memory_human|used_memory_rss_human|mem_fragmentation_ratio|maxmemory_human|maxmemory_policy'

# 碎片率 < 1 时的检查
cat /proc/$(pgrep -o redis-server)/smaps | grep -i swap
free -m
```

### Kafka 的内存：不是堆越大越好

Kafka 的内存几乎不用堆，而在**页缓存（page cache）**：

```text
堆内存：6GB 足够（默认 1GB 往往偏小但能跑）
页缓存：越多越好——所有读写都过页缓存，生产者写入先落页缓存，消费者读取先读页缓存
```

**所以 Kafka 的机器要“内存大 + 堆小”**。一台 64GB 的 broker，6–8GB 堆，剩下全留给页缓存。把堆设成 32GB 只会让 GC 变慢，并且减少页缓存。

```bash
# 确认 Kafka 用的是页缓存而不是被 JVM 吃掉
kafka-topics.sh --describe --bootstrap-server localhost:9092 --topic test
free -g
# buff/cache 应该很大，且随着消息量增长
```

### Elasticsearch：堆不超过 50%，且不超过 31GB

```yaml
# jvm.options
-Xms16g
-Xmx16g      # 两个必须相等，否则 GC 后堆会重新调整
```

**不超过物理内存 50%**：剩下要留给 Lucene 的段文件页缓存。
**不超过约 31GB**：超过这个值 JVM 无法使用压缩指针（compressed oops），对象头从 4 字节变 8 字节，同样的数据占更多内存，反而更慢。

### 对比表

| 中间件 | 该看哪个数字 | 典型陷阱 |
|---|---|---|
| Redis | `used_memory` vs `maxmemory` | 忘了算 COW：BGSAVE 时内存会短暂翻倍 |
| Kafka | 页缓存/总内存 | 堆开太大，页缓存不够，读放大 |
| RabbitMQ | `mem_used` / `vm_memory_high_watermark` | 到水位会阻塞生产者，不是拒收 |
| Elasticsearch | 堆使用 / 堆上限 | 堆过大导致 GC 停顿，指标反而“正常” |

## 1.4 共性四：持久化与复制

所有中间件的持久化都可以归到三个问题：

```
1. 写的时候是先写内存还是先写盘？（决定延迟）
2. 落盘是同步还是异步？（决定丢多少）
3. 副本是同步复制还是异步复制？（决定切主丢多少）
```

### 三种持久化语义

| 语义 | 代表 | 丢数据窗口 | 延迟代价 |
|---|---|---|---|
| 异步落盘 | Redis RDB、Kafka（默认） | 到下一次落盘 | 无 |
| 每秒同步 | Redis AOF `everysec` | ≤ 1 秒 | 低 |
| 每次同步 | Redis AOF `always`、MySQL `innodb_flush_log_at_trx_commit=1` | 0（单机） | 高（每次写都等 fsync） |
| 异步复制 | Redis 主从默认、Kafka 默认 | 主挂时丢未同步部分 | 无 |
| 半同步复制 | Kafka `acks=all` + `min.insync.replicas` | 只要 ISR 够就不丢 | 等所有 ISR 落盘 |

**关键认知**：`acks=all` 不等于“不丢”。它只保证“写入时所有 ISR 都收到了”。如果 `min.insync.replicas=1` 且 ISR 只剩一个，那 `acks=all` 的语义和 `acks=1` 一样。

```bash
# Kafka：确认 min.insync.replicas 和副本数是否匹配
kafka-configs.sh --bootstrap-server localhost:9092 --describe --entity-type topics --entity-name orders
# 期望：replication.factor=3, min.insync.replicas=2
# 危险：replication.factor=3, min.insync.replicas=1
```

### 复制延迟的度量

```text
Redis：master_repl_offset - slave_repl_offset（字节）
Kafka：leo - hw（每个分区），或者 under-replicated-partitions 数量
ES：集群 health 的 unassigned_shards + 各分片的 relocating 状态
RabbitMQ：queue 的 messages_unacknowledged + slave 的 sync 状态
```

**只有 Kafka 的 lag 是“能不能读”的硬边界**——消费者只能读到 `hw`（high watermark）以内的消息，`leo` 之外的部分即使写成功了也读不到。这一点在第 9 章讲 ISR 时会展开。

## 1.5 一个通用排查框架

不管哪个中间件出问题，按这五步走：

```text
① 它活着吗       → 进程、端口、集群成员数
② 它在干活吗     → QPS、连接数、队列长度
③ 它卡在哪       → 慢日志、线程池、请求队列
④ 它的资源够吗   → 内存、fd、磁盘、网络
⑤ 它和以前不一样了吗 → 和上周同期对比（这条最重要，也最少人做）
```

第 ⑤ 步的价值：中间件故障的 80% 都有前兆，只是那个前兆在“正常范围”内。**对比上周同期，是发现前兆最便宜的方法。**

```promql
# 现在 vs 一周前同期，同比超过 50% 就值得看一眼
(
  rate(redis_commands_processed_total[5m])
  /
  (rate(redis_commands_processed_total[5m] offset 7d) + 1)
) > 1.5
```

::: tip 一句话记住
中间件的运维只需要回答四个问题：**连接谁管、线程谁卡、内存谁算、数据谁落**。
四个问题都在同一个地方出过事，答案就来自这本书的后面 25 章。
:::

::: warn 小心踩坑
- **`mem_fragmentation_ratio < 1` 是 swap，不是“内存很省”**。Redis 用了 swap 就等于废了。
- **Kafka 的堆开大是负优化**。页缓存才是它的主存。
- **ES 堆超过 31GB 会变慢**，不是变快。
- **`acks=all` 要靠 `min.insync.replicas` 才有意义**，两个要一起配。
:::

::: note 补充说明
这四类共性并不是每种中间件都成立。比如 ZooKeeper 的内存模型和 Redis 完全不同（它是全量数据常驻堆），而 etcd 的瓶颈往往是 fsync 而不是内存。但**分析路径是一样的**——先找关键线程、再算真实内存、再确认持久化语义。
:::

::: do 动手试试
在你的 Redis 上做一次“三本账”对照实验：

1. 记录 `used_memory` 和 `used_memory_rss`
2. `redis-cli --bigkeys` 扫一遍，看有没有超过 10MB 的 key
3. 手动 `BGSAVE`，在它执行期间每 2 秒记录一次 `used_memory_rss`
4. 观察 RSS 的峰值和回落——峰值与 `used_memory` 的差值，就是 COW 的代价

这个实验能让你对“Redis 为什么需要 2 倍内存”有直观感受，比任何文档都有效。
:::
