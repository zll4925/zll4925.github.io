<!-- part: 第四部分　性能：把资源花在刀刃上 -->
# 第 16 章　缓冲区与零拷贝：为什么不该关掉 proxy_buffering

网上流传着一条「优化建议」：

```nginx
proxy_buffering off;
```

理由是「减少一层拷贝，响应更快」。

实测结果通常相反：**关掉之后，慢客户端会拖住上游连接**。

这一章讲清楚缓冲区的三层结构和 `sendfile` 到底省了什么。

## 16.1 三层缓冲区

一个反向代理请求，数据要经过三段缓冲区：

```text
客户端 ──[① client_body_buffer]──► Nginx ──[② proxy_buffers]──► 上游
                                    │
                                    └──[③ 写缓冲]──► 客户端
```

**① `client_body_buffer_size`（默认 8k/16k）**

接收请求体用的缓冲区。超过这个大小，请求体会被写到临时文件（`client_body_temp_path`）。

上传大文件时，如果不想落盘：

```nginx
client_body_buffer_size 1m;
client_max_body_size    100m;
proxy_request_buffering off;      # 直接把请求体流给上游
```

`proxy_request_buffering off` 适合「边收边转」的大文件上传，代价是上游要能处理慢速请求体。

**② `proxy_buffers`（默认 8 4k/8k）**

从上游读响应时用的缓冲区。`8 4k` 表示 8 个 4KB 的缓冲块。

如果响应头超过 `proxy_buffer_size`（默认 4k/8k），会报：

```text
upstream sent too big header while reading response header from upstream
```

这就是那个著名的 **502**：不是上游挂了，是响应头太大（通常是 Cookie 太多或者 JWT 放在头里）。

修复：

```nginx
proxy_buffer_size   16k;
proxy_buffers       8 16k;
proxy_busy_buffers_size 32k;
```

**③ 写缓冲**

往客户端写数据时，如果客户端收得慢，数据会堆在写缓冲里。堆满之后，Nginx 停止从上游读——这就是「背压」。

## 16.2 proxy_buffering 到底控制什么

`proxy_buffering on`（默认）时：

```text
Nginx 尽可能快地从上游读完响应 → 存进缓冲区/临时文件
→ 上游连接立即释放（可以回池子复用）
→ 然后按客户端的接收速度慢慢写
```

`off` 时：

```text
Nginx 边读上游边写客户端
→ 客户端慢，上游连接就一直被占着
→ 上游连接池很快耗尽
```

所以 `off` 的代价是**上游连接被慢客户端占用**。

什么场景该关？

- **流式响应**（SSE、大模型逐字输出）：必须关，否则 Nginx 会缓冲到响应结束才发。
- **大文件下载**：关掉能减少磁盘临时文件（但要注意上游连接占用）。
- **需要实时看到进度的接口**。

```nginx
location /stream/ {
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 3600s;
    proxy_set_header X-Accel-Buffering no;    # 告诉上游也别缓冲
}
```

::: warn SSE 的完整配置
只写 `proxy_buffering off` 往往还不够，还要：

```nginx
location /api/stream {
    proxy_buffering off;
    proxy_cache off;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    chunked_transfer_encoding on;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    gzip off;                                 # gzip 会缓冲
}
```

以及上游响应头里要有 `X-Accel-Buffering: no` 或者 `Cache-Control: no-cache`。

少了 `gzip off`，Nginx 会为了压缩而攒数据，流式就变成「一段一段蹦」。
:::

## 16.3 sendfile：省掉两次拷贝

传统方式读文件并发送：

```text
磁盘 → 内核页缓存 → 用户态缓冲区 → 内核 socket 缓冲区 → 网卡
       ① DMA         ② CPU copy      ③ CPU copy       ④ DMA
```

两次 CPU 拷贝。

`sendfile on` 之后：

```text
磁盘 → 内核页缓存 ──────────────► 内核 socket 缓冲区 → 网卡
       ① DMA                          ② DMA
```

数据不经过用户态，省掉两次 CPU 拷贝。这就是「零拷贝」（准确地说是「零 CPU 拷贝」）。

```nginx
sendfile    on;
tcp_nopush  on;      # 配合 sendfile，把响应头和文件内容合并成一个包发
tcp_nodelay on;      # 长连接上禁用 Nagle，减少延迟
```

`tcp_nopush` 和 `tcp_nodelay` 看起来矛盾，实际是分场景：

- `tcp_nopush on`：只在 `sendfile on` 时生效，把多个小包攒成一个大包发（提升吞吐）。
- `tcp_nodelay on`：keepalive 连接上立即发送（降低延迟）。

Nginx 内部会根据情况切换，两个都开是标准配置。

## 16.4 gzip：CPU 换带宽

```nginx
gzip on;
gzip_min_length 1k;
gzip_comp_level 5;
gzip_types text/plain text/css application/json application/javascript application/xml;
gzip_vary on;
gzip_static on;
```

几个判断：

- **`gzip_comp_level 5`**：1–9，6 是默认。5 和 6 的压缩率差不到 2%，但 6 的 CPU 明显更高。大流量站点建议 4–5。
- **`gzip_types` 必须显式列出**：默认只压缩 `text/html`。`application/json` 不在默认列表里——这是「为什么我的 API 响应没压缩」的答案。
- **`gzip_static on`**：如果存在 `.gz` 预压缩文件，直接发，不实时压缩。构建时生成 `.gz`，运行时零 CPU。
- **`gzip_vary on`**：加 `Vary: Accept-Encoding`，避免 CDN 把压缩版发给不支持的客户端。

**不要压缩的**：图片（jpg/png/webp 已经压缩过）、视频、字体（woff2）、zip 包。压了不但不变小，还浪费 CPU。

::: note brotli 比 gzip 好多少
Brotli 在同压缩率下通常比 gzip 小 15–20%，静态资源收益明显。

但 Nginx 官方不内置 brotli，需要编译第三方模块 `ngx_brotli`：

```nginx
brotli on;
brotli_comp_level 6;
brotli_types text/css application/javascript application/json;
brotli_static on;
```

动态压缩 brotli 的 CPU 成本比 gzip 高不少，建议只对静态资源开 `brotli_static`（预压缩），动态响应用 gzip。
:::

## 16.5 大文件下载的配置

```nginx
location /download/ {
    root /data/files;
    sendfile on;
    tcp_nopush on;
    aio threads;                    # 异步 IO，避免阻塞 worker
    directio 8m;                    # 大于 8m 的文件绕过页缓存
    output_buffers 4 256k;
    limit_rate_after 10m;
    limit_rate 5m;
}
```

`aio threads` 和 `directio` 的意义：大文件读会占满页缓存，把热点小文件挤出去。`directio` 让大文件绕过页缓存，保护小文件。

但这个配置在容器里要小心：`aio threads` 需要额外的线程池，会占内存。

## 16.6 一份「够用」的性能配置

```nginx
http {
    sendfile        on;
    tcp_nopush      on;
    tcp_nodelay     on;

    keepalive_timeout  65;
    keepalive_requests 1000;

    client_body_buffer_size 128k;
    client_max_body_size    20m;

    proxy_buffer_size       8k;
    proxy_buffers           8 8k;
    proxy_busy_buffers_size 16k;
    proxy_temp_file_write_size 64k;

    gzip on;
    gzip_vary on;
    gzip_min_length 1k;
    gzip_comp_level 5;
    gzip_types text/plain text/css text/xml application/json
               application/javascript application/xml+rss image/svg+xml;

    open_file_cache          max=10000 inactive=60s;
    open_file_cache_valid    30s;
    open_file_cache_min_uses 2;
    open_file_cache_errors   on;
}
```

::: tip 别一次改十个参数
调优的常见错误是「把所有听说过的参数都加上」，然后性能变差也不知道是哪个引起的。

正确做法：一次改一个，压测，记录 QPS / P99 / CPU / 内存四个数。有提升就留下，没提升就回滚。

大多数站点，`sendfile`、`keepalive`、`gzip` 三项配好就够了，剩下的都是边际收益。
:::

---

下一章讲日志。`access_log` 写磁盘的频率、`log_format` 里变量的求值成本、以及怎么用日志做上游耗时归因。
