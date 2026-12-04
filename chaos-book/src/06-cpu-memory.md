<!-- part: 二、基础设施故障 -->
# 第 6 章　CPU 与内存故障

> CPU 和内存的故障有个共同点：**它们不报错，只是让所有东西都变慢，或者让某个东西突然死掉**。前者容易被误判为“程序有问题”，后者容易被误判为“随机故障”。这一章讲怎么把它们变成可控、可观测、可归因的实验。

## 6.1 CPU 故障的四种形态

```text
① 打满（CPU 100%）
   最直观，但不一定是问题（如果服务本来就吃 CPU）

② 被抢（steal time）
   虚拟化环境特有：宿主机把你的 CPU 分给了别的 VM
   表现：你的进程"应该跑满"但只跑到 60%

③ 限流（cgroup 配额）
   容器环境特有：cfs_quota 用尽，线程被"冻结"到下一个周期
   表现：CPU 使用率不高，但吞吐上不去，延迟抖动

④ 上下文切换风暴
   线程数远大于核数，CPU 时间全花在切换上
   表现：%sys 高，%usr 低，吞吐极差
```

## 6.2 打满 CPU

```bash
# ═══ 基线 ═══
nproc                      # 8
cat /sys/fs/cgroup/cpu.max # cgroup v2：800000 100000（8 核）

# ═══ 注入：全部打满 ═══
stress-ng --cpu 0 --cpu-method all --timeout 120s &
# --cpu 0 表示所有核

# ═══ 注入：只打部分核（更精确）═══
# 打 2 个核（8 核的 25%）
stress-ng --cpu 2 --cpu-method matrixprod --timeout 120s &

# ═══ 观测 ═══
top -bn1 | head -12
mpstat -P ALL 1 3
# Linux 8.4.0  (host)  11/20/24  _x86_64_  (8 CPU)
# 
# 11:20:01  CPU    %usr   %nice    %sys  %iowait   %steal   %idle
# 11:20:02  all   75.02    0.00    1.21    0.03     0.00    23.74
# 11:20:02    0   99.01    0.00    0.99    0.00     0.00     0.00  ← 被打满
# 11:20:02    1   99.00    0.00    1.00    0.00     0.00     0.00  ← 被打满
# 11:20:02    2    2.00    0.00    1.00    0.00     0.00    97.00
# ...
```

```text
CPU 打满对应用的影响（关键：不是线性的）：

假设一个服务的 CPU 使用率平时是 40%，发生 2 倍的计算量：
  ① 40% → 80%：借点余量，延迟略涨（+10%）
  ② 80% → 100%：开始排队，延迟明显涨（+100%）
  ③ 100% 长期：队列越来越长，延迟无限涨
  
最后一段（80%→100%）的延迟涨幅是前一段的 10 倍以上。
这就是为什么"CPU 只涨了 20%"可能是灾难。
```

```yaml
# 实验：验证"CPU 从 40% 涨到 90% 会不会打挂"
假设: 注入 2 核 CPU 压力（约 25% 总 CPU）后，
      订单接口 P99 涨幅不超过 50%，成功率 >= 99.5%

观测点（关键）:
  - 应用的运行队列长度（load average / runqueue）
  - 线程池 active 数（是否堆积）
  - P99 延迟（不是平均值！）

预期失败模式:
  - load average 从 2 涨到 8 → 说明 CPU 已成瓶颈
  - 线程池 active 涨到上限 → 说明处理速度跟不上
  - P99 涨 3 倍而 P50 只涨 20% → 典型的排队效应
```

## 6.3 CPU 限流（容器环境最常见）

```bash
# ═══ 看当前的限流情况（cgroup v1）═══
cat /sys/fs/cgroup/cpu/cpu.stat
# nr_periods 120000
# nr_throttled 45000        ← 被限流的周期数
# throttled_time 3200000000 ← 被限流的总时间（纳秒）
# 
# 限流比例 = 45000 / 120000 = 37.5%  ← 这很高！

# ═══ cgroup v2 ═══
cat /sys/fs/cgroup/cpu.stat
# nr_periods 120000
# nr_throttled 45000
# throttled_usec 3200000

# ═══ K8s 里查 ═══
kubectl get pod <pod> -o jsonpath='{.spec.containers[0].resources}'
# {"limits":{"cpu":"1"},"requests":{"cpu":"500m"}}
# → limit 1 核，如果实际需要 1.5 核，就会被限流

# 查容器的实际限流情况
# 方法：进容器读 cgroup 文件
kubectl exec <pod> -- cat /sys/fs/cgroup/cpu.stat
```

```text
CPU 限流的机制（必须理解）：

  cfs_period_us = 100000（100ms，一个周期）
  cfs_quota_us  = 100000（1 核 = 每 100ms 有 100ms 的 CPU 时间）
  
  如果在一个周期内，容器用了超过 100ms 的 CPU：
  → 它的所有线程被"冻结"
  → 等到下一个周期才能继续
  → 冻结时间最长 100ms
  
  这就是"CPU 使用率只有 50%，但延迟有 100ms 抖动"的原因。
```

```bash
# ═══ 注入：让容器超限 ═══
# 把 limit 从 1 核调到 0.5 核（不改代码，只改资源）
kubectl set resources deploy/myapp -c myapp --limits=cpu=500m

# 或者用 stress 在容器里打满
kubectl exec <pod> -- sh -c 'stress-ng --cpu 4 --timeout 120s'

# ═══ 观测 ═══
# ① 限流比例（关键指标）
kubectl exec <pod> -- cat /sys/fs/cgroup/cpu.stat | grep nr_throttled

# ② 从 Prometheus（cadvisor 提供）
# container_cpu_cfs_throttled_periods_total
# container_cpu_cfs_periods_total
```

```promql
# 限流比例
rate(container_cpu_cfs_throttled_periods_total[5m])
/ rate(container_cpu_cfs_periods_total[5m])
# > 0.1（10%）就要关注，> 0.3 是严重问题

# 被限流的时间比例
rate(container_cpu_cfs_throttled_seconds_total[5m])
```

::: warn 小心踩坑
- **`limits.cpu` 是“硬上限”，`requests.cpu` 只影响调度**。很多团队只配 requests 不配 limits，或者 limits 配得刚好等于稳态使用量，稍有波动就被限流。
- **限流不会体现在 CPU 使用率上**。CPU 使用率看起来 50%，但实际已经被限流了 40% 的周期，延迟有周期性抖动。
- **延迟抖动的周期就是限流周期（100ms）**。如果看到 P99 延迟大约等于 100ms 的整数倍，几乎可以确定是 CPU 限流。
- **Java 应用尤其要注意**：JVM 的线程数多（GC 线程、编译线程），更容易撞上限流。
:::

## 6.4 CPU 被抢（虚拟化 / 共享节点）

```bash
# ═══ 观测 steal time ═══
mpstat 1 5 | grep -E 'CPU|steal'
# %steal > 5% 就要关注，> 20% 是严重问题

# ═══ 判断是不是宿主机的问题 ═══
# 如果是虚拟机：
#   steal 高 = 宿主机把 CPU 分给了其他 VM
#   你无法解决，只能迁走或者升级规格

# 如果是 K8s 共享节点：
#   可能是邻居 Pod 在抢
kubectl top pods --sort-by=cpu -A | head -10
```

```text
"被抢"和"自己打满"的区别：

  自己打满：%usr 高，%steal 低，load average 高
  被抢：    %usr 低，%steal 高，load average 高

两者都表现为"慢"，但解法完全不同：
  自己打满 → 优化代码 / 扩容
  被抢     → 迁走 / 独占资源 / 换规格
```

## 6.5 上下文切换风暴

```bash
# ═══ 注入 ═══
# 创建大量线程做简单的任务
stress-ng --switch 64 --timeout 60s
# 64 个线程，在 8 核上疯狂切换

# ═══ 观测 ═══
vmstat 1 5
# procs -----------memory---------- ---swap-- -----io---- -system-- ------cpu-----
#  r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa st
# 66  0      0 1200000  80000 900000    0    0     0     0 12000 45000 20 75  5  0  0
#                                                           ↑     ↑    ↑  ↑
#                                                   中断/秒 上下文切换/秒 us sy
#
# cs = 45000（每秒 4.5 万次上下文切换，8 核 → 每核 5600 次）
# 正常应该在 5000-20000 之间

# pidstat 看具体进程
pidstat -w 1 3
```

```text
上下文切换的代价：
  一次切换约 1-5 微秒（不含 cache miss）
  每秒 4.5 万次 = 45-225 毫秒的 CPU 时间（在 8 核上占 0.5-3%）
  
  但真正的代价是 cache 失效：
  切换后 L1/L2 cache 是冷的，前几千个指令都要从内存读
  → 有效算力下降 30-70%

所以：%sys 高 + %usr 低 + cs 高 = 上下文切换风暴
      这时的"CPU 很忙但吞吐很低"是正常的
```

## 6.6 内存故障的四种形态

```text
① 泄漏（缓慢增长）
   应用不断申请不释放，最终 OOM
   关键特征：内存曲线是斜向上的直线

② 尖峰（瞬间暴涨）
   某个请求/任务导致大量分配
   关键特征：内存曲线是尖刺

③ 碎片（有空间但分配不到）
   大块内存分配失败，即使总空闲很多
   关键特征：OOM 但 MemAvailable 还有

④ 缓存膨胀（page cache / slab）
   文件缓存占满了内存，应用拿不到
   关键特征：free 很小但 cache 很大
```

## 6.7 内存泄漏的注入

```bash
# ═══ 方法一：stress-ng 渐进式占用 ═══
# 每 10 秒增加 100MB，最多 2GB
stress-ng --vm 1 --vm-bytes 2G --vm-keep --vm-hang 10 --timeout 300s

# ═══ 方法二：用 Python 写一个"真泄漏" ═══
python3 -c "
import time, sys
leak = []
while True:
    leak.append(bytearray(10 * 1024 * 1024))   # 每次 10MB，永不释放
    print(f'allocated {len(leak) * 10} MB', flush=True)
    time.sleep(2)
"
# Ctrl-C 后内存会被回收（因为是进程内对象）

# ═══ 方法三：真正不可回收的泄漏（用 mmap 且不释放）═══
python3 -c "
import mmap, time
maps = []
while True:
    m = mmap.mmap(-1, 100 * 1024 * 1024)   # 匿名映射 100MB
    m.write(b'x' * 1024)                    # 触碰一下，确保真的分配
    maps.append(m)
    print(f'{len(maps) * 100} MB')
    time.sleep(2)
"
```

```bash
# ═══ 观测 ═══
# ① 实时内存
free -h
watch -n 1 'free -m | grep -E "Mem|Swap"'

# ② 更准的可用内存（4.4+）
cat /proc/meminfo | grep -E 'MemTotal|MemFree|MemAvailable|Buffers|Cached|Slab|SReclaimable|SUnreclaim'
# MemAvailable 才是"应用能用的"

# ③ 单个进程的内存构成
cat /proc/<pid>/status | grep -E 'VmRSS|VmSize|VmData|VmStk|VmSwap'
# VmRSS    实际的物理内存（最重要）
# VmSize   虚拟地址空间（可能远大于 RSS）
# VmData   数据段（堆）

# ④ 进程内存的详细分布
pmap -x <pid> | tail -20

# ⑤ 内存增长的来源（如果是 Java）
jcmd <pid> GC.heap_info
jmap -histo:live <pid> | head -20
```

```text
内存泄漏的三个阶段（关键认知）：

阶段一：泄漏发生（几小时到几天）
  内存缓慢增长，应用仍然正常
  → 监控上表现为"RSS 曲线斜向上"
  → 这时候没人注意

阶段二：触发 GC 压力（泄漏到 60-80%）
  → GC 频次上升（Java）或者 page cache 被挤掉（其他语言）
  → 延迟上升，吞吐下降
  → 通常被误判为"性能问题"

阶段三：OOM
  → 内核杀掉进程，或者 malloc 返回 NULL
  → 应用重启，内存归零，一切恢复正常
  → 于是问题被"解决"了（其实没有）
```

```yaml
# 实验：验证"内存泄漏的早期告警是否有效"
假设: 注入 50MB/分钟的泄漏速率后，
      应该在 60 分钟内有告警（而不是等到 OOM）

观测点:
  - 应用 RSS 的增长速率
  - GC 频次的变化（如果是 Java）
  - 是否有"内存增长率"告警

预期问题（常见）:
  - 只有"内存使用率 > 80%"的告警，没有"增长率"告警
  - 80% 到 OOM 可能只有 10 分钟，来不及处理
```

```promql
# 更好的告警：内存增长率
# 预测 4 小时后会不会 OOM
predict_linear(
  container_memory_working_set_bytes{container="myapp"}[1h],
  4 * 3600
) > container_spec_memory_limit_bytes{container="myapp"}

# 或者：距离 OOM 还有多久
(
  container_spec_memory_limit_bytes - container_memory_working_set_bytes
) / deriv(container_memory_working_set_bytes[30m]) / 60
# 结果单位是分钟
```

## 6.8 OOM Killer 的行为

```bash
# ═══ 看 OOM 的评分 ═══
cat /proc/<pid>/oom_score
cat /proc/<pid>/oom_score_adj

# oom_score 是内核算的（0-1000，越高越容易被杀）
# oom_score_adj 是你可以调的（-1000 到 1000）
echo -1000 > /proc/<pid>/oom_score_adj   # 永不被杀（危险）
echo 1000 > /proc/<pid>/oom_score_adj    # 优先被杀

# ═══ 观察 OOM 事件 ═══
dmesg -T | grep -i 'oom\|killed process'
journalctl -k | grep -i oom

# 典型输出：
# [Wed Nov 20 11:20:01 2024] myapp invoked oom-killer: gfp_mask=0x..., order=0
# [Wed Nov 20 11:20:01 2024] oom-kill:constraint=CONSTRAINT_MEMCG,
#   nodemask=(null),cpuset=/,mems_allowed=0,
#   task=myapp,pid=12345,uid=1000
# [Wed Nov 20 11:20:01 2024] Memory cgroup out of memory: Killed process 12345 (myapp)
```

```text
OOM Killer 的选择规则（简化版）：

① 先看 cgroup 限制（容器环境）
   → 容器的内存超了，只杀容器内的进程
   
② 再看 oom_score
   score = (RSS / 总内存) × 1000 + oom_score_adj
   → 吃内存最多的最容易被杀

③ 内核进程和关键进程有保护（负的 adj）

关键认知：
  OOM Killer 杀掉进程后，内存立刻释放，
  但如果是容器的主进程被杀，容器会重启，
  重启期间服务不可用（通常 5-30 秒）。
```

::: warn 小心踩坑
- **设置 `oom_score_adj = -1000` 很危险**。如果这个进程真的泄漏到占满内存，内核会杀别的进程（可能是 sshd、systemd），导致系统无法登录。
- **容器的 `limits.memory` 是硬限制**。超了直接 OOM，不会有任何"缓冲"。
- **Java 的堆大小不等于容器内存**。JVM 还有其他内存（Metaspace、线程栈、DirectBuffer）。容器 limit 4Gi 时，堆最多设 2.5-3Gi。
- **`free` 显示的 free 很小是正常的**。Linux 会用空闲内存做缓存，看 `MemAvailable` 才对。
:::

## 6.9 CPU 与内存实验的注意事项

```text
CPU 实验：
  ✓ 相对安全（只影响速度，不损坏数据）
  ✓ 可以做得比较激进（打满 5 分钟）
  ✗ 但要注意：可能引发健康检查失败 → Pod 重启 → 影响扩大
  → 所以要监控"因为健康检查失败而重启的次数"

内存实验：
  ✓ 也很安全（不损坏数据）
  ✗ 但 OOM 会杀进程，可能杀掉关键进程
  ✗ 而且 OOM 后的重启会触发"冷启动"，影响时间比注入时间长
  → 建议：注入到 80% 就停，不要真的触发 OOM
```

```yaml
# 内存实验的安全边界
injection:
  type: memory_stress
  percent: 80              # 只占 80%，不触发 OOM
  duration: 120s
  
abort_conditions:
  - container_memory_working_set_bytes / limit > 0.9   # 90% 就停
  - oom_kill_total > 0                                  # 有任何 OOM 立刻停
  - restart_count > 1                                   # 有重启立刻停
```

## 6.10 一个真实的 CPU 限流事故

```text
背景：某服务从 4 核物理机迁到 K8s，配了 limits.cpu = 2。
      压测通过（QPS 达标），上线后一切正常。
      
三周后，业务量增长了 60%。

现象：
  QPS 从 2000 掉到 800，但 CPU 使用率显示只有 45%。
  团队判断"CPU 还有余量，是代码有问题"，排查了两天。

定位：
  kubectl exec <pod> -- cat /sys/fs/cgroup/cpu.stat
  nr_periods 3600
  nr_throttled 3100        ← 86% 的周期被限流！
  
  真实情况：
  CPU 使用率 45% 是"平均"，但业务是突发型的：
    每秒有 200ms 的突发（处理一批请求，需要 3 核）
    在 3 核的需求下，2 核的 quota 在 100ms 内就用完了
    → 剩下的时间里所有线程被冻结
    → 那 200ms 的突发被拉长到 500ms
    → P99 从 80ms 涨到 400ms
    → 超时的请求变多，重试变多，雪上加霜

根因：
  ① limits.cpu 按"平均值"配的，没考虑突发
  ② 没有 CPU 限流的监控（nr_throttled）
  ③ "CPU 使用率 45%" 这个指标误导了所有人

修复：
  ① limits.cpu 从 2 调到 4（留出突发空间）
  ② 加 nr_throttled 的告警（> 5% 就报）
  ③ 给团队培训："容器里的 CPU 使用率不是真相"

更深的问题：
  这个服务用限流是因为它是突发型负载。
  对于突发型负载，应该：
  ① 不设 limits.cpu（只设 requests）
  ② 或者设一个较大的 limits + 用 HPA 按 CPU 扩容
  ③ 或者用 CPU 的 burst 特性（Linux 6.x 的 cpu.max.burst）
```

::: tip 一句话记住
CPU 和内存的故障都有一个共同的迷惑性：**平均指标正常，分位指标灾难**。
CPU 使用率 45% 但 86% 的周期被限流；内存使用率 70% 但每分钟泄漏 50MB。
所以这两类实验的观测必须看**限流比例、队列长度、增长率**，不要看平均值。
:::

::: note 补充说明
Linux 6.4+ 的 cgroup v2 支持 `cpu.max.burst`，允许容器在空闲周期"攒"一些 CPU 额度，在突发时使用。这解决了"突发型负载被限流"的问题，但目前 K8s 还不支持通过 resources 配置它（需要手动写 cgroup）。如果你的服务是突发型，而 K8s 版本较高，可以关注这个特性。
:::

::: do 动手试试
```bash
# 1. 检查你服务的 CPU 限流情况（K8s）
POD=$(kubectl get pod -l app=myapp -o name | head -1)
kubectl exec $POD -- cat /sys/fs/cgroup/cpu.stat 2>/dev/null || \
  kubectl exec $POD -- cat /sys/fs/cgroup/cpu/cpu.stat

# 计算限流比例
kubectl exec $POD -- sh -c '
  T=$(awk "/nr_throttled/{print \$2}" /sys/fs/cgroup/cpu.stat 2>/dev/null || \
      awk "/nr_throttled/{print \$2}" /sys/fs/cgroup/cpu/cpu.stat)
  P=$(awk "/nr_periods/{print \$2}" /sys/fs/cgroup/cpu.stat 2>/dev/null || \
      awk "/nr_periods/{print \$2}" /sys/fs/cgroup/cpu/cpu.stat)
  echo "throttled: $T / periods: $P = $((T*100/P))%"
'

# 2. 检查容器的内存与 limit 的差距
kubectl top pod -A --sort-by=memory | head -10
kubectl get pods -A -o json | jq -r '
  .items[] | select(.spec.containers[0].resources.limits.memory) |
  "\(.metadata.namespace)/\(.metadata.name) limit=\(.spec.containers[0].resources.limits.memory)"' | head -10

# 3. 检查有没有 OOM 历史
kubectl get pods -A -o json | jq -r '
  .items[] | select(.status.containerStatuses[]?.lastState.terminated.reason == "OOMKilled") |
  "\(.metadata.namespace)/\(.metadata.name): OOMKilled at \(.status.containerStatuses[0].lastState.terminated.finishedAt)"'

# 4. 测一下你节点的 steal time
mpstat 1 3 | tail -3
```
:::
