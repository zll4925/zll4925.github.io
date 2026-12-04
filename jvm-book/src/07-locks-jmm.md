<!-- part: 三、并发 -->

# 第 7 章　锁与 JMM：`i++` 为什么一定出错

这一章要解决三个几乎每个人都会遇到、但很少有文档讲透的问题：

1. `volatile` 到底保证了什么，没保证什么？
2. `synchronized` 的"锁升级"是什么，它会不会让性能不可预测？
3. 为什么 `i++` 在多线程下 100% 出错，而 `AtomicInteger` 就对了？

这三个问题背后是同一件事：**Java 内存模型（JMM）**。它不是一个抽象概念，它是 JVM 和 CPU 之间的一份"合同"，规定了哪些顺序必须被保持、哪些可以被优化掉。

不理解这份合同，你就会写出"在我机器上是对的"的代码——而在生产的多核、NUMA、ARM 上错。

## 7.1 `i++` 的三个步骤

```java
public class Counter {
    private int count = 0;
    public void inc() { count++; }
}
```

`count++` 在字节码层面是三条指令：

```text
getfield    # 读 count 到操作数栈
iconst_1
iadd        # 加 1
putfield    # 写回
```

**三个步骤之间都可能被打断。** 两个线程同时执行：

```text
时间  线程 A                线程 B                count
 t1   读 count=0                                  0
 t2                          读 count=0            0
 t3   加 1（栈上=1）                               0
 t4                          加 1（栈上=1）         0
 t5   写回 count=1                                 1
 t6                          写回 count=1           1
                                                    ← 丢了 1
```

**结果：两次 `inc()`，`count` 只等于 1。**

这不是"概率问题"，在高并发下它是**必然**的。100 个线程各执行 10000 次，最终结果往往只有几万，而不是 100 万。

```java
// 复现（一定会丢更新）
public class LostUpdate {
    static int count = 0;

    public static void main(String[] args) throws Exception {
        Thread[] ts = new Thread[100];
        for (int i = 0; i < ts.length; i++) {
            ts[i] = new Thread(() -> {
                for (int j = 0; j < 10000; j++) count++;
            });
            ts[i].start();
        }
        for (Thread t : ts) t.join();
        System.out.println(count);    // 期望 1000000，实际通常 < 100000
    }
}
```

**跑一次你会看到十几万甚至几万。** 这个数字每次都不一样，因为它取决于线程调度。

## 7.2 JMM 规定了什么

JMM 的核心是一份 **happens-before** 关系表。它定义了"哪些操作的可见性是被保证的"。

**如果 A happens-before B，那么 A 的所有写入对 B 可见。**

**八条规则（必须记住的）：**

| 规则 | 内容 |
|---|---|
| 程序顺序 | 同一线程内，前面的操作 hb 后面的操作 |
| 监视器锁 | 对同一个锁的 unlock hb 后续的 lock |
| volatile | 对 volatile 变量的写 hb 后续的读 |
| 线程启动 | `Thread.start()` hb 该线程的任何操作 |
| 线程终止 | 线程中的所有操作 hb 其他线程检测到它终止 |
| 中断 | `interrupt()` hb 被中断线程检测到中断 |
| 终结 | 对象的构造完成 hb 该对象的 `finalize()` |
| 传递性 | A hb B，B hb C ⟹ A hb C |

**注意：happens-before 不等于"时间上先发生"。** 它是"可见性保证"，是 JMM 给你的承诺，不代表 CPU 真的按这个顺序执行。

### 7.2.1 没有 happens-before 会怎样

```java
public class NoHB {
    static int data = 0;
    static boolean ready = false;

    // 线程 A
    static void writer() {
        data = 42;              // ①
        ready = true;           // ②
    }

    // 线程 B
    static void reader() {
        if (ready) {            // ③
            System.out.println(data);   // ④ 可能打印 0！
        }
    }
}
```

**为什么可能打印 0？** 三个原因：

**原因一：CPU 乱序执行。** x86 是 TSO（Total Store Order），它会保证"写-写"有序，所以这个例子在 x86 上通常不会出问题。但 ARM 是弱内存序，**写-写可以重排**，所以 ② 可能先于 ① 对其他核可见。

**原因二：编译器重排。** JIT 看到 ① 和 ② 无关，可以交换。

**原因三：缓存可见性。** 即使不重排，线程 B 的 CPU 缓存里可能还是旧的 `ready=false`，或者看到了 `ready=true` 但 `data` 还是缓存里的 0。

**这就是为什么这段代码在 x86 开发机上跑一万次都对，一到 ARM 服务器上就出问题。** 第 14 章会详细讲这个差异。

### 7.2.2 修正：加 volatile

```java
static volatile int data = 0;
static volatile boolean ready = false;
```

加上 volatile 之后：

- `data = 42` hb `ready = true`（程序顺序）
- `ready = true` hb `if (ready)`（volatile 规则）
- 传递得：`data = 42` hb 读到 `data`

**所以读 `data` 时一定能看到 42。**

## 7.3 `volatile` 到底做了什么

**它保证两件事：**

1. **可见性**：一个线程写 volatile 变量，其他线程读该变量时一定能看到最新值
2. **禁止重排**：volatile 写之前的操作不能被重排到它之后；volatile 读之后的操作不能被重排到它之前

**它不保证一件事：原子性。**

```java
volatile int count = 0;
count++;                // 依然不是原子的！
```

`count++` 依然是"读-改-写"三步，volatile 只是让每一步都能看到最新值，但三步之间依然可以被打断。

**所以 `volatile` 适合什么：**

| 场景 | 例子 | 为什么适合 |
|---|---|---|
| 状态标志 | `volatile boolean running` | 只写一次，多次读 |
| 一次性发布 | `volatile Config config` | 写完不再改 |
| 双重检查锁定 | `volatile Singleton instance` | 防止半初始化对象被看到 |

**不适合什么：**

| 场景 | 例子 | 为什么不适合 |
|---|---|---|
| 计数器 | `volatile int count; count++` | 非原子 |
| 复合判断 | `if (a < limit) a += step` | 检查-执行之间有竞态 |
| 多个相关变量的一致性 | 更新 x 和 y 要保持一致 | volatile 只管单变量 |

### 7.3.1 volatile 的实现成本

在 x86 上，volatile 写编译成一条 `lock addl $0, (%rsp)` 或 `mfence`，这会：
- 清空 store buffer
- 使其他核的对应缓存行失效（通过缓存一致性协议）
- 开销约为普通写的 10–20 倍，但绝对时间仍是纳秒级

在 ARM 上，volatile 用 `dmb ish`（数据内存屏障）实现，代价类似。

**实践含义：volatile 写比普通写慢一个数量级，但比锁快得多。** 所以"用 volatile 替代 synchronized"在合适场景下是巨大优化（比如 `volatile` 标志位替代锁保护的布尔值）。

### 7.3.2 双重检查锁定（DCL）为什么需要 volatile

这是一个经典面试题，也是真实 bug 源。

```java
// 错误版本
public class Singleton {
    private static Singleton instance;      // ← 少了 volatile

    public static Singleton getInstance() {
        if (instance == null) {                      // ①
            synchronized (Singleton.class) {
                if (instance == null) {              // ②
                    instance = new Singleton();      // ③
                }
            }
        }
        return instance;
    }
}
```

**问题在 ③ 这一行。`new Singleton()` 不是原子的，它分三步：**

```text
1. 分配内存
2. 调用构造函数初始化
3. 把引用赋给 instance
```

**2 和 3 可以被重排！** 如果变成 1 → 3 → 2：

```text
线程 A：分配内存 → 赋引用（此时对象还没初始化）→ 初始化
线程 B：走到 ①，看到 instance != null，返回一个"半成品对象"
        → 使用它 → NullPointerException 或更诡异的错误
```

**加上 `volatile` 就修好了**，因为 volatile 禁止了 2 和 3 的重排。

```java
private static volatile Singleton instance;
```

**这个 bug 在 x86 上几乎没有（TSO 保证写-写有序），所以"我测了没问题"。** 但它在 ARM 上是真实可能发生的。

**更好的写法（不用 DCL）：**

```java
// 静态内部类：利用类加载的线程安全性
public class Singleton {
    private static class Holder {
        static final Singleton INSTANCE = new Singleton();
    }
    public static Singleton getInstance() {
        return Holder.INSTANCE;      // 类加载时才初始化，天然线程安全
    }
}

// 或者枚举（最推荐，《Effective Java》）
public enum Singleton {
    INSTANCE;
    public void doSomething() {}
}
```

## 7.4 `synchronized` 的实现

### 7.4.1 锁在哪里

`synchronized` 的信息存在**对象头（Mark Word）** 里。

```text
64 位 JVM 的 Mark Word（8 字节 = 64 bit）

无锁：
  [unused:25][hashcode:31][unused:1][age:4][biased:1][lock:2]
                                                      01

偏向锁：
  [thread ID:54][epoch:2][unused:1][age:4][biased:1][lock:2]
                                                      01

轻量级锁：
  [指向栈中锁记录指针:62]                     [lock:2]
                                                      00

重量级锁：
  [指向 Monitor 的指针:62]                    [lock:2]
                                                      10

GC 标记：
  [空]                                       [lock:2]
                                                      11
```

**那 2 bit 的 lock 标志就是锁状态。**

### 7.4.2 锁升级

JDK 6 引入了"锁升级"来优化无竞争场景：

```text
无锁 → 偏向锁 → 轻量级锁 → 重量级锁
      （同一线程）  （CAS 自旋）  （OS 互斥量）
```

**偏向锁（Biased Locking）：** 如果一个锁总是被同一个线程获取，就把线程 ID 记在 Mark Word 里，之后该线程进入同步块**完全不需要任何原子操作**。

**轻量级锁：** 当有第二个线程来竞争，偏向锁撤销，升级为轻量级锁。获取方式是在栈上建 Lock Record，用 CAS 把 Mark Word 指向它。如果 CAS 失败（有竞争），就自旋重试。

**重量级锁：** 自旋失败多次后，升级为重量级锁，用操作系统的互斥量（`pthread_mutex`），线程进入阻塞状态（不占 CPU，但切换成本高）。

**重要：JDK 15 起偏向锁默认关闭，JDK 18 彻底移除。**

```text
原因：偏向锁的撤销（bulk revocation）代价很高，
      而且现代应用里"同一个锁长期只被一个线程用"的场景变少了。
      加上它让 Mark Word 的语义复杂化，维护成本高。
```

**所以在 JDK 17+ 上，"锁升级"实际上是"轻量级 → 重量级"两档。** 这个知识点在很多老资料里还是四档，要注意版本差异。

### 7.4.3 锁消除与锁粗化

**锁消除（Lock Elision）：** JIT 发现锁对象不可能逃逸，直接去掉锁。

```java
public String concat(String a, String b) {
    StringBuffer sb = new StringBuffer();    // StringBuffer 的方法是 synchronized 的
    sb.append(a);
    sb.append(b);
    return sb.toString();
    // sb 不逃逸，锁被完全消除
}
```

**这解释了一个常见疑问**："`StringBuffer` 是线程安全的所以慢"——**在逃逸分析生效时，它和 `StringBuilder` 一样快。** 单线程方法里用 `StringBuffer` 不会真的加锁。

**锁粗化（Lock Coarsening）：** 连续多个对同一对象的同步操作，合并成一次。

```java
for (int i = 0; i < 1000; i++) {
    synchronized (lock) {          // 1000 次加锁解锁
        count++;
    }
}

// 粗化成
synchronized (lock) {              // 1 次
    for (int i = 0; i < 1000; i++) {
        count++;
    }
}
```

**注意：锁粗化是 JIT 的行为，不是你写的代码。** 你不能"手动粗化"（写成第二种就是你自己改的），但知道它存在能解释"为什么这段代码没有想象的那么慢"。

### 7.4.4 死锁的四种条件与排查

**四个必要条件（缺一不可）：**
1. 互斥（资源不能共享）
2. 持有并等待（拿着一个等另一个）
3. 不可剥夺（不能强行抢）
4. 循环等待（A 等 B，B 等 A）

**排查：**

```bash
# jstack 能直接检测死锁
jcmd <pid> Thread.print
# 输出末尾会有：
# Found one Java-level deadlock:
# =============================
# "Thread-2":
#   waiting to lock monitor 0x... (object 0x..., a java.lang.Object),
#   which is held by "Thread-1"
# "Thread-1":
#   waiting to lock monitor 0x... (object 0x..., a java.lang.Object),
#   which is held by "Thread-2"
```

**或者用 JFR / JMC 的可视化：**

```bash
jcmd <pid> JFR.start duration=30s filename=/tmp/dl.jfr settings=profile
# JMC 里有 "Thread Dump" 和自动死锁检测
```

**排查思路：** 死锁报告中会明确指出"谁持有谁等待"，直接看那两个线程的业务代码。

**一个容易忽略的变体：** `ThreadPoolExecutor` 里的死锁。

```java
// 任务 A 提交任务 B 到同一个单线程池，然后等 B 的结果
executor.submit(() -> {
    Future<?> f = executor.submit(() -> doWork());
    f.get();      // 死锁：池里只有 1 个线程，A 占着它等 B
});
```

**这个不是 `synchronized` 死锁，`jstack` 不会报告。** 只能从线程栈看出"线程卡在 `Future.get()`"。

## 7.5 伪共享：最容易被忽视的性能杀手

这个现象在 JMM 里不算核心，但它在真实高并发场景里造成的性能损失极大。

**CPU 缓存以缓存行（cache line）为单位，x86 是 64 字节，ARM 可能是 64 或 128 字节。**

```java
// 两个 volatile 变量相邻
class Counter {
    volatile long a;      // 占 8 字节
    volatile long b;      // 紧接着的 8 字节
}
```

`a` 和 `b` 在同一个缓存行里（64 字节可以放 8 个 long）。如果：
- 线程 1 在核 1 上频繁写 `a`
- 线程 2 在核 2 上频繁写 `b`

**每次写 `a` 都会让核 2 的缓存行失效**，反过来也一样。两个线程互相"踢"对方的缓存，性能可能下降 10 倍以上。

**这个现象叫伪共享（False Sharing）——它们没有共享数据，但共享了缓存行。**

**解法：填充（padding），让两个变量不在同一个缓存行。**

```java
// JDK 8 的传统做法：手动填充
class PaddedAtomicLong extends AtomicLong {
    public volatile long p1, p2, p3, p4, p5, p6, p7;   // 7 × 8 = 56 字节
    // 加上 AtomicLong 的 8 字节 = 64，正好一个缓存行
}
```

```java
// JDK 8+ 的现代做法：@Contended 注解
import sun.misc.Contended;

class Counter {
    @Contended
    volatile long a;

    @Contended
    volatile long b;
}
// 需要加 JVM 参数：-XX:-RestrictContended
```

**JDK 内部就在用这个。** `Thread` 的 `threadLocalRandomSeed`、`ConcurrentHashMap` 的 `CounterCell`、`ForkJoinPool` 的工作队列指针，都有 `@Contended`。

::: warn ARM 上的伪共享更严重
**x86 的缓存行是 64 字节，ARM 的某些实现是 128 字节**（比如鲲鹏 920）。

这意味着：
1. 在 x86 上"刚好成功"的填充（56 字节 + 8 字节 = 64），在 ARM 上**依然共享缓存行**
2. 需要填充到 120 字节才能分开

```java
// ARM 安全的填充（120 字节）
class PaddedForARM {
    public volatile long p1, p2, p3, p4, p5, p6, p7, p8, p9, p10, p11, p12, p13, p14;
    // 14 × 8 = 112 字节 + 8 字节数据 = 120
}
```

**所以跨平台代码应该用 `@Contended`，让 JVM 自己按平台填充**——它会读 CPU 的缓存行大小（`/sys/devices/system/cpu/cpu0/cache/index0/coherency_line_size`）。

这个细节是"信创迁移后性能下降"的一个真实原因，而且极难发现——因为它只在特定的高并发数据结构上体现，且没有报错。
:::

**验证伪共享的影响：**

```bash
# 看缓存行大小
getconf LEVEL1_DCACHE_LINESIZE
cat /sys/devices/system/cpu/cpu0/cache/index0/coherency_line_size

# 看缓存未命中的次数（需要 perf）
perf stat -e cache-misses,cache-references java YourApp
```

## 7.6 本章小结

| 主题 | 要点 |
|---|---|
| `i++` | 三条字节码指令，非原子，高并发下必然丢更新 |
| happens-before | 八条规则；是可见性承诺，不是时间顺序 |
| volatile | 保证可见性 + 禁止重排，**不保证原子性** |
| volatile 成本 | 约为普通写的 10–20 倍，但远低于锁 |
| DCL | 必须 `volatile`，否则可能返回半初始化对象 |
| 更好的单例 | 静态内部类 / 枚举 |
| 锁的位置 | 对象头的 Mark Word，2 bit 标志位 |
| 锁升级 | JDK 17 是轻量级 → 重量级（偏向锁已移除） |
| 锁消除 | 不逃逸的锁会被 JIT 去掉（`StringBuffer` 可能和 `StringBuilder` 一样快） |
| 死锁排查 | `jcmd Thread.print` 末尾会直接报告；但线程池死锁不会 |
| 伪共享 | 共享缓存行互相失效；x86 64B，ARM 可能 128B |
| 伪共享解法 | `@Contended` 让 JVM 按平台填充 |

第三部分（并发）结束。下一部分进入这本书的核心：垃圾回收——从算法到四代收集器，最后落在"怎么读 GC 日志"这件最实用的事上。
