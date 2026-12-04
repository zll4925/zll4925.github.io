# 第十七章　容器里的 JVM、Node 和 Python

::: note 本章要回答
为什么 `-Xmx4g` 的 JVM 在 512MB 的容器里会被杀？`MaxRAMPercentage` 该设多少？Node 和 Go 有没有同样的问题？
:::

## 运行时怎么「看见」cgroup

第 1 章讲过，容器里的 `/proc/meminfo` 和 `nproc` 反映的是宿主机，不是配额。所以任何按 `/proc` 算默认值的运行时，都会算错。

这个问题的通用形态是：

```text
运行时问系统：我有多少内存？
系统回答：32GB（宿主机的）
运行时决定：默认堆 = 32GB / 4 = 8GB
cgroup 说：你只有 512MB
内核：OOM kill
```

不同语言的运行时，对这个问题的处理程度差别很大。

| 运行时 | 是否读 cgroup | 从哪个版本开始 | 还需要手动配吗 |
|---|---|---|---|
| JVM | 是 | JDK 8u191 / 10（`UseContainerSupport`） | 需要，默认值偏保守 |
| Node.js | 部分 | 12.x 起读 `memory.max` | 需要，`--max-old-space-size` |
| Go | 否（1.19 前） | 1.19 起 `GOMEMLIMIT` | 需要 |
| Python | 否 | — | 无自动机制 |
| .NET | 是 | Core 3.0 | 一般够用 |

## JVM：三个容易搞错的点

### 第一，`-Xmx` 和 `--memory` 是两个独立的数字

```bash
docker run --memory=512m myapp java -Xmx4g -jar app.jar
```

这两个参数互不感知。JVM 会按 `-Xmx4g` 去申请堆，cgroup 只给它 512MB，于是：

```text
java.lang.OutOfMemoryError: Java heap space
# 或者直接被内核杀掉，退出码 137
```

正确的关系是：

```text
--memory  >=  Xmx  *  1.3  ~  1.5
```

那个 1.3 到 1.5 的系数，是 JVM 堆之外的开销。

### 第二，堆之外还有什么

一个 JVM 进程的 RSS 构成：

```text
┌─────────────────────────────┐
│ Heap（-Xmx 决定上限）        │  ← 通常占 60% 到 75%
├─────────────────────────────┤
│ Metaspace（类元数据）        │  ← 64MB 到 256MB
├─────────────────────────────┤
│ Thread stacks（-Xss × 线程数）│  ← 默认 1MB/线程
├─────────────────────────────┤
│ Code cache（JIT 编译结果）    │  ← 默认上限 240MB
├─────────────────────────────┤
│ Direct buffers（NIO）        │  ← 应用决定
├─────────────────────────────┤
│ GC 结构（卡表、region 元数据）│  ← 堆的 5% 到 10%
├─────────────────────────────┤
│ JVM 自身（符号表、常量池）    │  ← 几十 MB
└─────────────────────────────┘
```

一个 `-Xmx512m` 的 Spring Boot 应用，实测 RSS 通常是：

```text
Heap        512MB
Metaspace   120MB
线程栈       80MB（80 个线程 × 1MB）
Code cache   60MB
Direct       40MB
GC 结构      45MB
其他         30MB
──────────────────
合计        887MB
```

所以 `-Xmx512m` 的容器，`--memory` 至少要给 1GB。给 640MB 就是等着 OOM。

### 第三，`MaxRAMPercentage` 的默认值是 25%

如果不想写死 `-Xmx`，用百分比：

```bash
docker run --memory=2g myapp \
  java -XX:MaxRAMPercentage=75.0 -jar app.jar
```

这样 JVM 读 `memory.max`（2GB），堆设成 1.5GB，留 500MB 给非堆部分。

默认值是 25%，对容器来说太保守——2GB 的容器只给 512MB 堆，剩下 1.5GB 浪费。生产环境一般设 70% 到 80%。

注意 `MaxRAMPercentage` 只有在**没有显式 `-Xmx`** 时才生效。写了 `-Xmx` 就以 `-Xmx` 为准。

## CPU 也有同样的问题

JVM 的 GC 线程数、JIT 编译线程数、ForkJoinPool 的并行度，都基于 `Runtime.availableProcessors()`。而这个方法读的是 `/proc/cpuinfo`。

```bash
docker run --cpus=2 openjdk:17 java -XshowSettings:system -version 2>&1 | head -5
```

```text
Operating System Metrics:
    Provider: cgroupv2
    Effective CPU Count: 2
```

较新的 JDK 能正确读到 2。但如果是老版本，或者 cgroup 配置特殊，可能读到 16。

后果：JVM 起 16 个 GC 线程，但只有 2 核的配额。线程互相抢 CPU，GC 停顿反而变长。

修正：

```bash
java -XX:ActiveProcessorCount=2 -jar app.jar
```

## Node.js：`--max-old-space-size`

Node 的默认老生代上限：

```text
64 位系统：约 2GB（或物理内存的一半，取小）
```

Node 12 之后会读 cgroup，但行为不完全可靠。显式设置更安全：

```bash
docker run --memory=512m node \
  node --max-old-space-size=384 server.js
```

384MB 堆 + 128MB 非堆（V8 的 code space、外部内存）= 512MB。

Node 的非堆开销比 JVM 小，但仍然存在：

- V8 的 code space（JIT 编译结果）
- Buffer（`Buffer.allocUnsafe` 分配的堆外内存）
- libuv 的线程池

一个常见的坑：**Buffer 不计入 `--max-old-space-size`**。用 `Buffer` 处理大文件时，堆看起来没涨，RSS 却一直涨，最后 OOM。

## Go：`GOMEMLIMIT`

Go 1.19 引入了 `GOMEMLIMIT`，这是一个**软限制**：

```bash
docker run --memory=512m -e GOMEMLIMIT=400MiB mygoapp
```

它的作用是告诉 GC「到 400MB 就开始积极回收」，而不是硬性阻止分配。超过限制仍然会 OOM，但 GC 会更早介入。

注意 Go 的 GC 目标是「存活堆的 2 倍」。如果存活堆 200MB，GC 会等到堆涨到 400MB 才触发。设置 `GOMEMLIMIT` 能压低这个阈值。

Go 1.19 之前没有这个机制，只能靠 `GOGC` 调低触发频率：

```bash
-e GOGC=50    # 默认 100，50 表示更频繁 GC
```

## Python：没有任何自动机制

Python 不做内存预分配，按需申请，所以「启动时就 OOM」的情况很少。但它有两个特殊问题：

**第一，内存碎片。** Python 的内存分配器（pymalloc）会保留已释放的内存池，RSS 只涨不降。一个处理过大请求的进程，即使请求结束，RSS 也不会回落。

表现：`memory.current` 只涨不跌，看起来像泄漏，实际是碎片。

**第二，多进程的内存放大。** Gunicorn / uWSGI 起 4 个 worker，每个 worker 都有一份完整的 Python 解释器和导入的模块。如果用 `fork` 模式，理论上共享（COW），但一旦某个 worker 写了内存，就触发复制。

```text
1 个 worker 用 100MB
4 个 worker 可能用 250MB（部分共享）到 400MB（完全不共享）
```

所以 Python 服务的 `--memory` 要按「单 worker 内存 × worker 数 × 1.2」来估。

## 一份对照表

| 运行时 | 关键参数 | 建议值 | 非堆开销 |
|---|---|---|---|
| JVM | `-XX:MaxRAMPercentage` | 70 到 80 | 堆的 30% 到 50% |
| JVM（固定堆） | `-Xmx` + `--memory` | memory >= Xmx × 1.4 | 同上 |
| Node | `--max-old-space-size` | memory × 0.75 | 25% |
| Go | `GOMEMLIMIT` | memory × 0.8 | 20% |
| Python | 无 | 按 worker 估算 | 视框架 |

## 一个可以直接抄的配置

**Spring Boot：**

```yaml
services:
  api:
    image: myapp:latest
    deploy:
      resources:
        limits:
          memory: 1g
          cpus: '1.5'
    environment:
      JAVA_TOOL_OPTIONS: >-
        -XX:MaxRAMPercentage=70
        -XX:InitialRAMPercentage=40
        -XX:+UseG1GC
        -XX:MaxGCPauseMillis=200
```

`JAVA_TOOL_OPTIONS` 是个好用的环境变量，JVM 启动时会自动读取并应用，不用改 Dockerfile 的 `ENTRYPOINT`。

**Node：**

```yaml
services:
  web:
    image: myapp:latest
    command: ["node", "--max-old-space-size=384", "server.js"]
    deploy:
      resources:
        limits:
          memory: 512m
```

**Go：**

```yaml
services:
  svc:
    image: myapp:latest
    environment:
      GOMEMLIMIT: 400MiB
      GOGC: "80"
    deploy:
      resources:
        limits:
          memory: 512m
```

## 怎么验证配对了

跑起来之后，对比三个数字：

```bash
# 1) cgroup 的 limit
cat /sys/fs/cgroup/memory.max
# 1073741824

# 2) 容器实际 RSS
cat /sys/fs/cgroup/memory.current
# 780000000

# 3) 有没有撞过上限
cat /sys/fs/cgroup/memory.events
# max 0
# oom_kill 0
```

如果 `memory.current` 长期在 limit 的 85% 以上，说明余量不足，一次流量高峰就会 OOM。建议保持在 70% 以下。

如果 `max` 计数在增长但 `oom_kill` 是 0，说明一直在回收边缘，性能已经受损，该加内存了。

::: tip 一句话记住
`-Xmx` 是 JVM 的自我约束，`--memory` 是内核的硬边界，两者互不感知。容器里跑 JVM，`--memory` 至少给 `Xmx` 的 1.4 倍；跑 Node，堆上限设成 limit 的 75%。
:::
