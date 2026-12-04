<!-- part: 第四部分　性能：把资源花在刀刃上 -->
# 第 17 章　日志：从一行文本里读出上游发生了什么

默认的 `access_log` 长这样：

```text
10.0.0.5 - - [03/Dec/2026:14:22:01 +0800] "GET /api/users HTTP/1.1" 200 1234 "-" "curl/7.68.0"
```

这一行能告诉你：谁、什么时候、请求了什么、状态码、响应大小。

它**不能**告诉你：这个请求在上游花了多久、有没有重试、命中缓存没有、客户端收了多久。

而这几件事，恰恰是排查性能问题的关键。

## 17.1 一份能用的 log_format

```nginx
log_format main '$remote_addr - $remote_user [$time_local] "$request" '
                '$status $body_bytes_sent "$http_referer" "$http_user_agent" '
                'rt=$request_time '
                'uct=$upstream_connect_time '
                'uht=$upstream_header_time '
                'urt=$upstream_response_time '
                'ua=$upstream_addr '
                'us=$upstream_status '
                'cs=$upstream_cache_status '
                'host=$host '
                'rid=$request_id';

access_log /var/log/nginx/access.log main buffer=32k flush=5s;
```

四个时间字段的含义（第 8 章讲过）：

| 字段 | 含义 | 单位 |
|---|---|---|
| `$request_time` | Nginx 从收到第一个字节到发完响应 | 秒，毫秒精度 |
| `$upstream_connect_time` | 与上游建立连接耗时 | 秒 |
| `$upstream_header_time` | 上游返回响应头耗时 | 秒 |
| `$upstream_response_time` | 上游返回完整响应耗时 | 秒 |

**归因规则**：

```text
urt 小、rt 大        → 慢在 Nginx↔客户端这一段（客户端收得慢）
uct 大               → 连接上游慢（网络、上游 accept 队列）
uht 大、urt 略大     → 上游处理慢（业务逻辑、SQL）
uht 小、urt 大       → 上游响应体传输慢（大响应、边算边发）
ua 里有多个地址       → 发生了重试
us 里有多个状态码     → 每次重试的状态
```

::: note $upstream_response_time 可能有多个值
一次请求重试了 2 次，这个字段会是：

```text
urt=0.500, 0.120, 0.098
ua=10.0.0.1:8080, 10.0.0.2:8080, 10.0.0.3:8080
```

第一个是失败的那次（500ms 超时），后两个是重试。

如果日志分析脚本用 `float($urt)` 解析，遇到逗号会崩。要先 `split(',')[0]` 取第一个，或者取最后一个（成功的那次）。

同理 `$upstream_addr` 也可能有多个值，用 `,` 分隔。
:::

## 17.2 缓冲写：`buffer=` 与 `flush=`

```nginx
access_log /var/log/nginx/access.log main buffer=32k flush=5s;
```

不加缓冲时，每条日志都触发一次 `write()` 系统调用。10 万 QPS 就是每秒 10 万次写——大部分是小的、随机的写，非常浪费。

加了 `buffer=32k`，日志先攒在内存里，攒满 32KB 或超过 `flush=5s` 才真正写盘。

代价是：**崩溃时最多丢 5 秒的日志**。对排查线上问题来说，这个代价通常可以接受。

如果不接受，就设 `flush=1s`，或者干脆不加缓冲（用 SSD + 独立的日志盘）。

## 17.3 条件日志：只记你想看的

```nginx
map $status $loggable {
    ~^[23]  0;      # 2xx/3xx 不记
    default 1;
}

access_log /var/log/nginx/access.log main if=$loggable;
```

这样只记录 4xx/5xx。日志量能降 90% 以上。

也可以按 location 分开记：

```nginx
location /static/ {
    access_log off;                    # 静态资源不记
}

location /api/ {
    access_log /var/log/nginx/api.log main;
}
```

`access_log off` 对高 QPS 的静态资源是有效的优化——省掉格式化 + 写盘。

## 17.4 日志切割：用 USR1 而不是 mv

很多人用 `logrotate` 的默认配置：`mv access.log access.log.1`，然后 reload。

问题在于：`mv` 之后，Nginx 还在往**原来的 inode** 写（文件句柄没变），新建的 `access.log` 是空的，日志全跑到 `.1` 里去了。

正确做法是发 `USR1` 信号：

```bash
mv /var/log/nginx/access.log /var/log/nginx/access.log.1
kill -USR1 $(cat /var/run/nginx.pid)
```

`USR1` 让 Nginx 重新打开日志文件，新写入进新的 `access.log`。

`logrotate` 的配置：

```text
/var/log/nginx/*.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    sharedscripts
    postrotate
        [ -f /var/run/nginx.pid ] && kill -USR1 $(cat /var/run/nginx.pid)
    endscript
}
```

`sharedscripts` 很重要：多个日志文件时只执行一次 `postrotate`，避免重复发信号。

::: warn 容器里的日志切割
容器里通常把日志打到 stdout（`/dev/stdout` 软链），由 Docker/K8s 收集。这时候：

- 不要配 `access_log /var/log/nginx/access.log`，要配 `access_log /dev/stdout`。
- 切割交给容器运行时（Docker 的 `max-size` / `max-file`，或者 K8s 的 sidecar）。
- 如果在容器里自己切割，`USR1` 会让 Nginx 重开 `/dev/stdout`，可能断开与日志驱动的连接。

K8s 里更稳的做法是 `access_log off;` + 用 ingress controller 自己的日志机制。
:::

## 17.5 用日志回答三个问题

**问题一：P99 为什么突然变高？**

```bash
# 按分钟统计 P99（用 rt 字段）
awk -F'rt=' '{split($2,a," "); print a[1]}' access.log \
  | sort -n | awk '{v[NR]=$1} END{print v[int(NR*0.99)]}'
```

更实用的是按上游归因：

```bash
# 找出 urt 最大的 20 条，看 ua 和 uht
grep -o 'rt=[0-9.]* .*ua=[^ ]*' access.log | sort -t= -k2 -rn | head -20
```

**问题二：有没有重试？**

```bash
# upstream_addr 里有逗号的就是重试过的
grep -c 'ua=[^,]*,[^ ]*' access.log
```

**问题三：缓存命中率是多少？**

```bash
grep -o 'cs=[A-Z-]*' access.log | sort | uniq -c | sort -rn
```

## 17.6 用实验验证

`nginx-labs/lab7-log/` 生成一份带完整字段的 access.log，然后做归因分析：

```bash
python lab7-log/analyze.py
```

它会输出：

- 状态码分布、P50/P95/P99 的 `request_time`
- 按 `upstream_addr` 分组的平均耗时（找出最慢的实例）
- 「`rt` 大但 `urt` 小」的请求占比（慢客户端）
- 重试请求的数量与平均放大倍数

::: tip 日志字段的成本
`log_format` 里每加一个变量，都要在写日志时求值。

大部分变量很便宜（`$status`、`$body_bytes_sent` 是现成的），但有些会触发额外计算：

- `$upstream_response_time`：需要上游模块记录，几乎无成本
- `$request_body`：需要把请求体留在内存里，**成本很高**，大文件上传会 OOM
- `$ssl_*`：需要 TLS 层提供，成本低但要注意有些字段在非 TLS 连接下为空

不要在生产环境随便加 `$request_body`。
:::

---

下一章讲静态文件。`root` 和 `alias` 的区别、`expires` 与 `Cache-Control` 的关系、`open_file_cache` 到底缓存了什么。
