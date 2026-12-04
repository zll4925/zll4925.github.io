# 第十六章　内存：limit 与 OOM 的判定

::: note 本章要回答
`--memory=512m` 是「进程只能用 512MB」吗？为什么读了 400MB 文件却没被 OOM？内核到底按什么标准杀进程？
:::

## `--memory` 限的不是「进程内存」

这是最普遍的误解。

```bash
docker run --memory=512m myapp
```

很多人以为这表示「进程的堆最多 512MB」。不是。cgroup 的 `memory.max` 限制的是这个 cgroup 里**所有**内存占用，包括三类完全不同的东西：

| 类别 | `memory.stat` 字段 | 是什么 | 可回收吗 |
|---|---|---|---|
| 匿名内存 | `anon` | 进程的堆、栈、`malloc` 出来的 | 不可回收（除非 swap） |
| 文件缓存 | `file` | 读过的文件页（page cache） | **可回收** |
| 内核内存 | `kernel` | socket buffer、页表、slab | 部分可回收 |

关键在第二行：**page cache 算进用量，但它是可回收的。**

所以一个容器 `cat` 了一个 400MB 的文件，`memory.current` 会显示 400MB 左右，但不会被 OOM——因为内核在内存压力下会直接丢弃这些缓存页，不需要杀进程。

只有 `anon` 超过限制，才会触发 OOM。

## 看真实构成

```bash
cat /sys/fs/cgroup/memory.current
# 402653184      （384MB）

cat /sys/fs/cgroup/memory.stat
```

```text
anon 268435456          ← 256MB，进程真实占用
file 134217728          ← 128MB，可回收的缓存
kernel 8388608          ← 8MB，内核对象
slab 4194304
sock 1048576
```

这个容器的 limit 是 512MB，当前 384MB。看起来「用了 75%」，但真实压力只有 `anon` 的 256MB（50%）。剩下 128MB 随时可以被回收。

排查内存问题时，**只看 `memory.current` 会误判**，必须看 `anon`。

## OOM 是怎么发生的

当 cgroup 的内存用量达到 `memory.max`，且内核无法通过回收（丢弃 page cache、换出匿名页）腾出空间时，就会触发 OOM killer。

OOM killer 的选择逻辑：

```text
1. 在 cgroup 内找 oom_score 最高的进程
2. oom_score ≈ 内存占用 / 总内存 * 1000 + oom_score_adj
3. 杀掉它，释放内存
4. 如果还不够，继续杀下一个
```

`oom_score_adj` 是一个 -1000 到 1000 的调整值，可以人为干预：

```bash
# 让某个进程更不容易被杀
docker run --oom-score-adj=-500 myapp

# 让某个进程优先被杀（适合可牺牲的批处理）
docker run --oom-score-adj=500 batch-job
```

Docker 默认把容器的 `oom_score_adj` 设为 0（除了容器内 PID 1 会被调低到 -998，防止误杀 init）。

这意味着：**容器 OOM 时，死的是容器内占用最大的那个进程，不是容器本身。**

对于一个 JVM 应用，死的是 `java` 进程，容器退出，退出码 137。

## 确认是不是 OOM

三个地方可以确认：

```bash
# 1) 容器状态
docker inspect app --format '{{.State.OOMKilled}}'
# true

# 2) 退出码
docker inspect app --format '{{.State.ExitCode}}'
# 137

# 3) cgroup 事件计数（容器还活着时）
cat /sys/fs/cgroup/memory.events
```

```text
low 0
high 0
max 12          ← 撞到 memory.max 的次数
oom 3           ← 触发 OOM 的次数
oom_kill 3      ← 实际杀掉进程的次数
```

`max` 和 `oom_kill` 的差异值得注意：`max` 计数包含「撞到上限但通过回收解决了」的情况，`oom_kill` 才是真的杀了进程。

如果 `max` 很高但 `oom_kill` 是 0，说明容器一直在内存压力的边缘，性能会明显下降（频繁回收），但没有崩。

宿主机上还能看到内核日志：

```bash
dmesg -T | grep -i "killed process"
# [Thu Dec  3 10:22:41 2026] Out of memory: Killed process 3847 (java)
#   total-vm:8388608kB, anon-rss:524288kB, file-rss:0kB
```

`anon-rss` 那一项就是被杀时的真实匿名内存占用。

## `memory.high`：软限制

cgroup v2 多了一个 `memory.high`，Docker 通过 `--memory-reservation` 设置。

```bash
docker run --memory=1g --memory-reservation=512m myapp
```

语义：

- 用量超过 `high`（512MB）时，内核开始**积极回收**，并让分配变慢
- 用量超过 `max`（1GB）时，才 OOM

效果是「软着陆」：超过预留值后应用会变慢（因为分配被节流），但不会被杀。给了一个缓冲窗口，让应用有机会自己释放内存。

适合「平时用 300MB，峰值 900MB」这类有明显波动的服务。

## swap 的语义很绕

```bash
docker run --memory=512m myapp
```

这一条命令，容器实际能用的内存是 **512MB 内存 + 512MB swap = 1GB**。

因为 `--memory-swap` 没设时，默认等于 `--memory` 的两倍，其中一半是内存，一半是 swap。

三种组合：

| 参数 | 内存 | swap | 总计 |
|---|---|---|---|
| `--memory=512m` | 512MB | 512MB | 1GB |
| `--memory=512m --memory-swap=512m` | 512MB | 0 | 512MB |
| `--memory=512m --memory-swap=1g` | 512MB | 512MB | 1GB |
| `--memory=512m --memory-swap=-1` | 512MB | 无限 | 无限 |

第二行是关键：**要禁用 swap，必须把 `--memory-swap` 设成和 `--memory` 相等**，而不是设成 0（设 0 表示用默认值）。

为什么要禁用 swap？因为 swap 会让「内存不足」变成「变慢」，问题被掩盖。容器场景下通常希望快速失败（OOM 重启）而不是慢速降级。

## 一个真实的内存曲线

某 Python 服务的 `memory.current` 曲线：

```text
10:00  180MB
10:15  210MB
10:30  245MB
10:45  280MB
11:00  512MB  ← OOM
11:01  95MB   ← 重启后
```

看起来像内存泄漏。但看 `memory.stat` 的 `anon` 和 `file`：

```text
时间    anon    file
10:00   150MB   30MB
10:30   160MB   85MB
10:45   165MB   115MB
11:00   170MB   342MB  ← OOM
```

`anon` 几乎没涨（150 到 170MB），涨的全是 `file`。

问题不在内存泄漏，在于这个服务每分钟读一批 CSV 文件做统计，page cache 一直累积。当 `file` 涨到 342MB，`anon` 的 170MB 加上去就撞了 512MB 上限。

内核本可以回收 `file`，但回收需要时间，而分配是瞬时的。在「读一个大文件」的瞬间，`anon` 和 `file` 同时冲高，来不及回收，就 OOM 了。

解法：把 limit 调到 1GB（给 page cache 留空间），或者读完文件后主动 `posix_fadvise(POSIX_FADV_DONTNEED)` 丢弃缓存。

## 三个实践建议

**第一，limit 要留余量。**

```yaml
# 反例：贴着实际用量设
--memory=256m    # 实际用 240MB

# 正例：留 30% 到 50%
--memory=384m
```

因为 page cache、突发流量、GC 峰值都会让瞬时用量超过平均值。

**第二，Java 服务的 limit 要比堆大 50% 以上。**

堆 512MB 的 JVM，除了堆还有元空间、线程栈、直接内存、JIT 代码缓存。这些加起来通常是堆的 30% 到 60%。

```text
-Xmx512m 的 JVM，实际 RSS 通常在 700MB 到 850MB
```

所以 `--memory` 至少给 1GB。第 17 章详细算这笔账。

**第三，监控 `memory.events` 的 `max` 计数。**

```bash
# 定期采集，看增长趋势
cat /sys/fs/cgroup/memory.events | awk '/^max/{print $2}'
```

`max` 持续增长说明容器一直在压力边缘，即使没有 OOM，性能也已经受损。

::: tip 一句话记住
`--memory` 限的是 `anon + file + kernel` 的总和，但只有 `anon` 不可回收。判断真实压力看 `memory.stat` 的 `anon`，判断有没有被杀看 `memory.events` 的 `oom_kill`。
:::
