<!-- part: 二、Redis -->

# 第 6 章　Cluster：分片、槽位与迁移

> 单机内存装不下的时候上 Cluster。它把 16384 个槽分到多个节点上，看起来简单——但 `CROSSSLOT`、`MOVED`、`ASK`、迁移卡住，每一个都够查半天。

## 6.1 16384 个槽为什么是这个数

```text
Redis Cluster 的 key 分片：
slot = CRC16(key) % 16384
```

**为什么是 16384 而不是 65536？** 作者 antirez 给过解释：

```text
① 心跳包大小：每个节点在 PING/PONG 里携带自己的槽位图（bitmap）
   16384 位 = 2KB，65536 位 = 8KB
   节点数 100 时，每秒心跳流量差 600KB —— 明显

② 集群规模：Redis Cluster 设计上限约 1000 个节点
   16384 个槽分给 1000 个节点，每节点 16 个槽，够用
   65536 个槽在这个规模下没必要

③ 位图压缩：16384 位配合简单的压缩算法，心跳包能在 2KB 以内
```

**实际影响**：如果你的集群只有 6 个节点，16384 个槽意味着每个节点 2730 个槽——槽的粒度足够细，迁移动静不大。

## 6.2 槽与节点：三种状态

```text
① 已分配（assigned）：某个槽属于某个节点，该节点是槽的 owner
② 迁移中（migrating）：源节点标记"这个槽我正在往外迁"
③ 导入中（importing）：目标节点标记"这个槽我正在接收"
```

```bash
# 查看集群状态
redis-cli --cluster check 10.0.0.1:6379

# 输出示例
# 10.0.0.1:6379 (abc123...) -> 2730 keys | 5461 slots | 1 slaves.
# 10.0.0.2:6379 (def456...) -> 2700 keys | 5461 slots | 1 slaves.
# 10.0.0.3:6379 (ghi789...) -> 2680 keys | 5462 slots | 1 slaves.
# [OK] All 16384 slots covered.

# 查看某个槽的归属
redis-cli -c -p 6379 cluster countkeysinslot 1234
redis-cli -c -p 6379 cluster getkeysinslot 1234 100
```

## 6.3 MOVED 与 ASK：两种重定向的区别

这是 Cluster 客户端必须正确处理的两件事，也是很多客户端 bug 的来源。

### MOVED：槽永久搬走了

```text
客户端 → 节点 A：GET foo
节点 A → 客户端：-MOVED 3999 10.0.0.2:6379
含义：这个槽现在永远归 B 了，以后直接找 B
客户端行为：更新本地槽位缓存 → 重连 B → 重新发请求
```

### ASK：槽正在搬，这个 key 已经过去了

```text
客户端 → 节点 A：GET foo
节点 A → 客户端：-ASK 3999 10.0.0.2:6379
含义：槽还在迁移中，但 foo 这个 key 已经搬到 B 了
客户端行为：给 B 发 ASKING，然后发 GET foo（**只这一次**）
           **不更新**本地槽位缓存
```

```text
MOVED vs ASK
─────────────────────────────────────────
MOVED：槽的归属变了，缓存要更新，以后都去新节点
ASK：  只有这一个 key 过去了，缓存不动，下次还去老节点问
       （老节点如果发现这个 key 没了，会自己再 MOVED）
```

**客户端如果搞错 ASK/MOVED，会出现**：

```text
把 ASK 当 MOVED → 客户端缓存错误，后续请求全打到错的节点 → 全部 MOVED 回来 → 请求量翻倍
把 MOVED 当 ASK → 每次都多一次 ASKING 往返 → 延迟翻倍
不发 ASKING 直接发命令 → 目标节点返回 MOVED → 死循环
```

### 用 redis-cli 观察

```bash
# -c 参数让 redis-cli 自动处理重定向
redis-cli -c -p 6379 set foo bar

# 不加 -c 会直接看到 MOVED
redis-cli -p 6379 set foo bar
# (error) MOVED 12182 10.0.0.2:6379
```

## 6.4 槽迁移：完整流程

```text
把槽 100 从节点 A 迁到节点 B
──────────────────────────────────────────
① B 执行 CLUSTER SETSLOT 100 IMPORTING <A-id>
   → B 标记：槽 100 正在从 A 导入

② A 执行 CLUSTER SETSLOT 100 MIGRATING <B-id>
   → A 标记：槽 100 正在迁往 B

③ 循环：从 A 取槽 100 的 key，逐个 MIGRATE 到 B
   CLUSTER GETKEYSINSLOT 100 100
   对每个 key 执行 MIGRATE <B-host> <B-port> "" 0 5000 KEYS <key>

④ 迁移完成后，通知所有节点：
   CLUSTER SETSLOT 100 NODE <B-id>
   （A、B 都要执行，或者用 redis-cli --cluster reshard 自动完成）
```

### MIGRATE 的语义

```bash
MIGRATE host port key destination-db timeout [COPY] [REPLACE] [KEYS key1 key2 ...]
```

```text
默认行为：迁移成功后**删除源 key**（原子性的：DUMP + RESTORE + DEL）
COPY：保留源 key（用于调试）
REPLACE：目标已有同名 key 时覆盖
timeout：毫秒，超时会失败但源 key 不保证还在（可能已删）
```

**MIGRATE 是阻塞的**：迁移一个 key 期间，源节点和目标节点都被阻塞（单线程）。所以大 key 迁移会造成卡顿。

```bash
# 迁大 key 时的风险
# 一个 50MB 的 Hash，MIGRATE 期间源节点阻塞 200ms+
# 如果这个槽上有很多大 key，迁移期间 QPS 明显下降
```

### 迁移卡住的原因

```text
① 目标节点内存满 → MIGRATE 报 OOM，key 迁不过去，循环重试
② 网络不通 → timeout
③ 目标节点有同名 key 且没加 REPLACE → 报错
④ 大 key 迁移超时 → 部分成功，槽状态混乱
⑤ 迁移过程中有新的写入 → 新 key 写到了源节点，需要再次迁移
```

**第 ⑤ 点是关键：迁移不是原子的快照，是持续追赶。**

```text
迁移流程实际是：
  while 槽里还有 key:
    取 100 个 key → MIGRATE
  → 但客户端还在往槽 100 写新 key（因为槽的 owner 还是 A）
  → 所以必须在"某一刻"停止写入

停止写入的方式：
  迁移完大部分后，SETSLOT NODE 切走所有权
  此时客户端会收到 MOVED，新写入直接去 B
  但 A 上可能还有少量残留 key → 会在 A 上成为"孤儿"
```

`redis-cli --cluster reshard` 会处理这个：迁移完 key 后，再检查一遍有没有残留，有就再迁一次。

## 6.5 CROSSSLOT：跨槽操作的限制

```bash
redis-cli -c set user:1:name tom
redis-cli -c set user:1:age 28

# 这两个 key 的槽：
# CRC16("user:1:name") % 16384 = ？
# CRC16("user:1:age")  % 16384 = ？
# 大概率不同槽！
```

```bash
redis-cli -c mget user:1:name user:1:age
# (error) CROSSSLOT Keys in request don't hash to the same slot
```

**所有多 key 命令都受限**：`MGET`、`MSET`、`SUNION`、`SINTERSTORE`、`RENAME`、事务 `MULTI`、Lua 脚本访问多个 key。

### 解法：hash tag

```text
规则：key 里如果有 {...}，只有 {...} 内部参与 CRC16 计算

{user:1}:name  →  CRC16("user:1") → 槽 X
{user:1}:age   →  CRC16("user:1") → 槽 X    ← 同槽！
{user:1}:orders → CRC16("user:1") → 槽 X    ← 同槽！
```

```bash
# 改造后
redis-cli -c mset "{user:1}:name" tom "{user:1}:age" 28
redis-cli -c mget "{user:1}:name" "{user:1}:age"
# 1) "tom"
# 2) "28"
```

```lua
-- Lua 脚本也能操作同一槽的多个 key
-- KEYS[1] 和 KEYS[2] 必须以相同的 hash tag 开头
local t = redis.call('HGETALL', KEYS[1])
if #t > 0 then
  redis.call('HSET', KEYS[2], unpack(t))
end
return #t
```

### hash tag 的副作用

```bash
# 全部用同一个 tag 会导致所有 key 到同一个节点
{user}:1  {user}:2  {user}:3 ... {user}:1000000
         ↑ 全在同一个槽！一个节点扛全部
```

**这是“为了跨槽操作而把所有数据塞进一个槽”的经典错误。**

**正确的 tag 设计**：

```text
① tag 的粒度 = 需要原子操作的 key 组
   {order:1001}:items, {order:1001}:total    ← 同一个订单的 key 同槽
   {order:1002}:items, {order:1002}:total    ← 不同订单不同槽

② tag 的基数要足够大
   {user}:xxx  →  基数 1，灾难
   {user:1234}:xxx  →  基数 = 用户数，正常

③ 如果某个 tag 特别热（比如 {hot}:counter），
   考虑把它单独放到一个专门节点，或者干脆不用 Cluster 存
```

## 6.6 客户端侧的关键配置

### 拓扑刷新

```yaml
# Spring Data Redis / Lettuce
spring:
  redis:
    cluster:
      nodes:
        - 10.0.0.1:6379
        - 10.0.0.2:6379
        - 10.0.0.3:6379
      max-redirects: 5
```

**Lettuce 的拓扑刷新机制**：

```java
// 默认：
// - 每 60 秒刷新一次拓扑
// - 收到 MOVED 时触发一次立即刷新（adaptive refresh）
// - 收到连接断开时触发刷新

// 常见问题：拓扑刷新太慢导致 MOVED 风暴
ClusterTopologyRefreshOptions.builder()
    .enablePeriodicRefresh(Duration.ofSeconds(30))       // 缩短周期
    .enableAllAdaptiveRefreshTriggers()                   // 所有触发都刷新
    .adaptiveRefreshTriggersTimeout(Duration.ofSeconds(5))
    .build();
```

```text
MOVED 风暴的样子：
- 客户端缓存了旧拓扑（以为槽 X 在 A）
- 每次请求都收到 MOVED 到 B
- 客户端刷新拓扑，但刷新时走了缓存/限流
- 请求量因为重定向翻倍
- 大量 MOVED 让节点 CPU 升高，进一步拖慢拓扑刷新
```

**监控客户端侧的 MOVED/ASK 计数**，Lettuce 有指标可以暴露。

### 批量操作的两种写法

```java
// 错误：跨槽 MGET
List<String> keys = List.of("a:1", "b:2", "c:3");
redisTemplate.opsForValue().multiGet(keys);
// 抛 CROSSSLOT 或者退化成 N 次单 key 请求

// 正确一：改 key 设计，加共同 tag
List<String> keys = List.of("{p}:a:1", "{p}:b:2", "{p}:c:3");

// 正确二：客户端分片后并发请求
Map<Integer, List<String>> bySlot = keys.stream()
    .collect(Collectors.groupingBy(k -> JedisClusterCRC16.getSlot(k)));
List<Object> results = new ArrayList<>();
bySlot.values().forEach(group -> {
    results.addAll(pipelineCommands(group));   // 每组用 pipeline 并发
});
```

**正确二的关键是并发**：串行 N 组请求，延迟是 N 倍；并发则是 1 倍（受最慢那组限制）。

## 6.7 集群脑裂：Cluster 版的“两个主”

```text
场景：3 主 3 从，其中一个主节点 A 与集群失联（网络分区）
      但 A 的从库还在、A 自身还在服务
      
      A 上还挂着一些客户端（同机房的），继续写入
      集群剩余节点认为 A 挂了，把 A 的从库提升为新主
      
      → 有新旧两个主同时接受写入
```

### Cluster 的防护：min-replicas-to-write

```conf
# 在主节点的配置里
min-replicas-to-write 1
min-replicas-max-lag 10
```

**含义**：如果主节点的健康从库数 < 1，或者从库的延迟 > 10 秒，**主节点拒绝写入**。

```bash
# 效果
redis-cli -c set foo bar
# (error) NOREPLICAS Not enough good replicas to write.
```

**这就是 Redis Cluster 的“自我隔离”机制**——失联的主节点发现自己没有从库了，主动停止服务，避免脑裂。

**但默认配置是不开的**（`min-replicas-to-write 0`）。这意味着默认情况下 Cluster 也可能脑裂。

```conf
# 生产建议
min-replicas-to-write 1
min-replicas-max-lag 10
```

### 集群失联的判定

```bash
# 集群状态
redis-cli -c -p 6379 cluster info
# cluster_state:ok                 ← ok / fail
# cluster_slots_assigned:16384
# cluster_slots_ok:16384
# cluster_slots_pfail:0
# cluster_slots_fail:0
# cluster_known_nodes:6
# cluster_size:3
# cluster_current_epoch:8
# cluster_my_epoch:2
# cluster_stats_messages_sent:123456
# cluster_stats_messages_received:123456
```

```text
cluster_state:fail 的两个原因：
① 有槽未分配（cluster_slots_assigned < 16384）
② 多数主节点失联（cluster_size 不足半数）

一旦 fail：所有写请求被拒绝，返回 CLUSTERDOWN
```

::: warn 小心踩坑
**`cluster-require-full-coverage yes`（默认）意味着任何一个槽不可用，整个集群拒绝服务。**
如果你希望“少数槽挂了，其他还能用”，设成 `no`。但这样客户端会遇到部分 key 不可用，需要业务层容忍。
:::

## 6.8 Cluster 运维速查

```bash
# 建集群（3 主 3 从）
redis-cli --cluster create \
  10.0.0.1:6379 10.0.0.2:6379 10.0.0.3:6379 \
  10.0.0.4:6379 10.0.0.5:6379 10.0.0.6:6379 \
  --cluster-replicas 1

# 加节点
redis-cli --cluster add-node 10.0.0.7:6379 10.0.0.1:6379                    # 加主节点
redis-cli --cluster add-node 10.0.0.8:6379 10.0.0.1:6379 --cluster-slave    # 加从节点

# 迁移槽（交互式）
redis-cli --cluster reshard 10.0.0.1:6379
# 会问：迁多少槽？给谁？从谁迁？

# 非交互式
redis-cli --cluster reshard 10.0.0.1:6379 \
  --cluster-from <source-node-id> \
  --cluster-to <target-node-id> \
  --cluster-slots 1000 \
  --cluster-yes

# 删除节点（必须先清空槽）
redis-cli --cluster del-node 10.0.0.1:6379 <node-id>

# 重新平衡（自动分配，谨慎用）
redis-cli --cluster rebalance 10.0.0.1:6379 --cluster-use-empty-masters

# 一致性检查
redis-cli --cluster check 10.0.0.1:6379

# 手动故障转移（测试用）
redis-cli -c -p 6379 cluster failover

# 查看所有节点
redis-cli -c -p 6379 cluster nodes
# <id> <ip:port@cport> <flags> <master> <ping-sent> <pong-recv> <config-epoch> <link-state> <slot>
```

### cluster nodes 输出解读

```text
abc123... 10.0.0.1:6379@16379 myself,master - 0 1699000000000 1 connected 0-5460
def456... 10.0.0.2:6379@16379 master - 0 1699000000001 2 connected 5461-10922
ghi789... 10.0.0.3:6379@16379 master - 0 1699000000002 3 connected 10923-16383
jkl012... 10.0.0.4:6379@16379 slave abc123... 0 1699000000003 1 connected
mno345... 10.0.0.5:6379@16379 slave def456... 0 1699000000004 2 connected
pqr678... 10.0.0.6:16379@16379 slave,fail? ghi789... 0 0 3 disconnected
                                                        ↑
                                      fail? = pfail（疑似下线）
                                      fail  = 确定下线
                                      handshake = 握手中
                                      noaddr = 地址未知
```

**必须监控 `fail?` 和 `fail` 的数量**：`fail?` 短暂出现正常，持续出现说明网络有问题。

::: tip 一句话记住
Cluster 的两个核心数字是 **16384 和 16379**。
16384 是槽数（决定分片粒度），16379 是集群总线端口（**防火墙必须开放，比 6379 大 10000**）。
防火墙只开了 6379 → 集群永远建不起来，或建好了永远 fail。
:::

::: note 补充说明
Redis 7.0 引入了 cluster sharding 的改进：无槽节点的复制、更快的槽迁移、`CLUSTER SLOTS` 返回更详细的信息。同时引入了 `cluster-port` 配置项，允许把集群总线端口从默认的 `port+10000` 改成别的值（在容器环境下很有用，因为端口范围受限）。
:::

::: do 动手试试
在本机搭一个 6 节点 Cluster，做一次真实的槽迁移：

```bash
# 用 redis-cli 自带的集群模式（需要 6 个不同的端口）
for p in 7001 7002 7003 7004 7005 7006; do
  mkdir -p /tmp/cluster/$p
  cat > /tmp/cluster/$p/redis.conf <<EOF
port $p
cluster-enabled yes
cluster-config-file nodes.conf
cluster-node-timeout 5000
appendonly yes
dir /tmp/cluster/$p
daemonize yes
logfile /tmp/cluster/$p/log
EOF
  redis-server /tmp/cluster/$p/redis.conf
done

# 建集群（yes 自动确认）
yes yes | redis-cli --cluster create \
  127.0.0.1:7001 127.0.0.1:7002 127.0.0.1:7003 \
  127.0.0.1:7004 127.0.0.1:7005 127.0.0.1:7006 \
  --cluster-replicas 1

# 验证
redis-cli --cluster check 127.0.0.1:7001

# 灌入数据，观察分布
for i in $(seq 1 10000); do echo "SET key:$i v$i"; done | redis-cli -c -p 7001 > /dev/null
redis-cli -c -p 7001 dbsize
redis-cli -c -p 7002 dbsize

# 迁 1000 个槽到 7002，观察 MOVED
redis-cli --cluster reshard 127.0.0.1:7001 \
  --cluster-from $(redis-cli -p 7001 cluster myid) \
  --cluster-to $(redis-cli -p 7002 cluster myid) \
  --cluster-slots 1000 --cluster-yes

# 期间用另一个终端不断读，观察 MOVED 和延迟
redis-cli -c -p 7001 --latency-history -i 1
```
:::
