<!-- part: 三、边界与流量 -->
# 第 6 章　负载均衡：健康检查把好机器摘了

负载均衡器看起来是最简单的一类设备：把请求分给后端，谁挂了就踢掉。但它在生产事故里出现的频率高得离谱，而且模式高度集中——**健康检查误判**、**会话保持导致倾斜**、**后端拿不到真实 IP**。

这一章把这三件事讲透，顺便说清四层和七层的本质区别。

## 6.1 四层与七层：区别不在"层"，在"看不看得懂"

| | 四层（L4） | 七层（L7） |
|---|---|---|
| 工作对象 | TCP/UDP 连接 | HTTP 请求 |
| 看得到什么 | 源IP、目的IP、端口 | URL、Header、Cookie、Body |
| 转发单位 | 连接 | 请求 |
| 会话复用 | 一条连接绑一个后端 | 一个后端连接可承载多个客户端请求 |
| 性能 | 极高（几百万并发） | 低一个数量级 |
| 典型产品 | LVS、F5、HAProxy(TCP)、云 SLB | Nginx、HAProxy(HTTP)、Envoy、云 ALB |

关键差异是**粒度**：

```text
四层：客户端建立一条 TCP 连接 → 整条连接都发给后端 A
     即使这条连接上跑了 100 个请求，也全是 A

七层：客户端建立一条 TCP 连接 → 3 个请求发 A，3 个发 B，4 个发 C
     因为 LB 终结了 TCP，重新向后端建连
```

这个差异带来一连串后果：

**后果一：四层的后端连接数 = 客户端连接数。** 长连接场景下（WebSocket、数据库），后端连接数会非常多。

**后果二：七层的 LB 是"中间人"。** 它需要解密 TLS（如果做 HTTPS 卸载），需要解析 HTTP，需要维护两段独立的连接。这也是为什么后端拿不到真实 IP。

**后果三：七层可以做内容路由。** `/api/*` 去一组后端，`/static/*` 去另一组，按 Header 灰度，按 Cookie 粘性——这些都是四层做不到的。

::: tip 一句话记住
**四层转发"连接"，七层转发"请求"。** 想清楚这一点，就能回答"为什么我的长连接只压在一台后端上"——因为四层把整条连接绑死了。
:::

## 6.2 负载均衡算法

| 算法 | 原理 | 适用 |
|---|---|---|
| 轮询（RR） | 依次分配 | 后端同构、请求耗时均匀 |
| 加权轮询（WRR） | 按权重分配 | 后端配置不同 |
| 最少连接（LC） | 给当前连接最少的 | 请求耗时不均 |
| 加权最少连接（WLC） | LC + 权重 | 最常用 |
| 源 IP 哈希 | 同源 IP 固定后端 | 需要会话保持但无 Cookie |
| 一致性哈希 | 同 key 固定后端 | 缓存类服务 |

**最少连接通常是最好的默认值**，因为它自动适应了"某些请求慢"的情况。轮询在请求耗时差异大时会严重倾斜。

### 倾斜：轮询的必然结果

```text
4 台后端，轮询，每个请求耗时不同（1 台慢 10 倍）
请求 1 → A (10ms)
请求 2 → B (10ms)
请求 3 → C (100ms)    ← 慢请求
请求 4 → D (10ms)
请求 5 → A
...

结果：C 的队列越积越长，因为轮询不管它忙不忙
```

这就是为什么高并发下轮询会失效。**最少连接**能自适应，但它在连接建立时做决策，对于短连接（HTTP/1.0）依然不准——因为连接建立时谁都不忙。

更准确的做法是**"最少连接 + 排队时间"**（Nginx 的 `least_conn` 加上 `queue` 时间），或者用七层的"响应时间加权"。

```nginx
upstream backend {
    least_conn;
    server 10.1.0.11:8080 max_fails=3 fail_timeout=10s;
    server 10.1.0.12:8080 max_fails=3 fail_timeout=10s;
    keepalive 32;
}
```

## 6.3 健康检查：事故第一大来源

为什么健康检查会误判？因为它检查的东西和真实业务需求不总是一致。

### 三层检查的差别

| 类型 | 检查什么 | 误判风险 |
|---|---|---|
| **ICMP ping** | 主机活着 | 极高——主机活着但服务挂了照样"健康" |
| **TCP 端口** | 端口能连 | 高——端口 open 但应用在返回 500 |
| **HTTP 状态码** | `/health` 返回 200 | 中——取决于这个接口的实现质量 |
| **HTTP 业务检查** | 检查依赖（DB、Redis、下游） | 低，但可能诱发级联故障 |

### 五种典型误判

**误判一：健康检查太频繁，把服务器压垮。**

```text
1000 台后端，每 2 秒一次检查 = 500 QPS
如果健康检查要查数据库，这 500 QPS 就是 500 次 SQL
```

表现：后端 CPU 偏高、DB 连接数多，但业务量不大。

**误判二：健康检查太宽松，挂了也不摘。**

```text
timeout 5s，retries 3，interval 10s
→ 最坏情况 30 秒才发现后端挂了
→ 这 30 秒内 1/4 的请求失败
```

**误判三：健康检查依赖下游，导致级联摘除。**

```text
/health 检查 DB 连通性
DB 稍微抖动 2 秒
→ 所有后端的 /health 都失败
→ LB 把全部后端摘掉
→ 100% 失败
```

这是**最危险的一种**：健康检查本应只反映"我自己能不能干活"，但如果它包含了共享依赖，一个抖动就会触发全量摘除。

::: warn 小心踩坑
**健康检查接口绝对不要检查共享依赖。** 这是无数起"数据库抖一下，整个集群全挂"事故的直接原因。

正确的分层：
- `/health/live`（存活）：只返回 200，不检查任何东西。用于 K8s 的 livenessProbe。
- `/health/ready`（就绪）：检查本机能处理的必要条件（比如端口、本地缓存已加载）。用于 readinessProbe 和 LB 健康检查。
- `/health/deep`（深度）：检查所有依赖。**只给人工排查用，绝不接到 LB 上。**

K8s 的三个探针（liveness / readiness / startup）就是这套分层思想的产物。
:::

**误判四：慢请求被当成故障。**

```text
健康检查 timeout 1s，但业务高峰期 DB 慢查询导致 /health 也要 1.5s
→ 健康检查超时
→ 后端被摘
→ 剩余后端压力更大，更慢
→ 全部被摘
```

**雪崩的经典路径。** 解法是把健康检查做成"不查依赖的快速路径"，同时给 timeout 留足余量。

**误判五：摘除后恢复太慢。**

```text
fail_timeout=30s，意味着摘除后 30 秒才重新探测
如果一次抖动导致全量摘除，恢复需要 30 秒
```

## 6.4 会话保持：容量倾斜的根源

"会话保持"（session persistence / sticky session）的意思是：同一个用户的请求，固定发给同一台后端。

### 四种实现

| 方式 | 原理 | 问题 |
|---|---|---|
| **源 IP 哈希** | 按客户端 IP 哈希 | NAT 后的用户共享一个 IP，全压一台 |
| **Cookie 插入** | LB 在响应里插 Cookie | 需要七层 |
| **Cookie 重写** | 改应用自己的 Cookie | 需要理解应用 |
| **URL 参数** | 从 URL 里取 | 不通用 |

### 倾斜的数学

假设 1000 个客户端，通过一个 NAT 出口访问，后端 4 台。

```text
源 IP 哈希：所有客户端源 IP 都是 NAT 的地址 → 哈希到同一台
结果：1 台承受 100% 流量，3 台空闲
```

这是"内网用户访问不了"或者"某个地区用户特别慢"的常见原因——**因为那个地区的出口 IP 只有一个。**

::: warn 小心踩坑
**源 IP 哈希 + NAT = 灾难。** 移动网络（运营商大 NAT）、企业出口（一个公网 IP）、云上的 NAT 网关，都会导致大量用户共享一个源 IP。

**只要用了源 IP 哈希，就必须验证 NAT 场景下的分布。** 验证方法：在生产 LB 上看每个后端的连接数/请求数，如果严重不均（比如 90%/5%/3%/2%），就是这个原因。

如果必须保持会话，用 Cookie 而不是源 IP。
:::

### 会话保持的替代方案

根本上，**最好的方案是不需要会话保持**：

- 会话数据放 Redis（所有后端共享）
- JWT / Token 无状态认证
- 数据库存会话（性能差，但简单）

这样后端可以随意扩缩容，任何一个处理任何请求。**这是云原生应用的基本要求。**

## 6.5 真实 IP：五种解法

七层 LB 终结了 TCP，后端看到的源 IP 是 LB 的地址。这会影响访问控制、日志审计、风控。

五种解法，按推荐度排序：

### 解法一：`X-Forwarded-For`（HTTP 专用，最简单）

```nginx
# LB 上
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Real-IP $remote_addr;
```

```java
// 应用侧要解析，且要防伪造：只信任来自 LB 的 XFF
String xff = request.getHeader("X-Forwarded-For");
// XFF 可能是 "客户端IP, 代理1IP, 代理2IP"，第一个是最初的客户端
```

```nginx
# Nginx 侧也可以用 realip 模块自动替换
set_real_ip_from 10.1.0.0/24;      # 信任哪些代理
real_ip_header X-Forwarded-For;
real_ip_recursive on;
```

**安全要点**：XFF 可以被客户端伪造。所以要么信任链上每一跳都追加，要么只取"最后一个可信代理之前"的那个 IP。**绝不能直接用第一个值**——那是客户端自己填的。

### 解法二：PROXY Protocol（四层专用）

四层 LB 无法改 HTTP 头，所以用 PROXY protocol：在 TCP 连接建立后、真实数据之前，先发一行文本，说明真实的源/目的地址。

```text
PROXY TCP4 203.0.113.5 10.1.0.11 51234 8080\r\n
```

```nginx
# 后端 Nginx 开启
server {
    listen 8080 proxy_protocol;
    set_real_ip_from 10.1.0.0/24;
    real_ip_header proxy_protocol;
}
```

```haproxy
# HAProxy 侧
server app1 10.1.0.11:8080 send-proxy-v2
```

**注意：开启后，所有连接都必须带 PROXY 头**，否则 Nginx 会拒绝。这意味着健康检查也要配（或者单独开一个不带 proxy_protocol 的端口给健康检查）。

### 解法三：TOA 模块（内核层）

在 TCP 选项里携带真实地址，需要内核模块 + 应用改造（`getsockopt` 读 TOA 选项）。用于 LVS 的 FULLNAT 模式。

### 解法四：透明代理 / DSR（直接回包）

LB 只转发请求，后端直接把响应发给客户端（源 IP 是 VIP，需要后端配 VIP 在 loopback 上）。这样后端看到的源 IP 就是真实的。

这是 LVS 的 DR 模式，性能最好，但要求后端和 LB 在同一二层。

### 解法五：不打隧道，直接路由

用 BGP 把 VIP 宣告到多台服务器上（ECMP + anycast），每台服务器直接用 VIP 收包。这是现代方案（比如 MetalLB、Cilium）。

## 6.6 Nginx 作为负载均衡器的实用配置

```nginx
upstream app_backend {
    least_conn;
    server 10.1.0.11:8080 weight=1 max_fails=3 fail_timeout=10s;
    server 10.1.0.12:8080 weight=1 max_fails=3 fail_timeout=10s;

    keepalive 64;              # 到后端的连接复用
    keepalive_timeout 60s;
    keepalive_requests 1000;
}

server {
    listen 443 ssl http2;
    server_name app.example.com;

    ssl_certificate     /etc/nginx/certs/app.crt;
    ssl_certificate_key /etc/nginx/certs/app.key;

    location / {
        proxy_pass http://app_backend;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_connect_timeout 3s;
        proxy_send_timeout    30s;
        proxy_read_timeout    30s;

        proxy_next_upstream error timeout http_502 http_503 http_504;
        proxy_next_upstream_tries 2;
    }

    # 健康检查（开源版只能被动检查）
    location /nginx_status {
        stub_status;
        allow 10.0.0.0/8;
        deny all;
    }
}
```

三个容易漏的点：

**漏点一：`proxy_set_header Connection ""`。** HTTP/1.1 默认 `Connection: keep-alive`，但 Nginx 转发时不带这个头，需要显式清空，否则上游也会长连接但 Nginx 不认。

**漏点二：`proxy_next_upstream` 的默认值不含 502。** 默认只重试 `error` 和 `timeout`。后端返回 502 时不重试，直接给客户端。

**漏点三：`keepalive` 必须配合 `proxy_http_version 1.1`**，否则不生效。

## 6.7 排障：为什么流量不均衡

```bash
# Nginx 侧：看每个后端的请求数（需要 upstream 的 status 模块或者日志）
# 最直接：统计 access log 里的 upstream_addr
awk '{print $NF}' /var/log/nginx/access.log | sort | uniq -c | sort -rn

# HAProxy 侧
echo "show stat" | socat stdio /var/run/haproxy.sock | cut -d, -f1,2,5,18
# 输出每个 backend 的当前会话数

# 四层 LB（LVS）
ipvsadm -Ln --stats
# 看每台的 Conns / InPkts / OutPkts
```

三种不均衡的原因：

| 现象 | 原因 |
|---|---|
| 一台几乎为 0，其他均匀 | 这台被健康检查摘了，或者权重为 0 |
| 一台 90%，其他分剩下的 | 源 IP 哈希 + NAT，或者长连接粘住了 |
| 全部压一台，且连接数很高 | 只配了一台后端，或者会话保持错配 |

## 6.8 一个真实的"全量摘除"

```text
时间：周四 14:20
现象：整个集群 100% 5xx，持续 90 秒后自愈。

14:25 看 LB 日志：健康检查全部失败，后端全部被摘
14:28 看后端日志：那 90 秒内 /health 返回 503
14:30 /health 的实现是：
      @GetMapping("/health")
      public String health() {
          jdbcTemplate.queryForObject("SELECT 1", Integer.class);  // 查 DB
          redisTemplate.opsForValue().get("ping");                 // 查 Redis
          return "ok";
      }

根因：14:20 时 Redis 主从切换，有 90 秒不可用。
      → 所有后端的 /health 都失败（因为都查同一个 Redis）
      → LB 摘掉全部后端
      → 100% 失败

正确做法：
  /health/live  → 只返回 200
  /health/ready → 只检查"本进程能否处理请求"（比如连接池是否初始化完成）
  深度检查 → 只给监控用，不接 LB
```

这个案例的教训是：**健康检查的语义是"我这个实例能不能干活"，不是"整个系统是否健康"。** 把系统健康的判断塞进实例检查，等于把单点依赖变成了全量故障的触发器。

## 6.9 本章小结

三句话：

**第一句：四层转发连接，七层转发请求。** 长连接在四层上必然绑死一台后端，这是原理，不是配置问题。

**第二句：健康检查不能查共享依赖。** 一查，依赖抖动就会变成全量摘除。这是"数据库抖一下整站挂掉"的最常见技术原因。

**第三句：源 IP 哈希遇到 NAT 等于单点。** 用 Cookie 做会话保持，或者干脆做成无状态。

下一章讲名字怎么变成地址：**DNS 与 CDN**。TTL 到底缓存多久、递归和权威的区别、为什么改了记录不生效、CDN 回源为什么不走公网、以及 DNS 劫持的三种形态。
