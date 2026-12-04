<!-- part: 第五部分　资源：配额与上限的两本账 -->

# 第十五章　CPU：权重和上限是两回事

::: note 本章要回答
`--cpus=1.5` 和 `--cpu-shares=1536` 有什么区别？为什么限制了 CPU 之后，P99 延迟反而涨了？容器 CPU 用不满但请求很慢是怎么回事？
:::

## 两个参数，两种语义

Docker 的 CPU 限制有两个容易混淆的参数。

```bash
# 参数一：上限
docker run --cpus=1.5 myapp

# 参数二：权重
docker run --cpu-shares=1536 myapp
```

**`--cpus` 是硬上限。** 不管机器多空闲，这个容器每 100ms 最多只能用 150ms 的 CPU 时间。

**`--cpu-shares` 是相对权重。** 只在 CPU 争抢时起作用。机器空闲时，这个容器可以用满所有核；只有在多个容器同时抢 CPU 时，才按权重分配。

用生活化的比喻：

- `--cpus` 是「你每小时最多能花多少钱」
- `--cpu-shares` 是「你和室友分账时的比例」

一个人在家时，`--cpu-shares` 没有任何效果，你能用全部。三个人同时用，才按 512:1024:1536 分。

## 落到 cgroup 文件上

cgroup v2 下：

```bash
# --cpus=1.5
cat /sys/fs/cgroup/cpu.max
# 150000 100000
# ↑ quota  ↑ period（微秒）

# --cpu-shares=1536
cat /sys/fs/cgroup/cpu.weight
# 153
```

`cpu.max` 的两个数字是「每 period 微秒内，最多用 quota 微秒」。默认 period 是 100ms（100000 微秒），所以 `--cpus=1.5` 就是 `150000 100000`。

`cpu.weight` 是 cgroup v2 的权重，范围 1 到 10000，默认 100。Docker 把 `--cpu-shares`（范围 2 到 262144，默认 1024）按比例映射过来：

```text
weight = 1 + ((shares - 2) * 9999) / 262142
```

所以 `--cpu-shares=1024` 映射成 weight 约 100，`--cpu-shares=512` 约 50，`--cpu-shares=1536` 约 153。

cgroup v1 下对应的文件是 `cpu.cfs_quota_us` / `cpu.cfs_period_us` 和 `cpu.shares`。逻辑一样，文件名不同。

## throttling：延迟毛刺的来源

这是 `--cpus` 最容易被忽略的副作用。

假设一个容器设了 `--cpus=1`，也就是每 100ms 最多用 100ms CPU。现在来了一个请求，需要 150ms 的 CPU 时间。

```text
周期 1（0-100ms）：用满 100ms，配额耗尽，被强制挂起
周期 2（100-200ms）：继续用 50ms，请求完成
```

请求的总耗时不是 150ms，而是 150ms 加上等待下一个周期的时间，实际可能到 180ms 甚至 200ms。

这个「被强制挂起」就是 **throttling**。

问题在于，如果这个请求持有锁，那么锁的持有时间也被拉长了。其他等锁的请求跟着变慢。一个本来 50ms 的请求，可能因为等锁变成 300ms。

这就是「限制了 CPU 之后 P99 反而涨了」的机制。

## 怎么判断有没有被限流

```bash
cat /sys/fs/cgroup/cpu.stat
```

```text
nr_periods 12345
nr_throttled 892
throttled_usec 15600000
```

三个数字的含义：

- `nr_periods`：一共经历了多少个调度周期
- `nr_throttled`：其中有多少个周期被限流了
- `throttled_usec`：累计被限流的时间（微秒）

判断标准：

```text
nr_throttled / nr_periods > 5%   → 有影响
nr_throttled / nr_periods > 20%  → 严重影响延迟
```

892 / 12345 = 7.2%，说明大约每 14 个周期就有一次被卡住。对于一个 QPS 100 的服务，这意味着每秒有 7 个请求受影响。

## 一个真实案例

某服务设了 `--cpus=2`，机器 16 核。监控显示 CPU 使用率只有 25%（2/8），看起来很健康。但用户反馈接口偶尔慢。

查 `cpu.stat`：

```text
nr_periods 864000
nr_throttled 432000
throttled_usec 21600000000
```

50% 的周期被限流，累计限流时间 21600 秒（6 小时）。

原因：服务有定时任务，每分钟整点会做一次批量处理，那一刻需要 5 核的算力。平时只用 0.3 核，但整点那 2 秒内，2 核的上限直接被撞满，所有在线请求被挂起。

解法有两个：

- 把 `--cpus` 调大到 4，给突发留余量
- 把批量任务拆小，或者限制它的并发

最终选了第二个，因为成本更低。

## `--cpuset-cpus`：绑核

```bash
docker run --cpuset-cpus="0,1" myapp
```

这个参数把容器绑定到指定的物理核上，不和别的容器抢。

三个效果：

- **消除上下文切换**：容器只在 0、1 号核上跑，缓存命中率高
- **完全隔离**：其他容器用不到这两个核
- **NUMA 亲和**：如果 0、1 号核在同一个 NUMA 节点，内存访问延迟低

代价是资源浪费——绑定的核即使空闲，别的容器也用不了。

适合的场景：延迟极其敏感的中间件（Redis、消息队列），或者需要稳定性能基准的压测。

不适合：普通的 Web 服务，因为流量波动大，绑核会导致「闲时浪费、忙时不够」。

## 三个参数的组合

```bash
docker run \
  --cpus=2 \                    # 最多 2 核
  --cpu-shares=1024 \           # 竞争时的权重（默认值）
  --cpuset-cpus="0-7" \         # 只能用 0-7 号核
  myapp
```

三者的关系：

```text
cpuset  决定「能用哪些核」        —— 集合
cpus    决定「总共能用多少」      —— 上限
shares  决定「抢的时候分多少」    —— 比例
```

一个常见误区：以为 `--cpus=2` 加 `--cpuset-cpus="0-7"` 就是「用 2 个核」。实际是「在 0-7 这 8 个核上跑，但总共的 CPU 时间不超过 2 核」。它可以在 8 个核之间来回切换，只是总和受限。

## 容器里的 `nproc` 和 `top`

```bash
docker run --cpus=0.5 alpine nproc
# 16    ← 宿主机的核数

docker run --cpus=0.5 alpine top -bn1 | head -3
# %Cpu(s):  3.2 us,  1.1 sy, ...   ← 宿主机的整体使用率
```

两个都不准。要看真实配额：

```bash
docker run --cpus=0.5 alpine cat /sys/fs/cgroup/cpu.max
# 50000 100000
```

这个「看到的不等于能用的」问题，在 Java 和 Node 里会导致严重的配置错误（第 17 章细讲）。

## 一个配置建议

对于大多数 Web 服务：

```yaml
services:
  api:
    deploy:
      resources:
        limits:
          cpus: '2'
        reservations:
          cpus: '0.5'
```

- `limits` 对应 `--cpus`，是硬上限
- `reservations` 对应 `--cpu-shares` 的效果，是「保证至少能用到」

注意 compose 里 `deploy.resources` 在非 Swarm 模式下也生效（Docker Compose v2 支持），但有些老版本需要写 `cpus:` 在服务级别。

::: tip 一句话记住
`--cpus` 是硬上限，会产生 throttling；`--cpu-shares` 是竞争权重，空闲时不生效。看到「CPU 用不满但延迟高」，先查 `cpu.stat` 的 `nr_throttled`。
:::
