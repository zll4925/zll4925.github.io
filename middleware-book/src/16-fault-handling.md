<!-- part: 五、故障、容量与热点 -->

# 第 16 章　中间件故障的通用处置流程

> 中间件出事的时候，最难的不是修，是**判断该修哪个**。因为中间件故障几乎总是“四层同时报警”：网络、中间件、下游、上游。这一章给一条能在五分钟内锁定层级的路径。

## 16.1 五分钟定位法

```text
T+0    收到告警
T+30s  确认是"某个中间件"还是"整个系统"
T+1min 确认中间件是"活着但不干活"还是"已经死了"
T+2min 确认是"中间件自身问题"还是"上下游问题"
T+3min 确认是"容量问题"还是"功能问题"
T+4min 决定"就地修复"还是"切换/降级"
T+5min 执行
```

### T+0：告警是不是真的

```bash
# 三条命令确认中间件还活着
redis-cli -h HOST -p 6379 ping
kafka-broker-api-versions.sh --bootstrap-server HOST:9092 | head -1
curl -s 'HOST:9200/_cluster/health'

# 如果都不通，先看进程
systemctl status redis kafka elasticsearch
ps aux | grep -E 'redis|kafka|elastic'
```

**“连不上”有三种可能**：

```text
① 进程挂了 → 重启（但要先确认数据安全）
② 进程活着但端口不通 → 网络/防火墙/绑定地址
③ 进程活着、端口通但没响应 → 卡住了（GC、死锁、OOM 边缘）
```

### T+1：活着但不干活 vs 已经死了

```text
"活着但不干活"的特征：
  - 进程在，端口通，PING 有响应
  - 但业务指标崩了（QPS 归零、延迟暴涨、命中率跌）
  - 常见原因：内存满在淘汰、CPU 被打满、主线程被阻塞、副本追不上

"已经死了"的特征：
  - 端口不通，或者连接被拒
  - 常见原因：OOM killed、崩溃、被 systemd 重启
```

```bash
# Redis：活着但不干活的检查
redis-cli info stats | grep -E 'instantaneous_ops_per_sec|rejected_connections|evicted_keys'
redis-cli info cpu
redis-cli info memory | grep -E 'used_memory_human|maxmemory_human|mem_fragmentation_ratio'
redis-cli client list | head -20       # 看有没有 blocked / idle 很久的

# Kafka：活着但不干活的检查
kafka-topics.sh --bootstrap-server HOST:9092 --describe --under-replicated-partitions | wc -l
kafka-consumer-groups.sh --bootstrap-server HOST:9092 --list | head
# JMX：RequestQueueSize、UnderReplicatedPartitions、IsrShrinksPerSec

# ES：活着但不干活的检查
curl -s 'HOST:9200/_cluster/health?pretty'
curl -s 'HOST:9200/_cat/thread_pool?v&h=node,name,active,queue,rejected'
```

### T+2：自身问题 vs 上下游

```text
判断方法：看"中间件视角的指标"是否正常

如果中间件自身指标正常，但业务报错：
  → 问题在上下游（应用配置错、网络、数据格式）

如果中间件自身指标异常：
  → 继续往下查是哪类异常
```

```bash
# Redis：自身指标正常的样子
instantaneous_ops_per_sec 正常范围
rejected_connections:0
blocked_clients:0
evicted_keys 不增长
latest_fork_usec < 50000

# 任何一个异常，都是"自身问题"
```

### T+3：容量问题 vs 功能问题

```text
容量问题：
  内存/CPU/磁盘/连接数/带宽 到顶
  → 扩容、限流、清理

功能问题：
  资源都够，但行为不对
  → 配置错、代码 bug、数据异常、版本问题
```

```bash
# 容量问题的典型指标
redis-cli info memory | grep used_memory_human          # 接近 maxmemory
redis-cli info clients | grep connected_clients          # 接近 maxclients
redis-cli info stats | grep evicted_keys                 # 在增长 ← 最明确的信号

# 功能问题的典型表现
# 资源都正常，但：
#   - 某个命令报错
#   - 某个 key 读不到
#   - 某个 topic 消费不了
```

### T+4：修还是切

```text
就地修复的条件：
  ✓ 原因已明确
  ✓ 修复动作 < 5 分钟
  ✓ 修复过程不会加重故障

切换/降级的条件：
  ✗ 原因不明，或者修复要 > 5 分钟
  ✗ 修复动作有风险（比如重启会丢数据）
  ✓ 有可用的备用路径
```

**经验：不确定的时候，先降级保住业务，再慢慢查。** 业务恢复之后，你有大把时间做根因分析。

## 16.2 五类故障的具体处置

### 类型一：内存/磁盘满

**Redis 内存满**

```bash
# 判断
redis-cli info memory | grep -E 'used_memory_human|maxmemory_human'
redis-cli info stats | grep evicted_keys

# 如果 evicted_keys 在涨 → 正在淘汰
# 紧急处理（按顺序）：
# ① 找出大 key，删掉明显不用的
redis-cli --bigkeys -i 0.1
redis-cli memory usage <bigkey>
redis-cli unlink <bigkey>

# ② 清理已过期的 key（往往能回收大量内存）
redis-cli --scan --pattern '*' --count 1000 | while read k; do
  [ "$(redis-cli pttl "$k")" = "-2" ] && redis-cli unlink "$k"
done

# ③ 收紧 TTL（如果业务允许）
# ④ 扩容（从库提升 / 加内存）
```

**Kafka 磁盘满**

```bash
# 判断
df -h /var/lib/kafka
du -sh /var/lib/kafka/data/*  # 但会扫很久

# 紧急处理：
# ① 缩短保留时间（立刻生效，下一轮清理就会删）
kafka-configs.sh --alter --entity-type topics --entity-name <hot-topic> \
  --add-config retention.ms=86400000
# 注意：log.retention.check.interval.ms 默认 5 分钟，要等

# ② 立刻触发清理（把检查间隔改小）
kafka-configs.sh --alter --entity-type brokers --entity-name 0 \
  --add-config log.retention.check.interval.ms=30000

# ③ 手工删除最老的 segment（危险，只在紧急时）
#    必须先确认这些 segment 不在 ISR 中被需要
```

**“手工删 segment”是最后手段**，因为：

```text
① 如果删的是 leader 上还在服务的 segment → 消费 offset 超界
② 如果删的 segment 还有副本在 ISR → 副本同步错乱
③ controller 的元数据会不一致

正确做法：改 retention 让它自己删
```

### 类型二：连接数打满

```bash
# Redis
redis-cli info clients
# connected_clients:10000
redis-cli config get maxclients
# maxclients 10000    ← 到顶了

# 找出谁在占连接
redis-cli client list | awk '{print $2, $3, $5, $9}' | sort | uniq -c | sort -rn | head
# addr=10.0.0.5:12345    ← 同一 IP 大量连接 = 连接池配置过大或泄漏

# 紧急处理
redis-cli config set maxclients 20000    # 临时放宽（注意内存）
redis-cli client kill addr 10.0.0.5:12345  # 杀特定连接
```

```text
根因通常是：
① 连接池 maxTotal 设太大（每个实例 200 × 50 实例 = 1 万）
② 没复用连接（每次请求都 new 一个 Jedis）
③ 连接泄漏（忘了 close）
```

### 类型三：主线程/关键线程被阻塞

**Redis 慢命令**

```bash
# 慢日志
redis-cli slowlog get 20

# 输出示例
# 1) 1) (integer) 1234                      ← 日志 ID
#    2) (integer) 1700000000                ← 时间戳
#    3) (integer) 823451                    ← 耗时（微秒）= 823ms
#    4) 1) "KEYS"                           ← 命令
#       2) "*"
#    5) "10.0.0.5:12345"                    ← 客户端
#    6) "app-worker"

# 立刻处理：如果是应用发起的，改代码或限流
# 如果是某个客户端，可以 KILL
redis-cli client kill addr 10.0.0.5:12345
```

**排查“为什么慢”**：

```bash
# 实时看正在执行什么（Redis 没有这个功能，只能靠 monitor，慎用）
redis-cli --latency-history -i 1
redis-cli --intrinsic-latency 100
# 输出：max latency so far: 342 microseconds
# 如果这个值 > 1000，说明是系统层面的问题（CPU、内存、NUMA）

# 用 perf 抓栈（Linux）
perf top -p $(pgrep redis-server)
```

**Kafka request queue 积压**

```bash
# JMX 指标
kafka-run-class.sh kafka.tools.JmxTool \
  --object-name 'kafka.network:type=RequestChannel,name=RequestQueueSize' \
  --jmx-url service:jmx:rmi:///jndi/rmi://localhost:9999/jmxrmi \
  --one-time true

# 值 > 500 且持续 → 请求处理不过来
# 原因：
#   ① num.io.threads 不够
#   ② 磁盘慢（写日志文件）
#   ③ 某个 topic 的大消息阻塞了
```

### 类型四：副本/集群状态异常

```bash
# Kafka：ISR 收缩
kafka-topics.sh --bootstrap-server HOST:9092 --describe --under-replicated-partitions

# 看是哪个 broker 上的副本落后
# 通常是某个 broker 的网络/磁盘问题
```

```bash
# ES：分片未分配
curl -s 'HOST:9200/_cluster/allocation/explain?pretty'

# 直接给出原因和决策链，比自己猜快得多
```

### 类型五：脑裂

```text
Redis 哨兵：可能出现新旧两个主
Kafka：可能出现两个 controller（ZK 时代）
ES：可能出现两个 master（split brain）

共同点：网络分区恢复后，要有一方被"清理"
```

```bash
# Redis 检查是否有两个主
redis-cli -h old-master info replication | grep role
redis-cli -h new-master info replication | grep role

# 如果两个都是 master → 脑裂
# 处理：把旧的降级（但要注意数据丢失）
redis-cli -h old-master replicaof new-master 6379

# 但更严重的：如果旧主在这期间接受了写入
# → 这些写入会丢失（replicaof 会清空旧主的数据）
# → 需要业务侧确认能否接受
```

## 16.3 降级策略：中间件挂了业务怎么办

```text
降级的核心原则：**让业务"以更差的方式继续"，而不是"完全不可用"**
```

### 缓存不可用

```java
// 三种降级路径
① 本地缓存兜底（最优先）
   if (redisDown) return localCache.get(key);

② 直查数据库 + 强限流
   if (redisDown) {
       if (!rateLimiter.tryAcquire()) return defaultValue;
       return db.query(key);
   }

③ 返回兜底数据
   if (redisDown) return StaticFallback.get(key);
```

### 消息队列不可用

```java
// 生产端
① 本地落库（outbox 表），等 MQ 恢复后补发
② 直接同步调用下游（如果下游能扛）
③ 丢弃 + 记录（对于非关键消息）

// 消费端
① MQ 不可用时消费者自然停止，恢复后继续（自动的）
② 但要注意积压消化期的限速
```

### ES 不可用

```text
① 搜索功能降级为"数据库模糊查询"（慢但不空）
② 返回"搜索暂不可用"的友好提示
③ 缓存热门查询结果
```

## 16.4 一个完整的处置案例

### 现象

```text
14:30  告警：订单接口 p99 延迟从 200ms 涨到 8 秒
14:31  告警：MySQL QPS 从 1.2 万涨到 6 万
14:32  告警：Redis 命中率从 96% 掉到 42%
14:33  告警：Redis 某节点 CPU 95%
```

### 处置过程

```text
T+0（14:33）确认 Redis 活着
  redis-cli ping → PONG
  → 活着，但指标异常

T+30s 判断是"活着但不干活"
  redis-cli info
  used_memory: 15.8G
  maxmemory: 16G
  → 内存 98.75%，快到顶
  evicted_keys 在快速增长
  instantaneous_ops_per_sec: 从 8 万掉到 2 万
  → 命中率崩是因为 key 被淘汰

T+1min 定位到根因：内存满，开始淘汰
  为什么内存突然涨？查最近 1 小时的 used_memory 曲线
  → 12:00 开始线性增长，14:20 到达 16G
  → 有个新功能在 12:00 上线

T+2min 紧急止血
  ① 立刻扩容：不能（云上要重建实例）
  ② 清理：找大 key
     redis-cli --bigkeys
     → 发现 report:daily:2024-01-01 是个 800MB 的 Hash
     原因：新功能把报表结果缓存进了 Redis，没设 TTL
     
  ③ 删掉大 key
     redis-cli unlink report:daily:2024-01-01
     → 内存降到 14.2G，命中率开始回升

T+4min 验证
  命中率 42% → 78% → 92%
  MySQL QPS 从 6 万降到 1.5 万
  接口 p99 从 8s 降到 400ms

T+10min 完全恢复
  命中率 96%，一切正常
```

### 复盘的三条改进

```text
① 新功能的缓存必须设 TTL（代码审查清单加一条）
② 加"单 key 超过 100MB"的告警（现在只有总内存告警）
③ 加"内存增长率"告警（每小时增长 > 5% 就报）
```

::: tip 一句话记住
**中间件故障的判断顺序：活着吗 → 在干活吗 → 自己有问题还是上下游 → 容量还是功能 → 修还是切。**
每一步都有明确的命令，不要凭直觉。凭直觉的第一反应通常是"重启"，而重启往往让故障扩大。
:::

::: warn 小心踩坑
- **重启不是修复，是第二次故障的开始**（缓存空、rebalance、副本重建）。
- **先降级再排查**，业务恢复之后你有的是时间。
- **`evicted_keys` 增长是最明确的“内存不够”信号**，比 used_memory 占比更早、更准。
- **手工删 Kafka segment 会破坏元数据一致性**，只改 retention。
- **脑裂恢复时，降级旧主会清空它的数据**，要先确认那部分写入能否接受丢失。
:::

::: note 补充说明
“中间件故障”有一半其实是“应用使用中间件的方式有问题”：连接池过大、没有超时、没有降级、没有幂等。所以中间件团队和应用团队要有共同的 SLO——中间件团队保证“可用”，应用团队保证“中间件不可用时业务能降级”。缺一半都不算完整。
:::

::: do 动手试试
写一个你自己的“中间件健康检查脚本”，把这五步自动化：

```bash
#!/bin/bash
# /usr/local/bin/mw-health.sh
check_redis() {
  local h=$1
  local pong; pong=$(redis-cli -h "$h" ping 2>/dev/null)
  [ "$pong" != "PONG" ] && { echo "REDIS $h: DOWN"; return; }
  local mu mm ev
  mu=$(redis-cli -h "$h" info memory | awk -F: '/^used_memory:/{print $2}' | tr -d '\r')
  mm=$(redis-cli -h "$h" info memory | awk -F: '/^maxmemory:/{print $2}' | tr -d '\r')
  ev=$(redis-cli -h "$h" info stats | awk -F: '/^evicted_keys:/{print $2}' | tr -d '\r')
  echo "REDIS $h: UP mem=$((mu/1024/1024))MB/$((mm/1024/1024))MB evicted=$ev"
}

check_kafka() {
  local h=$1
  local out; out=$(kafka-broker-api-versions.sh --bootstrap-server "$h" 2>/dev/null | wc -l)
  [ "$out" -eq 0 ] && { echo "KAFKA $h: DOWN"; return; }
  local urp; urp=$(kafka-topics.sh --bootstrap-server "$h" --describe --under-replicated-partitions 2>/dev/null | wc -l)
  echo "KAFKA $h: UP brokers=$out under_replicated=$urp"
}

check_redis "${1:-127.0.0.1}"
check_kafka "${2:-127.0.0.1:9092}"
```
:::
