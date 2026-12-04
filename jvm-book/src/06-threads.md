<!-- part: 三、并发 -->

# 第 6 章　线程与栈：`unable to create new native thread` 到底缺什么

这个错误信息是 JVM 里最误导人的一条：

```text
java.lang.OutOfMemoryError: unable to create new native thread
```

它带着 `OutOfMemoryError`，所以所有人第一反应都是"内存不够，加内存"。但实际原因可能是：

- 进程的线程数达到了 `ulimit -u` 限制（最常见，而且加内存没用）
- 进程的虚拟内存用完了（每线程 1MB 栈 + 各种保护页）
- 容器里的 `pids` 配额到了
- 内核的 `threads-max` 或 `pid_max` 到了
- 系统的进程/线程总数到了

**"native thread"这个词让人以为是"本地内存不够"，其实是"内核不让你再建线程"。**

这一章把这个错误拆开，也讲清楚线程栈这笔账。

## 6.1 线程栈到底占多少

**公式很简单：**

```text
栈总占用 = 线程数 × Xss
```

`-Xss` 默认值（Linux x86_64）：

| JDK 版本 | 默认 Xss |
|---|---|
| JDK 8 | 1MB |
| JDK 11 | 1MB |
| JDK 17 | 1MB |
| JDK 21 | 1MB |

**注意：不同平台默认值不同**，Windows 上默认可能是 512KB 或 1MB，ARM Linux 上也是 1MB。

```bash
# 查当前默认值
java -XX:+PrintFlagsFinal -version | grep ThreadStackSize
# 输出：intx ThreadStackSize = 1024  {pd product}
#      单位是 KB
```

**这笔账有时候大得惊人：**

| 线程数 | Xss | 栈总占用 | 占 8G 容器的比例 |
|---|---|---|---|
| 200 | 1MB | 200MB | 2.4% |
| 500 | 1MB | 500MB | 6.1% |
| 1000 | 1MB | 1GB | 12.2% |
| 2000 | 1MB | 2GB | 24.4% |
| 2000 | 512KB | 1GB | 12.2% |

**关键：这部分内存完全不受 `-Xmx` 管。** 你的 8G 容器里，`-Xmx5g` + 2G 栈 + 500M Metaspace + 500M 代码缓存 + 直接内存 = 早就超了。

## 6.2 诊断：到底是哪种"创建不了"

遇到这个错误时，必须区分五种原因，因为修法完全不同。

**先看现象：**

```bash
# 1. JVM 里有多少线程
jcmd <pid> Thread.print | grep -c '^"'

# 2. 从操作系统看（应该是同一个数）
ps -o nlwp= -p <pid>       # 线程数
ps -o pid,rss,vsz,nlwp -p <pid>

# 3. 看限制
ulimit -u                  # 最大用户进程/线程数
cat /proc/sys/kernel/threads-max
cat /proc/sys/kernel/pid_max
cat /sys/fs/cgroup/pids.max 2>/dev/null   # 容器 pids 限制
```

**五种原因的判断表：**

| 原因 | 判断方法 | 修法 |
|---|---|---|
| `ulimit -u` 到了 | `ulimit -u` 是个小数字（比如 1024），而线程数接近它 | 调 `ulimit -u` 或 `/etc/security/limits.conf` |
| cgroup pids 限制 | `/sys/fs/cgroup/pids.max` 有值且接近 `pids.current` | 调高容器的 pids 限制 |
| 虚拟内存耗尽 | `vsz` 接近 `ulimit -v` 或机器的 `overcommit` 限制 | 减小 `Xss` 或减少线程数 |
| 内核线程总数 | `threads-max` 是瓶颈（多进程共享） | 调 `kernel.threads-max` |
| 应用线程泄漏 | 线程数持续增长，线程名有规律（如 `pool-1234-thread-1`） | 修代码 |

### 6.2.1 `ulimit -u` 是最常见的原因

```bash
# 普通用户默认可能是 1024 或 4096
ulimit -u
# 4096

# 一个 Spring Boot 应用，Tomcat 200 线程 + 各种池 + GC 线程
# 轻松到 500-1000
# 如果多个应用跑在同一用户下，很容易撞线
```

**修法（注意：`limits.conf` 对 systemd 启动的服务不生效）：**

```bash
# 方法一：改 limits.conf（对登录 shell 生效）
# /etc/security/limits.conf
appuser  soft  nproc  65535
appuser  hard  nproc  65535

# 方法二：对 systemd 服务（这是实际的正确做法）
systemctl edit myapp.service
# 加入：
[Service]
LimitNPROC=65535
LimitNOFILE=65535

# 方法三：容器里
docker run --ulimit nproc=65535 ...
# k8s
securityContext:
  # 注意：k8s 的 ulimits 支持有限，通常靠镜像的 ENTRYPOINT 里设置
```

**这就是那个"改了 `limits.conf` 没生效"的经典问题**（第 13 章信创书也提过同样的坑）：systemd 启动的服务不读 `/etc/security/limits.conf`，它读 unit 文件里的 `LimitNPROC`。

**验证：**

```bash
# 看一个正在运行的进程实际生效的限制
cat /proc/<pid>/limits | grep -i "processes"
# Max processes  65535  65535  processes
```

### 6.2.2 cgroup pids 限制（容器特有）

```bash
# 在容器里
cat /sys/fs/cgroup/pids.max
# 512

cat /sys/fs/cgroup/pids.current
# 498     ← 快到了
```

**k8s 的默认 pids 限制**取决于容器运行时和配置，有些环境下默认是 4096，有些是 512，有些无限制。

```yaml
# 显式设置
resources:
  limits:
    # 注意：pids limit 不在 resources 里，需要额外配置
---
# 或者在 kubelet 层面配置
# --pod-max-pids=8192
```

**这个限制的坑在于：`pids.current` 统计的是整个 cgroup 的线程数，不只是 Java 的。** 如果容器里还有别的进程（比如 sidecar、shell 脚本），它们也占额度。

### 6.2.3 虚拟内存耗尽

每个线程除了栈本身，还要占用：

```text
每个线程的虚拟内存 =
    Xss（栈）
  + 保护页（guard page，通常 1 页，但某些架构需要更多）
  + 线程本地存储（TLS）
  + 内核数据结构（task_struct，约 8-16KB，不计入进程地址空间）
```

如果 `ulimit -v` 有限制，或者系统的 `vm.overcommit_memory=2`（严格模式），创建线程会因为"虚拟内存不足"而失败。

```bash
# 检查
ulimit -v                    # 虚拟内存限制（KB）
cat /proc/sys/vm/overcommit_memory
# 0 = 启发式（默认）
# 1 = 总是允许
# 2 = 严格，不允许超过 CommitLimit

cat /proc/meminfo | grep -E "CommitLimit|Committed_AS"
```

**`overcommit_memory=2` 在生产环境里很少见，但在某些安全加固的系统上会被设成 2。** 这时 `Committed_AS` 接近 `CommitLimit` 就会拒绝新的 mmap，包括线程栈。

## 6.3 线程泄漏：最常见的应用层原因

如果线程数持续增长，就是泄漏。

**诊断：**

```bash
# 1. 看线程名分布（这比看总数有用得多）
jcmd <pid> Thread.print | grep '^"' | sed 's/".*//;s/"//' | \
  awk '{print}' | head -20

# 2. 按线程池前缀分组统计
jcmd <pid> Thread.print | grep '^"' | \
  grep -oE '"[a-zA-Z0-9_-]+-[0-9]+' | \
  sed 's/-[0-9]*$//' | sort | uniq -c | sort -rn | head -20
```

输出示例：

```text
    847 "pool-1284-thread
    312 "http-nio-8080-exec
     48 "GC Thread
      1 "main
```

**847 个 `pool-1284-thread-*`** —— 这是 JVM 自动命名的线程池（`Executors.newXxx` 的默认命名，`pool-N-thread-M`，N 是全局递增的池编号）。

**`pool-1284` 说明进程里已经创建了 1284 个线程池！** 这就是泄漏：某个地方每次请求都 `new` 一个线程池，用完不 `shutdown`。

::: warn 最常见的线程池泄漏
```java
// 灾难版本：每次请求创建一个线程池
public Result handle(Request req) {
    ExecutorService pool = Executors.newFixedThreadPool(4);
    Future<A> a = pool.submit(() -> callA());
    Future<B> b = pool.submit(() -> callB());
    // 没有 pool.shutdown()
    return combine(a.get(), b.get());
}
```

每次请求泄漏 4 个线程（`newFixedThreadPool` 是懒创建，实际用几个创建几个）。1000 QPS 下，一分钟就是几万个线程，立刻撞 `ulimit`。

**修法：共用一个线程池。**

```java
private static final ExecutorService SHARED =
    new ThreadPoolExecutor(
        16, 64, 60L, TimeUnit.SECONDS,
        new LinkedBlockingQueue<>(1000),
        new ThreadFactoryBuilder().setNameFormat("api-call-%d").build(),
        new ThreadPoolExecutor.CallerRunsPolicy()
    );

public Result handle(Request req) {
    Future<A> a = SHARED.submit(() -> callA());
    Future<B> b = SHARED.submit(() -> callB());
    return combine(a.get(), b.get());
}
```

**注意那个 `setNameFormat`。** 有意义的线程名是排查的基础。"pool-1284-thread-1" 这种名字什么信息都没有。
:::

**另外两个常见的线程泄漏源：**

**1. `new Timer()` 不 `cancel()`**

```java
// 每次调用创建一个 Timer，Timer 内部有一个线程
void schedule() {
    new Timer().schedule(new Task(), 1000);   // 线程永不退出
}
```

**2. `ScheduledExecutorService` 不 `shutdown()`**

```java
// 定时任务，但应用关闭时没关
ScheduledExecutorService ses = Executors.newScheduledThreadPool(1);
ses.scheduleAtFixedRate(task, 0, 60, TimeUnit.SECONDS);
// 应用重启后，老线程还在（如果是热部署场景）
```

## 6.4 线程数与性能的关系

"线程越多吞吐越高"是错的，而且错得很贵。

**Little's Law：**

```text
并发数 = 到达率 × 处理时间

例：1000 QPS，平均响应 50ms
并发数 = 1000 × 0.05 = 50

所以只需要 50 个线程就能支撑 1000 QPS（如果处理是 CPU/IO 平衡的）
```

**如果线程数远大于这个数，多出来的线程在做什么？**

- 等锁
- 等 IO
- 上下文切换（这部分完全浪费）

**上下文切换的成本：**

```bash
# 观察
vmstat 1 5
# cs 列是每秒上下文切换次数
# 正常应用：几万
# 病态应用：几十万甚至上百万
```

```bash
# 更详细
pidstat -w -p <pid> 1 5
# cswch/s    自愿切换（等锁、等 IO）
# nvcswch/s  非自愿切换（时间片用尽，被抢占）

# nvcswch/s 高 = 线程太多，抢 CPU
```

**经验：`nvcswch/s` 持续超过 CPU 核数 × 10000，说明线程数严重过量。**

## 6.5 线程池的正确配置

这一节给几个可以直接用的配置，因为线程池是"看起来简单实际上要算"的东西。

### 6.5.1 CPU 密集型

```java
int cores = Runtime.getRuntime().availableProcessors();
// 注意：容器里可能返回宿主机的核数（见第 13 章）
int poolSize = cores + 1;

new ThreadPoolExecutor(
    poolSize, poolSize,
    0L, TimeUnit.MILLISECONDS,
    new LinkedBlockingQueue<>(1000),
    new ThreadFactoryBuilder().setNameFormat("cpu-task-%d").build(),
    new ThreadPoolExecutor.CallerRunsPolicy()
);
```

**为什么 `+1`？** 因为偶尔会有页错误或其他原因导致某个线程短暂停顿，多一个线程保证 CPU 不空转。这是个经验值，不是定律。

### 6.5.2 IO 密集型

```java
// 经典公式
int poolSize = cores * (1 + waitTime / computeTime);

// 例：4 核，IO 等待 90ms，计算 10ms
// poolSize = 4 * (1 + 9) = 40
```

**但这个公式有两个前提**，实际项目里经常不成立：

1. **你能量出 `waitTime` 和 `computeTime`。** 大多数团队量不出来。
2. **下游不会被你的并发打垮。** 40 个线程同时打一个数据库，数据库可能比 4 个线程时更慢。

**更实用的做法：从少开始，压测到极限，然后留 30% 余量。**

```text
步骤：
1. 初始设为 cores × 2（保守起点）
2. 压测，观察吞吐和下游延迟
3. 增加线程数，直到吞吐不再上升（或下游开始恶化）
4. 回退到峰值的 70%
```

### 6.5.3 队列容量的选择

**这是比线程数更容易出错的地方。**

```java
// 无界队列（危险）
new LinkedBlockingQueue<>()          // 默认 Integer.MAX_VALUE

// 问题：任务堆积时不会拒绝，内存持续增长，最后 OOM
// 症状：请求延迟暴涨（排队），但错误率不升，直到 OOM
```

```java
// 有界队列 + 拒绝策略（正确）
new ThreadPoolExecutor(
    16, 32, 60L, TimeUnit.SECONDS,
    new ArrayBlockingQueue<>(200),                    // 有界
    factory,
    new ThreadPoolExecutor.AbortPolicy()              // 队列满了直接拒绝
);
```

**四种拒绝策略：**

| 策略 | 行为 | 适用 |
|---|---|---|
| `AbortPolicy` | 抛 `RejectedExecutionException` | 默认；让调用方知道系统过载 |
| `CallerRunsPolicy` | 在提交线程里执行 | 降级 + 背压（提交者被阻塞，自然减速） |
| `DiscardPolicy` | 静默丢弃 | 极少数可丢任务的场景 |
| `DiscardOldestPolicy` | 丢弃最老的 | 只有"最新值才有意义"的场景 |

**`CallerRunsPolicy` 在服务端通常是最好的默认值**，因为它提供背压：队列满了之后，提交任务的线程（通常是 Tomcat 的工作线程）会自己执行任务，导致它无法继续接收新请求，天然的限流。

## 6.6 线程状态与排查

**六种状态：**

| 状态 | 含义 | 常见原因 |
|---|---|---|
| `NEW` | 创建了但没 `start()` | 正常（短暂） |
| `RUNNABLE` | 可运行（包括正在等 IO！） | 正常 |
| `BLOCKED` | 等 `synchronized` 锁 | 锁竞争，可能是问题 |
| `WAITING` | 无限等待（`wait()`、`join()`、`park()`） | 可能正常，可能死锁 |
| `TIMED_WAITING` | 限时等待（`sleep()`、`await(N)`） | 通常正常 |
| `TERMINATED` | 已结束 | 正常 |

**注意 `RUNNABLE` 包括"在等 IO"。** Java 的线程状态是 JVM 层面的，不区分"在跑 CPU"和"在等 socket"。所以要判断"到底在干什么"，必须看栈。

```bash
# 看 RUNNABLE 线程在做什么
jcmd <pid> Thread.print | grep -A5 'java.lang.Thread.State: RUNNABLE' | head -50

# 如果在 socketRead 里，说明在等网络
# 如果在某个业务方法的循环里，说明在跑 CPU
```

**连续采三次线程栈找热点：**

```bash
for i in 1 2 3; do
  jcmd <pid> Thread.print > /tmp/td-$i.txt
  sleep 5
done

# 找三次都在同一位置的线程 = 卡住了
# 找大量线程在同一位置 = 那是个瓶颈
```

**这个"三次采样法"是最有用的线程排查技巧。** 单次栈看不出问题（可能赶上某个瞬时状态），三次都停在同一个地方就基本确定了。

## 6.7 一个真实的线程数膨胀现场

这一节来自一个 CRM 系统。它的价值在于：**线程数膨胀往往不是"一个明显的 bug"，而是几个"看起来合理"的设计叠出来的。**

**现象**：服务上线三个月，线程数从 180 涨到 1900，`unable to create new native thread` 每小时出现几次，重启后恢复，一周后又出现。

**排查过程：**

第一步看线程名分布：

```text
   1204 "Async-1-thread"       ← 异常
    200 "http-nio-8080-exec"
     68 "DubboServerHandler"
     12 "GC Thread"
      8 "C2 CompilerThread"
```

`Async-1-thread` 1204 个。这个命名很特别——它说明线程工厂的 nameFormat 是 `Async-1-thread`，`1` 是固定的，但线程数在涨，说明这个线程池是**在扩容**（或者有多个池用了同一个名字）。

第二步看线程栈：

```bash
jcmd <pid> Thread.print | grep -A10 '"Async-1-thread' | head -40
```

栈里都是：

```text
"Async-1-thread 1187" #12481 daemon prio=5 os_prio=0
   java.lang.Thread.State: WAITING (parking)
        at jdk.internal.misc.Unsafe.park(Native Method)
        - parking to wait for  <0x...>
        at java.util.concurrent.locks.LockSupport.park(LockSupport.java:211)
        at java.util.concurrent.LinkedBlockingQueue.take(...)
        at java.util.concurrent.ThreadPoolExecutor.getTask(...)
```

**线程都在 `take()` 里等任务。** 这说明它们是**空闲线程**，不是卡住了。所以问题是"线程池的 maxPoolSize 太大、或者队列满了导致扩容"。

第三步查代码：

```java
// 找到了这段
@Bean("asyncExecutor")
public Executor asyncExecutor() {
    ThreadPoolExecutor ex = new ThreadPoolExecutor(
        16,                                // core
        2000,                              // max ← 问题在这
        60L, TimeUnit.SECONDS,
        new LinkedBlockingQueue<>(100),    // 队列只有 100
        new ThreadFactoryBuilder().setNameFormat("Async-1-thread").build()
    );
    return ex;
}
```

**这个配置的逻辑是**：核心 16 个线程，队列 100 个槽位。当 16 个线程都在忙、队列也满了（116 个任务在等），就开始扩容到 2000。

**关键问题：`ThreadPoolExecutor` 的扩容顺序是"核心线程 → 队列 → 最大线程"。**

```text
任务提交
  ├─ 核心线程有空 → 用核心线程
  ├─ 核心线程满  → 进队列（队列 100）
  ├─ 队列满      → 创建新线程，直到 maxPoolSize
  └─ 到 maxPoolSize → 拒绝策略
```

所以只有当"核心线程 + 队列"全部满时才会扩容。100 个槽位的队列，加上 16 个核心线程，只要来 117 个并发任务就开始扩容。

而这 2000 个线程一旦创建就**不会回收**——因为 `keepAliveTime` 只对"超过 corePoolSize 的线程"生效，理论上 60 秒后会回收。但这里的问题在于：**它们一直在被使用，所以计数一直在重置**。

第四步找到真正的触发源：

这个异步池被用来"发通知"（短信、邮件、站内信）。某次营销活动，一次推送 5 万个用户。代码是：

```java
for (User u : users) {           // 5 万个
    asyncExecutor.execute(() -> notifyUser(u));
}
```

5 万个任务瞬间灌进来，队列 100 立刻满，线程扩到 2000，然后 OOM 或者被拒绝。

**修法（三处）：**

```java
// 1. 线程池参数合理化
new ThreadPoolExecutor(
    16, 64,                                    // max 从 2000 降到 64
    60L, TimeUnit.SECONDS,
    new ArrayBlockingQueue<>(2000),            // 队列放大，减少扩容
    factory,
    new ThreadPoolExecutor.CallerRunsPolicy()  // 满了就背压，别拒绝
);

// 2. 推送改成分批，不要一次性灌 5 万
for (List<User> batch : Lists.partition(users, 200)) {
    batch.forEach(u -> asyncExecutor.execute(() -> notifyUser(u)));
    Thread.sleep(100);      // 或者用信号量控制速率
}

// 3. 加一个专门的"慢任务"池，和业务池隔离
// 通知这种"失败可以重试"的任务，不该和业务共用一个池
```

**这个案例的四条教训：**

| 教训 | 说明 |
|---|---|
| `maxPoolSize` 大不等于吞吐高 | 2000 个线程在争抢，上下文切换成本远超收益 |
| 队列小 + max 大 = 线程爆炸 | 这是最坏组合；要么小 max + 大队列，要么大 max + 小队列+同步移交 |
| 批量任务要限速 | 一次灌 5 万任务到任何池都会出问题 |
| 池要隔离 | 慢任务（通知）不能和快任务（业务）共用池 |

**那个"要么小 max + 大队列，要么大 max + 小队列"值得展开说：**

```text
方案 A：小 max + 大队列（推荐用于"任务不能丢"）
  core=16, max=16, queue=10000
  行为：稳定 16 个线程慢慢消化，任务排队
  优点：线程数可控，资源稳定
  缺点：队列可能积压很久，延迟高

方案 B：大 max + 小队列 + SynchronousQueue（推荐用于"任务可丢/可拒绝"）
  core=16, max=200, queue=SynchronousQueue
  行为：来一个任务就要一个线程，接不住立刻拒绝
  优点：延迟低，过载立刻暴露
  缺点：线程数波动大
```

**绝不能用的组合是 `小队列 + 大 max`** ——它就是上面那个案例，线程会疯狂扩张。

## 6.8 本章小结

| 主题 | 要点 |
|---|---|
| 错误信息误导 | `unable to create new native thread` 不是内存不足 |
| 五种原因 | `ulimit -u` / cgroup pids / 虚拟内存 / 内核 threads-max / 应用泄漏 |
| 最常见 | `ulimit -u`（默认可能只有 1024） |
| systemd 的坑 | `limits.conf` 对 systemd 服务无效，要用 `LimitNPROC` |
| 栈的账 | 线程数 × Xss，**完全不受 `-Xmx` 管** |
| 查默认 Xss | `-XX:+PrintFlagsFinal \| grep ThreadStackSize` |
| 线程泄漏识别 | 线程名 `pool-N-thread-M` 的 N 很大 = 创建了大量线程池 |
| 线程数计算 | Little's Law：并发 = 到达率 × 处理时间 |
| 切换上下文 | `pidstat -w` 的 `nvcswch/s` 持续高位 = 线程过量 |
| 队列 | 必须用有界队列；`CallerRunsPolicy` 提供背压 |
| RUNNABLE | 包括等 IO，必须看栈才知道在干什么 |
| 三次采样法 | 连采三次栈，三次都在同一位置 = 卡住 |

下一章讲锁与 JMM。**`synchronized` 的锁升级、`volatile` 到底保证了什么、以及为什么 `i++` 在多线程下一定出错**——这几个问题的答案，比大多数人以为的复杂。
