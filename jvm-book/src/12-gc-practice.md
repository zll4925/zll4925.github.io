<!-- part: 四、垃圾回收 -->

# 第 12 章　GC 实战：读一份真实的日志，做三个决定

前面四章讲了原理，这一章讲"怎么用"。

真实的工作是：拿到一份 GC 日志，回答三个问题：

1. **现在健康吗？**（如果健康，别动它）
2. **如果不健康，哪里不健康？**（是停顿太长、还是频率太高、还是晋升太快）
3. **改什么？**（参数？代码？还是换个收集器）

这一章用一份真实的（脱敏的）日志走完这三个问题。

## 12.1 案例背景

一个订单服务，Spring Boot + G1 + 4 核 8G 容器（`-Xmx5g`）。

**业务方的投诉：** "每天下午 3 点左右，下单接口会有一两分钟特别慢，超时。"

**监控显示：** P99 从 200ms 跳到 3s，持续 60–120 秒后恢复。

## 12.2 第一步：先看整体健康度

```bash
# 日志文件大小和覆盖时间
ls -lh gc.log
head -1 gc.log
tail -1 gc.log

# 统计各类 GC 的次数
grep -c "Pause Young (Normal)" gc.log
grep -c "Pause Young (Concurrent Start)" gc.log
grep -c "Pause Young (Mixed)" gc.log
grep -c "Pause Full" gc.log
grep -c "to-space exhausted" gc.log
```

**输出：**

```text
Pause Young (Normal):           4821
Pause Young (Concurrent Start):  47
Pause Young (Mixed):            235
Pause Full:                       3        ← 有 Full GC！
to-space exhausted:               2        ← 疏散空间不足！
```

**第一个结论已经出来了：有 3 次 Full GC 和 2 次 to-space exhausted。** 这就是下午 3 点那几分钟 slowdown 的原因。

**接下来确认时间点：**

```bash
grep "Pause Full" gc.log
```

```text
[2024-06-10T15:02:14.123+0800][...] GC(4521) Pause Full (G1 Compaction Pause) 5008M->4211M(5120M) 4821.234ms
[2024-06-10T15:04:37.891+0800][...] GC(4533) Pause Full (G1 Compaction Pause) 5077M->4244M(5120M) 5102.671ms
[2024-06-11T15:01:52.441+0800][...] GC(5211) Pause Full (G1 Compaction Pause) 5041M->4271M(5120M) 4955.102ms
```

**三个关键信息：**

1. **停顿 4.8–5.1 秒** —— 完全能解释"一两分钟特别慢"（多次 Full GC 加上恢复时间）
2. **回收后堆还有 4.2G** —— 堆上限 5G，**回收后只剩 900M 可用**
3. **时间都在 15:01–15:05** —— 和投诉完全吻合

**第二个结论：这不是"偶发的"，是老年代几乎满了之后触发的连锁反应。**

## 12.3 第二步：算四个数

### 12.3.1 计算 GC 时间占比

```bash
# 提取所有停顿时间求和
grep -oE '[0-9]+\.[0-9]+ms$' gc.log | tr -d 'ms' | awk '{s+=$1} END {print s/1000, "seconds"}'
```

```text
18432.5 seconds
```

日志覆盖 24 小时（86400 秒），GC 总耗时 18432 秒 = **21.3%**。

**这是一个非常糟糕的数字。** 21% 的时间在做 GC，吞吐量损失巨大。

### 12.3.2 看停顿分布

```bash
grep -oE ' [0-9]+\.[0-9]+ms$' gc.log | tr -d 'ms ' | sort -n | \
awk '{a[NR]=$1} END {
  print "次数:", NR
  print "p50:",  a[int(NR*0.50)] "ms"
  print "p90:",  a[int(NR*0.90)] "ms"
  print "p99:",  a[int(NR*0.99)] "ms"
  print "p999:", a[int(NR*0.999)] "ms"
  print "max:",  a[NR] "ms"
}'
```

```text
次数: 5106
p50:  12.3ms
p90:  48.7ms
p99:  268.4ms
p999: 1204.5ms
max:  5102.671ms
```

**解读：**

- P50 只有 12ms，**绝大部分 GC 很快**
- P99 268ms，**1% 的 GC 超过 268ms**（这部分直接影响用户体验）
- max 5.1s，**就是那 3 次 Full GC**

**这个分布形状说明：主体是健康的 Young GC，但有异常的尾部。**

### 12.3.3 算分配速率与晋升速率

**取一段典型的时段（下午 2 点，业务正常）：**

```bash
grep "2024-06-11T14:" gc.log | grep "Pause Young (Normal)" | tail -20
```

```text
GC(5101) Pause Young (Normal) ... 3584M->642M(5120M) 14.221ms
GC(5102) Pause Young (Normal) ... 3712M->658M(5120M) 15.104ms
GC(5103) Pause Young (Normal) ... 3654M->671M(5120M) 13.887ms
```

```text
回收前 Eden 约 3.5G，回收后堆 0.65G
所以这次回收了 3.5G - (658M - 642M) ≈ 3.48G

计算间隔（从时间戳）：
GC(5101) 在 14:02:11.234
GC(5102) 在 14:02:19.782   → 间隔 8.5 秒

分配速率 ≈ 3.48G / 8.5s ≈ 410 MB/s
```

**410 MB/s 的分配速率不算特别高，但也不低。**

**晋升速率：**

```text
回收后 642M → 658M → 671M
每次增 16M，间隔 8.5s
晋升速率 ≈ 1.9 MB/s

这个不算快。
```

**所以问题不在这里。** 继续往下查。

### 12.3.4 看老年代的演变

```bash
grep -E "Old regions" gc.log | awk -F'[:>]' '{print $2}' | sed 's/(.*//' | head -50
```

**或者直接看每次 Young GC 后的堆总量：**

```bash
grep "Pause Young" gc.log | grep -oE '[0-9]+M->[0-9]+M' | awk -F'->' '{print $2}' | sed 's/M//' | head -100
```

**绘制趋势（用 awk 每分钟取一个点）：**

```bash
grep "Pause Young" gc.log | \
  awk '{
    split($1, t, "T"); split(t[2], tm, ":");
    key = tm[1] ":" tm[2];
    match($0, /->([0-9]+)M/, m);
    if (m[1]+0 > peak[key]) peak[key] = m[1]+0;
  } END {
    for (k in peak) print k, peak[k];
  }' | sort
```

**输出（简化）：**

```text
13:00 812
13:10 856
13:20 903
13:30 948
13:40 1012
13:50 1088
14:00 1156
14:10 1240
14:20 1338
14:30 1452
14:40 1583
14:50 1734
15:00 5041    ← 突然跳
15:10 4271    ← Full GC 之后
```

**在 14:50 之前，老年代以每分钟约 10–15MB 的速度稳定增长。**

**但 15:00 突然跳到 5041M（堆满）。** 这个跳跃说明：**在 14:50 到 15:00 之间，有大量对象突然晋升。**

## 12.4 第三步：定位异常时刻

**关键问题：15:00 前后发生了什么，导致大量对象晋升？**

**查那个时段的 GC 日志：**

```bash
grep "2024-06-11T14:5" gc.log | grep -E "Pause Young|Concurrent|Remark" | head -40
```

**发现异常模式：**

```text
14:52:03 GC(5190) Pause Young (Normal) 4121M->1140M(5120M) 22.1ms
14:52:11 GC(5191) Pause Young (Normal) 4087M->1165M(5120M) 24.3ms
   ...
14:55:42 GC(5201) Pause Young (Normal) 4502M->1420M(5120M) 41.2ms   ← 停顿开始变长
14:55:49 GC(5202) Pause Young (Normal) 4455M->1587M(5120M) 68.4ms   ← 存活率上升
14:55:56 GC(5203) Pause Young (Normal) 4478->1803M(5120M) 102.1ms
14:56:03 GC(5204) Pause Young (Normal) 4490->2056M(5120M) 168.7ms
14:56:10 GC(5205) Pause Young (Normal) 4512->2411M(5120M) 254.3ms
14:56:17 GC(5206) Pause Young (Normal) 4536->2902M(5120M) 412.8ms
   ...
15:01:52 GC(5211) Pause Full (G1 Compaction Pause) 5041M->4271M 4955ms
```

**这个序列非常有信息量：**

| 观察 | 含义 |
|---|---|
| 回收后堆从 1140M 涨到 2902M | **晋升量激增**（每次回收后留下的更多） |
| 停顿从 22ms 涨到 412ms | 因为要复制的存活对象多了 |
| 回收前一直稳定在 4400–4536M | Eden 大小稳定，但存活率在涨 |

**这就是"存活率飙升"的典型曲线。** 从日志能算出存活率：

```text
14:52:11  存活率 = 1165 / 4087 = 28.5%
14:56:10  存活率 = 2411 / 4512 = 53.4%
14:56:17  存活率 = 2902 / 4536 = 64.0%
```

**存活率从 28% 涨到 64%，说明有大量对象"活了下来"。**

## 12.5 第四步：找出是谁在活

**现在必须从 JVM 内部转到应用层。** 需要知道"那些活下来的对象是什么"。

**如果是事后分析：**

```bash
# 如果当时开了 heap dump on OOM（这里没有 OOM，所以没有）
# 但可以在问题时段主动抓
jcmd <pid> GC.heap_dump /tmp/heap_1500.hprof
```

**更好的办法：JFR 的 OldObjectSample。**

JFR 一直在采样"老年代里存活的对象"，记录它们的分配栈。这比堆转储轻得多。

```bash
# 如果当时开了 JFR
jcmd <pid> JFR.dump filename=/tmp/rec.jfr
```

```bash
# 用 JMC 打开，看 "Old Object Sample" 页签
# 或者用命令行工具
jfr print --events OldObjectSample /tmp/rec.jfr | head -100
```

**输出会直接告诉你：**

```text
jdk.OldObjectSample {
  startTime = 15:05:12.341
  object = com.example.order.OrderSnapshot @ 0x7f8a2c4d
  allocationTime = 14:56:02.118
  lastKnownHeapUsage = 3.2 GB
  objectAge = 310 s
  eventThread = "http-nio-8080-exec-42"
  stackTrace = [
    com.example.order.OrderService.snapshot(OrderService.java:284)
    com.example.order.OrderService.batchProcess(OrderService.java:241)
    com.example.order.OrderBatchJob.run(OrderBatchJob.java:88)
    ...
  ]
}
```

**答案出来了：`OrderBatchJob`。**

**它的调度是"每天 15:00"** —— 正好是问题时段。

**看这个 Job 的代码：**

```java
@Component
public class OrderBatchJob {
    @Scheduled(cron = "0 0 15 * * ?")     // 每天 15:00
    public void run() {
        List<Order> all = orderRepo.findAll();     // 300 万条，全捞出来
        for (Order o : all) {
            OrderSnapshot s = snapshot(o);         // 每条生成一个快照对象
            snapshotCache.put(o.getId(), s);       // 塞进一个缓存
        }
    }

    private OrderSnapshot snapshot(Order o) {
        return new OrderSnapshot(o, o.getItems(), o.getCustomer());
    }
}
```

**三个致命问题：**

1. **`findAll()` 把 300 万条订单全加载到内存** —— 这本身就是几个 G
2. **每条生成一个 `OrderSnapshot`，塞进 `snapshotCache`** —— 这个 cache 是什么？
3. **`snapshotCache` 没有过期策略** —— 如果是 `ConcurrentHashMap`，就是无界增长

**查 `snapshotCache` 的定义：**

```java
private final Map<Long, OrderSnapshot> snapshotCache = new ConcurrentHashMap<>();
```

**确认了：无界 Map，每天往里塞 300 万个快照对象。**

**这就是根因：**

```text
每天 15:00 的 Job
  → 加载 300 万订单（临时对象，这些在 Young GC 能被回收）
  → 生成 300 万快照，放进无界 Map（这些永久存活）
  → 老年代每天涨几百 MB
  → 大约 2–3 周后堆满
  → 触发 Full GC（回收不掉，因为都在 cache 里）
  → 服务不可用
```

**"每天下午 3 点特别慢"的真相**：不是 Job 本身慢，是**Job 让老年代越过临界点**，触发了 Full GC。

（至于为什么是"每天 3 点"而不是"每三周一次"——因为那 300 万个临时对象本身也占了大量 Eden，Job 运行的那几分钟内 Young GC 极其频繁，加上晋升，直接把堆推满。）

## 12.6 第五步：三个决定

### 决定一：改代码（必须）

```java
// 修法一：不要缓存全量快照
// 只缓存"最近 N 天"的，或者用 Caffeine 带容量限制
private final Cache<Long, OrderSnapshot> snapshotCache = Caffeine.newBuilder()
    .maximumSize(100_000)                  // 最多 10 万个
    .expireAfterWrite(Duration.ofHours(24))
    .build();
```

```java
// 修法二：不要 findAll()，分批处理
@Scheduled(cron = "0 0 15 * * ?")
public void run() {
    long lastId = 0;
    while (true) {
        List<Order> batch = orderRepo.findBatch(lastId, 1000);   // 每批 1000
        if (batch.isEmpty()) break;
        for (Order o : batch) {
            snapshotCache.put(o.getId(), snapshot(o));
        }
        lastId = batch.get(batch.size() - 1).getId();
        // 批之间让 GC 有机会工作
    }
}
```

```java
// 修法三（最彻底）：这个 Job 根本不需要在应用里跑
// 把快照生成改成一个独立的离线任务，结果写数据库
// 应用只从数据库读
```

### 决定二：调参数（次要，但有用）

**那个 Job 是根因，但参数也能缓解"Job 期间"的压力：**

```bash
# 1. 显式指定年轻代大小（避免 Job 期间 G1 把 Eden 缩到很小）
-XX:G1NewSizePercent=20          # 年轻代至少占堆 20%
-XX:G1MaxNewSizePercent=60

# 2. 提高疏散缓冲（避免 to-space exhausted）
-XX:G1ReservePercent=20

# 3. 提前启动并发标记（别等堆到 45% 才开始）
-XX:InitiatingHeapOccupancyPercent=30

# 4. 显式 GC 线程数（4 核）
-XX:ParallelGCThreads=4 -XX:ConcGCThreads=1
```

**注意 `ParallelGCThreads=4`** —— 在 4 核容器里，JVM 可能因为没感知 cgroup 而算出 8 个线程（按宿主机 32 核算），导致 GC 线程把 CPU 抢光。

### 决定三：加监控（必须）

**这次问题的发现靠的是"业务投诉"，不是监控。** 这是不能接受的。

**必须加的三个监控：**

```yaml
# Prometheus 规则
- alert: GCLongPause
  expr: |
    jvm_gc_pause_seconds_max{action="endOfMajorGC"} > 2
    or jvm_gc_pause_seconds_max{action="endOfMinorGC"} > 1
  for: 1m
  annotations:
    summary: "GC 停顿超过阈值"

- alert: GCHeapPressure
  expr: |
    jvm_memory_used_bytes{area="heap"}
    / jvm_memory_max_bytes{area="heap"} > 0.85
  for: 10m
  annotations:
    summary: "堆使用率持续超过 85%"

- alert: GCFullGC
  expr: increase(jvm_gc_collection_seconds_count{gc="G1 Young Generation"}[1h]) == 0
    and increase(jvm_gc_collection_seconds_count{gc="G1 Old Generation"}[1h]) > 0
  for: 5m
  annotations:
    summary: "出现 Full GC"
```

**注意第三条**：`jvm_gc_collection_seconds_count{gc="G1 Old Generation"}` 增加，就是发生了 Full GC 或混合回收。这个指标出现"跳变"就应该立刻看。

**最关键的一条监控是"回收后堆的使用率"**，而不是"回收前"：

```promql
# 每次 GC 后堆的剩余比例（这才是真实余量）
jvm_gc_pause_seconds_count  # 配合 jvm_memory_used_after_gc
```

Micrometer 提供了 `jvm.gc.memory.promoted`（晋升量），这个指标最能提前预警。

## 12.7 修完之后的效果

**三周后的对比：**

| 指标 | 修复前 | 修复后 |
|---|---|---|
| Full GC 次数（24h） | 3 | 0 |
| GC 时间占比 | 21.3% | 3.8% |
| P99 停顿 | 268ms | 41ms |
| max 停顿 | 5102ms | 187ms |
| 老年代日均增长 | 400–600MB | 20–40MB |
| 下午 3 点 P99 | 3000ms | 210ms |

**修复的本质：** 把"每天泄漏 400MB"变成"每天增长 40MB"。参数调整只贡献了其中一小部分。

::: warn 这个案例最值得记的三点
**第一，"GC 问题"往往是"应用问题"。** 这 3 次 Full GC 的根因是一行 `ConcurrentHashMap`，不是 G1 参数。

**第二，尾巴比平均重要。** P50 是 12ms，看起来完美。P99 是 268ms，已经影响 1% 的请求。max 是 5.1s，直接导致事故。**只看平均会漏掉所有真问题。**

**第三，"回收后还剩多少"比"回收前用了多少"重要。** 回收前 4.5G/5G 看起来紧张，但如果回收后只有 1G，说明大部分是垃圾，没问题。回收后还有 4.2G，那就是真满了。
:::

## 12.8 GC 调优的决策表

把这一章的思路压缩成一张表：

| 症状 | 先查 | 大概率根因 | 先改什么 |
|---|---|---|---|
| Full GC 频繁 | 回收后堆用量 | 内存泄漏 / 缓存无界 | **代码** |
| Young GC 频繁（每秒多次） | 分配速率 | 高频创建临时对象 | **代码**（复用、减装箱） |
| Young GC 停顿长 | 存活率 | Survivor 太小 / 对象太长命 | 参数（`G1NewSizePercent`） |
| 存活率高（>50%） | 对象年龄分布 | 缓存 / 大对象 / 分代假设失效 | 参数 + 代码 |
| `to-space exhausted` | 疏散缓冲 | 晋升太快 | `G1ReservePercent` |
| P99 停顿高但 P50 正常 | 停顿分布的形状 | 有周期性异常（批任务） | 找到那个任务 |
| 老年代缓慢增长 | 增长速率 | 慢性泄漏 | 堆转储 + MAT |
| GC 时间占比 > 10% | 分配速率 + 晋升速率 | 综合 | 先降分配速率 |

## 12.9 本章小结

| 步骤 | 做什么 |
|---|---|
| 1. 看整体 | 各类 GC 次数；有没有 Full GC / to-space exhausted |
| 2. 算四数 | GC 时间占比、停顿分布、分配速率、晋升速率 |
| 3. 看趋势 | 老年代随时间的增长曲线，找突变点 |
| 4. 定位 | 突变时间点对着日志找存活率飙升；JFR 的 OldObjectSample 找分配栈 |
| 5. 决定 | 改代码（优先）/ 调参数（次要）/ 加监控（必须） |

**记住三个判据：**

- **回收后堆用量** 才是真实余量
- **P99 和 max** 才是用户感知到的
- **GC 时间占比 > 5%** 就该动手

下一部分进入容器与平台——**为什么同样的 `-Xmx` 在容器里会 OOM，以及 ARM 上那些"没报错但变慢"的差异**。
