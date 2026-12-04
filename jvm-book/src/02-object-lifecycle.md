<!-- part: 一、内存 -->

# 第 2 章　对象的一生：从 Eden 到老年代，以及根本不在堆上的那条路

每一个 `new` 出来的对象，都有它自己的命运。大部分走完整条路：先在 Eden 出生，熬过一次 Young GC 进 Survivor，再熬过几次进老年代，最后老死。但有一小部分走了完全不同的路——**它们从未出现在堆上**。

理解这两条路的差别，是理解"为什么我的 GC 频率这么高"和"为什么我优化后 GC 变少了"的关键。

## 2.1 出生：TLAB 与指针碰撞

**第一步，分配空间。**

`new Object()` 需要一块内存。在堆上分配有两种方式：

- **指针碰撞（Bump the Pointer）**：如果内存是规整的（用过的在一边，空闲的在另一边），分配就是把指针往后挪 `size` 字节。极快。
- **空闲列表（Free List）**：内存碎片化时，需要一个列表记录哪些块是空的。慢。

**Serial、Parallel、G1 在年轻代都用指针碰撞**（因为有复制算法做整理，内存永远规整）。CMS 用空闲列表（不整理）。这就是 CMS 分配比 G1 慢一点的原因之一。

**第二步，解决并发分配问题。**

多个线程同时 `new`，怎么保证不撞车？

方案一：CAS 加锁（改指针时用 CAS），缺点是竞争激烈时失败重试多。
方案二：**TLAB（Thread Local Allocation Buffer）** —— 每个线程预先在 Eden 里分一小块，之后自己在这块里分配，不需要任何同步。

```text
Eden 区域
┌──────────────────────────────────────────────────┐
│ TLAB-1  │ TLAB-2  │ TLAB-3  │ ... │  共享区     │
│ (线程1)  │ (线程2)  │ (线程3)  │     │  CAS 分配  │
└──────────────────────────────────────────────────┘
```

TLAB 默认占 Eden 的 1%（`-XX:TLABWasteTargetPercent=1`），单个 TLAB 大小由 JVM 自适应。

**TLAB 耗尽时**：线程申请一个新的 TLAB。如果剩的空间不够一个新 TLAB，就在共享区用 CAS 分配，或者直接触发一次 Young GC。

**这个机制带来一个可以观察的现象：**

```bash
# 看 TLAB 的浪费情况
jcmd <pid> GC.heap_info
# 或看 GC 日志里的 TLAB 相关行（-Xlog:gc+tlab）
```

**如果 TLAB 浪费率高**（`-XX:+PrintTLAB` 能看到），说明对象尺寸和 TLAB 大小不匹配，比如大量大对象。这时调 `-XX:TLABSize` 可能有帮助，但通常不值得——现代 JVM 的自适应已经够好。

## 2.2 死亡（第一次）：Young GC 做了什么

Eden 满了，触发一次 Young GC（也叫 Minor GC）。这是最频繁的 GC，也是你最该优化的那一个。

**过程：**

```text
回收前：
  Eden [活对象 A B C | 垃圾 D E F G H]
  S0   [活对象 X Y]
  S1   [空]

回收时（复制算法）：
  1. 从 GC Roots 出发标记 Eden + S0 里的活对象
  2. 把活对象复制到 S1（A B C X Y）
  3. 每个活对象年龄 +1
  4. 清空 Eden 和 S0
  5. S0 和 S1 角色互换

回收后：
  Eden [空]
  S0   [空]
  S1   [A B C X Y]   ← 年龄各 +1
```

**关键点：为什么用复制算法？**

因为年轻代里**绝大多数对象马上就死**（业界经验是 98% 以上）。复制算法只搬运活对象，不碰死对象——活对象少时，成本极低。

对比标记-清除：要遍历所有对象（包括死的），在"死多活少"的场景下极其浪费。

**这就是为什么"减少对象创建"在年轻代不一定有效。** 如果你创建的对象马上死，它们几乎不花任何成本（只是让 Eden 指针往前走）。真正花成本的是**活下来的对象**——每一个都要被复制、被扫描、占据 Survivor 空间、最终可能晋升。

::: tip 一句话记住
**GC 的成本不看分配了多少，看活下来多少。**

所以"我的代码每秒钟创建 100 万个临时对象"——如果它们都是短命的，问题不大。"我的代码每秒钟只创建 1000 个对象，但都在缓存里"——如果缓存无界增长，问题很大。

**真正的 GC 压力来自"存活的、长期存活的、数量众多的"对象。**
:::

## 2.3 晋升：什么时候去老年代

对象在 Survivor 之间来回倒腾，每次存活年龄 +1（存在对象头的 Mark Word 里）。何时晋升，由两个阈值决定：

**规则一：年龄达到 `-XX:MaxTenuringThreshold`（默认 15）。**

注意：**默认 15 是因为对象头里只有 4 bit 存年龄**，最大值就是 15。所以设成 16 以上是无效的。

```bash
-XX:MaxTenuringThreshold=6      # 提前晋升
-XX:MaxTenuringThreshold=15     # 默认
```

**规则二：动态年龄判定（Dynamic Tenuring Threshold）。**

这条规则比它看起来重要得多。

如果 Survivor 里**相同年龄的所有对象大小之和 > Survivor 空间的一半**，那么年龄 ≥ 该年龄的对象直接晋升，不看 `MaxTenuringThreshold`。

```text
举例：Survivor = 10MB

年龄 1 的对象共 3MB
年龄 2 的对象共 4MB        ← 累计 7MB > 5MB（一半）
年龄 3 的对象共 2MB

→ 年龄 ≥ 2 的全部晋升到老年代
```

**这条规则的实践含义：如果你的对象都活到差不多的年龄（比如缓存预热后的对象），它们会一起晋升，Survivor 区形同虚设。**

这也解释了为什么"调大 Survivor 区"有时能减少晋升——因为 Survivor 大了，一半的阈值也大了，对象能多熬几轮。

**规则三：大对象直接进老年代。**

`-XX:PretenureSizeThreshold` 控制（**注意：只对 Serial 和 ParNew 有效，Parallel Scavenge 不支持**）。

```bash
# 超过 1MB 的对象直接进老年代
-XX:PretenureSizeThreshold=1048576
```

**为什么大对象要直接进老年代**：因为复制算法对"大对象"极其低效——每次复制都要搬运整块内存。一个 5MB 的数组在 Survivor 里倒腾几次，成本远高于直接放老年代。

**G1 里没有这个参数**，取而代之的是 **Humongous 对象**：超过 Region 大小一半的对象，会被连续分配到多个 Region，标记为 Humongous。

```bash
-XX:G1HeapRegionSize=16m     # Region 16MB，那 >8MB 的对象就是 Humongous
```

**Humongous 是 G1 的一个性能陷阱：**如果应用大量创建"略大于 Region 一半"的对象（比如 9MB 的数组），会产生大量 Humongous Region，G1 对它们的处理比较笨拙（容易造成碎片和提前触发并发标记）。

::: warn Humongous 对象导致的 GC 异常
**症状**：G1 下，老年代使用率不高，但并发标记（Concurrent Mark）非常频繁，GC 日志里大量 `humongous allocation` 和 `to-space exhausted`。

**根因**：应用创建了大量 Humongous 对象（比如每次请求都 `new byte[8_000_000]`），G1 需要连续的 Region 来放它们，容易失败，于是频繁触发 Full GC。

**诊断**：

```bash
-Xlog:gc+humongous=info   # JDK 9+
# 老版本：-XX:+PrintAdaptiveSizePolicy -XX:+PrintGCDetails
```

**解法（按优先级）**：
1. 改代码，别创建这么大的临时对象（复用缓冲区）
2. 调大 `-XX:G1HeapRegionSize`，让 Region 更大，8MB 就不再是 Humongous
3. 换 ZGC（没有 Humongous 概念）
:::

## 2.4 第三条路：栈上分配与标量替换

现在讲那个"根本不在堆上"的分支。

看这段代码：

```java
public int sum() {
    Point p = new Point(3, 4);      // 这个对象真的在堆上吗？
    return p.x + p.y;
}
```

直觉是"在堆上"。但 JIT 编译器可能会把它**完全消除**——因为 `p` 逃不出这个方法，它的字段可以被拆成两个局部变量 `x=3, y=4`。

这个过程叫**逃逸分析（Escape Analysis）**，产生的优化有两个：

**优化一：栈上分配（Stack Allocation）**
对象直接分配在栈帧里，随方法返回自动消失，不需要 GC。

**优化二：标量替换（Scalar Replacement）**
比栈上分配更彻底：把对象的字段拆成独立的局部变量，对象本身根本不存在。

```text
优化前：
  Point p = new Point(3, 4);
  返回 p.x + p.y
  → 分配 16 字节对象，读两个字段，相加

优化后（标量替换）：
  int p_x = 3;
  int p_y = 4;
  返回 p_x + p_y
  → 零分配
```

**注意：HotSpot 实际上没有实现"栈上分配"**，它做的是标量替换。教科书里讲"栈上分配"，实际生效的是标量替换。

**逃逸分析的判定**：

| 情况 | 是否逃逸 | 能否优化 |
|---|---|---|
| 对象只在方法内使用 | 不逃逸 | 能（标量替换） |
| 对象返回给调用方 | 逃逸 | 不能 |
| 对象赋给类的字段 | 逃逸 | 不能 |
| 对象传给未知方法 | 逃逸 | 不能 |
| 对象放进集合 | 逃逸 | 不能 |

```java
// 能优化
public int calc() {
    Point p = new Point(1, 2);
    return p.x;                        // p 未逃逸
}

// 不能优化（对象被返回）
public Point make() {
    return new Point(1, 2);             // 逃逸
}

// 不能优化（放进集合）
private List<Point> cache = new ArrayList<>();
public void add() {
    cache.add(new Point(1, 2));         // 逃逸
}
```

**验证逃逸分析是否生效：**

```bash
# 开启详细日志，看是否发生了 "scalar replaced"
-XX:+PrintEscapeAnalysis      # 新版可能不输出
-XX:+PrintEliminateAllocations

# JDK 9+ 用 unified logging
-Xlog:gc+ergo=debug
```

**更实用的验证方法：跑一个"应该被优化掉"的循环，看是否触发 GC。**

```java
// 如果标量替换生效，这个循环产生的 GC 应该极少
public class EscapeTest {
    static class P { int x; P(int x) { this.x = x; } }

    public static void main(String[] args) {
        long sum = 0;
        for (long i = 0; i < 1_000_000_000L; i++) {
            P p = new P((int) i);       // 应该被完全消除
            sum += p.x;
        }
        System.out.println(sum);
    }
}
```

```bash
# 默认（逃逸分析开启）
java -Xlog:gc EscapeTest
# 输出：可能一次 GC 都没有

# 关闭逃逸分析
java -XX:-DoEscapeAnalysis -Xlog:gc EscapeTest
# 输出：大量 Young GC
```

**这个对比实验的价值**：它让你亲眼看到"没在堆上"这件事。

::: warn 逃逸分析的现实局限
逃逸分析听起来像免费的午餐，但它的实际效果比想象中保守：

1. **它只对"被 JIT 编译过的方法"生效。** 解释执行阶段一样会分配。
2. **它对复杂控制流的分析能力有限。** 循环里创建、分支里赋给字段，通常判定为逃逸。
3. **它不跨方法分析（除非内联）。** 如果 `new P()` 在方法 A 里，通过 `inline` 传给了方法 B，只有 B 被内联进来才可能优化。
4. **实际能消除的对象往往本来就很少。** 大量应用的瓶颈在"必须存活的业务对象"，那些不可能被消除。

所以：**不要为了"能栈上分配"而改写代码。** 这个优化是编译器给的，不是你设计出来的。真要提高性能，看第 17 章的方法论。
:::

## 2.5 对象头的秘密

一个对象在内存里长这样：

```text
64 位 JVM（开启压缩指针）：

┌─────────────────────────────────────────┐
│ Mark Word（8 字节）                       │
│  → 哈希码、GC 年龄、锁标志、偏向线程 ID      │
├─────────────────────────────────────────┤
│ Klass Pointer（4 字节，压缩后）            │
│  → 指向 Metaspace 里的类元数据              │
├─────────────────────────────────────────┤
│ 实例字段（按类型对齐）                      │
│  → 父类字段在前，同宽度字段放一起（避免填充） │
├─────────────────────────────────────────┤
│ 对齐填充（保证 8 字节对齐）                 │
└─────────────────────────────────────────┘

最小对象大小：16 字节（8 + 4 + 4 填充）
没开压缩指针：16 字节（8 + 8）
```

**Mark Word 是锁实现的核心**（第 7 章详讲），但这里先记住一件事：**GC 年龄占 4 bit，所以最大值 15。**

**字段重排（Field Reordering）**：HotSpot 会重排字段，把相同宽度的放一起，减少 padding。

```java
class Bad  { byte a; long b; byte c; }   // 8+8+8 = 24 字节（有填充）
class Good { long b; byte a; byte c; }   // 8+1+1+6 = 16 字节
```

这个差异在高频创建的对象上会累积。比如一个每秒创建 100 万个的 DTO，从 24 字节变 16 字节，节省 33% 的年轻代压力。

**用 JOL（Java Object Layout）验证**：

```xml
<dependency>
  <groupId>org.openjdk.jol</groupId>
  <artifactId>jol-core</artifactId>
  <version>0.17</version>
</dependency>
```

```java
import org.openjdk.jol.info.ClassLayout;

public class Layout {
    public static void main(String[] args) {
        System.out.println(ClassLayout.parseClass(Bad.class).toPrintable());
        System.out.println(ClassLayout.parseClass(Good.class).toPrintable());
    }
}
```

输出会明确告诉你每个字段的 offset 和总大小。**这是验证"字段顺序优化"的唯一可靠方法**，别靠算。

## 2.6 分配速率：最值得监控的数字

**分配速率（Allocation Rate）** = 单位时间内分配的总字节数。

这个数字比"堆使用率"有用得多，因为：

- 堆使用率是"结果"，分配速率是"原因"
- 分配速率决定了 Young GC 的频率
- 分配速率突然上升，通常意味着有代码路径在异常地大量创建对象

**怎么测**：

```bash
# 方法一：从 GC 日志算
-Xlog:gc*:file=gc.log
# 每次 Young GC 前后 Eden 的变化量就是这次回收的量
# 用工具（GCViewer / gcplot）直接算出分配速率

# 方法二：JFR（推荐）
jcmd <pid> JFR.start duration=60s filename=/tmp/alloc.jfr settings=profile
# 用 JMC 打开，看 "Allocation" 页签
```

**JFR 的分配采样是按 TLAB 采样的**，开销极低（<1%），可以长时间开着。这比 `jmap -histo` 好得多（后者会 STW）。

**典型的分配速率量级**：

| 场景 | 分配速率 |
|---|---|
| 空闲的 Web 服务 | 50–200 MB/s |
| 中等流量业务 | 500 MB/s – 2 GB/s |
| 高频交易 / 大数据处理 | 5–20 GB/s |
| 病态（内存泄漏前夕） | 无上限 |

**一个 8G 堆，Eden 约 2.7G，分配速率 2GB/s 意味着每秒 1.3 次 Young GC。** 这就是为什么"分配速率"是调优的第一手数据——它直接决定 GC 频率。

**降低分配速率的三个方向**（按收益排序）：

1. **复用对象**：`ThreadLocal` 缓冲、对象池（只对"创建成本高"的对象有意义）
2. **减少装箱**：`Integer`/`Long` 在高频路径上就是垃圾
3. **避免隐式分配**：字符串拼接（`+` 在循环里）、`Stream` 的中间操作、自动装箱的 `Map.computeIfAbsent`

```java
// 反面教材 1：循环里字符串拼接
String s = "";
for (int i = 0; i < 10000; i++) {
    s += i;                    // 每次创建新 StringBuilder 和新 String
}
// 每次 += 分配一个 StringBuilder + 一个 String，约 10000 × 2 个对象

// 正面：用 StringBuilder
StringBuilder sb = new StringBuilder();
for (int i = 0; i < 10000; i++) {
    sb.append(i);
}
String s = sb.toString();       // 只分配一个
```

```java
// 反面教材 2：装箱
Map<String, Integer> counts = new HashMap<>();
for (String k : keys) {
    counts.merge(k, 1, Integer::sum);    // 每次 merge 都可能有 Integer 装箱
}
// 大量临时 Integer 对象

// 如果要极致优化，用第三方原始类型 Map（fastutil / HPPC）
IntMap<String> c = new IntOpenHashMap<>();
```

## 2.7 本章小结

| 主题 | 要点 |
|---|---|
| TLAB | 每线程私有分配缓冲，避免 CAS 竞争；默认占 Eden 1% |
| Young GC 算法 | 复制算法；只搬活对象，成本与存活量成正比 |
| 成本来源 | **不看分配多少，看存活多少** |
| 晋升条件 | 年龄达阈值（默认 15，4bit 上限）/ 动态年龄判定 / 大对象 |
| 动态年龄判定 | 同龄对象总和 > Survivor 一半 → 该年龄及以上全部晋升 |
| 大对象 | `PretenureSizeThreshold` 只对 Serial/ParNew；G1 用 Humongous |
| Humongous | G1 下 > Region 一半的对象，易导致 `to-space exhausted` |
| 逃逸分析 | 不逃逸的对象可能被标量替换，完全不分配 |
| 现实局限 | 只对 JIT 编译的代码生效，不跨方法（除非内联） |
| 对象头 | 8 字节 Mark Word（含 4bit GC 年龄）+ 4 字节 Klass 指针 |
| 字段重排 | 同宽度字段放一起能省 padding，用 JOL 验证 |
| 分配速率 | 最值得监控的数字，直接决定 Young GC 频率 |

下一章讲引用与可达性。这一章解释了一个非常多的困惑：**为什么我明明把对象从 Map 里删了，内存还是不降？** 答案往往不是 GC 有 bug，而是你手里还有另一个"看得见"或"看不见"的引用。
