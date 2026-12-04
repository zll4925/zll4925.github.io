<!-- part: 四、应用与中间件层 -->
# 第 9 章　性能：为什么同样的配置，新平台慢 3 倍

> "我们在 x86 上 TPS 是 3000，迁到鲲鹏只剩 1100，配置一模一样。"这句话描述了信创项目里最常见的争议现场。这一章给一套从现象到根因的定位方法，以及八个真实案例——每个案例都对应一类根因。

## 9.1 先把"慢"拆开

### 9.1.1 四个维度

```text
"慢"不是一个指标，是四个

  ① 吞吐下降（TPS/QPS 变低）
     同一时间内处理的请求少了

  ② 延迟上升（P99 变高）
     单个请求变慢，但吞吐可能没变（如果并发不高）

  ③ 长尾变长（P999 变得很长）
     大部分请求正常，少数请求极慢
     → 这通常是 GC、锁竞争、IO 抖动

  ④ 资源利用率异常
     CPU 不高但吞吐低 = 瓶颈不在 CPU（锁、IO、等待）
     CPU 很高但吞吐低 = 在自旋、上下文切换
     内存正常但 GC 频繁 = 对象创建率过高
```

```text
定位的第一步：先确定是哪个维度的"慢"

  用压测同时采集这四个维度，做成一张表

  平台      并发  TPS   P50    P95    P99    P999   CPU%  GC/s  锁等待
  ──────────────────────────────────────────────────────────────────
  x86       200   3000   20ms   45ms   90ms   180ms  65    0.2   -
  鲲鹏      200   1100   55ms   180ms  520ms  1800ms 72    3.1   有

  → 吞吐降到 37%，延迟涨了 5-6 倍，长尾涨了 10 倍
  → CPU 反而更高（72 vs 65），GC 频率高了 15 倍
  → 结论：不是"CPU 算得慢"，是"有大量时间花在 GC 和等待上"
```

::: tip 一句话记住
**判断"是不是平台性能问题"，看一个指标就够了：CPU 利用率。**
- 新平台 CPU 利用率**低**但吞吐低 → 瓶颈不在 CPU（锁、IO、等待、GC）
- 新平台 CPU 利用率**高**，且达到 100% → 确实是算力不足
:::

### 9.1.2 三个层次的基准

```text
层次一：硬件基准（回答"这颗 CPU 有多快"）
  sysbench cpu --threads=1 run
  → 单核性能对比

层次二：组件基准（回答"这个中间件在这个平台上能跑多快"）
  sysbench oltp_read_write
  → 数据库的裸性能

层次三：业务基准（回答"我们的系统能不能扛"）
  真实请求回放
  → 唯一能作为验收依据的

⚠️ 三个层次之间的差距，就是"调优空间"

  例：硬件基准显示鲲鹏是 x86 的 65%
      组件基准显示达梦的 TPS 是 Oracle 的 55%
      业务基准显示业务 TPS 是原来的 37%
      → 65% → 55% 的差距是"数据库配置"
      → 55% → 37% 的差距是"应用配置"
      → 各有各的调优手段
```

## 9.2 八个真实案例

### 9.2.1 案例一：GC 线程数

```text
现象：TPS 下降 60%，CPU 利用率反而上升

根因
  -XX:+UseParallelGC 在 32 核机器上只用了 8 个 GC 线程
  （因为老参数是从 8 核机器抄来的）
  → GC 线程不够，暂停时间长
  → 而且 ParallelGC 的 STW 时间与堆大小成正比

修复
  换 G1 + ParallelGCThreads=16 + ConcGCThreads=8
  → TPS 恢复 88%

判据
  GC 日志里的 "Total time for which application threads were stopped"
```

### 9.2.2 案例二：NUMA 未绑定

```text
现象：CPU 使用率分布极不均匀（某些核 100%，某些核 10%）

根因
  容器未做 NUMA 绑定，内存分配倾斜到 node0
  大量线程跨 node 访存

修复
  numactl --interleave=all（或按 node 绑定）
  + -XX:+AlwaysPreTouch
  → 延迟降 40%

判据
  numastat -p <pid> 显示各 node 的内存分布严重不均
  perf stat -e node-load-misses,node-loads 可看到跨 node 访问比例
```

```bash
# ── 查看进程的 NUMA 内存分布 ──
numastat -p $(pgrep -f 'java.*app.jar')

# 输出示例（倾斜）
# Per-node process memory usage (in MBs) for PID 12345 (java)
#                            Node 0          Node 1          Node 2          Node 3
#                   --------------- --------------- --------------- ---------------
# Huge                         0.00            0.00            0.00            0.00
# Heap                     12480.00         3200.00            0.00            0.00
# Stack                       16.00            2.00            0.00            0.00
# Private                  12496.00         3202.00            0.00            0.00
# ----------------  --------------- --------------- --------------- ---------------
# Total                    12496.00         3202.00            0.00            0.00

# 正常应该大致均衡（interleave）或有明确策略（bind）
```

### 9.2.3 案例三：大页未开

```text
现象：内存充足，但数据库的 buffer pool 命中率明显低于 x86

根因
  未开大页，数据库的共享内存用 4KB 页
  → TLB 装不下，每次访存要查多级页表
  → 在 ARM 上（TLB 相对较小）影响更明显

修复
  配置 vm.nr_hugepages + 数据库开启大页
  → 查询响应时间降 25-35%

判据
  cat /proc/meminfo | grep Huge
  HugePages_Total: 0    ← 说明没开
```

### 9.2.4 案例四：上下文中竞争

```text
现象：CPU 使用率 100%，但 TPS 很低，vmstat 显示 cs（上下文切换）极高

根因
  线程数远大于核数（比如 500 个线程跑在 32 核上）
  → 大量时间花在切换而不是计算

修复
  把线程池大小设为"核数 × (1 + 等待时间/计算时间)"
  CPU 密集型：核数 + 1
  IO 密集型：核数 × 2 ~ 核数 × 4

判据
  vmstat 1 的输出里 cs 列（每秒上下文切换次数）
  正常值：每核每秒几千次
  异常值：每核每秒 10 万次以上
```

```bash
# ── 查看上下文切换 ──
vmstat 1 5
# procs -----------memory---------- ---swap-- -----io---- -system-- ------cpu-----
#  r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa st
# 45  0      0 8123456  12345 987654    0    0    12    45 23456 189234 45 50  5  0  0
#                                                                     ↑↑↑↑↑↑↑↑
#                                                            189234 cs/s = 极高

# 找出哪个进程在疯狂切换
pidstat -w -p ALL 1 3
#   UID  PID   cswch/s nvcswch/s  Command
#   1000 12345  150000     30000  java     ← 就是这个
```

::: warn "线程数设大一点总没错"是最常见的错误
```text
常见的心态：
  "io 可能有等待，线程多几个能掩盖"
  "调到 500 线程，压测看起来没问题"

在 x86 上（4 核 8 线程，主频 3.5G）：
  500 线程跑 8 个执行单元，切换开销还能接受

在鲲鹏上（32 核，主频 2.6G）：
  执行单元多了，但单核更慢
  如果线程还是 500，切换更频繁，
  加上弱内存序的屏障开销，
  切换成本比 x86 上更高
```

判断方法：`pidstat -w` 看 `nvcswch/s`（自愿切换，说明在等锁/IO）和 `cswch/s`（总切换）。
:::

### 9.2.5 案例五：锁竞争加剧

```text
现象：吞吐随并发增加不升反降（并发 100 时 TPS 2000，并发 400 时 TPS 1200）

根因
  ARM 的原子操作（CAS）在高竞争下性能不如 x86
  某个热点锁（比如日志框架的同步、计数器）成为瓶颈

修复
  ① 减少锁的粒度（分段计数、无锁结构）
  ② 关掉不必要的同步日志
  ③ 用 LongAdder 替代 AtomicLong

判据
  jstack 抓 5 次，看有多少线程 BLOCKED 在同一个锁上
```

```bash
# ── 抓线程栈，统计 BLOCKED 状态 ──
for i in 1 2 3 4 5; do
    jstack <pid> > /tmp/stack-$i.txt
    sleep 2
done

grep -A3 'java.lang.Thread.State: BLOCKED' /tmp/stack-*.txt | \
    grep 'waiting to lock' | sort | uniq -c | sort -rn | head -10
```

```java
// 用 LongAdder 替代 AtomicLong（高竞争场景）
// ❌ AtomicLong：所有线程 CAS 同一个变量
private final AtomicLong counter = new AtomicLong();
counter.incrementAndGet();

// ✅ LongAdder：分段累加，最后合并
private final LongAdder counter = new LongAdder();
counter.increment();
long total = counter.sum();
```

### 9.2.6 案例六：数据库执行计划退化

```text
现象：某条查询在 Oracle 上 200ms，在达梦上 12 秒

根因
  执行计划完全不同
  Oracle: INDEX RANGE SCAN + NESTED LOOP
  达梦:   TABLE SCAN + HASH JOIN

  原因：统计信息不准 + 缺少等价索引

修复
  ① 更新统计信息
  ② 补建等价索引
  ③ 必要时用 hint 固定执行计划

判据
  两个库的 EXPLAIN 输出对比
  以及"估算行数 vs 实际行数"的偏差
```

```sql
-- ══════ 找出执行计划退化的 SQL ══════
-- 达梦：查慢 SQL（需要开启 SQL 日志或使用 V$LONG_EXEC_SQLS）
SELECT * FROM V$LONG_EXEC_SQLS ORDER BY EXEC_TIME DESC;

-- 达梦：更新统计信息
SP_TAB_STAT_INIT('APP','ORDERS');          -- 表级
SP_COL_STAT_INIT('APP','ORDERS');          -- 列级
-- 或者
DBMS_STATS.GATHER_TABLE_STATS('APP','ORDERS',NULL,100);

-- OceanBase：查慢 SQL
SELECT * FROM oceanbase.DBA_OB_SQL_PLAN_CACHE
WHERE  ELAPSED_TIME > 1000000 ORDER BY ELAPSED_TIME DESC LIMIT 20;
```

### 9.2.7 案例七：磁盘 IO 模式变化

```text
现象：批处理从 4 小时变成 11 小时

根因
  新平台的存储是分布式存储（Ceph / 国产 SDS），
  随机小 IO 的延迟远高于本地 SSD
  而这个批处理是"大量随机小写"

修复
  ① 批处理改成顺序写（合并小事务、批量 commit）
  ② 调整数据库的 IO 参数（加大 batch、预读）
  ③ 或者给批处理单独配本地 NVMe

判据
  iostat 显示 await 高、IOPS 低（说明是延迟瓶颈）
  或者 IOPS 高但带宽低（说明是小 IO 密集）
```

```bash
# ── 判断 IO 是"延迟瓶颈"还是"带宽瓶颈" ──
iostat -x 1 5
# Device   r/s     w/s     rkB/s    wkB/s  await  %util
# sdb      1200    3400    15000    40000  18.50  89.20
#                                        ↑ 
# await 高（18.5ms）且 util 接近 100% = 延迟瓶颈

# 再看 IO 大小
iostat -x 1 | awk 'NR>3 {print $1, "avgrq-sz="$8}'
# avgrq-sz 很小（比如 8 扇区 = 4KB）= 小 IO 密集
# → 这就是"随机小 IO 打到分布式存储"的典型特征
```

### 9.2.8 案例八：网络延迟

```text
现象：单机压测正常，集群压测时跨节点调用变慢

根因
  ARM 上 TCP 的小包处理能力弱于 x86
  加上集群间调用频繁（每次 RPC 都建连）

修复
  ① 开启连接复用（keep-alive / 连接池）
  ② 加大 TCP 缓冲区
  ③ 减少 RPC 次数（批量化）

判据
  ss -ti 看重传、拥塞窗口
  或者 ping 的 RTT 对比
```

```bash
# ── 查 TCP 连接的健康状况 ──
ss -tin state established

# 输出里的关键字段
#   cubic wscale:7,7 rto:204 rtt:0.15/0.05 ato:40 mss:1448
#        ↑ 拥塞算法  ↑ 重传超时    ↑ RTT(平滑/方差)
#   cwnd:10 bytes_acked:1234 bytes_received:5678
#   retrans:0/12
#           ↑ 重传次数/总发送段数

# 重传率高（> 0.1%）说明网络有问题
```

## 9.3 一套定位流程

```text
STEP 1  确认现象属于哪个维度（吞吐/延迟/长尾/资源）
STEP 2  看 CPU 利用率：高 or 低
        高 → 算力不足 or 自旋
        低 → 等待（锁/IO/GC/网络）
STEP 3  看 GC 日志（Java 应用必看）
        GC 频率、STW 时间、晋升失败
STEP 4  看线程栈（jstack）
        BLOCKED / WAITING 的分布
STEP 5  看系统层（vmstat / iostat / ss）
        上下文切换、IO 延迟、网络重传
STEP 6  看数据库（执行计划 + 慢 SQL）
STEP 7  最后才对比"硬件基准"
```

```bash
#!/bin/bash
# perf-snapshot.sh —— 一次抓取所有关键指标（出问题时跑一次）
# 用法：./perf-snapshot.sh <java-pid> <output-dir>

PID=${1:?需要 java 进程 PID}
OUT=${2:-/tmp/perf-$(date +%H%M%S)}
mkdir -p "$OUT"

echo "[1/9] 系统概况"
{ uname -a; cat /etc/os-release | head -3; nproc; free -h; } > "$OUT/01-system.txt"

echo "[2/9] CPU 与内存"
vmstat 1 10 > "$OUT/02-vmstat.txt"
mpstat -P ALL 1 5 > "$OUT/02-mpstat.txt" 2>/dev/null || true
sar -u 1 5 > "$OUT/02-sar-cpu.txt" 2>/dev/null || true

echo "[3/9] 上下文切换"
pidstat -w -p "$PID" 1 10 > "$OUT/03-cswch.txt" 2>/dev/null || true

echo "[4/9] IO"
iostat -x 1 5 > "$OUT/04-iostat.txt" 2>/dev/null || true
pidstat -d -p "$PID" 1 5 > "$OUT/04-pidstat-io.txt" 2>/dev/null || true

echo "[5/9] 网络"
ss -s > "$OUT/05-ss-summary.txt"
ss -tin state established > "$OUT/05-ss-detail.txt" 2>/dev/null || true

echo "[6/9] NUMA"
numastat -p "$PID" > "$OUT/06-numa.txt" 2>/dev/null || true

echo "[7/9] JVM"
jstat -gcutil "$PID" 1000 10 > "$OUT/07-jstat-gc.txt" 2>/dev/null || true
jcmd "$PID" Compiler.codecache > "$OUT/07-codecache.txt" 2>/dev/null || true
jcmd "$PID" VM.flags > "$OUT/07-flags.txt" 2>/dev/null || true
jcmd "$PID" VM.system_properties > "$OUT/07-sysprops.txt" 2>/dev/null || true

echo "[8/9] 线程栈（3 次快照）"
for i in 1 2 3; do
    jstack "$PID" > "$OUT/08-jstack-$i.txt" 2>/dev/null
    sleep 3
done

echo "[9/9] 热点方法（如果开了 JFR）"
jcmd "$PID" JFR.start name=perf duration=60s filename="$OUT/09-recording.jfr" 2>/dev/null || true
sleep 62

echo "完成：$OUT"
echo "分析建议："
echo "  1. 先看 02-vmstat 的 cs 和 07-jstat-gc 的 FGC 次数"
echo "  2. 再看 08-jstack-1 里 BLOCKED 的线程数"
echo "  3. 09-recording.jfr 用 JDK Mission Control 打开看热点"
```

## 9.4 调优的优先级

```text
按"投入产出比"排序，先做前面的

  ① 配置类（几小时，收益大）
     JVM 参数、连接池、线程池、数据库参数、内核参数
     → 通常能恢复 20-40% 的性能差距

  ② 索引与 SQL（几天，收益大）
     补索引、改写 SQL、更新统计信息
     → 对大查询效果显著

  ③ 架构类（几周，收益中等）
     缓存、异步化、批量化、读写分离
     → 工作量大但收益持久

  ④ 代码类（几个月，收益不定）
     算法优化、减少对象创建、无锁化
     → 只在前面都做完之后才考虑

  ⚠️ 顺序错了会浪费大量时间
     见过有团队在"还没调 JVM 参数"的时候就去做代码优化
```

::: warn "加规格"也是合法手段，不要不好意思
```text
如果调完参数还差 30%，而业务要求在某个日期上线，
加规格（比如从 32 核加到 64 核）是完全合理的选择。

关键是：
  ① 先调优，再加规格（否则加了也不知道够不够）
  ② 记录"加了多少规格、换回多少性能"（给后续项目做参考）
  ③ 把"加规格"的成本和"改代码"的成本做过对比
```

很多项目最后的真实结论是"调优恢复 20%，加一档规格补齐剩下 10%"，这比改三个月代码划算得多。
:::

## 9.5 本章小结

五条要带走：

1. **"慢"分四个维度：吞吐、延迟、长尾、资源。** 先确定是哪个，再往下查。
2. **看 CPU 利用率做第一刀**：低但慢 = 等待；高且慢 = 算力或自旋。
3. **八个典型根因**：GC 线程、NUMA、大页、线程数、锁竞争、执行计划、IO 模式、网络。
4. **调优顺序：配置 > SQL/索引 > 架构 > 代码。** 顺序错了浪费时间。
5. **加规格是合法手段**，但要先调优再加，并记录投入产出。

第四部分（应用与中间件层）到此结束。下一部分进入方法论：怎么评估一个系统能不能迁、怎么分批推进、怎么建一个"兼容性适配中心"把踩过的坑变成资产。
