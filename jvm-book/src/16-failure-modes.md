<!-- part: 六、诊断 -->
# 第 16 章　故障模式图鉴：12 种 OOM 与它们的根因

排查一个 JVM 故障，起点几乎从来不是"我怀疑是内存泄漏"，而是一行日志。你能拿到的第一手信息，就是那句 `java.lang.OutOfMemoryError: ...` 后面跟着的那半句话。而那半句话已经把范围缩小到了三五个可能。

这一章按**你看到的错误字符串**来组织，不按机制组织。每一种都给出：报错原文、一句话根因、三条定位命令、治标与治本的修法、以及对应到前面哪一章。你可以把它当字典查，也可以通读一遍——通读的价值在于，你会知道哪些错误看起来像同一个病，其实是三种完全不同的病。

::: tip 一句话记住
`OutOfMemoryError` 不是"内存不够"，它是"某个特定的池子满了"。池子有六个：堆、元空间、压缩类空间、直接内存、代码缓存、原生内存（线程栈和第三方库）。**先看冒号后面那半句，再决定查哪个池子。**
:::

## 16.1 先做一张速查表

十二种错误，按"发生在哪个池子"归类：

| 报错关键字 | 池子 | 一句话根因 | 章节 |
|---|---|---|---|
| `Java heap space` | 堆 | 对象活着太多，或一次要的太多 | ch2 ch3 |
| `GC overhead limit exceeded` | 堆 | 太满了，GC 反复跑却收不回来 | ch8 |
| `Requested array size exceeds VM limit` | 堆 | 数组长度超过 `Integer.MAX_VALUE - 2` | ch2 |
| `Metaspace` | 元空间 | 类加载器或动态类不断累积 | ch4 |
| `Compressed class space` | 压缩类空间 | 类太多，1G 上限撞了 | ch1 ch4 |
| `Direct buffer memory` | 直接内存 | NIO/Netty 的堆外缓冲没释放 | ch1 |
| `unable to create new native thread` | 原生内存 | 线程数撞了 OS 或 cgroup 上限 | ch6 |
| `unable to create new native thread`（native 栈） | 原生内存 | `-Xss` 太大，地址空间不够 | ch6 |
| `CodeCache is full`（是 WARNING 不是异常） | 代码缓存 | JIT 编译产物把缓存塞满了 | ch5 |
| `Out of memory: Killed process`（dmesg） | 全部 | cgroup 内存超了，内核杀进程 | ch13 |
| `Internal Error`（`hs_err_pid*.log`） | JVM 自身 | JIT bug / 字节码 / native 库 | ch5 ch15 |
| `OutOfMemoryError` 无后缀（native library） | 原生内存 | 第三方 native 库自己的 malloc 失败 | ch1 |

先记住一件事：**十二种里只有三种和"堆调大一点"有关**。剩下的调堆只会让问题来得更晚、更难看。

## 16.2 java.lang.OutOfMemoryError: Java heap space

最经典的一种。堆里装不下了。

但"装不下"有两个完全不同的意思，必须分开：

**第一种：一次就要一大块。** 一个 `new byte[800 * 1024 * 1024]`，堆里明明还有 3G 空闲，但因为没找到连续 800MB，报错。这种在日志里的特征是——**报错前后的 GC 日志里，堆的使用率并不高**。

```bash
# 从错误栈里找"要多大"
grep -A5 "Java heap space" app.log | head -20
# 常见形态：java.lang.OutOfMemoryError: Java heap space
#   at java.util.Arrays.copyOf(Arrays.java:3332)
#   at com.xxx.report.ExcelExporter.buildSheet(ExcelExporter.java:88)
```

`Arrays.copyOf` 出现得极频繁，因为它就是"要一块更大的"。看到它，去栈的下一行找业务代码。

**第二种：攒着不撒手。** 对象一个个进来，谁都不释放，堆慢慢爬满。特征是**堆使用率在报错前已经贴着上限很久**，Old Gen 高位横盘，Full GC 频繁但几乎不回收。

```bash
# 看趋势：报错前 30 分钟的堆占用
jstat -gcutil <pid> 5000 30 2>&1 | awk '{print $3, $4, $8}'
# 输出第三列就是 O（老年代百分比）。如果长期 95% 以上且 Full GC 后不降 → 泄漏
```

`jstat -gcutil` 的列依次是 `S0 S1 E O M CCS YGC YGCT FGC FGCT GCT`，第 4 列是 O。判据很干脆：**连续三次 Full GC 之后 O 不降，就是泄漏，不是"堆不够"**。

定位到具体是什么泄漏，用 JFR 的 `OldObjectSample`（它在 ch15 讲过），或者堆转储加 MAT 的"Path to GC Roots，排除弱引用"。

治标和治本要分清：

- **治标**：`-Xmx` 调大。这只买到时间，且买多少要看老年代增长速率——如果一天涨 300MB，加 2G 就是买到六天。
- **治本**：把那个容器找出来。堆 `Java heap space` 而根因是"一个没设上限的 `HashMap` 缓存"的概率，远高于"堆真的不够"。

::: warn 小心踩坑
`-Xmx` 调大有一半概率会让故障从"抛异常"变成"进程被内核杀"。因为堆变大之后，GC 单次停顿变长（ch8 的停顿量级表），而容器内存上限没变——原来还能抛个异常给你处理，现在直接 OOMKilled，一条业务日志都没有。**在容器里，调大堆之前先看 ch13 的那张 30% 账单。**
:::

## 16.3 java.lang.OutOfMemoryError: GC overhead limit exceeded

```text
java.lang.OutOfMemoryError: GC overhead limit exceeded
```

这句的意思是：**GC 花掉了超过 98% 的时间，却只回收了不到 2% 的堆**。JVM 连续 5 次（`GCTimeLimit=98`、`GCHeapFreeLimit=2`）判定"再跑下去也没意义"，于是放弃。

所以它不是"堆不够"的另一种说法，它是**"这个堆已经没救了"的判决书**。你在它之前看到的那些 Full GC，其实全都在做无用功。

```bash
# 确认判决是否成立：看 GCT 占运行时间的比例
jstat -gcutil <pid> 1000 10
# GCT 列。如果 GCT / 运行时长 > 0.98，判决成立
```

这种情况下继续挖的路径和 `Java heap space` 完全一样（都是堆满），区别只在**紧急程度**：`GC overhead limit exceeded` 意味着进程实际上已经不可用了——95% 以上的 CPU 在跑 GC，业务线程基本没机会执行。

有一个很不好的"优化"要专门提一下：`-XX:-UseGCOverheadLimit`。关掉这个检查，错误信息会从"GC overhead limit exceeded"变成"Java heap space"，其他什么都不变，只是你晚几分钟看到错误。**它唯一合理的使用场景是做现场取证**——你需要进程再活一会儿，好抓堆转储。

::: note 补充说明
还有一句长得很像的 `java.lang.OutOfMemoryError: GC overhead limit exceeded` 在 G1 上偶尔会和 `to-space exhausted` 一起出现。后者的根因是**晋升太快、Survivor 区挤爆**（ch10 讲过），不是老年代满。看到 `to-space exhausted` 优先调 `G1ReservePercent` 和 `G1NewSizePercent`，而不是加堆。
:::

## 16.4 java.lang.OutOfMemoryError: Requested array size exceeds VM limit

```text
java.lang.OutOfMemoryError: Requested array size exceeds VM limit
```

这个错误出现频率不高，但它的含义非常精确，而且和前面两种没有关系：**你要的数组长度超过了 `Integer.MAX_VALUE - 2`（2,147,483,645）**。JVM 直接拒绝，连尝试分配都不做。

为什么是 `-2` 而不是 `-1`：数组对象头要占一部分，某些实现还要对齐。总之超过这个数，JVM 认为没法表达，直接抛。

它只会在三种场景下真实发生：

1. **把文件整个读进内存**：`Files.readAllBytes()` 一个 3GB 的文件，或者 `Files.readAllLines()`。
2. **把 `List` 转数组**：`list.toArray()` 一个超大的集合。
3. **算错了长度**：`new byte[count * size]`，其中 `count` 或 `size` 是 `int`，乘法溢出了——这个最阴险，因为溢出之后长度可能变成负数或很小的数，报的错可能不是这个，而是 `NegativeArraySizeException` 或者更远的 `IndexOutOfBoundsException`。

```bash
# 找到到底是谁要这么大的数组
grep -B2 -A10 "Requested array size" app.log | head -40
```

栈里出现 `copyOf`、`toArray`、`readAllBytes`、`ByteArrayOutputStream.toByteArray()`（这个会 `copyOf` 一份，等于要两倍），基本就锁定了。

修法：**不要试图分配超过 2G 的单个数组**。改成流式处理，或者分块。

```java
// 错：一次性读进来
byte[] all = Files.readAllBytes(Paths.get("big.zip"));

// 对：分块
try (InputStream in = Files.newInputStream(Paths.get("big.zip"))) {
    byte[] buf = new byte[64 * 1024];
    int n;
    while ((n = in.read(buf)) > 0) {
        process(buf, n);
    }
}
```

顺带一句：即使没撞到 `Integer.MAX_VALUE`，一个 1.5G 的数组在 G1 里也是 Humongous 对象（ch10），需要连续 Region，极易触发 `to-space exhausted`。**超过 Region 一半的数组，本身就是个坏主意。**

## 16.5 java.lang.OutOfMemoryError: Metaspace

```text
java.lang.OutOfMemoryError: Metaspace
```

元空间装的是类的元数据。它会是**原生内存**，不是堆。所以 `jmap -heap` 看不到它，`-Xmx` 也管不了它。

它满了只有两种原因：

**原因一：类加载器泄漏。** 一个 ClassLoader 被别的东西引用着，它加载过的所有类、静态变量、以及静态变量指向的整个对象图，全都活不下来也死不掉。这是容器里最常见的一种——热部署、插件化、脚本引擎（Groovy/Nashorn）、以及每次请求都 `new URLClassLoader`。

**原因二：动态生成类太多。** 反射（`DelegatingClassLoader` 膨胀，ch4 讲过）、动态代理（`Proxy.newProxyInstance` 每次生成新类）、CGLIB、Lambda 的 `LambdaMetafactory`（其实是隐藏类，会回收）、以及 JDK 8 的 `sun.misc.Unsafe.defineClass`。

区分这两种，用一条命令：

```bash
jcmd <pid> VM.metaspace
```

输出里有按 ClassLoader 分组的信息。看 `Number of classes` 那一列，正常应用几千个。如果看到某个 loader 有几万个类，或者 loader 的数量在 `1000+`，那是原因一；如果总类数很大但 loader 数量正常，那是原因二。

```text
# 简化输出示例
ClassLoader  <boot>                    classes: 1892   chunks: 214   ...
ClassLoader  jdk.internal.loader.ClassLoaders$AppClassLoader@5c647e05
                                       classes: 8734   chunks: 1203  ...
ClassLoader  com.xxx.script.ScriptClassLoader@3f102e87
                                       classes: 41209  chunks: 6832  ...   ← 这只不对
```

还有一个更直接的信号：`jcmd <pid> GC.class_load` 或者 `VM.classloader_stats`。

治标：`-XX:MaxMetaspaceSize=512m`（不给上限的话它会一直向 OS 要，最后撞容器内存被 OOMKilled，比抛异常更难查）。给了上限，至少能在 512m 的时候抛出一个明确的 `Metaspace` 错误。

治本：找出那个 subclass loader 的引用链。`VM.metaspace` 的输出里有 `Classes` 明细，MAT 里看 `ClassLoader` 对象的 incoming references。ch4 列过八个隐形引用源，从"监听器"和"ThreadLocal"开始查，命中率最高。

::: warn 小心踩坑
`-XX:MetaspaceSize` 和 `-XX:MaxMetaspaceSize` 不是一对"初始值/最大值"。`MaxMetaspaceSize` 是硬上限（默认无上限）；`MetaspaceSize` 是**第一次触发 Full GC 的阈值**（默认约 21MB，动态调整）。把 `MetaspaceSize` 设成 `MaxMetaspaceSize` 的一半，效果是启动期莫名其妙来两次 Full GC。这俩只该改 `Max`。
:::

## 16.6 java.lang.OutOfMemoryError: Compressed class space

```text
java.lang.OutOfMemoryError: Compressed class space
```

它和 `Metaspace` 长得像，但是两个不同的池子。之所以分开：开启压缩类指针（`-XX:+UseCompressedClassPointers`，堆小于 32G 时默认开）后，每个类的 `Klass` 结构必须放在一段**连续、且不超过 4G 的地址空间**里，而实际默认只给 **1G**（`CompressedClassSpaceSize`）。

所以这个错误的意思是：**类没多到撑爆元空间，但类的"骨架"那部分撑爆了 1G。**

这几乎总是动态类太多：大量 CGLIB 代理、大量 `Proxy`、大量 JSP 编译产物、Groovy 脚本。少数情况是历史包袱——一个跑了三个月没重启的老应用，累积了三十万个类。

```bash
# 看 CCS 用量
jstat -gcutil <pid>        # CCS 列
jcmd <pid> GC.heap_info     # 也会有 metaspace 那一段
```

治标有两招，选一个：

```bash
# 招一：把 CCS 调大（需要堆小于 32G，关掉压缩指针就失去意义了）
-XX:CompressedClassSpaceSize=2g

# 招二：堆开到 32G 以上，压缩指针自动关闭，就没有这个池子了
-Xmx40g     # 但这会失去压缩 oops 的收益，对象变大 10-20%
```

招二通常是错的——为了省一个 1G 的池子，把整个堆的对象都放大。**先查类为什么这么多。**

::: note 补充说明
镜像里做构建（比如在容器里跑 `javac`、跑 JSP 预编译、跑大量反射扫描）时，CCS 会短时间暴涨。如果一个任务是"扫描所有 jar 找注解"，它可能在五分钟内加载十万个类。给它单独设 `-XX:CompressedClassSpaceSize=512m` 并且**跑完就退出**，不要和长驻进程共用一套参数。
:::

## 16.7 java.lang.OutOfMemoryError: Direct buffer memory

```text
java.lang.OutOfMemoryError: Direct buffer memory
```

直接内存（`ByteBuffer.allocateDirect()`）不在堆里，只受 `-XX:MaxDirectMemorySize` 限制，**而它默认等于 `-Xmx`**。这是 ch1 提过的那个陷阱：一个 `-Xmx4g` 的进程，堆能吃到 4G，直接内存还能再吃 4G，加上元空间、代码缓存、线程栈，进程实际可能到 10G。

报这个错，说明直接内存的账记满了（`Bits.reserveMemory` 里的计数器到顶了）。

谁在用它？按出现频率排：

1. **Netty**（`PooledByteBufAllocator` / `UnpooledByteBufAllocator`），它的池化分配器有 `maxCapacity` 逻辑，但 `ByteBuf` 不 `release()` 就会漏。
2. **NIO 的 `FileChannel.map()`**——内存映射文件也记在这本账上。
3. **JDBC 驱动的某些路径**，尤其是 Oracle 的 `DirectByteBuffer` 用法。
4. 自己写的 `allocateDirect`。

```bash
# 直接内存现在用了多少
jcmd <pid> VM.native_memory summary | grep -A3 "Other"   # 需要启动时开 NMT
# 或者看重定向的 buffer pool
jcmd <pid> VM.info
```

更靠得住的是开 NMT：启动加 `-XX:NativeMemoryTracking=summary`（**只能启动时加，不能动态开**），然后 `jcmd <pid> VM.native_memory summary`，看 `Other` 那一行——直接内存会算在里面。

定位泄漏点，最强的工具是 Netty 自己的泄漏检测：

```bash
-Dio.netty.leakDetection.level=paranoid
```

它在 `ByteBuf` 被 GC 时打印分配时的栈。`paranoid` 级别对每个 buffer 都采样，开销大，只在排查时开；生产用 `simple`（默认，采样 1%）。

治标：

```bash
-XX:MaxDirectMemorySize=512m
```

设了上限，至少错误来得早、来得明确，而且 `-Xmx` 调大不会连带把直接内存也放大。**这一条在容器里几乎必设**，因为不设的话，`-Xmx` 一变，进程总内存翻倍涨。

治本：找到没 `release()` 的那个 `ByteBuf`。Netty 的规矩是"谁 `read` 谁 `release`"，`SimpleChannelInboundHandler` 自动 `release`，但如果手动 `channelRead` 又把 `msg` 传出去给了别处，就必须自己管。

::: warn 小心踩坑
`ByteBuffer.allocateDirect()` 分配的 buffer 在 GC 时由 `Cleaner`（ch3 讲的虚引用）回收，**不是立即释放**。所以在压力测试里，你看到直接内存涨了但没报错，可能只是还没 GC。用 `-XX:+DisableExplicitGC` 关掉 `System.gc()` 之后，这个问题会更明显——很多框架靠 `System.gc()` 来"催"直接内存回收，关了之后直接内存只增不减。Netty 的 `-Dio.netty.maxDirectMemory=0` 就是禁用堆外池化的开关，可以应急。
:::

## 16.8 java.lang.OutOfMemoryError: unable to create new native thread

见得多，但理解对的人少。**它和内存几乎没关系**，只是错误的名字里带 OOM 而已。

真正的原因按出现概率排（ch6 讲过完整版）：

| 概率 | 原因 | 验证 |
|---|---|---|
| 最高 | `ulimit -u`（进程数上限） | `ulimit -u`，`cat /proc/<pid>/limits \| grep processes` |
| 高 | systemd 服务没配 `LimitNPROC` | `systemctl show <svc> \| grep LimitNPROC` |
| 中 | cgroup `pids.max` | `cat /sys/fs/cgroup/pids.max` |
| 中 | 应用自己泄漏线程池 | `jcmd <pid> Thread.print \| grep -c "^pool-"` |
| 低 | 虚拟内存不够（每个栈要预留地址空间） | `/proc/<pid>/status` 的 `VmSize` |
| 低 | `kernel.threads-max` / `vm.max_map_count` | `sysctl kernel.threads-max` |

```bash
# 一条命令看三件事：现线程数、上限、谁在创建
jcmd <pid> Thread.print | grep -E "^\"pool-|^\"Thread-" | sed 's/-thread-.*//' | sort | uniq -c | sort -rn | head
```

上面这条会把线程按池名前缀计数。如果看到 `pool-1` 到 `pool-89` 每个都有线程，那就是**线程池泄漏**——ch13 那个完整案例就是这么找到的（1842 个线程，89 个池）。

::: tip 一句话记住
`unable to create new native thread` 的排查顺序永远是：**先数线程，再看上限，最后才看内存**。反过来的话，你会花两个小时调 `-Xss` 而问题其实是 `Executors.newFixedThreadPool` 没 shutdown。
:::

治标：

```bash
-Xss512k                     # 每个线程栈小一半（默认 1M，x86）
ulimit -u 65535              # 当前 shell
# systemd 服务必须写在 unit 里，limits.conf 对它无效
LimitNPROC=65535
```

治本：共享线程池、`finally` 里 `shutdown()`、用 `SynchronousQueue` 加有界 `maxPoolSize`（ch6 的两种合法组合）。

## 16.9 CodeCache is full —— 它不是异常

```text
Java HotSpot(TM) 64-Bit Server VM warning: CodeCache is full. Compiler has been disabled.
Java HotSpot(TM) 64-Bit Server VM warning: Try increasing the code cache size using -XX:ReservedCodeCacheSize=
```

这一段最容易被忽略，因为它是 **WARNING**，不是异常，不抛 `Error`，进程不退出，业务不报错。唯一的变化是——**它变慢了，慢了 5 到 10 倍**。

机制（ch5 讲过）：JIT 编译出来的机器码放在 code cache 里。缓存满了之后，编译器被禁用，所有"本该被编译成机器码"的方法只能继续解释执行。而这个降级是**静默的**，你从业务日志里看不出任何异常，只能从监控里看到 QPS 掉了、RT 涨了、CPU 反而降了（因为不编译了）。

```bash
# 看是否已经满了
jcmd <pid> Compiler.codecache
# 输出示例：
# CodeCache: size=245760Kb used=245104Kb max_used=245120Kb free=656Kb
#   bounds [0x0000..., 0x0000...]
#   total_blobs=18234 nmethods=17402 adapters=745
#   compilation: enabled
```

`used` 贴着 `size` 就是满了。另外还要看最后一行 `compilation:` 后面的字——如果写的是 `disabled`，那已经停了。

另一个信号：`jcmd <pid> Compiler.queue` 返回 0，同时 CPU 忙、方法在热跑。这说明**编译请求排队是空的，因为编译器已经关了**。

治标：

```bash
-XX:ReservedCodeCacheSize=512m
```

默认是 240MB（JDK 8 之后分层编译时）。这个数在 x86 上是够的，但两个场景不够：**ARM（ch14）机器码大 30-40%，240MB 只相当于 x86 的 170MB**；**大量动态生成代码的应用**（CGLIB 代理、大量 lambda、JSP）。ARM 上直接给 512m 起。

要让它可回收，还得开：

```bash
-XX:+UseCodeCacheFlushing     # JDK 8 默认开启，但要配合 ReservedCodeCacheSize
```

注意 `UseCodeCacheFlushing` 的语义：它只在**编译停止后**才尝试清理冷的 nmethod。所以它救不了你，只能拖延。真正该做的是把 size 给够。

::: warn 小心踩坑
`CodeCache is full` 被忽略的另一个原因是：**它出现在容器标准输出的最前面**，而应用日志是另一个文件。很多团队只看应用日志，从来看不到这行 warning。上线前把 `docker logs` 的前 200 行扫一遍，能抓到一堆这种"看起来没影响"的问题。
:::

## 16.10 Out of memory: Killed process —— 内核视角的 OOM

```text
[1234567.890123] Out of memory: Killed process 12345 (java) total-vm:8388608kB, anon-rss:4193280kB, file-rss:0kB, shmem-rss:0kB
```

这一行在 `dmesg` 里，不在应用日志里。它的意思是：**内核杀了你的进程**，因为 cgroup（或整机）的内存到顶了。

和前面九种的根本区别：**前面九种是 JVM 主动抛错，你还有机会 catch、还有机会写日志、还有机会优雅退出；这一种是你连一句日志都留不下来。**

识别特征（ch13 讲过完整版）：

- 应用日志最后一行是**正常的业务日志**，没有任何异常；
- 容器 `Exit Code 137`（128 + 9，SIGKILL）；
- `dmesg` 或 `kubectl describe pod` 里有 `Killed process`，且 `anon-rss` 接近容器 limit。

```bash
# 容器里
kubectl describe pod <pod> | grep -A5 "Last State"
# 宿主机上
dmesg -T | grep -i "killed process" | tail -5
# 看当时的内存账
cat /sys/fs/cgroup/memory.max          # cgroup v2
cat /sys/fs/cgroup/memory/memory.limit_in_bytes   # cgroup v1
cat /sys/fs/cgroup/memory.events        # 有 oom_kill 计数就是被杀了
```

治标：

```bash
-XX:MaxRAMPercentage=60      # 不是 70，更不是 100
-XX:MaxMetaspaceSize=256m
-XX:MaxDirectMemorySize=256m
-Xss512k
```

治本：把 ch13 那张"30% 账单"逐项对齐。堆之外的东西（元空间、代码缓存、直接内存、线程栈、GC 元数据、JVM 自身）在 4G 容器里合计能吃掉 1.5G，你只能拿走剩下的。

::: note 补充说明
有一种情况特别难查：`anon-rss` 远低于 limit，但进程还是被杀了。这可能是因为 **page cache 也算在 cgroup 内存里**（cgroup v1 的 `memory.limit_in_bytes` 包含 page cache）。大量读文件会把它顶满，内核先回收 page cache，回收不动才杀进程。如果 `memory.stat` 里 `file` 那一项很大，考虑加 `-XX:+AlwaysPreTouch` 之外的方式，或者直接给容器留更多余量。
:::

## 16.11 Internal Error / hs_err_pid 日志

```text
# A fatal error has been detected by the Java Runtime Environment:
#
#  Internal Error (synchronizer.cpp:1029), pid=12345, tid=0x00007f...
#  guarantee(!_initialized) failed: Trying to reinitialize
#
# JRE version: OpenJDK Runtime Environment (8.0_382-b05) (build 1.8.0_382-b05)
# Java VM: OpenJDK 64-Bit Server VM (25.382-b05 mixed mode linux-amd64 )
# Problematic frame:
# V  [libjvm.so+0x6b1c2a]  ...
```

这一类不是 `OutOfMemoryError`，是 **JVM 自己崩了**。它会在工作目录留一个 `hs_err_pid<pid>.log`。看到这个文件，说明你遇到的是 bug 级别的问题，不是配置问题。

先把最重要的一件事说清楚：**`hs_err` 文件的前 40 行信息量最大**。它们依次给出：

| 行 | 内容 | 怎么用 |
|---|---|---|
| `Internal Error (...)` | 断言失败的文件与行号 | 拿去搜 bug 库 |
| `guarantee(...) failed` | 失败的断言条件 | 精确指向 JVM 内部哪个前提被破坏了 |
| `JRE version` | 版本号（含 build） | 对比是否已知 bug |
| `Problematic frame` | 崩在哪个函数 | `V` 是 JVM 自身，`J` 是 JIT 编译产物，`C` 是 native |
| `siginfo` | 信号类型 | `SIGSEGV` 最常见 |

`Problematic frame` 那个字母是关键：

- **`V [libjvm.so+...]`** — JVM 自身代码。可能是 JVM bug，也可能是被损坏的内部状态。先看 `guarantee` 那句话。
- **`J <method>+...`** — **JIT 编译出来的代码**。这一种很有讲究：它大概率不是 JIT 的 bug，而是 JIT 做出的一个乐观假设被违反了。加 `-XX:-Inline` 或者 `-XX:TieredStopAtLevel=1` 复现一次，如果崩了变不崩，就锁定了 JIT。
- **`C [libxxx.so+...]`** — native 库（JDBC 驱动、Netty 的 epoll、JNI 封装）。这一种最常见，而且最容易被误判成"JVM 不稳定"。

```bash
# 崩在哪一帧
head -40 hs_err_pid*.log

# 当前线程的完整栈（崩溃现场）
sed -n '/Java frames/,/^$/p' hs_err_pid*.log

# 如果是 C 帧，看是哪个 .so
grep "Problematic frame" -A2 hs_err_pid*.log
```

`hs_err` 里还有一段极有用的信息：**崩溃时的堆摘要**和**当时的 JVM 参数全量**。三个真实案例：

1. `guarantee(!_initialized) failed` 在 `synchronizer.cpp` — 这是 JDK 8 早期版本的一个已知 bug，与 `ObjectMonitor` 的初始化竞态有关，升级补丁版本解决。
2. `Problematic frame: C [libnetty_transport_native_epoll_x86_64.so]` — Netty 的 native epoll 在某个内核版本上不兼容，换成 `Epoll.isAvailable() == false` 走 NIO 路径。
3. `Problematic frame: J ...` + 只在某台 ARM 机器上崩 — JIT 在 ARM 上的一个 `UseCompressedOops` 假设错误，`-XX:-UseCompressedOops` 能绕过，但根治要升级 JDK。

治标：**降级编译等级**。`-XX:TieredStopAtLevel=1`（只用 C1）或者 `-Xint`（纯解释，极慢）能验证是不是 JIT 的问题。

治本：升级 JDK 到最新补丁版本。这类 bug 的修复率极高，而你可能已经在处理一个三年前就修好的问题。

::: warn 小心踩坑
`hs_err_pid` 文件默认写在**进程的当前工作目录**，容器里通常是 `/` 或者镜像的 `WORKDIR`，容器一重启就没了。上线前配好 `-XX:ErrorFile=/var/log/java/hs_err_pid%p.log`，并且把那个目录挂成 volume。**没有 hs_err 文件的 JVM 崩溃，基本查不动。**
:::

## 16.12 无后缀 OutOfMemoryError（native library）

```text
java.lang.OutOfMemoryError: null
# 或者
java.lang.OutOfMemoryError
```

**没有冒号后面那半句**的 OOM，是最难查的。它的来源是 native 代码里的 `malloc` 失败，通过 `JNIEnv->ThrowNew(OutOfMemoryError, NULL)` 抛出来，所以 message 是空的。

典型的三个来源：

1. **zip/gzip 解压**：`java.util.zip.Inflater` 内部要 native 内存，`java -Xmx` 管不到。解一个巨大的 zip 会撞这个。
2. **字体渲染**：`java.awt.Font` 通过 freetype 分配，无头服务器上偶尔会爆。
3. **第三方 native 库**（OpenSSL 封装、图像处理、加密卡驱动）自己的内存池。

```bash
# 从栈里找是谁在调 native
grep -A8 "java.lang.OutOfMemoryError$" app.log | head -20
# 如果栈里出现 Inflater.inflate / FontManager / 某个 com.xxx.native 的包，就对上了
```

治标：调 `-Xmx` 通常**无效**（因为不是堆）。有效的是：换成流式解压（`InflaterInputStream` 而不是先把整块读进来）、限制并发解压数、或者 `-XX:MaxDirectMemorySize`（如果它走的是 direct buffer）。

治本：换掉那个 native 依赖，或者限制它的输入规模。

## 16.13 StackOverflowError —— 它不叫 OOM

```text
java.lang.StackOverflowError
	at com.xxx.Node.find(Node.java:44)
	at com.xxx.Node.find(Node.java:44)
	...
```

单独把它列出来，因为它**继承自 `VirtualMachineError`，不是 `OutOfMemoryError`**。它的性质也不同：**是单线程的问题，不是进程的问题**。一个线程栈溢出，其他线程照常跑，进程不会死。

三种成因：

1. **真的无限递归**：忘了 base case，或者两个对象互相引用导致 `toString`/`hashCode` 死循环。栈里会看到同一个方法重复几百次。
2. **递归太深但有限**：一个深度 50000 的树，递归遍历。这种不算 bug，但栈不够。
3. **`-Xss` 设太小**：某些框架（尤其是链条很长的拦截器栈）在 256k 栈上会溢。容器里为了省内存把 `-Xss` 设成 256k 是常见做法，代价就是容易溢。

```bash
# 看栈的重复模式
grep -A200 "StackOverflowError" app.log | grep "at " | sed 's/(.*//' | uniq -c | sort -rn | head
# 如果第一行是 800 次同一个方法 → 无限递归
# 如果是一堆不同的方法各出现一两次 → 栈太浅或调用链太长
```

::: tip 一句话记住
`StackOverflowError` 的栈信息里，**重复次数最多的那几帧就是循环点**。真的要"猜"哪个方法在死循环，一秒钟就能看出来。
:::

治标：`-Xss1m`（默认值，别往小调）。治本：改成迭代，或者给 `toString`/`equals`/`hashCode` 加深度限制（Lombok 的 `@ToString` 在双向关联上极易爆栈，用 `@ToString.Exclude` 切断）。

## 16.14 那些不是 OOM 但长得像的

还有几种情况，现象和 OOM 高度相似，但错误信息完全不同。列在这里防止走错门：

| 现象 | 真实错误 | 本质 |
|---|---|---|
| 程序卡住不动，几分钟后恢复 | `GC pause (G1 Evacuation Pause) (young) 8521M->6201M(8192M), 4.821s` | 单次 GC 停顿过长，不是 OOM（ch8 ch10） |
| 请求全部超时，进程还活着 | 无错误，`jstack` 显示大量 `BLOCKED` | 锁竞争或死锁（ch7） |
| 进程 CPU 100%，吞吐归零 | 无错误 | 死循环、GC 线程打满、或 JIT 反优化风暴（ch5） |
| 线程数一直在涨 | 见 16.8 | 线程泄漏（ch6） |
| 启动时报 `Could not reserve enough space for object heap` | 不是 OOM，是**地址空间** | `-Xmx` 大于可用虚拟内存 / 32 位进程 / `vm.overcommit_memory=2` |
| `java.lang.OutOfMemoryError: PermGen space` | JDK 7 及以前 | 升级到 8 就没了；8 上看到说明加载了老驱动 |

其中第五行值得单独说，因为它在容器里很常见：

```bash
# 容器内存 4G，你写了 -Xmx4g，启动就报这个
Error occurred during initialization of VM
Could not reserve enough space for object heap
```

这不是"内存不够"，是 **JVM 要预留地址空间**（`-Xmx4g` 要预留 4G 的虚拟地址），而容器/`ulimit -v` 限制了地址空间。三种解法：把 `-Xmx` 降下来、检查 `ulimit -v`、或者检查 `vm.overcommit_memory`（设为 2 时严格记账）。

## 16.15 十二种 OOM 的决策树

光看表不够，实际排查时你需要一条路径。下面这棵树的每一步都是一个黑盒：拿一个信号，分一次叉。

```text
进程还在吗？
├─ 不在（Exit 137 / 无日志）
│   └─ dmesg 有 Killed process → 16.10 OOMKilled
│       （跑到 ch13 对齐 30% 账单）
│
└─ 在
    ├─ 日志里有 OutOfMemoryError？
    │   ├─ 有 → 看冒号后面那半句
    │   │   ├─ Java heap space ─────────→ 16.2
    │   │   ├─ GC overhead limit ──────→ 16.3
    │   │   ├─ Requested array size ───→ 16.4
    │   │   ├─ Metaspace ──────────────→ 16.5
    │   │   ├─ Compressed class space ─→ 16.6
    │   │   ├─ Direct buffer ──────────→ 16.7
    │   │   ├─ unable to create thread ─→ 16.8
    │   │   └─ 空 / null ──────────────→ 16.12
    │   │
    │   └─ 没有，但有 StackOverflowError → 16.13
    │
    ├─ 有 hs_err_pid 文件？ ────────────→ 16.11
    │
    └─ 都没有，只是"慢"或"卡"
        ├─ GC 日志里有长停顿 ────────→ ch8 / ch10 / ch12
        ├─ CodeCache used == size → 16.9
        ├─ jstack 里大量 BLOCKED ────→ ch7
        └─ CPU 高但无热点 ───────────→ ch5（反优化）
```

这棵树里有个位置容易被跳过：**"进程在、没 OOM、但慢"**。这一类在真实故障里占了很大比例，而它们的诊断口径完全不同——你不该去找"哪里内存不够"，该去找"哪里在做无用功"。ch15 的工具箱就是为这一类准备的。

## 16.16 一个真实的连环故障

把前面这些串起来看一次。这是一个电商结算服务的故障，从告警到定位花了 40 分钟，中间两次走错方向。

**14:02 告警**：结算服务 P99 从 45ms 涨到 2.3s，QPS 掉 40%。进程活着，CPU 从 60% 掉到 25%。

第一个判断（错的）：CPU 降了，说明不是计算瓶颈，那大概是 IO 或者锁。查 `jstack`——线程都在 `RUNNABLE`，没有 `BLOCKED`。走错方向，浪费 12 分钟。

**14:14** 有人想起看 GC 日志。发现 `CodeCache is full. Compiler has been disabled.` 这行 warning 从**三天前**就开始了。

```bash
jcmd <pid> Compiler.codecache
# CodeCache: size=245760Kb used=245712Kb max_used=245712Kb free=48Kb
#   compilation: disabled          ← 三天前就停了
```

`used` 完全贴着 `size`，`compilation: disabled`。这就是 16.9——**JIT 停了三天，纯解释执行**，慢了 5-8 倍。CPU 反而降低，因为不编译了。

第二个判断（对了一半）：加 `-XX:ReservedCodeCacheSize=512m` 重启。CPU 回到 58%，P99 到 180ms。**但 180ms 仍然不正常**（基线是 45ms）。

**14:31** 继续查。这次看内存账：

```bash
jstat -gcutil <pid> 1000 5
#   S0     S1     E      O      M     CCS    YGC  YGCT  FGC  FGCT  GCT
#   0.00  96.20  31.40  78.92  94.31  99.87  8921 412.3   12  38.2 450.5
```

`M`（Metaspace）94%，`CCS` 99.87%。**CCS 快满了**，这是 16.6。

```bash
jcmd <pid> VM.metaspace | grep -i "classloader" | sort -k4 -rn | head -5
```

找到了：一个 `ScriptClassLoader` 加载了 41209 个类。业务侧确认：**规则引擎每改一次规则就生成一批新类，旧类不释放**。

三个问题叠在一起，构成了一次完整的故障：

1. **CCS 将满** → 类加载变慢、元空间频繁 Full GC（这是 P99 从 45ms 涨到 180ms 的原因）
2. **CodeCache 满** → JIT 停了三天（这是 QPS 掉 40% 的原因）
3. **两个都被忽略** → 因为它们都是 WARNING，没有任何异常，监控里只有"变慢"

修法：

```bash
# 短期
-XX:ReservedCodeCacheSize=512m
-XX:CompressedClassSpaceSize=2g

# 长期
# 规则引擎改成"重新加载时先卸载旧 ClassLoader"，或者干脆换成解释执行脚本（不生成类）
```

::: note 补充说明
这个案例最值得记的不是技术细节，是**两次走错方向**。第一次因为"CPU 低所以不是计算问题"——这个推断在 JIT 停止的场景下完全反了：不编译 → CPU 低 → 但更慢。第二次因为只看了一个池子就停手，没意识到"变慢"可能是多个静默退化叠加。

排查 JVM 问题时，**"CPU 低"不等于"没在算"，它可能是"算得很笨"**。
:::

## 16.17 一份应急处置清单

真到了凌晨三点，你不会想读完整章。这一节是可以直接照着敲的。

**第一分钟：确认现象类型**

```bash
# 1. 进程还在吗
ps -p <pid> -o pid,rss,vsz,etime,stat

# 2. 容器退出码（如果在 k8s）
kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[0].lastState}'

# 3. 有没有 hs_err
ls -lt /var/log/java/hs_err_pid*.log 2>/dev/null | head -3
```

**第二到第五分钟：抓三份现场（都不重）**

```bash
# 线程栈（会 STW 几十毫秒，可接受）
jcmd <pid> Thread.print > /tmp/th.txt

# 堆概况（不触发 GC）
jcmd <pid> GC.heap_info > /tmp/heap.txt

# 类直方图（不触发 GC，注意别用 jmap -histo:live）
jcmd <pid> GC.class_histogram > /tmp/histo.txt

# GC 趋势（10 秒）
jstat -gcutil <pid> 1000 10 > /tmp/gc.txt
```

**第六分钟起：按 16.15 的树走**

| 看到什么 | 去查 | 第一件事 |
|---|---|---|
| `O` 高位不降 | 16.2 | 抓堆转储 / 开 JFR `OldObjectSample` |
| `M` 高位 | 16.5 | `jcmd VM.metaspace` |
| `CCS` 高位 | 16.6 | 同上 |
| CodeCache 满 | 16.9 | 加 `ReservedCodeCacheSize` |
| 线程数异常 | 16.8 | `Thread.print` 数池子 |
| 无异常但慢 | 16.15 末尾 | JFR 看 `ExecutionSample` |

**始终别做的四件事**

1. **别先 `kill -9` 后再想抓现场。** 现场只存在于活着的进程里。
2. **别用 `jmap -histo:live`。** 它触发 Full GC，本来就紧张的堆会直接挂。
3. **别急着调大 `-Xmx`。** 十二种里只有三种和堆大小有关，其余九种调大只会更糟。
4. **别在没留 GC 日志的情况下重启。** 重启之后，那段时间的证据永久消失。

::: do 动手试试
在自己的机器上复现其中四种，成本很低：

```bash
# 16.2 堆溢出
java -Xmx64m -cp . HeapOOM

# 16.3 GC overhead（比堆溢出稍微麻烦点，要撑满到 GC 收不动）
java -Xmx32m -cp . GCOverhead

# 16.8 线程爆
java -Xss2m -cp . ThreadBomb     # 注意这会真的创建很多线程

# 16.13 栈溢出
java -cp . DeepRecursion
```

每一种都跑一次，观察**日志里那一行长什么样**，比读十遍描述都管用。特别是 16.3，很多人以为它和 16.2 一样，跑一次就知道区别在"报错之前 GC 打了多少行"。
:::

## 16.18 本章小结

十二种错误，最后收敛成三句话：

**第一句：冒号后面那半句决定查哪个池子。** 堆、元空间、压缩类空间、直接内存、代码缓存、原生内存——六个池子，六个不同的参数，六个不同的诊断命令。把它们混成一个"内存不够"，是排查效率低下的头号原因。

**第二句话：最危险的两种都不抛异常。** 代码缓存满了只是 WARNING，OOMKilled 连日志都没有。**真正让你措手不及的，从来不是那些会报错的。**

**第三句话：静默退化会叠加。** 16.16 那个案例里，CCS 将满和 CodeCache 满同时发生，两个都只表现为"变慢"。你不会从任何一条日志里看到它们，只会从监控曲线上看到一条下坡。

下一章换一个角度：不查故障，而是**主动调优**。先量什么、怎么设基线、改一个参数之后怎么判断到底有没有用——这件事有一半的人在做错，因为他们比较的是"改之前"和"改之后"，而不是"同负载下"和"同负载下"。
