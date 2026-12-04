# Nginx 部署运维手册

> 版本：v1.0
> 适用版本：Nginx 1.20+ / OpenResty
> 适用平台：Linux（CentOS 7/8、Ubuntu 18.04+、Debian 10+）、Docker
> 维护人：SRE / 运维团队
> 更新周期：每季度 review 一次

本手册面向运维与 DevOps 工程师，覆盖 Nginx 的**安装部署、核心配置、反向代理与负载均衡、安全加固、性能调优、日志与监控、故障排查、高可用与容器化、备份与变更管理**等线上运维场景。学习性指令解析请参见官方文档，本手册重点放在"生产上怎么用、怎么调、怎么救火"。

---

## 目录

1. [架构与进程模型](#1-架构与进程模型)
2. [安装部署](#2-安装部署)
3. [配置文件结构与关键指令](#3-配置文件结构与关键指令)
4. [反向代理与上游服务](#4-反向代理与上游服务)
5. [负载均衡策略](#5-负载均衡策略)
6. [SSL/TLS 配置与证书管理](#6-ssltls-配置与证书管理)
7. [静态资源与缓存](#7-静态资源与缓存)
8. [日志规范](#8-日志规范)
9. [安全加固](#9-安全加固)
10. [性能调优](#10-性能调优)
11. [常用运维操作](#11-常用运维操作)
12. [监控与告警](#12-监控与告警)
13. [故障排查手册](#13-故障排查手册)
14. [高可用部署](#14-高可用部署)
15. [Docker 容器化部署](#15-docker-容器化部署)
16. [变更管理与回滚](#16-变更管理与回滚)
17. [附录：常用速查表](#17-附录常用速查表)

---

## 1. 架构与进程模型

Nginx 采用 **master-worker** 模型：

- **master 进程**：1 个，root 启动。负责读配置、持有 listen socket、fork 管理 worker、响应 `HUP`/`QUIT` 等信号、热加载配置。
- **worker 进程**：N 个，`nobody`/`nginx` 用户运行。负责实际的连接收发、事件处理。
- **缓存进程 / stream 进程**（可选）：用于 proxy_cache、TLS 会话、stream 四层代理等。

理解模型有助于排障：

| 现象 | 通常定位 |
|---|---|
| `nginx: configuration test failed` | master 未 reload，配置语法/路径问题 |
| worker 数 ≠ CPU 核数 | 显式 `worker_processes N` 或 `auto` 未按预期生效 |
| master 是 root、worker 是 nobody | 权限问题：worker 读写非属主文件会 `Permission denied` |
| 连接数爆 | 单 worker 连接数上限 → 看 `worker_connections` |

> **运维建议**：生产 `worker_processes auto;`，按核数翻倍设置 `worker_connections 4096~8192`，开启 `multi_accept on;`（epoll 场景下减少 epoll_wait 开销）。

---

## 2. 安装部署

### 2.1 包管理器安装（推荐生产）

**Ubuntu / Debian：**

```bash
sudo apt update
sudo apt install -y nginx curl
sudo systemctl enable nginx
sudo systemctl start nginx
systemctl status nginx
nginx -v
```

**CentOS / RHEL / Rocky / Alma：**

```bash
sudo dnf install -y nginx    # RHEL8+/CentOS Stream
# 或
sudo yum install -y nginx    # CentOS 7
sudo systemctl enable nginx
sudo systemctl start nginx
```

> 默认配置文件：`/etc/nginx/nginx.conf`
> 站点 conf 目录：`/etc/nginx/conf.d/`（被 `nginx.conf` 中 `include /etc/nginx/conf.d/*.conf;` 引入）
> 静态目录：`/var/www/html/`（Ubuntu/Debian）或 `/usr/share/nginx/html/`（RHEL）
> 日志：`/var/log/nginx/access.log`、`/var/log/nginx/error.log`

### 2.2 编译安装（需要额外模块时）

```bash
wget http://nginx.org/download/nginx-1.26.0.tar.gz
tar xzf nginx-1.26.0.tar.gz
cd nginx-1.26.0
./configure \
  --prefix=/opt/nginx \
  --sbin-path=/opt/nginx/sbin/nginx \
  --conf-path=/opt/nginx/conf/nginx.conf \
  --pid-path=/opt/nginx/logs/nginx.pid \
  --with-http_ssl_module \
  --with-http_v2_module \
  --with-http_realip_module \
  --with-stream \
  --with-stream_ssl_preread_module
make && sudo make install
```

### 2.3 Docker 快速部署

```bash
docker run -d --name nginx \
  -p 80:80 -p 443:443 \
  -v /opt/nginx/conf:/etc/nginx/conf \
  -v /opt/nginx/logs:/var/log/nginx \
  -v /opt/nginx/html:/usr/share/nginx/html \
  --restart=unless-stopped \
  nginx:1.26-alpine
```

---

## 3. 配置文件结构与关键指令

### 3.1 全局结构

`nginx.conf` 标准结构（**层级必须严格遵守**，否则 `nginx -t` 直接报错）：

```nginx
# ========= 主块（全局作用域）=========
user  nginx;                          # worker 运行用户
worker_processes  auto;               # worker 数量
worker_rlimit_nofile  65535;          # 单 worker 文件句柄上限
error_log  /var/log/nginx/error.log  warn;

events {
    worker_connections  4096;         # 单 worker 最大并发连接
    multi_accept  on;
    use epoll;                        # Linux 推荐
}

http {
    # ===== http 块内全局 =====
    include       /etc/nginx/mime.types;
    default_type  application/octet-stream;
    sendfile        on;
    tcp_nopush      on;
    tcp_nodelay     on;
    keepalive_timeout  65;
    server_tokens   off;              # 关闭版本暴露

    # ===== 访问日志格式（详见 §8）=====
    log_format  main  '$remote_addr - $remote_user [$time_local] '
                      '"$request" $status $body_bytes_sent '
                      '"$http_referer" "$http_user_agent" '
                      'rt=$request_time urt=$upstream_response_time';
    access_log  /var/log/nginx/access.log  main  buffer=64k flush=5s;

    # ===== 站点级配置（conf.d/*.conf 或 sites-enabled）=====
    include /etc/nginx/conf.d/*.conf;
}
```

### 3.2 作用域速查

| 指令 | main | events | http | server | location |
|---|---|---|---|---|---|
| `user` | ✅ |  |  |  |  |
| `worker_processes` | ✅ |  |  |  |  |
| `worker_connections` |  | ✅ |  |  |  |
| `keepalive_timeout` |  |  | ✅ | ✅ | ✅ |
| `proxy_pass` |  |  |  | ✅ | ✅ |
| `root` / `index` |  |  |  | ✅ | ✅ |
| `limit_req_zone` |  |  | ✅ |  |  |
| `limit_req` |  |  |  | ✅ | ✅ |

### 3.3 location 匹配优先级（**常考常错**）

按以下顺序尝试，**命中即停止**：

1. `=` 精确匹配
2. `^~` 前缀匹配（**最长**），命中后不再查 regex
3. `~` 与 `~*` 正则匹配（**配置顺序**优先）
4. 普通前缀匹配（最长）
5. `/` 兜底

**运维建议**：

- 用 `^~ /static/` 终结静态资源，避免被后面 regex 抢走
- 把 `~ \.php$` 等 regex 放前，前缀匹配放后
- 一个 location 内只写**一个** `proxy_pass`，多个会覆盖

---

## 4. 反向代理与上游服务

### 4.1 基础代理

```nginx
upstream backend {
    server 10.0.1.10:8080;
    server 10.0.1.11:8080;
    server 10.0.1.12:8080 backup;     # 备节点
    keepalive 32;                       # 上游长连接池
}

server {
    listen 80;
    server_name app.example.com;

    location / {
        proxy_pass http://backend;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_http_version 1.1;
        proxy_set_header Connection "";    # 启用上游 keepalive
        proxy_connect_timeout 3s;
        proxy_read_timeout  60s;
        proxy_send_timeout  60s;
        proxy_buffering       on;
        proxy_buffer_size     8k;
        proxy_buffers         8 8k;
    }

    location /healthz {
        proxy_pass http://backend;
        access_log off;
        # 健康检查接口单独处理，前端负载均衡器探测用
    }
}
```

### 4.2 关键代理参数

| 指令 | 说明 | 推荐值 |
|---|---|---|
| `proxy_connect_timeout` | 建立到上游 TCP 连接超时 | `3s` |
| `proxy_read_timeout` | 读上游超时（含 WebSocket 长连） | 普通 `60s`，WS `3600s` |
| `proxy_send_timeout` | 写上游超时 | `60s` |
| `proxy_next_upstream` | 失败重试策略 | `error timeout http_500 http_502 http_503 http_504` |
| `proxy_next_upstream_tries` | 最多重试 N 个 upstream | `2` |
| `proxy_next_upstream_timeout` | 重试窗口 | `10s` |
| `proxy_buffering` | 是否缓冲上游响应 | `on`（API/`stream` 接口改 `off`） |
| `proxy_request_buffering` | 是否缓冲客户端请求体 | 大文件上传 `off` |

> **WebSocket** 场景必须：`proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade";`，并把 `proxy_read_timeout` 调大。

### 4.3 真实 IP 透传（多层代理）

Nginx 默认拿不到真实客户端 IP。配合 `realip` 模块：

```nginx
http {
    # 可信代理 CIDR，从外网 LB 透传过来
    set_real_ip_from   10.0.0.0/8;
    real_ip_header     X-Forwarded-For;
    real_ip_recursive  on;
}
```

> 注意：只在**最内层** Nginx 开启 `set_real_ip_from`，且只信任 LB 网段，否则 XFF 可被伪造。

---

## 5. 负载均衡策略

Nginx 原生支持以下策略（写在 `upstream` 块内）：

| 策略 | 语法 | 适用 |
|---|---|---|
| 加权轮询（默认） | `server A weight=5;` | 通用，硬件异构场景 |
| 轮询 | 等权 `weight` | 同构节点 |
| 最少连接 | `least_conn;` | 长连接、请求耗时差异大 |
| 源地址哈希 | `ip_hash;` | 需会话保持（不兼容一致性哈希） |
| 一致性哈希 | `hash $cookie_sid consistent;` | 缓存命中率优先 |
| 加权响应时间 | `fair`（需第三方模块） | 追求低延迟 |

**健康检查（被动）**：

Nginx 内核对 `proxy_next_upstream` 命中的节点在 `fail_timeout` 窗口内自动屏蔽：

```nginx
upstream backend {
    server 10.0.1.10:8080 max_fails=3 fail_timeout=30s;
    server 10.0.1.11:8080 max_fails=3 fail_timeout=30s;
    keepalive 32;
}
```

**主动健康检查**：需 `nginx_upstream_check_module`（第三方）或外部 LB。生产建议用 **外部 LB + Nginx** 双层，或上 **HAProxy / Caddy / Traefik**。

**运维经验**：

- `weight` 用整数；节点异构时按 CPU 比给
- `keepalive` 必须配合 `proxy_set_header Connection "";` 才有意义
- `ip_hash` 不兼容节点扩缩容（节点变化会导致会话漂移），谨慎使用
- 上游挂掉时 `least_conn` 自动避开；`round_robin` 必须依赖 `proxy_next_upstream`

---

## 6. SSL/TLS 配置与证书管理

### 6.1 推荐 TLS 1.2/1.3 配置（基于 Mozilla Intermediate）

```nginx
server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name app.example.com;

    ssl_certificate     /etc/nginx/certs/app.example.com.pem;
    ssl_certificate_key /etc/nginx/certs/app.example.com.key;

    # 仅启用强协议
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305;
    ssl_prefer_server_ciphers off;

    # 会话缓存
    ssl_session_cache    shared:SSL:10m;
    ssl_session_timeout  1d;
    ssl_session_tickets  off;   # 前向安全考虑

    # HSTS（确认全站 HTTPS 后再开启）
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header Content-Security-Policy "default-src 'self'" always;
    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options SAMEORIGIN always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;

    # OCSP Stapling
    ssl_stapling on;
    ssl_stapling_verify on;
    resolver 8.8.8.8 1.1.1.1 valid=300s;
    resolver_timeout 5s;

    location / {
        proxy_pass http://backend;
        # ... 见 §4
    }
}

# HTTP → HTTPS 强制跳转
server {
    listen 80;
    server_name app.example.com;
    return 301 https://$host$request_uri;
}
```

### 6.2 证书管理

| 场景 | 工具 | 命令 |
|---|---|---|
| Let's Encrypt | certbot | `certbot --nginx -d app.example.com` |
| 自签（内部） | openssl | `openssl req -x509 -newkey rsa:4096 -keyout k.key -out c.pem -days 3650 -nodes` |
| 证书合并 | cat | `cat fullchain.pem privkey.pem > bundle.pem` |

**监控证书到期**：

```bash
# 列出所有证书剩余天数
openssl x509 -checkend 259200 -noout -in /etc/nginx/certs/app.example.com.pem \
  && echo "OK" || echo "EXPIRING SOON"
```

接入 Prometheus 的 `blackbox_exporter` 做 TLS 探测更稳。

**运维红线**：

- 证书续期后必须 `nginx -t && nginx -s reload`，否则仍用旧证书
- `ssl_stapling` 失败常见原因是证书 CA 链不完整 → 用 `fullchain.pem`
- 同一 `server_name` 不要重复定义 HTTPS 与 HTTP 两套证书（容易加载错）

---

## 7. 静态资源与缓存

### 7.1 静态资源通用配置

```nginx
location ~* \.(?:css|js|gif|jpe?g|png|webp|svg|woff2?|ttf)$ {
    root /var/www/html;
    expires 30d;
    add_header Cache-Control "public, immutable";
    access_log off;
    try_files $uri =404;
    gzip_static on;                    # 命中预压缩 .gz
}
```

### 7.2 代理缓存（proxy_cache）

```nginx
http {
    proxy_cache_path /var/cache/nginx levels=1:2
                    keys_zone=api_cache:10m
                    max_size=1g
                    inactive=7d
                    use_temp_path=off;
}

server {
    location /api/ {
        proxy_pass http://backend;
        proxy_cache api_cache;
        proxy_cache_key "$scheme$request_method$host$request_uri";
        proxy_cache_valid 200 302 10m;
        proxy_cache_valid 404      1m;
        proxy_cache_use_stale error timeout updating;
        add_header X-Cache $upstream_cache_status;
    }
}
```

**运维要点**：

- 缓存目录 inode 消耗大，**独立挂载磁盘**并纳入 `df -i` 监控
- 用 `proxy_cache_use_stale` 在上游抖动时兜底
- 用 `X-Cache: HIT/MISS/STALE` 观察命中率
- 缓存失效可写自定义 location + `proxy_cache_method` 调用 `PURGE`，需第三方模块或脚本

---

## 8. 日志规范

### 8.1 推荐 log_format

```nginx
log_format main '
    $remote_addr - $remote_user [$time_local] '
    '"$request" $status $body_bytes_sent '
    '"$http_referer" "$http_user_agent" '
    'rt=$request_time urt=$upstream_response_time '
    'uct=$upstream_connect_time '
    'ua="$http_user_agent" '
    'up="$upstream_addr" '
    'bytes_in=$request_length';
```

关键字段：

| 字段 | 含义 |
|---|---|
| `rt` ($request_time) | 从读请求头到响应完成的总时长 |
| `urt` ($upstream_response_time) | 上游响应时间 |
| `uct` ($upstream_connect_time) | 上游 TCP 建连时间 |
| `body_bytes_sent` | 响应体字节 |
| `status` | 状态码 |

### 8.2 异步缓冲写入

高 QPS 下避免日志 I/O 抖动：

```nginx
access_log /var/log/nginx/access.log main buffer=256k flush=5s gzip;
error_log  /var/log/nginx/error.log warn buffer=32k;
```

### 8.3 日志切割

接入 **logrotate**（默认 `/etc/logrotate.d/nginx` 已自带）：

```
/var/log/nginx/*.log {
    daily
    missingok
    rotate 30
    compress
    delaycompress
    notifempty
    create 0640 nginx adm
    sharedscripts
    postrotate
        [ -f /var/run/nginx.pid ] && kill -USR1 $(cat /var/run/nginx.pid)
    endscript
}
```

`USR1` 信号会让 master 重新打开日志文件，**不中断服务**。

### 8.4 日志投递

- 本地 → **Filebeat / Fluent Bit** → Kafka / ES
- 或 **rsyslog + imfile** → syslog
- 实时排障：`tail -F /var/log/nginx/{access,error}.log`

---

## 9. 安全加固

### 9.1 全局最小权限

```nginx
user nginx;                              # 不要 root
worker_rlimit_nofile 65535;
```

系统层：

```bash
# 内核
echo 'net.core.somaxconn = 65535'          > /etc/sysctl.d/99-nginx.conf
echo 'net.ipv4.tcp_max_syn_backlog = 65535' >> /etc/sysctl.d/99-nginx.conf
echo 'fs.file-max = 2097152'               >> /etc/sysctl.d/99-nginx.conf
sysctl -p /etc/sysctl.d/99-nginx.conf

# 文件句柄
ulimit -n 65535
```

### 9.2 关闭敏感暴露

```nginx
server_tokens off;            # 不暴露 nginx 版本
```

### 9.3 限流（**生产必备**）

**限连接数**：

```nginx
http {
    limit_conn_zone $binary_remote_addr zone=conn_per_ip:10m;
}
server {
    limit_conn conn_per_ip 20;
    limit_conn_status 429;
}
```

**限速率（漏桶）**：

```nginx
http {
    limit_req_zone $binary_remote_addr zone=api:10m rate=20r/s;
}
location /api/ {
    limit_req zone=api burst=50 nodelay;
    limit_req_status 429;
}
```

**白名单豁免**（内网监控、健康检查）：

```nginx
geo $limit {
    default 1;
    10.0.0.0/8 0;
    172.16.0.0/12 0;
}
map $limit $limit_req_key {
    0 "";
    1 $binary_remote_addr;
}
limit_req_zone $limit_req_key zone=api:10m rate=20r/s;
```

### 9.4 请求体 / 客户端防护

```nginx
client_max_body_size 20m;          # 防大文件
client_body_timeout  10s;
client_header_timeout 10s;
client_header_buffer_size 1k;
large_client_header_buffers 4 8k;
```

### 9.5 访问控制

- 管理后台：`allow 10.0.0.0/8; deny all;`
- 用 **IP 黑名单 + 403 静态页** 屏蔽扫描器
- 开启 **慢连接**防护：`reset_timedout_connection on;`

### 9.6 防 DDoS（基础层）

Nginx 本身**不能扛大流量 DDoS**，但能兜底：

- 限速 + 限连接（§9.3）
- `limit_req` 防爆破登录
- 接 **Cloudflare / 高防 / 云厂商 WAF** 在前
- 异常 UA / 空 UA 直接 444（nginx 私有状态码，直接断连不记日志）

```nginx
if ($http_user_agent ~* "badbot") { return 444; }
```

---

## 10. 性能调优

### 10.1 通用调优清单

```nginx
user  nginx;
worker_processes  auto;
worker_rlimit_nofile 65535;
worker_cpu_affinity  auto;          # 多核绑核

events {
    worker_connections  8192;
    multi_accept  on;
    use epoll;
}

http {
    sendfile          on;
    tcp_nopush        on;
    tcp_nodelay       on;
    keepalive_timeout 65;
    keepalive_requests 1000;        # 长连接下复用请求数
    reset_timedout_connection on;
    output_buffers    2 1m;
    postpone_output   1460;
}
```

### 10.2 关键调优指标

| 指标 | 命令 / 工具 | 健康阈值 |
|---|---|---|
| 连接数 | `ss -s` | 远低于 `worker_connections × workers` |
| 时间等待队列 | `ss -lnt \| grep :80` | `Recv-Q` 长期 > 0 说明 accept 跟不上 |
| 文件句柄 | `lsof -p $(pidof nginx) \| wc -l` | < 系统上限 80% |
| QPS | `stap` / Prometheus `nginx_vts` | 看 P99 < SLA |
| 上游 RT | 日志 `urt` | P99 看业务 |

### 10.3 常见瓶颈定位

| 现象 | 排查方向 |
|---|---|
| CPU 高、网络不高 | worker 数过少 / `worker_cpu_affinity` 缺失 |
| `Recv-Q` 持续涨 | `worker_connections` 过小 / epoll 事件耗尽 |
| 上游慢导致前端慢 | 加 `keepalive` 到 upstream，开 `proxy_http_version 1.1` |
| 内存增长 | 检查 `proxy_cache` 是否漏设 `max_size`、缓存目录是否被刷 |
| 延迟毛刺 | 看 `error.log` 是否频繁 `upstream timed out`，考虑加 `proxy_next_upstream` |

---

## 11. 常用运维操作

### 11.1 启停与信号

```bash
# 启动
sudo systemctl start nginx

# 停止（平滑：等现有请求处理完）
sudo systemctl stop nginx

# 重新加载配置（不中断连接）
sudo nginx -t && sudo systemctl reload nginx
# 等价信号
kill -HUP $(cat /run/nginx.pid)

# 查看进程
ps -ef | grep nginx

# 查看 master pid
cat /run/nginx.pid
```

**信号语义**：

| 信号 | 作用 |
|---|---|
| `HUP` | 重新加载配置 |
| `QUIT` | 优雅关闭 |
| `TERM` | 立即关闭 |
| `USR1` | 重开日志文件（配合 logrotate） |
| `USR2` | 升级 binary：fork 新 master |
| `WINCH` | 平滑关闭旧 worker（配合 USR2） |

### 11.2 配置检查与热升级

```bash
# 语法检查
sudo nginx -t -c /etc/nginx/nginx.conf

# 显示完整生效配置（调试用）
sudo nginx -T -c /etc/nginx/nginx.conf

# 查看监听端口
sudo ss -lntp | grep nginx

# 查看 nginx 编译参数
nginx -V 2>&1
```

**热升级**（binary 升级，不中断服务）：

```bash
# 1. 备份旧 binary
mv /usr/sbin/nginx /usr/sbin/nginx.old

# 2. 放置新 binary
cp /opt/nginx-1.26/sbin/nginx /usr/sbin/nginx
chmod 755 /usr/sbin/nginx

# 3. 让旧 master fork 新 master
kill -USR2 $(cat /run/nginx.pid)

# 4. 观察新 worker 接管
ps -ef | grep nginx

# 5. 平滑停止旧 worker
kill -WINCH $(cat /run/nginx.old.pid)

# 6. 若稳定，关闭旧 master
kill -QUIT $(cat /run/nginx.old.pid)
```

### 11.3 域名/配置变更 SOP

1. 在 git 仓库修改 conf
2. 同步到服务器（rsync / Ansible / 配置中心）
3. `sudo nginx -t` —— 必须通过
4. `sudo systemctl reload nginx`
5. 观察 5 分钟 `access.log` 与 `error.log`
6. 异常即回滚（见 §16）

---

## 12. 监控与告警

### 12.1 Stubby Vhost Status（**推荐**）

启用 `nginx-stub-status` 编译参数后：

```nginx
server {
    listen 127.0.0.1:8090;
    server_status on;
    location /stub_status { stub_status; }
}
```

输出样例：

```
Active connections: 234
server accepts handled requests
 1234567 1234567 2468123
 Reading: 12 Writing: 45 Waiting: 23
```

### 12.2 Nginx VTS（**强烈推荐生产**）

提供每个 vhost 维度的 metrics：QPS、RT 分位、状态码、连接数等，直接对接 Prometheus。

配置示例：

```nginx
http {
    vhost_traffic_status_filter;
    server {
        listen 127.0.0.1:8080;
        vhost_traffic_status_dump /tmp/vts.dump;
        location /status { vhost_traffic_status; }
        location /current { vhost_traffic_status; }
        location /clear { vhost_traffic_status; }
    }
}
```

### 12.3 Prometheus 接入

`nginx-prometheus-exporter` 抓取 `/stub_status` 与 VTS 接口：

```yaml
- job_name: nginx
  static_configs:
    - targets: ['localhost:9113']
```

### 12.4 必监控指标 & 告警阈值

| 指标 | 来源 | 告警阈值 |
|---|---|---|
| `Active connections` | stub_status | > 单机 70% 上限 |
| `Reading/Writing` | stub_status | 持续 > 100 |
| 5xx 比例 | access_log + VTS | > 1% 持续 5min |
| P99 RT | VTS | > 业务 SLO |
| `error.log` 速率 | Filebeat | > 10 行/s |
| 证书到期 | blackbox | < 14 天 |
| `worker_connections` 使用率 | VTS | > 80% |

---

## 13. 故障排查手册

### 13.1 速查：常见错误码

| 错误 | 含义 | 排查 |
|---|---|---|
| `499` | 客户端主动断开 | 多为慢接口或 CDN 截断 |
| `502` | 上游不可达 | 上游进程挂 / `proxy_pass` 地址错 |
| `503` | 限流命中 / 上游拒 | 看 `limit_req` 与 `proxy_next_upstream` |
| `504` | 上游超时 | `proxy_read_timeout` 太短或上游慢 |
| `413` | 请求体超限 | `client_max_body_size` |
| `414` | URI/头过长 | `large_client_header_buffers` |
| `429` | 限速 | 客户端或 WAF |
| `444` | nginx 私有：直接断 | 自定义拦截 |
| `403` | 权限拒绝 | `allow/deny` 或 worker 用户文件权限 |
| `404` | 找不到 | `root` 路径 / `try_files` |
| `500` | 上游 500 | 直接查上游应用日志 |
| `508` | 循环重定向 | `proxy_redirect` 配置错 |

### 13.2 常用排障命令

```bash
# 实时访问
tail -F /var/log/nginx/{access,error}.log

# 看监听
sudo ss -lntp | grep nginx

# 看 upstream 连接
sudo ss -ntp | grep -E ":(8080|8081)"

# 测试单条 location（用 curl 命中不同 location）
curl -v http://127.0.0.1/api/foo

# 看某 worker 的 fd
sudo lsof -p <worker_pid>

# 实时 top（基于 /proc）
watch -n 1 "ps -o pid,pcpu,pmem,cmd -C nginx"

# 模拟压测（自研小工具）
ab -n 10000 -c 100 http://127.0.0.1/
```

### 13.3 经典故障场景

**场景 1：突然大量 502**

排查链：
1. `tail -F error.log` 找具体上游地址
2. `ss -lntp | grep :8080` 看上游端口是否还有 LISTEN
3. 上游 `systemctl status` / 健康检查
4. 检查 `proxy_next_upstream` 是否吞掉了重试
5. 看 Nginx 的 `keepalive` 池是否耗尽（上游短连接场景）

**场景 2：偶发 499**

- 多为前端等待超过 keepalive / 浏览器超时
- 看 RT 分布（VTS P99）
- 检查 `proxy_read_timeout` 是否过短
- 大接口考虑 `proxy_buffering off` + SSE/流式

**场景 3：内存缓慢上涨**

- `top` 看哪个 worker 涨
- 大概率 `proxy_cache` 目录 inode 撑爆或 `proxy_buffers` 配错
- 用 `stap` 或 BCC 工具看 file cache
- 兜底：滚动 reload 释放

**场景 4：reload 不生效**

- `nginx -t` 必须**先通过**才会 reload
- 检查 `include` 是否真的引入了新 conf
- 检查 `sites-enabled` 软链是否断裂
- 用 `nginx -T` 看实际生效配置

---

## 14. 高可用部署

### 14.1 单机 + Keepalived VIP

```
LB-1 (master)   192.168.1.10
LB-2 (backup)   192.168.1.11
VIP:            192.168.1.100

两台都跑 nginx，Keepalived 切 VIP
```

`/etc/keepalived/keepalived.conf`：

```conf
vrrp_instance VI_1 {
    state MASTER            # 备机改 BACKUP
    interface eth0
    virtual_router_id 51
    priority 100             # 备机 90
    advert_int 1
    authentication {
        auth_type PASS
        auth_pass SECRET
    }
    virtual_ipaddress {
        192.168.1.100/24
    }
    track_script {
        chk_nginx
    }
}
script chk_nginx {
    script "/usr/local/bin/check_nginx.sh"
    interval 2s
    weight 20
}
```

`/usr/local/bin/check_nginx.sh`：

```bash
#!/bin/bash
if ! systemctl is-active --quiet nginx; then
    exit 1
fi
if ! curl -sf -o /dev/null http://127.0.0.1/healthz; then
    exit 1
fi
```

### 14.2 跨机房：Anycast / DNS 轮询 / 云 LB

- 跨可用区：用云厂商 SLB / ALB 在前，Nginx 只做反向代理
- 全球：DNS 轮询 + Anycast（需 BGP）
- **Nginx 集群**：用 etcd / Consul 做 upstream 动态发现（`nginx-plus` 支持 `resolver` + `proxy_pass` 变量）

### 14.3 Nginx Plus 商业特性（可选）

- 主动健康检查
- `resolver` 动态解析 upstream
- 高级 VTS 监控
- API 网关能力

---

## 15. Docker 容器化部署

### 15.1 基础镜像

```dockerfile
FROM nginx:1.26-alpine

RUN apk add --no-cache curl

COPY conf/nginx.conf      /etc/nginx/nginx.conf
COPY conf/conf.d/         /etc/nginx/conf.d/
COPY html/                /usr/share/nginx/html/

EXPOSE 80 443
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD curl -fs http://127.0.0.1/healthz || exit 1
```

### 15.2 挂载与卷

```yaml
services:
  nginx:
    image: nginx:1.26-alpine
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./conf/nginx.conf:/etc/nginx/nginx.conf:ro
      - ./conf/conf.d:/etc/nginx/conf.d:ro
      - ./certs:/etc/nginx/certs:ro
      - nginx_logs:/var/log/nginx
    depends_on:
      - app
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "5"
volumes:
  nginx_logs:
```

### 15.3 容器化运维要点

- **配置热更**：改 conf 后 `docker exec nginx nginx -s reload`
- **日志**：必须挂出 `nginx_logs` 卷，否则容器删除即丢
- **证书**：卷挂载 + certbot 在独立容器续期
- **健康检查**：`/healthz` 由 Nginx 返回，**不要**让上游健康检查走 80 端口
- **资源限制**：`docker run --cpus=2 --memory=512m ...`
- **网络**：upstream 用 service 名（如 `http://app:8080`），别硬编码 IP

### 15.4 Docker 网络陷阱

- bridge 网络下 upstream 写 IP 会**断链**（容器重建 IP 变）
- 必须用 **service 名**（compose 解析）或 `external` 网络
- `keepalive` 在容器场景要配 `resolver 127.0.0.11 valid=30s;` 才能动态解析

---

## 16. 变更管理与回滚

### 16.1 配置即代码（**强制**）

- 所有 conf 进 git，禁止手改服务器
- 标签 / 分支对应环境：`prod`、`staging`、`dev`
- PR 必须 review + `nginx -t` CI 校验

```yaml
# .gitlab-ci.yml 示例
nginx-conf-check:
  stage: test
  image: nginx:1.26-alpine
  script:
    - nginx -t -c /etc/nginx/nginx.conf
```

### 16.2 发布流程

```
git branch → PR → CI (nginx -t + lint) → merge → 部署流水线
  → rsync 到 staging → 验证 → rsync 到 prod → reload → 监控 5min
```

### 16.3 回滚策略

**原则：任何 reload 前必须留上一版**

```bash
# 自动备份
cp /etc/nginx/nginx.conf /etc/nginx/nginx.conf.bak.$(date +%Y%m%d%H%M)
# reload
sudo nginx -t && sudo systemctl reload nginx

# 回滚
sudo cp /etc/nginx/nginx.conf.bak.<timestamp> /etc/nginx/nginx.conf
sudo nginx -t && sudo systemctl reload nginx
```

> **自动化**：用 Ansible / Fabric 把备份 + reload + 回滚脚本化，**禁止手工 cp + reload**。

### 16.4 灰度发布

- 用 **DNS 灰度**：5% 流量到新 conf
- 或 **上游 weight 灰度**：新服务 weight=1，老服务 weight=10
- 监控 1h 无 5xx 后全量

### 16.5 变更红线

1. ❌ 生产直接 `vi` 改 conf
2. ❌ 不备份就 reload
3. ❌ 同一时间改多个环境
4. ❌ 大版本升级不先在 staging 验证
5. ❌ 没监控就上线
6. ✅ 任何变更必须有：备份、验证、回滚方案、监控告警

---

## 17. 附录：常用速查表

### 17.1 信号

| 信号 | 作用 | 命令 |
|---|---|---|
| `HUP` | 重载配置 | `kill -HUP <master_pid>` |
| `QUIT` | 优雅关闭 | `kill -QUIT <master_pid>` |
| `USR1` | 重开日志 | `kill -USR1 <master_pid>` |
| `USR2` | 升级 binary | `kill -USR2 <master_pid>` |
| `WINCH` | 平滑停旧 worker | `kill -WINCH <old_master_pid>` |

### 17.2 常用指令（生产高频）

| 指令 | 用途 |
|---|---|
| `proxy_pass` | 反向代理 |
| `proxy_set_header` | 透传头 |
| `proxy_next_upstream` | 失败重试 |
| `proxy_cache` | 上游缓存 |
| `limit_req` / `limit_conn` | 限流 |
| `client_max_body_size` | 限制请求体 |
| `return 301 https://...` | 强制 HTTPS |
| `rewrite ... last` | URL 重写 |
| `try_files` | 静态文件 fallback |
| `error_page` | 自定义错误页 |

### 17.3 状态码对照

| 状态 | 含义 | 常见原因 |
|---|---|---|
| 200 | OK | - |
| 301/302 | 跳转 | 配置/业务 |
| 400 | 坏请求 | URL 异常 |
| 403 | 禁止 | allow/deny |
| 404 | 不存在 | root/try_files |
| 405 | 方法不允许 | limit_except |
| 408 | 请求超时 | client_body_timeout |
| 413 | 请求体过大 | client_max_body_size |
| 414 | URI 过长 | large_client_header_buffers |
| 429 | 限速 | limit_req |
| 444 | nginx 私有 | 主动断连 |
| 499 | 客户端断开 | 多为超时 |
| 500 | 上游错 | 应用 bug |
| 502 | 上游不可达 | 进程挂 / 网络 |
| 503 | 限流/维护 | limit / 维护页 |
| 504 | 上游超时 | proxy_read_timeout |
| 508 | 循环重定向 | proxy_redirect |

### 17.4 调试工具

| 工具 | 用途 |
|---|---|
| `nginx -t` | 语法检查 |
| `nginx -T` | 看完整生效配置 |
| `curl -v` | 调试请求 |
| `ss -lntp` | 看监听 |
| `lsof` | 看文件句柄 |
| `ab` / `wrk` / `vegeta` | 压测 |
| `wireshark` / `tcpdump` | 抓包 |
| `bcc-tools` / `stap` | 内核级观测 |
| `prometheus + grafana` | 监控大盘 |

### 17.5 参考

- 官方文档：https://nginx.org/en/docs/
- Mozilla SSL 配置生成器：https://wiki.mozilla.org/Security/Server_Side_TLS
- nginx 安全 checklist：https://www.nginx.com/resources/guides/
- Nginx VTS：https://github.com/vkarpov15/nginx-prometheus-exporter

---

## 变更记录

| 日期 | 版本 | 变更 | 作者 |
|---|---|---|---|
| 2026-12-04 | 1.0 | 初版 | SRE |
