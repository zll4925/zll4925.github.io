<!-- part: 一、内存 -->

# 第 1 章　内存区域：一张会记账的地图

"JVM 内存分为堆、虚拟机栈、本地方法栈、方法区、程序计数器"——这句话几乎所有教材都有，但背完之后你依然不知道一个 `OutOfMemoryError: unable to create new native thread` 该往哪查。

因为它不是一张地图，它是一个清单。清单的作用是"考试能答上"，地图的作用是"能判断方向"。

这一章要把清单变成地图。判断方法很简单：**每讲一块区域，就问三个问题——谁在这块区域分配、这块区域满了报什么错、这块区域能不能被调大。**

## 1.1 从"一次方法调用"看全过程

抽象没用。看一段具体的代码：

```java
public class Demo {
    static final int MAX = 1000;                    // ①
    private int count;                              // ②

    public int calc(int base) {
        int[] buf = new int[1024];                  // ③
        int sum = 0;
        for (int i = 0; i < buf.length; i++) {      // ④
            buf[i] = base + i;
            sum += buf[i];                          // ⑤
        }
        return sum;
    }

    public static void main(String[] args) {
        Demo d = new Demo();                        // ⑥
        System.out.println(d.calc(7));              // ⑦
    }
}
```

这七个标记点，分别落在不同的内存区域：

| 标记 | 内容 | 在哪 | 什么时候释放 |
|---|---|---|---|
| ① | `MAX` 常量 | 运行时常量池（方法区/元空间） | 类卸载时 |
| ② | `count` 实例字段 | 随对象在**堆** | 对象被回收时 |
| ③ | `buf` 数组对象本体 | 堆 | 方法结束后不再引用，年轻代 GC 时 |
| ③ | `buf` 这个引用变量 | 虚拟机栈的**局部变量表** | 方法返回时（栈帧弹出） |
| ④ | `i` 循环变量 | 虚拟机栈的局部变量表（可能被优化进寄存器） | 方法返回时 |
| ⑤ | `sum` | 同上 | 同上 |
| ⑥ | `d` 引用 | 虚拟机栈（main 的局部变量表） | main 返回时 |
| ⑥ | `new Demo()` 对象本体 | 堆 | GC 判定不可达时 |
| ⑦ | 调用 calc 产生的栈帧 | 虚拟机栈 | calc 返回时 |

**关键观察：一个 `int[] buf` 同时涉及两处内存。** 引用 `buf` 在栈上，它指向的对象在堆上。

这个"引用在栈、对象在堆"的分裂，是理解很多问题的钥匙：

```java
// 直传（Java 只有值传递，传的是引用的副本）
void modify(int[] arr) {
    arr[0] = 999;        // 修改的是堆上的对象 → 调用方看得到
    arr = new int[10];   // 只改了本地引用副本 → 调用方看不到
}
```

## 1.2 六块区域的账本

现在逐块看。每块都给"满了报什么错"，这是最有用的信息。

### 1.2.1 堆（Heap）

**谁分配**：所有 `new` 出来的对象、数组。这是唯一被所有线程共享的"大块"。

**怎么分**：

```text
JDK 8+ 的分代结构：

┌─────────────────────────────────────────────┐
│  Heap (-Xmx / -Xms)                          │
│  ┌───────────────────────────┬────────────┐ │
│  │ Young (-Xmn 或比例)        │ Old (Tenured)│ │
│  │ ┌─────────┬──────┬──────┐ │              │ │
│  │ │ Eden    │ S0   │ S1   │ │  长寿命对象   │ │
│  │ │ 新对象落这│ 存活区│ 存活区│ │              │ │
│  │ └─────────┴──────┴──────┘ │              │ │
│  └───────────────────────────┴────────────┘ │
└─────────────────────────────────────────────┘

默认比例（-XX:NewRatio=2）：Young : Old = 1 : 2
Young 内部默认（-XX:SurvivorRatio=8）：Eden : S0 : S1 = 8 : 1 : 1
```

**但有个例外必须知道：G1 从 JDK 9 起打破了这种连续分代。**

G1 把堆切成上千个固定大小的 Region（1–32MB），每个 Region 动态扮演 Eden / Survivor / Old / Humongous 角色。所以 `-Xmn`、`-XX:NewRatio` 在 G1 下**不生效**（或作用有限），要用 `-XX:MaxGCPauseMillis` 让 G1 自己决定年轻代大小。

```bash
# G1 下这几个参数无效，不要白调
-Xmn512m            # 无效（G1 自己管年轻代）
-XX:NewRatio=2      # 影响很小
-XX:SurvivorRatio=8 # 影响很小

# G1 真正有用的
-XX:MaxGCPauseMillis=200
-XX:G1HeapRegionSize=16m       # 一般不用手动设
-XX:InitiatingHeapOccupancyPercent=45   # 何时启动并发标记
```

**满了报什么**：`java.lang.OutOfMemoryError: Java heap space`

**为什么堆大不一定好**：见第 0 章的警告框。堆越大，单次 GC 停顿越长。

### 1.2.2 虚拟机栈（Thread Stack）

**谁分配**：每个线程创建时分配一块，默认大小由 `-Xss` 决定（1.0 版本之后通常是 1MB，Linux x86_64）。

**里面有什么**：每个方法调用压一个栈帧，栈帧里存局部变量表、操作数栈、动态链接、返回地址。

**这块区域最容易出的错，不是 OOM，是 StackOverflowError。**

```java
// 复现：无限递归
public static void recurse(int n) {
    recurse(n + 1);        // 没有终止条件
}
// 报：java.lang.StackOverflowError
```

`StackOverflowError` 和 `OutOfMemoryError` 是两码事，很多人混。区别：

| | StackOverflowError | OutOfMemoryError |
|---|---|---|
| 触发 | **单个**线程的栈帧超过 `-Xss` | 整个进程无法再分配内存 |
| 原因 | 递归太深、栈帧太大 | 堆/元空间/线程数/本地内存 |
| 危险度 | 低（一个线程死，可控） | 高（进程可能被 kill） |
| 修法 | 修递归；或调大 `-Xss` | 见对应章节 |

**"栈帧太大"是个容易被忽略的情况。** 一个方法里有大量局部变量（尤其是大的基本类型数组），每层递归占的栈就多，很浅的递归就能爆栈。

```java
// 每层栈帧带 8KB 数组，1MB 栈只能撑 100 层左右
void deep(int n) {
    long[] pad = new long[1024];   // 8KB，虽然被优化掉也可能不占
    if (n > 0) deep(n - 1);
}
```

**线程栈和线程数的关系，是第 6 章的核心。** 这里先记住一个公式：

```text
栈总占用 ≈ 线程数 × Xss

1000 个线程 × 1MB = 1GB  ← 这部分内存不受 -Xmx 管！
```

### 1.2.3 本地方法栈（Native Method Stack)

给 JNI 调用用的栈。在 HotSpot 里，**虚拟栈和本地方法栈是合并的**，所以大部分情况下你不用单独考虑它。

真正要注意的是 JNI 里的 C 代码分配的内存——那部分 JVM 完全看不见。

```c
// JNI 里的 malloc，JVM 完全不知道
JNIEXPORT void JNICALL Java_Test_alloc(JNIEnv *env, jobject obj) {
    char *p = malloc(1024 * 1024 * 100);   // 100MB，谁都不知道
    // 忘了 free，就永远泄漏
}
```

这种泄漏在 `jmap -histo` 里看不到，在 GC 日志里看不到，只能通过 RSS 和 NMT（Native Memory Tracking）发现。第 15 章讲怎么查。

### 1.2.4 程序计数器（PC Register）

每个线程一个，记录当前执行到哪条字节码指令。**唯一不会 OOM 的区域**，因为大小固定。

这块不用管，除了一个面试常问的点：**为什么 PC 寄存器是线程私有的？** 因为线程切换后必须知道从哪继续，这个位置只能是线程私有的。

### 1.2.5 方法区 / 元空间（Metaspace）

这是 JDK 8 前后变化最大的一块，也是最容易出问题的一块。

**JDK 7 及以前**：方法区的实现叫永久代（PermGen），在堆内，由 `-XX:MaxPermSize` 控制。

**JDK 8 之后**：永久代被移除，改用**本地内存**实现的元空间（Metaspace），由 `-XX:MaxMetaspaceSize` 控制（默认无上限）。

```text
JDK 7:   [堆 [年轻代][老年代][永久代]]        永久代在堆内
JDK 8+:  [堆 [年轻代][老年代]] + [本地内存: 元空间]
```

**为什么改？** 三个原因：

1. PermGen 大小太难估，调小了频繁 `OutOfMemoryError: PermGen space`，调大了浪费堆空间
2. PermGen 和堆共享 GC，但类元数据的生命周期和对象完全不同，混在一起 GC 效率低
3. 字符串常量池在 JDK 7 就已经移出（移到堆），永久代的职责已经不多

**元空间里存什么**：

- 类的结构信息（字段、方法、常量池引用）
- 方法字节码
- 常量池（字符串常量池在堆里，别混）
- 注解信息
- 静态变量的**引用**（值在堆里）

**满了报什么**：`java.lang.OutOfMemoryError: Metaspace`

**元空间必须设上限，理由和堆相反**：

```bash
# 不设上限 = 让一个泄漏把整台机器吃掉
# 设了上限 = 泄漏时它自己先报错，机器还活着

-XX:MaxMetaspaceSize=512m
-XX:MetaspaceSize=256m        # 首次触发 GC 的阈值，不是初始大小
```

`MetaspaceSize`（注意不是 `MaxMetaspaceSize`）的含义很反直觉：**它是"第一次因为元空间不足而触发 Full GC 的阈值"**。设得太小会导致启动阶段频繁 Full GC；设得太大则迟迟不 GC。实践中设成 `MaxMetaspaceSize` 的 1/2 到 1/4 比较合适。

::: warn Metaspace 的两个经典坑
**坑一：`jmap -clstats` 会触发 STW。** 导出类加载器统计时，JVM 必须停下来遍历所有 ClassLoader。在生产上对一个大堆应用执行，可能停几百毫秒。用 `jcmd GC.class_stats` 也类似。要查类加载器泄漏，更好的办法是连续两次 `jcmd GC.class_histogram` 对比 `ClassLoader` 的实例数增长。

**坑二：Metaspace 不会被 `System.gc()` 立刻回收。** 类卸载需要满足三个条件（类的所有实例已回收、ClassLoader 已回收、Class 对象无引用），而且必须发生 Full GC（或至少是并发类卸载）。所以"我调了 `System.gc()` 为什么 Metaspace 没降"——因为还有引用，或者用的不是能卸载类的 GC。
:::

### 1.2.6 运行时常量池与字符串常量池

这两个名字很像，但在不同地方：

| | 运行时**常量池** | 字符串**常量池** |
|---|---|---|
| 内容 | 类的符号引用、字面量 | 字符串对象（实际是引用表） |
| 位置 | 元空间 | **堆**（JDK 7 起） |
| 满了报 | `OutOfMemoryError: Metaspace` | `OutOfMemoryError: Java heap space` |
| 常见问题 | 动态生成大量类 | `String.intern()` 滥用 |

`String.intern()` 的坑值得单独说，因为它的行为在 JDK 7 变过：

```java
// JDK 6：intern 的字符串放进 PermGen，会 OOM: PermGen space
// JDK 7+：intern 的字符串放进堆，会 OOM: Java heap space（或撑大老年代）

// 危险用法：动态拼接后 intern，无限制增长
for (int i = 0; i < 100_000_000; i++) {
    String s = ("key-" + i).intern();   // 全部进常量池，永不释放
}
```

**什么时候用 intern 是正确的**：当你有一批**有限且重复率高**的字符串（比如省份名、状态枚举的字符串形式），intern 能省大量内存。当字符串是**无界的**（用户输入、ID 拼接），绝对不要 intern。

### 1.2.7 直接内存（Direct Memory）

不是 JVM 规范里的区域，但它是实际 OOM 的一大来源。

```java
// NIO 的直接缓冲区，分配在堆外
ByteBuffer buf = ByteBuffer.allocateDirect(1024 * 1024 * 100);   // 100MB
```

**为什么要有直接内存**：因为堆内数组的地址在 GC 时可能移动，而操作系统 / 网卡的 DMA 需要一个稳定地址。用直接内存可以避免"每次 IO 都拷贝一次"。

**它不受 `-Xmx` 管，但受 `-XX:MaxDirectMemorySize` 管**（默认等于 `-Xmx`，这是个陷阱——意味着你的进程内存可能是 `Xmx × 2`）。

```bash
# 显式设置，别用默认
-XX:MaxDirectMemorySize=512m
```

**满了报什么**：`java.lang.OutOfMemoryError: Direct buffer memory`

**怎么检查用了多少**：直接内存的使用量不会出现在 `GC.heap_info` 里。有两种办法：

```bash
# 方法一：NMT（需启动时开启）
-XX:NativeMemoryTracking=summary
jcmd <pid> VM.native_memory summary
# 找 "Internal" 或 "Other" 下的 Direct 部分

# 方法二：看 BufferPool 的 JMX 指标
# java.nio.BufferPool 的 MBean：direct 的 Count 和 MemoryUsed
jcmd <pid> PerfCounter.print | grep -i direct
```

**Netty 用户特别注意**：Netty 的 `PooledByteBufAllocator` 默认会缓存大量直接内存，且有自己的池化策略。`-XX:MaxDirectMemorySize` 设小了会频繁 `OutOfDirectMemoryError`，设大了又可能撑爆容器。Netty 的 `-Dio.netty.maxDirectMemory` 要和 JVM 的参数协调，第 13 章会专门讲。

## 1.3 一张完整的账本表

把上面六块合成一张表。**这张表比任何教材的文字描述都有用**，因为它把"报什么错"和"调什么参数"放在了一起。

| 区域 | 线程共享 | 由什么控制 | 满了报什么 | 默认值 | 能不能调大 |
|---|---|---|---|---|---|
| 堆 | 共享 | `-Xmx` / `MaxRAMPercentage` | `OOM: Java heap space` | 物理内存 1/4 | 能，但注意停顿 |
| 虚拟机栈 | 私有 | `-Xss` × 线程数 | `StackOverflowError` | 1MB | 能，但吃总内存 |
| 本地方法栈 | 私有 | 同栈（HotSpot 合并） | 同上 | 同上 | 同上 |
| 程序计数器 | 私有 | 固定 | 不会 OOM | — | — |
| 元空间 | 共享 | `-XX:MaxMetaspaceSize` | `OOM: Metaspace` | 无上限 | "调小"更重要 |
| 代码缓存 | 共享 | `-XX:ReservedCodeCacheSize` | **不报错，JIT 停摆** | 240MB | 应该调大 |
| 直接内存 | 共享 | `-XX:MaxDirectMemorySize` | `OOM: Direct buffer` | = `-Xmx` | 能 |
| 线程栈总量 | — | 线程数 × `-Xss` | `OOM: unable to create new native thread` | — | 减线程或减 Xss |
| JNI / 本地库 | 共享 | 不透明 | 进程被 OOMKilled | — | 只能改代码 |

**那个"代码缓存不报错"的格子是最危险的。** 其他所有区域满了都会抛异常，你能在日志里看到。代码缓存满了之后，JVM 打印一行 `CodeCache is full. Compiler has been disabled` 的日志（而且是 WARNING 级别，很多日志配置会过滤掉），然后**所有代码退化成解释执行**，性能掉 5–10 倍，但服务还在"正常运行"。

这就是为什么第 0 章说"三个数"里必须有代码缓存。

## 1.4 用 NMT 看清真正的内存账本

`jcmd GC.heap_info` 只告诉你堆。要看全貌，必须用 NMT（Native Memory Tracking）。

**开启方式（必须在启动时加，不能中途开）**：

```bash
java -XX:NativeMemoryTracking=summary -jar app.jar
# 详细模式（影响性能约 5-10%，只在排查时用）
java -XX:NativeMemoryTracking=detail -jar app.jar
```

**查看**：

```bash
jcmd <pid> VM.native_memory summary
```

输出长这样：

```text
Native Memory Tracking:

Total: reserved=8534212KB, committed=4102372KB
-                 Java Heap (reserved=4194304KB, committed=4194304KB)
                            (mmap: reserved=4194304KB, committed=4194304KB)

-                     Class (reserved=1204382KB, committed=104522KB)
                            (classes #18342)
                            (  instance classes #17201, array classes #1141)
                            (malloc=2566KB #48213)

-                    Thread (reserved=524288KB, committed=524288KB)
                            (thread #512)
                            (stack: reserved=522240KB, committed=522240KB)

-                      Code (reserved=262144KB, committed=98432KB)
                            (malloc=3288KB #18291)

-                        GC (reserved=198432KB, committed=198432KB)

-                  Compiler (reserved=1024KB, committed=1024KB)

-                  Internal (reserved=18432KB, committed=18432KB)
                            (malloc=18004KB #62104)
                            (mmap: reserved=428KB, committed=428KB)

-                     Other (reserved=524288KB, committed=524288KB)
                            (malloc=524288KB #1024)

-                     Symbol (reserved=18432KB, committed=18432KB)
```

**怎么读这个输出**，五个要点：

**第一，看 `committed` 不是 `reserved`。** `reserved` 是虚拟地址空间的预留（不代表真占了物理内存），`committed` 才是实际提交的。容器 OOM 看的是 committed 加起来的量级。

**第二，`Thread` 那一行最能吓人。** 512 个线程，栈占了 522MB。这在 8G 的容器里是 6.4%，而很多人根本没算过这笔账。

```text
栈占用 = 线程数 × Xss
512 × 1MB ≈ 512MB
```

如果你的应用有 2000 个线程（Tomcat 大线程池 + 各种业务线程池），光栈就 2GB。

**第三，`Class` 涨得快说明类加载有问题。**

```bash
# 连续两次采集，看 Class 的 committed 是否持续增长
jcmd <pid> VM.native_memory summary | grep -A2 "Class"
sleep 60
jcmd <pid> VM.native_memory summary | grep -A2 "Class"
```

如果 `committed` 持续上升、`classes #` 也上升，就是类加载泄漏。用 `jcmd GC.class_histogram` 找是哪个 ClassLoader 在涨。

**第四，`Other` 里藏着 DirectMemory 和 GC 的辅助结构。** 如果 `Other` 越来越大，检查：
- 是不是 Netty 的池化直接内存
- 是不是 NIO 的 `ByteBuffer.allocateDirect` 没用池
- 是不是压缩库（Snappy/LZ4/zstd）在分配本地缓冲

**第五，`GC` 那一项不可忽视。** G1 的卡表和记忆集要占堆的 2–5%，ZGC 的元数据占得更多（可能有堆的 10%+）。**大堆 + ZGC，GC 元数据本身就能吃掉几十 GB。**

::: do 动手试试
在你的机器上跑一个小程序，同时观察 NMT。

```bash
# 1. 写一个会创建线程的程序
cat > Threads.java <<'EOF'
import java.util.*;
public class Threads {
    public static void main(String[] a) throws Exception {
        List<Thread> ts = new ArrayList<>();
        for (int i = 0; i < 500; i++) {
            Thread t = new Thread(() -> {
                try { Thread.sleep(600_000); } catch (InterruptedException e) {}
            });
            t.start();
            ts.add(t);
        }
        Thread.sleep(600_000);
    }
}
EOF
javac Threads.java
java -XX:NativeMemoryTracking=summary Threads &
PID=$!
sleep 5

# 2. 看 Thread 那一行
jcmd $PID VM.native_memory summary | grep -A2 "Thread"

# 3. 看系统层面
ps -o pid,rss,vsz,nlwp -p $PID

# 4. 验证公式
jcmd $PID Thread.print | grep -c '^"'
```

你会看到 `Thread` 的 committed 约等于 `线程数 × 1MB`，而 RSS 里也包含了这部分。

**这就是为什么"1000 个线程的线程池"是一个危险设计**——不是因为它占 CPU，是因为它占内存，而且这部分内存不受 `-Xmx` 管。
:::

## 1.5 本章小结

| 问题 | 答案 |
|---|---|
| 一个 `new Object()` 的内存在哪 | 堆（对象本体）；引用在栈（如果在局部变量） |
| `-Xmx8g` 的进程实际占多少内存 | 远大于 8G：加元空间、代码缓存、直接内存、线程栈、GC 元数据 |
| 为什么类元数据不在堆里了 | JDK 8 移除永久代，改用本地内存的元空间 |
| `MetaspaceSize` 是什么 | 首次触发 Full GC 的阈值，不是初始大小 |
| 代码缓存满了会报错吗 | 不会。JIT 停摆，性能掉 5–10 倍，只有一行 WARNING |
| 直接内存的默认上限 | 等于 `-Xmx`（这是陷阱，会翻倍） |
| `StackOverflowError` 是什么 | 单线程栈帧超出 `-Xss`，不是内存不足 |
| 1000 个线程吃多少内存 | 至少 1GB 栈（1MB × 1000），且不受 `-Xmx` 管 |
| 要看全貌用什么 | `-XX:NativeMemoryTracking=summary` + `jcmd VM.native_memory summary` |

下一章进入对象的一生。同样是"new 一个对象"，但它在 Eden 分配、在 Survivor 区来回倒腾、被晋升到老年代、或者在栈上被消除——这四条路径的差别，决定了你的 GC 频率和停顿时间。
