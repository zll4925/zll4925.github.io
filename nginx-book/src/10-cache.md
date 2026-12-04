<!-- part: 第二部分　代理与流量：请求怎么被转出去 -->
# 第 10 章　缓存：命中率为什么上不去

配了缓存，`X-Cache-Status` 却一直是 `MISS`。

检查配置，`proxy_cache` 写了，`proxy_cache_path` 写了，`proxy_cache_valid` 也写了。文件确实生成在缓存目录里，`du -sh` 能看到增长。可命中率就是 0。

原因通常是三个之一：`proxy_cache_key` 里带了会变的东西、响应头里有 `Set-Cookie`、或者你根本没让 Nginx 忽略上游的 `Cache-Control: no-store`。

## 10.1 最小可用配置

```nginx
http {
    proxy_cache_path /var/cache/nginx
                     levels=1:2
                     keys_zone=assets:100m
                     max_size=10g
                     inactive=7d
                     use_temp_path=off;

    server {
        location /static/ {
            proxy_cache assets;
            proxy_cache_valid 200 206 30d;
            proxy_cache_valid 404 1m;
            proxy_cache_key "$scheme$host$request_uri";
            add_header X-Cache-Status $upstream_cache_status;
            proxy_pass http://backend;
        }
    }
}
```

六个参数各自的作用：

| 参数 | 含义 | 建议 |
|---|---|---|
| `levels=1:2` | 目录层级，哈希后两级目录 | 保持默认，避免单目录文件过多 |
| `keys_zone=assets:100m` | 共享内存，存 key 和元数据 | 1MB ≈ 8000 个 key |
| `max_size=10g` | 磁盘上限，超了按 LRU 淘汰 | 按磁盘留 20% 余量 |
| `inactive=7d` | 7 天没被访问就删 | 比业务最长缓存时间略长 |
| `use_temp_path=off` | 临时文件直接写在缓存目录 | 避免跨文件系统拷贝，建议关 |

`keys_zone` 是最容易设小的。100MB 大约能存 80 万个 key；如果 URL 带参数、有几十万个不同组合，很快就满了——满了之后新 key 挤掉旧 key，命中率会莫名其妙地掉。

## 10.2 缓存键：默认值往往不对

默认的 `proxy_cache_key` 是：

```text
$scheme$proxy_host$request_uri
```

它包含 `$proxy_host`（上游主机名），不包含 `Host`。这意味着：

- 同一个上游、不同域名的请求，**共用一份缓存**。如果响应内容因域名而异（多租户），就会串数据。
- 如果上游是 `upstream` 名字，`$proxy_host` 就是那个名字，所有域名共用。

正确写法通常是：

```nginx
proxy_cache_key "$scheme$host$request_uri";
```

反过来，有时候需要**去掉**参数：

```nginx
# 忽略 utm_source 之类的跟踪参数
proxy_cache_key "$scheme$host$uri";
```

这样 `?utm_source=a` 和 `?utm_source=b` 命中同一份缓存。但要注意：如果参数真的影响内容（比如 `?page=2`），去掉就会返回错的内容。

精细的做法是用 `map` 只保留有用的参数：

```nginx
map $args $cache_args {
    default          $args;
    ~^(?<keep>(page|size)=\d+(&|$).*)$  $keep;
    ""               "";
}
proxy_cache_key "$scheme$host$uri$cache_args";
```

## 10.3 为什么命中率是 0：五个常见原因

**原因一：上游带了 `Set-Cookie`。**

Nginx 默认**不缓存**带 `Set-Cookie` 的响应（准确说，`Set-Cookie` 在默认的「不缓存」头列表里）。

如果上游每个响应都带 `Set-Cookie`（哪怕只是 session id），缓存永远不命中。

解决办法：

```nginx
proxy_ignore_headers Set-Cookie;
proxy_hide_header Set-Cookie;
```

但这样做很危险——如果响应里真的有用户相关的数据，缓存会把 A 用户的数据发给 B 用户。只有在确认响应是公共内容时才能这么做。

**原因二：上游带了 `Cache-Control: no-cache` / `no-store` / `private`。**

Nginx 会遵循这些头。要让 `proxy_cache_valid` 生效，必须忽略它们：

```nginx
proxy_ignore_headers Cache-Control Expires;
```

**原因三：请求带了 `Cookie`。**

Nginx **不会**因为请求有 Cookie 就不缓存——但很多人的配置里写了：

```nginx
proxy_cache_bypass $cookie_session;   # 有 session 就绕过缓存
proxy_no_cache     $cookie_session;   # 有 session 就不存缓存
```

如果站点所有请求都带 Cookie（比如统计脚本设的），缓存全被绕过。

**原因四：`proxy_cache_key` 里有变量每次不同。**

比如用了 `$request_id`、`$msec`、或者 `$http_user_agent`（UA 有几十种）。

**原因五：`proxy_cache_methods` 没包含你的方法。**

默认只缓存 `GET` 和 `HEAD`。POST 不缓存（这是对的）。

::: tip 三步定位命中率问题
```bash
# 1. 看响应头
curl -sI http://example.com/static/app.js | grep -i 'x-cache\|cache-control\|set-cookie\|age'

# 2. 看缓存目录有没有文件
find /var/cache/nginx -type f | head

# 3. 看 error.log 的 debug
#    搜 "cache" 关键字，会打印 "not cacheable" 及原因
```

第 3 步最直接。debug 日志里会出现类似：

```text
http file cache: "http://backend/static/app.js" is not cacheable
    (Set-Cookie)
```
:::

## 10.4 缓存击穿：`proxy_cache_lock`

一个热点 key 过期，同时有 500 个请求进来，全部 `MISS`，全部打到上游——上游瞬间被打穿。

```nginx
proxy_cache_lock on;
proxy_cache_lock_timeout 5s;
proxy_cache_lock_age 5s;
```

开启后，同一个 key 只有一个请求会去上游，其余请求**等待**，等第一个请求把响应写进缓存后直接读缓存。

- `proxy_cache_lock_timeout`：等待多久后放弃等待，自己也去上游（默认 5s）
- `proxy_cache_lock_age`：第一个请求超过这个时间还没完成，放行下一个（默认 5s）

代价是：等待的请求会占住连接。500 个请求等 5 秒，就是 500 个连接被占用 5 秒——如果 worker 连接数不够，会连带影响其他请求。

## 10.5 过期与陈旧

```nginx
proxy_cache_valid 200 10m;

# 上游挂了，用过期缓存顶住
proxy_cache_use_stale error timeout updating http_500 http_502 http_503 http_504;

# 过期后先返回旧内容，后台去更新
proxy_cache_background_update on;

# 允许用旧缓存响应「带条件」的请求
proxy_cache_revalidate on;
```

`proxy_cache_use_stale` 是可用性利器：上游全挂时，宁可返回 10 分钟前的旧内容，也不要给用户 502。

配合 `proxy_cache_background_update on`，效果是：

```text
缓存过期 → 立即返回旧内容（STALE）→ 后台发起一个请求更新缓存
```

用户完全感觉不到延迟。

::: note STALE 与 UPDATING 的区别
- `STALE`：返回的是过期内容，且没有后台更新。
- `UPDATING`：返回的是旧内容，同时有一个请求正在后台更新（`background_update` 开启时）。

两者都意味着「用户拿到的是旧数据」，区别只在「有没有人在修」。监控上要分开看：`STALE` 比例高说明上游不稳定，`UPDATING` 比例高说明缓存时间设得太短。
:::

## 10.6 缓存状态码全表

| 状态 | 含义 | 该关注吗 |
|---|---|---|
| `MISS` | 缓存里没有 | 首次访问正常 |
| `HIT` | 命中 | 越高越好 |
| `EXPIRED` | 有但过期了，回源了 | 高说明 TTL 太短 |
| `STALE` | 返回过期内容（上游异常） | 高说明上游有问题 |
| `UPDATING` | 返回旧内容，后台更新中 | 高说明 TTL 太短 |
| `REVALIDATED` | 上游返回 304，缓存仍有效 | 正常 |
| `BYPASS` | 被 `proxy_cache_bypass` 跳过 | 检查 bypass 条件 |
| `-` | 没走缓存 | 检查 `proxy_cache` 是否生效 |

用 `log_format` 记下来，按天统计：

```nginx
log_format cache '$remote_addr "$request" $status '
                 'hit=$upstream_cache_status rt=$request_time';
```

```bash
awk '{print $NF}' access.log | sort | uniq -c | sort -rn
```

如果 `MISS` 占 90% 以上，先按 10.3 的五条排查；如果 `HIT` 很高但 `EXPIRED` 也高，说明 TTL 太短，回源压力大。

## 10.7 用实验验证

`nginx-labs/lab6-cache/` 模拟了缓存的生命周期：

```bash
python lab6-cache/cache.py
```

它会跑三个场景：

1. **正常命中**：1000 次请求、TTL 60 秒、均匀分布 → 命中率、回源次数。
2. **缓存击穿**：热点 key 过期瞬间 200 并发 → 不开 lock 时回源 200 次，开了 lock 只回源 1 次。
3. **stale 兜底**：上游在 30% 的请求上失败 → 开 `use_stale` 和不开的可用性对比。

::: warn 不要缓存「看起来是静态」的东西
`/api/config.json`、`/api/user/profile`、`/api/menu` —— 这些接口返回的往往是**和用户相关**的数据。

给它们配缓存，会出现「A 用户看到 B 用户的菜单」这种事故。判断标准只有一个：**这个响应对于所有用户是否完全相同**。不确定就不缓存。
:::

---

第三部分进入 TLS 与安全。先讲握手：为什么 `ssl_session_cache` 能让 QPS 提升 30%，以及 TLS 1.3 的 0-RTT 有什么风险。
