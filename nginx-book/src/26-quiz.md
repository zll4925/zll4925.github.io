<!-- part: 第七部分　收尾：实验、自测与速查 -->
# 第 26 章　四十道自测题

答错的题，回到对应章节重读。括号里是章节号。

## 26.1 基础（1–10）

**1.** `worker_processes` 应该设成多少？（1）

A. 越大越好　B. 等于 CPU 核数　C. 固定 4　D. 等于并发数

> **B**。一个 worker 是单线程，同一时刻只能用一个核。多开只会增加上下文切换和内存。

**2.** `worker_connections 1024` 的纯反向代理场景，每个 worker 大约能承载多少并发请求？（4）

A. 1024　B. 512　C. 2048　D. 取决于响应时间

> **B**。每个请求占两个连接（客户端 + 上游），所以约 512。真正的 QPS 还取决于响应时间。

**3.** 下面哪条指令写在 `location` 里会报错？（2）

A. `proxy_pass`　B. `worker_connections`　C. `limit_req`　D. `add_header`

> **B**。`worker_connections` 只能在 `events` 块里。

**4.** `http` 块里有 `gzip_types text/css application/json;`，某个 `location` 里写了
`gzip_types application/json;`，这个 location 会压缩 CSS 吗？（2）

A. 会，继承父级　B. 不会，整体替换　C. 取决于响应类型　D. 取决于 gzip 是否开启

> **B**。`gzip_types` 是数组型指令，子块出现就整体替换。

**5.** 一个请求进来，Nginx 最先执行哪个阶段？（3）

A. ACCESS　B. POST_READ　C. FIND_CONFIG　D. SERVER_REWRITE

> **B**。`realip` 模块在 POST_READ 修改 `$remote_addr`，所以后续阶段拿到的都是真实 IP。

**6.** `return 200 "ok";` 和 `auth_basic` 写在同一个 location 里，会发生什么？（3）

A. 先鉴权再返回　B. 先返回，鉴权不执行　C. 报错　D. 随机

> **B**。`return` 在 REWRITE 阶段（④）结束请求，`auth_basic` 在 ACCESS 阶段（⑦）。

**7.** `location /api` 会匹配 `/apix` 吗？（5）

A. 会　B. 不会　C. 只在没有其他 location 时　D. 取决于大小写

> **A**。前缀匹配不要求后面是 `/`。要精确到路径段，写 `location /api/`。

**8.** `$uri` 和 `$request_uri` 的区别是什么？（2）

A. 没有区别　B. `$uri` 经过 rewrite 和规范化，`$request_uri` 是原始串
C. `$uri` 含参数　D. `$request_uri` 已解码

> **B**。`$request_uri` 是请求行里的原始串（含参数、未解码）；`$uri` 是 rewrite 之后的、已规范化的路径。

**9.** 下面哪个不是 `rewrite` 的合法 flag？（3）

A. `last`　B. `break`　C. `redirect`　D. `next`

> **D**。合法的是 `last`、`break`、`redirect`、`permanent`。

**10.** 一次请求最多允许几次内部跳转？（3）

A. 5　B. 10　C. 20　D. 无限

> **B**。超过 10 次返回 500，error.log 里写 `rewrite or internal redirection cycle`。

## 26.2 配置与转发（11–20）

**11.** `location /api/ { proxy_pass http://backend; }`，请求 `/api/users` 转发到哪？（6）

A. `/users`　B. `/api/users`　C. `/backend/api/users`　D. `/`

> **B**。`proxy_pass` 没有 URI，原样透传。

**12.** 同上，但 `proxy_pass http://backend/;`，转发到哪？（6）

A. `/users`　B. `/api/users`　C. `//users`　D. `/backend/users`

> **A**。有 URI（就是一个 `/`），把 location 前缀 `/api/` 替换成 `/`。

**13.** `location /api` + `proxy_pass http://backend/;`，请求 `/api/users` 转发到哪？（6）

A. `/users`　B. `//users`　C. `/api/users`　D. `/api//users`

> **B**。location 少尾斜杠，剩余部分以 `/` 开头，再拼上 `proxy_pass` 的 `/`。

**14.** 上游拿到的 `Host` 头默认是什么？（7）

A. 客户端请求的域名　B. `proxy_pass` 里的主机名　C. 空　D. Nginx 的 IP

> **B**。默认 `proxy_set_header Host $proxy_host;`，所以是 `backend` 或 `10.0.0.1:8080`。

**15.** `$proxy_add_x_forwarded_for` 展开成什么？（7）

A. `$remote_addr`　B. `$http_x_forwarded_for, $remote_addr`
C. `$remote_addr, $http_x_forwarded_for`　D. 覆盖原值

> **B**。原有的 XFF 在前，本次的 `$remote_addr` 追加在后。

**16.** `proxy_read_timeout 60s` 限制的是什么？（8）

A. 整个请求的总时长　B. 两次读操作之间的最大间隔
C. 上游处理的时间　D. 客户端读取的时间

> **B**。只要数据持续流动（每 59 秒来一个字节），就永远不会超时。

**17.** 默认的 `proxy_next_upstream` 包含哪些条件？（8）

A. `error timeout http_502 http_503`　B. `error timeout`
C. 所有 5xx　D. `off`

> **B**。默认不重试任何 5xx，上游返回 502 会直接透给客户端。

**18.** `hash $key consistent` 在 3 台扩到 4 台时，理论上迁移多少？（9）

A. 75%　B. 50%　C. 25%　D. 0%

> **C**。一致性哈希的迁移量约 `1/(N+1)`。但实测方差很大（见第 25 章实验四）。

**19.** `proxy_cache_key` 的默认值是什么？（10）

A. `$request_uri`　B. `$scheme$proxy_host$request_uri`
C. `$host$request_uri`　D. `$uri`

> **B**。注意它用的是 `$proxy_host` 而不是 `$host`，多域名场景会串数据。

**20.** 上游响应带 `Set-Cookie` 时，Nginx 默认会缓存吗？（10）

A. 会　B. 不会　C. 只缓存静态资源　D. 取决于 `proxy_cache_valid`

> **B**。`Set-Cookie` 在默认的「不缓存」头列表里。要缓存必须 `proxy_ignore_headers Set-Cookie`。

## 26.3 性能与安全（21–30）

**21.** `proxy_buffering off` 的直接后果是什么？（16）

A. 响应更快　B. 慢客户端会占用上游连接　C. 内存占用降低　D. 缓存失效

> **B**。Nginx 边读上游边写客户端，客户端慢，上游连接就一直被占着。

**22.** `sendfile on` 省掉了什么？（16）

A. 磁盘读取　B. 两次 CPU 拷贝　C. 网络传输　D. 页缓存

> **B**。数据从页缓存直接到 socket 缓冲区，不经过用户态。

**23.** `gzip_types` 的默认值是什么？（16）

A. 所有文本类型　B. 只有 `text/html`　C. 空　D. `text/*`

> **B**。所以 `application/json` 不在默认列表里——这是「API 响应没压缩」的常见原因。

**24.** `access_log` 的 `buffer=32k flush=5s` 意味着什么？（17）

A. 每条日志立即写盘　B. 最多丢 5 秒日志　C. 日志不落盘　D. 每 5 秒轮转一次

> **B**。日志先攒在内存，攒满 32KB 或 5 秒后写盘。崩溃时最多丢 5 秒。

**25.** 切割日志应该用什么信号？（17）

A. `HUP`　B. `USR1`　C. `USR2`　D. `WINCH`

> **B**。`USR1` 让 Nginx 重新打开日志文件。`HUP` 是 reload，`USR2` 是升级二进制。

**26.** `alias /data/assets;`（末尾无斜杠）配 `location /static/`，请求 `/static/app.js` 会找哪个文件？（18）

A. `/data/assets/app.js`　B. `/data/assetsapp.js`
C. `/data/assets/static/app.js`　D. `/data/static/app.js`

> **B**。替换后剩余部分直接拼上去，中间没有斜杠。`alias` 的斜杠要和 location 成对。

**27.** `ssl_session_cache shared:SSL:10m` 大约能存多少个会话？（11）

A. 1000　B. 4000　C. 40000　D. 400000

> **C**。官方估算 1MB ≈ 4000 个会话，10MB ≈ 4 万。

**28.** TLS 1.3 的 0-RTT 有什么风险？（11）

A. 性能下降　B. 重放攻击　C. 证书失效　D. 不支持 HTTP/2

> **B**。0-RTT 数据在第一个包里就发了，服务器没有 nonce 防重放。只对幂等请求开。

**29.** HTTP/2 的多路复用解决了什么，没解决什么？（12）

A. 解决了 TCP 层队头阻塞　B. 解决了应用层队头阻塞，没解决 TCP 层
C. 都解决了　D. 都没解决

> **B**。所有流跑在一条 TCP 连接上，一个包丢了仍然阻塞全部流。这是 HTTP/3 的动机。

**30.** `limit_req zone=x burst=5 nodelay;` 相比不带 `nodelay`，通过量会变吗？（13）

A. 变多　B. 变少　C. 不变　D. 取决于 rate

> **C**。`nodelay` 只改变「突发请求是等待还是立即被处理」，不改变接受数量。

## 26.4 运维与排障（31–40）

**31.** 502 且 error.log 是 `connect() failed (111: Connection refused)`，最可能是什么？（23）

A. 上游返回 502　B. 上游没在监听那个端口　C. 响应头太大　D. 超时

> **B**。`Connection refused` 是 TCP 层被拒绝，通常是端口没开或只监听了 127.0.0.1。

**32.** 504 是谁返回的？（8）

A. 上游　B. Nginx　C. 客户端　D. 负载均衡器

> **B**。Nginx 等上游超时后自己生成的响应。

**33.** 499 意味着什么？（23）

A. 请求格式错误　B. 客户端在响应前断开　C. 被限流　D. 证书错误

> **B**。Nginx 自定义的状态码。499 高说明上游响应时间超过了客户端的耐心。

**34.** `upstream sent too big header` 该调哪个参数？（16）

A. `client_max_body_size`　B. `proxy_buffer_size`
C. `large_client_header_buffers`　D. `proxy_buffers`

> **B**。这是**响应头**太大（Cookie 多、JWT 大）。`large_client_header_buffers` 管的是请求头。

**35.** `reload` 会断开已经建立的连接吗？（19）

A. 会　B. 不会，旧 worker 处理完才退出
C. 只断 keepalive　D. 取决于配置

> **B**。旧 worker 停止 accept 新连接，但在途请求会处理完。长连接会导致旧 worker 长时间不退出。

**36.** `worker_shutdown_timeout 30s;` 的作用是什么？（19）

A. 客户端连接超时　B. 旧 worker 最多等 30 秒就强制退出
C. 上游超时　D. 日志刷新间隔

> **B**。超时后被强制关闭的连接会中断。

**37.** Nginx 什么时候解析 `upstream` 里的域名？（20）

A. 每次请求　B. 启动时一次　C. 每分钟　D. DNS TTL 到期时

> **B**。启动时解析一次，之后不再更新。除非用变量 + `resolver`，或者 `reload`。

**38.** `no live upstreams` 是什么意思？（23）

A. 上游全挂了　B. 所有实例都被 `max_fails` 标记为不可用
C. DNS 解析失败　D. 配置里没有 upstream

> **B**。不一定真挂了，可能是同时抖动导致全被标记。`reload` 能重置计数。

**39.** K8s 里 Ingress 的 `proxy-body-size` 默认是多少？（24）

A. 1m　B. 10m　C. 100m　D. 不限

> **A**。默认 1MB，任何上传功能都要改。

**40.** 下面哪种情况**不应该**用 `proxy_buffering off`？（16）

A. SSE 流式响应　B. 大模型逐字输出　C. 普通 JSON API　D. 大文件下载

> **C**。普通 API 关掉缓冲只会让慢客户端占住上游连接，没有任何好处。

---

## 评分

| 正确数 | 水平 |
|---|---|
| 36–40 | 能独立负责生产环境的 Nginx |
| 28–35 | 能改配置、能排查常见问题，复杂场景需要查文档 |
| 20–27 | 会用，但对执行顺序和继承规则还不熟 |
| < 20 | 建议从第 1 章重读，特别是第 3 章和第 5 章 |

错得最多的那一节，通常就是线上最容易出问题的地方。
