<!-- part: 第三部分　TLS 与安全：加密、协议与边界 -->
# 第 13 章　限流：burst 与 nodelay 的三种行为

```nginx
limit_req_zone $binary_remote_addr zone=api:10m rate=10r/s;

location /api/ {
    limit_req zone=api burst=5 nodelay;
}
```

这段配置的意思是「每个 IP 每秒 10 个请求，允许突发 5 个」。

但 `nodelay` 加上之后，行为变了：突发的那 5 个不再排队，而是**立即处理**。很多人以为 `nodelay` 能提高吞吐，其实不能——它只是把「等待」换成了「更快地被拒绝」。

## 13.1 漏桶：rate 决定出水速度

`limit_req` 用的是漏桶算法：

```text
        请求进来
           │
           ▼
    ┌──────────────┐
    │   桶（burst）  │   ← 最多存 burst 个
    └──────┬───────┘
           │  每秒漏出 rate 个
           ▼
        放行
```

- `rate=10r/s`：桶底每秒漏 10 个，即每 100ms 一个。
- `burst=5`：桶能存 5 个。存满后再来就溢出（拒绝）。

关键理解：**`rate` 是长期平均速率，`burst` 是瞬时容忍量。**

## 13.2 三种模式的时间线

假设 `rate=10r/s`、`burst=5`，某一瞬间来了 20 个请求。

**模式一：不带 nodelay（默认，排队）**

```text
请求 1   → 立即放行
请求 2-6 → 进入桶，分别延迟 100/200/300/400/500ms 后放行
请求 7-20 → 桶满，返回 503

结果：接受 6 个（1 个立即 + 5 个延迟），拒绝 14 个
用户感受：慢，但请求成功了
```

**模式二：带 nodelay（立即处理）**

```text
请求 1-6 → 立即全部放行（桶被瞬间填满并"透支"）
请求 7-20 → 返回 503

结果：接受 6 个（全部立即），拒绝 14 个
用户感受：快，但超过额度的直接被拒
```

**模式三：`delay=N`（1.15.7+，混合）**

```nginx
limit_req zone=api burst=10 delay=6;
```

```text
请求 1-6  → 立即放行（delay 额度）
请求 7-10 → 延迟放行（进入桶排队）
请求 11+  → 拒绝

结果：接受 10 个（6 个立即 + 4 个延迟），拒绝 10 个
```

`nodelay` 等价于 `delay=burst`。`delay=0` 等价于不带 nodelay。

::: warn 三种模式的接受数量是一样的
20 个请求、rate=10、burst=5，三种模式都只接受 6 个。

`nodelay` 不会让更多请求通过，它只是让通过的那 6 个更快返回。如果你想要「更多请求通过」，要调的是 `burst` 或 `rate`，不是 `nodelay`。

反过来，如果你的目标是「保护上游」，不带 nodelay 更好——因为它把突发摊平了，上游看到的是匀速的 10r/s；带 nodelay 则会让上游瞬间收到 6 个请求。
:::

## 13.3 zone 大小与共享内存

```nginx
limit_req_zone $binary_remote_addr zone=api:10m rate=10r/s;
```

`zone=api:10m` 是 10MB 共享内存，存每个 key 的状态（上一次请求时间 + 当前 excess 值）。

官方给的估算：**1MB 约存 16,000 个状态（32 位系统）或 8,000 个（64 位）**。

10MB 在 64 位系统上约 8 万个 IP。超过之后，Nginx 会按 LRU 淘汰旧状态——表现是「限流偶尔失效」，因为被淘汰的 IP 重新计数了。

用 `$binary_remote_addr` 而不是 `$remote_addr`：前者是 4 字节的二进制，后者是 7–15 字节的字符串。同样的内存，`$binary_remote_addr` 能存 2–3 倍的 key。

## 13.4 返回码：默认 503，应该改 429

```nginx
limit_req_status 429;
limit_conn_status 429;
```

默认返回 503（Service Unavailable），这个码会让客户端和监控误以为「服务器挂了」。

429（Too Many Requests）语义正确，而且很多客户端库会对 429 做退避重试，对 503 则直接报错。

## 13.5 限连：limit_conn

```nginx
limit_conn_zone $binary_remote_addr zone=addr:10m;

location /download/ {
    limit_conn addr 2;          # 每个 IP 最多 2 个并发连接
}
```

它限制的是**同时打开的连接数**，不是请求速率。

典型用途：

- 防止单个 IP 开几百个连接下载大文件。
- 防止爬虫并发抓取。
- 保护上游的连接池。

`limit_conn` 和 `limit_req` 经常一起用：`limit_req` 控速率，`limit_conn` 控并发。

## 13.6 限速：limit_rate

```nginx
location /download/ {
    limit_rate 1m;              # 每个连接限速 1MB/s
    limit_rate_after 10m;       # 前 10MB 不限速
}
```

注意 `limit_rate` 是**按连接**算的，不是按 IP。一个 IP 开 10 个连接，总带宽就是 10MB/s。

要按 IP 限总带宽，得配合 `limit_conn`：

```nginx
limit_conn addr 2;
limit_rate 1m;
# 效果：每 IP 最多 2 个连接 × 1MB/s = 2MB/s
```

::: note limit_rate 的实现代价
限速是靠「延迟发送」实现的：Nginx 算好这块数据应该在什么时候发完，然后注册一个定时器，到点再写。

这意味着每个被限速的连接都占着一个定时器和一个缓冲区。1000 个限速连接 = 1000 个定时器，CPU 会有明显开销。

大文件分发不要用 Nginx 限速，用 CDN 或者对象存储的带宽控制。
:::

## 13.7 一个完整的限流配置

```nginx
http {
    # 按 IP 限请求速率
    limit_req_zone $binary_remote_addr zone=perip:20m rate=20r/s;
    # 按 IP 限并发连接
    limit_conn_zone $binary_remote_addr zone=conn:10m;
    # 按 Host 限（防止某个域名被打爆影响其他）
    limit_req_zone $host zone=perhost:10m rate=200r/s;

    limit_req_status 429;
    limit_conn_status 429;

    server {
        location /api/ {
            limit_req zone=perip burst=40 nodelay;
            limit_req zone=perhost burst=200;
            limit_conn conn 50;
            proxy_pass http://backend;
        }
    }
}
```

多个 `limit_req` 可以叠加，任意一个超限就拒绝。

注意第二个 `limit_req` 没写 `nodelay`——它用的是排队模式，作为兜底（单 IP 限流已经拦掉了大部分突发，Host 级只需要防总量）。

## 13.8 限流的三个误区

**误区一：以为限流能防 DDoS。**

`limit_req` 的状态存在共享内存里，每个请求都要读写这块内存，还要加锁。10 万 QPS 的攻击流量会让 Nginx 自己成为瓶颈。

真正的 DDoS 要在上游（CDN、清洗中心、运营商）解决。Nginx 限流防的是「业务层的滥用」，比如单个用户刷接口。

**误区二：用 `$remote_addr` 但没配 realip。**

如果 Nginx 前面有 SLB/CDN 而没配 `set_real_ip_from`，`$remote_addr` 全是 SLB 的 IP——所有用户共享一个桶，正常用户会被一起限掉。

**误区三：rate 设得太低，burst 设得太小。**

`rate=1r/s burst=1` 意味着「每秒 1 个请求，多一点就拒」。一个页面加载 20 个资源，会有一半被拒。

合理值应该基于真实流量：看 access.log 里单个 IP 的 P99 请求速率，乘以 2–3 倍作为 `rate`，`burst` 设为 `rate × 2` 左右。

---

下一章讲访问控制与鉴权。`allow/deny` 的顺序、`auth_request` 的子请求、`satisfy` 的组合逻辑，这三样配错了会直接导致「鉴权失效」。
