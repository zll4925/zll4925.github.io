<!-- part: 第二部分　代理与流量：请求怎么被转出去 -->
# 第 6 章　proxy_pass 的 URI 规则：一个斜杠改变整条路径

```nginx
location /api/ {
    proxy_pass http://backend;
}
```

```nginx
location /api/ {
    proxy_pass http://backend/;
}
```

这两段配置只差一个斜杠，转发出去的路径却完全不同：

| 客户端请求 | 第一种转发 | 第二种转发 |
|---|---|---|
| `/api/users` | `/api/users` | `/users` |
| `/api/v1/orders` | `/api/v1/orders` | `/v1/orders` |
| `/api/` | `/api/` | `/` |

这是 Nginx 最经典的坑，也是面试最爱问的题。规则本身只有一条，但它牵扯到 URI 规范化、rewrite、正则 location 三个东西。

## 6.1 唯一的一条规则

官方文档的原话是：

> 如果 `proxy_pass` 指定了 URI，那么转发时，**请求 URI 中与 location 匹配的那部分**会被替换成指令里的 URI。

拆开看：

```text
proxy_pass http://backend;      → 没有 URI（只有 scheme + host + port）
proxy_pass http://backend/;     → 有 URI，URI 是 "/"
proxy_pass http://backend/x/;   → 有 URI，URI 是 "/x/"
```

- **没有 URI**：原样转发，什么都不替换。
- **有 URI**（哪怕只是一个 `/`）：把 location 匹配到的前缀，换成这个 URI。

所以第二种配置里，`/api/users` 的 `/api/` 被换成了 `/`，剩下 `users`，拼成 `/users`。

## 6.2 三种写法对照

```nginx
# A. 无 URI：完整保留
location /api/ {
    proxy_pass http://backend;
}
# /api/users → http://backend/api/users


# B. URI 为 /：剥掉 location 前缀
location /api/ {
    proxy_pass http://backend/;
}
# /api/users → http://backend/users


# C. URI 为 /v2/：替换成新前缀
location /api/ {
    proxy_pass http://backend/v2/;
}
# /api/users → http://backend/v2/users
```

记住一个口诀：**看 `proxy_pass` 后面有没有「路径部分」。有，就是替换；没有，就是透传。**

## 6.3 无 URI 时转发的是「原始 URI」

这一点很少有人讲，但它会导致一些奇怪的现象。

`proxy_pass http://backend;`（无 URI）转发的是 `$request_uri` 级别的**原始字符串**：

- 保留 `%2F`、`%20` 等转义
- 保留连续斜杠 `//`
- 保留 `../`（不规范化）

而带 URI 时，转发的是 `$uri`（已解码、已规范化、已处理 `../`）。

```text
请求行：GET /api//users/../orders%2F1 HTTP/1.1

无 URI  → 原样转发 /api//users/../orders%2F1
带 URI  → 规范化为 /orders%2F1 再替换
```

大多数时候这个差别无所谓。但如果你的上游对路径敏感（比如 S3 兼容存储、某些 Java 框架的路由），这个差异会导致 404 或者路径穿越。

## 6.4 和 rewrite 混用会出问题

```nginx
location /api/ {
    rewrite ^/api/(.*)$ /internal/$1 break;
    proxy_pass http://backend/;      # ← 带 URI
}
```

请求 `/api/users`：

```text
① rewrite 把 $uri 改成 /internal/users
② proxy_pass 带 URI，要替换「location 匹配部分」= /api/
③ 但 $uri 现在是 /internal/users，不以 /api/ 开头
④ 替换逻辑失效，结果不可预期
```

实际结果往往是 `/internal/users` 被原样转发（替换没发生），或者拼成 `/internal/users` 的某种变体。不同版本行为略有差异，但都不是你想要的。

**结论：`rewrite` 和「带 URI 的 `proxy_pass`」不要同时用。**

两种干净的写法，选一种：

```nginx
# 写法一：只靠 proxy_pass 的 URI 替换
location /api/ {
    proxy_pass http://backend/v1/;
}

# 写法二：只靠 rewrite，proxy_pass 不带 URI
location /api/ {
    rewrite ^/api/(.*)$ /v1/$1 break;
    proxy_pass http://backend;
}
```

::: warn 正则 location 里绝对不能用带 URI 的 proxy_pass
```nginx
location ~ ^/api/(.*)$ {
    proxy_pass http://backend/$1;    # 启动就报错
}
```

报错信息：

```text
"proxy_pass" cannot have URI part in location given by regular expression,
or inside named location, or inside "if" statement, or inside "limit_except" block
```

因为正则 location 没有「固定前缀」这个概念，替换无从下手。要用正则匹配，就必须用 `rewrite` 改好 URI，再 `proxy_pass` 不带 URI。
:::

## 6.5 末尾斜杠与 upstream 路径

`proxy_pass` 的目标可以带路径，但**不能带查询参数**：

```nginx
proxy_pass http://backend/v2/?token=abc;    # 语法错误
```

想加固定参数，用 `rewrite` 或者 `proxy_set_header` 之外的手段：

```nginx
location /api/ {
    rewrite ^/api/(.*)$ /v2/$1?token=abc&$args break;
    proxy_pass http://backend;
}
```

注意 `&$args` 的位置——如果原请求没有参数，`$args` 是空，会留下一个多余的 `&`。更稳的写法是用 `map` 拼参数，或者在上游侧处理。

另一个细节：`proxy_pass` 里的主机名如果是域名，**启动时解析一次，之后不再解析**（除非用变量）。这是第 20 章的主题——DNS 变更后 Nginx 还在往旧 IP 发请求，就是这么来的。

## 6.6 用实验验证

`nginx-labs/lab3-proxy/` 实现了 URI 替换的计算逻辑：

```bash
python lab3-proxy/proxy_uri.py
```

输入 location 前缀、`proxy_pass` 的目标、请求 URI，输出最终转发路径。它会跑一组用例：

```text
location       proxy_pass             请求              转发
/api/          http://b               /api/users        /api/users
/api/          http://b/              /api/users        /users
/api/          http://b/v2/           /api/users        /v2/users
/api/          http://b/v2            /api/users        /v2users      ← 少一个斜杠
/api           http://b/              /api/users        //users       ← 多一个斜杠
/              http://b/              /api/users        /api/users
```

后两行是两个方向的「斜杠错位」：

- `proxy_pass` 末尾少一个斜杠（`/v2`），替换后直接粘上剩余部分，得到 `/v2users`。
- `location` 末尾少一个斜杠（`/api`），替换后剩余部分以 `/` 开头，再拼上 `proxy_pass` 的 `/`，得到 `//users`。

`//users` 在很多上游框架里会被当成非法路径（Spring 会 404，部分 Nginx 会再规范化一次），而 `/v2users` 会直接找不到路由。

所以规则可以简化成一句：**location 和 proxy_pass 的结尾斜杠要「成对出现」**——要么都有，要么都没有。

::: tip 一个万能的自检方法
在上游打一条日志，把收到的 `request.getRequestURI()` 打出来，然后在 Nginx 侧 `curl -v` 发一个请求，对比：

```bash
curl -sv http://nginx/api/users 2>&1 | grep '^> GET'
```

两边的路径一对照，问题立刻定位。比盯着配置猜快十倍。
:::

---

下一章讲头部。`proxy_set_header` 的继承坑已经在第 2 章提过，这一章解决另一半问题：`Host` 到底该传哪个变量，`X-Forwarded-For` 为什么会被伪造，`real_ip` 模块怎么正确配置。
