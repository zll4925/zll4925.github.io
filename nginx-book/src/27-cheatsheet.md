<!-- part: 第七部分　收尾：实验、自测与速查 -->
# 第 27 章　速查表

## 27.1 阶段与执行顺序

```text
①  POST_READ        realip（$remote_addr 还原）
②  SERVER_REWRITE   server 级 rewrite / return / set / if
③  FIND_CONFIG      选 location（引擎内部）
④  REWRITE          location 级 rewrite / return / set / if
⑤  POST_REWRITE     检查循环（最多 10 次）
⑥  PREACCESS       limit_req / limit_conn
⑦  ACCESS          allow / deny / auth_basic / auth_request
⑧  POST_ACCESS     satisfy 裁决
⑨  PRECONTENT      try_files / mirror
⑩  CONTENT         proxy_pass / fastcgi_pass / root+index
⑪  LOG             access_log
```

| 想让它在鉴权之前 | 放 PREACCESS（`limit_req`、`limit_conn`） |
| 想让它在鉴权之后 | 放 CONTENT（`proxy_pass`） |
| 想跳过一切直接返回 | 用 `return`（REWRITE 阶段） |

## 27.2 location 匹配

```text
优先级：=  >  ^~（且最长）  >  正则（按书写顺序）  >  最长前缀
```

| 写法 | 含义 |
|---|---|
| `location = /path` | 精确，命中即停 |
| `location ^~ /p/` | 前缀，命中后跳过正则（**必须是最长前缀**） |
| `location ~ regex` | 正则，区分大小写 |
| `location ~* regex` | 正则，不区分大小写 |
| `location /p/` | 普通前缀，记住最长的，最后兜底 |
| `location @name` | 命名，只能内部跳转 |

**三个坑**：`/api` 会匹配 `/apix`；`^~` 不是最长前缀时不生效；正则按书写顺序，不按长度。

## 27.3 proxy_pass 的 URI

```text
proxy_pass 有路径  →  替换 location 前缀
proxy_pass 无路径  →  原样透传
```

| location | proxy_pass | `/api/users` 转发到 |
|---|---|---|
| `/api/` | `http://b` | `/api/users` |
| `/api/` | `http://b/` | `/users` |
| `/api/` | `http://b/v2/` | `/v2/users` |
| `/api/` | `http://b/v2` | `/v2users` |
| `/api` | `http://b/` | `//users` |

规则：**两头斜杠要成对**。正则 location 里不能带 URI。

## 27.4 常用变量

| 变量 | 含义 |
|---|---|
| `$host` | 请求行的 Host，无端口，有兜底 |
| `$http_host` | 原始 Host 头，含端口 |
| `$proxy_host` | `proxy_pass` 里的主机名（默认 Host 值） |
| `$request_uri` | 原始 URI，含参数，未解码 |
| `$uri` | rewrite 后、规范化、不含参数 |
| `$args` | 查询串 |
| `$request_time` | 总耗时（秒） |
| `$upstream_response_time` | 上游耗时，重试时是逗号分隔的多个值 |
| `$upstream_addr` | 上游地址，重试时多个 |
| `$upstream_cache_status` | HIT / MISS / EXPIRED / STALE / UPDATING / BYPASS |
| `$request_id` | 32 位十六进制，用于链路追踪 |

## 27.5 标准 proxy 头

```nginx
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host  $host;
proxy_set_header X-Request-ID      $request_id;
```

`proxy_set_header` 是**数组型指令**，子块出现一条会顶掉父级全部。

## 27.6 超时默认值

| 指令 | 默认 | 建议 |
|---|---|---|
| `client_header_timeout` | 60s | 10s |
| `client_body_timeout` | 60s | 10s |
| `send_timeout` | 60s | 10s |
| `keepalive_timeout` | 75s | 60s |
| `proxy_connect_timeout` | 60s | 3–5s（内网） |
| `proxy_send_timeout` | 60s | 60s |
| `proxy_read_timeout` | 60s | 业务 P99 × 2–3 |

注意：`send/read_timeout` 是「两次 IO 之间的间隔」，不是总时长。

## 27.7 连接数计算

```text
worker_rlimit_nofile ≥ worker_connections × 2
总连接数 = worker_processes × worker_connections
反向代理并发 ≈ 总连接数 ÷ 2
QPS ≈ 并发 ÷ 平均响应时间
```

```nginx
worker_processes auto;
worker_rlimit_nofile 65535;
events { worker_connections 16384; multi_accept on; use epoll; }
```

系统侧：`LimitNOFILE`（systemd）、`fs.file-max`、`somaxconn`、`backlog`。

## 27.8 缓存

```nginx
proxy_cache_path /var/cache/nginx levels=1:2 keys_zone=assets:100m
                 max_size=10g inactive=7d use_temp_path=off;

proxy_cache        assets;
proxy_cache_key    "$scheme$host$request_uri";
proxy_cache_valid  200 206 30d;
proxy_cache_valid  404 1m;
proxy_cache_lock   on;              # 防击穿
proxy_cache_use_stale error timeout updating http_502 http_503;
proxy_cache_background_update on;
add_header X-Cache-Status $upstream_cache_status;
```

1MB `keys_zone` ≈ 8000 个 key。命中率低先查五件事：`Set-Cookie`、`Cache-Control`、
请求 Cookie、cache key 里的变量、请求方法。

## 27.9 限流

```nginx
limit_req_zone  $binary_remote_addr zone=api:10m rate=10r/s;
limit_conn_zone $binary_remote_addr zone=conn:10m;
limit_req_status 429;
limit_conn_status 429;

limit_req  zone=api burst=20 nodelay;
limit_conn conn 50;
limit_rate 1m;
limit_rate_after 10m;
```

| 参数 | 作用 |
|---|---|
| `rate` | 长期平均速率（每 100ms 一个 = 10r/s） |
| `burst` | 瞬时容忍量（**总数，不是额外**） |
| `nodelay` | 突发立即处理，不延迟（不提高通过量） |
| `delay=N` | 前 N 个立即，后面排队 |

## 27.10 状态码归因

| 码 | 谁产生 | 第一查 |
|---|---|---|
| 400 | Nginx | `large_client_header_buffers`（请求头太大） |
| 413 | Nginx | `client_max_body_size` |
| 414 | Nginx | URI 太长，改 POST |
| 499 | Nginx | 客户端超时 / 上游太慢 |
| 502 | Nginx | error.log：refused / prematurely closed / too big header |
| 503 | Nginx | `limit_req` 或 upstream 全 down |
| 504 | Nginx | `proxy_read_timeout` / 上游慢 |

## 27.11 排障命令

```bash
# 状态码分布
awk '{print $9}' access.log | sort | uniq -c | sort -rn | head

# 错误类型
grep -oE '\[(error|crit|alert)\] .*' error.log | sort | uniq -c | sort -rn | head

# 实际生效的配置（展开 include）
nginx -T | less

# 只测语法，不影响运行实例
nginx -t -c /etc/nginx/nginx.conf.new

# 配置差异
diff <(nginx -T) <(nginx -T -c /etc/nginx/nginx.conf.new)

# 连接状态
curl http://127.0.0.1/basic_status
ss -lnt | grep :80                  # Recv-Q 堆积说明 backlog 不够

# 绕过 DNS 直连某个上游
curl -H "Host: api.example.com" http://10.0.0.1:8080/health -v

# 抓上游流量
tcpdump -i any -nn -A 'host 10.0.0.1 and port 8080' -c 100
```

## 27.12 信号

| 信号 | 作用 |
|---|---|
| `HUP` | reload（重读配置，平滑换 worker） |
| `USR1` | 重开日志文件（切割用） |
| `USR2` | 升级二进制（启动新 master） |
| `WINCH` | 旧 master 停 worker（升级时用） |
| `QUIT` | 优雅退出 |
| `TERM` / `INT` | 立即退出 |

## 27.13 一份起手配置

```nginx
user  nginx;
worker_processes auto;
worker_rlimit_nofile 65535;
pid /var/run/nginx.pid;

events {
    worker_connections 16384;
    multi_accept on;
    use epoll;
}

http {
    include       mime.types;
    default_type  application/octet-stream;

    log_format main '$remote_addr "$request" $status $body_bytes_sent '
                    'rt=$request_time uct=$upstream_connect_time '
                    'uht=$upstream_header_time urt=$upstream_response_time '
                    'ua=$upstream_addr cs=$upstream_cache_status rid=$request_id';
    access_log /var/log/nginx/access.log main buffer=32k flush=5s;

    sendfile on;
    tcp_nopush on;
    tcp_nodelay on;
    keepalive_timeout 65;
    keepalive_requests 1000;
    server_tokens off;

    client_max_body_size 20m;
    client_body_buffer_size 128k;

    gzip on;
    gzip_vary on;
    gzip_min_length 1k;
    gzip_comp_level 5;
    gzip_types text/plain text/css application/json application/javascript
               application/xml image/svg+xml;

    proxy_buffer_size 8k;
    proxy_buffers 8 8k;
    proxy_busy_buffers_size 16k;
    proxy_connect_timeout 5s;
    proxy_read_timeout 60s;

    include /etc/nginx/conf.d/*.conf;
}
```

::: tip 最后一条建议
Nginx 的配置问题，90% 出在三个地方：**继承**（数组指令整体替换）、**顺序**（阶段和 location
匹配）、**斜杠**（root/alias、proxy_pass）。

遇到「配置不生效」，先按这三条排查，比读文档快。
:::
