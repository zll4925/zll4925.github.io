<!-- part: 四、垃圾回收 -->

# 第 9 章　Serial 与 Parallel：老收集器什么时候还是最优解

很多人学到这两个收集器时的态度是"知道有这个东西，但不用了"。这在 2018 年是对的，在现在不一定。

**两个真实场景：**

**场景一：** 一个跑在 512MB 容器里的 FaaS 函数。用 G1 意味着 Region 至少 1MB，堆只有 512MB，G1 的元数据（记忆集）要占 5–10%，而且 G1 的并发线程在小堆上是纯粹的浪费。**这种场景下 SerialGC 更快。**

**场景二：** 一个夜间批处理任务，跑 40 分钟，中间没有用户请求。**这种场景下停顿无所谓，吞吐量最大化的 Parallel 是最优解**——而 G1 为了控制停顿，反而牺牲了吞吐。

所以这一章要讲清楚：**这两个"老"收集器的适用边界在哪。**

## 9.1 Serial 与 Serial Old

**结构最简单：单线程，STW 完成所有工作。**

```text
Serial（年轻代）：复制算法
Serial Old（老年代）：标记-整理算法

停止所有应用线程
  ↓
单线程：标记 → 复制/整理
  ↓
恢复应用线程
```

**没有并发，没有多线程，没有复杂的数据结构。** 这带来一个反直觉的优势：**它是所有收集器里内存开销最小的。**

| 收集器 | 额外内存开销 |
|---|---|
| Serial | 极小（几乎为 0） |
| Parallel | 小（卡表 + 平行线程的工作缓冲） |
| G1 | 中（记忆集，通常占堆 5–10%） |
| ZGC | 大（染色指针需要额外的元数据，可能占堆 10%+） |

**Serial 在什么情况下最优：**

| 场景 | 原因 |
|---|---|
| 堆 < 1GB | 单核就能在几十毫秒内扫完 |
| 单核容器 | 多线程收集器在 1 核上无意义 |
| Client 应用 / 桌面应用 | 内存敏感，停顿不频繁 |
| FaaS / Serverless | 内存占用越小越好，函数本来只活几秒 |
| 启动阶段短暂的小堆 | 简单就是快 |

**开启：**

```bash
-XX:+UseSerialGC
```

**注意：单核机器上 JVM 会自动选 SerialGC。** 如果你在容器里只给了 1 个 CPU，且 JVM 正确感知到了（见第 13 章），它就会自动用 Serial。

```bash
# 查看当前用的收集器
java -XX:+PrintFlagsFinal -version | grep "Use.*GC "
# 或者
java -Xlog:gc*=info -version 2>&1 | head -10
```

## 9.2 Parallel：吞吐量之王

**Parallel Scavenge（年轻代）+ Parallel Old（老年代）**，多线程并行，但**依然全程 STW**。

```text
停止所有应用线程
  ↓
N 个 GC 线程并行：标记 → 复制/整理
  ↓
恢复应用线程
```

**它优化的目标函数是"吞吐量"** = 应用运行时间 / (应用运行时间 + GC 时间)。

这决定了它的调参逻辑与其他收集器完全不同：

| 收集器 | 关注 | 主要参数 |
|---|---|---|
| Parallel | **吞吐量最大化** | `GCTimeRatio`、`MaxGCPauseMillis` |
| G1 | **停顿可控** | `MaxGCPauseMillis` |
| ZGC | **停顿极低** | `MaxGCPauseMillis`（通常不用调） |

### 9.2.1 两个关键参数

```bash
# 目标：GC 时间不超过总时间的 1/(1+N)
-XX:GCTimeRatio=99
# N=99 意味着 GC 时间占比目标 1%
# N=19 意味着目标 5%（默认）

# 目标：单次停顿不超过 X 毫秒（这是软目标，不保证）
-XX:MaxGCPauseMillis=200

# 自适应调整堆大小（Parallel 独有）
-XX:+UseAdaptiveSizePolicy        # 默认开启
```

**`UseAdaptiveSizePolicy` 是 Parallel 的一个特点**：它会根据历史 GC 数据自动调整 Eden 和 Survivor 的比例。这在大部分情况下是好事，但有时会导致"行为漂移"——同一个应用，跑一周后参数变了，性能也变了。

**如果想固定参数**（便于复现）：

```bash
-XX:-UseAdaptiveSizePolicy
-Xmn2g                           # 固定年轻代大小
-XX:SurvivorRatio=8
```

### 9.2.2 Parallel 什么时候是最优解

**判据：停顿不直接影响用户体验。**

| 场景 | 是否适合 Parallel | 原因 |
|---|---|---|
| 夜间批处理 | ✅ | 无用户，吞吐优先 |
| 数据导入/导出 | ✅ | 同上 |
| 离线计算（Spark Executor） | ✅ | Spark 的 Executor 通常用 Parallel |
| 日志聚合 / ETL | ✅ | 同上 |
| 高并发在线服务 | ❌ | 秒级停顿时用户能感知 |
| 有 SLA 要求（P99 < 1s） | ❌ | 一次 Full GC 就能破 SLA |

**Spark 是 Parallel 的典型用户。** 因为：
1. Spark 的任务是批处理，停顿发生在两个 Stage 之间，不影响外层
2. Spark 的 Executor 通常堆很大（几十 G），G1 的记忆集开销太贵
3. 吞吐量直接决定任务耗时

```bash
# Spark Executor 的典型配置
--conf spark.executor.extraJavaOptions="-XX:+UseParallelGC -XX:ParallelGCThreads=8"
```

**注意：Spark 3.0 之后 G1 也成了可选项**，对于需要低延迟的流处理（Structured Streaming）场景更好。但批处理还是 Parallel。

### 9.2.3 Parallel 的调优逻辑

Parallel 的调优非常"直觉"，因为它的目标函数简单：**减少 GC 总时间**。

```text
总 GC 时间 = GC 次数 × 每次停顿

要减少 GC 次数 → 增大堆（Eden 更大，回收更少）
要减少每次停顿 → 减小堆

这两个目标矛盾，所以有一个平衡点。
```

**实操顺序：**

```bash
# 第一步：先看现状
-Xlog:gc*:file=gc.log
# 算：GC 时间占比、停顿分布

# 第二步：如果 GC 时间占比高（>5%）
#   先看是 Young GC 太多还是 Full GC 太多
grep -c "Pause Young" gc.log
grep -c "Pause Full" gc.log

# 第三步：
#   如果 Young GC 太多（每秒好几次）→ 增大 Eden（-Xmn 或 -Xmx）
#   如果 Full GC 太多 → 找晋升过快的原因（第 12 章）
#   如果单次停顿时长超标 → 减小堆，或者接受它
```

::: warn Parallel 的一个致命特性：Full GC 无法与 Young GC 分离
Parallel 的 Full GC 会回收整个堆，包括年轻代。所以一次 Full GC 的停顿 = 整个堆的标记 + 整理时间。

**这带来一个恶性循环：**

```text
老年代快满 → 触发 Full GC（停 5 秒）
  ↓
Full GC 中也回收了年轻代（本来马上要 Young GC 的对象活了下来）
  ↓
存活对象被整理、晋升
  ↓
老年代更快地再次变满
  ↓
更频繁的 Full GC
```

这叫 **Full GC 风暴**。表现是：老年代使用率在 70% 以上反复横跳，Full GC 越来越频繁，每次停顿都不短。

**Parallel 对这种情况没有好办法**，因为它的 Full GC 是"全堆 STW"。这就是为什么在线服务不用 Parallel——一旦进入这个循环，服务基本就废了。

**G1 对这个问题有缓解**（并发标记 + 混合回收），但也不是完全免疫。ZGC 是唯一能彻底避免的。
:::

## 9.3 CMS：一个已经废弃但必须了解的收集器

CMS（Concurrent Mark Sweep）在 JDK 9 被标记为废弃，JDK 14 被移除。但它依然是理解"并发收集"的最佳教材，而且**很多老系统（JDK 8）还在用它**。

### 9.3.1 CMS 的四个阶段

CMS 只负责老年代，年轻代通常配 ParNew。

```text
1. 初始标记（Initial Mark）      STW，快     只标记 GC Roots 直接引用的对象
2. 并发标记（Concurrent Mark）  并发，慢     遍历整个对象图
3. 重新标记（Remark）            STW，较快   修正并发标记期间的变动（增量更新）
4. 并发清除（Concurrent Sweep） 并发，慢     清除未标记对象
```

**两个 STW 阶段都很短，这是 CMS 的价值所在。**

```text
时间轴：
应用：███ ▓ █████████ ▓ ███████████
GC：      ↑        ↑
       初始标记   重新标记
        (短STW)   (短STW)
         └─ 并发标记 ─┘ └─ 并发清除 ─┘
```

### 9.3.2 三色标记与漏标问题

并发标记的核心难题：**应用线程在标记的同时改引用，可能漏标。**

用三色标记法描述：

| 颜色 | 含义 |
|---|---|
| 白 | 还没被访问（可能是垃圾） |
| 灰 | 已访问，但引用的对象还没全访问（待处理） |
| 黑 | 已访问，且引用的对象都访问完（确定存活） |

**漏标的两个条件（必须同时满足）：**

```text
1. 一个黑色对象新增了指向白色对象的引用
2. 所有指向这个白色对象的灰色引用都被删除了
```

```text
标记前：A(黑) → B(灰) → C(白)
操作：  A.field = C    （黑引用白）
        B.field = null  （断开灰到白的引用）
结果：  C 是白的（会被清除），但它实际通过 A 可达
```

**这是致命的**——会回收活对象。

**两种解决方案：**

| 方案 | 做法 | 用在哪 |
|---|---|---|
| **增量更新（Incremental Update）** | 记录"黑色对象新增的引用"，重新标记时以这些为根重扫 | **CMS** |
| **原始快照（SATB, Snapshot At The Beginning）** | 记录"被删除的引用"，按 GC 开始时的快照标记 | **G1、Shenandoah** |

**两者的差别：**

- 增量更新：关心"新的引用"，重新标记时要多扫一遍
- SATB：关心"旧的引用被删了"，保证"GC 开始时活的对象都不会被回收"

**SATB 的代价是会多留一些垃圾**（GC 期间变成垃圾的对象，这一轮不回收）。所以 G1 的"浮动垃圾"比 CMS 多。

### 9.3.3 CMS 的三个致命问题

**问题一：内存碎片。**

CMS 用标记-清除，不整理。运行久了老年代碎片化，虽然总空闲空间够，但没有连续空间分配大对象。

```text
老年代状态（碎片化）：
[占用 100M][空闲 30M][占用 200M][空闲 40M][占用 150M][空闲 25M]

总空闲 95M，但要分配一个 50M 的对象 → 失败
→ 触发 Full GC（Serial Old，全堆 STW，非常慢）
```

**这就是 `Concurrent Mode Failure` 的来源。**

**问题二：Concurrent Mode Failure。**

```text
CMS 并发标记期间，应用还在分配。
如果老年代在标记完成前被填满 → CMS 来不及回收
→ 退化为 Serial Old 做 Full GC（全堆 STW）
→ 停顿从几十毫秒变成几秒
```

**这是 CMS 最痛的点**：你以为你在用"低延迟收集器"，但偶尔会撞上一次几秒的停顿。

```bash
# 日志里的标志
grep "concurrent mode failure" gc.log
# [Full GC (Allocation Failure) ... [CMS: ... concurrent mode failure]
```

**问题三：浮动垃圾与 `CMSInitiatingOccupancyFraction`。**

因为并发期间产生的垃圾这一轮收不掉，所以 CMS 必须**提前启动**——不能等老年代满了才开始标记。

```bash
# 老年代使用率达到 70% 就启动 CMS（默认约 92%，太低容易 CMF）
-XX:CMSInitiatingOccupancyFraction=70
-XX:+UseCMSInitiatingOccupancyOnly    # 禁用自适应，强制用上面的值
```

**这就是 CMS 调优的核心矛盾：**

```text
启动太早 → CMS 跑得频繁，占 CPU
启动太晚 → 撞上 Concurrent Mode Failure，停顿爆炸

经验值：70–75%
```

## 9.4 四代收集器对照表

| | Serial | Parallel | CMS | G1 | ZGC |
|---|---|---|---|---|---|
| JDK | 1.3+ | 1.4+ | 1.4.2+ | 7+ | 11+（15+ 生产就绪） |
| 分代 | 是 | 是 | 是 | 逻辑分代 | **否**（ZGC 是单代，JDK 21 加分代） |
| STW | 全程 | 全程 | 短（两处） | 短（多次） | 极短（<1ms） |
| 并发 | 无 | 无 | 是 | 是 | 是（几乎全部） |
| 整理 | 是 | 是 | **否**（有碎片） | 是（Region 内） | 是（并发） |
| 堆上限 | 小 | 中 | 中（<16G 好用） | 大（几十 G） | **极大（TB 级）** |
| 停顿 | 秒 | 秒 | 数十 ms | 10–200ms | <1ms |
| 内存开销 | 极小 | 小 | 小 | 中（RSet 5–10%） | 大（10%+） |
| 适合 | 小堆/单核/客户端 | 批处理 | **（已废弃）** | 通用服务端 | 大堆/低延迟 |

## 9.5 本章小结

| 主题 | 要点 |
|---|---|
| Serial | 单线程 STW；内存开销最小；小堆/单核/FaaS 最优 |
| 单核自动 | 1 核容器上 JVM 会自动选 Serial |
| Parallel | 吞吐量之王；`GCTimeRatio` 控制时间占比 |
| Parallel 适用 | 批处理、Spark Executor、离线计算 |
| Parallel 死穴 | Full GC 全堆 STW，一旦进入"GC 风暴"无法自救 |
| CMS 四阶段 | 初始标记(STW) → 并发标记 → 重新标记(STW) → 并发清除 |
| 三色标记 | 白/灰/黑；漏标需同时满足"黑引白"和"灰断白" |
| 增量更新 vs SATB | CMS 用增量更新；G1/Shenandoah 用 SATB |
| CMS 三问题 | 碎片、Concurrent Mode Failure、浮动垃圾 |
| CMS 调优核心 | `CMSInitiatingOccupancyFraction=70` + `UseCMSInitiatingOccupancyOnly` |

下一章讲 G1——它是 JDK 9 之后的服务端默认，也是绝大多数项目实际在用的收集器。重点讲它的 Region 结构、记忆集、以及"为什么 `MaxGCPauseMillis` 只是个目标而不是保证"。
