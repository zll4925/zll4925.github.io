<!-- part: 三、边界与流量 -->
# 第 7 章　DNS 与 CDN：改了记录为什么不生效

DNS 是唯一一个"全世界的运维都在同一个系统上犯错"的地方。它不是协议复杂，而是**它的缓存分布在你看不见的地方**——操作系统、浏览器、本地递归服务器、运营商的 DNS、还有各种中间设备。

这一章讲：一次解析到底经过多少层、TTL 的真实含义、为什么"我改了记录但还有人在访问旧 IP"、以及 CDN 为什么能加速而不仅是"缓存"。

## 7.1 一次解析的完整链路

```text
浏览器请求 www.example.com
  │
  ├─[1] 浏览器缓存         （Chrome: chrome://net-internals/#dns）
  ├─[2] 操作系统缓存        （/etc/hosts → nscd → systemd-resolved）
  ├─[3] 本地递归服务器      （/etc/resolv.conf 里配的，通常是 114.114.114.114 或内网 DNS）
  │      │
  │      ├─ 缓存命中？→ 直接返回
  │      └─ 未命中，开始递归查询：
  │           → 根服务器（.）         "com 去哪问？"
  │           → com 顶级域服务器       "example.com 去哪问？"
  │           → example.com 权威服务器 "www.example.com 的 A 记录是？"
  │           ← 得到答案，缓存，返回
  │
  └─[4] 拿到 IP，发起 TCP 连接
```

**关键认知：你改的是第 3 步里权威服务器上的记录，但用户可能命中第 1、2、3 步中任何一层的缓存。**

### 分层缓存的 TTL 衰减

假设权威记录的 TTL 是 3600 秒：

```text
10:00:00  你修改了 A 记录（从 1.1.1.1 改成 2.2.2.2）
10:00:01  本地递归服务器缓存里还是 1.1.1.1，剩余 1800 秒
10:15:00  另一个用户的请求命中这个递归服务器，拿到 1.1.1.1
11:00:00  TTL 到期，递归服务器重新查询，拿到 2.2.2.2

但：
- 某个运营商的递归服务器 TTL 设了上限（比如最大缓存 1 小时），可能更久
- 某个用户的系统缓存没刷新，可能持续到重启
- 某个中间设备（透明代理）可能不尊重 TTL
```

**所以"改了不生效"是常态，不是异常。**

::: tip 一句话记住
**DNS 变更的生效时间 = min(你设的 TTL, 各层实际的缓存上限)。** 而你只能控制第一条。

业界的经验值：TTL 300 秒（5 分钟）被认为是"可接受的切换速度"，但实际全网生效通常要 10-30 分钟。要"秒级切换"，只能靠 DNS 之外的手段（VIP 漂移、GSLB 的主动探测）。
:::

## 7.2 记录类型速查

| 类型 | 含义 | 常见用途 |
|---|---|---|
| **A** | 域名 → IPv4 | 最常用 |
| **AAAA** | 域名 → IPv6 | IPv6 环境 |
| **CNAME** | 域名 → 另一个域名 | 别名，CDN 接入 |
| **MX** | 邮件服务器 | 邮件路由，带优先级 |
| **TXT** | 任意文本 | SPF、DKIM、域名验证 |
| **NS** | 该域的权威服务器 | 委派 |
| **SOA** | 该区的管理信息 | 序列号、主从、TTL 默认值 |
| **SRV** | 服务 + 端口 + 优先级 | 服务发现（K8s、SIP） |
| **PTR** | IP → 域名 | 反向解析，邮件反垃圾 |

### CNAME 的三条限制

1. **CNAME 不能和 A 记录共存于同一个名字。** 因为 CNAME 是"这个名字的所有记录都指向别处"，冲突。
2. **根域（example.com）通常不能设 CNAME。** 因为根域必须有 SOA 和 NS 记录，而 CNAME 不允许与任何其他记录共存。所以 `example.com` 想做 CDN，必须用 A 记录（这就是"根域 CNAME 化"技术或者 ANAME/ALIAS 存在的原因）。
3. **CNAME 会增加一次查询。** 虽然说"多一次"，实际上递归服务器会帮你查完，对最终用户体验影响很小。

```bash
# 查询各种记录
dig example.com A
dig example.com MX
dig example.com TXT
dig example.com NS
dig -x 8.8.8.8              # 反向查询

# 只看结果，不要详细信息
dig +short example.com

# 从指定服务器查（绕过本地缓存）
dig @8.8.8.8 example.com

# 追踪完整解析链路
dig +trace example.com
```

**`dig +trace` 是排障神器。** 它会从根服务器开始，一步步显示每一级返回了什么。如果某一步没有返回，就能立刻定位是哪一级的委派有问题。

## 7.3 一个 DNS 故障的完整排查

```bash
# 第 1 步：NSS 层（/etc/nsswitch.conf 决定查哪些源）
cat /etc/nsswitch.conf | grep hosts
# hosts: files dns     ← 先查 /etc/hosts，再查 DNS

# 第 2 步：/etc/hosts
grep example.com /etc/hosts

# 第 3 步：解析器配置
cat /etc/resolv.conf
# nameserver 10.0.0.2
# search example.internal
# options timeout:2 attempts:3

# 第 4 步：实际解析结果
getent hosts example.com        ← 走完整 NSS 流程（推荐）
# 对比：
host example.com                ← 直接用 DNS
nslookup example.com
dig example.com

# 第 5 步：如果 getent 和 dig 结果不同 → /etc/hosts 或 nsswitch 有问题

# 第 6 步：看用的是哪个 DNS 服务器
dig example.com | grep SERVER
```

::: warn 小心踩坑
**`getent hosts` 和 `dig` 的结果可能不一样，而且 `ping` 用的是 `getent` 那条路径。**

这是最经典的"诡异"问题：`dig` 显示解析到新 IP，`ping` 却还是旧 IP。因为：

- `dig` 直接查 DNS
- `ping` 走 glibc 的 `getaddrinfo()`，会先查 `/etc/hosts`，还有 nscd / systemd-resolved 的缓存

**排查时永远先用 `getent hosts`，它和应用程序看到的结果一致。**
:::

### systemd-resolved 的特殊行为

现代发行版（Ubuntu 18.04+、CentOS 8+）用 `systemd-resolved`，`/etc/resolv.conf` 是个软链接：

```bash
ls -l /etc/resolv.conf
# /etc/resolv.conf -> ../run/systemd/resolve/stub-resolv.conf
# nameserver 127.0.0.53    ← 本地 stub
```

真正配置在：

```bash
resolvectl status
# Global
#        DNS Servers: 10.0.0.2
#         DNS Domain: example.internal

# 清缓存
resolvectl flush-caches
```

**这让 `dig` 看到的和系统看到的不一样**——`dig` 会直接查 `127.0.0.53`（stub）或者你指定的服务器，而系统走的是完整流程。

## 7.4 主从与区域传输

权威 DNS 通常部署成主从（Master-Slave），通过 **AXFR/IXFR** 同步区域数据。

```bash
# 手动触发区域传输（验证从服务器能否同步）
dig @master example.com AXFR

# 对比主从的序列号（SOA 里的 serial）
dig @master example.com SOA +short
dig @slave  example.com SOA +short
# 序列号不一致 → 从服务器没同步
```

常见故障：

| 现象 | 原因 |
|---|---|
| 从服务器查不到新记录 | 序列号没加（master 改了记录但没改 SOA serial） |
| AXFR 被拒 | `allow-transfer` 没配对的 IP |
| 同步慢 | `refresh` 间隔太长（默认 3600s） |
| 主从数据不一致 | 主服务器上次更新时从服务器不在线，且 `expire` 已过 |

::: warn 小心踩坑
**改记录忘了加 SOA serial，是从服务器不同步的头号原因。** 很多 BIND 配置依赖手工维护 serial（通常是 `YYYYMMDDNN` 格式），忘记加就永远不触发传输。

现代做法是用 `nsupdate` 动态更新，或者用 PowerDNS / CoreDNS 这类带 API 的，避免手工维护 serial。
:::

## 7.5 DNS 的三种攻击与防御

**攻击一：DNS 劫持（缓存投毒）。**

攻击者向递归服务器发送伪造的应答，抢先于真实应答到达（Kaminsky 攻击）。防御：源端口随机化、DNSSEC。

**攻击二：DNS 放大攻击（DDoS）。**

攻击者伪造源 IP（受害者的 IP），向大量开放递归服务器发起 `ANY` 查询。每个小请求换来一个大响应（放大 50-100 倍）。

```bash
# 检查你的 DNS 服务器是不是开放递归（会被利用）
dig @your.dns.server example.com
# 如果外部 IP 能查 → 开放递归，必须限制
```

防御：

```nginx
# BIND
allow-query { internal; };
allow-recursion { internal; };
```

**攻击三：DNS 隧道。**

攻击者把数据编码进 DNS 查询（子域名），通过 DNS 通道外传数据。特征：大量超长随机子域名的查询。

防御：监控异常查询模式、限制单域名查询速率、用 DNS 防火墙。

## 7.6 CDN：不只是缓存

CDN 的常见误解是"它就是一堆缓存服务器"。实际上它的价值在三件事：

**第一，就近接入。** 用户的请求到最近的边缘节点，而不是跨越半个中国到源站。这减少的是**网络往返延迟（RTT）**，而不是服务器处理时间。

```text
北京用户 → 源站在深圳：RTT 约 35ms
北京用户 → CDN 北京节点：RTT 约 5ms
省了 30ms × (TCP 握手 1 + TLS 握手 2 + 请求 1) = 约 120ms
```

**这就是为什么 CDN 对首屏时间的影响远大于"缓存命中"的解释。** 即使缓存没命中，回源也是 CDN 节点去回（长连接、优化的路由），用户侧的 RTT 依然是短的。

**第二，抗量。** DDoS 打的是边缘节点，不是源站。

**第三，协议优化。** 边缘节点到源站用 HTTP/2 或 HTTP/3、连接复用、TLS 1.3、Brotli 压缩——这些在源站上做要改架构，在 CDN 上是一个配置项。

### 回源：为什么不走公网

CDN 节点到源站，通常用**专线或者内网**（"回源专线"），不走公网。原因：

- 公网回源的带宽和质量不可控
- 源站可以不暴露公网 IP（安全）
- 回源流量大且集中，公网成本高

```text
用户 → [公网] → CDN 边缘 → [专线/内网] → CDN 中间层 → [专线] → 源站
```

所以 CDN 配置里通常要求：**源站 IP 只对 CDN 的 IP 段开放**，其他全部拒绝。否则别人可以绕过 CDN 直接打源站。

```nginx
# 源站上只允许 CDN 回源 IP
location / {
    allow 203.0.113.0/24;    # CDN 回源 IP 段
    deny all;
    proxy_pass http://backend;
}
```

### 缓存的关键：Cache-Control

```nginx
# 静态资源：长缓存 + 内容哈希文件名
location ~* \.(js|css|png|jpg|woff2)$ {
    expires 1y;
    add_header Cache-Control "public, immutable";
}

# HTML：不缓存，或者短缓存 + 协商
location ~* \.html$ {
    add_header Cache-Control "no-cache";
    # no-cache 不是"不缓存"，是"每次都要验证"
}

# API：不缓存
location /api/ {
    add_header Cache-Control "no-store";
}
```

| 指令 | 含义 |
|---|---|
| `max-age=3600` | 缓存 3600 秒 |
| `no-cache` | **可以缓存，但每次用之前必须验证**（发 If-None-Match） |
| `no-store` | 完全不缓存 |
| `private` | 只允许浏览器缓存，CDN 不缓存 |
| `public` | 允许 CDN 缓存 |
| `immutable` | 在 max-age 内不再验证（配合哈希文件名） |
| `s-maxage` | 专门针对 CDN 的 max-age，优先级更高 |

::: tip 一句话记住
**`no-cache` 不是"不缓存"。** 它是"缓存但每次验证"。真正不缓存是 `no-store`。

这个混淆极其普遍，很多人写了 `no-cache` 以为 CDN 不会存，结果 CDN 存了（只是每次回源验证），带宽还是花在回源上。
:::

### 刷新与预热

```bash
# 主流 CDN 都提供 API
# 刷新（让缓存失效）
curl -X POST "https://cdn.api/flush" -d "urls=https://example.com/a.js"

# 预热（主动拉取到边缘）
curl -X POST "https://cdn.api/prewarm" -d "urls=https://example.com/a.js"
```

**刷新有延迟**（各节点陆续生效，通常 1-5 分钟），**预热也有成本**（每个节点都要回源一次，可能打爆源站）。

发布流程应该是：

```text
1. 发布新文件到源站（文件名带 hash，比如 app.a1b2c3.js）
2. 更新 HTML 引用新的 hash 文件名
3. 刷新 HTML（不刷新 JS，因为 JS 是新文件名，天然没有缓存）
```

**用哈希文件名代替刷新，是现代前端发布的标准做法。** 它把"缓存失效"这个难题变成了"换个名字"。

## 7.7 本章小结

三句话：

**第一句：`getent hosts` 才是应用看到的解析结果。** `dig` 只查 DNS，绕过了 hosts 文件和系统缓存。两者不一致时，以 `getent` 为准。

**第二句：DNS 生效时间你只能控制一半。** 你设的 TTL 是上限，实际生效取决于每一层缓存的策略。要秒级切换，别指望 DNS。

**第三句：`no-cache` 是"缓存但验证"，`no-store` 才是"不缓存"。** 这个混淆每年都在消耗大量回源带宽。

下一章开始进入机房：**供电**。市电、UPS、柴发怎么配合、双路供电为什么"双路"经常是假的、PDU 的功率怎么核算、以及一次"换 UPS 电池导致整个机柜断电"的过程。
