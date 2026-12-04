<!-- part: 二、类与代码 -->

# 第 5 章　JIT 与编译：那些看不见的乐观假设

Java 快，靠的不是"编译成字节码"（那是解释执行，很慢），而是**运行时把热点代码编译成机器码**。这件事几乎所有 Java 工程师都知道。

但知道这一点，和能解释这几个现象，是两回事：

- 为什么同一个方法，前 10 秒慢，之后就快了？
- 为什么微基准测试和线上的结果差 10 倍？
- 为什么加了日志之后性能变好了？（这不是玄学）
- 为什么 `CodeCache is full` 之后 CPU 不降反而升？
- 为什么同一个服务在 ARM 上比 x86 上慢 25%？

这一章讲 JIT 的实际工作机制，重点在**它的假设和假设失效的代价**。

## 5.1 分层编译：五级阶梯

HotSpot 有两个编译器：

- **C1（Client Compiler）**：编译快，优化少，适合对启动速度敏感的场景
- **C2（Server Compiler）**：编译慢（慢几十倍），优化激进，能生成接近 C 的代码

JDK 7 引入**分层编译（Tiered Compilation）**，JDK 8 之后默认开启。

**五个编译层次：**

| 级别 | 编译器 | 优化程度 | 触发条件（大概） | 用途 |
|---|---|---|---|---|
| 0 | 无（解释器） | — | 方法首次执行 | 立刻能跑 |
| 1 | C1 | 轻量优化，无 profiling | 简单方法 | 快速产出可用代码 |
| 2 | C1 | 轻量优化 + 有限 profiling | 调用次数少 | 过渡 |
| 3 | C1 | 完整 profiling | 中等热度 | 收集数据 |
| 4 | C2 | 完全优化 | 调用次数多（约 10000 次） | 最终形态 |

```text
方法第一次调用
    ↓
[0] 解释执行，同时计数
    ↓ 计数达阈值（约 1500 次）
[3] C1 编译 + 收集 profiling 数据
    ↓ 继续执行，profiling 数据累积
    ↓ 计数达阈值（约 10000 次）
[4] C2 编译（用 profiling 数据做激进优化）
    ↓
最终高效执行
```

**这个阶梯的意义：** 早期用 C1 快速产出"还不错"的代码（不用等 C2 慢慢编译），等热度上来了再用 C2 榨取极限性能。

**代价：** 编译本身消耗 CPU 和内存（代码缓存）。所以"预热"成本是真实存在的。

**相关参数：**

```bash
-XX:+TieredCompilation              # JDK 8+ 默认开启
-XX:TieredStopAtLevel=1             # 只用 C1（适合短命进程、快速启动）
-XX:Tier3InvocationThreshold=200    # C1 完整 profiled 的阈值
-XX:Tier4InvocationThreshold=5000   # C2 的阈值
```

**注意 `TieredStopAtLevel=1`**：这是**短命进程的救命参数**。一个只跑 30 秒的批处理任务，用 C2 完全是浪费（编译时间比执行时间还长）。这种场景下关闭 C2 能显著减少启动时间。

## 5.2 内联：所有优化的基础

如果只能记一个 JIT 优化，记**方法内联**。

**为什么它最重要：** 因为几乎所有其他优化（逃逸分析、常量传播、死代码消除、锁消除）都需要**看到跨方法的信息**才能做。如果方法调用不被内联，编译器就只能在方法边界内优化。

```java
// 原始代码
int total = 0;
for (int i = 0; i < 1000; i++) {
    total += getValue(i);
}
int getValue(int i) { return i * 2; }

// 内联后
int total = 0;
for (int i = 0; i < 1000; i++) {
    total += i * 2;          // 方法调用消失，可以继续做强度削减等优化
}
```

**内联的判定标准：**

```bash
# C2 内联的方法字节码大小上限（默认 35 字节）
-XX:FreqInlineSize=325              # 热点方法的上限（JDK 17 默认 325）
-XX:MaxInlineSize=35                # 普通方法的上限
-XX:InlineSmallCode=2500            # 已编译方法的内联阈值

# 内联深度
-XX:MaxInlineLevel=15               # 最多内联几层
```

**为什么默认值这么小（35 字节）？** 因为内联会让代码膨胀。如果无限制内联，代码缓存会瞬间爆掉，反而变慢。

**这也是"方法拆小一点"的一个真实收益**：小方法更容易被内联。

**观察内联是否发生：**

```bash
-XX:+UnlockDiagnosticVMOptions
-XX:+PrintInlining
```

输出示例：

```text
@ 12   com.example.Calc::getValue (5 bytes)   inline (hot)
@ 20   com.example.Util::format (120 bytes)   too big
@ 28   com.example.Cache::get (48 bytes)      hot method too big
```

`too big` 就是没内联。这时把方法拆小，或者调大 `FreqInlineSize`（但要小心代码缓存）。

## 5.3 去虚拟化：假设"现在是这样，以后也这样"

这是 JIT 最强大也最危险的一类优化。

**问题**：Java 的方法调用默认是虚调用（查虚表）。这比直接调用慢。

```java
interface Shape { double area(); }

// 调用点
void print(Shape s) {
    System.out.println(s.area());    // 虚调用，运行时才知道具体类型
}
```

**JIT 的乐观优化：**

编译器观察这个调用点，发现 10000 次调用里 9999 次是 `Circle`。于是它**假设以后也是 `Circle`**，生成：

```text
if (s.getClass() == Circle.class) {
    // 直接调用 Circle.area()，不用查虚表
} else {
    // 罕见路径：必须重新编译（逆优化）
}
```

这就是**类型检查 + 直接调用**，比查虚表快 3–5 倍。

**内联也需要去虚拟化。** 如果不知道具体类型，就无法内联 `area()` 的实现。所以去虚拟化是内联虚方法的前提。

**这个假设被打破时会怎样？**

```java
// 传入第一个 Square
print(new Square(5));     // 触发逆优化（Deoptimization）
```

JVM 会：
1. 停止执行已编译的代码
2. 回到解释器（或 C1 代码）
3. 重新收集 profiling 数据
4. 如果新类型稳定了，重新编译

**这个过程叫逆优化。** 它本身不便宜，而且会**丢失所有已做的优化**。

::: warn 频繁逆优化是一个隐蔽的性能问题
**症状**：CPU 使用率高，但吞吐量上不去。GC 日志正常，慢查询也没有。`-XX:+PrintCompilation` 里能看到大量 "made not entrant"。

**根因**：某个热点方法的调用类型在交替变化，导致 JIT 在编译 → 逆优化 → 重编译之间反复循环。

**典型代码：**

```java
// 参数类型在两个实现间交替
void process(List<String> list) {
    // 有时传 ArrayList，有时传 LinkedList
    // 有时传 Collections.unmodifiableList() 包装的
    for (String s : list) { ... }   // iterator() 是虚调用
}
```

如果每次请求的 `list` 实现类型不同，去虚拟化就永远不稳定。

**诊断：**

```bash
-XX:+PrintCompilation
# 观察输出里是否有同一个方法反复出现
#  2841   92  3   com.example.Svc::process (45 bytes)
#  3102   92  4   com.example.Svc::process (45 bytes)   made not entrant
#  3455  108  3   com.example.Svc::process (45 bytes)
```

同一个方法编号（92）反复编译、反复 `made not entrant`，就是逆优化抖动。

**修法**：统一类型。比如在方法入口做一次转换：

```java
void process(Collection<String> input) {
    List<String> list = new ArrayList<>(input);   // 统一成 ArrayList
    // 之后所有操作都基于确定的 ArrayList
}
```

代价是一次拷贝，收益是稳定的 JIT 优化。在热点路径上通常值得。
:::

## 5.4 代码缓存：那个不报错的地方

**先把结论放前面：代码缓存满了之后，JVM 不会抛异常，只会静默降级。这是 JVM 里最危险的失败模式之一。**

### 5.4.1 代码缓存里存什么

| 内容 | 说明 | 大小占比 |
|---|---|---|
| C1 编译的代码 | 轻量优化的机器码 | 小 |
| C2 编译的代码 | 高度优化的机器码 | 大（主体） |
| 存根（Stub） | 解释器跳转、异常处理、JNI 调用的胶水代码 | 固定 |
| Profiling 数据 | 类型分布、分支频率 | 小 |

**默认大小：**

```bash
# JDK 8
-XX:ReservedCodeCacheSize=240m      # 默认 240MB
-XX:InitialCodeCacheSize=2.4m

# JDK 17+（分层编译下）
# 保留区 240MB，非方法区 5MB
```

### 5.4.2 满了会怎样

**JVM 的行为是渐进的：**

```text
使用率 < 80%   正常工作
使用率 80–90%  开始清理（sweep），回收不再使用的方法
使用率 > 90%   打印警告：CodeCache is full. Compiler has been disabled.
使用率 100%    完全停止 JIT，所有新代码解释执行
```

**关键点：不抛异常。** 服务继续跑，日志里只有一行 WARNING（而且很多日志配置把 WARNING 过滤掉了）。

**症状识别：**

```bash
# 1. 看使用率
jcmd <pid> Compiler.codecache
# CodeCache: size=245760Kb used=243712Kb max_used=243712Kb free=2048Kb
#                                                        ^^^^^^^^ 只剩 2MB
```

```bash
# 2. 看日志里有没有这行
grep -i "codecache is full" /path/to/app.log
grep -i "Compiler has been disabled" /path/to/app.log
```

```bash
# 3. 看 JIT 编译线程是否还活着
jcmd <pid> Compiler.queue
# 如果 queue 一直是 0 且编译数不再增长 → JIT 已停
```

```bash
# 4. 最直接的证据：CPU 高但吞吐低
#    因为解释执行比编译执行慢 5-10 倍
```

### 5.4.3 为什么会满

**三个原因：**

**原因一：应用太大了。** 一个大型 Spring Boot 应用，加上 Spring、Hibernate、Jackson、各种框架，方法数轻易上十万。全编译一遍，代码缓存不够。

**原因二：动态生成代码太多。** 大量使用 CGLIB、ByteBuddy、Groovy、JSP 编译、表达式引擎（SpEL/OGNL）。每次生成新类就有新代码要编译。

**原因三：ARM 平台（重要，第 14 章详讲）。** ARM 的机器码比 x86 大 10–30%：

- ARM 是定长指令（4 字节），x86 是变长（1–15 字节）
- ARM 需要更多指令完成同样的工作（比如乘加、地址计算）
- ARM 有更多寄存器，但指令编码更占空间

**所以同样的代码，ARM 上需要更大的代码缓存。**

### 5.4.4 怎么配

```bash
# 通用建议
-XX:ReservedCodeCacheSize=512m

# 大型应用 / 大量动态代码
-XX:ReservedCodeCacheSize=1g

# ARM 平台
-XX:ReservedCodeCacheSize=512m     # 至少，可能是 768m
-XX:InitialCodeCacheSize=128m      # 避免启动阶段反复扩容

# 分段配置（JDK 8，非分层编译时有用）
# JDK 9+ 用分段缓存，一般不用手动设
```

**注意：代码缓存是"保留"还是"提交"？**

`ReservedCodeCacheSize` 是**保留（reserve）虚拟地址空间**，实际提交（commit）是用多少占多少。所以设 512m 不会立刻占 512m 物理内存，但会占虚拟地址空间。

**这也是为什么"设大一点"的成本很低** —— 只用到的部分才占物理内存。

::: warn 一个真实的代码缓存事故
某金融系统的风控服务，上线三个月后开始变慢。CPU 从 40% 涨到 85%，吞吐量下降了 60%，但没有任何报错。

排查了三天（GC 正常、慢 SQL 没有、网络正常），最后在日志里翻到一行：

```text
CodeCache is full. Compiler has been disabled.
```

这行日志从第 47 天就开始出现了，但日志级别是 WARNING，他们的日志配置只采集 ERROR。

**根因**：这个服务用了大量 Groovy 脚本（风控规则动态配置），每个规则编译一次就产生一批新方法。规则越加越多，代码缓存被填满。

**修法**：
1. `ReservedCodeCacheSize` 从默认 240m 调到 768m
2. 给 Groovy 脚本加了 LRU 缓存（最多缓存 200 个编译结果）
3. 加了代码缓存使用率的监控告警（阈值 85%）

**这个案例的教训**：**"不报错"的问题最难查**，因为所有人的排查思路都是"找报错"。
:::

## 5.5 逆优化：假设被打破的代价

**逆优化（Deoptimization）** 是 JIT 撤销已编译代码、回到解释器执行的过程。

**它是正常的**，每个应用启动阶段都会有。问题是**频繁**逆优化的开销。

### 5.5.1 什么时候会逆优化

| 触发原因 | 例子 |
|---|---|
| 类型假设失效 | 虚调用点遇到新类型 |
| 分支预测失效 | `if` 突然走另一条路 |
| 类加载使假设失效 | 新加载的子类让"唯一实现"假设不成立 |
| 数组越界假设失效 | 某个不常越界的地方越界了 |
| 空指针假设失效 | 某处从不 null 的地方出现 null |
| 代码失效（made not entrant） | 依赖的类被重新定义 |

### 5.5.2 怎么观察

```bash
-XX:+PrintCompilation
```

输出格式：

```text
  时间  编译ID 级别  方法名                            状态
  120    45    3    com.example.Foo::bar (35 bytes)
  890    45    4    com.example.Foo::bar (35 bytes)
 1203    45    4    com.example.Foo::bar (35 bytes)   made not entrant
 1500    89    3    com.example.Foo::bar (35 bytes)
```

**`made not entrant` 就是逆优化的标志。** 同一个编译 ID 反复出现 `made not entrant`，说明这段代码的假设一直不稳定。

**统计逆优化次数：**

```bash
# JMX 有专门的计数器
# java.lang.management.CompilationMXBean 没有直接给
# 但 JFR 有
jcmd <pid> JFR.start duration=60s filename=/tmp/jit.jfr settings=profile
# 在 JMC 里看 "Compilation" 页签，有 Deoptimization 事件
```

### 5.5.3 一个反直觉的例子

**"加了日志性能变好"的真相：**

```java
// 原始代码
public void process(List<Item> items) {
    for (Item i : items) {
        handle(i);
    }
}

// 加了日志之后
public void process(List<Item> items) {
    log.debug("processing {} items", items.size());   // ← 这行
    for (Item i : items) {
        handle(i);
    }
}
```

为什么变快了？

**可能性一（最常见）：加了日志后触发了 JIT 提前编译。** 日志调用让方法的执行计数增长更快（额外的调用），更早达到 C1/C2 阈值。

**可能性二：改变了内联决策。** 方法变大，可能从"被内联"变成"不被内联"，反而避免了某些优化冲突。

**可能性三：纯巧合。** 部署时间、流量变化、GC 时机改变。

**这三个都不是"日志让它变快"**，而是"你观察到的时间点正好在性能曲线上不同位置"。所以：

**绝不要用"加了一行代码，性能提升了"作为结论。** 必须重复测量（第 17 章）。

## 5.6 微基准测试的陷阱

这一节单独讲，因为它是"JIT 知识"最实用的落点。

**错误示范：**

```java
public class BadBenchmark {
    public static void main(String[] args) {
        long start = System.nanoTime();
        int sum = 0;
        for (int i = 0; i < 1_000_000; i++) {
            sum += compute(i);
        }
        long end = System.nanoTime();
        System.out.println("耗时: " + (end - start) / 1_000_000 + " ms");
    }

    static int compute(int x) { return x * 2; }
}
```

这段代码有五个独立的问题：

**问题 1：没有预热。** 前 1 万次调用是解释执行，后面才是编译执行。测到的是混合体。

**问题 2：死代码消除。** `sum` 算完就丢，C2 可能把整个循环删掉。你测的是"空循环"。

**问题 3：常量折叠。** `compute` 是纯函数，如果 `i` 的范围确定，C2 可能直接算出结果。

**问题 4：栈上替换（OSR）。** 循环体内会被 OSR 编译，但 OSR 版本和普通编译版本性能不同。

**问题 5：只跑一次。** 没有统计波动，一次测量不可信。

**正确做法：用 JMH。**

```xml
<dependency>
    <groupId>org.openjdk.jmh</groupId>
    <artifactId>jmh-core</artifactId>
    <version>1.37</version>
</dependency>
<dependency>
    <groupId>org.openjdk.jmh</groupId>
    <artifactId>jmh-generator-annprocess</artifactId>
    <version>1.37</version>
    <scope>provided</scope>
</dependency>
```

```java
import org.openjdk.jmh.annotations.*;
import java.util.concurrent.TimeUnit;

@State(Scope.Thread)
@BenchmarkMode(Mode.AverageTime)
@OutputTimeUnit(TimeUnit.NANOSECONDS)
@Warmup(iterations = 5, time = 1)          // 预热 5 轮
@Measurement(iterations = 10, time = 1)    // 测量 10 轮
@Fork(3)                                    // fork 3 个独立 JVM
public class MyBenchmark {

    private int x;

    @Setup
    public void setup() { x = 42; }

    @Benchmark
    public int baseline() { return x; }

    @Benchmark
    public int multiply() { return x * 2; }

    @Benchmark
    public int withAllocation() {
        int[] arr = new int[16];       // 会被逃逸分析消除吗？
        arr[0] = x;
        return arr[0] * 2;
    }
}
```

**JMH 帮你解决的问题：**

| 问题 | JMH 的处理 |
|---|---|
| 没预热 | `@Warmup` 显式预热 |
| 死代码消除 | 用 `Blackhole` 消费结果 |
| 常量折叠 | `@State` 让值在运行时才确定 |
| OSR | 多轮迭代后测量 |
| 单次不可信 | `@Fork` + 多轮 + 统计 |
| 编译未完成 | `@Fork` 保证独立进程 |

**运行：**

```bash
mvn clean package
java -jar target/benchmarks.jar
```

输出：

```text
Benchmark                    Mode  Cnt   Score   Error  Units
MyBenchmark.baseline         avgt   30   1.204 ± 0.021  ns/op
MyBenchmark.multiply         avgt   30   1.198 ± 0.015  ns/op
MyBenchmark.withAllocation   avgt   30   1.203 ± 0.018  ns/op
```

**注意 `withAllocation` 和 `baseline` 几乎一样快** —— 说明逃逸分析把这个数组完全消除了。这正是第 2 章讲的标量替换的实际效果。

::: do 动手试试：验证你猜的"性能瓶颈"
先猜一个结论，然后用 JMH 验证。

比如猜："`String.format` 比字符串拼接慢"。

```java
@Benchmark
public String concat() {
    return "a=" + a + ", b=" + b;
}

@Benchmark
public String format() {
    return String.format("a=%d, b=%d", a, b);
}
```

跑出来看差值。一般会差 5–10 倍。

**这个练习的价值不在于知道答案，而在于建立"先量再改"的习惯——以及知道"没有 JMH 的数字都不可信"。**
:::

## 5.7 本章小结

| 主题 | 要点 |
|---|---|
| 分层编译 | 0 解释 → 3 C1+profiling → 4 C2；阶梯式提升 |
| 短命进程 | `-XX:TieredStopAtLevel=1` 省掉 C2 的编译开销 |
| 内联 | 所有优化的基础；默认 35 字节，热点 325 字节 |
| 方法拆小 | 真实收益是"更容易被内联" |
| 去虚拟化 | 假设"类型不变"，换取直接调用 |
| 逆优化 | 假设失效的代价；频繁发生 = 性能抖动 |
| 识别逆优化 | `-XX:+PrintCompilation` 里的 `made not entrant` |
| 代码缓存满 | **不报错**，JIT 停摆，性能掉 5–10 倍 |
| 代码缓存大小 | 默认 240MB；ARM 要 512MB+；大型应用 1G |
| 代码缓存代价 | 只是 reserve 地址空间，实际用多少占多少 |
| 微基准 | 必须用 JMH；手写的 `System.nanoTime()` 全部不可信 |

第二部分（类与代码）结束。下一部分进入并发——**线程栈的账、锁的升级、以及 JMM 那些反直觉的规则**。
