<!-- part: 第二部分　代理与流量：请求怎么被转出去 -->
# 第 7 章　请求头：Host、X-Forwarded-For 与真实 IP

上游收到请求，第一件事往往是从头部取客户端 IP 和域名。

```java
String ip = request.getHeader("X-Forwarded-For");
String host = request.getHeader("Host");
```

这两行代码在 Nginx 后面，**默认是拿不到正确值的**——因为 Nginx 默认只发两个头：

```text
Host: <proxy_pass 里的主机名>
Connection: close
```

客户端的 `User-Agent`、`Accept`、`Cookie` 会被透传（它们是请求头，Nginx 转发时会带上），但 `X-Forwarded-For` 不会自动加，`Host` 会被改成上游地址。

## 7.1 三个 Host 变量

| 变量 | 值 | 例子 |
|---|---|---|
| `$host` | 请求行的 Host；没有则用 `server_name`；再没有用监听地址 | `api.example.com`（不含端口） |
| `$http_host` | 原始 `Host` 头，原样 | `api.example.com:8080`（含端口） |
| `$proxy_host` | `proxy_pass` 里的主机名和端口 | `backend` 或 `10.0.0.1:8080` |

Nginx 的默认值是 `proxy_set_header Host $proxy_host;`——所以上游看到的是 `backend`，不是 `api.example.com`。

这会导致两个后果：

1. 上游如果按 Host 做虚拟主机路由，全部落到默认站点。
2. 上游生成绝对 URL（重定向、静态资源）时，域名是错的。

标准配置：

```nginx
proxy_set_header Host $host;
```

用 `$host` 还是 `$http_host`？

- `$host` 会去掉端口，且在没有 Host 头时有兜底值，**更安全**。
- `$http_host` 保留端口，适合上游需要知道原始端口的场景。

大多数情况用 `$host`。如果上游是 Spring Boot 且依赖端口生成链接，用 `$http_host`。

::: note 一个容易被忽略的细节
`$host` 的值来自请求行里的 Host 头，**客户端可以随便填**。

如果 Nginx 用 `$host` 做路由（比如 `map $host $backend`），攻击者发一个 `Host: internal.admin` 就可能把请求导到内网服务——这就是 Host 头注入。

防御方式是在 `server` 块里只接受已知域名：

```nginx
server {
    listen 80 default_server;
    server_name _;
    return 444;          # 444 是 Nginx 特有的「直接断开，不返回响应」
}

server {
    listen 80;
    server_name api.example.com;
    ...
}
```

第一个 `server` 是兜底，任何不匹配的 Host 都被断开。
:::

## 7.2 X-Forwarded-For 是一条链

```nginx
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
```

`$proxy_add_x_forwarded_for` 的定义是：

```text
如果请求里已有 X-Forwarded-For，就变成 "<原值>, $remote_addr"
否则就是 "$remote_addr"
```

所以经过三层代理，这个头会变成：

```text
X-Forwarded-For: 203.0.113.7, 10.0.0.5, 10.0.0.9
                  ↑ 客户端        ↑ 第一层代理  ↑ 第二层代理
```

最左边是客户端，最右边是**离当前服务器最近的那一跳**。

关键问题：**这个头是可以伪造的**。

客户端直接发：

```bash
curl -H "X-Forwarded-For: 1.2.3.4" http://api.example.com/
```

如果 Nginx 用 `$proxy_add_x_forwarded_for`，上游收到的是 `1.2.3.4, 真实IP`。而上游代码如果取「第一个值」，就拿到了伪造的 IP。

正确的取值方式是从**右往左**数，跳过所有可信代理：

```text
XFF: 1.2.3.4, 203.0.113.7, 10.0.0.5
                    ↑ 真正可信的最后一个
```

这也是为什么上游代码里 `xff.split(",")[0]` 是错的。

## 7.3 real_ip 模块：把 $remote_addr 改对

与其让每个上游都去解析 XFF，不如在 Nginx 这一层把 `$remote_addr` 改对。这就是 `realip` 模块的作用：

```nginx
set_real_ip_from 10.0.0.0/8;        # 信任这个网段发来的 XFF
set_real_ip_from 172.16.0.0/12;
real_ip_header X-Forwarded-For;
real_ip_recursive on;
```

三个参数的含义：

| 参数 | 作用 |
|---|---|
| `set_real_ip_from` | 只有来自这些地址的连接，其 XFF 才被信任 |
| `real_ip_header` | 从哪个头取真实 IP（也可以是 `X-Real-IP`、`proxy_protocol`） |
| `real_ip_recursive on` | 从右往左找第一个**不在** `set_real_ip_from` 里的地址 |

`real_ip_recursive on` 是关键。它让 Nginx 沿着 XFF 链从右往左走，跳过所有可信代理，停在第一个不可信的地址上——那就是真实客户端。

举例，请求来自 `10.0.0.5`（可信），XFF 是 `1.2.3.4, 203.0.113.7`：

```text
recursive off：取 XFF 最后一个 → 203.0.113.7
recursive on ：从右往左，203.0.113.7 不可信 → 取它 → 203.0.113.7
               如果 XFF 是 "1.2.3.4, 10.0.0.9"，10.0.0.9 可信，继续往左
               → 1.2.3.4 不可信 → 取 1.2.3.4
```

::: warn 最常见的错误配置
```nginx
set_real_ip_from 0.0.0.0/0;          # ← 信任所有人
real_ip_header X-Forwarded-For;
```

这等于「谁都可以声明自己是任何 IP」。限流、封禁、审计日志全部失效——攻击者每次请求换一个 XFF 值，就能绕过所有基于 IP 的限制。

`set_real_ip_from` 必须精确到「你自己的代理」的网段。用 SLB 就填 SLB 的回源网段，用 CDN 就填 CDN 的节点网段。
:::

## 7.4 该传哪些头

一份够用的标准配置：

```nginx
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host  $host;
proxy_set_header X-Forwarded-Port  $server_port;
proxy_set_header X-Request-ID      $request_id;
```

逐个说：

- `X-Real-IP`：只有一个值，就是 `$remote_addr`（已被 realip 模块还原）。简单直接，适合只经过一层代理的场景。
- `X-Forwarded-Proto`：告诉上游原始协议是 http 还是 https。**不加这个，上游生成的绝对 URL 全是 http**，混合内容告警、重定向降级都是它引起的。
- `X-Request-ID`：`$request_id` 是 Nginx 生成的 32 位十六进制串，用于全链路追踪。上游把它打进日志，出问题能串起来。

`X-Forwarded-Proto` 的正确写法是 `$scheme`，不是硬编码 `https`——否则在 HTTP 端口上也会告诉上游「我是 HTTPS」。

## 7.5 WebSocket 的两个头

```nginx
location /ws/ {
    proxy_pass http://backend;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_read_timeout 3600s;
}
```

配合 `map`：

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
```

为什么不能直接写 `Connection "upgrade"`？因为普通 HTTP 请求也走这个 location 时，会带上 `Connection: upgrade` 但没有 `Upgrade` 头，上游可能误判。用 `map` 可以做到「有 Upgrade 才发 upgrade，否则发 close」。

`proxy_read_timeout` 默认 60 秒，WebSocket 空闲超过 60 秒就会被断开。长连接场景必须调大。

::: tip 快速验证头部是否正确
在上游加一个回显接口（或者直接用 `nc` 起一个假上游）：

```bash
# 起一个只打印请求头的假上游
while true; do nc -l -p 8080 -c 'cat'; done
```

然后：

```bash
curl -H 'Host: test.example.com' http://nginx/api/ping
```

看打印出来的头里 `Host`、`X-Real-IP`、`X-Forwarded-For`、`X-Forwarded-Proto` 是否符合预期。这比读配置快。
:::

---

下一章讲超时与重试。这里有三个默认值（都是 60 秒）和一条默认规则（**不重试 502**），几乎每个生产环境都需要改。
