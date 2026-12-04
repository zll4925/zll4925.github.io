<!-- part: 四、中间件与依赖故障 -->
# 第 9 章　Redis / MySQL 的故障注入

> 基础设施层的故障（网络、磁盘、CPU）是"看不见的敌人"；中间件层的故障是"看得见的敌人，但你不认识它"。Redis 慢了一毫秒不会报错，MySQL 主从延迟三十秒不会报错，MGR 少数派被踢出去不会报错——它们都以"业务偶发超时"的形式出现，被归到"网络抖动"里，然后不了了之。这一章把这两种最常见的有状态中间件拆开，讲清楚该注入什么、从哪儿注入、注入之后该看什么。

## 9.1 为什么中间件故障最难演练

先看一个真实的分诊过程。某个工作日下午三点，订单服务开始报错：

```
ERROR  [order-service] get user cart failed: redis timeout (3000ms)
ERROR  [order-service] get user cart failed: redis timeout (3000ms)
...
```

值班的人会怎么想？第一步看 Redis 监控——CPU 12%，内存 60%，连接数 800，QPS 平稳。第二步看网络——`ping` 0.2ms，无丢包。第三步看 Redis 日志——什么都没有。第四步开始怀疑应用。

真相可能是：某个运营脚本对一个大 key（100 万元素的 list）执行了 `LRANGE key 0 -1`，这一次命令阻塞了 Redis 主线程 **3.2 秒**。Redis 是单线程处理命令的，那 3.2 秒里所有其他客户端的命令都在排队。CPU 不高、内存不高、网络不抖、日志不报——所有常规监控都正常，因为**Redis 的问题不在资源上，在阻塞上**。

这就是中间件故障的第一个特性：

> **中间件的问题绝大多数不表现为"资源耗尽"，而表现为"阻塞传导"。**

再看第二个特性。MySQL 主库的 `innodb_flush_log_at_trx_commit=1`，某个批量任务一次提交了 20 万行。从库回放这个事务花了 40 秒。这 40 秒里：
- 主从延迟 40 秒
- 如果有读请求打到从库，读到的是 40 秒前的数据
- 如果业务用 `SELECT ... FOR UPDATE` 在从库上做（错误用法，但很常见），会读到旧值再做决策
- Binlog 堆积，磁盘写满的风险

监控上，`Seconds_Behind_Master` 会显示 40，但**它不会告警**，除非有人配了这个指标。更糟的是 MySQL 8.0 的并行复制下，`Seconds_Behind_Master` 可能显示 0 而实际数据还没追上——这个指标本身就有语义缺陷。

第三个特性，也是最要命的：

> **中间件有"状态"。状态意味着故障会残留。**

网络抖动过去了，请求自动恢复。但 Redis 主从切换后，如果哨兵选出的新主数据落后，那部分数据**永久丢失**。MySQL 主库宕机后，如果半同步降级成异步，那几秒的事务**永久丢失**。这些不是"恢复"，是"带着伤恢复"。

所以中间件演练的目标和基础设施不一样。基础设施演练问"挂多久"；中间件演练要问三个更细的问题：

| 问题 | 对应演练 |
|---|---|
| 慢了会怎样？ | 注入延迟/阻塞，看业务超时和降级 |
| 旧了会怎样？ | 注入复制延迟，看读到脏数据会做什么决策 |
| 少了会怎样？ | 注入节点丢失/脑裂，看数据一致性和补偿逻辑 |
| 换了会怎样？ | 注入主从切换，看连接池、DNS、客户端的行为 |

::: warn 不要用压测代替演练
压测是"加大流量看能扛多少"，演练是"制造故障看会怎么坏"。压测跑不出"主从切换时客户端连不上新主"，因为压测不会做切换。这两件事经常被混为一谈，导致压测报告很漂亮，故障时依然一塌糊涂。
:::

## 9.2 Redis 的六类故障

Redis 的故障可以按"故障发生在哪一层"分成六类，每类的注入手段和观测点都不一样。

### 9.2.1 阻塞型：单线程被一个大命令卡住

Redis 6.0 之后虽然是多线程 IO，但**命令执行仍然是单线程**。这意味着任何一个慢命令都会阻塞所有客户端。慢命令的来源：

```bash
# ═══ 在 Redis 上找出慢命令 ═══
# 1. 慢日志（默认阈值 10ms，生产建议改成 5ms）
redis-cli CONFIG SET slowlog-log-slower-than 5000
redis-cli SLOWLOG GET 20

# 输出格式：序号 / 时间戳 / 耗时(微秒) / 命令 / 客户端
# 1) 1) (integer) 128
#    2) (integer) 1733212345
#    3) (integer) 3210456        ← 3.21 秒！
#    4) 1) "LRANGE"
#       2) "cart:user:8823"
#       3) "0"
#       4) "-1"

# 2. 实时看正在执行的命令（关键：能看到阻塞中的命令）
redis-cli CLIENT LIST | awk '{print $2, $NF}' | sort -k2 -n -r | head

# 3. 看延迟基线（Redis 自己测的）
redis-cli --latency -h 10.0.1.20 -p 6379
# min: 0, max: 3, avg: 0.21 (2345 samples)
```

几种最常见的阻塞源，按危害排序：

| 命令 | 复杂度 | 10 万元素耗时 | 正确替代 |
|---|---|---|---|
| `KEYS *` | O(N) 全库 | 数秒~数十秒 | `SCAN` 游标迭代 |
| `LRANGE key 0 -1` | O(N) | 数百毫秒~数秒 | `LRANGE key 0 99` 分页 |
| `HGETALL bighash` | O(N) | 数百毫秒 | `HSCAN` + 分批 |
| `SMEMBERS bigset` | O(N) | 数百毫秒 | `SSCAN` |
| `DEL bigkey` | O(N) 同步释放 | 数百毫秒 | `UNLINK`（异步） |
| `FLUSHALL` | O(N) | 秒级 | `FLUSHALL ASYNC` |
| `ZRANGE key 0 -1 WITHSCORES` | O(log N + M) | 取决于 M | 限制 M |
| Lua 脚本里的循环 | 不可控 | 不可控 | 拆分、加超时 |
| `SORT` | O(N log N) | 秒级 | 在应用层排 |

::: tip 一句话记住
Redis 的慢，90% 不是"Redis 慢"，是"你让它干的活太重"。所有 O(N) 命令在大 key 上都是定时炸弹。
:::

**注入手段**：最真实的注入不是模拟延迟，而是**真的执行一个大命令**。

```bash
# ═══ 造一个大 key，然后真的去读它 ═══
# 注意：只在演练环境做，且确认这个 key 是演练专用的

# 1. 造 100 万元素的 list（用 pipeline 快速灌入）
python3 - <<'PY'
import redis
r = redis.Redis(host='10.0.1.20', port=6379, db=15)
pipe = r.pipeline(transaction=False)
for i in range(100):
    for j in range(10000):
        pipe.rpush('chaos:biglist', f'item-{i*10000+j}')
    pipe.execute()
print('done, len =', r.llen('chaos:biglist'))
PY

# 2. 测量这个命令的阻塞时长（关键：用 MONITOR 或 slowlog 量化）
redis-cli --latency-history -h 10.0.1.20 &
# 另一个终端：
time redis-cli LRANGE chaos:biglist 0 -1 > /dev/null
# real    0m2.847s     ← 这就是主线程被阻塞的时长
```

这个 2.847 秒里，其他所有客户端的命令都在排队。要证明这一点，同时开一个探针：

```bash
# ═══ 阻塞探针：每 10ms 发一个 PING，记录响应时间 ═══
python3 - <<'PY'
import redis, time, threading
r = redis.Redis(host='10.0.1.20', port=6379)
lat = []
def probe():
    while not stop:
        t0 = time.perf_counter()
        try:
            r.ping()
        except Exception as e:
            pass
        lat.append((time.perf_counter()-t0)*1000)
        time.sleep(0.01)

stop = False
t = threading.Thread(target=probe); t.start()
time.sleep(0.5)
# 此刻在另一个终端执行 LRANGE chaos:biglist 0 -1
time.sleep(4)
stop = True; t.join()
lat.sort()
print(f'PING 样本 {len(lat)}，P50={lat[len(lat)//2]:.2f}ms，'
      f'P99={lat[int(len(lat)*0.99)]:.2f}ms，MAX={lat[-1]:.2f}ms')
PY
# 典型输出：PING 样本 430，P50=0.18ms，P99=2891.44ms，MAX=2892.10ms
```

**要观测什么**：

| 观测点 | 正常 | 阻塞时 | 说明 |
|---|---|---|---|
| `instantaneous_ops_per_sec` | 平稳 | 掉到 0 然后反弹 | 命令排队 |
| `latency_percentiles_usec` | p99 < 1ms | p99 秒级 | 客户端感知 |
| 应用侧超时数 | 0 | 陡增 | 真正的影响 |
| Redis `connected_clients` | 平稳 | 上涨 | 客户端连不上新命令，连接堆积 |
| `blocked_clients` | 0~少量 | 上涨 | BLPOP 等阻塞命令 |

::: warn 这个演练最容易踩的坑
如果应用配了连接池 + 超时（比如 Jedis 3s 超时），那么 2.8 秒的阻塞**恰好不触发超时**，业务只是变慢，监控上看不出错误。等到阻塞变成 3.5 秒，又突然大面积报错。这种"阈值附近的悬崖"是最难排查的。

演练时要**故意测两次**：一次略低于超时阈值（看慢而不坏），一次略高于（看坏的时候的雪崩）。
:::

### 9.2.2 内存型：被淘汰、被 OOM、被碎片

Redis 的内存问题有三个层次，注入方式和影响完全不同。

**第一层：maxmemory 打满，触发淘汰**

```bash
# ═══ 查看当前策略 ═══
redis-cli CONFIG GET maxmemory
redis-cli CONFIG GET maxmemory-policy
# 生产最常见的两种：
#   allkeys-lru    → 所有 key 都参与淘汰（纯缓存场景）
#   volatile-lru   → 只淘汰有 TTL 的 key（缓存+持久混用场景）

# ═══ 注入：把内存灌到 95% ═══
python3 - <<'PY'
import redis
r = redis.Redis(host='10.0.1.20', port=6379, db=14)
info = r.info('memory')
target = int(info['maxmemory'] * 0.95)
cur = int(info['used_memory'])
size = 1024  # 每 key 1KB
n = (target - cur) // size
pipe = r.pipeline(transaction=False)
for i in range(n):
    pipe.setex(f'chaos:fill:{i}', 600, 'x'*size)
pipe.execute()
print(r.info('memory')['used_memory_human'], '/', r.info('memory')['maxmemory_human'])
PY

# ═══ 观察淘汰 ═══
watch -n1 'redis-cli INFO stats | grep evicted_keys'
# evicted_keys:0     → 开始增长就是从这一刻开始丢数据
```

这里最关键的问题不是"会不会淘汰"，而是"**淘汰掉的 key 是哪些**"。`allkeys-lru` 下，Redis 用的是**近似 LRU**（8.0 之前是采样 5 个 key 取最旧的），这意味着：

- 热点 key 被淘汰是有可能的，尤其当采样数小
- 冷 key 可能长时间留着（因为没被采样到）
- `volatile-lru` 下，如果所有 key 都没有 TTL，**淘汰会失败，写入直接报 OOM**

```bash
# ═══ 验证淘汰优先级是否合理 ═══
redis-cli --bigkeys
# 输出每个类型最大的 key，这些是最该设置 TTL 或分片的

# ═══ 关键：检查有没有不带 TTL 的 key ═══
redis-cli --scan --pattern '*' | head -100000 | \
  xargs -I{} redis-cli TTL {} | sort | uniq -c | sort -rn
# -1 的数量就是永不过期的 key 数
```

**第二层：写入被拒绝（OOM error）**

当 `maxmemory-policy` 是 `noeviction`，或者淘汰不到足够的 key 时：

```
(error) OOM command not allowed when used memory > 'maxmemory'.
```

这个错误是**同步返回给客户端的**，不会超时。业务代码如果没处理，会抛异常。演练时要专门验证：业务对这个异常做了什么？是降级读旧值，还是直接 500？

**第三层：RSS 与 used_memory 的差距（碎片）**

```bash
redis-cli INFO memory | grep -E 'used_memory_human|used_memory_rss_human|mem_fragmentation_ratio'
# used_memory_human:8.20G            ← Redis 自己认为用了 8.2G
# used_memory_rss_human:12.85G       ← 操作系统实际分配了 12.85G
# mem_fragmentation_ratio:1.57       ← 碎片率 1.57，偏高

# 判断标准：
#   1.0 ~ 1.5  正常
#   1.5 ~ 2.0  需要关注（尤其大内存实例）
#   > 2.0      必须处理
#   < 1.0      说明发生了 swap，性能会断崖式下跌
```

碎片的成因是 `jemalloc` 的内存分配模式：频繁增删、大小不一的 value、`append` 类操作，都会让已分配页里留下空洞。Redis 4.0 引入了 `activedefrag`：

```bash
redis-cli CONFIG SET activedefrag yes
redis-cli CONFIG SET active-defrag-ignore-bytes 100mb
redis-cli CONFIG SET active-defrag-threshold-lower 10
redis-cli CONFIG SET active-defrag-threshold-upper 100
redis-cli CONFIG SET active-defrag-cycle-min 1
redis-cli CONFIG SET active-defrag-cycle-max 25
```

::: warn activedefrag 是有代价的
碎片整理会消耗 CPU（`active-defrag-cycle-*` 控制占比），并且在整理时会**额外占用内存**（需要搬移）。大实例上开 `activedefrag` 可能让 CPU 打满，反而拖慢主线程。生产经验：碎片率 < 1.5 时不要开；1.5~2.0 在低峰期开；> 2.0 考虑直接主从切换（重启从库让它重新分配内存）。
:::

**注入碎片**：

```bash
# ═══ 造碎片：写入不同大小的 value，再随机删除 ═══
python3 - <<'PY'
import redis, random
r = redis.Redis(host='10.0.1.20', port=6379, db=13)
# 第一阶段：写入 20 万个小 value
pipe = r.pipeline(transaction=False)
for i in range(200000):
    pipe.set(f'chaos:frag:{i}', 'x' * random.randint(50, 500))
pipe.execute()
# 第二阶段：随机删掉一半
keys = r.keys('chaos:frag:*')
random.shuffle(keys)
for i in range(0, len(keys), 2):
    pipe.delete(keys[i])
    if i % 2000 == 0: pipe.execute()
pipe.execute()
print(r.info('memory')['mem_fragmentation_ratio'])
PY
# 通常能从 1.05 拉到 1.3~1.6
```

### 9.2.3 持久化型：fork 卡顿与 AOF 重写

RDB 和 AOF 重写都用 `fork()` + COW（Copy-On-Write）。`fork` 本身是阻塞操作，阻塞时长和内存大小正相关：

```bash
# ═══ 查看 fork 耗时历史 ═══
redis-cli INFO stats | grep -E 'latest_fork_usec|total_forks'
# latest_fork_usec:128473     ← 最近一次 fork 花了 128ms
# total_forks:3421

# 经验值（同一个机器上）：
#   内存 4G  → fork 约 20~50ms
#   内存 16G → fork 约 60~150ms
#   内存 32G → fork 约 150~400ms
#   内存 64G → fork 约 400~1000ms
```

这个阻塞是**硬阻塞**，所有客户端都会感知。而且更麻烦的是 COW：fork 出来的子进程在写 RDB 期间，如果主进程有大量写入，COW 会把内存页复制一份，**内存占用可能翻倍**。

```bash
# ═══ 看 COW 实际复制了多少 ═══
redis-cli INFO memory | grep -E 'rdb_last_cow_size|aof_last_cow_size'
# rdb_last_cow_size:1073741824    ← 上次 RDB 期间 COW 复制了 1GB
```

::: warn `rdb_last_cow_size` 是最不被人关注的危险指标
如果这个值接近 `used_memory`，说明 fork 期间几乎所有页都被改了——这通常意味着 fork 期间有大量写入或大量 `DEL`。这时峰值内存可能是常态的 2 倍。很多"Redis 突然 OOM 被杀"其实是 COW 造成的，而 `used_memory` 指标完全看不出来。
:::

**注入手段**：

```bash
# ═══ 用 BGSAVE 手动触发，同时开探针 ═══
redis-cli BGSAVE

# 关键：同时制造写入压力，放大 COW
redis-cli --pipe < /dev/urandom  # 不推荐，用下面的脚本更好

python3 - <<'PY'
import redis, time
r = redis.Redis(host='10.0.1.20', port=6379, db=12)
# 在 BGSAVE 期间疯狂写，制造 COW
for i in range(200000):
    r.set(f'chaos:cow:{i}', 'y' * 1024)
print(r.info('memory')['rdb_last_cow_size'])
PY
```

**AOF 重写**同理，但更危险：`auto-aof-rewrite-percentage` 会在 AOF 增长到阈值时自动触发，你不知道它什么时候来。生产建议把它关掉或用 `no-appendfsync-on-rewrite yes` 缓解 fsync 阻塞。

```bash
redis-cli CONFIG GET appendfsync
# always    → 每条命令都 fsync，最安全最慢（QPS 上限几百）
# everysec  → 每秒 fsync，最多丢 1 秒（推荐）
# no        → 交给操作系统，可能丢几十秒

redis-cli CONFIG GET no-appendfsync-on-rewrite
# 建议设为 yes：重写期间不做 fsync，避免主线程被 fsync 阻塞
# 代价：重写期间如果宕机，可能丢更多数据
```

### 9.2.4 复制型：延迟、断连、全量同步

Redis 的复制是异步的，这意味着**主从延迟永远不为零**。问题在于延迟会不会变大、变大会不会影响业务。

```bash
# ═══ 看复制状态 ═══
redis-cli -h 10.0.1.20 INFO replication
```

```
role:master
connected_slaves:2
slave0:ip=10.0.1.21,port=6379,state=online,offset=184729301,lag=0
slave1:ip=10.0.1.22,port=6379,state=online,offset=184729298,lag=1
master_repl_offset:184729301
repl_backlog_active:1
repl_backlog_size:1048576        ← 1MB，太小！
repl_backlog_first_byte_offset:183680745
```

三个关键数字：

1. **`lag`**：从库最后一次 ACK 距今多少秒。正常是 0~1。如果持续 > 5，说明从库回放跟不上。
2. **offset 差值**：`master_repl_offset - slave0.offset`，这是**字节数**不是时间。结合写入速率可以估算延迟时间。
3. **`repl_backlog_size`**：复制积压缓冲区大小。如果从库断连的时间 × 写入速率 > backlog 大小，从库重连时**无法做部分重同步（PSYNC），必须全量同步**。

```bash
# ═══ 估算需要多大的 backlog ═══
redis-cli INFO stats | grep instantaneous_input_kbps
# instantaneous_input_kbps:2048.00    ← 2MB/s

# 如果希望容忍从库断连 60 秒：
# 需要 backlog = 2MB/s × 60s = 120MB
redis-cli CONFIG SET repl-backlog-size 128mb
```

**全量同步的代价**：主库要 `BGSAVE` 生成 RDB，传输整个数据集，从库清空并加载。这个过程对于一个 20GB 的实例，可能是 **几分钟到十几分钟**。期间从库不可用、主库 fork 卡顿、网络被打满。

**注入手段一：制造复制延迟**

```bash
# ═══ 方法 A：在从库上开 debug sleep（Redis 3.x 后已移除，用下面的）═══
# 方法 B：暂停从库进程（SIGSTOP），模拟从库"卡住"
# 在从库 10.0.1.21 上：
kill -STOP $(pgrep -f 'redis-server.*6379')
sleep 30
kill -CONT $(pgrep -f 'redis-server.*6379')
# ═══ 恢复后观察：lag 会先飙升，然后追赶 ═══
watch -n1 'redis-cli -h 10.0.1.20 INFO replication | grep -E "offset|lag"'
```

`SIGSTOP` 的好处是**完全无侵入**——从库进程只是被挂起，恢复后继续从 socket 读数据，行为等价于"网络卡了 30 秒"。这是模拟延迟最干净的方式。

```bash
# ═══ 方法 C：用 tc 在从库上限制入向带宽（更真实的"带宽不足"）═══
# 在从库 10.0.1.21 上：
tc qdisc add dev eth0 root handle 1: tbf rate 1mbit burst 32kbit latency 400ms
# 恢复：
tc qdisc del dev eth0 root
```

**注入手段二：制造全量同步**

```bash
# ═══ 让从库必须全量同步：清掉 backlog ═══
redis-cli -h 10.0.1.20 CONFIG SET repl-backlog-size 16384   # 缩到 16KB
# 然后让从库断连足够久，backlog 被覆盖
ssh 10.0.1.21 'kill -STOP $(pgrep -f "redis-server.*6379")'
sleep 20
ssh 10.0.1.21 'kill -CONT $(pgrep -f "redis-server.*6379")'
# ═══ 观察主库日志 ═══
# "Partial resynchronization not accepted: Replication ID mismatch"
# 或 "Unable to partial resync with replica ... for lack of backlog"
```

**要观测什么**：

| 观测点 | 注入延迟时 | 注入全量同步时 |
|---|---|---|
| 从库 `lag` | 飙升到注入时长 | 短暂飙升后归零 |
| 主库 CPU | 不变 | 因 BGSAVE 升高 |
| 从库内存 | 不变 | 骤降（清空）再升 |
| 网络入向流量 | 不变 | 从库侧暴涨 |
| **业务读到的数据** | **变旧** | 从库不可用期间报错 |
| 应用侧错误 | 取决于是否读从库 | `READONLY` / 连接失败 |

::: warn 复制延迟演练的核心不是"Redis 能不能扛住"
是"**业务读到旧数据会做什么**"。这是唯一有意义的问题。比如：用户下单后立刻查订单列表（读从库），发现订单不存在，用户点两次，产生重复下单。这类问题在 Redis 复制延迟演练里会立刻暴露，比任何代码审查都有效。
:::

### 9.2.5 集群型：槽迁移、脑裂、CLUSTERDOWN

Redis Cluster 把 16384 个槽分给多个主节点。故障形态有三种：

**形态一：某个主节点挂了，且没有从节点**

```bash
redis-cli -c -h 10.0.1.20 CLUSTER INFO
# cluster_state:fail                 ← 整个集群进入 fail 状态
# cluster_slots_assigned:16384
# cluster_slots_ok:10923             ← 少了 5461 个槽
# cluster_known_nodes:6
```

只要有一个槽不可用，`cluster_state` 就是 `fail`，**所有客户端的请求都会被拒绝**（`CLUSTERDOWN The cluster is down`），不只影响那个槽。这是 Redis Cluster 最反直觉的行为。

::: tip 一句话记住
Redis Cluster 是"一个槽废了，全集群废了"。它的可用性模型是**全体合一**，不是分区独立。
:::

**形态二：网络分区导致脑裂**

少数派那侧的主节点在 `cluster-node-timeout` 内收不到多数派的回应，会主动停止服务（`cluster_state:fail`）。但**在超时之前**，那段时间里它仍然接收写请求——这些写入在主从切换后**永久丢失**。

```bash
# ═══ 缓解配置（不是根治）═══
redis-cli CONFIG SET min-replicas-to-write 1        # 至少 1 个从库在线才允许写
redis-cli CONFIG SET min-replicas-max-lag 10        # 从库 lag 超过 10s 就不允许写
```

**形态三：槽迁移进行中，客户端拿到 ASK/MOVED**

迁移槽时，客户端会收到 `ASK` 重定向，需要临时转向。如果客户端不支持，会大量报错。

```bash
# ═══ 注入：把一个槽迁到另一个节点 ═══
# 注意：生产环境慎用，迁移期间会有短暂错误
redis-cli --cluster reshard 10.0.1.20:6379 \
  --cluster-from <source-node-id> \
  --cluster-to <target-node-id> \
  --cluster-slots 100 \
  --cluster-yes
```

**注入脑裂**（用 iptables 模拟分区）：

```bash
# ═══ 在一个主节点上屏蔽到其他节点的流量 ═══
# 在 10.0.1.20（主）上：
iptables -A INPUT -s 10.0.1.21 -j DROP
iptables -A INPUT -s 10.0.1.22 -j DROP
iptables -A OUTPUT -d 10.0.1.21 -j DROP
iptables -A OUTPUT -d 10.0.1.22 -j DROP

# ═══ 立即观察 ═══
watch -n1 'redis-cli -c -h 10.0.1.20 CLUSTER INFO | grep state'
# 前 cluster-node-timeout 秒（默认 15s）：cluster_state:ok  ← 仍在服务！
# 之后：cluster_state:fail

# ═══ 恢复 ═══
iptables -D INPUT -s 10.0.1.21 -j DROP
iptables -D INPUT -s 10.0.1.22 -j DROP
iptables -D OUTPUT -d 10.0.1.21 -j DROP
iptables -D OUTPUT -d 10.0.1.22 -j DROP
```

这个 15 秒窗口就是**数据丢失窗口**。演练要回答：这 15 秒里业务写入了多少数据？丢了怎么补？有没有幂等和对账机制？

### 9.2.6 连接型：连接数打满与 DNS 失效

Redis 默认 `maxclients=10000`。连接数打满后：

```
(error) ERR max number of clients reached
```

这个错误在**建立连接时**返回，所以连接池的"最小空闲连接"很重要——池里的连接不会被挤掉，但新建连接会失败。

```bash
# ═══ 看连接分布 ═══
redis-cli CLIENT LIST | awk '{print $2}' | cut -d= -f2 | cut -d: -f1 | \
  sort | uniq -c | sort -rn | head
# 输出按来源 IP 的连接数，能立刻发现"某个应用没配连接池"

# ═══ 注入：占满连接 ═══
python3 - <<'PY'
import redis, time
conns = []
for i in range(9500):
    try:
        conns.append(redis.Redis(host='10.0.1.20', port=6379,
                                 socket_timeout=300))
        conns[-1].ping()
    except Exception as e:
        print('failed at', i, e); break
print('opened', len(conns))
time.sleep(60)
PY
# 期间观察：新连接报 "max number of clients reached"
```

**DNS 失效**在中间件场景里更隐蔽。客户端配的是 `redis.prod.local`，DNS 挂了，已建立的连接不受影响，但重连全部失败。Redis 客户端通常有"连接断开后重连"，重连时要做 DNS 解析——如果 DNS 挂了，重连也失败，于是连接池被耗尽。

```bash
# ═══ 注入：让 DNS 解析失败（在客户端 Pod 里）═══
# 方法 A：改 /etc/hosts（最直接）
echo "127.0.0.1 redis.prod.local" >> /etc/hosts

# 方法 B：在 K8s 里用 NetworkChaos 打 DNS
# 见第 4 章 4.5 节
```

**观测点**：DNS 故障的表现是"**已有的连接好好的，新的连接全部失败**"。这个不对称性是识别 DNS 问题的标志。

## 9.3 Redis 故障注入速查

把上面六类整理成一张可以直接执行的表：

| 故障类型 | 注入命令 | 5 分钟内该看到 | 验证业务行为 |
|---|---|---|---|
| 阻塞 | `LRANGE bigkey 0 -1` | p99 延迟秒级，OPS 归零 | 超时是否触发降级 |
| 内存淘汰 | 灌数据到 95% | `evicted_keys` 增长 | 热点是否被误淘汰 |
| OOM | `noeviction` + 灌满 | 写入报 `OOM command not allowed` | 业务是否处理异常 |
| 碎片 | 随机大小 value + 删一半 | `mem_fragmentation_ratio` > 1.3 | —— |
| fork 卡顿 | `BGSAVE` + 写入压 | p99 出现百毫秒尖刺 | 连接池是否撑住 |
| 复制延迟 | 从库 `SIGSTOP` 30s | 从库 `lag=30` | **读到的旧数据会不会做错决策** |
| 全量同步 | 缩小 backlog + 断连 | 主库日志 partial resync 失败 | 从库不可用期间的表现 |
| 脑裂 | `iptables DROP` 多节点 | 15s 后 `cluster_state:fail` | 丢失的数据如何补偿 |
| 连接打满 | 开 9500 个连接 | `max number of clients reached` | 连接池新建失败的降级 |
| DNS 失效 | 改 hosts / DNSChaos | 老连接正常、新连接全失败 | 是否死循环重试 |

::: tip 一句话记住
Redis 演练的价值不在"Redis 挂不挂"，在于"你的客户端在 Redis 不正常时会不会把整个应用拖死"。
:::

## 9.4 MySQL 的七类故障

MySQL 的故障谱系比 Redis 宽得多，因为它有事务、有锁、有复制、有连接池、有磁盘 IO。这里按"故障从哪来"分成七类。

### 9.4.1 慢查询型：一条 SQL 堵住全库

和 Redis 的单线程阻塞不同，MySQL 是多线程的，一条慢查询**不会阻塞全库**。但它会：

- 占住一个连接（连接池少一个）
- 持有锁（阻塞其他事务）
- 消耗 IO/CPU（影响其他查询）
- 撑大 `innodb_buffer_pool` 的脏页

真正致命的慢查询是**持有锁的慢查询**：

```sql
-- 会话 A：开事务拿锁，然后卡住
BEGIN;
UPDATE orders SET status = 'paid' WHERE id = 8823;
-- 不提交，模拟"应用卡在中间"或"忘了 commit"

-- 会话 B：等锁，超过 innodb_lock_wait_timeout（默认 50s）后报错
UPDATE orders SET status = 'shipped' WHERE id = 8823;
-- ERROR 1205 (HY000): Lock wait timeout exceeded; try restarting transaction

-- 排查：看谁在等谁
SELECT
  r.trx_id              AS waiting_trx,
  r.trx_mysql_thread_id AS waiting_thread,
  LEFT(r.trx_query, 60) AS waiting_query,
  b.trx_id              AS blocking_trx,
  b.trx_mysql_thread_id AS blocking_thread,
  LEFT(b.trx_query, 60) AS blocking_query
FROM information_schema.innodb_lock_waits w
JOIN information_schema.innodb_trx b ON b.trx_id = w.blocking_trx_id
JOIN information_schema.innodb_trx r ON r.trx_id = w.requesting_trx_id
ORDER BY w.wait_age DESC;
```

**注入手段**：

```bash
# ═══ 方法 A：制造锁等待 ═══
mysql -h 10.0.2.10 -u root -p'***' app_db <<'SQL' &
BEGIN;
UPDATE orders SET status = 'paid' WHERE id = 8823;
SELECT SLEEP(45);   -- 持有锁 45 秒
COMMIT;
SQL
sleep 1
# 另一个连接：
time mysql -h 10.0.2.10 -u root -p'***' app_db \
  -e "UPDATE orders SET status='shipped' WHERE id=8823"
# 预期：等待 50 秒后报 Lock wait timeout

# ═══ 方法 B：制造全表扫描慢查询 ═══
# 在一个无索引字段上查询，强制走全表
mysql -e "EXPLAIN SELECT * FROM orders WHERE remark LIKE '%test%'"
# type: ALL, rows: 4820003   ← 全表扫

# 真的执行它
time mysql -e "SELECT COUNT(*) FROM orders WHERE remark LIKE '%test%'"
```

**要观测什么**：

| 观测点 | 命令 | 正常 | 注入后 |
|---|---|---|---|
| 运行中线程 | `SHOW PROCESSLIST` | 少量 | 出现 `Waiting for table metadata lock` / `Sending data` |
| 锁等待 | `SHOW ENGINE INNODB STATUS` | 空 | `TRANSACTIONS` 段出现等待 |
| 连接数 | `Threads_connected` | 平稳 | 上涨 |
| 查询延迟 | `performance_schema` | p99 < 10ms | p99 秒级 |

::: warn 元数据锁（MDL）是最容易被忽略的死锁源
`ALTER TABLE` 会申请 MDL 排他锁。如果此时有一个长事务正在读这张表，`ALTER` 会等；而 `ALTER` 在等的时候，**后面所有的新查询也会被排队阻塞**——因为 MDL 有优先级。一次 `ALTER TABLE` 可以让整张表完全不可用，比任何慢查询都致命。

演练必做：在有一个长事务（`SELECT SLEEP(60)`）时执行 `ALTER TABLE`，观察新查询被阻塞的现象。诊断入口：

```sql
SELECT * FROM performance_schema.metadata_locks
WHERE object_type = 'TABLE' AND object_schema = 'app_db';
```
:::

### 9.4.2 复制延迟型：读到的数据是旧的

这是 MySQL 最经典、也最被低估的故障。延迟的来源不止一个：

| 来源 | 现象 | 排查 |
|---|---|---|
| 大事务 | 单个事务回放几十秒 | 看 binlog 里的大事务 |
| 无主键表 | 每行都是全表扫 | 从库 `Row_examined` 暴涨 |
| 从库单线程回放 | 主库多线程写，从库串行 | `slave_parallel_workers=0` |
| 从库硬件差 | 长期落后 | 看从库 IO 利用率 |
| 从库被大查询拖累 | 间歇性延迟 | 从库 `Slow_queries` |
| 网络带宽 | 间歇性延迟 | 从库网卡流量 |

```bash
# ═══ 看延迟 ═══
mysql -e "SHOW REPLICA STATUS\G" | grep -E 'Seconds_Behind|Running|Lag'
```

```
Replica_IO_Running: Yes
Replica_SQL_Running: Yes
Seconds_Behind_Source: 0
```

::: warn `Seconds_Behind_Source` 说谎
这个指标的算法是「**从库当前时间戳 - 正在回放的事件的原始时间戳**」。如果：
- 主库长时间没有写入，从库回放完最后一个事件后，差值会变成 0，即使它仍落后
- 从库 IO 线程还在拉，但 SQL 线程卡住，这个值也可能不增长
- MySQL 8.0.22+ 的并行复制下，这个值取的是**最后一个提交事务**的时间差，不代表所有事务都追上了

**可靠的做法**：用 `performance_schema.replication_applier_status_by_worker` 看每个 worker 的延迟，或者在业务数据里埋一个时间戳字段做端到端比对。

```sql
-- 8.0.22+ 推荐
SELECT
  CHANNEL_NAME,
  SERVICE_STATE,
  LAST_ERROR_MESSAGE,
  APPLYING_TRANSACTION_IMMEDIATE_COMMIT_TIMESTAMP,
  APPLYING_TRANSACTION_ORIGINAL_COMMIT_TIMESTAMP
FROM performance_schema.replication_applier_status_by_worker;
```
:::

**注入手段**：

```bash
# ═══ 方法 A：主库制造大事务，从库串行回放 ═══
mysql -h 10.0.2.10 app_db <<'SQL'
-- 一次更新 50 万行，产生巨大 binlog 事件
UPDATE orders SET updated_at = NOW() WHERE id < 500000;
SQL
# 从库上观察：
watch -n1 'mysql -e "SHOW REPLICA STATUS\G" | grep Seconds_Behind'

# ═══ 方法 B：直接暂停从库 SQL 线程 ═══
mysql -h 10.0.2.11 -e "STOP REPLICA SQL_THREAD"
sleep 60
# 期间主库正常写入，从库 lag 持续增长
mysql -h 10.0.2.11 -e "START REPLICA SQL_THREAD"
```

`STOP REPLICA SQL_THREAD` 是最干净的注入方式：IO 线程还在拉 binlog（不占带宽异常），只是不应用。恢复后需要追赶。

**注入"无主键表"导致的延迟**（更真实）：

```sql
-- ═══ 造一张无主键表 ═══
CREATE TABLE log_no_pk (
  msg VARCHAR(200),
  created_at DATETIME,
  KEY idx_created (created_at)
) ENGINE=InnoDB;
-- 注意：InnoDB 会给它生成隐藏主键，但从库回放 ROW 格式时
-- 每一行都要做全表扫描匹配，非常慢

-- ═══ 灌入 100 万行，然后批量 UPDATE ═══
INSERT INTO log_no_pk
SELECT CONCAT('msg-', a.n), NOW() FROM
(SELECT @row := @row + 1 AS n FROM information_schema.columns,
 information_schema.columns c2, (SELECT @row := 0) t LIMIT 1000000) a;

UPDATE log_no_pk SET msg = CONCAT(msg, '-x') WHERE created_at > NOW() - INTERVAL 1 DAY;
-- 从库上：lag 从 0 一路涨到几百秒
```

**验证业务行为**：这是演练最重要的部分。读从库的业务要验证：

1. **写后读**：刚写入的数据立刻读（打到从库）能不能读到？
2. **幂等性**：重复提交能不能被唯一索引挡住？
3. **状态机**：读到旧状态会不会做出错误的下一步动作？

一个典型的错误案例：支付回调写主库，然后查订单状态判断是否处理过——查的是从库，读到"未支付"，于是重复发货。这个问题在用 `STOP REPLICA SQL_THREAD` 做 60 秒延迟演练时**必然暴露**。

### 9.4.3 主库切换型：MHA / Orchestrator / MGR 的真实表现

主库切换是数据层演练的"期末考试"。它同时考验：

- 选主逻辑是否正确（哪个从库最新？）
- 客户端能否重连（VIP 漂移？DNS 更新？）
- 连接池是否清理旧连接
- 应用层是否有重试和幂等
- 有没有丢数据

**先要搞清楚：切换要多久？**

```bash
# ═══ 用 Orchestrator 手动触发一次切换并计时 ═══
orchestrator-client -c graceful-master-takeover \
  -alias mycluster -d 10.0.2.11:3306

# 精确计时：
START=$(date +%s%N)
orchestrator-client -c graceful-master-takeover -alias mycluster -d 10.0.2.11:3306
# 轮询直到新主可写
while ! mysql -h 10.0.2.11 -e "SELECT 1" -w 1 2>/dev/null; do sleep 0.1; done
END=$(date +%s%N)
echo "切换耗时: $(( (END-START)/1000000 )) ms"
```

这个耗时在真实环境里通常是 **3~20 秒**，但业务侧的感知可能长得多——因为连接池里的旧连接要等到超时才被淘汰。

```bash
# ═══ 注入：直接杀主库进程（非优雅切换）═══
ssh 10.0.2.10 'systemctl stop mysqld'   # 或 kill -9

# ═══ 观察时间线 ═══
# t+0s    主库停止
# t+5~15s 探测失败（orchestrator 默认 3 次探测 × 间隔）
# t+15s   选主（选 Rpl_semi_sync 最新、binlog 最全的从库）
# t+18s   VIP 漂移 / 客户端开始重连
# t+20s   应用侧大量 "Connection refused" / "Unknown MySQL server host"
# t+30s   连接池重建连接，业务恢复
```

**最容易翻车的三个点**：

**第一，连接池不识别"假的"连接。** 主库已停，但连接池里的 `Connection` 对象还是有效的（TCP 层还没感知）。应用拿到这个连接发 SQL，才会报 `Communications link failure`。如果连接池没有 `testOnBorrow`，每个请求都会撞一次。

```java
// ═══ Druid 的关键配置 ═══
druid.testWhileIdle=true
druid.timeBetweenEvictionRunsMillis=30000
druid.validationQuery=SELECT 1
druid.failFast=false           // 切换期间不要立刻抛，给重试机会

// ═══ HikariCP 的关键配置 ═══
hikari.maximumPoolSize=20
hikari.connectionTimeout=3000   // 不要设太长，切换期间快速失败
hikari.validationTimeout=1000
hikari.keepaliveTime=30000      // 定期探活
```

**第二，从库还在 `super_read_only`。** 切换后如果忘了关，写入会报 `ERROR 1290 (HY000): The MySQL server is running with the --super-read-only option`。

**第三，半同步的降级。** `rpl_semi_sync_source_timeout` 默认 10 秒。如果从库响应慢，主库会在 10 秒后**自动降级为异步**，然后一直保持异步（直到从库回来）。这意味着切换前的数据可能已经丢了。

```sql
-- ═══ 检查半同步状态 ═══
SHOW STATUS LIKE 'Rpl_semi_sync_source_status';
-- ON  正常
-- OFF 已降级为异步 ← 报警项

SHOW STATUS LIKE 'Rpl_semi_sync_source_no_tx';
-- 因为超时被降级为异步的事务数

SHOW STATUS LIKE 'Rpl_semi_sync_source_timeout';
-- 这是开关，不是计数器
```

**演练要测量的四个数**：

| 指标 | 怎么测 | 可接受范围 |
|---|---|---|
| 切换耗时 | 从杀主到新主可写 | < 30s |
| 业务错误量 | 应用日志 ERROR 计数 | 与错误预算对比 |
| 数据丢失量 | 对比切换前后 `SELECT MAX(id)` | **0**（要求半同步生效） |
| 完全恢复耗时 | 到错误率归零 | < 2× 切换耗时 |

### 9.4.4 连接型：连接数打满

MySQL 的 `max_connections` 默认 151，生产通常设 500~2000。打满后：

```
ERROR 1040 (08004): Too many connections
```

::: warn `Too many connections` 时你连不进去
这个错误最坑的地方：连超级用户也可能进不去（8.0 之前保留 1 个 `<SUPER>` 连接，8.0 之后要 `CONNECTION_ADMIN` 权限）。所以**必须提前留好一个特权账号**，否则故障时你只能重启。

```sql
-- 8.0 之前：SYSTEM_USER 权限的账号有预留连接
CREATE USER 'emergency'@'%' IDENTIFIED BY '***';
GRANT ALL ON *.* TO 'emergency'@'%';
-- 8.0 之后：用 CONNECTION_ADMIN
GRANT CONNECTION_ADMIN ON *.* TO 'emergency'@'%';
```
:::

```bash
# ═══ 看连接从哪来 ═══
mysql -e "SELECT SUBSTRING_INDEX(host,':',1) AS ip, COUNT(*) c
FROM information_schema.processlist
GROUP BY ip ORDER BY c DESC LIMIT 10;"

# ═══ 看连接状态分布 ═══
mysql -e "SELECT command, state, COUNT(*) FROM information_schema.processlist
GROUP BY command, state ORDER BY 3 DESC;"
# Sleep    |          | 800      ← 800 个空闲连接，说明池配大了
# Query    | Sending data | 30
```

**注入**：

```bash
# ═══ 占满连接（用 sleep 保持连接不释放）═══
for i in $(seq 1 480); do
  mysql -h 10.0.2.10 -e "SELECT SLEEP(300)" &
done
wait

# 期间观察：
mysql -h 10.0.2.10 -e "SHOW STATUS LIKE 'Threads_connected'"
# Threads_connected: 500      ← 达到 max_connections

# 尝试新连接：
mysql -h 10.0.2.10 -e "SELECT 1"
# ERROR 1040 (08004): Too many connections
```

**关键的演练观察点**：应用连接池面对这个错误时的行为。是立即失败返回 500，还是阻塞等待直到池超时？后者的体验更糟（用户等 30 秒才看到错误）。

### 9.4.5 IO 型：磁盘满了、IO 卡了

MySQL 对 IO 的依赖比 Redis 深得多。两种典型故障：

**磁盘写满**：

```bash
# ═══ 注入：把磁盘灌到 100%（用一个假文件，别真的写满数据盘）═══
fallocate -l 50G /data/mysql/chaos-fill.img
# 观察 MySQL 反应：
# 1. 写入报错：ERROR 1114 (HY000): The table 'xxx' is full
# 2. binlog 无法写：无法继续提交事务
# 3. 严重时 mysqld 崩溃

# ═══ 恢复 ═══
rm -f /data/mysql/chaos-fill.img
```

::: warn 别用 `dd if=/dev/zero` 灌满生产盘
`fallocate` 是瞬间分配（只更新元数据），`dd` 会真的写满，慢且伤盘。而且如果灌满的是 `innodb_log_file` 所在分区，MySQL 可能直接崩溃无法恢复。演练一定要用**独立的测试实例**，或者只灌到 95%。
:::

**IO 延迟**（用 `dmsetup`，第 5 章讲过）：

```bash
# ═══ 给 /data 加 20ms 写延迟 ═══
# 假设 /data 在 /dev/sdb 上
dmsetup suspend chaos-delay
dmsetup load chaos-delay --table "0 $(blockdev --getsize /dev/sdb) delay /dev/sdb 0 20"
dmsetup resume chaos-delay

# ═══ 观察 MySQL ═══
mysql -e "SHOW ENGINE INNODB STATUS\G" | grep -A5 "BUFFER POOL AND MEMORY"
# 关注：
#   Buffer pool hit rate
#   Pages read / created / written
#   Log sequence number  ← 如果这个值长时间不动，说明 flush 卡住了

mysql -e "SHOW STATUS LIKE 'Innodb_data_pending_fsyncs'"
# 正常 0~2，IO 卡时会堆积到几十上百

mysql -e "SHOW STATUS LIKE 'Innodb_log_waits'"
# 增长说明 redo log buffer 被用满（因为 flush 慢）
```

**IO 卡顿下最先崩的往往不是 MySQL 本身，是连接**：每个事务都要等 fsync，事务时间变长 → 连接被占用更久 → 连接池耗尽 → 新请求排队。这是一个**级联**，演练要观察每一级的传导时间。

### 9.4.6 锁与死锁型

```sql
-- ═══ 构造死锁：两个事务交叉更新 ═══
-- 会话 A
BEGIN;
UPDATE accounts SET balance = balance - 100 WHERE id = 1;
-- 会话 B
BEGIN;
UPDATE accounts SET balance = balance - 100 WHERE id = 2;
-- 会话 A
UPDATE accounts SET balance = balance + 100 WHERE id = 2;   -- 等 B
-- 会话 B
UPDATE accounts SET balance = balance + 100 WHERE id = 1;   -- 死锁触发
-- ERROR 1213 (40001): Deadlock found when trying to get lock

-- Innodb 会自动回滚代价小的事务
SHOW ENGINE INNODB STATUS\G   -- 看 LATEST DETECTED DEADLOCK 段
```

死锁本身是"正常现象"——InnoDB 检测到就回滚一个，应用重试即可。真正的故障是**应用不重试**，或者**重试了但没幂等**。

演练要点：

1. 制造死锁，看应用是否捕获 `1213` 并重试
2. 制造 `1205`（锁等待超时），看是否会重试
3. 制造间隙锁冲突（RR 隔离级别下）：

```sql
-- ═══ RR 下的间隙锁，很多人不知道它存在 ═══
-- 表 t 有 id 索引，值 1, 5, 10
-- 会话 A
BEGIN;
SELECT * FROM t WHERE id BETWEEN 3 AND 8 FOR UPDATE;   -- 锁住 (1,10) 这个间隙
-- 会话 B
INSERT INTO t VALUES (4);    -- 阻塞！虽然是新行
UPDATE t SET v=1 WHERE id=6; -- 阻塞！
```

### 9.4.7 MGR 型：少数派被踢与流控阻塞

MySQL Group Replication 的故障形态和传统主从完全不同：

**形态一：少数派被踢出**

```bash
# ═══ 看 MGR 状态 ═══
mysql -e "SELECT * FROM performance_schema.replication_group_members\G"
```

```
MEMBER_HOST: 10.0.2.10  MEMBER_STATE: ONLINE   MEMBER_ROLE: PRIMARY
MEMBER_HOST: 10.0.2.11  MEMBER_STATE: ONLINE   MEMBER_ROLE: SECONDARY
MEMBER_HOST: 10.0.2.12  MEMBER_STATE: ONLINE   MEMBER_ROLE: SECONDARY
```

三节点集群里杀掉一个：

```bash
ssh 10.0.2.12 'systemctl stop mysqld'
# 剩余两节点：2 > 3/2，quorum 还在，继续服务
```

杀第二个：

```bash
ssh 10.0.2.11 'systemctl stop mysqld'
# 剩余 1 个，1 < 3/2+1，丢失 quorum
# 剩下的节点进入 ERROR 状态，拒绝所有读写
```

**关键观察**：进入 `ERROR` 状态的节点**仍然接受 TCP 连接**，但所有 SQL 都报错。这个行为和老主从差异很大，客户端可能连上了却在每个查询上报错。

**形态二：流控（Flow Control）**

MGR 有一个流控机制：如果某个成员的 apply 队列积压超过 `group_replication_flow_control_applier_threshold`（默认 25000 个事务），整个集群**停止认证新事务**。这是为了保证成员间的延迟不会太大。

```bash
# ═══ 看流控状态 ═══
mysql -e "SELECT * FROM performance_schema.replication_group_member_stats\G" | \
  grep -E 'MEMBER_ID|COUNT_TRANSACTIONS_IN_QUEUE|COUNT_TRANSACTIONS_CHECKED'

# ═══ 注入：让一个节点回放变慢 ═══
# 在 10.0.2.12 上，把 SQL 线程限速（MGR 用 applier）
# 或者更简单：在它上面跑一个重 IO 的任务
stress-ng --hdd 4 --hdd-bytes 2G --timeout 120s

# 结果：主库开始出现
# ERROR 3100 (HY000): Plugin group_replication reported: 
#   'The group replication applier tread experienced a fatal error'
# 或写入被流控卡住，TPS 掉到接近 0
```

::: tip 一句话记住
MGR 的流控是"最慢的节点决定整个集群的速度"。演练时要专门验证：一个慢节点会不会拖垮全集群的写入。
:::

## 9.5 MySQL 故障注入速查

| 故障类型 | 注入命令 | 关键观测 | 验证的业务行为 |
|---|---|---|---|
| 锁等待 | 事务 + `SLEEP(45)` | `innodb_lock_waits` | 是否重试、超时设置 |
| MDL 阻塞 | 长事务 + `ALTER TABLE` | `metadata_locks` | 新查询是否被阻塞 |
| 慢查询 | 无索引 `LIKE '%x%'` | `Slow_queries` | 对同库其他查询的影响 |
| 复制延迟 | `STOP REPLICA SQL_THREAD` | `Seconds_Behind` | **写后读是否出现脏读** |
| 主从切换 | `systemctl stop mysqld` | 切换耗时、错误数 | 连接池、重试、幂等 |
| 连接打满 | 480 个 `SLEEP(300)` | `Threads_connected` | 池满时的降级 |
| 磁盘满 | `fallocate` 到 95% | `ERROR 1114` | 业务是否处理写入失败 |
| IO 延迟 | `dmsetup delay 20ms` | `Innodb_data_pending_fsyncs` | 事务耗时、连接占用 |
| 死锁 | 交叉 update | `LATEST DETECTED DEADLOCK` | 是否捕获 1213 重试 |
| MGR 失 quorum | 杀掉 2/3 节点 | `MEMBER_STATE: ERROR` | 读写全失败的处理 |
| MGR 流控 | 从节点 `stress-ng --hdd` | `COUNT_TRANSACTIONS_IN_QUEUE` | 全集群 TPS 下降 |

## 9.6 一次完整的 Redis + MySQL 联合演练

单独演练 Redis 或 MySQL 都容易过，真正难的是**两者同时出问题**——因为真实故障往往不是单点的。

### 9.6.1 演练设计

**背景**：订单服务。写订单走 MySQL 主库，会话和购物车走 Redis。

**假设**（可证伪）：

> 当日志中 Redis 主节点丢失、MySQL 发生主从切换（持续时间 ≤ 60 秒）时，订单创建接口的成功率应保持在 95% 以上，且不产生重复订单。

**注入步骤**：

```yaml
# ═══ chaos-mesh 编排：同时打 Redis 和 MySQL ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: Workflow
metadata:
  name: order-layer-dual-fault
  namespace: chaos-testing
spec:
  entry: the-entry
  templates:
    - name: the-entry
      templateType: Serial
      deadline: 15m
      children:
        - precheck
        - fault-redis
        - fault-mysql
        - hold
        - recover

    - name: precheck
      templateType: Task
      task:
        container:
          image: bitnami/kubectl:1.28
          command:
            - sh
            - -c
            - |
              # 确认基线：错误率 < 0.1%
              curl -s "http://prometheus:9090/api/v1/query?query=
              sum(rate(http_requests_total{service=\"order\",code=~\"5..\"}[2m]))
              /sum(rate(http_requests_total{service=\"order\"}[2m]))" | \
              jq -r '.data.result[0].value[1]' > /tmp/baseline.err

    # 第 1 步：Redis 主节点 pod-failure（持续 90s）
    - name: fault-redis
      templateType: PodChaos
      podChaos:
        action: pod-failure
        mode: one
        selector:
          namespaces: [app]
          labelSelectors: { app: redis, role: master }
        duration: "90s"

    # 第 2 步：60 秒后打 MySQL 主库
    - name: fault-mysql
      templateType: Serial
      children: [wait-60s, kill-mysql]

    - name: wait-60s
      templateType: Suspend
      suspend:
        duration: "60s"

    - name: kill-mysql
      templateType: PodChaos
      podChaos:
        action: pod-kill
        mode: one
        gracePeriod: 0
        selector:
          namespaces: [app]
          labelSelectors: { app: mysql, role: primary }

    # 第 3 步：保持 120s，观察业务表现
    - name: hold
      templateType: Suspend
      suspend:
        duration: "120s"

    - name: recover
      templateType: Task
      task:
        container:
          image: bitnami/kubectl:1.28
          command: [sh, -c, "echo recovered"]
```

### 9.6.2 观测面板

演练期间必须有人盯住这个面板，否则你只是在"制造故障"而不是"做实验"。

```
┌─────────────────────┬─────────────────────┬─────────────────────┐
│ 订单接口成功率       │ P99 延迟             │ 重复订单数           │
│ 基线 99.95%          │ 基线 180ms           │ 基线 0              │
│ 实时 __%             │ 实时 __ms            │ 实时 __             │
├─────────────────────┼─────────────────────┼─────────────────────┤
│ Redis 可用性         │ MySQL 主库可写       │ 连接池等待数         │
│ 实时 __             │ 实时 __             │ 实时 __             │
├─────────────────────┴─────────────────────┴─────────────────────┤
│ 时间线                                                          │
│ T+0    Redis 主被冻结                                           │
│ T+__   Redis 哨兵完成切换                                       │
│ T+60   MySQL 主被杀                                             │
│ T+__   MySQL 新主选出                                           │
│ T+__   订单成功率恢复                                           │
└─────────────────────────────────────────────────────────────────┘
```

### 9.6.3 预期会暴露的问题

根据经验，这类联合演练会暴露下面这些问题中的至少三个：

1. **Redis 客户端没有重新解析主节点地址**。哨兵切了，但客户端的连接池还连着旧主，重连逻辑写错（比如缓存了 IP）。
2. **会话丢失导致用户被登出**。Redis 主切换期间写入的 session 丢了，用户在故障后就掉线了。
3. **MySQL 切换期间的重试风暴**。所有实例同时重试，把新主打满。
4. **重复订单**。写主库成功但读从库超时，客户端重试，唯一索引没覆盖业务键。
5. **降级开关没人敢按**。文档里有降级方案，但演练时没人知道怎么触发。

第 5 个最有价值——因为它不是技术问题，是**组织问题**。这类问题只能在真实演练里发现。

## 9.7 本章小结

中间件故障注入的核心，是认清三件事：

1. **中间件的问题不在资源上，在阻塞和延迟上**。CPU、内存、网络都正常，服务依然可能是坏的。
2. **中间件有状态，故障会残留**。切换之后的"恢复"可能带着数据丢失，演练必须量化损失。
3. **真正要验证的是客户端行为**，不是服务端能不能扛。连接池、重试、幂等、降级——这些才是故障时决定生死的东西。

下一章把视角从 Redis/MySQL 扩到消息队列和 RPC，那是一个更复杂的领域：**异步系统里的故障不会立刻显现，而是在延迟几分钟后才以"积压"或"数据不一致"的形式爆发**。
