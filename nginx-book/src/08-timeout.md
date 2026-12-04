<!-- part: 第二部分　代理与流量：请求怎么被转出去 -->
# 第 8 章　超时与重试：504 是谁返回的

上游某个实例变慢，从 50ms 变成 3 秒。Nginx 的 `proxy_read_timeout` 是默认的 60 秒，所以请求会一直等着——直到上游返回，或者客户端先超时。

如果客户端超时先到，Nginx 记一个 **499**（客户端主动断开）。

如果把 `proxy_read_timeout` 调到 2 秒，Nginx 会在 2 秒时断开上游，返回 **504**。

所以 504 **不是上游返回的**，是 Nginx 自己生成的。这个区别决定了你该去查谁。

## 8.1 五个超时

```nginx
# 客户端侧
client_header_timeout 60s;      # 读完请求头的总时间
client_body_timeout   60s;      # 读请求体时，两次读之间的间隔
send_timeout          60s;      # 写响应时，两次写之间的间隔
keepalive_timeout     75s;      # 空闲连接保持多久

# 上游侧
proxy_connect_timeout 60s;      # TCP 握手（含 DNS 解析）
proxy_send_timeout    60s;      # 发请求时，两次写之间的间隔
proxy_read_timeout    60s;      # 收响应时，两次读之间的间隔
```

注意 `send_timeout` 和 `read_timeout` 的定义：它们**不是整个请求的总时长**，而是「两次 IO 操作之间的最大间隔」。

这意味着：

- 上游每 59 秒返回 1 个字节，永远不会触发 60 秒的 `proxy_read_timeout`。
- 一个大文件下载 10 分钟，只要数据持续流动，就不会超时。

所以要限制「总时长」，得靠 `proxy_read_timeout` 之外的手段（应用层超时、或者 Nginx 的 `limit_rate` 配合）。

::: warn 60 秒的默认值是个陷阱
三个上游超时默认都是 60 秒。这意味着上游挂了（不响应但连接不断），一个请求会占住一个连接 60 秒。

并发 500、上游全挂 → 500 个连接全部挂起 60 秒 → 新请求进来没有连接可用 → 整个站点 502/超时。

生产环境应该把 `proxy_connect_timeout` 调到 3–5 秒（内网握手很快，超过 5 秒基本就是不通），`proxy_read_timeout` 按业务 P99 的 2–3 倍设置。
:::

## 8.2 重试：默认只重试两类

```nginx
proxy_next_upstream error timeout;
```

这是默认值。可选的还有：

| 值 | 含义 |
|---|---|
| `error` | 与上游建立连接、发请求、读响应头时出错 |
| `timeout` | 上述过程中超时 |
| `invalid_header` | 上游返回空响应或非法响应 |
| `http_500` | 上游返回 500 |
| `http_502` | 上游返回 502 |
| `http_503` | 上游返回 503 |
| `http_504` | 上游返回 504 |
| `http_403` / `http_404` | 上游返回 403/404 |
| `non_idempotent` | 允许非幂等请求（POST）重试 |
| `off` | 关闭重试 |

**关键点：默认不包含任何 `http_5xx`。**

也就是说，如果上游返回 502（比如上游自己的后端挂了），Nginx **不会**换一个实例重试，直接把 502 透给客户端。

想让 Nginx 在上游返回 502/503 时换实例，必须显式配：

```nginx
proxy_next_upstream error timeout http_502 http_503;
```

但要小心：一旦加上 `http_503`，上游主动返回 503 做限流时，Nginx 会把它当成「这个实例有问题」，换到别的实例——限流就失效了。

## 8.3 重试的代价

一个请求重试一次，等于上游多收一次请求。

```text
正常：1000 QPS → 上游 1000 QPS
某个实例慢 10%，触发重试：
      1000 QPS → 上游 1100 QPS，其中 100 次是重复的
```

如果上游本来就在瓶颈上，重试会把它压垮，然后更多请求超时，更多重试——这是标准的**重试风暴**。

控制手段：

```nginx
proxy_next_upstream_tries 2;        # 最多试 2 个实例（含第一次）
proxy_next_upstream_timeout 5s;     # 重试总时间上限
```

`proxy_next_upstream_tries` 默认 0（不限制），实际会被 upstream 里的 server 数量限制。10 个实例全挂，一个请求会试 10 次——10 倍的放大。

::: note 为什么 POST 默认不重试
`proxy_next_upstream` 默认不含 `non_idempotent`，所以 POST 请求在 `error` 情况下**不会**重试到下一个实例。

这是对的：一个「创建订单」的 POST 如果已经发到上游、上游处理了一半然后连接断了，重试会造成重复下单。

如果确实需要重试，得先让接口幂等（用 `Idempotency-Key`），再加 `non_idempotent`。顺序不能反。
:::

## 8.4 用三个时间变量定位慢在哪

`log_format` 里加上这三个：

```nginx
log_format timing '$request '
                  'ct=$upstream_connect_time '      # 连上游花了多久
                  'ht=$upstream_header_time '       # 上游多久返回响应头
                  'rt=$upstream_response_time '     # 上游多久返回完整响应
                  'urt=$request_time';              # Nginx 视角的总耗时
```

三者的关系：

```text
$request_time
 ├── 读客户端请求（通常很小）
 ├── $upstream_connect_time        建立到上游的 TCP 连接
 ├── $upstream_header_time - connect  上游处理 + 生成第一个字节（TTFB）
 ├── $upstream_response_time - header 传响应体
 └── 写回客户端
```

判断表：

| 现象 | 结论 |
|---|---|
| `connect_time` 高 | 网络问题、上游 accept 队列满、上游进程数不够 |
| `header_time` 高、`response_time` 也高 | 上游处理慢（SQL 慢、下游依赖慢） |
| `header_time` 高、`response_time` 只略高 | 上游 TTFB 慢，通常是应用层问题 |
| `response_time` 远大于 `header_time` | 响应体大、上游边算边发、或网络带宽不够 |
| `request_time` 远大于 `response_time` | Nginx 到客户端这一段慢（客户端带宽小） |

最后一行很重要：**`request_time` 大但 `upstream_response_time` 小，问题不在上游**，是客户端收得慢。这种请求会占住 worker 的写缓冲，是「慢客户端拖垮服务器」的典型。

## 8.5 499 与 504 的区别

| 状态码 | 谁产生的 | 含义 | 该查谁 |
|---|---|---|---|
| 499 | Nginx | 客户端在响应返回前断开了 | 客户端超时设置、上游太慢 |
| 502 | Nginx 或上游 | 上游返回了非法响应，或连接被拒 | 上游进程、端口、协议 |
| 503 | Nginx 或上游 | 服务不可用（限流、upstream 全 down） | `limit_req`、`upstream` 状态 |
| 504 | Nginx | 等上游超时 | `proxy_read_timeout`、上游性能 |

499 特别容易被忽略，因为它在 access.log 里大量出现但没人管。它的典型成因：

- 客户端（App、浏览器）的超时比 Nginx 的 `proxy_read_timeout` 短
- 用户等不及，主动取消
- 上游偶发慢查询，客户端先断

如果 499 比例高，说明**上游的实际响应时间超过了客户端的耐心**。这时候调大 Nginx 超时没用，只会让 499 变成 504。

::: tip 一个反直觉的调优
上游变慢时，很多人第一反应是把 `proxy_read_timeout` 从 60s 调到 120s，「给它更多时间」。

结果：连接占用时间翻倍，并发能力减半，故障范围扩大。

正确做法是**调小**：让快速失败发生，把请求转移到健康实例（配合 `proxy_next_upstream`），同时保护上游不被慢请求堆死。这就是所谓的 fail-fast。
:::

---

下一章讲负载均衡。四种算法看起来只是「选谁」的差别，但在节点扩缩容时，它们的表现差了一个数量级。
