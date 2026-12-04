<!-- part: 一、内存 -->

# 第 3 章　引用与可达性：为什么缓存总是不释放

有一类问题会反复出现，而且在每个团队里都要重新解释一遍：

> "我把这个对象从 Map 里 remove 了，为什么内存还是不降？"
> "我已经不用的连接池，为什么它还占着内存？"
> "WeakHashMap 不是会自动清理吗，怎么我的还在？"

这些问题的答案，都不在"GC 有没有 bug"，而在**"你到底还有没有引用它"**。而"引用"这件事，比 `obj = null` 复杂得多——有些引用你看得见（字段、局部变量），有些你看不见（ThreadLocal、ClassLoader、JNI、静态初始化器、监听器注册）。

这一章要把"可达性"讲清楚，因为它是判断"这个对象还会不会被回收"的唯一标准。

## 3.1 GC Roots：哪些对象算"活着的起点"

**可达性分析**从一个固定的起点集合出发，能走到的对象都算活着，走不到的就是垃圾。

这个起点集合就是 **GC Roots**。规范里说得很抽象，实际实现中包括：

| Root 类型 | 举例 | 为什么必须是 Root |
|---|---|---|
| 虚拟机栈中的引用 | 局部变量、方法参数 | 正在执行的方法要用的对象 |
| 方法区静态属性 | `static Object CACHE` | 类活着，静态引用就有效 |
| 方法区常量 | `static final String X` | 同上 |
| JNI 引用 | `JNIEnv` 里的 local/global ref | 本地代码持有，GC 不能动 |
| 同步监视器 | `synchronized(obj)` 的 obj | 锁持有者不能被回收 |
| JVM 内部引用 | 基本类型包装类缓存、系统类加载器 | JVM 自己要用 |
| 活动的线程对象 | `Thread` 实例本身 | 线程还活着 |

**这张表最值得注意的两行：**"局部变量"和"静态属性"。因为这两处是绝大多数"内存不释放"的来源。

### 3.1.1 局部变量表的一个经典陷阱

```java
public class Scope {
    public void process() {
        byte[] big = new byte[100 * 1024 * 1024];   // 100MB
        doSomething(big);
        // 后面不再用 big，但 big 还占着引用槽
        doOtherThing();                             // 这里 big 仍然可达！
    }
}
```

很多人以为"后面不用了就算释放"，但**局部变量表里的引用槽在方法返回前一直有效**（除非被 JIT 优化掉）。

修正：

```java
byte[] big = new byte[100 * 1024 * 1024];
doSomething(big);
big = null;                  // 显式清除引用
doOtherThing();
```

或者在 JDK 9+ 用显式的块作用域：

```java
{
    byte[] big = new byte[100 * 1024 * 1024];
    doSomething(big);
}   // 块结束，引用理论上失效（但仍取决于实现）
doOtherThing();
```

**注意：这在实际 JIT 编译后通常不是问题**——编译器做存活分析时，如果 `big` 后面不用了，引用会被当作已死。但在**解释执行**和**调试模式**下，问题真实存在。所以"大对象用完置 null"是一个便宜的保险，尤其在长方法里。

::: warn 一个真实的内存泄漏现场
某系统有一个"批量导入"功能，一次导入 200MB 的数据。逻辑是：

```java
public void importData(InputStream in) {
    byte[] buffer = new byte[200 * 1024 * 1024];
    readFully(in, buffer);
    parse(buffer);
    // 之后 buffer 不再使用，但方法还要跑很久的数据库写入
    for (Record r : records) {
        dao.insert(r);          // 这期间 buffer 一直可达
    }
}
```

问题：`buffer` 在 `dao.insert` 循环期间仍然可达，所以即使触发 Young GC 也无法回收。

在 4G 堆的机器上，如果同时有 5 个导入请求，就是 1GB 被白白占住。表现为"导入功能一开，整个服务都变慢"。

**修法：把 buffer 的作用域限制住，或者干脆用流式解析不用整块 buffer。**
:::

### 3.1.2 静态字段：最容易被忽略的 Root

```java
public class ConfigCache {
    // 这个 Map 是 GC Root 能到达的，永远不会被回收
    private static final Map<String, Config> CACHE = new HashMap<>();
}
```

只要 `ConfigCache` 这个类还被加载着（几乎永远），这个 Map 就是可达的，Map 里的所有 `Config` 也是可达的。

**`static` 是"活到 JVM 结束"的意思**，不是"活到程序某个阶段"。很多人对它的生命周期估计不足。

**一个特别隐蔽的变体：**

```java
public class EventBus {
    private static final List<Listener> listeners = new ArrayList<>();

    public static void register(Listener l) {
        listeners.add(l);         // 只加不减
    }
}
```

这个 `EventBus` 是一个经典泄漏源。如果每次请求都 `register` 一个匿名 Listener，一小时后就积累了几万个 Listener，每个都持有外部类的引用。

## 3.2 四种引用：从强到弱

Java 有四种引用强度，这是管理生命周期的关键工具。

### 3.2.1 强引用（Strong Reference）

```java
Object o = new Object();      // o 是一个强引用
```

**规则：只要强引用可达，对象绝不回收。** 哪怕内存要溢出，JVM 宁可抛 `OutOfMemoryError` 也不回收。

这是默认行为，也是绝大多数泄漏的形态——**你以为的"临时持有"，实际上都是强引用。**

### 3.2.2 软引用（SoftReference）

```java
SoftReference<byte[]> ref = new SoftReference<>(new byte[10 * 1024 * 1024]);
byte[] data = ref.get();      // 可能返回 null（已被回收）
```

**规则：内存不足时才回收。** 适合"内存敏感但可以重建"的缓存，比如图片缓存。

**但是——软引用的实际行为非常不可预测：**

```text
GC 判定"内存不足"的标准是什么？JVM 没有公开规范。
HotSpot 的实现是：软引用是否被清理，取决于对象多久没被访问（用时间戳），
以及剩余堆空间。这个逻辑在实现上反复调整过。

结果：你无法精确控制软引用何时被清理。
可能一次 Full GC 全清光，也可能留很久。
```

**实践建议：软引用在服务端基本不该用。** 因为：
1. 你无法预测它的行为
2. 一次 Full GC 清空所有软引用后，缓存全部 miss，可能引发雪崩
3. 现代做法是用带容量限制的 LRU（Caffeine / Guava Cache）

软引用真正合适的场景：桌面应用（图片缩略图缓存）、不希望 OOM 但可以慢一点的场景。

### 3.2.3 弱引用（WeakReference）

```java
WeakReference<Object> ref = new WeakReference<>(new Object());
Object o = ref.get();       // 下次 GC 就返回 null
```

**规则：只要发生 GC（不管内存够不够），就被回收。**

弱引用最重要的应用是 **`WeakHashMap`** 和 **`ThreadLocal`**。

但弱引用也踩坑无数，下面两节专门讲。

### 3.2.4 虚引用（PhantomReference）

```java
ReferenceQueue<Object> q = new ReferenceQueue<>();
PhantomReference<Object> pr = new PhantomReference<>(obj, q);
pr.get();     // 永远返回 null

// 清理时能在队列里收到通知
Reference<?> r = q.remove();
```

**规则：不影响生命周期，只在对象被回收时给你一个通知。** 唯一用途是**管理堆外资源**——比如 DirectByteBuffer 就是用虚引用（Cleaner）来释放堆外内存。

```java
// DirectByteBuffer 的清理机制（简化）
class DirectByteBuffer {
    private final Cleaner cleaner;      // 内部是 PhantomReference

    DirectByteBuffer(int size) {
        long addr = unsafe.allocateMemory(size);
        this.cleaner = Cleaner.create(this, () -> unsafe.freeMemory(addr));
        // 对象被回收时，cleaner 触发，释放堆外内存
    }
}
```

**这解释了一个现象**：直接内存的释放依赖于"对应的 ByteBuffer 对象被 GC"。如果 `ByteBuffer` 对象还在堆里（比如被某个集合持有），它引用的堆外内存就永远不释放。

## 3.3 ThreadLocal：最经典的弱引用陷阱

`ThreadLocal` 的实现是"弱引用 + 强引用"的组合，这个设计导致了一个非常常见的泄漏。

**结构：**

```text
Thread 对象
  └─ ThreadLocalMap threadLocals
       └─ Entry[]
            Entry extends WeakReference<ThreadLocal>
              ├─ referent: ThreadLocal 对象（弱引用）
              └─ value: 实际存储的值（强引用！）
```

**关键：key 是弱引用，value 是强引用。**

```text
Thread → ThreadLocalMap → Entry → value（强引用）
                              ↓
                        key: 弱引用 → ThreadLocal 对象
```

**泄漏怎么发生的：**

```java
// 每次请求创建一个新的 ThreadLocal
public void handle() {
    ThreadLocal<BigObject> tl = new ThreadLocal<>();
    tl.set(new BigObject());       // 存了 10MB
    doWork();
    // 方法结束，tl 这个局部变量消失
    // → ThreadLocal 对象只剩弱引用，GC 时 key 变成 null
    // → 但 value（10MB）还在 Entry 里，强引用！
}
```

**结果：Entry 变成了 `(null -> BigObject)`。这个 Entry 再也无法通过 key 访问，但 value 仍然占着内存，只要这个线程还活着。**

在线程池场景下，线程活到 JVM 结束，这些"僵尸 Entry"就永久积累。

**这就是为什么必须用 `try-finally` + `remove()`：**

```java
private static final ThreadLocal<SimpleDateFormat> FMT =
    ThreadLocal.withInitial(() -> new SimpleDateFormat("yyyy-MM-dd"));

public String format(Date d) {
    SimpleDateFormat sdf = FMT.get();
    try {
        return sdf.format(d);
    } finally {
        FMT.remove();          // 必须！
    }
}
```

**注意：用 `static final ThreadLocal` 同样需要 remove。** 因为 key 是 static 所以不会变 null，但 value 仍然会被线程持有——如果 value 是大对象，一样是泄漏。

::: warn ThreadLocal 的三个常见错误用法
**错误 1：把 ThreadLocal 当缓存用**

```java
// 灾难：以为 ThreadLocal 是"线程级缓存"
static final ThreadLocal<Map<String, Object>> CACHE =
    ThreadLocal.withInitial(HashMap::new);

void put(String k, Object v) {
    CACHE.get().put(k, v);     // 永不清理，线程池里的线程会无限累积
}
```

线程池里一个线程可能活几小时，这个 Map 就长几小时。

**错误 2：在异步代码里用 ThreadLocal**

```java
static final ThreadLocal<String> USER = new ThreadLocal<>();

void handle() {
    USER.set("alice");
    CompletableFuture.runAsync(() -> {
        System.out.println(USER.get());   // null！不同的线程
    });
}
```

需要 `InheritableThreadLocal`（但线程池下也不работает），或者用 `TransmittableThreadLocal`（阿里开源），或者干脆把上下文当参数传。

**错误 3：以为 ThreadLocal 是"内存泄漏"问题，其实是"数据污染"问题**

更危险的不是内存，是**线程复用导致的数据串**：

```java
// 线程 A 处理用户 alice，set 了 USER=alice
// 没 remove，线程归还到池
// 线程 A 被复用处理用户 bob，某个分支没 set
// 结果读出 USER=alice  ← 数据错乱，而且极难查
```

**这类 bug 的排查成本远高于内存泄漏。** 所以 ThreadLocal 的 remove 应该是无条件的，放在 finally 里。
:::

## 3.4 WeakHashMap：不是"自动清理的 Map"

`WeakHashMap` 的 key 是弱引用，key 被回收时对应的 Entry 会被自动清理。听起来很美好，但实际使用差别很大。

**行为举例：**

```java
Map<Object, String> m = new WeakHashMap<>();
Object k1 = new Object();
m.put(k1, "v1");
m.put(new Object(), "v2");        // 这个 key 没有任何强引用

System.gc();
Thread.sleep(100);
System.out.println(m.size());     // 可能是 1（v2 被清了，v1 还在）
```

**为什么"可能"是 1 而不是一定？** 因为 `WeakHashMap` 的清理是**在访问时惰性进行的**（`expungeStaleEntries()`），不是 GC 时主动清理。

**三个不能用的场景：**

| 场景 | 为什么不能用 |
|---|---|
| key 是 String 字面量 | 字符串常量池里的 String 永远不被回收，key 永不过期 |
| key 是 Integer 等包装类 | 小于 128 的 Integer 有缓存，同样永不过期 |
| 需要"确定性清理" | 清理时机不确定，依赖访问触发 |

```java
// 这个 WeakHashMap 永远不会清理任何东西
Map<String, Object> m = new WeakHashMap<>();
m.put("literal", obj);        // "literal" 在字符串常量池，永不被回收

// 这种"看起来是缓存"的用法是无效的
```

**正确的替代方案：用 Caffeine 的 `weakKeys()`。**

```java
Cache<Object, Value> cache = Caffeine.newBuilder()
    .weakKeys()
    .softValues()
    .build();
```

Caffeine 内部用 `WeakHashMap` 的改进版，并且有更合理的清理策略。

::: tip 一句话记住
**"弱引用"不等于"干净"。** 弱引用只保证"key 没人用时可以被回收"，它不保证"及时回收"，更不保证"value 会跟着消失"（value 的回收依赖 Entry 被清理）。

如果要做缓存，用 Caffeine/Guava；如果要做"对象与元数据的关联"，用 `WeakHashMap` 但别指望它及时；如果要"确定释放"，只能显式 `remove`。
:::

## 3.5 看不见的引用：八种隐蔽的持有关系

下面每一条都是真实项目里造成过泄漏的。列出来是为了让你在排查时能想到。

**1. 监听器 / 回调未注销**

```java
// 注册了监听器，但对象销毁时没注销
eventBus.register(this);
// → eventBus 持有 this，this 永不被回收

// 修法：实现 Closeable，在 close 里注销
```

**2. ClassLoader 泄漏**

```java
// 旧 ClassLoader 加载的类有一个 static 字段
// static 字段引用了某个对象
// → 这个对象的类属于旧 ClassLoader
// → 旧 ClassLoader 被引用 → 它加载的所有类都不卸载
```

这是 Tomcat 热部署越热越慢的根因。排查用：

```bash
jcmd <pid> GC.class_histogram | grep ClassLoader
# 如果 WebappClassLoader 有几十个，就是这个问题
```

**3. 静态初始化器里的注册**

```java
static {
    GlobalRegistry.register(new SomeService());   // 类加载时注册，永不注销
}
```

**4. 内部类的隐式外部引用**

```java
public class Outer {
    private byte[] bigData = new byte[10_000_000];

    class Inner {          // 非静态内部类持有 Outer.this
        void doIt() {}
    }
}
// 只要 Inner 实例活着，Outer 就活着，bigData 就活着
```

修法：改成 `static class Inner`（如果不需外部实例）。

**5. 线程池里的 Thread 持有 Runnable**

```java
// 提交一个任务，任务里持有大量数据
executor.submit(() -> process(bigData));
// 任务排队期间，bigData 一直可达
```

如果队列无限长，且提交速度大于处理速度，就是 OOM 的直接原因。

**6. 缓存没有上限**

```java
private static final Map<String, Result> CACHE = new ConcurrentHashMap<>();
// 每天加 10 万条，从不清理
```

**7. 闭包捕获**

```java
public Runnable makeTask(byte[] data) {
    return () -> process(data);      // lambda 捕获了 data
}
// 只要这个 Runnable 被持有（比如放进队列），data 就不可回收
```

**8. 类的静态集合**

```java
public class SessionStore {
    // "暂时"用内存存 session
    public static final Map<String, Session> SESSIONS = new ConcurrentHashMap<>();
}
```

上线时想的是"以后换成 Redis"，然后就没换。

## 3.6 怎么判断一个对象还可达

**方法一：`jmap -histo` / `jcmd GC.class_histogram` 找数量异常的类型。**

```bash
jcmd <pid> GC.class_histogram | head -30
```

输出：

```text
 num     #instances         #bytes  class name
------------------------------------------------
   1:       1258462      100677040  [B                 ← byte 数组，1.2M 个，96MB
   2:        523841       20953640  java.lang.String
   3:        198472       15877760  com.example.Order
   ...
```

`[B` 是 `byte[]`。如果它排第一且数量巨大，几乎肯定是缓冲区泄漏。

**方法二：堆转储 + MAT 看"谁引用了它"。**

```bash
# 导出堆（会 STW，慎用；生产上考虑 -XX:+HeapDumpOnOutOfMemoryError）
jcmd <pid> GC.heap_dump /tmp/heap.hprof

# 或用 jmap
jmap -dump:live,format=b,file=/tmp/heap.hprof <pid>
```

在 MAT 里用 **"Path to GC Roots"** 功能，能看到完整的引用链：

```text
byte[] ← OrderCache.cache ← OrderCache.INSTANCE ← static 字段
```

**这条链就是答案。** 它告诉你"是谁在持有"。第 15 章会详细讲 MAT 的用法。

**方法三：用 JFR 的 OldObjectSample 找"哪些老对象被谁持有"。**

```bash
jcmd <pid> JFR.start duration=120s filename=/tmp/heap.jfr settings=profile
# 在 JMC 里看 "Old Object Sample" 页签
```

这个功能比导出堆轻得多（采样，不是全量），能在生产上开着。它直接告诉你"这个对象是在哪个代码位置分配的，为什么还活着"。

::: do 动手试试：亲手做一个 ThreadLocal 泄漏
```java
import java.util.concurrent.*;

public class TLLeak {
    public static void main(String[] a) throws Exception {
        ExecutorService pool = Executors.newFixedThreadPool(4);
        for (int i = 0; i < 10000; i++) {
            pool.submit(() -> {
                ThreadLocal<byte[]> tl = new ThreadLocal<>();
                tl.set(new byte[1024 * 1024]);   // 1MB，不 remove
            });
        }
        pool.shutdown();
        pool.awaitTermination(1, TimeUnit.MINUTES);

        // 观察：即使线程池已关闭，那 10000 个 1MB 数组可能还在
        // 因为它们挂在 ThreadLocalMap 的 Entry 里
        System.out.println("done");
        Thread.sleep(600_000);
    }
}
```

跑起来后用 `jcmd <pid> GC.class_histogram | head -5` 看 `[B` 的数量。

你会看到 `[B` 的实例数远超 4（只有 4 个线程），说明大量数组没被释放。

然后加上 `tl.remove()` 再跑一次，对比数量。

**这个对比就是"ThreadLocal 必须 remove"的全部说服力。**
:::

## 3.7 finalize 与 Cleaner：为什么不推荐

`finalize()` 是一个"对象被回收前会调一次"的钩子。它在 JDK 9 起被标记为 `@Deprecated`。

**为什么废弃它：**

1. **执行时机不确定。** 可能几分钟后才执行，也可能永远不执行。
2. **会让对象"复活"。** 一个对象被判定可回收 → 进入 finalizer 队列 → 在 finalize 里重新赋值给静态变量 → 又活了。这让 GC 逻辑复杂。
3. **拖慢 GC。** 有 finalizer 的对象至少要多活一轮。
4. **线程优先级低。** `FinalizerThread` 优先级低，处理不过来就堆积。

**替代品是 `Cleaner`（JDK 9+）：**

```java
public class Resource implements AutoCloseable {
    private static final Cleaner CLEANER = Cleaner.create();
    private final Cleaner.Cleanable cleanable;
    private final long handle;

    public Resource() {
        this.handle = allocateNative();
        // 注册清理动作（注意：State 不能持有 Resource 引用，否则永远不触发）
        this.cleanable = CLEANER.register(this, new State(handle));
    }

    @Override
    public void close() {
        cleanable.clean();       // 显式清理
    }

    static class State implements Runnable {
        private final long handle;
        State(long h) { this.handle = h; }
        public void run() { freeNative(handle); }
    }
}
```

**但正确答案其实是"显式 close"**，`Cleaner` 只是兜底。所有资源（文件、连接、缓冲区）都应该用 try-with-resources。

## 3.8 本章小结

| 主题 | 要点 |
|---|---|
| GC Roots | 栈上局部变量、静态字段、JNI 引用、活动线程、类加载器 |
| 局部变量陷阱 | 长方法里的大对象，显式置 null 是便宜的保险 |
| 强引用 | 默认行为；泄漏的本质都是"你以为的临时持有其实是强引用" |
| 软引用 | 内存不足才清；行为不可预测，服务端基本不该用 |
| 弱引用 | 下次 GC 必清；WeakHashMap / ThreadLocal 的基础 |
| 虚引用 | 唯一用途是管理堆外资源（DirectByteBuffer 的 Cleaner） |
| ThreadLocal | key 弱引用 + value 强引用 → 必须 `finally { remove() }` |
| ThreadLocal 真危险 | 不是内存泄漏，是线程复用导致的数据串 |
| WeakHashMap | 惰性清理；key 是 String 字面量/小 Integer 时永远不清 |
| 隐蔽引用 | 监听器、ClassLoader、内部类、闭包、静态集合、线程池队列 |
| finalize | 时机不确定、会复活对象、拖慢 GC；用 Cleaner + 显式 close |
| 找持有者 | `jcmd GC.heap_dump` + MAT 的 "Path to GC Roots" |

第一部分（内存）到此结束。下一部分进入类与代码——**类加载为什么是"不可逆"的，以及 JIT 那些看不见的假设**。
