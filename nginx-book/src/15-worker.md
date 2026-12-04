<!-- part: 第四部分　性能：把资源花在刀刃上 -->
# 第 15 章　worker 与连接数：三个数字必须对齐

Nginx 的性能配置里，有三个数字经常互相打架：

```nginx
worker_processes      4;        # 几个进程
worker_connections    1024;     # 每个进程多少连接
worker_rlimit_nofile  2048;     # 每个进程能开多少文件
```

它们的关系是：

```text
worker_rlimit_nofile ≥ worker_connections × 2
系统 ulimit -n ≥ worker_rlimit_nofile
总连接数 = worker_processes × worker_connections
```

任何一个没对齐，高峰期就会报 `worker_connections are not enough` 或者 `Too many open files`。

## 15.1 worker_processes：等于核数，不多不少

```nginx
worker_processes auto;
```

`auto` 取 CPU 核数。这是绝大多数场景的最优解。

为什么不多开？因为一个 worker 是单线程的，同一时刻只能用一个核。开 8 个 worker 跑在 4 核上：

- 多出 4 个进程抢 CPU，上下文切换变多
- 多出 4 份连接状态的内存
- 每个 worker 的连接数上限没变，但实际能服务的并发没变

为什么不少开？因为一个 worker 只能用一个核。开 2 个跑在 8 核上，另外 6 个核闲着。

**例外**：如果 worker 会阻塞（同步读磁盘、调用会阻塞的第三方模块、Lua 里做了阻塞 IO），可以开到核数的 1.5–2 倍，用「多出来的进程」掩盖阻塞时间。但这只是缓解，不是解决。

## 15.2 worker_connections：一个请求占两个

```nginx
events {
    worker_connections 10240;
}
```

这个数字是**每个 worker 能同时打开的最大连接数**，包括：

- 与客户端的连接
- 与上游的连接（`proxy_pass`、`fastcgi_pass`）
- 监听套接字（每个 listen 占一个）

所以纯反向代理场景，实际能服务的客户端并发约是 `worker_connections ÷ 2`。

计算示例：

```text
目标：支撑 5000 并发请求（每个请求都要转发到上游）
worker_processes = 4
每个 worker 需要：5000 ÷ 4 × 2 = 2500 个连接
worker_connections = 4096（留余量）
worker_rlimit_nofile = 8192
```

## 15.3 worker_rlimit_nofile：内核的限制

```nginx
worker_rlimit_nofile 65535;
```

它等价于对 worker 进程执行 `ulimit -n 65535`。不设的话，worker 继承 master 的限制，通常是 1024——那么 `worker_connections 10240` 根本达不到。

三层限制都要检查：

```bash
# ① 系统级
cat /proc/sys/fs/file-max
cat /proc/sys/fs/nr_open

# ② 用户级（systemd 服务）
systemctl show nginx -p LimitNOFILE
# 或 /etc/systemd/system/nginx.service.d/limits.conf
#   [Service]
#   LimitNOFILE=65535

# ③ Nginx 级
grep worker_rlimit_nofile /etc/nginx/nginx.conf
```

常见坑：改了 `/etc/security/limits.conf` 但对 systemd 服务无效——systemd 不读这个文件，要改 unit 的 `LimitNOFILE`。

::: warn 文件描述符不是越多越好
`ulimit -n 1000000` 之后，每个 fd 都要占内核内存（`struct file` 约 200 字节）。100 万个 fd 就是 200MB 内核内存，而且 select/poll 的扫描成本会上升（epoll 不受影响，但内核的其他数据结构会）。

按需设置：`worker_connections × 2 + 余量`。几万就够了。
:::

## 15.4 accept_mutex 与 reuseport

多个 worker 同时监听同一个端口，新连接来了归谁？

**默认（1.11.3+）：不用 accept_mutex，靠内核的惊群处理。**

早期版本用 `accept_mutex on`，让 worker 轮流 accept，避免「惊群」（所有 worker 同时被唤醒，只有一个抢到，其他白跑）。

1.11.3 之后默认 `accept_mutex off`，因为 Linux 内核的 `EPOLLEXCLUSIVE` 已经解决了惊群问题。

**更好的方案：`reuseport`。**

```nginx
listen 80 reuseport;
```

它让每个 worker 有**独立的监听队列**，内核按哈希把连接分给某个 worker，完全不竞争。

```text
不用 reuseport：
  一个监听队列 → 4 个 worker 抢 → 有锁竞争

用 reuseport：
  4 个独立队列 → 内核直接分 → 无竞争
```

代价：连接分布可能不均（内核哈希的结果）。如果某些连接特别重，会集中在少数 worker 上。

`reuseport` 在 1.9.1+ 可用，Linux 3.9+ 支持。

## 15.5 multi_accept

```nginx
events {
    multi_accept on;
}
```

默认 off：一次 `epoll_wait` 只 accept 一个连接。
开启后：一次 accept 尽可能多的连接。

高并发短连接场景（比如压测、秒杀）开启能提升吞吐；长连接场景无所谓。

## 15.6 CPU 亲和性

```nginx
worker_cpu_affinity 0001 0010 0100 1000;    # 4 核，每个 worker 绑一个核
# 或
worker_cpu_affinity auto;
```

绑定之后，worker 不会被调度到别的核，缓存命中率更高。

但要注意：**在容器里不要用**。容器的 CPU 配额是 cgroup 限制的，`worker_cpu_affinity` 看到的是宿主机的核数，绑定可能绑到被限流的核上，反而更慢。

## 15.7 监听队列 backlog

```nginx
listen 80 backlog=4096;
```

backlog 是「已完成三次握手、等待 accept 的连接队列」长度。

如果这个队列满了，内核会：
- 丢弃 SYN（客户端重试，表现为连接慢）
- 或者发 RST（客户端看到 connection reset）

高并发下 `backlog` 默认的 511 可能不够。观察方法：

```bash
ss -lnt | grep :80
# Recv-Q 列就是当前排队的连接数
# Send-Q 列是 backlog 上限
```

如果 `Recv-Q` 经常接近 `Send-Q`，就该调大 backlog（同时要调 `/proc/sys/net/core/somaxconn`）。

## 15.8 一份对齐过的配置

```nginx
# /etc/nginx/nginx.conf
user  nginx;
worker_processes  auto;
worker_rlimit_nofile 65535;

events {
    worker_connections  16384;
    multi_accept        on;
    use                 epoll;
}

http {
    sendfile            on;
    tcp_nopush          on;
    tcp_nodelay         on;
    keepalive_timeout   65;
    keepalive_requests  1000;

    server {
        listen 80 backlog=4096 reuseport;
        ...
    }
}
```

对应的系统配置：

```ini
# /etc/systemd/system/nginx.service.d/limits.conf
[Service]
LimitNOFILE=65535
```

::: tip 压测前先确认这三件事
1. `ulimit -n` 在 worker 进程里是多少：`cat /proc/$(pgrep -f 'nginx: worker' | head -1)/limits | grep files`
2. `worker_connections` 是否 ≥ 目标并发 × 2 ÷ worker 数
3. 压测机自己的 `ulimit -n` 和端口范围（`net.ipv4.ip_local_port_range`）够不够

第 3 点最容易被忽略：压测机开不出足够的源端口，测出来的 QPS 是压测机的上限，不是 Nginx 的。
:::

---

下一章讲缓冲区与零拷贝。`proxy_buffering` 的默认值是 `on`，关掉它不会让响应更快，只会让慢客户端拖住 worker。
