<!-- part: 第一部分　地基：一个请求怎么被接住 -->
# 第 4 章　连接：为什么一个请求要占两个

`stub_status` 显示 200 个 active 连接，`worker_connections` 是 1024，看起来还有很大余量。

但压测到 600 并发时，error.log 开始刷：

```text
worker_connections are not enough
```

原因很简单：**每个反向代理请求占两个连接**——一个连客户端，一个连上游。200 个 active 背后可能是 400 个连接；600 并发就是 1200 个，超过 1024 了。

这一章把连接这件事算清楚。

## 4.1 两种连接，两套参数

```text
客户端 ──[连接 A]──► Nginx ──[连接 B]──► 上游
         keepalive_timeout      upstream { keepalive }
         keepalive_requests     proxy_http_version 1.1
```

**连接 A（下行）**由 `keepalive_timeout` 控制空闲多久关闭，`keepalive_requests` 控制一个连接最多服务多少个请求。

**连接 B（上行）**由 `upstream` 块里的 `keepalive` 控制池子大小。

这两套参数**互不影响**，而且默认值差异很大：

```nginx
# 下行：默认开启
keepalive_timeout 75s;
keepalive_requests 1000;      # 1.15.3 之前是 100

# 上行：默认关闭！必须显式配
upstream backend {
    server 10.0.0.1:8080;
    keepalive 32;              # 不写就是 0，即不复用
}
```

## 4.2 上游 keepalive 的三个条件

只写 `keepalive 32;` 是**不够的**。三个条件缺一不可：

```nginx
upstream backend {
    server 10.0.0.1:8080;
    keepalive 32;
    keepalive_requests 1000;
    keepalive_timeout 60s;
}

server {
    location / {
        proxy_pass http://backend;
        proxy_http_version 1.1;                        # ① 必须 1.1
        proxy_set_header Connection "";                # ② 清掉 close
    }
}
```

**① `proxy_http_version 1.1`**：默认是 1.0，而 1.0 不支持 keepalive。

**② `proxy_set_header Connection ""`**：Nginx 默认会发 `Connection: close`，必须显式清空。

**③ `upstream` 里有 `keepalive N`**：N 是**每个 worker** 的池子大小，不是全局。

::: warn 最常见的「开了等于没开」
只加了 `keepalive 32;`，没加 `proxy_http_version 1.1` 和 `Connection ""`。

结果：连接池永远是空的，每个请求都新建 TCP 连接。表现是上游的 `TIME_WAIT` 很高、QPS 上不去、上游的 `accept` 队列经常满。

验证方法：在 `log_format` 里加 `$upstream_http_connection` 和 `$upstream_addr`，看同一个上游 IP 是否在复用。或者直接在上游用 `ss -tan | grep ESTAB` 数连接数——如果连接数约等于 QPS × 响应时间，说明没复用。
:::

## 4.3 连接数到底怎么算

先把公式写出来：

```text
需要的内核 fd 数 ≈ worker_processes × worker_connections × 2
（×2 是因为每个连接在 Nginx 侧是一个 fd，在上游侧也是）

单个 worker 能承载的客户端并发 ≈ worker_connections ÷ (1 + 是否代理)
```

举例：`worker_processes 4`、`worker_connections 1024`、纯反向代理。

- 每个 worker 能同时持有 1024 个连接，其中一半给客户端、一半给上游
- 所以每个 worker 约 512 个并发请求
- 四个 worker 合计约 2048 个并发请求

但这只是「连接数上限」，不是「能扛的 QPS」。QPS 取决于每个请求占用连接多久：

```text
QPS ≈ 并发数 ÷ 平均响应时间

2048 并发，平均 50ms  → 约 40,000 QPS（理论值）
2048 并发，平均 500ms → 约 4,000 QPS
```

所以「Nginx 能扛多少 QPS」这个问题没有意义，必须先说响应时间。

还要检查内核限制：

```bash
# 单个进程能打开的文件数
ulimit -n
# Nginx 的配置
grep worker_rlimit_nofile /etc/nginx/nginx.conf
# 系统级
cat /proc/sys/fs/file-max
```

`worker_rlimit_nofile` 建议设为 `worker_connections × 2`，并且不能超过 `ulimit -n`。

## 4.4 一个连接的生命周期

```text
客户端视角：
  TCP 三次握手
  → [TLS 握手]
  → 发请求
  → 收响应
  → 空闲（进 keepalive 计时）
  → 下一个请求（复用）
  → 空闲超时 / 达到 keepalive_requests / 对端关闭
```

Nginx 侧的连接状态机（`stub_status` 的三个数）：

| 状态 | 含义 | 正常值 |
|---|---|---|
| `Reading` | 正在读请求头 | 通常个位数 |
| `Writing` | 正在写响应 | 与 QPS 正相关 |
| `Waiting` | keepalive 空闲 | 可以很大，不代表有问题 |

`Active = Reading + Writing + Waiting`。

一个常见误判：看到 `Waiting: 5000` 就以为连接泄漏。其实 5000 个空闲 keepalive 连接是**好事**——它们省掉了 5000 次 TCP 握手。真正要看的是 `Reading` 是否异常高（慢速攻击、请求头过大）和 `Writing` 是否长期不降（慢客户端、上游响应慢）。

::: note keepalive_requests 为什么要设上限
一个长连接服务太多请求，会有两个问题：

1. **内存碎片**：每个请求分配的临时内存不完全释放，连接活得越久，这个 worker 的内存越高。
2. **负载不均**：如果一个连接服务了 10 万个请求，它就一直粘在一个 worker 上。

所以 `keepalive_requests` 设成 1000–10000 之间比较合理，让连接定期重建。默认 1000 对大多数场景够用。
:::

## 4.5 上游连接池的坑

`keepalive 32` 是**每个 worker** 的池子。4 个 worker 就是 4 × 32 = 128 条上游连接。

如果上游是 10 个实例，每个 worker 的 32 条连接会分给 10 个实例，平均每个实例 3.2 条。这时候如果某个实例响应特别慢，池子里的连接会被它占住，其他实例反而拿不到连接——**池子太小会导致负载不均**。

经验值：

```text
keepalive ≈ 每个 worker 的并发上游请求数 × 1.2
          ≈ (总并发 ÷ worker 数) × 1.2
```

2000 并发、4 个 worker → 每 worker 500 并发 → `keepalive 600` 左右。实际配置里常见的 32、64 是给中小流量的，大流量下要调大。

另一个坑：**上游主动关连接**。

如果上游的 `keepalive_timeout` 比 Nginx 的 `keepalive_timeout` 短，Nginx 会拿到一条已经被上游关闭的连接，发请求时收到 RST，返回 502：

```text
upstream prematurely closed connection while reading response header
```

解决办法是让 Nginx 的 `keepalive_timeout` **小于**上游的空闲超时（通常设为上游的 2/3）。比如上游是 60s，Nginx 设 40s。

::: tip 一个必看的日志字段
在 `log_format` 里加上：

```nginx
log_format upstream '$remote_addr "$request" $status '
                    'urt=$upstream_response_time '
                    'ua=$upstream_addr '
                    'cs=$upstream_cache_status';
```

`$upstream_addr` 会显示这次请求打到了哪个上游。如果一次请求出现多个地址（用 `,` 分隔），说明发生了重试——这时候 `$upstream_response_time` 也会是多个值，第一个就是失败的那次耗时。

这是排查「为什么 P99 突然变高」最快的入口：重试会凭空多出一次完整的上游往返。
:::

---

下一章是 location 匹配。它只有五条规则，但组合起来能产生十几种结果，而且**匹配错了不会报错**，只会静默地把请求送到错误的后端。
