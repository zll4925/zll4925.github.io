<!-- part: 三、Kafka -->

# 第 8 章　Kafka 的存储模型

> Kafka 的性能来自三个设计：顺序写、页缓存、零拷贝。理解了这三个，也就理解了它的所有容量和性能问题从哪来。

## 8.1 消息是怎么落到磁盘的

```text
topic: orders, partition: 3
─────────────────────────────────────────────────────
/var/lib/kafka/data/orders-3/
  ├── 00000000000000000000.log          ← 消息数据
  ├── 00000000000000000000.index        ← 偏移索引（稀疏）
  ├── 00000000000000000000.timeindex    ← 时间索引
  ├── 00000000000001234567.log          ← 下一个 segment
  ├── 00000000000001234567.index
  ├── 00000000000001234567.timeindex
  ├── leader-epoch-checkpoint
  └── partition.metadata
```

**一个 partition = 一个目录 = 一串 segment 文件。**

### segment 的滚动条件

```properties
log.segment.bytes=1073741824        # 1GB，默认
log.roll.hours=168                  # 7 天，即使没到 1GB 也会滚（默认 168）
log.roll.ms=                        # 优先级高于 hours
```

**两个条件满足任一就滚动。** 这个设计有一个副作用：

```text
低流量 topic：一天 10MB
log.roll.hours=168 → 每 7 天滚一次
log.retention.hours=168 → 保留 7 天
→ 每个 partition 目录里只有 1-2 个 segment，每个 70MB

但如果有 1000 个这样的 topic，每个 3 分区：
  3000 个 partition × 3 个文件（log/index/timeindex）
  = 9000 个文件句柄

默认 ulimit -n = 1024 → 直接打不开新文件
```

**这是 Kafka 最经典的生产事故之一**：文件句柄耗尽。

```bash
# 检查
cat /proc/$(pgrep -o java)/limits | grep 'open files'
# Max open files  1024   ← 危险

# Kafka 启动日志里的警告
# WARN Failed to open file /var/lib/kafka/data/xxx.log
# ERROR Error while writing to checkpoint file

# 修复
ulimit -n 100000
```

systemd 的写法：

```ini
[Service]
LimitNOFILE=100000
LimitNPROC=65536
```

### 消息在 .log 文件里的结构

```text
每个消息（Record）:
┌──────────┬────────────┬───────────────────────────────┐
│ offset   │ size       │ 实际数据                        │
│ (8字节)   │ (4字节)    │ timestamp, key, value, headers  │
└──────────┴────────────┴───────────────────────────────┘

┌────────────────────────────────────────────────────────┐
│ RecordBatch（一批消息）                                  │
│  baseOffset, lastOffsetDelta, firstTimestamp, ...       │
│  ├ Record 0                                            │
│  ├ Record 1                                            │
│  └ Record N                                            │
│  压缩后的数据（如果启用了压缩）                              │
└────────────────────────────────────────────────────────┘
```

**RecordBatch 是关键**：Kafka 以 batch 为单位写入磁盘和发送网络。**batch 太小 = 性能暴跌**。

### index 文件：稀疏索引

```text
.index 文件里不是每条消息都有索引，而是"每 4KB 一条"（log.index.interval.bytes）

查找 offset = 1234567 的消息：
① 在 .index 里二分查找，找到 ≤ 1234567 的最大 offset（比如 1234000）
② 到 .log 里从 offset 1234000 的位置开始顺序扫
③ 扫到 1234567

这就是为什么 Kafka 查找任意 offset 都是 O(1) 级别
（索引二分 + 4KB 内的顺序扫描）
```

```properties
log.index.interval.bytes=4096        # 每 4KB 一条索引
log.index.size.max.bytes=10485760    # 单个索引文件最大 10MB
```

**索引调大的代价**：内存（索引会 mmap 到内存）。
**索引调小的代价**：扫描变慢。

## 8.2 顺序写：为什么比随机写快 100 倍

```text
机械盘：
  随机写：每次要寻道（8ms）+ 旋转延迟（4ms）≈ 12ms → 83 IOPS
  顺序写：几乎无寻道 → 可以达到 100-200 MB/s

SSD：
  随机写 4K：约 30-100K IOPS（受写放大和 GC 影响）
  顺序写：约 500 MB/s - 3 GB/s

Kafka 的设计：所有写入都是 append 到文件末尾
→ 对机械盘是顺序写，对 SSD 是大块写
→ 两者都能接近硬件上限
```

**Kafka 文档里那个"比传统 MQ 快 10 倍"的说法，核心就在这里。**

### 但顺序写有一个隐含条件

```text
一个 broker 上有 3000 个 partition
每个 partition 都有自己的文件，写入各自 append

从操作系统视角：
  3000 个文件交替 append = 3000 个写流
  磁盘看到的不是"一个顺序流"，是"3000 个流交替"
  → 磁头在 3000 个位置之间跳
  → 顺序写退化为准随机写
```

**这就是"partition 数过多导致性能下降"的物理原因。**

```text
经验公式：
  每块盘承载的 partition 数 ≤ 100（HDD）
  每块盘承载的 partition 数 ≤ 1000（SSD）

一个 broker 有 12 块盘，HDD → 1200 个 partition 上限
                         SSD → 12000 个 partition 上限
```

## 8.3 页缓存：Kafka 真正的主存

```text
生产者写入 → 写入页缓存（内存）→ 由内核异步刷盘
             ↑ 立即返回给 Kafka，不等磁盘

消费者读取 → 先查页缓存 → 命中直接返回（零拷贝）
                        → 未命中才读磁盘
```

**所以 Kafka 的读写性能主要取决于“页缓存命中率”，而不是磁盘速度。**

```bash
# 看页缓存的使用
free -g
#               total        used        free      shared  buff/cache   available
# Mem:             64           8           2           0          54          55
#                                                              ↑ 54GB 是页缓存

# 看 Kafka 进程的实际内存
ps -o pid,rss,vsz,cmd -p $(pgrep -o java)
# RSS 里包含页缓存吗？不包含（页缓存不属于进程）
```

### 队列深度与刷盘

```properties
# 刷盘策略（不推荐改成"每条都刷"）
log.flush.interval.messages=10000      # 每 10000 条消息刷一次
log.flush.interval.ms=1000             # 或者每 1 秒
```

**Kafka 官方立场：不要依赖 `log.flush.*` 做可靠性保证，靠副本。** 因为：

```text
① 页缓存刷盘由内核调度（dirty_ratio），比 Kafka 自己刷更高效
② 即使你每条都 fsync，单机仍然会坏，靠的是副本不是刷盘
③ 每条 fsync 会让吞吐从 100MB/s 掉到 1MB/s
```

**所以 Kafka 的可靠性等式是：**

```text
可靠性 = 副本数 ≥ 3 + min.insync.replicas ≥ 2 + acks=all
        （不是 fsync）
```

```bash
# 检查这三项
kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic orders
# Topic: orders  PartitionCount: 12  ReplicationFactor: 3  Configs: min.insync.replicas=2

# 检查所有 topic 里有多少不满足的
kafka-topics.sh --bootstrap-server localhost:9092 --describe | \
  awk '/PartitionCount/ {if ($6 != "3") print "副本数异常:", $2, $6}'
```

## 8.4 零拷贝：sendfile

```text
传统读取（4 次拷贝，4 次上下文切换）：
  磁盘 → 内核缓冲区 → 用户缓冲区 → socket 缓冲区 → 网卡
        (DMA)      (CPU copy)   (CPU copy)     (DMA)

sendfile（2 次拷贝，2 次上下文切换）：
  磁盘 → 内核缓冲区 ──────────────→ socket 缓冲区 → 网卡
        (DMA)        (CPU 不参与)                 (DMA)
```

**这就是“消费者读历史数据比读最新数据快”的原因**：历史数据在磁盘上，走 `sendfile` 零拷贝；最新数据不在页缓存里时，也要读磁盘，同样走 `sendfile`。

**但如果消费者和生产者的速度匹配，数据一直在页缓存里，读的时候连磁盘都不用碰。**

```bash
# 看 sendfile 是否生效
# Kafka 在 consumer 读取时打印
# transport=Sendfile

# 如果看到 transport=ZeroCopy(不生效) 或异常
# 检查是否启用了 SSL（SSL 会禁用零拷贝，必须走用户态加密）
```

::: warn 小心踩坑
**开启 SSL 后零拷贝失效。** 因为数据要加密，必须复制到用户态处理。实测 SSL 会让吞吐下降 30–50%，CPU 上升 2–3 倍。如果必须用 SSL，要相应减少单 broker 的分区数或增加 broker。
:::

## 8.5 保留策略：容量规划的核心

```properties
# 按时间
log.retention.hours=168           # 7 天（默认）
log.retention.minutes=             # 优先级更高
log.retention.ms=

# 按大小
log.retention.bytes=-1            # 默认 -1 = 不限

# 按起始 offset（很少用）
log.retention.check.interval.ms=300000   # 5 分钟检查一次
```

**两个条件是"与"还是"或"？**

```text
实际上：**任意一个满足就删除**
  超过 log.retention.hours → 删
  超过 log.retention.bytes → 删

所以设了 log.retention.bytes 之后，实际保留时长可能远小于配置的时间。
```

### 容量计算公式

```text
单 partition 所需磁盘 = 写入速率(MB/s) × 保留时长(s) × 副本数

例：orders topic，3 分区，每分区 5 MB/s，保留 7 天，3 副本
  单分区 = 5 × 86400 × 7 = 3,024,000 MB ≈ 2.9 TB
  ⚠️ 一个分区 2.9TB？这不合理

正确算法：
  总写入 = 15 MB/s（3 分区合计）
  单副本 = 15 × 86400 × 7 / 1024 / 1024 ≈ 8.7 TB
  三副本 = 26 TB
  
  一个 broker 上如果只有 1/3 的分区，约 8.7 TB
```

**关键提醒**：上面的 `8.7 TB` 是压缩后的量。如果不压缩，实际大 3–10 倍。

```properties
compression.type=producer        # 保留生产者的压缩（推荐）
# 或者服务端统一
compression.type=lz4
```

| 压缩算法 | 压缩率 | CPU | 适用 |
|---|---|---|---|
| `none` | 1x | 0 | 不推荐 |
| `gzip` | 3–5x | 高 | 带宽极度受限 |
| `snappy` | 2–3x | 低 | 通用 |
| `lz4` | 2.5–4x | **很低** | **推荐默认** |
| `zstd` | 4–8x | 中 | 存储成本敏感 |

**LZ4 通常是最优点**：压缩率接近 snappy 但更快，Kafka 2.1+ 支持。

### 保留策略的“隐形坑”

```text
log.retention.hours=168 但 log.segment.bytes=1GB
→ 只有整个 segment 都过期才会被删
→ 一个写得很慢的 partition，最后一个 segment 可能包含 7 天前的消息
→ 实际保留时长 = 配置 + 最长 segment 滚动时间
```

```bash
# 检查真实的 segment 时间跨度
ls -la --time-style=full-iso /var/lib/kafka/data/orders-0/*.log | head -5

# 检查是否有"超期未删"的 segment
find /var/lib/kafka/data -name '*.log' -mtime +8 -ls | head
```

## 8.6 磁盘选择与 RAID

```text
三种主流方案：
──────────────────────────────────────────────
① JBOD（每块盘独立用，Kafka 自己管多目录）
   log.dirs=/data1/kafka,/data2/kafka,...,/data12/kafka
   优点：故障隔离（坏一块盘只影响 1/12 分区）；无需 RAID 卡
   缺点：需要 Kafka 的目录分配策略合理
   → 大集群首选

② RAID 10
   优点：单盘故障无损，运维简单
   缺点：成本高（50% 冗余）；一块盘坏重建期间性能骤降
   → 小集群、追求简单

③ RAID 5/6
   不推荐：写惩罚严重（4/6 倍），重建时间长（几 TB 盘重建要几十小时）
   重建期间性能和故障风险都不可接受
   → Kafka 上不要用
```

### JBOD 的目录分配

```properties
log.dirs=/data1/kafka,/data2/kafka,/data3/kafka,/data4/kafka
```

**Kafka 的策略**：

```text
① 新建 partition 时，选"当前分区数最少的目录"
② 如果分区数相同，选"可用空间最多的目录"
③ 如果某目录所在磁盘故障，Kafka 会把该目录标记为 offline
```

**问题**：这个策略只在**创建时**平衡，已有的 partition 不会迁移。所以扩容磁盘后，新盘只分到新 partition，老盘仍然是满的。

```bash
# 检查目录间的均衡
du -sh /data*/kafka
# 20G /data1/kafka
# 180G /data2/kafka     ← 严重不均
# 20G /data3/kafka

# 用 kafka-reassign-partitions 做迁移
kafka-reassign-partitions.sh --bootstrap-server localhost:9092 \
  --reassignment-json-file plan.json --execute
```

### 磁盘数量与吞吐

```text
经验值（HDD，7200rpm）：
  单盘顺序写：120–180 MB/s
  单盘随机写：80–120 IOPS

Kafka 场景（顺序写 + 页缓存）：
  单盘实际能提供约 100 MB/s 的稳定写入
  12 块盘 → 约 1.2 GB/s（但受网络限制，通常 10GbE = 1.25 GB/s 是瓶颈）
```

**所以常见的配置是**：12 块 HDD + 万兆网卡，网络先到瓶颈，磁盘还有余量。

**如果换成 NVMe**：单盘 3 GB/s，12 块盘远超网络，瓶颈在网络。这时候要么上 25GbE/100GbE，要么减少盘数。

## 8.7 一个真实的容量估算

```text
业务输入：
  - 日订单 300 万
  - 每条订单消息约 2KB（JSON，未压缩）
  - 峰值 QPS 是均值的 5 倍
  - 保留 7 天
  - 3 副本

计算：
  日均消息量 = 300 万 × 2KB = 6 GB/天（未压缩）
  7 天 = 42 GB（未压缩，单副本）
  LZ4 压缩（约 3x）= 14 GB（单副本）
  3 副本 = 42 GB

  → 这台 broker 只需要 42GB？太小了

判断：这个 topic 的容量不是问题，
      问题是"300万条/天"的分区数够不够
      峰值 QPS = 300万 / 86400 × 5 ≈ 174 条/秒
      单分区 174 QPS 完全够，3 分区绰绰有余
```

**这个例子说明：大部分业务的 Kafka 容量不是问题，问题在别处（分区数、消费积压、rebalance）。**

**真正吃容量的是这几类**：

```text
① 行为日志 / 埋点
   每秒 50 万条 × 500 字节 = 250 MB/s
   1 天 = 21 TB（未压缩）
   → 必须压缩 + 缩短保留期，或者用分层存储

② CDC（数据库变更捕获）
   全表更新会导致 binlog 暴涨
   一个批量 UPDATE 影响 100 万行 → 100 万条 CDC 消息

③ 大消息体
   单个消息 1MB，每秒 1000 条 = 1 GB/s
   → 消息体应该外置（存对象存储，消息里只放引用）
```

```properties
# 大消息的硬限制
message.max.bytes=1048588            # broker 端，默认约 1MB
replica.fetch.max.bytes=1048576      # 副本同步的上限
max.request.size=1048576             # 生产者端
fetch.max.bytes=52428800             # 消费者一次拉取的上限

# 四个必须一起调，否则会卡在某个环节
```

::: tip 一句话记住
Kafka 的三件套：**顺序写（决定吞吐）、页缓存（决定读性能）、零拷贝（决定网络效率）**。
容量规划先算压缩率，性能问题先看分区数和文件句柄。
:::

::: warn 小心踩坑
- **`ulimit -n` 默认 1024 是定时炸弹**，Kafka 启动就该检查。
- **`log.retention.bytes` 和 `log.retention.hours` 是"或"关系**，设了前者实际保留可能远小于预期。
- **开 SSL 会禁用零拷贝**，吞吐下降 30–50%。
- **RAID 5/6 不要用在 Kafka 上**，写惩罚和重建风险都不可接受。
- **JBOD 只在创建时平衡**，老盘不会自动腾空。
:::

::: note 补充说明
Kafka 3.6 引入的 KRaft 模式不再依赖 ZooKeeper，元数据存在内部的 `@metadata` topic 里。这个改动让 controller 选举快了很多（秒级降到毫秒级），也让集群规模上限从几千分区提到了百万级。但 KRaft 的运维要点不同——`controller.quorum.voters` 配错会导致集群无法形成 quorum，这个在 3.x 早期版本里踩坑的人不少。
:::

::: do 动手试试
观察 segment 的滚动和索引：

```bash
# 1. 创建一个 segment 很小的 topic，快速看到滚动
kafka-topics.sh --bootstrap-server localhost:9092 --create --topic seg-test \
  --partitions 1 --replication-factor 1 \
  --config segment.bytes=1048576

# 2. 灌入数据
seq 1 100000 | kafka-console-producer.sh --bootstrap-server localhost:9092 --topic seg-test

# 3. 看目录
ls -la /var/lib/kafka/data/seg-test-0/

# 4. 用 kafka-dump-log 看消息结构
kafka-dump-log.sh --files /var/lib/kafka/data/seg-test-0/00000000000000000000.log \
  --print-data-log --deep-iteration | head -20

# 5. 看索引内容
kafka-dump-log.sh --files /var/lib/kafka/data/seg-test-0/00000000000000000000.index
```
:::
