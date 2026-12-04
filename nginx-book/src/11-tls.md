<!-- part: 第三部分　TLS 与安全：加密、协议与边界 -->
# 第 11 章　TLS：握手成本与证书链

一次完整的 TLS 1.2 握手要 2 个 RTT，TLS 1.3 要 1 个，会话复用可以做到 0 个。

在高并发短连接场景下，握手开销能占到总耗时的 30% 以上。这就是为什么 `ssl_session_cache` 不是「可选的优化」，而是必配项。

但比性能更常见的问题是：**证书链不完整**。浏览器能用，`curl` 报错，某些 Android 机型和 Java 客户端握手失败。

## 11.1 证书链：为什么必须用 fullchain

```nginx
ssl_certificate     /etc/nginx/ssl/example.com.crt;
ssl_certificate_key /etc/nginx/ssl/example.com.key;
```

如果 `.crt` 里只有服务器证书，没有中间证书，会发生什么：

```text
浏览器：内置了根证书，会自己去下载中间证书（AIA Fetching），能成功
curl / Java / 老 Android：不会下载中间证书，握手失败
```

报错长这样：

```text
SSL certificate problem: unable to get local issuer certificate
```

正确做法是把「服务器证书 + 中间证书」拼成一个文件：

```bash
cat server.crt intermediate.crt > fullchain.crt
```

顺序不能反：**服务器证书在前，中间证书在后**。

验证方式：

```bash
openssl s_client -connect example.com:443 -servername example.com -showcerts
```

输出里应该能看到至少两张证书（服务器 + 中间），并且最后有：

```text
Verify return code: 0 (ok)
```

如果是 `21 (unable to verify the first certificate)`，就是缺中间证书。

::: warn 证书更新后忘了 reload
证书文件换了，但 Nginx 还在用内存里的旧证书。`nginx -s reload` 才会重新读。

更隐蔽的情况：用了 `ssl_certificate` 指向一个软链接（Let's Encrypt 的 `live/` 目录就是这样），软链接指向的文件变了，但 Nginx 在 reload 时读的是**链接指向的当时内容**。如果 certbot 只更新了 `archive/` 里的文件、没更新软链接，reload 也没用。

`certbot renew --deploy-hook "nginx -s reload"` 是标准做法。
:::

## 11.2 协议版本与套件

```nginx
ssl_protocols TLSv1.2 TLSv1.3;
ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384;
ssl_prefer_server_ciphers off;
```

几个判断：

- **只留 1.2 和 1.3**。1.0/1.1 已被主流浏览器废弃，留着只会拉低安全评分。
- **`ssl_ciphers` 只影响 1.2**。TLS 1.3 的套件是固定的（`TLS_AES_128_GCM_SHA256` 等），改这个指令对 1.3 无效。
- **`ssl_prefer_server_ciphers off`** 是现在的推荐值。让客户端选，能优先用上 ChaCha20（移动端没有 AES 硬件加速时更快）。

自检：

```bash
# 看协商出的协议和套件
openssl s_client -connect example.com:443 -servername example.com </dev/null 2>/dev/null \
  | grep -E 'Protocol|Cipher'

# 测是否还支持 1.1
openssl s_client -connect example.com:443 -tls1_1 </dev/null 2>&1 | head -3
```

## 11.3 会话复用：两种机制

TLS 握手的昂贵部分是非对称运算（ECDHE 密钥交换 + 证书验证）。会话复用的思路是：**把上次协商好的密钥材料缓存起来，下次直接用**。

```nginx
ssl_session_cache shared:SSL:10m;
ssl_session_timeout 10m;
ssl_session_tickets on;
```

两种机制并存：

| 机制 | 原理 | 优点 | 缺点 |
|---|---|---|---|
| Session ID | 服务器缓存会话，客户端带 ID 来取 | 可撤销 | 占服务器内存 |
| Session Ticket | 服务器把会话加密后发给客户端，下次带回来 | 不占内存、支持多机 | 无法撤销、密钥泄露风险 |

`ssl_session_cache shared:SSL:10m` 是 Session ID 缓存。**1MB 约存 4000 个会话**，10MB 约 4 万个。

`ssl_session_tickets on` 是 Ticket 机制。它的密钥默认每 10 小时轮换一次（`ssl_session_ticket_key` 可以手动指定，多机部署时必须统一，否则负载均衡到另一台就失效）。

::: note 为什么建议关掉 ticket（或统一 key）
Ticket 是用服务器密钥加密的。如果密钥泄露，攻击者可以解密之前录制的流量（前提是没有用 ECDHE 前向保密）。

更现实的问题是：多台 Nginx 各自生成 ticket key，客户端拿着 A 的 ticket 到 B，B 解不开，复用失败。表现为「命中率忽高忽低」。

要么显式配置同一个 `ssl_session_ticket_key`，要么关掉 ticket 只用 Session ID 缓存（配合共享存储或粘性会话）。
:::

## 11.4 OCSP Stapling

客户端验证证书时，需要确认证书没被吊销。传统做法是客户端去 CA 的 OCSP 服务器查询——多一次网络请求，而且暴露用户访问了哪个站点。

OCSP Stapling 是让 **Nginx 替客户端去查**，把结果（stapled response）随握手一起发过去：

```nginx
ssl_stapling on;
ssl_stapling_verify on;
ssl_trusted_certificate /etc/nginx/ssl/fullchain.crt;
resolver 8.8.8.8 1.1.1.1 valid=300s;
resolver_timeout 5s;
```

`resolver` 是必须的——Nginx 要解析 OCSP 服务器的域名。

验证是否生效：

```bash
openssl s_client -connect example.com:443 -servername example.com -status </dev/null 2>/dev/null \
  | grep -A2 "OCSP Response Status"
```

应该看到 `OCSP Response Status: successful`。

如果显示 `no response sent`，通常是 `resolver` 没配，或者 Nginx 启动时还没拿到 OCSP 响应（需要等一个 `ssl_stapling` 的刷新周期）。

## 11.5 0-RTT：快，但有代价

TLS 1.3 支持 0-RTT：客户端用上次的会话票据，在第一个包里就带上应用数据。

```nginx
ssl_early_data on;
```

代价是**重放攻击**：攻击者可以截获这个 0-RTT 数据包，重复发送。因为它是「提前发的」，服务器没有 nonce 可以防重放。

所以：

- **只对幂等请求开 0-RTT**（GET）。
- 或者在上游做重放检测（记录 `Early-Data` 头 + 请求指纹）。
- POST 绝对不要走 0-RTT。

Nginx 会在转发时加上 `Early-Data: 1` 头，上游可以据此拒绝非幂等请求。

::: warn 开了 0-RTT 但上游不认
`ssl_early_data on;` 之后，0-RTT 请求会被正常转发。如果上游是一个「下单」接口，重放会导致重复下单。

正确做法是二选一：

1. 不开 `ssl_early_data`（最简单）。
2. 开了，但在 Nginx 里拦掉非幂等的 0-RTT 请求：

```nginx
if ($http_early_data = "1") {
    set $early "1";
}
limit_except GET HEAD {
    deny all;
}
```

注意 `if` 里只能放安全指令（第 3 章），所以这种拦截更适合放在上游或者用 `map` + `return`。
:::

## 11.6 多域名与 SNI

```nginx
server {
    listen 443 ssl;
    server_name a.example.com;
    ssl_certificate /etc/nginx/ssl/a.crt;
    ssl_certificate_key /etc/nginx/ssl/a.key;
}

server {
    listen 443 ssl;
    server_name b.example.com;
    ssl_certificate /etc/nginx/ssl/b.crt;
    ssl_certificate_key /etc/nginx/ssl/b.key;
}
```

Nginx 根据客户端握手时发的 SNI 选证书。如果没有 SNI（很老的客户端），用 `default_server` 的证书。

一张通配符证书 `*.example.com` 能覆盖所有子域，但**不覆盖二级子域**（`a.b.example.com`）。多域名证书（SAN）最多支持 100 个域名左右，再多就得用多张。

## 11.7 HSTS：一把双刃剑

```nginx
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
```

告诉浏览器：一年内这个域名只能用 HTTPS 访问。

危险之处在于**不可逆**：一旦下发，浏览器在这一年内拒绝任何 HTTP 访问，包括你调试用的 `http://`。如果证书过期了没续上，用户会看到无法跳过的警告页。

上线顺序：

1. 先用 `max-age=300` 试一天。
2. 确认全站 HTTPS 无混合内容。
3. 再逐步加到 `31536000`。
4. `includeSubDomains` 最后加，因为要确保**所有**子域都有 HTTPS。

::: tip 一个排查混合内容的方法
浏览器控制台会报 `Mixed Content`，但生产环境不一定能开控制台。

用 `curl` 抓页面，搜 `http://`：

```bash
curl -s https://example.com/ | grep -o 'http://[^"'"'"' ]*' | sort -u
```

排除注释和 XML 命名空间（`http://www.w3.org/...`），剩下的就是需要改成相对路径或 https 的资源。
:::

---

下一章讲 HTTP/2 和 HTTP/3。它们解决的是「同一个页面要发 100 个请求」的问题，但解法不同：HTTP/2 在 TCP 上多路复用，HTTP/3 干脆换掉 TCP。
