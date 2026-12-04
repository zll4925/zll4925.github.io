<!-- part: 七、收尾 -->

# 第 23 章　一个晚上的三次故障

> 这一章把前面所有知识点串起来，看它们在真实场景里是怎么互相牵连的。
> 一次发布，引发了三层故障，每一层看起来都是“独立的问题”。

## 23.1 背景

```text
系统：某在线教育平台
规模：200 台应用服务器，Redis 主从（1 主 2 从，64GB），Kafka 3 broker，MySQL 主从

当晚的操作：一次常规的业务发布
  内容：商品详情页改版（加了一些新的展示字段 + 新的推荐逻辑）
  影响：无数据库变更，无中间件变更
  评估：低风险
```

## 23.2 时间线

```text
19:30  发布开始（滚动，20 个实例）
19:42  发布完成
19:45  告警：Redis 内存使用率从 62% 涨到 78%
19:50  告警：Redis 某从库内存 91%
19:58  告警：MySQL QPS 从 8000 涨到 22000
20:05  告警：Redis 主库开始 evict（淘汰）
20:08  业务反馈：商品详情页加载 3–8 秒
20:12  告警：Kafka 消费 lag 从 500 涨到 8 万
20:20  告警：应用实例 CPU 90%，出现 502
20:35  人工介入
21:10  第一次恢复
21:20  再次故障
22:00  第二次恢复
```

**从发布完成到业务受影响，只有 25 分钟——而这 25 分钟里，故障已经跨了三层。**

## 23.3 第一层：Redis 内存为什么会涨 16%

### 现象

```bash
redis-cli info memory
# used_memory: 51.2G  (从 40G 涨到 51G)
# maxmemory: 64G
# evicted_keys: 0     （19:45 时）
# mem_fragmentation_ratio: 1.08
```

### 排查

```bash
# 对比发布前后的 key 数量
redis-cli dbsize
# 发布前: 12,400,000
# 发布后: 19,800,000      ← 涨了 740 万个

# 按前缀看
redis-cli --scan --count 500 | cut -d: -f1 | sort | uniq -c | sort -rn | head -10
#  8400000 product          ← 老 key
#  4500000 recommend        ← 新 key！发布引入的
#  1900000 rec:detail       ← 新 key
#  ...
```

### 根因

```text
新发布加了两类缓存：
① recommend:user:{id} → 用户的推荐列表（10 个商品）
② rec:detail:{id} → 推荐商品的详情快照

问题：
- 没有设置 TTL（代码里忘了加 expire）
- 一个用户 1 页 = 1 个 recommend key + 10 个 rec:detail key
- 首次访问就写缓存，24 小时内有 45 万活跃用户访问
  → 45 万 × 11 = 495 万个 key
  → 每个 key 平均 300 字节 → 1.5GB
  → 加上对象开销 → 实际 4.7GB

而且 rec:detail 是"商品详情的副本"——和 product:{id} 存了同样的数据
→ 数据重复了，内存浪费一倍
```

### 这一层的关键判断

```text
如果只看"内存使用率 78%"，会得出"需要扩容"的结论
→ 但扩容 64GB → 128GB，两周后还会满（因为没 TTL，只增不减）
→ 这是"用钱掩盖设计问题"

正确的判断是：**"为什么新 key 没有 TTL"**
→ 这需要看代码，不是看监控
```

### 立刻处理（19:50–20:00）

```bash
# 不能直接删 recommend 和 rec:detail（业务在用）
# 但要给它们加上 TTL

# Redis 没有"批量设置 TTL"的命令，只能 SCAN + EXPIRE
# 740 万个 key，SCAN 一遍要几分钟，而且会给主库压力

# 应急方案：给新 key 设一个短 TTL，让它们自然过期
redis-cli --scan --pattern 'recommend:*' --count 1000 | \
  xargs -n 100 -P 4 redis-cli expire 3600 > /dev/null &

redis-cli --scan --pattern 'rec:detail:*' --count 1000 | \
  xargs -n 100 -P 4 redis-cli expire 3600 > /dev/null &
```

**这个操作本身有风险**：

```text
① SCAN 会给主库增加负载（虽然 SCAN 是渐进式的）
② 大量 EXPIRE 命令也是写操作
③ 一小时后这 740 万个 key 会同时过期 → 集中过期问题！

正确的做法是加抖动：
redis-cli --scan --pattern 'recommend:*' | while read k; do
  redis-cli expire "$k" $((1800 + RANDOM % 1200))
done
```

**但当时没做抖动——这为后面的第二次故障埋了雷。**

## 23.4 第二层：MySQL 为什么被打到 22000 QPS

### 现象

```text
20:00  Redis 内存降到 55%，看起来控制住了
20:05  Redis 主库 evicted_keys 开始增长
20:08  业务反馈详情页加载 3–8 秒
```

### 排查

```bash
# Redis 命中率
redis-cli info stats | grep -E 'keyspace_hits|keyspace_misses'
# keyspace_hits: 1848293
# keyspace_misses: 927461      ← 命中率 66%（原来 96%）

# 谁在 miss？
# 用 MONITOR 抓 10 秒
timeout 10 redis-cli monitor | awk '{print $4}' | cut -d: -f1 | sort | uniq -c | sort -rn
#  48213 "product       ← 商品详情大量 miss
#  12004 "recommend
#  ...
```

### 根因链条

```text
① rec:detail:{id} 存的是商品详情的副本（4GB）
② 内存压力下，LRU 开始淘汰
③ 淘汰时不区分 product 和 rec:detail——都是"很久没访问的"
④ 但 product 是热数据，rec:detail 是冷数据（大部分推荐商品没人看）
⑤ LRU 的"近似"特性（采样 5 个）让它淘汰了错误的对象
   → 一部分 product key 被淘汰
⑥ product 一旦 miss，请求穿透到 MySQL
⑦ 每个详情页请求要查 3 张表（商品、库存、价格）
   → 原来 MySQL QPS 8000，现在 22000
```

**这一层的核心认知**：**淘汰策略不会区分"业务重要性"。**

```text
Redis 只看到：
  - product:10001 上次访问 40 分钟前（被访问过一次）
  - rec:detail:10001 上次访问 40 分钟前（被访问过一次）
→ 对 Redis 来说它们一样"冷"
→ 但 product 是核心数据，rec:detail 是可再生的
```

### 这一层暴露的设计问题

```text
根本问题：不该把"派生数据"和"源数据"放在同一个 Redis 实例里

如果 rec:detail 放在独立实例：
  → 内存压力不影响 product
  → 淘汰只影响推荐位（可以让它降级）

这是"业务隔离"的价值，而发布前没人想到。
```

### 应急处理（20:10）

```bash
# ① 立刻降低淘汰压力：删掉一批明显没用的 rec:detail
redis-cli --scan --pattern 'rec:detail:*' --count 1000 | head -200000 | \
  xargs -n 100 -P 8 redis-cli unlink > /dev/null

# ② 同时：给 MySQL 加限流（在应用侧）
#    通过配置中心下发开关，把详情页的数据库查询限制在 10000 QPS

# ③ 预热 product 热点
#    从访问日志取 Top 10000 商品，批量重新加载
redis-cli --scan --pattern 'product:*' --count 1000 | head -10000 > /tmp/hot.txt
```

## 23.5 第三层：Kafka 消费 lag 为什么涨了 160 倍

### 现象

```text
20:12  lag 从 500 涨到 8 万
20:15  lag 涨到 20 万
```

### 排查

```bash
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group detail-view-log
# lag 均匀分布在 6 个分区上 → 不是热点

# 消费者状态
kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group detail-view-log --state
# PreparingRebalance    ← 在 rebalance！
```

### 根因

```text
这个消费组的消费者是"应用实例自己"（每个实例既是 Web 服务也是日志消费者）

① 20:08 开始，应用实例因为 MySQL 慢，请求处理时间从 50ms 涨到 3 秒
② 消费者线程和 Web 请求共享线程池（设计问题）
③ 消费者 poll 的间隔被拉长
④ 超过 max.poll.interval.ms（默认 5 分钟）
⑤ 被踢出组 → rebalance
⑥ rebalance 期间全组停止消费 → lag 涨
⑦ rebalance 完成后，消费要追赶，但实例还是慢 → 又超时 → 又 rebalance
```

**这是三层故障的“合流点”**：MySQL 慢 → 应用慢 → 消费者 rebalance → lag 涨。

### 应急处理（20:20）

```bash
# ① 先解决 MySQL 慢（第二层的处理生效后，应用会恢复）
# ② 临时提高 max.poll.interval.ms（需要重启消费者，慎用）
# ③ 或者：暂停这个消费组的消费，等业务恢复后再开
kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
  --delete-offsets --group detail-view-log --topic detail-view

# ④ 更好的：因为这个日志不是关键业务，直接跳过积压
kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
  --reset-offsets --group detail-view-log --topic detail-view --to-latest --execute
```

**牺牲了 20 分钟的浏览日志**——这笔交易是对的，因为浏览日志用于离线分析，丢 20 分钟不影响业务。

## 23.6 第一次恢复（20:35–21:10）

```text
20:35  人工介入，做了三件事：
  ① 删除 20 万个 rec:detail key（释放 1.2GB）
  ② 在应用侧开启"详情页数据库查询限流"
  ③ 把日志消费组 offset 重置到 latest

20:45  Redis 内存 58%，evicted_keys 停止增长
20:50  Redis 命中率回到 91%
20:55  MySQL QPS 回到 12000
21:00  lag 归零
21:10  业务恢复正常
```

## 23.7 第二次故障（21:20）——集中过期

### 现象

```text
21:20  Redis CPU 从 20% 涨到 95%
21:22  延迟从 0.5ms 涨到 60ms
21:25  命中率又跌到 70%
```

### 根因

```text
19:55 那次批量 EXPIRE 3600 的 key，在 20:55 过期了
但 20:55 时系统正在恢复，没注意到

740 万个 key 同时过期（因为是同一批设置的相同 TTL）
→ 定期删除循环连续触发
→ 主线程被 CPU 占满
→ 所有请求延迟暴涨
```

**这正是第 3 章讲的“集中过期”问题，而当时为了救火没加抖动。**

### 处理（21:30）

```bash
# ① 立刻降低 hz，减少定期删除的 CPU 占用？不，hz 越高删得越快
#    实际要做的是"主动清理"——用 SCAN 主动删，比等定期删除快

# 但主动 SCAN 也会占 CPU...

# ② 最有效的是：临时禁止写入（如果业务能接受）
#    不能接受

# ③ 实际做法：临时把 hz 从 10 提到 50，让清理更快（CPU 消耗更集中但更短）
redis-cli config set hz 50

# ④ 同时应用侧临时开启本地缓存（挡掉大部分请求）
#    通过配置中心开关

# ⑤ 等过期清理完，hz 改回 10
```

```text
21:40  CPU 从 95% 降到 40%
21:50  CPU 回到 20%
22:00  完全恢复
```

## 23.8 复盘：五个决策点

### 决策点一：发布评估为什么说“低风险”

```text
评估表里填的是：
  □ 有无数据库变更 → 无
  □ 有无配置变更 → 无
  □ 有无中间件变更 → 无
  → 低风险

漏掉的是：
  ✗ 新增了多少缓存 key？
  ✗ 这些 key 有没有 TTL？
  ✗ 缓存的数据量估算过吗？
```

**改进**：发布检查表加一行——**“新增缓存：key 数量、单 key 大小、TTL、估算内存增量”**。

### 决策点二：为什么先扩内存不是好方案

```text
78% 的使用率，第一反应是扩容。
但 74 万个新 key 里没有一个是设了 TTL 的——
扩容只是把"两周后满"变成"一个月后满"。

更重要的：这些 key 里有一半是"派生数据"，本不该存。
删掉派生数据 + 加 TTL，比扩容便宜 99%。
```

**改进**：容量告警的处理流程加一步——**“先问这是不是设计问题”**。

### 决策点三：为什么淘汰了热数据

```text
Redis 的 LRU 是近似算法，采样 5 个 key 选最久未用的。
在"冷热混杂"的实例里，这个近似会犯错。

更深的问题：源数据和派生数据混在一起。
```

**改进**：**按数据重要性拆实例**。缓存分三类：

```text
① 核心数据缓存（product、user）→ 独立实例，noeviction 或 volatile-lru
② 派生数据缓存（推荐、榜单）→ 独立实例，allkeys-lru，可降级
③ 临时数据（验证码、会话）→ 独立实例，volatile-ttl
```

### 决策点四：为什么消费者和 Web 服务混在一起

```text
这是个架构问题：应用实例既是 Web 服务又是 Kafka 消费者。
好处：部署简单，不用单独维护消费者集群
坏处：两者互相影响（Web 慢 → 消费者 rebalance）

更糟的是：它们共享线程池
```

**改进**：关键消费组独立部署（至少独立进程、独立线程池）。

### 决策点五：为什么批量 EXPIRE 不加抖动

```text
救火时想的是"先让它过期，别占内存"
没想到"同时过期"是更大的问题。

这是"用一个新的故障换掉旧故障"。
```

**改进**：任何批量操作（批量删除、批量设置 TTL、批量改配置）都要考虑“同时生效”的后果。

## 23.9 三个月后的改进清单

```text
① 缓存分层（最重要）
   - 核心缓存：1 主 2 从，64GB，noeviction
   - 派生缓存：1 主 1 从，32GB，allkeys-lru，可整体清空
   - 临时缓存：单实例，16GB

② 发布检查表新增
   □ 新增缓存 key 数、大小、TTL
   □ 缓存内存增量估算
   □ 是否需要预热

③ 监控新增
   □ 单 key 大小 > 1MB 告警
   □ 无 TTL 的 key 占比（> 10% 告警）
   □ Redis CPU 单核饱和告警
   □ 消费组 rebalance 次数告警

④ 架构
   □ 关键消费组独立部署
   □ 关键消费组用 CooperativeStickyAssignor + group.instance.id

⑤ 流程
   □ 批量操作 SOP：必须加抖动、必须限速、必须有停止条件
   □ 缓存设计评审：新缓存必须过评审
```

## 23.10 事故之后的三个数字

```text
               事故前      事故后（3个月）
Redis 实例数    1 套       3 套（按重要性分）
Redis 命中率    96%         98.5%
缓存内存        40GB        52GB（业务涨了 60%）
```

**内存只涨了 30%，业务涨了 60%——因为把派生数据挪走了。**

::: tip 一句话记住
**一次发布引发三层故障，根因只有一个：把不该放的东西放进了共享的中间件。**
派生数据和源数据混在一起、消费者和 Web 服务混在一起、批量操作和正常流量混在一起。
**隔离比优化更能救命。**
:::

::: warn 小心踩坑
- **新增缓存不设 TTL** 是最常见的低级错误，但后果严重。
- **救火时的批量操作**（EXPIRE、DEL、改配置）不加抖动/限速，会造成第二次故障。
- **LRU 淘汰不区分业务重要性**，源数据和派生数据必须分实例。
- **消费者和 Web 服务共享线程池**，会让 Web 慢直接变成 rebalance。
- **发布评估表只有“有无变更”** 是不够的，要评估“变更的量”。
- **扩容是最后手段**，因为它掩盖设计问题，且两周后还会满。
:::

::: note 补充说明
这个案例里，三层的因果关系是：**内存问题 → 淘汰热数据 → 数据库压力 → 应用变慢 → 消费者 rebalance**。如果只看某一层的监控，会得出局部结论（扩容、加索引、加消费者），都不解决问题。**中间件故障的排查必须有“跨层思维”**：先画一遍数据流，再看哪一段的指标异常。
:::

::: do 动手试试
在你的环境里做一次“故障注入”演练：

```bash
# 1. 给一个不重要的 Redis 实例灌入 500 万个无 TTL 的 key
redis-cli eval "
  for i=1,tonumber(ARGV[1]) do
    redis.call('SET', 'fault:test:'..i, string.rep('x', 100))
  end
  return 'done'
" 0 5000000

# 2. 观察内存增长
watch -n 2 'redis-cli info memory | grep -E "used_memory_human|maxmemory_human"'

# 3. 触发淘汰（把 maxmemory 降低）
redis-cli config set maxmemory 200mb

# 4. 观察 evicted_keys 和延迟
redis-cli --latency-history -i 1 &
watch -n 1 'redis-cli info stats | grep evicted_keys'

# 5. 批量设置 TTL（相同值），观察集中过期
redis-cli --scan --pattern 'fault:test:*' --count 5000 | \
  xargs -n 500 -P 4 redis-cli expire 60 > /dev/null

# 6. 60 秒后观察 CPU 和 expired_keys 的暴增
```
:::
