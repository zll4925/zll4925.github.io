<!-- part: 第四部分　性能：把资源花在刀刃上 -->
# 第 18 章　静态文件：root、alias 与缓存头

静态文件服务是 Nginx 最原始、也是最擅长的功能。

但 `root` 和 `alias` 的区别，能让一个 `/static/app.js` 的请求返回 404，而你对着目录 `ls` 半天看不出问题。

## 18.1 root 与 alias：拼接 vs 替换

```nginx
location /static/ {
    root /data/www;
}
# 请求 /static/app.js → /data/www/static/app.js
```

`root` 是**拼接**：`root 路径 + 完整 URI`。

```nginx
location /static/ {
    alias /data/assets/;
}
# 请求 /static/app.js → /data/assets/app.js
```

`alias` 是**替换**：把 location 匹配到的部分，替换成 alias 的路径。

对照表：

| 请求 | `root /data/www` | `alias /data/assets/` |
|---|---|---|
| `/static/app.js` | `/data/www/static/app.js` | `/data/assets/app.js` |
| `/static/css/a.css` | `/data/www/static/css/a.css` | `/data/assets/css/a.css` |

记忆方法：**`root` 是「从根开始」，`alias` 是「换个名字」。**

::: warn alias 的斜杠必须成对
```nginx
location /static/ {
    alias /data/assets;      # ← 少了末尾斜杠
}
```

请求 `/static/app.js` 会去找 `/data/assetsapp.js`——因为替换时 `/static/` 被换成 `/data/assets`，剩下的 `app.js` 直接拼上去，中间没有斜杠。

`alias` 的末尾斜杠要和 `location` 的末尾斜杠保持一致。要么都带，要么都不带。
:::

## 18.2 index 与 try_files

```nginx
location / {
    root /data/www;
    index index.html;
}
```

`index` 在 CONTENT 阶段生效：请求 `/` 时，依次尝试 `index.html`、`index.htm`。

它有一个隐含行为：如果 `/docs` 是一个目录，Nginx 会返回 301 到 `/docs/`，然后再找 `index.html`。

`try_files` 更灵活，在 PRECONTENT 阶段：

```nginx
location / {
    root /data/www;
    try_files $uri $uri/ /index.html;      # SPA 的经典配置
}
```

`$uri/` 的作用是「如果是一个目录，就进去找 index」。没有它，`/docs/` 这样的请求会 404。

SPA（React/Vue）的标准配置：

```nginx
location / {
    root /data/www;
    try_files $uri $uri/ /index.html;
}

location /api/ {
    proxy_pass http://backend;
}
```

所有找不到的路径都返回 `index.html`，由前端路由处理。注意 `/api/` 必须排在前面（或者用更长的前缀），否则 API 请求也会被 SPA 吞掉。

## 18.3 缓存头：expires 与 Cache-Control

```nginx
location /static/ {
    expires 30d;
}
```

`expires` 会生成两个头：

```text
Expires: Thu, 02 Jan 2027 14:00:00 GMT
Cache-Control: max-age=2592000
```

现代浏览器优先看 `Cache-Control`。所以只写 `expires` 是够的，但如果要精细控制（`public`、`immutable`、`stale-while-revalidate`），得用 `add_header`：

```nginx
location ~* \.(js|css|png|jpg|woff2)$ {
    expires 1y;
    add_header Cache-Control "public, immutable";
}
```

`immutable` 告诉浏览器「这个文件一年内绝对不会变，连条件请求都不用发」。配合文件名带 hash（`app.a1b2c3.js`），是最优策略。

**注意 `add_header` 的继承坑**：`add_header` 是数组型指令，在 `location` 里写一条会顶掉父级的全部（第 2 章）。如果 `server` 级有 `add_header X-Frame-Options ...`，`location` 里加了 `Cache-Control`，安全头就丢了。

解决方式：用 `add_header ... always` 在每个 location 重复，或者用 `include` 抽公共头。

## 18.4 ETag 与 Last-Modified

```text
ETag: "5f8a-1b2c3d"
Last-Modified: Tue, 01 Dec 2026 10:00:00 GMT
```

浏览器第二次请求时带上：

```text
If-None-Match: "5f8a-1b2c3d"
If-Modified-Since: Tue, 01 Dec 2026 10:00:00 GMT
```

文件没变，Nginx 返回 **304 Not Modified**，不传响应体。

`etag on`（默认）基于文件的 mtime 和 size 生成。多台机器上同一个文件的 mtime 可能不同，导致 ETag 不一致——这在负载均衡下会让缓存失效。

解决办法：`etag off;` 只用 `Last-Modified`，或者确保部署时文件 mtime 一致（`rsync -t` 或构建产物固定时间戳）。

## 18.5 open_file_cache：缓存的是元数据

```nginx
open_file_cache          max=10000 inactive=60s;
open_file_cache_valid    30s;
open_file_cache_min_uses 2;
open_file_cache_errors   on;
```

它缓存的是 **fd、文件大小、mtime、目录查找结果**，不是文件内容。

效果：每次请求静态文件，少一次 `open()` + `stat()` 系统调用。

- `max=10000`：最多缓存 1 万个条目
- `inactive=60s`：60 秒没被访问就移除
- `valid=30s`：30 秒后重新校验（重新 stat）
- `min_uses=2`：访问 2 次以上才缓存（避免一次性文件占坑）

`open_file_cache_errors on` 会缓存「文件不存在」的结果——这对防止大量 404 打爆磁盘很有用，但如果文件是动态生成的，会导致新文件在缓存期内仍然 404。

::: note 什么时候不该开
- **文件频繁变化**（比如每分钟生成的报表）：`valid=30s` 会导致最多 30 秒的延迟可见。
- **文件数量远超 max**：缓存命中率低，反而多了维护成本。
- **容器里挂载的 ConfigMap**：K8s 的 ConfigMap 更新是原子替换软链接，`open_file_cache` 会持有旧 fd，导致配置不更新。
:::

## 18.6 Range 请求与大文件

```nginx
location /media/ {
    root /data;
    add_header Accept-Ranges bytes;
}
```

Nginx 默认支持 Range 请求（`Range: bytes=0-1023`），返回 206 Partial Content。视频拖动进度条就靠它。

几个相关配置：

```nginx
max_ranges 1;              # 限制一个请求只能有一个 range（防攻击）
```

如果不限制，攻击者可以发一个带几百个 range 的请求，让 Nginx 生成一个巨大的 multipart 响应，耗尽内存。

## 18.7 一份静态站点配置

```nginx
server {
    listen 80;
    server_name static.example.com;
    root /data/www;

    # 带 hash 的资源，永久缓存
    location ~* \.(js|css|woff2|png|jpg|svg)$ {
        expires 1y;
        add_header Cache-Control "public, immutable";
        access_log off;
        open_file_cache max=10000 inactive=300s;
        open_file_cache_valid 60s;
    }

    # HTML 不缓存（保证发版立即生效）
    location ~* \.html$ {
        expires -1;
        add_header Cache-Control "no-cache";
    }

    # 预压缩文件优先
    gzip_static on;
    brotli_static on;

    location / {
        try_files $uri $uri/ =404;
    }
}
```

关键点：

- **带 hash 的资源缓存一年**，因为文件名变了就是新资源。
- **HTML 不缓存**，否则发版后用户还在用旧页面引用旧资源。
- **`gzip_static on`** 让构建时生成的 `.gz` 直接发出去，运行时零 CPU。

::: tip 一个检查缓存头的方法
```bash
curl -sI https://static.example.com/app.a1b2c3.js | grep -iE 'cache-control|expires|etag|last-modified'
```

期望看到：

```text
Cache-Control: public, immutable
Expires: ...
ETag: "..."
Last-Modified: ...
```

如果 `Cache-Control` 出现了两次（一个 `max-age`、一个 `public`），说明 `expires` 和 `add_header` 同时生效了，浏览器会用哪个不确定——要么只用 `expires`，要么只用 `add_header`。
:::

---

第五部分讲可用性。第一个问题：`reload` 的时候，正在传输的那个 10MB 文件会不会断？
