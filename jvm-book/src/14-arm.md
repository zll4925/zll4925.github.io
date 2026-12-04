<!-- part: 五、容器与平台 -->

# 第 14 章　ARM 与信创平台：那些不报错但变慢的地方

前面的章节对那些在 x86 上、主流 x86 服务器、OpenJDK 上的 JVM 通用。**这一章专门讲 ARM64（鲲鹏、飞腾、倚天）和国产化平台上，JVM 行为的那些差异。**

这些差异有一个共同特点：**不报错，只是慢，或者只是偶尔出错。** 所以它们比"编译不过"难查得多。

先给三个真实的观察：

1. 同一个 Spring Boot 应用，同样的 `-Xmx4g`，从 x86 迁到鲲鹏，**吞吐量下降 25–35%**，GC 次数增加 40%。
2. 同样一套 `-Xmx8g` 配置，迁过去后**代码缓存满了**，JIT 停摆，性能断崖式下跌，日志里只有一行 WARNING。
3. 一个多线程的计数器，在 x86 上跑一亿次都是对的，在 ARM 上**偶尔少几个**。

这三个都不是"ARM 更差"，而是"默认参数是为 x86 调的"。

## 14.1 为什么 ARM 会慢：三个层次的差异

**层次一：单核性能。**

ARM 服务器 CPU（鲲鹏 920、飞腾 S2500）的设计目标是"高核数、低功耗"，单核主频通常低于 x86（2.6–3.0GHz vs 3.5–4.0GHz），单核 IPC 也略低。

**结果：纯计算型代码慢 20–35%。** 这是物理限制，调参数解决不了。

**层次二：指令集特性。**

| 特性 | x86 | ARM64 | 影响 |
|---|---|---|---|
| SIMD 宽度 | AVX-512（512bit） | NEON（128bit） | 向量计算 |
| 原子操作 | 原生 `LOCK XADD` | ARMv8.1 才有 LSE | 无锁数据结构 |
| 内存模型 | TSO（强一致） | 弱内存序 | 需要屏障 |
| 字符串指令 | `rep movsb` 硬件优化 | 无等价指令 | 内存拷贝 |
| 分支预测 | 极强 | 较弱 | 分支密集代码 |

**层次三：JIT 生成的代码。**

这一层最容易被忽略：**同样的 Java 代码，C2 在 ARM 上生成的机器码比 x86 大 20–40%，而且质量略低。**

原因：
- ARM 是定长指令（4 字节），x86 是变长（平均 3–4 字节但可压缩）
- ARM 需要更多指令完成同样工作（地址计算、常数加载）
- C2 对 x86 的优化（尤其是 SIMD 相关的自动向量化）比 ARM 成熟

**这三个层次叠加，就得到了"慢 25–35%"这个数字。**

## 14.2 GC 线程数：第一个必须显式指定的参数

**问题所在：JVM 计算 GC 线程数的公式在 ARM 上会得出偏小的值。**

```java
// HotSpot 的默认计算（简化）
// ParallelGCThreads:
//   ncpus <= 8        → ncpus
//   ncpus >  8        → 8 + (ncpus - 8) * 5 / 8
//
// 但在某些 ARM 平台上，JVM 读到的 ncpus 可能偏小
```

**为什么偏小？** 有几个原因：

1. **容器 CPU 限额**导致 `active_processor_count` 变小（第 13 章）
2. **NUMA 拓扑**：鲲鹏 920 是 4 die 封装，JVM 可能按 die 算核数
3. **某些国产 JVM 发行版的默认值被改过**

**验证：**

```bash
# 看 JVM 认为有几个 CPU
java -XX:+PrintFlagsFinal -version | grep -E "UseContainerSupport|MaxHeapSize"
jcmd <pid> VM.info | grep -i "cpu"

# 对比操作系统的真实核数
nproc
lscpu | grep "^CPU(s)"
```

**如果 JVM 算出的线程数明显小于核数，必须显式指定：**

```bash
# 8 核
-XX:ParallelGCThreads=8
-XX:ConcGCThreads=2

# 16 核
-XX:ParallelGCThreads=13
-XX:ConcGCThreads=3

# 32 核
-XX:ParallelGCThreads=23
-XX:ConcGCThreads=6

# 64 核
-XX:ParallelGCThreads=43
-XX:ConcGCThreads=11
```

**公式（可以自己算）：**

```text
ParallelGCThreads = 8 + (核数 - 8) × 5 / 8     （核数 > 8 时）
ConcGCThreads     = ParallelGCThreads / 4
```

**为什么这个参数这么重要？** 因为 GC 线程数不够，Young GC 的"复制存活对象"阶段就是单线程式的慢——**停顿时间直接翻倍**。

## 14.3 代码缓存：ARM 上最容易踩的坑

这是"不报错但变慢"的头号原因。

**数字对比：**

| 代码 | x86 机器码大小 | ARM 机器码大小 | 比值 |
|---|---|---|---|
| 简单 getter/setter | 20 B | 28 B | 1.4× |
| 循环 + 数组操作 | 120 B | 168 B | 1.4× |
| 字符串处理 | 300 B | 420 B | 1.4× |
| 复杂业务方法（编译后） | 2 KB | 2.8 KB | 1.4× |

**平均 1.3–1.4 倍。** 这意味着：

```text
x86 上 240MB 代码缓存能装下的方法数
= ARM 上只能装 170MB 的等价方法数

如果应用用满了 240MB：
→ ARM 上需要 340MB 才够
→ 默认 240MB 会满
```

**满的后果（第 5 章讲过）：**

```text
CodeCache is full. Compiler has been disabled.
```

一行 WARNING，然后所有新方法解释执行。**性能掉 5–10 倍。**

**所以 ARM 上的标准配置：**

```bash
-XX:ReservedCodeCacheSize=512m
-XX:InitialCodeCacheSize=128m
```

**大应用（>10 万个方法）：**

```bash
-XX:ReservedCodeCacheSize=768m
-XX:InitialCodeCacheSize=256m
```

**验证是否够用：**

```bash
jcmd <pid> Compiler.codecache
# CodeCache: size=524288Kb used=412344Kb max_used=438912Kb free=111944Kb
#                          ^^^^^^^^^^^^^ 79% 使用率
```

**监控告警阈值：85%。**

::: warn ARM 上"代码缓存满了"为什么特别难查
因为它的症状是"**变慢**"，不是"报错"。

运维看到的：CPU 从 45% 升到 80%，但吞吐量下降 60%。

第一反应：是不是流量涨了？查监控——没有。
第二反应：是不是 GC 有问题？查 GC 日志——正常。
第三反应：是不是数据库慢？查慢查询——没有。
第四反应：是不是下游超时？查链路——正常。

**最后才发现日志里有一行 WARNING。**

而这一行从第 3 天就开始出现了，因为日志采集只收 ERROR 级别，它躺在容器内部的日志文件里，从来没人看过。

**这就是"不报错"的问题的典型排查路径：花了三天，最后一分钟找到原因。**
:::

## 14.4 大页：ARM 上收益更大也更必要

**为什么大页对 JVM 重要：**

JVM 的堆可能是几十 G，用 4KB 页意味着几百万个页表项。每次内存访问都要走 TLB（Translation Lookaside Buffer），TLB 满了就 miss，要查页表（几次内存访问），性能下降。

**用 2MB 大页，页表项减少 512 倍，TLB 命中率大幅提升。**

**ARM 上大页的收益比 x86 更大，因为：**

1. **ARM 的 TLB 通常比 x86 小**（x86 有 1536 个 L2 TLB 项，ARM 常见 1024）
2. **ARM 的页表遍历更深**（4 级 vs x86 的 4 级，但每级访问代价更高）
3. **部分 ARM 平台支持 64KB 基础页**，与 JVM 的假设冲突

### 14.4.1 两种大页

| | 透明大页（THP） | 显式大页（HugePages） |
|---|---|---|
| 配置 | `/sys/kernel/mm/transparent_hugepage/enabled` | `vm.nr_hugepages` |
| 分配时机 | 运行时按需 | 启动时预留 |
| 保证 | 可能失败（碎片） | 保证成功 |
| 能否 swap | 可以 | 不可 |
| JVM 参数 | `-XX:+UseTransparentHugePages` | `-XX:+UseLargePages` |

**ZGC 推荐显式大页，G1 两者都行。** 但**显式大页更可靠**，因为分配时不会因为碎片失败。

### 14.4.2 在麒麟/openEuler 上配置

```bash
# 1. 查当前状态
grep -i huge /proc/meminfo
cat /sys/kernel/mm/transparent_hugepage/enabled
# [always] madvise never   ← always = 全局启用
# [never]                  ← 麒麟某些版本默认是 never！

# 2. 显式大页：预留 16G（8192 × 2MB）
sysctl -w vm.nr_hugepages=8192
echo "vm.nr_hugepages=8192" >> /etc/sysctl.conf

# 验证是否成功
grep HugePages_Total /proc/meminfo
# HugePages_Total:    8192
# 如果 HugePages_Total 小于 8192，说明预留失败（内存碎片/不足）
```

**麒麟的坑：THP 默认可能是 `never`。**

```bash
# 检查
cat /sys/kernel/mm/transparent_hugepage/enabled
# always madvise [never]     ← 注意中括号

# 如果 JVM 开了 UseTransparentHugePages 但系统是 never
# → 参数被静默忽略，没有任何提示！
```

**这就是"为什么我开了大页但没效果"的原因。**

**验证 JVM 是否真的用上了大页：**

```bash
# 方法一：NMT
jcmd <pid> VM.native_memory summary
# 找 "Java Heap" 那一行的 mmap 部分，看是否有 huge

# 方法二：看进程的 smaps
grep -i huge /proc/<pid>/smaps | head
# 或者
awk '/^Size:/ {s=$2} /^KernelPageSize:/ {if ($2 > 4) print s" KB with page size "$2" KB"}' /proc/<pid>/smaps | head

# 方法三：最直接
grep -c "AnonHugePages" /proc/<pid>/smaps
```

## 14.5 内存序：那个"偶尔出错"的 bug

第 7 章讲过 JMM。这一节讲它在 ARM 上的具体表现。

**x86 是 TSO（Total Store Order）：**

```text
保证：写-写有序（不会重排两个写）
    读-读有序
    写-读可以重排（但极少发生）
```

**ARM 是弱内存序：**

```text
读和写都可以重排（除非有显式屏障）
```

**这意味着：**

```java
// 这段代码在 x86 上几乎不会出错
int a = 0;
boolean flag = false;

// 线程 1
a = 42;
flag = true;

// 线程 2
if (flag) {
    assert a == 42;     // x86：几乎总成立   ARM：可能不成立！
}
```

**在 ARM 上，`flag = true` 可能先于 `a = 42` 对其他核可见。**

### 14.5.1 哪些代码会因此出错

| 场景 | 是否有问题 | 说明 |
|---|---|---|
| `volatile` 变量 | 安全 | volatile 有内存屏障语义 |
| `synchronized` | 安全 | 监视器进出有屏障 |
| `AtomicXxx` | 安全 | 用 CAS + 屏障 |
| **普通字段 + 普通标志位** | **危险** | 需要手动 volatile |
| 双重检查锁定（漏 volatile） | **危险** | 可能返回半初始化对象 |
| 自己实现的无锁结构 | **极危险** | 必须理解内存序 |

**真实案例：一个"请求标记"**

```java
public class RequestContext {
    private boolean active;           // 少了 volatile
    private Map<String, Object> data;

    public void begin() {
        data = new HashMap<>();
        active = true;                // ARM 上可能先执行
    }

    public Object get(String key) {
        if (active) {                 // 看到 active=true 但 data=null
            return data.get(key);      // NPE！
        }
        return null;
    }
}
```

**这个 bug 在 x86 上的表现：可能一年一次。在 ARM 上：可能一天一次。**

**这就是为什么信创迁移后会出现"偶发 NPE"这种查不出来的 bug。**

### 14.5.2 怎么找这类问题

**方法一：压力测试 + 多轮。**

```text
单次运行抓不到，需要多线程高压 + 长时间运行
建议：至少 100 万次并发调用
```

**方法二：用 jcstress 验证。**

```xml
<dependency>
  <groupId>org.openjdk.jcstress</groupId>
  <artifactId>jcstress-core</artifactId>
  <version>0.16</version>
</dependency>
```

```java
@JCStressTest
@Outcome(id = "1, 1", expect = Expect.ACCEPTABLE, desc = "正确")
@Outcome(id = "1, 0", expect = Expect.FORBIDDEN, desc = "看到了 active 但 data 为空")
@State
public class RaceTest {
    boolean active;
    Object data;

    @Actor
    public void writer() {
        data = new Object();
        active = true;
    }

    @Actor
    public void reader(IntResult2 r) {
        if (active) {
            r.r1 = data != null ? 1 : 0;
            r.r2 = 1;
        } else {
            r.r1 = 1;
            r.r2 = 1;
        }
    }
}
```

在 x86 上跑，`FORBIDDEN` 结果不会出现。在 ARM 上跑，**会出现**。

**方法三：代码审查时专门找"非 volatile 的共享可变状态"。**

这是一个可以在 CI 里做的静态检查：

```bash
# 用 ErrorProne 或 SpotBugs 找"可能被多线程访问但没同步的字段"
# 这类检查会有大量误报，但值得人工过一遍
```

## 14.6 ARM 上的完整参数模板

```bash
java \
  # 堆（容器里用百分比，物理机可以直接 -Xmx）
  -XX:MaxRAMPercentage=70 \
  -XX:InitialRAMPercentage=70 \
  # 堆外——ARM 上必须显式设
  -XX:MaxMetaspaceSize=512m \
  -XX:MaxDirectMemorySize=512m \
  # 代码缓存——ARM 上必须加大
  -XX:ReservedCodeCacheSize=512m \
  -XX:InitialCodeCacheSize=128m \
  # GC——显式线程数
  -XX:+UseG1GC \
  -XX:MaxGCPauseMillis=200 \
  -XX:ParallelGCThreads=13 \
  -XX:ConcGCThreads=3 \
  -XX:InitiatingHeapOccupancyPercent=40 \
  # 大页——ARM 上收益明显
  -XX:+UseTransparentHugePages \
  -XX:+AlwaysPreTouch \
  # NUMA——多 die 的 ARM CPU 上有效
  -XX:+UseNUMA \
  # 诊断
  -XX:+HeapDumpOnOutOfMemoryError \
  -XX:HeapDumpPath=/data/dump \
  -Xlog:gc*:file=/data/logs/gc.log:time,uptime:filecount=10,filesize=100m \
  -Xlog:codecache+sweep*=info:file=/data/logs/codecache.log \
  -jar app.jar
```

**注意 `-Xlog:codecache`** —— 这一行在 ARM 上特别重要，因为代码缓存的问题是"不报错"，必须主动记录。

**`-XX:+UseNUMA` 的说明：**

鲲鹏 920 是 4 die 封装，每个 die 有自己的内存控制器。跨 die 访问内存延迟高 50–80%。

```bash
# 看 NUMA 拓扑
numactl --hardware
# available: 4 nodes (0-3)
# node 0 cpus: 0 1 2 ... 23
# node 0 size: 32768 MB
# node distances:
# node   0   1   2   3
#   0:  10  16  16  32
#   1:  16  10  32  16
#   2:  16  32  10  16
#   3:  32  16  16  10
```

`UseNUMA` 让 JVM 按 NUMA 节点分配对象，优先本地访问。

**验证是否生效：**

```bash
numastat -p <pid>
# Per-node process memory usage
# Node 0  Node 1  Node 2  Node 3
# Heap:  1024    1024    1024    1024    ← 均匀，好
# 如果全在一个节点，说明没生效
```

## 14.7 性能对比的实测数字

一个真实的迁移对比（脱敏），供参考量级：

| 指标 | x86（至强 6230） | ARM（鲲鹏 920） | 变化 |
|---|---|---|---|
| 单核 SPECint | 100（基准） | 68 | -32% |
| 应用吞吐（req/s） | 4200 | 2950 | -30% |
| 平均响应 | 48ms | 68ms | +42% |
| P99 响应 | 210ms | 340ms | +62% |
| Young GC 次数/分 | 18 | 26 | +44% |
| Young GC 平均停顿 | 14ms | 19ms | +36% |
| GC 时间占比 | 4.2% | 8.7% | +107% |
| 代码缓存使用 | 168MB | 241MB | +43% |
| 分配速率 | 380 MB/s | 340 MB/s | -11% |

**这张表里有几个值得注意的：**

**第一，吞吐量降 30% 但 GC 次数增 44%。** 这个不匹配说明：不只是"CPU 慢了"，还有"对象分配更频繁"（可能是 64KB 页或者别的因素）。

**第二，代码缓存从 168MB 涨到 241MB（+43%）。** 如果默认还是 240MB，**正好满**。这就是"迁移后第三天开始变慢"的原因。

**第三，GC 时间占比翻倍（4.2% → 8.7%）。** 这部分是可以优化回来的——通过显式 GC 线程数、调大 Eden、加大代码缓存，能降回 5% 左右。

**所以正确的期望是：**

```text
裸性能差 25–35%，这是物理限制，接受它
调优后能补回 5–10%（GC 线程、代码缓存、大页、NUMA）
最终差距 15–30%

如果业务要求"性能不能下降"——那要加机器
```

## 14.8 本章小结

| 主题 | 要点 |
|---|---|
| 慢的根源 | 单核性能 + 指令集差异 + JIT 代码质量，三层叠加 |
| GC 线程 | 必须显式设 `ParallelGCThreads`，别信自动计算 |
| 代码缓存 | ARM 代码大 30–40%，必须 512MB+ |
| 代码缓存满 | 不报错，只一行 WARNING，性能掉 5–10 倍 |
| THP | 麒麟默认可能是 `never`，参数被静默忽略 |
| 显式大页 | 更可靠，`vm.nr_hugepages` 预留，`-XX:+UseLargePages` |
| 内存序 | ARM 弱序，非 volatile 的共享状态可能出错 |
| 验证内存序 | jcstress 在 ARM 上能跑出 x86 跑不出的结果 |
| NUMA | 鲲鹏 4 die，`-XX:+UseNUMA`，用 `numastat` 验证 |
| 性能期望 | 裸差 25–35%，调优补回 5–10%，最终差 15–30% |

第五部分结束。下一部分进入诊断——**`jcmd`、JFR、堆转储、Arthas，以及怎么在不停机的情况下看一个正在出问题的进程**。
