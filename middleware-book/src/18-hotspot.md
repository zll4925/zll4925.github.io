<!-- part: 五、故障、容量与热点 -->

# 第 18 章　热点与打散：热 key、热分区

> 中间件的负载均衡是“按 key 哈希”，但业务的热点从来不是均匀的。一个爆款商品、一个大 V 用户、一个热门话题，就能让一个分片扛下 80% 的流量。

## 21.1 热点的三种形态

```text
① 热 key（Redis）
   一个 key 被极高频率访问
   例：秒杀商品的库存 key，QPS 20 万，全在同一个分片

② 热分区（Kafka）
   一个分区的消息量远超其他
   例：按 userId 分区，某个大客户的消息量占 70%

③ 热分片（ES）
   一个分片的查询量远超其他
   例：按 user_id routing，某个大租户的查询全在一个分片
```

**共同后果**：单个节点 CPU/网络打满，其他节点闲着，整体吞吐被最慢的那个拖住。

## 21.2 发现热点

### Redis：怎么知道哪个 key 热

```bash
# 方法一：redis-cli --hotkeys（需要 maxmemory-policy 是 lfu）
redis-cli --hotkeys
# [11.11%] Hot key 'product:10001' found so far with counter 1234
# 注意：要求 LFU 策略，且会给 CPU 造成一定压力

# 方法二：MONITOR（危险，只用于短时间排查）
redis-cli monitor | head -10000 | awk '{print $4}' | sort | uniq -c | sort -rn | head
# 会显著降低性能，只跑几秒

# 方法三：从客户端侧统计（最安全）
# 在应用里加一个采样器：每 1000 次访问记录一次 key
```

**Redis 7.0+ 的 `CLIENT NO-EVICT` 和分片级别统计不够用**，实际最可靠的是**客户端埋点**——因为热 key 的定义依赖业务视角。

```python
# 应用侧热点采样
import collections, threading, time

class HotKeySampler:
    def __init__(self, sample_rate=1000, window=60):
        self.sample_rate = sample_rate
        self.window = window
        self.counter = collections.Counter()
        self.n = 0
        self.lock = threading.Lock()

    def record(self, key):
        self.n += 1
        if self.n % self.sample_rate != 0:
            return
        with self.lock:
            self.counter[key] += 1

    def report(self):
        with self.lock:
            top = self.counter.most_common(20)
            self.counter.clear()
        return [(k, c * self.sample_rate / self.window) for k, c in top]

sampler = HotKeySampler()

def get_product(pid):
    key = f'product:{pid}'
    sampler.record(key)
    return redis.get(key)
```

### Kafka：怎么知道哪个分区热

```bash
# 用 GetOffsetShell 看每个分区的消息量
kafka-run-class.sh kafka.tools.GetOffsetShell \
  --bootstrap-server localhost:9092 --topic orders --time -1

# 输出
# orders:0:1000000
# orders:1:1000000
# orders:2:8800000      ← 这个分区是其他的 8.8 倍
```

```promql
# Prometheus 写法
sum by (partition) (rate(kafka_topic_partition_current_offset[5m]))
```

### ES：怎么知道哪个分片热

```bash
# 各分片的查询量
curl -s 'localhost:9200/_cat/shards/orders?v&h=index,shard,prirep,docs,store,node'

# 更细：节点级别的搜索速率
curl -s 'localhost:9200/_nodes/stats/indices/search?pretty' | \
  grep -E 'query_total|query_time_in_millis'
```

## 21.3 Redis 热 key 的四种解法

### 解法一：本地缓存（最有效）

```text
热 key 的共同特征：极度集中，且通常"变化不频繁"
（如果变化频繁，它就不是"缓存"能解决的问题）

→ 把热 key 放到应用本地缓存
→ 90% 的请求本地命中，只有 10% 到 Redis
→ Redis 压力直接降一个数量级
```

```java
Caffeine<String, String> hotCache = Caffeine.newBuilder()
    .maximumSize(1000)
    .expireAfterWrite(5, TimeUnit.SECONDS)
    .build();

String get(String key) {
    return hotCache.get(key, k -> redis.get(k));
}
```

**为什么 TTL 设 5 秒**：

```text
热 key 往往是"库存数""剩余名额"这类需要相对实时的数据
5 秒的不一致多数业务能接受
如果业务不能接受（比如秒杀库存），本地缓存就不能用
```

### 解法二：key 打散（读扩展）

```text
问题：product:10001 一个 key，一个分片

解决：拆成 N 份
  product:10001:0
  product:10001:1
  ...
  product:10001:9

读：随机选一个分片读（10 个 key 内容相同）
写：写 10 个 key（或者用消息队列异步同步）

效果：单个 key 的读 QPS 分散到 10 个分片
```

```python
import random

def get_hot(key, replicas=10):
    idx = random.randint(0, replicas - 1)
    return redis.get(f'{key}:{idx}')

def set_hot(key, value, replicas=10, ttl=300):
    pipe = redis.pipeline()
    for i in range(replicas):
        pipe.setex(f'{key}:{i}', ttl, value)
    pipe.execute()
```

**代价**：

```text
① 写放大 N 倍（内存 N 倍）
② 写的时候 N 个 key 不是原子的（可能读到不一致的）
③ 只适合"读多写极少"的场景
```

**所以打散只用于：库存、配置、榜单这类“读远多于写”的数据。**

### 解法三：读写分离 + 从库分流

```text
热 key 的读请求分到多个从库
→ 前提：客户端能接受"从库可能数据旧一点"
→ 前提：从库数量足够
```

```python
# 简单的从库轮询
slaves = ['10.0.0.2', '10.0.0.3']
def get_from_replica(key):
    host = random.choice(slaves)
    return Redis(host=host).get(key)
```

### 解法四：限流（最后一道闸）

```text
如果以上都做不到，至少不要把 Redis 打挂：
对单个 key 的访问做限流，超过就返回兜底值
```

```lua
-- 单 key 限流：每秒最多 N 次
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local current = redis.call('INCR', key)
if current == 1 then
  redis.call('EXPIRE', key, 1)
end
if current > limit then
  return 0
end
return 1
```

## 21.4 Kafka 热分区的三种解法

### 原因分析

```text
热分区通常来自分区键的设计：
① 用 userId 做 key，某个大客户的消息量占 70%
② 用 null key（轮询分区），本来应该均匀
   但消息大小差异极大（有的 100B，有的 1MB）
   → 按"条数"均匀，但按"字节数"极不均匀
③ 用订单 ID 做 key，但订单 ID 是递增的
   → 某些 ID 段对应的业务特别多
```

### 解法一：复合分区键

```java
// 差：单一 userId
String key = userId;

// 好：userId + 随机后缀（打散，但同一用户的消息不再有序）
String key = userId + "-" + (int)(Math.random() * 10);

// 更好：userId + 业务后缀（保持业务内有序）
String key = userId + "-" + orderType;
```

**取舍**：

```text
如果业务要求"同一用户的消息有序"→ 不能打散
如果只要求"同一订单的消息有序"→ 用 orderId 做 key
如果不要求有序 → 打散
```

### 解法二：按字节数分区

```text
自定义 Partitioner：不按 key 哈希，而是按"当前分区的字节数"选最少的

优点：字节维度均匀
缺点：同一 key 可能去不同分区（破坏有序性）
     需要维护分区负载的共享状态（复杂）
```

```java
public class ByteAwarePartitioner implements Partitioner {
    private final AtomicLongArray partitionBytes;   // 每个分区已写入字节

    @Override
    public int partition(String topic, Object key, byte[] keyBytes,
                         Object value, byte[] valueBytes, Cluster cluster) {
        int n = cluster.partitionCountForTopic(topic);
        int minIdx = 0;
        long minVal = Long.MAX_VALUE;
        for (int i = 0; i < n; i++) {
            long v = partitionBytes.get(i);
            if (v < minVal) { minVal = v; minIdx = i; }
        }
        partitionBytes.addAndGet(minIdx, valueBytes == null ? 0 : valueBytes.length);
        return minIdx;
    }
}
```

### 解法三：大 key 单独 topic

```text
如果某个客户的消息量就是大，最彻底的做法是：
给它单独一个 topic（甚至单独一套集群）
→ 它的流量不影响其他客户
```

**这就是“大租户隔离”**，在多租户 SaaS 里是标准做法。

## 21.5 ES 热分片的解法

```text
原因：用 user_id / tenant_id 做 routing，某个大租户的查询全落在一个分片

解法一：不用 routing，让查询广播到所有分片
  → 每个分片都分担一点
  → 代价：查询要等所有分片返回（受最慢的影响）

解法二：routing 加后缀（和 Redis 打散类似）
  routing = tenant_id + "-" + (hash % 4)
  → 大租户的数据分散到 4 个分片
  → 代价：查询时要查 4 次（4 个 routing 值）

解法三：大租户单独索引
  → 索引级隔离，最彻底
```

## 21.6 一个完整的热点治理案例

### 背景

```text
场景：电商详情页
Redis：3 主 3 从 Cluster
商品详情缓存：product:{id}，TTL 30 分钟
日常 QPS：15 万（读）

某次活动：一个爆款商品的 QPS 到 8 万
```

### 现象

```text
活动开始 3 分钟：
  Cluster 节点 A 的 CPU 从 30% 涨到 95%
  其他两个节点还是 30%
  该节点的延迟从 0.5ms 涨到 40ms
  应用侧出现大量超时

→ 典型的"热 key 集中在单个分片"
```

### 处置（当天）

```bash
# ① 立刻确认是哪个 key
redis-cli --hotkeys -c -p 6379 --cluster | head -5
# Hot key 'product:88888' with counter 18234

# ② 应急：本地缓存
# 改配置（如果有开关）或者紧急发版，加本地缓存 5 秒
# 效果：80% 请求不再到 Redis

# ③ 同时：临时打散
# 手动把 key 复制成 10 份
for i in $(seq 0 9); do
  redis-cli -c set "product:88888:$i" "$(redis-cli -c get product:88888)" EX 300
done
# 应用侧改成随机读其中一份（需要发版，或者用开关控制）
```

**只靠 ② 就把 CPU 从 95% 降到 55%。**

### 长期改进

```text
① 通用能力：应用侧统一加"热点探测 + 本地缓存"
   - 采样统计，自动识别热点 key
   - 热点 key 自动进本地缓存（5 秒 TTL）

② 写路径优化：
   - 商品详情本身不常变 → TTL 从 30 分钟延长到 2 小时
   - 减少被动淘汰导致的 miss

③ 容量：增加从库，读请求分散

④ 预案：
   - 活动前压测爆款商品
   - 准备"打散开关"（配置中心可切）
```

### 事后数据

```text
                改造前        改造后
Redis CPU 峰值   95%          48%
读 p99          40ms          ？1.2ms
超时率          3.2%          0.01%
需要扩容        是            否
```

## 21.7 热点治理的通用框架

```text
① 发现
   □ 有热点探测机制（采样统计）
   □ 能按 key/分区/分片看到流量分布
   □ 有"单分片流量占比"的监控

② 缓解（不改代码能做到的）
   □ 本地缓存
   □ 从库/副本分流
   □ 限流

③ 根治（要改设计）
   □ key 打散（读多写少场景）
   □ 分区键重设计
   □ 大租户/大 key 隔离

④ 预防
   □ 活动前压测热点商品
   □ 有开关能快速打开/关闭打散
   □ 容量按"单点峰值"而不是"平均"规划
```

::: tip 一句话记住
**热点的本质是"按 key 哈希"和"业务的天然倾斜"之间的矛盾。**
解法只有三条：**让副本更多（本地缓存/从库）、让 key 更多（打散）、让热点更少（隔离）**。
:::

::: warn 小心踩坑
- **`--hotkeys` 需要 LFU 策略**，LRU 下不可用。
- **`MONITOR` 会导致性能暴跌**，只能跑几秒。
- **key 打散会带来写放大和不一致**，只适合读多写极少的数据。
- **打散之后原来的 key 要清理**，否则内存翻倍。
- **Kafka 按条数均衡不等于按字节均衡**，大消息 topic 必然有热分区。
- **热 key 在 Cluster 里只能通过 key 名判断属于哪个槽**，`CLUSTER KEYSLOT key` 可以算。
:::

::: note 补充说明
Redis 6.0 之后有 `CLIENT NO-EVICT`（保护连接不被淘汰），7.0 有 `OBJECT FREQ` 的改进，但都没有提供“全局热点排行”。阿里云、腾讯云的 Redis 有“热 key 分析”功能（基于代理层统计），自建环境需要自己在客户端或代理层做。如果有条件，在客户端 SDK 里内置热点采样是最实用的方案。
:::

::: do 动手试试
在你的 Redis 上手工制造一次热点，然后观察：

```bash
# 1. 灌入 1000 个 key（模拟正常分布）
for i in $(seq 1 1000); do redis-cli -c set "test:$i" "v$i" > /dev/null; done

# 2. 用基准测试工具打单个 key（制造热点）
redis-benchmark -h localhost -p 6379 -n 500000 -c 50 -q -t get \
  2>/dev/null
# 或者更直接
for i in $(seq 1 100000); do redis-cli -c get "test:1" > /dev/null; done &

# 3. 同时看各节点的 CPU
# 如果 Cluster 模式，能看到某个节点 CPU 明显更高
redis-cli -c -p 6379 info cpu

# 4. 算这个 key 属于哪个槽
redis-cli -c -p 6379 cluster keyslot "test:1"

# 5. 尝试打散，对比效果
for i in $(seq 0 9); do redis-cli -c set "test:1:$i" "v" EX 300 > /dev/null; done
redis-benchmark -h localhost -p 6379 -n 500000 -c 50 -q -t get -k 1
# 自己写个脚本随机读 10 份，对比 QPS
```
:::
