<!-- part: 八、收尾 -->
# 第 18 章　速查表与实验

这一章是全书的两件工具：一张能贴在工位上的表，和八个能在单机上跑完的小程序。

表的作用不是替代理解，是**在你已经理解的前提下，省掉翻书的时间**。实验的作用更直接——JVM 的很多规律，"知道"和"见过"是两个层级。你读过十遍"TLAB 占 Eden 的 1%"，不如自己打一次 `-XX:+PrintTLAB` 看一眼。

## 18.1 内存账本速查

### 六大区域

| 区域 | 装什么 | 满了报什么 | 由什么控制 | 在堆里吗 |
|---|---|---|---|---|
| **堆**（Heap） | 对象实例、数组 | `Java heap space` | `-Xmx` / `-Xms` | 是 |
| **虚拟机栈** | 栈帧、局部变量、返回地址 | `StackOverflowError` | `-Xss`（每线程） | 否 |
| **本地方法栈** | native 方法的栈帧 | 同栈溢出 | 同 `-Xss` | 否 |
| **元空间**（Metaspace） | 类的元数据、方法字节码、常量池 | `Metaspace` | `-XX:MaxMetaspaceSize` | 否 |
| **压缩类空间** | `Klass` 结构（开压缩指针时） | `Compressed class space` | `-XX:CompressedClassSpaceSize` | 否 |
| **直接内存** | `ByteBuffer.allocateDirect`、NIO | `Direct buffer memory` | `-XX:MaxDirectMemorySize` | 否 |
| **代码缓存** | JIT 编译后的机器码 | 不报错，只有 WARNING | `-XX:ReservedCodeCacheSize` | 否 |
| **程序计数器** | 当前指令地址 | 不会溢出 | 无 | 否 |

### 三个容易记错的默认值

| 参数 | 默认值 | 容易错在哪 |
|---|---|---|
| `-Xmx` | 物理内存的 1/4 | 容器里曾长期按宿主机算（8u191 才修） |
| `MaxMetaspaceSize` | **无上限** | 以为有默认值，实际会一直涨到撞容器限制 |
| `MaxDirectMemorySize` | **等于 `-Xmx`** | 以为它很小，实际跟着堆一起翻倍 |
| `ReservedCodeCacheSize` | 240MB（分层编译） | ARM 上相当于 x86 的 170MB |
| `CompressedClassSpaceSize` | 1GB | 堆开到 32G 以上自动消失 |
| `MaxTenuringThreshold` | 15 | Mark Word 里只有 4 bit，改不了更大 |

### 一个 4G 容器的内存账（ch13）

```text
容器 limit                          4096 MB
├─ Java 堆                          2400 MB   (MaxRAMPercentage=60)
├─ Metaspace                         256 MB   (MaxMetaspaceSize)
├─ 压缩类空间                        128 MB   (在 Metaspace 之外还是之内？JDK 8+ 算在 Metaspace 之外的独立账)
├─ 代码缓存                          240 MB   (ReservedCodeCacheSize)
├─ 直接内存                          256 MB   (MaxDirectMemorySize)
├─ 线程栈                   500 线程 × 1M = 500 MB   (-Xss)
├─ GC 元数据                       ~150 MB   (RSet、卡表、标记位图)
├─ JVM 自身（解释器、stub 等）       ~100 MB
└─ 余量                              166 MB   ← 太薄，随时可能 OOMKilled
```

::: warn 小心踩坑
上面这张账单里最容易被算错的是**线程栈**。500 个线程 × 1MB = 500MB，这个数是**预留**（reserved）不是**提交**（committed）——所以你会看到 `VmSize` 很大而 `RSS` 不大。但内核在统计 cgroup 内存时，对栈的处理是按实际使用的页算的。所以线程数多不会立刻 OOM，但会在流量上来时突然 OOM。

**这也是为什么 `unable to create new native thread` 和 OOMKilled 经常同时出现在一个故障里。**
:::

## 18.2 参数速查（按用途）

### 容量

```bash
-Xms4g -Xmx4g                          # 固定堆，避免动态扩缩带来的停顿
-XX:MaxMetaspaceSize=256m              # 必须给上限，否则是 OOMKilled 的下限
-XX:CompressedClassSpaceSize=256m      # 大量动态类时才需要调
-XX:MaxDirectMemorySize=256m           # 容器里必设
-XX:ReservedCodeCacheSize=512m         # ARM 或动态类多时必设
-Xss512k                               # 容器里省内存，但注意深递归
-XX:MaxRAMPercentage=60                # 容器里替代 -Xmx
```

### GC 选择

```bash
-XX:+UseG1GC                           # 默认（JDK 9+），4G-32G 通用
-XX:+UseParallelGC                     # 批处理、追求吞吐
-XX:+UseZGC                            # >32G 且要求低延迟，JDK 15+ 生产可用
-XX:+UseSerialGC                       # <512M 容器、单核
```

### G1 调优

```bash
-XX:MaxGCPauseMillis=200               # 只是"意图"，不是保证
-XX:G1NewSizePercent=20                # 年轻代下限，默认 5 太小
-XX:G1MaxNewSizePercent=40
-XX:G1ReservePercent=20                # 默认 10，晋升多时加到 20
-XX:InitiatingHeapOccupancyPercent=30  # 默认 45，早一点开始并发标记
-XX:G1HeapRegionSize=8m                # 大对象多时显式指定
```

### 线程与编译

```bash
-XX:ParallelGCThreads=8                # = 8 + (n-8)*5/8，容器里必须显式设
-XX:ConcGCThreads=2                    # = ParallelGCThreads / 4
-XX:ActiveProcessorCount=4             # 强制 JVM 认为的核数
-XX:TieredStopAtLevel=1                # 短命进程（CLI 工具、FaaS）
-XX:CICompilerCount=2                   # 容器里少占线程
```

### 诊断（生产常开，开销可忽略）

```bash
-Xlog:gc*,gc+heap=info,gc+age=trace,safepoint=info:file=/var/log/java/gc-%p.log:time,uptime,level,tags:filecount=10,filesize=100m
-XX:+HeapDumpOnOutOfMemoryError
-XX:HeapDumpPath=/var/log/java/
-XX:ErrorFile=/var/log/java/hs_err_pid%p.log
```

### JDK 8 的等价写法

```bash
-XX:+PrintGCDetails -XX:+PrintGCDateStamps -XX:+PrintTenuringDistribution
-Xloggc:/var/log/java/gc-%p.log -XX:+UseGCLogFileRotation
-XX:NumberOfGCLogFiles=10 -XX:GCLogFileSize=100M
```

## 18.3 停顿量级速查

这是最有用的一张表：不看理论，看数量级。

| 堆大小 | YGC 停顿 | Full GC 停顿 | 建议 |
|---|---|---|---|
| 512M | 2-8ms | 100-300ms | 无所谓，什么收集器都行 |
| 2G | 5-20ms | 200-500ms | G1 或 Parallel |
| 4G | 10-40ms | 300-800ms | G1 |
| 8G | 20-80ms | 1-2s | G1（注意 Humongous） |
| 16G | 40-150ms | 2-4s | G1 或 ZGC |
| 32G | 80-300ms | 4-8s | ZGC |
| 128G | 200ms-1s | 30-60s | ZGC，别用 G1 |

判据：**一次 Full GC 的停顿大概是"活对象大小 / 每秒能处理的内存量"**。x86 上后者约 2-4 GB/s，所以 8G 活对象 ≈ 2-4 秒。这个公式能让你在没测之前就估出数量级。

::: tip 一句话记住
**Full GC 停顿 ≈ 活对象大小 ÷ 2~4 GB/s。** 记住这个，你就能立刻判断"我的 16G 堆 Full GC 只停 200ms"是不是在骗自己——那说明活对象只有几百兆，堆根本没被利用起来。
:::

## 18.4 诊断命令速查

```bash
# ---- 现场（都不重） ----
jcmd <pid> VM.flags                    # 完整启动参数
jcmd <pid> VM.system_properties        # 系统属性
jcmd <pid> GC.heap_info                # 各区域使用量
jcmd <pid> GC.class_histogram          # 类直方图（不触发 GC）
jcmd <pid> Thread.print                # 线程栈（短 STW）
jcmd <pid> Compiler.codecache          # 代码缓存用量
jcmd <pid> Compiler.queue              # 编译队列
jcmd <pid> VM.metaspace                # 按 ClassLoader 分组的元空间
jcmd <pid> VM.native_memory summary    # NMT（需启动时开）

# ---- GC 趋势 ----
jstat -gcutil <pid> 1000 10            # S0 S1 E O M CCS YGC YGCT FGC FGCT GCT
jstat -gc <pid> 1000 10                # 各区域容量与使用量（KB）
jstat -compiler <pid>                  # 编译统计
jstat -class <pid>                     # 类加载统计

# ---- JFR ----
jcmd <pid> JFR.start name=d settings=profile duration=120s filename=/tmp/d.jfr
jcmd <pid> JFR.dump name=d filename=/tmp/d2.jfr
jcmd <pid> JFR.stop name=d
jfr summary /tmp/d.jfr
jfr print --events jdk.ExecutionSample --stack-depth 20 /tmp/d.jfr

# ---- 堆转储 ----
jcmd <pid> GC.heap_dump /tmp/heap.hprof      # 首选
jmap -dump:format=b,file=/tmp/heap.hprof <pid>

# ---- 危险（会触发 Full GC） ----
jmap -histo:live <pid>                 # 绝对别在生产用，改用 jcmd GC.class_histogram
```

### JFR 热点的三条一行命令

```bash
# CPU 热点（按方法聚合）
jfr print --events jdk.ExecutionSample --stack-depth 1 /tmp/d.jfr | \
  grep "line:" | sed 's/.*at //' | sort | uniq -c | sort -rn | head -20

# 分配热点
jfr print --events jdk.ObjectAllocationSample --stack-depth 1 /tmp/d.jfr | \
  grep -E "objectClass|line:" | head -60

# 长停顿
jfr print --events jdk.GCPhasePause --stack-depth 0 /tmp/d.jfr | \
  grep -E "duration|name" | head -40
```

## 18.5 八个实验

每个实验都是单文件、单命令、几分钟内跑完。建议按顺序做，因为后面的会用到前面的观察。

### 实验 1：把堆压到溢出，看三种错误

```java
// Lab1.java
import java.util.*;

public class Lab1 {
    public static void main(String[] a) {
        String mode = a.length > 0 ? a[0] : "heap";
        switch (mode) {
            case "heap": {
                List<byte[]> l = new ArrayList<>();
                while (true) l.add(new byte[1024 * 1024]);
            }
            case "overhead": {
                // 活着但几乎全满：GC 反复跑却收不动
                List<byte[]> l = new ArrayList<>();
                for (int i = 0; i < 100000; i++) {
                    l.add(new byte[1024]);
                    if (i % 1000 == 0) System.out.println(i);
                }
                while (true) { if (l.size() > 0) l.remove(0); l.add(new byte[1024]); }
            }
            case "array": {
                int n = Integer.MAX_VALUE - 1;
                byte[] b = new byte[n];       // Requested array size exceeds VM limit
            }
        }
    }
}
```

```bash
javac Lab1.java
java -Xmx64m -cp . Lab1 heap       # Java heap space
java -Xmx16m -cp . Lab1 overhead   # GC overhead limit exceeded
java -Xmx64m -cp . Lab1 array      # Requested array size exceeds VM limit
```

**观察点**：第三种在分配之前就报错，日志里**没有任何 GC 活动**。这是它和前面两种最直观的区别。

### 实验 2：元空间与 ClassLoader 泄漏

```java
// Lab2.java
import java.net.*;
import java.nio.file.*;

public class Lab2 {
    public static void main(String[] a) throws Exception {
        Path p = Paths.get(".");
        for (int i = 0; i < 100000; i++) {
            URLClassLoader cl = new URLClassLoader(
                new URL[]{ p.toUri().toURL() }, null);
            cl.loadClass("Lab2");
            if (i % 1000 == 0) System.out.println("loaders: " + i);
            // cl 没有被关闭，也没有被回收
        }
    }
}
```

```bash
java -XX:MaxMetaspaceSize=64m -cp . Lab2
# 报 java.lang.OutOfMemoryError: Metaspace

# 跑的时候另开一个窗口看
jcmd <pid> VM.metaspace | grep -c "ClassLoader"
```

**观察点**：`jcmd VM.metaspace` 里 ClassLoader 的数量一直在涨。这是"类加载器泄漏"最直观的形态——不是类多，是装载类的容器多。

### 实验 3：线程栈溢出 vs 线程数溢出

```java
// Lab3.java
public class Lab3 {
    static int depth = 0;
    static void rec() { depth++; rec(); }
    public static void main(String[] a) throws Exception {
        if (a[0].equals("stack")) {
            try { rec(); } catch (StackOverflowError e) {
                System.out.println("depth = " + depth);
            }
        } else {
            for (int i = 0; ; i++) {
                new Thread(() -> {
                    try { Thread.sleep(600000); } catch (Exception ignored) {}
                }).start();
                if (i % 200 == 0) System.out.println("threads: " + i);
            }
        }
    }
}
```

```bash
java -Xss256k -cp . Lab3 stack    # 看 depth，256k 约 1000-2000 层
java -Xss1m   -cp . Lab3 stack    # 约 5000-10000 层
java -Xss2m   -cp . Lab3 threads  # 几十秒后 unable to create new native thread
```

**观察点**：`-Xss` 翻四倍，深度大约翻四倍。第二条命令能撑到的线程数明显少于第一条——**每个线程的栈大小直接决定进程能开多少线程**。

这个实验还有一个变体，值得单独跑一次：在容器里跑 `Lab3 threads`。

```bash
docker run --rm -m 1g --pids-limit 100 \
    -v $PWD:/app -w /app openjdk:17-slim \
    java -Xss512k -cp . Lab3 threads
```

它会在 100 个线程左右停下，报的却是 `unable to create new native thread`——而内存还剩 800M。这就是 ch6 反复强调的那件事：**这个错误的默认答案是"进程数上限"，不是"内存"**。`--pids-limit` 就是 cgroup 的 `pids.max`，`ulimit -u` 是另一层，systemd 的 `LimitNPROC` 是第三层。三层任何一层撞了，报错文字完全一样。

### 实验 4：TLAB 与分配速率

```java
// Lab4.java
public class Lab4 {
    public static void main(String[] a) {
        long t = System.nanoTime();
        long n = 0;
        for (int i = 0; i < 50_000_000; i++) {
            Object o = new Object();     // 会被标量替换掉
            n += o.hashCode();
        }
        System.out.printf("%d ops in %d ms%n", n, (System.nanoTime()-t)/1_000_000);
    }
}
```

```bash
java -XX:+UnlockDiagnosticVMOptions -XX:+PrintTLAB -cp . Lab4 2>&1 | grep -i tlab | head
java -Xint -cp . Lab4          # 纯解释，慢几十倍
java -cp . Lab4                # JIT 之后
```

**观察点**：`PrintTLAB` 的输出里能看到 `desired_size` 和 `slow allocs`。如果 `slow allocs` 占比高，说明 TLAB 太小（对象太大或者分配太碎）。

### 实验 5：逃逸分析与标量替换

```java
// Lab5.java
public class Lab5 {
    static long sum;
    static void work() {
        for (int i = 0; i < 10_000_000; i++) {
            Point p = new Point(i, i + 1);      // 不逃逸
            sum += p.x + p.y;
        }
    }
    static class Point { int x, y; Point(int x, int y){this.x=x;this.y=y;} }

    public static void main(String[] a) {
        for (int r = 0; r < 5; r++) {
            long t = System.nanoTime();
            work();
            System.out.printf("round %d: %d ms%n", r, (System.nanoTime()-t)/1_000_000);
        }
    }
}
```

```bash
java -cp . Lab5
java -XX:-DoEscapeAnalysis -cp . Lab5
java -XX:+PrintEscapeAnalysis -XX:+UnlockDiagnosticVMOptions -cp . Lab5 2>&1 | grep -i point | head
```

**观察点**：关掉逃逸分析之后，同样的循环多出几倍的 GC。`PrintEscapeAnalysis` 会明确打印 `Point is scalar-replaceable`。

### 实验 6：GC 日志里的存活率

```java
// Lab6.java
import java.util.*;

public class Lab6 {
    static Map<Integer, byte[]> cache = new HashMap<>();
    public static void main(String[] a) throws Exception {
        int keep = Integer.parseInt(a[0]);   // 每轮保留多少对象
        for (int r = 0; ; r++) {
            for (int i = 0; i < 100_000; i++) {
                byte[] b = new byte[128];
                if (i < keep) cache.put(r * 100_000 + i, b);
            }
            if (r % 20 == 0) System.out.println("round " + r + " cache=" + cache.size());
        }
    }
}
```

```bash
# keep=1000：存活率低；keep=90000：存活率高
java -Xmx256m -Xlog:gc+age=trace -cp . Lab6 1000 2>&1 | head -40
java -Xmx256m -Xlog:gc+age=trace -cp . Lab6 90000 2>&1 | head -40
```

**观察点**：`-Xlog:gc+age=trace` 会打印每个年龄层的对象数量。存活率高的时候，你会看到对象迅速从 age 1 爬到 age 15 然后晋升。这就是 ch2 讲的"晋升"和 ch8 讲的"动态年龄判定"。

### 实验 7：伪共享的实测

```java
// Lab7.java
public class Lab7 {
    static class Padded {
        volatile long a;
        long p1,p2,p3,p4,p5,p6,p7;   // 56 字节填充
        volatile long b;
    }
    static class Packed {
        volatile long a;
        volatile long b;              // 同一个 64 字节缓存行
    }
    static Padded pad = new Padded();
    static Packed pack = new Packed();

    public static void main(String[] args) throws Exception {
        for (int round = 0; round < 3; round++) {
            System.out.println("packed: " + run(false) + " ms");
            System.out.println("padded: " + run(true) + " ms");
        }
    }

    static long run(boolean usePadded) throws Exception {
        final int N = 100_000_000;
        long t = System.nanoTime();
        Thread t1 = new Thread(() -> {
            for (int i = 0; i < N; i++) { if (usePadded) pad.a++; else pack.a++; }
        });
        Thread t2 = new Thread(() -> {
            for (int i = 0; i < N; i++) { if (usePadded) pad.b++; else pack.b++; }
        });
        t1.start(); t2.start(); t1.join(); t2.join();
        return (System.nanoTime() - t) / 1_000_000;
    }
}
```

```bash
java -cp . Lab7
# 典型输出：packed 明显慢于 padded（2-4 倍）
```

**观察点**：两个线程改两个不同的变量，理论上应该并行加速，实际反而比单线程还慢——因为两个 `volatile long` 落在同一个 64 字节缓存行里，每次写都要让对方的缓存行失效。

### 实验 8：代码缓存打满

```java
// Lab8.java
import java.lang.reflect.*;

public class Lab8 {
    public static void main(String[] a) throws Exception {
        int n = 0;
        while (true) {
            // 每次生成新类：CGLIB 之外最便宜的动态类方式
            Class<?> c = Class.forName("Lab8$Gen" + (n++));
            c.getDeclaredConstructor().newInstance();
            if (n % 1000 == 0) System.out.println("classes: " + n);
        }
    }
}
```

这个实验需要先生成大量类，比较麻烦。更简单的替代：用 `-XX:ReservedCodeCacheSize=2m` 把一个正常应用压到爆。

```bash
# 用前面的 Lab5，把代码缓存压到极小
java -XX:ReservedCodeCacheSize=2m -cp . Lab5
# 输出：
# Java HotSpot(TM) 64-Bit Server VM warning: CodeCache is full. Compiler has been disabled.
# 然后观察 round N 的耗时是否跳变
```

**观察点**：最后几轮耗时突然变长（5-10 倍）。这就是静默退化的样子——**没有任何异常，只有数字变了**。

::: do 动手试试
八个实验里，最值得做的是**实验 7（伪共享）和实验 8（代码缓存）**。

前者让你对"缓存行"从概念变成手感——你会亲眼看到两个毫不相干的变量互相拖慢两倍。后者让你对"静默退化"有身体记忆——你会看到程序没有任何错误，只是慢了三倍。

这两个都是本书反复强调的主题：**JVM 里最要命的问题，往往不报警。**
:::

## 18.6 一套完整的生产参数模板

把前面所有章节的结论落成一份可直接复制的配置。三个场景，按你的实际形态选一个。

### 场景 A：普通微服务（4G 容器，G1）

```bash
# 内存
-XX:MaxRAMPercentage=60
-XX:InitialRAMPercentage=60
-XX:MaxMetaspaceSize=256m
-XX:MaxDirectMemorySize=256m
-XX:ReservedCodeCacheSize=240m
-Xss512k

# GC
-XX:+UseG1GC
-XX:MaxGCPauseMillis=200
-XX:G1NewSizePercent=20
-XX:G1MaxNewSizePercent=40
-XX:G1ReservePercent=15
-XX:InitiatingHeapOccupancyPercent=40

# 线程与编译（容器里必须显式）
-XX:ActiveProcessorCount=4
-XX:ParallelGCThreads=4
-XX:ConcGCThreads=1
-XX:CICompilerCount=2

# 行为
-XX:+ExitOnOutOfMemoryError
-XX:+HeapDumpOnOutOfMemoryError
-XX:HeapDumpPath=/var/log/java/
-XX:ErrorFile=/var/log/java/hs_err_pid%p.log

# 诊断（常开）
-Xlog:gc*,gc+heap=info,gc+age=trace:file=/var/log/java/gc-%p.log:time,uptime,level,tags:filecount=5,filesize=50m
```

为什么 `MaxRAMPercentage=60` 而不是 70：剩下 40% 要装元空间、代码缓存、直接内存、线程栈、GC 元数据和 JVM 自身。ch13 那张账单算过，500 线程的应用光栈就是 500M。**如果你的应用线程数少于 200，可以提到 70。**

### 场景 B：大堆低延迟（32G+，ZGC）

```bash
-XX:+UseZGC
-Xms32g -Xmx32g                    # 大堆必须固定，避免动态扩缩
-XX:MaxMetaspaceSize=512m
-XX:MaxDirectMemorySize=1g
-XX:ReservedCodeCacheSize=512m
-Xss1m

-XX:+UseLargePages                 # ZGC 对 TLB 敏感，这一条很关键
-XX:+AlwaysPreTouch                # 启动时把页都摸一遍，避免运行期缺页
-XX:ConcGCThreads=4

-XX:+ZUncommit                     # 空闲时把内存还给 OS（JDK 15+）
-XX:ZUncommitDelay=300

-XX:+ExitOnOutOfMemoryError
-XX:+HeapDumpOnOutOfMemoryError
-XX:HeapDumpPath=/var/log/java/
-Xlog:gc*:file=/var/log/java/gc-%p.log:time,uptime,level,tags:filecount=5,filesize=100m
```

注意 `AlwaysPreTouch` 和容器内存的关系：它会在启动时把 `-Xmx` 全部提交，所以**容器 limit 必须真的有那么大**，不能靠超卖。在超卖的节点上开 `AlwaysPreTouch`，等于主动申请被驱逐。

### 场景 C：短命进程（CLI 工具、FaaS、批处理）

```bash
-XX:TieredStopAtLevel=1            # 只用 C1，省掉 C2 的编译开销
-XX:+UseSerialGC                   # 进程活不到几次 GC
-Xshare:auto                       # 共享类数据，加快启动
-XX:ReservedCodeCacheSize=128m     # C1 的代码小很多
-Xmx512m
-XX:-UsePerfData                   # 少写几个文件
```

短命进程的优化目标是**启动时间**，不是吞吐。分层编译在启动阶段完全是负担：C2 编译一个方法要几百毫秒，而进程可能总共只活两秒。

### 三个模板的共性

| 配置 | 为什么三个场景都有 |
|---|---|
| `MaxMetaspaceSize` | 不给上限等于把 OOMKilled 的可能性留给未来 |
| `ExitOnOutOfMemoryError` | 抛了 OOM 之后进程状态不可信，早死早重启 |
| `HeapDumpOnOutOfMemoryError` | 出事时的唯一现场，且开销为零（不触发就不写） |
| `ErrorFile` | 容器里默认路径是工作目录，重启就丢 |
| GC 日志 | 事后复盘的全部依据；没有它，ch12 那种分析根本做不了 |

这五项的成本接近零，收益是"出事后有东西可查"。**如果只从这一章带走一样东西，就带走这五项。**

## 18.7 一份上线前的检查清单

参数配好了不等于没问题。下面这份清单，按顺序过一遍，能拦掉大部分"上线三天后炸"的情况。

```text
【内存账】
□ 容器 limit 明确（不是靠宿主机内存）
□ 堆 + 元空间 + 代码缓存 + 直接内存 + 线程栈 < limit × 0.9
□ MaxMetaspaceSize 已设
□ MaxDirectMemorySize 已设（用了 Netty/NIO 必设）
□ 线程数上限估算过（最大并发 × 每请求线程）

【容器感知】
□ JDK 版本 ≥ 8u191（否则读不到 cgroup 限制）
□ 用 -XX:+PrintFlagsFinal 确认 MaxHeapSize 是容器值不是宿主机值
□ ActiveProcessorCount / ParallelGCThreads 与 CPU limit 匹配
□ requests == limits（Guaranteed QoS，避免被驱逐）

【收集器】
□ 收集器与堆大小匹配（<4G 可 G1，>32G 考虑 ZGC）
□ MaxGCPauseMillis 与实际测得的停顿对比过
□ 大对象（>Region/2）是否存在，是否考虑过 Humongous

【诊断】
□ GC 日志开启且路径可写（容器里 /var/log/java 要存在）
□ HeapDumpPath 有足够空间（至少 2× 堆大小）
□ 日志目录挂成 volume（否则重启丢失）
□ JFR 可以在不重启的情况下启动（测过命令）

【验证】
□ 压测跑过，且跑够 30 分钟（覆盖 JIT 预热）
□ 压测时观察过 Full GC 次数（应为 0）
□ 容器内存峰值留了 20% 余量
□ 模拟过 OOM（`-Xmx` 临时调小），确认 dump 能落盘
```

最后一项最容易被跳过，也最有价值：**在测试环境故意制造一次 OOM，确认堆转储能真的写出来。** 很多人是在生产出事时才发现 `HeapDumpPath` 不存在、或者磁盘不够、或者容器里的路径是只读的。

## 18.8 全书回顾


十九个章节，如果要压成五条，是这五条：

**第一条：内存有六个池子，不是一个。** 堆、元空间、压缩类空间、直接内存、代码缓存、原生内存。每个有独立的参数、独立的错误、独立的诊断命令。把它们混成一个"内存"，是排查效率最低的做法。

**第二条：大部分 OOM 的根因在代码里，不在参数里。** 无界缓存、类加载器泄漏、没 release 的 buffer、没 shutdown 的线程池。参数只能推迟它们的爆发，不能消除。

**第三条：GC 的代价是"活着的对象"，不是"分配的对象"。** 所以优化 GC 的方向永远是两条：让对象早点死（缩短作用域），或者让对象少一点（减小体积、去掉不必要的持有）。分配速率高但存活率低，是最好的情况——只需加大 Eden。

**第四条：JIT 是乐观的，所以它会错。** 内联、去虚化、逃逸分析、偏向锁，全都是基于"大概率成立"的假设。逆优化（deoptimization）不是 bug，是设计的容错。理解了这一点，你就不会在 "`-XX:+PrintCompilation` 里看到 made not entrant" 时惊慌。

**第五条：容器改变了所有默认值。** `-Xmx` 不再是物理内存的 1/4，而是 cgroup 限制的 1/4；`ParallelGCThreads` 不再是核数相关；`MaxRAMPercentage` 变成主参数；OOMKilled 变成最常见的"内存问题"。**2010 年代的 JVM 经验，在容器里有一半是错的。**

最后一句，也是全书最想说的一句：

> **JVM 调优的绝大部分工作，不是"让虚拟机跑得更快"，而是"让虚拟机里跑的东西更合理"。**
>
> 你调的不是参数，是代码。
