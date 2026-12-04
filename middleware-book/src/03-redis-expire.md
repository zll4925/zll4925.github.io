<!-- part: 二、Redis -->

# 第 3 章　过期与淘汰：两种完全不同的“删除”

> 90% 的 Redis 事故都能追溯到这一章的两个概念被混为一谈：
> **过期（expire）是“这个数据到点了”**，**淘汰（eviction）是“内存不够了”**。
> 前者是业务语义，后者是资源压力。它们的触发条件、行为、后果完全不同。

## 3.1 过期不是定时删除

### 惰性删除 + 定期删除

Redis 的过期机制是两者结合，**没有“定时器”**：

```text
① 惰性删除（lazy）
   访问 key 时先检查是否过期 → 过期就删掉并返回 nil
   好处：不浪费 CPU
   坏处：从不被访问的过期 key 会一直占内存

② 定期删除（active expire cycle）
   每秒执行 10 次（hz=10），每次随机抽 20 个设了过期时间的 key
   删除其中已过期的
   如果这 20 个里超过 25% 已过期，立即再来一轮（最多 16 轮）
```

**这个设计的后果**：如果某一类 key 大量同时过期且之后不再被访问，**它们会静静地躺着占内存**，直到定期删除随机抽到。抽样是随机的，所以清理速度取决于“过期 key 在总量中的占比”。

### 一个经典陷阱

```bash
# 场景：把一个 10GB 的库里的 500 万 key 全设成同一时刻过期
# （比如业务上"每日缓存刷新"，凌晨 0 点统一 expireat）
for i in $(seq 1 5000000); do
  redis-cli expireat "cache:$i" 1700000000
done

# 到了 1700000000，会发生什么？
```

**答案**：定期删除的抽样会连续命中过期 key（占比极高），触发 16 轮循环，每轮 20 个 = 320 个 key/次 × 10 次/秒 = 3200 个/秒。

清理 500 万个 key 需要 **1562 秒 ≈ 26 分钟**。这 26 分钟里：

1. CPU 被定期删除占满（Redis 主线程！）
2. 所有请求变慢，延迟从 0.2ms 涨到 20ms+
3. 内存不下降，但 CPU 一直高

**这就是“集中过期”问题的本质**——它不是内存问题，是 CPU 问题。而且删得越快、CPU 越高；删得越慢、内存越久不释放。

### 解法：给过期时间加随机抖动

```python
# 错误：统一过期
redis.setex(f"cache:{k}", 86400, v)

# 正确：加 ±10% 抖动
ttl = 86400 + random.randint(-8640, 8640)
redis.setex(f"cache:{k}", ttl, v)
```

```lua
-- Lua 版（Redis 侧计算，避免客户端时钟差异）
local base = tonumber(ARGV[1])       -- 基础 TTL，如 86400
local jitter = math.random(0, math.floor(base * 0.2))
local ttl = base + jitter - math.floor(base * 0.1)
redis.call('SETEX', KEYS[1], ttl, ARGV[2])
return ttl
```

### 观察过期清理速度

```bash
redis-cli info stats | grep expired_keys
# expired_keys:1832          ← 累计过期删除数，看增长速率

# 更好的指标：单位时间过期数
watch -n 1 'redis-cli info stats | grep expired_keys'

# 看有多少 key 已经过期但还没删
redis-cli info keyspace
# db0:keys=1000000,expires=500000,avg_ttl=3600000
# expires 表示设了过期时间的 key 数
# 用 SCAN 抽样估算真正过期的比例：
redis-cli --scan --count 1000 | head -1000 | while read k; do
  ttl=$(redis-cli pttl "$k")
  [ "$ttl" -eq -2 ] && echo expired
done | wc -l
```

**如果“抽样中已过期比例”超过 10% 且持续，说明定期删除跟不上**，有两种处理：

```conf
# ① 提高频率（代价是 CPU）
hz 20

# ② 主动清理（脚本，低峰执行）
redis-cli --scan --pattern 'cache:*' --count 1000 | while read k; do
  ttl=$(redis-cli pttl "$k")
  [ "$ttl" -eq -2 ] && redis-cli unlink "$k"
done
```

## 3.2 淘汰策略：八种策略的真实含义

```conf
maxmemory-policy allkeys-lru
```

| 策略 | 淘汰范围 | 算法 | 适用 |
|---|---|---|---|
| `noeviction` | — | 不淘汰，**写入报错** | 纯持久化用途（当 DB 用） |
| `allkeys-lru` | 所有 key | 近似 LRU | **通用缓存（最常用）** |
| `allkeys-lfu` | 所有 key | 近似 LFU（4.0+） | 有明显热点的缓存 |
| `allkeys-random` | 所有 key | 随机 | 几乎不用 |
| `volatile-lru` | 设了 TTL 的 | 近似 LRU | 混合用途（缓存 + 持久数据） |
| `volatile-lfu` | 设了 TTL 的 | 近似 LFU | 同上 |
| `volatile-random` | 设了 TTL 的 | 随机 | 几乎不用 |
| `volatile-ttl` | 设了 TTL 的 | 优先淘汰 TTL 短的 | 时间敏感的数据 |

### 关键认知一：LRU 是“近似”的

Redis 不做真正的 LRU（需要双向链表 + 每次访问都移动，太贵）。它**随机采样 N 个 key，淘汰其中最久未访问的**。

```conf
maxmemory-samples 5      # 默认 5，精度；调到 10 更准但更慢
```

**sampling=5 时，淘汰的对象有多不准？**

用 Redis 官方文章的数字：对 100 万 key 做 10 万次访问，真正 LRU 的命中率上限是 X，`maxmemory-samples=5` 能到 0.96X，`=10` 能到 0.99X。

**实践建议**：缓存命中率敏感的场景调到 10，其他保持默认。

### 关键认知二：LFU 更适合有热点的场景

LRU 有个致命缺陷：**扫描型访问会污染缓存**。

```text
场景：后台任务每小时全量遍历一次 100 万条用户数据做统计
LRU：这次遍历把所有 key 都"访问"了一遍，缓存里全是刚被扫过的冷数据
     真正的热 key 因为没在遍历中被访问，反而被淘汰了
     → 遍历结束后，命中率暴跌，数据库被打
LFU：每个 key 有访问计数器，只被扫过一次的 key 计数值很低
     不会被误认为"热点"
     → 遍历不影响真正的热 key
```

**如果你的系统存在全量扫描/预热/导出类任务，用 `allkeys-lfu`。**

```conf
maxmemory-policy allkeys-lfu
lfu-log-factor 10        # 计数器增长速度，越大增长越慢
lfu-decay-time 1         # 计数器衰减周期（分钟）
```

```bash
# 查看 key 的访问频率（LFU 模式下）和空闲时间
redis-cli object freq mykey      # 返回计数值（0-255）
redis-cli object idletime mykey  # 空闲秒数（LRU 模式）
```

### 关键认知三：noeviction 才是“安全”的默认

如果你的 Redis 里存的是**不能丢的数据**（分布式锁、任务队列、排行榜），那么：

```conf
maxmemory-policy noeviction
```

**内存满了会怎样？**

```bash
redis-cli set foo bar
# (error) OOM command not allowed when used memory > 'maxmemory'.
```

**只有写命令报错，读命令正常。** 而且**不删任何数据**。

对比 `allkeys-lru`：

```bash
# 内存满了，SET 会成功——但代价是偷偷删掉了一个可能很重要的 key
redis-cli set foo bar
# OK
# 同时某个分布式锁被淘汰了 → 两个客户端同时拿到锁 → 数据错乱
```

::: warn 小心踩坑
**`allkeys-lru` 会淘汰分布式锁、任务队列、幂等记录。**
如果你的 Redis 同时用作“缓存”和“锁/队列”，必须用 `volatile-*` 策略并且**给缓存 key 设 TTL、不给锁 key 设 TTL**。但更推荐的做法是**把锁和队列拆到独立实例**——一个实例只做一件事，策略才可能正确。
:::

## 3.3 淘汰过程会阻塞吗

会，而且比想象中严重。

```text
触发条件：每次写命令执行前检查 used_memory > maxmemory
执行过程：循环采样 → 找到候选 → 删除 → 再检查 → 直到低于 maxmemory
```

**如果内存超出很多，一次写命令里可能删掉几百个 key。** 每个 key 的删除如果是大 key（List/Hash），还要遍历释放——这段时间全在主线程。

### 观察淘汰的真实代价

```bash
redis-cli info stats | grep evicted_keys
# evicted_keys:0

# 同时看
redis-cli info commandstats | grep -E 'cmdstat_(get|set)'
# cmdstat_get:calls=1234567,usec=308642,usec_per_call=0.25
# 如果 usec_per_call 从 0.25 涨到 5，说明单命令时间涨了 20 倍

# 最关键：延迟分布
redis-cli --latency-history -i 5
# min: 0, max: 1, avg: 0.34 (500 samples)
# 出现 max: 87 的尖峰，且和 evicted_keys 增长对得上 → 淘汰阻塞
```

### 缓解：把淘汰放到后台

```conf
# Redis 7.0+
lazyfree-lazy-eviction yes
```

开启后淘汰的“释放”动作在后台线程做，主线程只做“从 keyspace 摘除”。**注意：`used_memory` 会立即下降，但 `used_memory_rss` 会滞后**——这不是泄漏，是后台线程还没释放完。

## 3.4 过期 + 淘汰 + 持久化的交互

这三个机制会在某些场景下产生反直觉的结果。

### 场景一：从库不主动过期

```text
主库：key 过期 → 主库删除 → 发 DEL 给从库 → 从库删除
从库：读到已过期的 key，**不会自己删**，而是返回 nil（逻辑过期）
      同时等主库发 DEL
```

**后果**：如果主从断连很久，从库上堆积大量逻辑过期但物理存在的 key，内存不降。**这就是“从库内存比主库高”的常见原因。**

```bash
# 确诊
redis-cli -h slave info memory | grep used_memory_human
redis-cli -h master info memory | grep used_memory_human
# 从库明显更高 + 主从断连过 → 就是这个
```

解法：`REPLICAOF NO ONE` 然后重新 `REPLICAOF host port`（全量同步），或者等主从追平后从库会收到 DEL。

### 场景二：RDB 里的过期 key

RDB 保存时**不包含已过期的 key**（主库视角），但包含“设了 TTL 还没到期”的 key。加载 RDB 时：

- 主库：加载后立即异步清理已过期的
- 从库：全部加载，等主库 DEL

**RDB 文件大小 ≠ 恢复后的内存大小**，就是这个原因。

### 场景三：AOF 重写与过期

AOF 重写时，已过期的 key 不会写入 AOF。但如果 key 在重写过程中过期，可能被写入——加载时检查 TTL 再删。

**AOF 重写期间的内存峰值** = `used_memory` + `aof_rewrite_buffer` + COW 页。这是 AOF 机器比 RDB 机器需要更多内存的原因。

## 3.5 三种策略的选择决策树

```text
你的 Redis 存的是什么？
│
├─ 纯缓存，丢了可以从数据库重建
│   ├─ 有全量扫描/预热任务 ──────→ allkeys-lfu
│   └─ 没有 ────────────────────→ allkeys-lru
│
├─ 缓存 + 持久数据（锁、队列、计数）
│   ├─ 能拆成两个实例 ──────────→ 【推荐】拆开，缓存用 allkeys-lru，持久用 noeviction
│   └─ 不能拆
│       ├─ 持久数据都设了 TTL ──→ volatile-lru（但要小心 TTL 到期数据消失）
│       └─ 有永久 key ──────────→ noeviction（宁可写入报错，不可丢数据）
│
└─ 当数据库用（不能丢任何数据）
    └───────────────────────────→ noeviction + AOF everysec + 主从
```

**决策树的核心问题是：“如果这个 key 被悄悄删掉，业务会不会错？”**
答案是“会”，就不能用 `allkeys-*`。

## 3.6 监控：五个必须看的指标

```promql
# ① 内存使用率
redis_memory_used_bytes / redis_memory_max_bytes > 0.85

# ② 淘汰速率（>0 就说明已经在被动失血）
rate(redis_evicted_keys_total[5m]) > 0

# ③ 过期速率异常（突增说明有集中过期）
rate(redis_expired_keys_total[5m]) > 1000

# ④ 碎片率
redis_mem_fragmentation_ratio > 1.5

# ⑤ 命中率（跌了说明淘汰伤到了热数据）
rate(redis_keyspace_hits_total[5m])
/ (rate(redis_keyspace_hits_total[5m]) + rate(redis_keyspace_misses_total[5m])) < 0.9
```

**第 ② 和第 ⑤ 要一起看**：淘汰有发生但命中率没跌，说明淘汰的都是冷数据，问题不大；淘汰有发生且命中率在跌，说明热数据正在被淘汰，**必须立刻扩容或修 key 设计**。

::: tip 一句话记住
**过期是业务问题，淘汰是容量问题。**
集中过期会让 CPU 打满但内存不降；淘汰会造成命中率下跌而所有指标看起来都正常。
一句 `CONFIG SET maxmemory-policy noeviction` 也许比扩容 32GB 更能保住数据。
:::

::: warn 小心踩坑
- **统一时间过期 = 定时炸弹**，TTL 必须加抖动。
- **`allkeys-lru` 会吃掉你的分布式锁**。锁和缓存必须分开实例。
- **从库内存高于主库是正常的**（从库不主动过期），不要当成泄漏。
- **`evicted_keys` 一涨就要处理**，它意味着“正在丢数据换内存”。
- **LRU 的 `maxmemory-samples=5` 精度一般**，命中率敏感时调到 10。
:::

::: note 补充说明
Redis 的 `hz` 配置同时控制定期删除、客户端超时检测、`BGSAVE` 触发判断等多个后台任务。把 `hz` 从 10 调到 100 会显著增加 CPU，但延迟抖动反而可能改善（因为每个任务做得少）。一般建议 10–20，不要超过 100。
:::

::: do 动手试试
观察一次真实的“集中过期”：

```bash
# 1. 灌 10 万个 5 秒后过期的 key
redis-cli eval "
  local n = tonumber(ARGV[1])
  for i=1,n do redis.call('SETEX','tmp:'..i,5,'v') end
  return n
" 0 100000

# 2. 等待过期，同时记录 CPU 和内存
watch -n 1 'redis-cli info memory | grep used_memory_human; redis-cli info stats | grep expired_keys'

# 3. 观察 expired_keys 的增长速率
#    如果每秒只掉几千个，说明清理速度被抽样机制限制

# 4. 手工 SCAN 清理全部，对比耗时
time (redis-cli --scan --pattern 'tmp:*' --count 1000 | xargs -n 100 redis-cli unlink > /dev/null)

# 5. 把 hz 调到 100 再来一次，对比清理速度
redis-cli config set hz 100
```
:::
