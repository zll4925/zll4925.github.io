<!-- part: 二、Redis -->

# 第 2 章　Redis 的内存模型

> `INFO memory` 里的六个数字，能解释 Redis 九成的“内存异常”。但大部分人对它们的理解只到“used_memory 大了就该扩容”。

## 2.1 一个 key 到底占多少字节

很多人以为 `SET user:1 "hello"` 只占 5 字节加一点开销。实际上：

```text
一个 key-value 在 Redis 里的实际占用（64 位系统）
─────────────────────────────────────────────
redisObject（value）        16 字节
key 的 SDS                  len + alloc + flags + buf
                            "user:1" = 3 + 8 + 1 + 1 + 6 ≈ 16 字节
value 的 SDS（"hello"）      3 + 8 + 1 + 1 + 6 ≈ 16 字节
dictEntry                   24 字节（key 指针 + value 指针 + next 指针）
全局哈希表的桶分摊            8 字节（负载因子 ~1 时）
─────────────────────────────────────────────
合计                        约 80 字节，是数据本身（5 字节）的 16 倍
```

**小 key 的开销倍率极高**。100 万个 `user:1..user:1000000` 这样的 String，即使 value 只有 10 字节，也要吃掉：

```text
1,000,000 × (16 + 24 + 8 + key_sds) 
≈ 1,000,000 × 90 字节
≈ 86 MB
```

而真实数据只有 10MB。**这就是为什么“预估容量”永远比“实际数据量”小得多。**

### 用 MEMORY USAGE 测量

```bash
redis-cli memory usage user:1
# (integer) 104

# 加 SAMPLES 参数对集合类型抽样估算
redis-cli memory usage bigset SAMPLES 0
```

### 不同数据结构的开销倍率

| 类型 | 典型开销 | 说明 |
|---|---|---|
| String（短、小） | **16–20 倍** | 全是固定开销 |
| String（长、1KB+） | 1.1–1.3 倍 | 接近线性 |
| Hash（小，<128 字段） | **5–10 倍** | 用 listpack 编码，省 |
| Hash（大，>512 字段） | 2–3 倍 | 转 hashtable，dictEntry 开销 |
| ZSet（小） | 5–8 倍 | listpack |
| ZSet（大） | **3–5 倍** | skiplist + dict 双重索引 |
| List（小） | 5–8 倍 | quicklist + listpack 节点 |
| Set（intset，全是整数） | **2–3 倍** | 最省的类型 |

**最有用的结论**：**用 Hash 存小对象，比用多个 String 省 2–3 倍**。

```bash
# 差：三个 String
SET user:1:name "tom"
SET user:1:age "28"
SET user:1:city "sh"
# 约 3 × 100 = 300 字节

# 好：一个 Hash
HSET user:1 name "tom" age "28" city "sh"
# 约 120 字节
```

## 2.2 六个内存指标

```bash
redis-cli info memory
```

```text
used_memory:1073741824             # Redis 分配器记录的字节数
used_memory_human:1.00G
used_memory_rss:1610612736         # 操作系统看到的物理内存
used_memory_rss_human:1.50G
used_memory_peak:1207959552
used_memory_lua:31744
used_memory_scripts:0
maxmemory:2147483648
maxmemory_human:2.00G
maxmemory_policy:allkeys-lru
mem_fragmentation_ratio:1.50
mem_allocator:jemalloc-5.2.1
```

### used_memory 与 used_memory_rss 的差

```text
mem_fragmentation_ratio = used_memory_rss / used_memory
```

| 比值 | 含义 | 处理 |
|---|---|---|
| 1.0–1.2 | 健康 | 无 |
| 1.2–1.5 | 轻度碎片 | 观察 |
| > 1.5 | 碎片严重 | 开 `activedefrag`，或低峰重启 |
| > 2.0 | 严重碎片 | 必须处理，否则 OOM 风险 |
| **< 1.0** | **部分内存被 swap** | **紧急**：延迟会暴涨，检查 `vm.swappiness` |

```bash
# 碎片率 < 1 时的确诊
PID=$(pgrep -o redis-server)
grep -E '^(Rss|Swap):' /proc/$PID/smaps_rollup
# Swap 不为 0 就是被换出了

# 确认 swappiness
cat /proc/sys/vm/swappiness    # Redis 机器建议设 1，不是 0（0 会让 OOM killer 更激进）
```

### maxmemory 该设多少

```text
maxmemory = 物理内存 × 0.6 ~ 0.75
```

留出 25–40% 的原因：

1. **COW（copy-on-write）**：`BGSAVE` fork 出的子进程与父进程共享页，但写入时会复制。最坏情况（所有页都在 5 分钟内被改）内存翻倍
2. **碎片**：上面那个 ratio
3. **连接缓冲**：每个 client 的输出缓冲
4. **复制 backlog**：`repl-backlog-size`

一个 16GB 的机器：

```conf
maxmemory 10gb
maxmemory-policy allkeys-lru
```

留 6GB 给 COW 峰值和碎片。

::: warn 小心踩坑
**`maxmemory` 设成物理内存的 90% 是常见的致命错误**。BGSAVE 时 RSS 可能到 `used_memory × 2`，直接触发 OOM killer。Redis 被 kill 时如果 AOF 正在写，还有可能留下半个命令，下次启动 AOF 加载失败。
:::

## 2.3 编码与阈值：为什么“小”这么重要

Redis 对每种类型有两种编码——紧凑型（省内存但操作慢）和通用型（快但费内存）。阈值是配置项，**理解阈值是优化内存的第一把钥匙**。

```conf
# 这四行决定了 90% 的内存大小
hash-max-listpack-entries 128       # 字段数 ≤ 128 用 listpack
hash-max-listpack-value 64          # 字段值 ≤ 64 字节
list-max-listpack-size -2           # 负数表示按大小分档
set-max-intset-entries 512          # 全是整数且 ≤ 512 用 intset
zset-max-listpack-entries 128
zset-max-listpack-value 64
```

### 越界的代价是断崖式的

```bash
# 实测：一个 Hash 从 128 个字段加到 129 个字段
redis-cli config set hash-max-listpack-entries 128
# 128 字段时
redis-cli memory usage h1
# (integer) 1864      ← listpack，紧凑

redis-cli hset h1 field129 v
redis-cli memory usage h1
# (integer) 8920      ← 转 hashtable，4.8 倍！
```

**一个字段让内存涨了 4.8 倍。** 这不是个例，是所有编码转换的共同特征。

### 编码诊断

```bash
redis-cli object encoding user:1
# "embstr" / "int" / "raw" / "listpack" / "hashtable" / "skiplist" / "intset" / "quicklist"
```

| 编码 | 类型 | 含义 |
|---|---|---|
| `int` | String | 能用 long 表示的数字，直接存在指针里，**最省** |
| `embstr` | String | ≤ 44 字节，一次分配 |
| `raw` | String | > 44 字节，两次分配 |
| `listpack` | Hash/ZSet | 紧凑，适合小集合 |
| `hashtable` | Hash/Set | 通用，开销大 |
| `intset` | Set | 全整数，**极省** |
| `quicklist` | List | 双向链表 + listpack 节点 |
| `skiplist` | ZSet | 大 ZSet 的标准实现 |

### 实用优化清单

```bash
# 1. 找出哪些 key 大到"越界"了
redis-cli --bigkeys
redis-cli --memkeys        # 按内存排序，比 --bigkeys 更准确

# 2. 扫描所有越界的大 Hash / ZSet
redis-cli --scan --pattern 'user:*' --count 1000 | while read k; do
  t=$(redis-cli type "$k")
  if [ "$t" = "hash" ]; then
    n=$(redis-cli hlen "$k")
    [ "$n" -gt 128 ] && echo "$k hash len=$n"
  fi
done
```

## 2.4 大 key：定义、危害与发现

### 什么算大 key

没有绝对标准，但可以用这两条：

```text
按体积：单个 value > 10MB，或集合元素总数 > 5000
按耗时：单个命令执行 > 5ms（看 slowlog）
```

**“耗时”这条更实用**——1MB 的 String `GET` 很快（单次 memcpy），但 1MB 的 ZSet `ZRANGE 0 -1` 要序列化 5000 个元素，网络传输就要几十毫秒。

### 大 key 的四重危害

```text
① 阻塞：DEL 一个 100MB 的 Hash 要 400ms，期间所有请求排队
② 网络：GET 一个 50MB 的 value，千兆网卡要 400ms，其他请求被挤
③ 内存不均：Cluster 里大 key 所在的节点内存远高于其他节点
④ 复制：主从同步时单个大 key 的一次性传输会拉长全量同步时间
```

第 ① 点有个专门的解法——**`UNLINK` 代替 `DEL`**（4.0+）：

```bash
# DEL 同步释放，阻塞主线程
DEL bighash

# UNLINK 先把 key 从 keyspace 摘掉，实际释放放到后台线程
UNLINK bighash
# 返回 1 表示"已标记删除"，内存释放是异步的
```

Redis 7.x 还可以直接把惰性释放线程调大：

```conf
lazyfree-lazy-user-del yes
lazyfree-lazy-user-flush yes
lazyfree-lazy-expire yes
lazyfree-lazy-server-del yes
lazyfree-lazy-eviction yes
```

全开之后，`DEL` 的行为等同于 `UNLINK`。

### 发现大 key 的三种方法

```bash
# 方法一：--bigkeys（会扫全库，阻塞风险，建议从从库跑）
redis-cli --bigkeys -i 0.1      # -i 0.1 表示每 100 条命令 sleep 0.1 秒
# 输出各类最大的 key 和平均大小

# 方法二：--memkeys（3.x+，直接按内存排序）
redis-cli --memkeys -i 0.1

# 方法三：SCAN + MEMORY USAGE（最准，最慢）
redis-cli --scan --count 1000 | while read k; do
  u=$(redis-cli memory usage "$k" 2>/dev/null)
  [ -n "$u" ] && [ "$u" -gt 10485760 ] && echo "$u $k"
done | sort -rn | head -20
```

**生产建议**：从**从库**跑 `--bigkeys`，或者用 `redis-cli --cluster call` 分片跑，避免主库阻塞。

### 治理：拆分

```text
问题：user:1 的订单列表，一个 List 有 20 万个元素
────────────────────────────────────
方案 A：分页拆分
  orders:1:0    → 元素 0-999
  orders:1:1    → 元素 1000-1999
  ...
  读第 N 页时分片查找。复杂但彻底。

方案 B：换成 ZSet + 只保留最近 N 条
  ZADD orders:1 <timestamp> <orderId>
  ZREMRANGEBYRANK orders:1 0 -10001    # 只留最近 10000 条
  加一个定时清理任务。简单，多数场景够用。

方案 C：不放 Redis
  订单列表本来就该查数据库（有分页、有筛选），
  缓存只缓存"最近 20 条"。
```

**大多数大 key 的正确解法是 C**：问一句“这个数据结构真的需要整体放 Redis 吗”。

## 2.5 内存增长归因实验

当 `used_memory` 涨了 2GB，你怎么知道是谁涨的？

```bash
# ① 按 key 前缀统计（SCAN 遍历，从从库跑）
#!/bin/bash
redis-cli --scan --count 500 | awk -F: '{print $1}' | sort | uniq -c | sort -rn | head -20

# ② 更精确：按前缀累计内存
redis-cli --scan --count 500 | while read k; do
  p=$(echo "$k" | cut -d: -f1)
  u=$(redis-cli memory usage "$k" 2>/dev/null || echo 0)
  echo "$p $u"
done | awk '{a[$1]+=$2} END{for(p in a) printf "%12d %s\n", a[p], p}' | sort -rn | head -20

# ③ 对比两个时间点，看谁涨了
#    第一次采样存文件，一小时后再采一次，用 join 对比
```

**第 ③ 步是关键**——单次快照看不出“谁在长”，只有对比才能定位。

::: tip 一句话记住
Redis 的内存不是“数据量”，是**“数据量 × 开销倍率”**。
小 key 的倍率能到 20 倍，大 Hash 越界一次就能涨 5 倍。**先看编码，再看数据量。**
:::

::: warn 小心踩坑
- **`DEL` 大 key 会阻塞主线程**，用 `UNLINK`。
- **`--bigkeys` 会扫全库**，主库上跑可能卡住，从库跑或者加 `-i`。
- **编码阈值不要随便调大**：`hash-max-listpack-entries` 调到 1000 会让每个操作变慢（listpack 是线性查找）。
- **`maxmemory` 只算 used_memory，不算 rss**，所以设成内存的 90% 一定会在 BGSAVE 时炸。
:::

::: note 补充说明
Redis 7.0 之后 `hash-max-ziplist-*` 改名为 `hash-max-listpack-*`，`zset-max-ziplist-*` 改为 `zset-max-listpack-*`。旧配置名仍然兼容，但新版本 `CONFIG GET` 只会返回新名字，脚本里如果硬编码了旧名会拿不到值。
:::

::: do 动手试试
做一次“编码越界”实测，建立数量级直觉：

```bash
# 1. 建一个 128 字段的 Hash
for i in $(seq 1 128); do redis-cli hset t h$i v$i > /dev/null; done
redis-cli memory usage t
redis-cli object encoding t

# 2. 加到 129 个
redis-cli hset t h129 v129 > /dev/null
redis-cli memory usage t
redis-cli object encoding t

# 3. 改成 1000 个字段再测
for i in $(seq 130 1000); do redis-cli hset t h$i v$i > /dev/null; done
redis-cli memory usage t

# 4. 对比 DEL 和 UNLINK 的耗时
redis-cli config resetstat
time redis-cli del t
# 重建后再测
time redis-cli unlink t
```
:::
