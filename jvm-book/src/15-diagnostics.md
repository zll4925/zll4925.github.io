<!-- part: 六、诊断 -->

# 第 15 章　诊断工具箱：不停机看一个正在出问题的进程

诊断工具的选型有一个基本原则：**能用轻的别用重的**。

| 工具 | 开销 | 是否 STW | 用在哪 |
|---|---|---|---|
| `jcmd VM.flags` | 极小 | 否 | 看参数 |
| `jcmd GC.heap_info` | 极小 | 否 | 看堆概况 |
| `jcmd Thread.print` | 小 | **是**（很短，安全点） | 看线程栈 |
| `jcmd Compiler.codecache` | 极小 | 否 | 看代码缓存 |
| JFR | 极小（1–2%） | 否 | **首选**，长时间采集 |
| `jcmd GC.heap_dump` | 大 | **是**（秒级） | 内存分析，最后手段 |
| `jmap -histo:live` | 大 | **是**（触发 Full GC） | 不推荐，用 jcmd 替代 |
| Arthas | 中 | 部分命令会 | 在线排查具体方法 |

**核心原则：在生产上，优先用 JFR。** 它是唯一能"长时间开着"的诊断工具。

## 15.1 jcmd：统一入口

`jcmd` 是 JDK 7 引入的统一入口，能替代 `jmap`、`jstack`、`jinfo` 的大部分功能。

```bash
# 列出所有 JVM 进程
jcmd

# 列出某个进程支持的所有命令
jcmd <pid> help
```

**最常用的十条：**

```bash
jcmd <pid> VM.flags                    # 生效的参数（含默认值）
jcmd <pid> VM.command_line             # 启动命令行
jcmd <pid> VM.system_properties        # 系统属性
jcmd <pid> GC.heap_info                # 堆概况（各区用量）
jcmd <pid> GC.class_histogram          # 类实例统计（不触发 GC！）
jcmd <pid> Thread.print                # 线程栈
jcmd <pid> Compiler.codecache          # 代码缓存
jcmd <pid> Compiler.queue              # JIT 编译队列
jcmd <pid> VM.native_memory summary    # 需要 -XX:NativeMemoryTracking
jcmd <pid> VM.metaspace                # 元空间详情
```

**几个细节：**

**`GC.class_histogram` 不触发 GC**（这是它比 `jmap -histo:live` 好的地方）。它统计的是"当前所有对象"，包括垃圾。所以两次调用的差异可能很大。

**`VM.metaspace` 是查 Metaspace 泄漏的利器：**

```bash
jcmd <pid> VM.metaspace
# 输出里有：
#   Total Usage (in classes): 18342
#   Total Usage (in bytes):   104456192
#   ...
#   ClassLoader Data          Classes   Bytes
#   +--- <boot>                  5214   12345678
#   +--- jdk.internal.loader...  8921   45678901
#   +--- com.example.PluginCL     421   2345678     ← 自定义加载器
```

**如果看到大量同名的自定义 ClassLoader，就是泄漏。**

**`Compiler.queue` 判断 JIT 是否还活着：**

```bash
jcmd <pid> Compiler.queue
# 如果输出是：
# Compilation requests: 0
# Compiler threads: 4
# 且多次调用都是 0，但 CPU 很高 → JIT 可能已停（代码缓存满）
```

## 15.2 JFR：飞行记录仪（首选）

JFR（Java Flight Recorder）是 JDK 内建的低开销事件采集器，JDK 11 起开源。

**开销：1–2%。可以长期开着。**

**启动方式：**

```bash
# 方式一：命令行启动时开
java -XX:StartFlightRecording=duration=120s,filename=/tmp/rec.jfr,settings=profile -jar app.jar

# 方式二：运行时开（推荐）
jcmd <pid> JFR.start name=diag duration=120s filename=/tmp/rec.jfr settings=profile

# 查看进行中的记录
jcmd <pid> JFR.check

# 中途 dump
jcmd <pid> JFR.dump name=diag filename=/tmp/partial.jfr

# 停止
jcmd <pid> JFR.stop name=diag
```

**三个预设：**

| 预设 | 开销 | 事件 | 用途 |
|---|---|---|---|
| `default` | <1% | 基础事件（GC、线程、异常） | 常驻 |
| `profile` | 1–2% | 加采样（CPU、分配、锁） | 排查 |
| `continuous` | 极低 | 只保留环形缓冲 | 长期 |

**`settings=profile` 是排查时的默认选择。**

### 15.2.1 JFR 能回答的问题

| 问题 | JFR 事件 | JMC 页签 |
|---|---|---|
| CPU 花在哪 | `ExecutionSample` | Method Profiling |
| 内存分配到哪 | `ObjectAllocationSample` | Memory |
| 什么对象活得久 | `OldObjectSample` | Memory |
| 线程为什么等待 | `JavaMonitorEnter` / `ThreadPark` | Lock Instances |
| GC 详情 | `GarbageCollection` | GC |
| 哪个异常多 | `JavaExceptionThrow` | Events |
| JIT 逆优化 | `Deoptimization` | Compilation |
| 文件/网络 IO | `FileRead` / `SocketRead` | IO |

**最实用的三个：**

**第一，`ExecutionSample` 找 CPU 热点。**

```bash
jfr print --events ExecutionSample /tmp/rec.jfr | head -50
```

或者在 JMC 里看火焰图。

**第二，`OldObjectSample` 找内存泄漏。**

这个事件采样"老年代里存活的对象"，记录它们的分配栈。

```bash
jfr print --events OldObjectSample /tmp/rec.jfr | head -60
```

```text
jdk.OldObjectSample {
  object = com.example.OrderSnapshot
  allocationTime = 14:56:02.118
  objectAge = 310 s
  lastKnownHeapUsage = 3.2 GB
  stackTrace = [
    com.example.order.OrderService.snapshot(OrderService.java:284)
    ...
  ]
}
```

**这条输出直接告诉你"这个对象是什么、什么时候分配的、从哪来的"。** 比堆转储轻得多。

**第三，`ObjectAllocationSample` 找分配热点。**

```bash
jfr print --events ObjectAllocationSample /tmp/rec.jfr | head -60
```

找出"哪个方法分配了最多字节"——这是降低分配速率的直接依据。

### 15.2.2 命令行读 JFR

没有 JMC 图形界面时，用 `jfr print`：

```bash
# 列出所有事件类型
jfr summary /tmp/rec.jfr

# 打印特定事件
jfr print --events jdk.GarbageCollection /tmp/rec.jfr
jfr print --events jdk.ExecutionSample --stack-depth 20 /tmp/rec.jfr | head -100

# 过滤时间范围
jfr print --events jdk.ExecutionSample --start "2024-06-11T14:00:00" --end "2024-06-11T15:00:00" rec.jfr
```

**统计"哪个方法出现最多"（找热点）：**

```bash
jfr print --events jdk.ExecutionSample --stack-depth 1 /tmp/rec.jfr | \
  grep "line:" | sed 's/.*at //' | sort | uniq -c | sort -rn | head -20
```

## 15.3 堆转储：最后的手段

**堆转储（heap dump）是重量级操作**：
- 文件大小 ≈ 堆大小
- 生成过程 STW（几秒到几十秒）
- 分析需要第二个 JVM（MAT 或者命令行工具）

**所以只在两种情况下用：**

1. JVM 已经 OOM（`-XX:+HeapDumpOnOutOfMemoryError`，这是必须开的）
2. 内存泄漏已经确定，需要找具体的引用链

**生成：**

```bash
# 方法一：jcmd（推荐，比 jmap 更安全）
jcmd <pid> GC.heap_dump /tmp/heap.hprof

# 方法二：jmap
jmap -dump:format=b,file=/tmp/heap.hprof <pid>

# 只要活对象（会触发 Full GC，慎用）
jmap -dump:live,format=b,file=/tmp/heap.hprof <pid>
```

**注意：容器里 dump 时，路径必须在挂载的卷上，否则容器一重启就没了。**

### 15.3.1 用 MAT 分析

**MAT（Memory Analyzer Tool）** 是 Eclipse 基金会维护的堆分析工具，免费。

**打开 hprof 后，先看 Overview：**

```text
Details
  Size:              3.2 GB
  Classes:           18,432
  Objects:           12,845,123
  Class Loader:      24

Biggest Objects
  byte[]              1,024,000 instances, 1.2 GB
  java.lang.String    523,841 instances, 20 MB
  com.example.Order   198,472 instances, 15 MB
```

**如果 `byte[]` 占了 1.2 GB，立刻看它的引用链。**

**操作：右键 `byte[]` → "Path to GC Roots" → "exclude weak references"。**

输出：

```text
byte[] ← OrderCache.cache.values ← OrderCache.cache
      ← OrderCache.INSTANCE ← static field of OrderCache
```

**这条链就是答案。**

### 15.3.2 用 MAT 找泄漏的两个关键功能

**功能一：Leak Suspects（自动分析）**

菜单 → "Leak Suspects Report"。它自动分析"哪些对象的增长最可疑"。

**功能二：Histogram + 两次对比**

```text
1. 在 t1 时刻 dump 一次
2. 等 1 小时
3. 在 t2 时刻 dump 一次
4. MAT 里：Window → Heap Dump History → 选中两个 → "Compare Baselines"
```

**对比出来的"增长最多的类"就是泄漏源。**

这个方法的可靠性远高于单次 dump 的 Leak Suspects，因为"增长"是泄漏的确定性特征。

## 15.4 命令行堆分析（没装 MAT 时）

**`jhat` 已经废弃**（JDK 9 移除）。替代品：

**选项一：Eclipse MAT 的命令行**

```bash
./ParseHeapDump.sh /tmp/heap.hprof org.eclipse.mat.api:suspects \
  org.eclipse.mat.api:overview org.eclipse.mat.api:top_components
# 生成 HTML 报告
```

**选项二：用 `jcmd` 加一些脚本**

```bash
# 只看类统计（不需要 dump 文件）
jcmd <pid> GC.class_histogram | head -30
```

**选项三：JDK 自带的 `jhsdb`（JDK 9+）**

```bash
jhsdb jmap --heap --pid <pid>
jhsdb jmap --histo --pid <pid>
```

**选项四：`visualvm`（独立下载）**

能读 hprof，也能在线连接（需要 JMX 或 jstatd）。

## 15.5 Arthas：在线排查具体方法

Arthas 是阿里开源的工具，解决一个 JFR 解决不了的问题：**"我想看这个方法现在的入参、返回值、耗时、异常"。**

**启动：**

```bash
curl -O https://arthas.aliyun.com/arthas-boot.jar
java -jar arthas-boot.jar
# 它会列出所有 Java 进程，选一个
```

**最常用的六个命令：**

```bash
# 1. 看方法的入参和返回值（最常用）
watch com.example.OrderService query '{params, returnObj, throwExp}' -x 2

# 2. 追踪方法调用链（谁调用了它、它调用了谁）
trace com.example.OrderService query

# 3. 看方法耗时统计
monitor -c 5 com.example.OrderService query

# 4. 看类的加载来源
sc -d com.example.OrderService

# 5. 反编译（看线上跑的到底是什么版本）
jad com.example.OrderService

# 6. 看线程栈（比 jstack 好用的地方是可以只看业务线程）
thread -n 5              # CPU 最高的 5 个线程
thread -b                # 找阻塞其他线程的那个
thread --state BLOCKED
```

**`trace` 的输出：**

```text
`---ts=2024-06-11 14:23:07;thread_name=http-nio-8080-exec-12;id=2a;
    `---[1245.678ms] com.example.OrderService:query()
        +---[0.123ms] com.example.OrderDao:findById()
        +---[1240.234ms] com.example.RiskClient:check()   ← 瓶颈在这
        `---[0.045ms] com.example.OrderAssembler:build()
```

**一秒钟就定位到瓶颈在远程调用 `RiskClient.check()`。**

**`jad` 特别有用**：它能确认"线上跑的 jar 到底是哪个版本"。

```bash
jad com.example.OrderService
# 输出反编译的源码，包括类和方法的签名
# 如果和你本地的代码不一致，说明发布的 jar 有问题
```

::: warn Arthas 的三个注意点
**1. 它有性能开销。** `watch` 和 `trace` 会在方法上插入字节码，高 QPS 方法上可能引起性能下降甚至超时。

```bash
# 限定只观察 N 次
watch com.example.OrderService query '{params}' -n 5

# 限定只在特定条件下触发
watch com.example.OrderService query '{params}' 'params[0]=="ORDER123"'
```

**2. `watch`/`trace` 有"条件不满足就不打印"的行为。** 如果 10 分钟没输出，可能是条件写错了而不是方法没被调用。

**3. 退出时务必 `stop`（而不是 `quit`）。** `quit` 只退出客户端，注入的字节码还在，会持续消耗资源。

```bash
stop        # 卸载 Arthas
shutdown    # 完全关闭
```
:::

## 15.6 火焰图：看 CPU 到底花在哪

JFR 的 `ExecutionSample` 事件能画火焰图，但有时需要更细的粒度（包括 native 栈）。

**perf + FlameGraph：**

```bash
# 1. 采样（30 秒）
perf record -F 99 -p <pid> -g -- sleep 30
perf script > /tmp/out.perf

# 2. 生成火焰图
git clone https://github.com/brendangregg/FlameGraph
cd FlameGraph
./stackcollapse-perf.pl /tmp/out.perf > /tmp/out.folded
./flamegraph.pl /tmp/out.folded > /tmp/flame.svg
```

**看火焰图的三条规则：**

1. **宽度 = 该函数占用的 CPU 比例**（不是调用次数）
2. **从上往下是调用栈**，顶层是叶子函数（真正在执行的）
3. **找"平顶"**：一个很宽的、没有子调用的块，就是热点

**在 ARM 上要注意：** `perf` 需要内核支持，某些国产内核的 perf 事件不全。

```bash
# 检查 perf 是否可用
perf list | head -20
# 如果 hardware event 很少，说明内核没编译进去，只能采样 software event
perf record -e cpu-clock -F 99 -p <pid> -g -- sleep 30
```

## 15.7 三个"应急"工具

有些场景下，好工具都用不了（比如生产不让装、容器不让 run jar）。这时需要一些"土办法"。

**土办法一：用 `jstack` 三连采样找热点**

```bash
for i in 1 2 3 4 5; do
  jcmd <pid> Thread.print > /tmp/td-$i.txt
  sleep 2
done

# 提取所有 RUNNABLE 线程的栈顶方法
for i in 1 2 3 4 5; do
  grep -A3 "RUNNABLE" /tmp/td-$i.txt | grep "at " | head -1
done | sort | uniq -c | sort -rn
```

**如果一个方法在 5 次采样里出现 4 次，它就是热点。**

这个方法的精度不如 JFR，但**在完全没有工具的环境下，它是唯一能用的。**

**土办法二：`/proc` 文件系统**

```bash
# 线程数
ls /proc/<pid>/task | wc -l

# 内存
grep -E "VmRSS|VmSize" /proc/<pid>/status

# 每个线程的名字（Linux 15+ 会截断到 15 字符）
for t in /proc/<pid>/task/*; do
  echo "$(basename $t) $(cat $t/comm 2>/dev/null)"
done | head -20

# 线程的调度统计
cat /proc/<pid>/schedstat
```

**土办法三：`jstat`（JDK 自带，不需要 Attach）**

```bash
# 每秒一次，共 10 次
jstat -gcutil <pid> 1000 10
#   S0     S1     E      O      M     CCS    YGC     YGCT    FGC    FGCT     GCT
#   0.00  45.12  82.34  68.21  95.12  92.34   4821  120.45     3   15.02  135.47
```

**注意 `M`（Metaspace 使用率）和 `CCS`（压缩类空间）。** 如果 `M` 持续接近 100%，就是 Metaspace 即将 OOM。

**`jstat` 的最大优点是它用的是 Attach 机制，开销极小，即使在卡得不行的进程上也能用。**

## 15.8 本章小结

| 场景 | 首选工具 | 备选 |
|---|---|---|
| 看参数 | `jcmd VM.flags` | `-XX:+PrintFlagsFinal` |
| 看堆概况 | `jcmd GC.heap_info` | `jstat -gcutil` |
| 看线程 | `jcmd Thread.print` | Arthas `thread` |
| 找 CPU 热点 | JFR `ExecutionSample` | perf 火焰图 |
| 找内存泄漏 | JFR `OldObjectSample` | 堆转储 + MAT |
| 看具体方法入参 | Arthas `watch` | 加日志（要重新部署） |
| 看调用链耗时 | Arthas `trace` | JFR `ExecutionSample`（粗） |
| 确认线上代码版本 | Arthas `jad` | 查 jar 的校验和 |
| 看代码缓存 | `jcmd Compiler.codecache` | `-Xlog:codecache` |
| 完全没工具 | `jstack` 三连采样 | `/proc` |

**一条纪律：** 生产上长时间开的只有两个——**JFR（1–2%）** 和 **GC 日志（极小）**。其他工具都是"打开了、采完、关掉"。

下一章是故障图鉴：**12 种 `OutOfMemoryError` 和它们各自的根因**。这一章按"你看到的错误信息"来组织，因为那才是排查的起点。
