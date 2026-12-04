<!-- part: 二、类与代码 -->

# 第 4 章　类加载：双亲委派、打破它，以及泄漏的根源

类加载是 JVM 里最"看起来懂了其实没懂"的一块。

教科书上写：加载 → 验证 → 准备 → 解析 → 初始化，双亲委派，父加载器优先。背得下来，但遇到这几个问题时全废：

- 同一个类，`instanceof` 返回 false，明明类名一样
- Tomcat 部署两个应用，一个的 Spring 是 4.x，另一个 5.x，怎么做到的
- `OutOfMemoryError: Metaspace` 但代码里没有动态生成类
- 热部署十次之后应用启动就报 Metaspace OOM，必须重启 Tomcat

这些问题的答案都在**"谁加载了这个类"**上。类在 JVM 里的唯一标识是 **`ClassLoader + 全限定名`**，不是全限定名。

这一章讲清楚这件事。

## 4.1 类的生命周期

一个类从 `.class` 文件到能用，要经过七步：

```text
加载 → 验证 → 准备 → 解析 → 初始化 → 使用 → 卸载
 └────────── 链接 ──────────┘
```

**前五步的顺序是固定的**（解析可以在初始化之后，为了支持动态绑定），但每一步做的事不同。

### 4.1.1 加载（Loading）

**做什么**：找到 `.class` 文件的二进制字节流，生成一个代表该类的 `Class` 对象。

三件事：
1. 通过全限定名获取二进制字节流（从哪来？文件、jar、网络、动态生成——这是"打破双亲委派"的入口）
2. 把字节流转成方法区的运行时数据结构
3. 在堆里生成一个 `java.lang.Class` 对象，作为方法区数据的访问入口

**注意第二步和第三步的分离**：类的元数据在元空间，但 `Class` 对象在堆里。所以 `jmap -histo` 能看到 `java.lang.Class` 实例（数量 = 加载的类数）。

### 4.1.2 验证（Verification）

**做什么**：确保字节流符合规范，不会危害 JVM。

四类验证：
- 文件格式验证（魔数 `0xCAFEBABE`、版本号）
- 元数据验证（有没有父类、有没有覆盖 final 方法）
- 字节码验证（最复杂，数据流和控制流分析）
- 符号引用验证（引用的类/方法是否存在）

**这一步是可以关掉的**（`-Xverify:none`），但**绝对不要关**——它是 JVM 的安全边界。

### 4.1.3 准备（Preparation）

**做什么**：为静态变量分配内存并设**零值**。

```java
public static int value = 123;
```

准备阶段之后，`value` 是 **0**，不是 123。赋值 123 在初始化阶段。

**但 `static final` 常量是例外：**

```java
public static final int MAX = 1000;
```

`MAX` 在准备阶段就是 1000，因为它是编译期常量（`ConstantValue` 属性）。

### 4.1.4 解析（Resolution）

**做什么**：把常量池里的符号引用替换成直接引用。

符号引用 = 字符串（"com.example.Foo.bar"），直接引用 = 内存地址或偏移量。

解析可能发生在初始化之后（支持动态绑定/晚期绑定），所以这一步的顺序不严格。

### 4.1.5 初始化（Initialization）

**做什么**：执行 `<clinit>()` 方法，即静态初始化块和静态变量赋值。

```java
public class Init {
    static int a = 1;                       // ①
    static {                                // ②
        System.out.println("static block");
    }
    static int b = a + 1;                   // ③
}
// <clinit> 按源码顺序执行：① → ② → ③
```

**触发的六个时机（有且只有这六个）：**

1. `new`、读取/设置静态字段、调用静态方法
2. 反射调用（`Class.forName` 默认初始化）
3. 初始化子类时，父类先初始化
4. 虚拟机启动时的主类（含 `main`）
5. `MethodHandle` / `VarHandle` 解析
6. 接口的实现类初始化时（如果接口有 default 方法）

**不触发的常见情况：**

```java
// 通过子类访问父类的静态字段，只初始化父类
class Parent { static int x = 1; }
class Child extends Parent {}
Child.x;                 // 只触发 Parent 初始化，Child 不初始化

// 定义数组不初始化
Parent[] arr = new Parent[10];    // Parent 不初始化

// 常量在编译期已确定，不触发
System.out.println(Parent.CONST);  // CONST 是 static final 基本类型 → 不初始化
```

**最后一个最容易出 bug**：常量被内联进了调用方的 class 文件，改了常量不重新编译调用方，就看不到新值。

::: warn 一个真实的"改了没生效"
```java
// 模块 A
public class Constants {
    public static final String VERSION = "1.0";
}

// 模块 B
System.out.println(Constants.VERSION);   // 编译时直接内联成 "1.0"
```

把 A 改成 `"2.0"`，重新编译 A，但不重新编译 B。

结果：B 依然打印 `"1.0"`。因为 `"1.0"` 这个字面量已经写死在 B 的 class 文件里了。

**这不是 JVM 的 bug，是常量传播（constant folding）的正常行为。** 但它在多模块项目里造成过无数次"我明明改了"的争执。

规避：不要跨模块用 `public static final` 暴露"可能变的"配置。用配置文件或者 `static final` 包装成方法调用。
:::

### 4.1.6 卸载（Unloading）

**条件（三个必须同时满足）：**

1. 该类的**所有实例**都已被回收
2. 该类的 **`Class` 对象**没有引用（没有被反射、没有被其他地方持有）
3. 该类的 **`ClassLoader`** 已被回收

**第三个条件是关键，也是所有"类泄漏"的根源。**

因为 ClassLoader 和它加载的类是**双向引用**的：

```text
ClassLoader ←→ Class ←→ 类的静态字段 ←→ 对象实例
```

只要 ClassLoader 活着，它加载的所有类就活着；只要类活着，它的静态字段引用的对象就活着。

**启动类加载器（Bootstrap）和系统类加载器（App）加载的类，几乎永远不会卸载**——因为它们对应的 ClassLoader 活到 JVM 结束。

**只有自定义 ClassLoader 加载的类才可能卸载。** 这解释了为什么 Tomcat 的热部署（每个应用一个 WebappClassLoader）会有类泄漏问题。

## 4.2 双亲委派模型

**规则：** 一个 ClassLoader 收到加载请求时，先委派给父加载器；父加载器加载不了，才自己加载。

```text
        Bootstrap ClassLoader（C++ 实现，加载 rt.jar / java.base）
                ↑
        Extension / Platform ClassLoader（加载 ext / jdk 模块）
                ↑
        Application ClassLoader（加载 classpath）
                ↑
        Custom ClassLoader（自定义）
```

**为什么这么设计：**

1. **安全**：你自己写一个 `java.lang.String`，永远无法被加载，因为 Bootstrap 已经加载了。防止核心类被篡改。
2. **避免重复**：同一个类在多个 classpath 出现时，只有一个版本生效。

```java
// 验证：自己写的 String 不会被加载
package java.lang;
public class String {
    static {
        System.out.println("我的 String 被加载了！");
    }
}
// 运行结果：什么都没打印。因为 Bootstrap 先加载了真正的 String
```

**实现很简单：**

```java
protected Class<?> loadClass(String name, boolean resolve) {
    synchronized (getClassLoadingLock(name)) {
        Class<?> c = findLoadedClass(name);        // 1. 已加载？
        if (c == null) {
            try {
                if (parent != null) {
                    c = parent.loadClass(name, false);   // 2. 委派父
                } else {
                    c = findBootstrapClassOrNull(name);
                }
            } catch (ClassNotFoundException e) { }
            if (c == null) {
                c = findClass(name);               // 3. 自己加载
            }
        }
        if (resolve) resolveClass(c);
        return c;
    }
}
```

**注意那个 `synchronized (getClassLoadingLock(name))`：** 锁的粒度是**每个类名一把锁**（JDK 7 之后优化），不是整个 ClassLoader 一把锁。这个优化让并发加载不同类时不互相阻塞。

## 4.3 打破双亲委派：三种场景

双亲委派不是强制规范，是推荐做法。有三种情况必须打破它。

### 4.3.1 场景一：SPI（Service Provider Interface）

**问题**：`java.sql.Driver` 接口在 `java.base` 里（Bootstrap 加载），但实现类（如 `com.mysql.cj.jdbc.Driver`）在 classpath 上（App 加载）。Bootstrap 加载器**看不到 classpath**，怎么加载实现类？

**解法：线程上下文类加载器（TCCL）。**

```java
// DriverManager 的初始化（简化）
static {
    ServiceLoader<Driver> loadedDrivers = ServiceLoader.load(Driver.class);
    // ServiceLoader 内部用 Thread.currentThread().getContextClassLoader()
    // 而不是 DriverManager 自己的 ClassLoader
}
```

**TCCL 是"打破双亲委派的官方后门"。** 它让父加载器能"借用"子加载器的能力。

```java
// 手动设置 TCCL 的典型场景：框架里需要加载用户代码
Thread t = Thread.currentThread();
ClassLoader old = t.getContextClassLoader();
try {
    t.setContextClassLoader(userClassLoader);
    // 这里 SPI 能找到用户提供的实现
} finally {
    t.setContextClassLoader(old);      // 必须恢复！
}
```

**忘记恢复 TCCL 是一个隐蔽的 bug 源**，尤其在容器和线程池里。

### 4.3.2 场景二：应用隔离（Tomcat）

**问题**：同一个 Tomcat 里跑两个应用，A 用 Spring 4.x，B 用 Spring 5.x，同一个类名 `org.springframework.core.X` 两个版本都要能用。

**解法**：每个 Web 应用一个独立的 `WebappClassLoader`，且**它自己先加载，找不到才委派父**（子优先）。

```java
// Tomcat 的 WebappClassLoader.loadClass（简化逻辑）
public Class<?> loadClass(String name) {
    // 1. 先看本地仓库（WEB-INF/classes, WEB-INF/lib）
    Class<?> c = findLoadedClass(name);
    if (c != null) return c;

    // 2. 关键：先自己找，不委派
    try {
        c = findClass(name);        // 只在本地找
        if (c != null) return c;
    } catch (ClassNotFoundException e) { }

    // 3. 找不到才委派给父
    return super.loadClass(name);
}
```

**"子优先"是打破双亲委派的标准做法，也是 Tomcat 能部署多版本应用的根本原因。**

但也带来一个问题：**JVM 的核心类必须委派**。所以 Tomcat 有一个"不委派也不本地"的过滤列表：

```java
// 这些包必须先委派给父（不能自己加载）
private static final String[] PACKAGE_TRIGGER = {
    "javax.", "java.", "sun.", "org.xml.", "org.w3c.", "jdk."
};
```

**这个列表是很多"诡异 ClassCastException"的来源。** 如果你把某个库的包改名成 `javax.*` 下的，就可能被强制委派到父加载器，加载到另一个版本。

### 4.3.3 场景三：热部署与插件

**问题**：要在不重启 JVM 的情况下替换一个模块的实现。

**解法**：新建一个 ClassLoader 加载新版本，把旧 ClassLoader 的引用全部丢弃，让它被回收。

```java
public class PluginLoader extends URLClassLoader {
    public PluginLoader(URL[] urls, ClassLoader parent) {
        super(urls, parent);
    }

    @Override
    protected Class<?> loadClass(String name, boolean resolve) {
        // 插件自己的类先本地加载（子优先）
        Class<?> c = findLoadedClass(name);
        if (c == null) {
            try {
                c = findClass(name);
            } catch (ClassNotFoundException e) {
                c = super.loadClass(name, resolve);
            }
        }
        return c;
    }
}
```

**关键是"能否真的回收"**。这依赖三个条件（4.1.6 那三条），而实际项目里几乎总有一条不满足。

**常见的"回收不掉"的原因：**

| 原因 | 检查方法 |
|---|---|
| 旧 ClassLoader 被 ThreadLocal 持有 | `jcmd GC.class_histogram \| grep ClassLoader` |
| 旧类的线程没停 | `jcmd Thread.print` 找旧模块的线程名 |
| JDBC Driver 没注销 | `DriverManager.getDrivers()` |
| 定时器/线程池没关 | 检查 `ScheduledExecutorService` |
| 静态字段被父加载器的类持有 | 内存分析找 static 引用 |

**这就是 Tomcat 重启后 Metaspace 不降的原因。** Tomcat 自己在 `WebappClassLoaderBase.clearReferences()` 里做了一堆清理（这是 Tomcat 最复杂的代码之一），但总有清理不到的。

## 4.4 类加载器的实际排查

### 4.4.1 看有哪些 ClassLoader

```bash
# 方法一：jcmd 的 class_stats（需要 unlock 诊断）
jcmd <pid> GC.class_stats -all | head -50

# 方法二：看 Class 对象数量
jcmd <pid> GC.class_histogram | grep -E "ClassLoader|java.lang.Class"

# 方法三：对比两次，看哪个在涨
```

**推荐的方法是自己写一个 JMX 查询：**

```java
// 统计每个 ClassLoader 加载了多少类
import java.lang.management.*;
import java.util.*;

public class LoaderStat {
    public static void main(String[] args) throws Exception {
        Map<ClassLoader, Integer> counts = new IdentityHashMap<>();
        ClassLoadingMXBean mx = ManagementFactory.getClassLoadingMXBean();
        System.out.println("Loaded classes: " + mx.getLoadedClassCount());
        System.out.println("Total loaded  : " + mx.getTotalLoadedClassCount());
        System.out.println("Unloaded      : " + mx.getUnloadedClassCount());
    }
}
```

**关键指标是 `getUnloadedClassCount()`。** 如果热部署了十次，这个数字一直是 0，就说明类从来没被卸载过。

### 4.4.2 同一个类"不是同一个类"

这是类加载的第一个经典问题：

```java
// 用两个不同的 ClassLoader 加载同一个 class 文件
ClassLoader l1 = new URLClassLoader(new URL[]{url}, null);
ClassLoader l2 = new URLClassLoader(new URL[]{url}, null);

Class<?> c1 = l1.loadClass("com.example.Foo");
Class<?> c2 = l2.loadClass("com.example.Foo");

System.out.println(c1 == c2);                          // false
System.out.println(c1.equals(c2));                     // false
System.out.println(c1.newInstance() instanceof Foo);   // false！
```

**结果：同一个类，两个 Class 对象，互相不能赋值。**

这就是 `ClassCastException: com.example.Foo cannot be cast to com.example.Foo` 的成因——**类名一样但加载器不一样，JVM 认为是两个完全不同的类。**

**诊断：**

```java
// 打印一个对象的类的加载器
obj.getClass().getClassLoader()

// 打印这个类是从哪来的
obj.getClass().getProtectionDomain().getCodeSource().getLocation()
```

第二行极其有用。它直接告诉你这个类来自哪个 jar。

::: warn 一个真实的类冲突排查
某系统报 `NoSuchMethodError: com.foo.Bar.baz()V`，但 `javap` 看那个 jar 里明明有 `baz()`。

排查过程：

```java
// 1. 打印加载来源
System.out.println(Bar.class.getProtectionDomain()
                     .getCodeSource().getLocation());
// 输出：file:/opt/app/lib/bar-core-1.2.0.jar   ← 老版本！
```

**根因**：应用依赖 `bar-core-2.0.0.jar`，但另一个库（比如中间件的某个 jar）传递依赖了 `1.2.0`，而且它排在 classpath 前面。

JVM 加载类时按 classpath 顺序找，找到第一个就返回。所以老版本赢了。

**排查方法：**

```bash
# 用 mvn 看依赖树
mvn dependency:tree -Dincludes=com.foo:bar-core

# 或直接看 classpath 里有多少个同名类
find /opt/app/lib -name "*.jar" | while read j; do
  if unzip -l "$j" 2>/dev/null | grep -q "com/foo/Bar.class"; then
    echo "$j"
  fi
done
```

**这个脚本在处理"到底哪个 jar 提供了这个类"时非常有用。** 尤其是在几十个 jar 的依赖地狱里。
:::

### 4.4.3 Metaspace 泄漏的判定

**症状**：`OutOfMemoryError: Metaspace`，或者 Metaspace 持续增长不回落。

**排查顺序：**

```bash
# 第一步：看类数量的增长趋势
jcmd <pid> GC.class_histogram | wc -l
# 或者看 NMT
jcmd <pid> VM.native_memory summary | grep -A1 "Class"

# 第二步：找哪个 ClassLoader 在涨
jcmd <pid> GC.class_histogram | grep -i classloader
# 输出可能是：
#  12  483012  sun.reflect.DelegatingClassLoader
#   8  120400  org.apache.catalina.loader.ParallelWebappClassLoader
#   1   18200  jdk.internal.loader.ClassLoaders$AppClassLoader

# 第三步：如果是 DelegatingClassLoader 很多 → 反射/动态代理问题
```

**`DelegatingClassLoader` 数量巨大是一个特定问题：**

每当 JVM 通过反射调用一个方法，并且调用次数超过 `-Dsun.reflect.inflationThreshold`（默认 15）时，会生成一个"动态生成的访问器类"，由 `DelegatingClassLoader` 加载。

如果应用大量使用反射（Spring、MyBatis、各种框架都有），并且加载了大量不同的类，这些 DelegatingClassLoader 会累积。

```bash
# 关掉反射膨胀（用原生方法调用，慢一点但不生成类）
-Dsun.reflect.inflationThreshold=0

# 或者用新的反射实现（JDK 18+ 默认）
-Djdk.reflect.useDirectMethodHandle=true
```

## 4.5 本章小结

| 主题 | 要点 |
|---|---|
| 类的唯一标识 | **ClassLoader + 全限定名**，不是全限定名 |
| 准备阶段 | 静态变量先设零值，`static final` 常量才是真实值 |
| 初始化触发 | 只有六个时机；访问父类静态字段不初始化子类 |
| 常量传播 | `static final` 会被内联进调用方 class，改了不重编看不到 |
| 卸载条件 | 实例全回收 + Class 无引用 + **ClassLoader 已回收** |
| 双亲委派 | 父先加载；目的是安全和去重 |
| 打破方式一 | SPI 用 TCCL（`Thread.currentThread().getContextClassLoader()`） |
| 打破方式二 | Tomcat 子优先 + 必须委派的包列表（`javax.`/`java.`/`sun.`） |
| 打破方式三 | 热部署新建 ClassLoader，旧的要能回收 |
| 类冲突诊断 | `getProtectionDomain().getCodeSource().getLocation()` |
| Metaspace 泄漏 | 先看 `getUnloadedClassCount()` 是否为 0 |
| DelegatingClassLoader | 反射膨胀生成，数量巨大是反射滥用 |

下一章讲 JIT。那是 JVM 里最"黑科技"的部分，也是性能调优里最容易被误解的部分——**JIT 做的每一个优化，背后都有一个乐观假设，而逆优化就是假设被打破的代价。**
