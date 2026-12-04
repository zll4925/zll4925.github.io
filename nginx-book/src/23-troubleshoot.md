<!-- part: 第六部分　运维：配置怎么管、故障怎么查 -->
# 第 23 章　排障：五棵判断树

线上出问题，第一步不是重启，是**看状态码**。

状态码决定了问题在哪一层：

```text
4xx  →  客户端或 Nginx 自身（请求不合规、被限流、被拒绝）
5xx  →  上游或 Nginx 与上游之间
499  →  客户端先走了
```

这一章把五个最常见的问题做成判断树，按顺序走，能覆盖大部分场景。

## 23.1 502 Bad Gateway

502 的含义是「Nginx 作为网关，从上游收到了无效响应」。

六种成因，按出现频率排序：

```text
502
├── ① 上游没在监听
│   ├─ 端口写错 → ss -lntp 确认
│   ├─ 只监听 127.0.0.1 → 改成 0.0.0.0
│   └─ 进程挂了 → 看上游日志
│
├── ② 连接被拒（Connection refused）
│   ├─ 上游 accept 队列满 → ss -lnt 看 Recv-Q
│   └─ 上游进程数不够 → 调 worker/线程数
│
├── ③ 上游提前关闭连接
│   ├─ 上游处理超时自己断了
│   ├─ 上游 OOM 被杀
│   └─ keepalive 连接被上游关闭（第 4 章）
│
├── ④ 响应头太大
│   └─ "upstream sent too big header" → 调 proxy_buffer_size
│
├── ⑤ 上游返回了非法响应
│   ├─ HTTP 版本不对
│   └─ 上游不是 HTTP 服务（连到了 Redis 端口）
│
└── ⑥ 上游返回了 502 本身（上游的锅）
```

**最快的定位方法**：看 error.log 的具体错误行。

```bash
grep -E '\[error\]' /var/log/nginx/error.log | tail -20
```

| 错误行 | 成因 |
|---|---|
| `connect() failed (111: Connection refused)` | ① 或 ② |
| `upstream prematurely closed connection` | ③ |
| `upstream sent too big header` | ④ |
| `no live upstreams` | 所有实例都被标记失败 |
| `connect() failed (110: Connection timed out)` | 网络不通/防火墙 |

::: warn `no live upstreams` 是一个独立的坑
它的意思是：`upstream` 里所有实例都因为 `max_fails` 被标记为不可用了。

此时 Nginx 不会尝试任何一个实例，直接返回 502。

成因通常是：所有实例同时抖动了一下（比如一起重启），各失败 3 次，全部被标记。然后 `fail_timeout` 期间一直是 502。

应急处理：`nginx -s reload` 会重置失败计数（重新读配置，upstream 状态重建）。
:::

## 23.2 504 Gateway Timeout

504 是 **Nginx 自己返回的**，意味着「等上游超时了」。

```text
504
├── 上游真的慢
│   ├─ 看 uht（upstream_header_time）→ 上游处理慢
│   ├─ 慢 SQL / 慢下游 / GC 停顿
│   └─ 上游连接池耗尽，请求排队
│
├── 超时设得太短
│   └─ proxy_read_timeout 小于业务 P99
│
└── 上游在处理，但没返回响应头
    └─ 上游在等一个更慢的依赖（级联超时）
```

关键动作：**看 `$upstream_header_time` 的分布**。

```bash
# 找出 uht > 5s 的请求
grep -o 'uht=[0-9.]*' access.log | awk -F= '$2>5' | wc -l
```

如果大量请求的 `uht` 都接近 `proxy_read_timeout`，说明是「卡住」而不是「慢」——通常是连接池耗尽或者死锁。

如果 `uht` 分布很散（有的 100ms，有的 30s），说明是「长尾」——通常是慢查询或者偶发的 GC。

## 23.3 499 Client Closed Request

499 是 Nginx 自定义的状态码，表示「客户端在响应返回前断开了连接」。

它不是错误，是一个**信号**：

```text
499 比例高
├── 客户端超时比 Nginx 短
│   ├─ App 的 timeout 设了 3s，Nginx 是 60s
│   └─ 用户等不及关掉页面
│
├── 上游太慢
│   └─ 用户的耐心 < 上游的响应时间
│
└── 大响应 + 慢网络
    └─ 客户端收了一半断开
```

**499 高说明「上游的响应时间超过了用户的耐心」**，而不是「客户端有问题」。

调大 Nginx 的超时没用——只会让 499 变成 504，用户该走还是走。

正确的动作是优化上游，或者给用户一个「处理中」的反馈（异步化）。

::: note 499 会不会影响上游
会。

客户端断开后，Nginx 会关闭与上游的连接。但上游可能还在处理（它不知道客户端走了），继续跑完整个逻辑，写数据库，然后发现响应发不出去。

所以 499 多的时候，上游的负载并没有减少——**白白消耗了资源**。

这也是为什么「用户取消订单」这类操作要在应用层做幂等和取消检查。
:::

## 23.4 413 / 414 / 400

这三个都是「请求本身不合规」，Nginx 在收到请求的早期就拒绝了。

**413 Request Entity Too Large**

```text
client_max_body_size 默认 1m
```

上传超过 1MB 就 413。这是「为什么小文件能传，大文件传不了」的答案。

注意：如果前面有 SLB/CDN，它们的限制可能比 Nginx 更小，请求根本到不了 Nginx。

**414 Request-URI Too Large**

URI 超过 `large_client_header_buffers` 的限制。

常见于：GET 请求把大量参数放在 URL 里（比如批量查询 ID 列表）。正确做法是改成 POST。

**400 Bad Request**

最常见的原因是**请求头太大**：

```text
client_header_buffer_size 1k;      # 默认
large_client_header_buffers 4 8k;  # 默认
```

Cookie 太多、JWT 太大（有些 JWT 有 4KB），就会超。

error.log 里会写：

```text
client sent too long header line
```

## 23.5 连接与资源类错误

**`worker_connections are not enough`**

每个 worker 的连接数超了（第 15 章）。要么调大 `worker_connections`，要么查是不是有连接泄漏。

**`Too many open files`**

`worker_rlimit_nofile` 不够，或者系统 `ulimit -n` 不够。

**`SSL_do_handshake() failed`**

TLS 握手失败。常见原因：

- 客户端用了不支持的协议版本（比如只支持 TLS 1.0 的老设备）
- 证书链不完整（第 11 章）
- SNI 不匹配
- 客户端在握手时断开（扫描器）

如果量大且来源集中，多半是扫描器，可以忽略或者封 IP。

## 23.6 一个通用的排查流程

```text
① 看状态码分布
   awk '{print $9}' access.log | sort | uniq -c | sort -rn | head

② 看 error.log 的错误类型
   grep -oE '\[(error|crit|alert)\] .*' error.log | sort | uniq -c | sort -rn | head

③ 看上游状态
   curl -I http://upstream:8080/health
   ss -tn state established '( dport = :8080 )' | wc -l

④ 看 Nginx 自身
   curl http://127.0.0.1/basic_status    # stub_status

⑤ 看系统资源
   top -H -p $(pgrep -f 'nginx: worker' | head -1)
   ss -lnt | grep :80                    # Recv-Q 是否堆积
```

这五步能定位 80% 的问题。剩下 20% 需要抓包：

```bash
# 抓 Nginx 到上游的流量
tcpdump -i any -nn -A 'host 10.0.0.1 and port 8080' -c 100
```

::: tip 用 curl 绕过 DNS 和负载均衡
怀疑「某个上游实例有问题」时，直接指定 IP：

```bash
curl -H "Host: api.example.com" http://10.0.0.1:8080/health -v
```

`-H "Host: ..."` 让请求看起来像是从域名进来的，但实际连的是指定 IP。

如果这样能通、走 Nginx 不通，问题就在 Nginx 配置；如果这样也不通，问题在上游。
:::

## 23.7 一张速查表

| 现象 | 第一查 | 第二查 |
|---|---|---|
| 502 + Connection refused | `ss -lntp` 上游端口 | 上游进程日志 |
| 502 + too big header | `proxy_buffer_size` | 响应头大小（Cookie/JWT） |
| 502 + no live upstreams | `max_fails` 计数 | `nginx -s reload` 重置 |
| 504 | `uht` 分布 | 上游慢查询/GC |
| 499 | 客户端超时设置 | 上游 P99 |
| 413 | `client_max_body_size` | 前置 LB 的限制 |
| 414 | URL 长度 | 改成 POST |
| 400 + too long header | `large_client_header_buffers` | Cookie 大小 |
| 请求慢但 `urt` 小 | 客户端带宽 | `send_timeout` |
| 请求慢且 `urt` 大 | `uht` vs `urt` | 上游 |

---

下一章讲容器与 K8s Ingress。容器里的 Nginx 有一批特有的坑：日志、配置挂载、reload 风暴、以及和 Service Mesh 的边界。
