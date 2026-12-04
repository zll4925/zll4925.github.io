<!-- part: 五、容器与平台 -->

# 第 13 章　容器里的 JVM：`limits.memory` 和 `-Xmx` 之间的那 30%

这一章可能是全书最短但最有实用价值的一章，因为**容器里的 OOM 是现在最高频的生产故障**。

先把结论放在前面：

> **`-Xmx` 等于 `limits.memory` 是一种必死配置。**
> **`MaxRAMPercentage` 设成 100 也是一种必死配置。**
> **默认的 25% 会让你的堆只有容器内存的四分之一。**

三条都不是"厂商文档说的最优实践"，是三条真实踩出来的线。

## 13.1 容器感知：从"看不见"到"看见"

**JDK 8u191 之前：** JVM 完全不知道 cgroup 限制。

```bash
# 容器限额 4G
docker run -m 4g openjdk:8 java -version
```

JDK 会读取 `/proc/meminfo`，拿到**宿主机**的总内存（比如 128G），然后：

```
默认最大堆 = 128G / 4 = 32G    ← 在 4G 容器里！
```

**结果：JVM 以为自己有 32G 堆可用，一用就超过 4G，容器被 OOMKilled。**

**JDK 8u191+ / 10+：** 引入 `UseContainerSupport`（默认开启），JVM 读 cgroup 限额。

```bash
java -XX:+PrintFlagsFinal -version | grep UseContainerSupport
# bool UseContainerSupport = true    ← 必须是 true
```

**验证 JVM 看到了什么：**

```bash
java -XshowSettings:system -version 2>&1 | head -20
# 或者
java -XX:+PrintFlagsFinal -version | grep -E "MaxHeapSize|MaxRAM"
```

输出：

```text
MaxHeapSize              = 1073741824   (1.0GB)      ← 4G 容器的默认（25%）
MaxRAM                   = 4026531840   (4.0GB)      ← 正确识别了容器限额
```

## 13.2 那 30% 去哪了

这是这一章的核心。假设容器 `limits.memory = 4Gi`，`-Xmx3g`，看起来留了 1G。**够吗？**

**算一笔账：**

| 区域 | 典型占用 | 是否受 `-Xmx` 管 |
|---|---|---|
| 堆 | 3.0G | 是 |
| Metaspace | 200–400M | 否 |
| 代码缓存 | 240M（可能 512M） | 否 |
| 直接内存 | 默认 = `-Xmx`，实际 100–500M | 否 |
| 线程栈 | 线程数 × 1M（500 线程 = 500M） | 否 |
| GC 元数据 | 堆的 2–5%（G1 的 RSet 5–10%） | 否 |
| JNI / Netty / 压缩库 | 50–300M | 否 |
| JVM 自身结构 | 30–100M | 否 |

**加起来：**

```text
3.0G (堆)
+ 0.3G (Metaspace)
+ 0.24G (代码缓存)
+ 0.2G (直接内存)
+ 0.5G (线程栈 500 × 1M)
+ 0.15G (GC 元数据)
+ 0.1G (JNI/其他)
─────────────────
≈ 4.49G   > 4G 限额 ❌
```

**超了 0.49G。容器被 OOMKilled。**

**这就是"堆明明没满，容器却死了"的全部原因。**

::: warn OOMKilled 的诊断特征
**你看到的：**

```text
kubectl get pods
NAME          READY   STATUS      RESTARTS
order-svc     0/1     OOMKilled   3
```

**应用日志里：什么都没有。** 或者只有最后几行正常日志，戛然而止。

**唯一有证据的地方是 dmesg（宿主机）：**

```bash
dmesg -T | grep -i "killed process"
# [Tue Jun 11 14:23:07 2024] Memory cgroup out of memory: Killed process 12345 (java)
#   total-vm:8234567kB, anon-rss:4192830kB, file-rss:12345kB,
#   shmem-rss:0kB, pgtables_bytes:56789kB, oom_score_adj:989
```

`anon-rss:4192830kB` = 4.0G —— 正好撞在限额上。

**关键判断：应用日志没有 OOM 异常，但进程消失了 → 这是容器级 OOM，不是 JVM 级 OOM。**

JVM 级 OOM 会打印 `java.lang.OutOfMemoryError: ...` 并留下线索。容器级 OOM 是内核直接 kill，JVM 来不及做任何事。
:::

## 13.3 正确的配置方式

**核心公式：**

```text
MaxRAMPercentage ≤ (100% - 堆外开销比例)

堆外开销比例通常是 25–30%，所以：
MaxRAMPercentage = 70（保守）到 75（激进）
```

**推荐配置：**

```bash
java \
  -XX:MaxRAMPercentage=70 \
  -XX:InitialRAMPercentage=70 \
  -XX:MaxMetaspaceSize=256m \
  -XX:MaxDirectMemorySize=256m \
  -XX:ReservedCodeCacheSize=256m \
  -XX:+UseG1GC \
  -XX:ParallelGCThreads=4 \
  -jar app.jar
```

**每一项的理由：**

| 参数 | 理由 |
|---|---|
| `MaxRAMPercentage=70` | 留 30% 给堆外；初始值也设成 70 避免堆动态扩张 |
| `MaxMetaspaceSize=256m` | 给上限，泄漏时会报错而不是吃光机器 |
| `MaxDirectMemorySize=256m` | **必须显式设**，默认等于 `-Xmx`（陷阱） |
| `ReservedCodeCacheSize=256m` | 默认 240m 差不多，显式写便于审查 |
| `ParallelGCThreads` | 容器里 JVM 可能算错，显式指定 |

**如果容器内存很小（< 1G）：**

```bash
# 512MB 容器
-XX:MaxRAMPercentage=60        # 更保守，小容器堆外占比更高
-XX:MaxMetaspaceSize=128m
-XX:MaxDirectMemorySize=64m
-XX:ReservedCodeCacheSize=96m    # 小容器用小代码缓存
-XX:+UseSerialGC                 # 小堆用 Serial 更省内存
-XX:TieredStopAtLevel=1          # 不做 C2，省代码缓存
-XX:ParallelGCThreads=1
```

**注意那个 60%**：小容器的堆外开销占比更高（因为 Metaspace、代码缓存有"底噪"，不会因为堆小而按比例缩小）。

## 13.4 三个必踩的坑

### 13.4.1 坑一：`requests` 和 `limits` 不一致

```yaml
resources:
  requests:
    memory: "1Gi"        # 调度保证
  limits:
    memory: "4Gi"        # 上限
```

**问题：** JVM 读的是 `limits`（4G），但节点上实际可能只保证 1G。

**后果：** 节点内存紧张时，这个 Pod 因为用了 3G 而被驱逐（虽然没到 4G 上限）。

**最佳实践：** `requests` = `limits`（Guaranteed QoS），或者至少 requests 是 limits 的 70%+。

```yaml
resources:
  requests:
    memory: "4Gi"
  limits:
    memory: "4Gi"       # Guaranteed
```

### 13.4.2 坑二：CPU 限额导致的 GC 线程数错误

```yaml
resources:
  limits:
    cpu: "2"            # 2 核
```

**JDK 8u191+/10+ 能感知 CPU 限额吗？**

**部分能**：
- `active_processor_count` 会读 cgroup 的 `cpu.cfs_quota_us`
- 但**只有 JDK 10+ 才正确处理 CPU 配额**（JDK 8u191 只处理内存）

```bash
# 验证
java -XX:+PrintFlagsFinal -version | grep ParallelGCThreads
# 如果节点 32 核，容器 2 核，可能输出 25 个线程 ← 错误！
```

**后果：** 25 个 GC 线程抢 2 核 CPU，GC 时应用完全卡住。

**修法：必须显式设。**

```bash
# 容器 2 核
-XX:ParallelGCThreads=2
-XX:ConcGCThreads=1
-XX:CICompilerCount=2           # JIT 编译线程也要限制

# 或者用 JDK 的自动计算（JDK 10+）
# 但保险起见还是显式设
```

**`CICompilerCount` 经常被忘。** 默认是 2–4 个 JIT 编译线程，在 1 核容器里会严重抢占。

### 13.4.3 坑三：`AlwaysPreTouch` 与内存超卖

```bash
-XX:+AlwaysPreTouch
```

这个参数让 JVM 在启动时**把整个堆的物理内存都分配并写入零值**。

**好处：** 运行期不会因为缺页而卡顿（第 14 章讲大页时更重要）。

**坏处：** 启动慢（4G 堆要几秒到几十秒），而且**立刻占满 `-Xmx` 的物理内存**。

**在内存超卖的节点上，这是致命的：**

```text
节点 32G，跑了 10 个 Pod，每个 limits 4Gi（总 40G，超卖）
每个 Pod 开 AlwaysPreTouch，启动时就要 2.8G 物理内存
→ 第 9 个 Pod 启动时，节点没内存了 → 驱逐或 OOM
```

**建议：** 在超卖节点上不开 `AlwaysPreTouch`；在专用节点上开。

## 13.5 内存计算器：一个可以直接用的脚本

```bash
#!/bin/bash
# jvm-mem-calc.sh —— 根据容器限额推算 JVM 参数
LIMIT_MB=${1:-4096}
THREADS=${2:-500}

echo "容器限额: ${LIMIT_MB} MB, 预估线程数: ${THREADS}"
echo ""

# 堆外开销（经验值）
METASPACE=256
CODECACHE=256
DIRECT=256
STACK=$(( THREADS ))              # 每线程 1MB
GC_META=$(( LIMIT_MB * 8 / 100 )) # G1 RSet 约 8%
OTHER=100

OVERHEAD=$(( METASPACE + CODECACHE + DIRECT + STACK + GC_META + OTHER ))
HEAP=$(( LIMIT_MB - OVERHEAD ))

echo "堆外开销估算："
printf "  Metaspace      %5d MB\n" $METASPACE
printf "  代码缓存       %5d MB\n" $CODECACHE
printf "  直接内存       %5d MB\n" $DIRECT
printf "  线程栈         %5d MB (%d 线程)\n" $STACK $THREADS
printf "  GC 元数据      %5d MB\n" $GC_META
printf "  其他           %5d MB\n" $OTHER
printf "  ─────────────────────\n"
printf "  合计           %5d MB\n" $OVERHEAD
echo ""
printf "可用于堆:        %5d MB (%.1f%%)\n" $HEAP $(( HEAP * 100 / LIMIT_MB ))

# 对齐到常见百分比
for p in 50 55 60 65 70 75 80; do
  cand=$(( LIMIT_MB * p / 100 ))
  if [ $cand -le $HEAP ]; then BEST=$p; fi
done

echo ""
echo "推荐配置："
echo "  -XX:MaxRAMPercentage=${BEST}"
echo "  -XX:InitialRAMPercentage=${BEST}"
echo "  -XX:MaxMetaspaceSize=${METASPACE}m"
echo "  -XX:MaxDirectMemorySize=${DIRECT}m"
echo "  -XX:ReservedCodeCacheSize=${CODECACHE}m"
```

**跑一下：**

```bash
$ ./jvm-mem-calc.sh 4096 500
容器限额: 4096 MB, 预估线程数: 500

堆外开销估算：
  Metaspace        256 MB
  代码缓存         256 MB
  直接内存         256 MB
  线程栈           500 MB (500 线程)
  GC 元数据        327 MB
  其他             100 MB
  ─────────────────────
  合计            1695 MB

可用于堆:         2401 MB (58.6%)

推荐配置：
  -XX:MaxRAMPercentage=55
```

**这个脚本的输出会让人吃惊：4G 容器只能给 2.4G 堆。**

而那个 500 线程的假设是关键——如果你的应用有 1500 个线程，堆只剩 1.4G。

**所以"线程数"是容器内存规划里最容易被忽略的变量。**

## 13.6 容器里的 GC 选择

| 容器内存 | 推荐收集器 | 理由 |
|---|---|---|
| < 512M | Serial | 开销最小，单核扫得完 |
| 512M–2G | Serial 或 G1 | G1 的 RSet 在小堆上占比偏高 |
| 2G–32G | G1 | 默认，平衡 |
| 32G+ | G1 或 ZGC | ZGC 需要 JDK 15+ |
| 需要 < 10ms 停顿 | ZGC | 且 JDK 17+（线程数多的话） |

**小容器的一个反直觉结论：**

```text
512MB 容器用 G1：
  Region 大小 = 512/2048 → 太小，取最小值 1MB
  → 512 个 Region
  → RSet 开销可能几十 MB，占 5-10%
  → 而 Serial 的开销接近 0

所以 512MB 容器用 Serial 往往比 G1 吞吐量高 5-10%
```

## 13.7 K8s 的完整配置模板

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: order-svc
spec:
  replicas: 3
  template:
    spec:
      containers:
        - name: app
          image: order-svc:1.0
          resources:
            requests:
              memory: "4Gi"
              cpu: "2"
            limits:
              memory: "4Gi"
              cpu: "2"
          env:
            - name: JAVA_TOOL_OPTIONS
              value: >-
                -XX:MaxRAMPercentage=70
                -XX:InitialRAMPercentage=70
                -XX:MaxMetaspaceSize=256m
                -XX:MaxDirectMemorySize=256m
                -XX:ReservedCodeCacheSize=256m
                -XX:+UseG1GC
                -XX:ParallelGCThreads=2
                -XX:ConcGCThreads=1
                -XX:CICompilerCount=2
                -XX:+HeapDumpOnOutOfMemoryError
                -XX:HeapDumpPath=/dumps
                -Xlog:gc*:file=/logs/gc.log:time,uptime:filecount=5,filesize=50m
                -XX:+ExitOnOutOfMemoryError
          volumeMounts:
            - name: dumps
              mountPath: /dumps
            - name: logs
              mountPath: /logs
      volumes:
        - name: dumps
          emptyDir: {}
        - name: logs
          emptyDir: {}
```

**三个值得单独说的：**

**`JAVA_TOOL_OPTIONS` 而不是 `JAVA_OPTS`：** 前者会被所有 JVM 进程自动读取（包括你 `kubectl exec` 进去手动启的），后者需要启动脚本主动引用。

**`-XX:+ExitOnOutOfMemoryError`：** JVM 级 OOM 时直接退出，让 K8s 重启它。比"半死不活"好——一个 OOM 后的 JVM 经常处于不可用但没退出的状态。

**`-Xlog:gc*:file=...` 一定要写**，而且要写到和 dump 不同的卷。**没有 GC 日志的 OOM 是无法分析的。**

## 13.8 一次真实的 OOMKilled 排查

这一节把前面的知识串成一个完整的排查过程。

**现象**：一个订单服务，3 副本，`limits.memory=4Gi`，`-Xmx3g`。上线两周，平均每天有 1–2 个 Pod 被 OOMKilled，重启后恢复，第二天再犯。

**第一阶段：确认是哪种 OOM**

```bash
kubectl describe pod order-svc-xxx | grep -A5 "Last State"
```

```text
Last State:     Terminated
  Reason:       OOMKilled
  Exit Code:    137
```

`Exit Code 137` = 128 + 9（SIGKILL）。**这是内核杀的，不是 JVM 抛异常退的。**

```bash
kubectl logs order-svc-xxx --previous | tail -20
```

日志末尾是正常的业务日志，**没有任何 `OutOfMemoryError`**。

**结论：容器级 OOM，不是 JVM 级 OOM。JVM 完全不知道自己被杀。**

**第二阶段：算堆外的账**

堆是 `-Xmx3g`，容器 4G，理论上留了 1G。开始逐项核对：

```bash
# 1. 线程数
kubectl exec order-svc-xxx -- jcmd 1 Thread.print | grep -c '^"'
```

```text
1842
```

**1842 个线程！** 这是第一个发现。

```text
线程栈 = 1842 × 1MB ≈ 1.8GB
```

光这一项就 1.8G，加上 3G 堆 = 4.8G，早就超了 4G。

**第三阶段：找线程从哪来**

```bash
kubectl exec order-svc-xxx -- jcmd 1 Thread.print | \
  grep '^"' | grep -oE '^"[a-zA-Z0-9_-]+-[0-9]+' | \
  sed 's/-[0-9]*$//' | sort | uniq -c | sort -rn | head
```

```text
  1204 "pool-89-thread
    312 "http-nio-8080-exec
    156 "DubboServerHandler
     68 "com.alibaba.nacos
     12 "GC Thread
```

`pool-89-thread` 有 1204 个。`pool-89` 说明进程里创建了 89 个线程池。

**第四阶段：定位线程池创建点**

```bash
kubectl exec order-svc-xxx -- jcmd 1 Thread.print | \
  grep -A8 '"pool-89-thread-1"' | head -20
```

```text
"pool-89-thread-1" #12045 prio=5 os_prio=0
   java.lang.Thread.State: WAITING (parking)
        at jdk.internal.misc.Unsafe.park(Native Method)
        - parking to wait for <0x00000000f1a2b3c4>
        at java.util.concurrent.locks.LockSupport.park(LockSupport.java:211)
        at java.util.concurrent.LinkedBlockingQueue.take(...)
        at java.util.concurrent.ThreadPoolExecutor.getTask(...)
        at java.util.concurrent.ThreadPoolExecutor.runWorker(...)
```

栈只显示"在等任务"，看不到业务代码（因为线程是空闲的）。

**换一种方法：JFR 找线程分配的栈**

```bash
kubectl exec order-svc-xxx -- jcmd 1 JFR.start duration=60s filename=/tmp/t.jfr settings=profile
# 拷出来，用 JMC 打开，看 "Thread Start" 事件
```

JMC 的 "Thread Start" 事件有 `stackTrace` 字段，直接显示"谁启动了线程"：

```text
Thread Start
  thread = pool-89-thread-1
  stackTrace:
    java.lang.Thread.start
    java.util.concurrent.ThreadPoolExecutor.addWorker
    java.util.concurrent.ThreadPoolExecutor.execute
    com.example.order.sync.OrderSyncService.syncOne(OrderSyncService.java:142)
    com.example.order.job.OrderPollingJob.run(OrderPollingJob.java:56)
```

**找到了。**

```java
// OrderPollingJob.java
@Scheduled(fixedDelay = 1000)
public void run() {
    List<Order> pending = queryPending();       // 每分钟可能有几十个
    for (Order o : pending) {
        orderSyncService.syncOne(o);            // 每个订单走一次同步
    }
}

// OrderSyncService.java:142
public void syncOne(Order o) {
    ExecutorService pool = Executors.newFixedThreadPool(4);   // ← 这里
    pool.submit(() -> doSync(o));
    // 没有 shutdown()
}
```

**每分钟几个订单，每次泄漏 4 个线程。跑两周 = 数万个。**

但实际只有 1204 个，因为 `ulimit` 或 pids 限制先把它卡住了——**线程无法创建时，`submit` 抛异常，但异常被 catch 掉了（或者没有 catch 只是记录了日志），于是功能静默失效。**

**第五阶段：为什么 OOMKilled 而不是 `unable to create new native thread`**

因为容器 4G 内存：3G 堆 + 1.8G 线程栈 = 4.8G > 4G。

**内存先到极限，线程还没到 `ulimit`（容器里 ulimit 通常是无限的）。**

所以内核先杀进程。

**第六阶段：修**

```java
// 1. 复用线程池（治本）
private static final ExecutorService SYNC_POOL =
    new ThreadPoolExecutor(
        8, 16, 60L, TimeUnit.SECONDS,
        new ArrayBlockingQueue<>(2000),
        new ThreadFactoryBuilder().setNameFormat("order-sync-%d").build(),
        new ThreadPoolExecutor.CallerRunsPolicy()
    );

public void syncOne(Order o) {
    SYNC_POOL.submit(() -> doSync(o));
}

// 2. 批处理，不要一个一个提交
@Scheduled(fixedDelay = 1000)
public void run() {
    List<Order> pending = queryPending();
    if (!pending.isEmpty()) {
        SYNC_POOL.submit(() -> pending.forEach(this::doSync));
    }
}
```

```bash
# 3. 同时把线程栈调小（治标，但立竿见影）
-Xss512k        # 从 1MB 降到 512KB，1842 线程从 1.8G 降到 0.9G
```

**注意 `-Xss512k` 是应急手段，不是解法。** 线程栈太小会增加 `StackOverflowError` 风险（尤其是深递归或大量局部变量的方法）。治本还是修线程泄漏。

**修复后：**

| 指标 | 修复前 | 修复后 |
|---|---|---|
| 线程数 | 1842 | 186 |
| 线程栈占用 | 1.8G | 186M |
| 堆外总计 | >1.8G | ≈ 0.8G |
| 4G 容器余量 | 负 | 约 200M |
| OOMKilled | 每天 1–2 次 | 0（30 天） |

**这个案例的四条教训：**

| 教训 | 说明 |
|---|---|
| 线程数要监控 | 它不是"内存指标"，但它吃内存，而且是最容易被忽略的一项 |
| 线程池必须复用 | 每次 `new` 一个池是最典型的泄漏 |
| 线程名要有意义 | `pool-89-thread` 什么信息都没有；`order-sync-1` 一眼就知道 |
| `-Xss` 是应急手段 | 它的正确定位是"临时缓解"，不是"解决方案" |

**最后一条补充：为什么这个 bug 在测试环境没发现？**

因为测试环境每分钟只有 1–2 个订单，两周才泄漏几百个线程；而且测试环境的容器可能有 8G，1.5G 线程栈也就忍了。

**"每天 1–2 次重启"这种慢性问题，在功能测试里永远暴露不出来。** 只有跑够长时间的稳定性测试（至少 72 小时，最好是真实流量的影子环境）才会显现。

## 13.9 本章小结

| 主题 | 要点 |
|---|---|
| 容器感知 | JDK 8u191+ 才有；`UseContainerSupport` 必须为 true |
| 默认堆 | 容器内存的 25%（不是"剩余内存"） |
| 那 30% | Metaspace + 代码缓存 + 直接内存 + 线程栈 + GC 元数据 |
| 直接内存默认 | 等于 `-Xmx`（陷阱，必须显式设） |
| 线程栈 | 线程数 × 1MB，不受 `-Xmx` 管 |
| `MaxRAMPercentage` | 70（保守）到 75（激进）；确认堆外实际开销 |
| CPU 限额 | JDK 10+ 才正确感知；`ParallelGCThreads` 要显式设 |
| `CICompilerCount` | 经常被忘，1 核容器必须限 |
| `AlwaysPreTouch` | 超卖节点上会引发驱逐 |
| OOMKilled 诊断 | 应用日志无异常 + `dmesg` 有 `Killed process` |
| 小容器 | <512M 用 Serial，比 G1 更省 |
| `ExitOnOutOfMemoryError` | OOM 后直接退出，让 K8s 重启 |

下一章讲 ARM。**同样的代码、同样的 JDK 版本、同样的参数，在鲲鹏上就是比 x86 慢 25%** ——而且有几个地方不是"慢"，是"不报错但行为不同"。
