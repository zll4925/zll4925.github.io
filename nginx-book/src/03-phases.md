<!-- part: 第一部分　地基：一个请求怎么被接住 -->
# 第 3 章　十一个阶段：Nginx 到底按什么顺序执行

这是全书最重要的一章。

「为什么 `rewrite` 不生效」「为什么 `return` 绕过了鉴权」「为什么 `try_files` 找不到文件时不返回 404 而是转给了 PHP」——这些问题的答案，全在阶段顺序里。

Nginx 把一个 HTTP 请求拆成 11 个阶段，每个阶段跑一组 handler，任一 handler 返回「结束」就跳到 LOG 阶段收尾。

## 3.1 十一个阶段的全貌

```text
①  POST_READ       读完请求头，还没匹配 server
②  SERVER_REWRITE  server 块里的 rewrite / return / set
③  FIND_CONFIG     选 location（这一步不跑 handler，是引擎自己做的）
④  REWRITE         location 块里的 rewrite / return / set / if
⑤  POST_REWRITE    检查 rewrite 是否死循环
⑥  PREACCESS       limit_req / limit_conn / realip 之后的第一道闸
⑦  ACCESS          allow / deny / auth_basic / auth_request
⑧  POST_ACCESS     satisfy any 的最终裁决
⑨  PRECONTENT      try_files / mirror
⑩  CONTENT         静态文件、proxy_pass、fastcgi_pass、return
⑪  LOG             写 access_log
```

对照表，把常用指令钉在它真正执行的阶段上：

| 阶段 | 谁在这里跑 | 你能控制的指令 |
|---|---|---|
| POST_READ | realip 模块 | `set_real_ip_from`、`real_ip_header` |
| SERVER_REWRITE | rewrite 模块 | `server` 级 `rewrite`、`return`、`set`、`if` |
| FIND_CONFIG | 引擎 | （不可插入） |
| REWRITE | rewrite 模块 | `location` 级 `rewrite`、`return`、`set`、`if` |
| POST_REWRITE | 引擎 | （检查循环，最多 10 次） |
| PREACCESS | limit 模块 | `limit_req`、`limit_conn`、`limit_rate` |
| ACCESS | access / auth 模块 | `allow`、`deny`、`auth_basic`、`auth_request` |
| POST_ACCESS | 引擎 | `satisfy` |
| PRECONTENT | try_files / mirror | `try_files`、`mirror` |
| CONTENT | 内容模块 | `proxy_pass`、`fastcgi_pass`、`root`+`index`、`return` |
| LOG | log 模块 | `access_log` |

## 3.2 三个立刻能用的推论

**推论一：`return` 能跳过鉴权。**

`return` 属于 rewrite 模块，在 REWRITE 阶段（④）执行，而 `auth_basic` 在 ACCESS 阶段（⑦）。所以：

```nginx
location /admin/ {
    auth_basic "restricted";
    auth_basic_user_file /etc/nginx/.htpasswd;

    return 200 "ok";        # ← 这一行让上面两行完全失效
}
```

任何人访问 `/admin/` 都会拿到 `ok`，不需要密码。反过来，如果你在 `location` 里写 `rewrite ... last` 跳到一个新 location，鉴权会在**新 location** 里重新走一遍——这是好事，也是很多人以为「跳转后不用再鉴权」的误区。

::: warn 用 return 做维护页时注意
```nginx
server {
    listen 80;
    return 503;             # server 级 return，所有请求都返回 503
}
```
这确实能让全站进入维护，但它同时跳过了 LOG 阶段之前的**所有**处理——包括 `limit_req`。如果这时候有攻击流量，全打到这一行上，反而更省资源。但如果你指望 `access_log` 记下这些请求，记得 `return` 之后日志照写（LOG 阶段一定执行）。
:::

**推论二：`$remote_addr` 在所有后续阶段都已经是真实 IP。**

`realip` 模块跑在 POST_READ（①），是最早的阶段。所以 `limit_req_zone $binary_remote_addr`、`access_log $remote_addr`、`allow/deny` 拿到的都是**还原后**的客户端 IP。

前提是你配了：

```nginx
set_real_ip_from 10.0.0.0/8;        # 信任哪些代理
real_ip_header X-Forwarded-For;
real_ip_recursive on;
```

如果没有配，`$remote_addr` 就是上一跳的 IP（也就是 SLB 或 CDN 的 IP），那么按 IP 限流等于「按 SLB 的 IP 限流」——所有用户共享一个桶，瞬间全被限。

**推论三：`try_files` 不在 CONTENT 阶段。**

`try_files` 在 PRECONTENT（⑨），比 `proxy_pass` 早。它的作用是「按顺序找文件，找到就内部改 `$uri` 继续；找不到就用最后一个参数」。最后一个参数如果是 URI，会触发一次**内部跳转**，重新从 FIND_CONFIG（③）开始。

```nginx
location / {
    try_files $uri $uri/ /index.php?$query_string;
}
```

流程：

```text
请求 /users/42
  → 找文件 /usr/share/nginx/html/users/42     不存在
  → 找目录 /usr/share/nginx/html/users/42/    不存在
  → 内部跳转到 /index.php?/users/42
  → 重新 FIND_CONFIG → 命中 location ~ \.php$ → fastcgi_pass
```

所以「`try_files` 找不到就 404」这个理解是错的。它找不到时做什么，完全取决于你给的最后一个参数。

## 3.3 rewrite 的 last 与 break

这是最容易混的一对。

```nginx
rewrite ^/old/(.*)$ /new/$1 last;
rewrite ^/old/(.*)$ /new/$1 break;
```

| 标志 | 行为 | 后续 |
|---|---|---|
| `last` | 改完 URI，**停止当前 location 的处理**，回到 FIND_CONFIG 重新匹配 | 新 location 的全部阶段重新跑（含 ACCESS 鉴权） |
| `break` | 改完 URI，**停止 rewrite 模块**，但留在当前 location | 继续跑当前 location 的后续阶段（PREACCESS、ACCESS、CONTENT） |
| `redirect` | 返回 302 | 客户端重新发请求 |
| `permanent` | 返回 301 | 同上 |

一个具体的差别：

```nginx
location /api/ {
    rewrite ^/api/(.*)$ /internal/$1 break;
    proxy_pass http://backend;
}
```

请求 `/api/users` → URI 变成 `/internal/users` → **仍在这个 location** → `proxy_pass` 转发 `/internal/users`。这是「内部改写路径但不想重新匹配」的标准写法。

如果换成 `last`：

```nginx
location /api/ {
    rewrite ^/api/(.*)$ /internal/$1 last;
    proxy_pass http://backend;      # ← 不会执行了
}
```

URI 变成 `/internal/users` 后回到 FIND_CONFIG，如果没有任何 location 匹配 `/internal/`，就落到 `location /`（如果有），走它的配置。`proxy_pass` 那一行白写了。

::: note 死循环是怎么产生的
`POST_REWRITE` 阶段有一个计数器：一次请求内最多 10 次内部跳转。超过就返回 500 并在 error.log 里写：

```text
rewrite or internal redirection cycle while processing "/a"
```

典型的死循环：

```nginx
location / {
    rewrite ^/(.*)$ /prefix/$1 last;    # 每次都会再加一层 /prefix/
}
```

请求 `/x` → `/prefix/x` → `/prefix/prefix/x` → … 十次之后 500。
:::

## 3.4 `if` 到底能不能用

`if` 是 rewrite 模块的一部分，跑在 REWRITE 阶段（④）。它的问题不是「不能用」，而是「只能干两件事」：

**安全**：`if` 里包 `return` 或 `rewrite`。

```nginx
if ($request_method !~ ^(GET|HEAD|POST)$) {
    return 405;
}

if ($http_user_agent ~* (bot|crawler)) {
    return 403;
}
```

**不安全**：`if` 里包 `proxy_pass`、`try_files`、`add_header` 等。

原因在实现上：`if` 会创建一个**嵌套的 location 配置**，里面的指令在一个「半初始化」的上下文里执行。`proxy_pass` 依赖的很多字段（比如 upstream 配置）在这个上下文里是空的，行为不可预测。

替代方案永远是 `map` + 变量，或者拆 location：

```nginx
# 想按 UA 分流
map $http_user_agent $pool {
    default   web;
    ~*bot     bot;
}
server {
    location / {
        proxy_pass http://$pool;
    }
}
```

::: tip 判断一段配置是否危险
看 `if` 里面有没有出现「改变请求处理流程」的指令（`proxy_pass`、`fastcgi_pass`、`try_files`、`add_header`）。有，就换写法；只有 `return`、`rewrite`、`set`，就放心用。
:::

## 3.5 一次完整的执行轨迹

把上面所有东西串起来，看这个配置：

```nginx
server {
    listen 80;
    server_name api.example.com;

    set $env "prod";

    location /api/ {
        limit_req zone=api burst=20 nodelay;
        auth_request /_auth;
        rewrite ^/api/(.*)$ /v1/$1 break;
        proxy_pass http://backend;
    }

    location = /_auth {
        internal;
        proxy_pass http://auth;
    }
}
```

请求 `GET /api/users`：

```text
① POST_READ      realip：$remote_addr 还原成真实客户端 IP
② SERVER_REWRITE set $env "prod"
③ FIND_CONFIG    前缀匹配 /api/（最长），选中
④ REWRITE        rewrite 把 $uri 改成 /v1/users，break 留在本 location
⑤ POST_REWRITE   无循环
⑥ PREACCESS      limit_req 检查令牌，超限直接 503
⑦ ACCESS         auth_request 发起子请求到 /_auth
                   └─ 子请求走完整流程，命中 location = /_auth（internal 只允许内部访问）
                   └─ 返回 2xx → 放行；401/403 → 直接返回给客户端
⑧ POST_ACCESS    satisfy all（默认），鉴权通过
⑨ PRECONTENT     无 try_files
⑩ CONTENT        proxy_pass 转发 /v1/users 到 backend
⑪ LOG            写 access.log，$uri 已经是 /v1/users
```

注意第 ⑩ 步转发的是 `/v1/users`，不是 `/api/users`。因为 `break` 改的是 `$uri`，而 `proxy_pass http://backend`（不带 URI）转发的是当前的 `$uri`。

如果 `proxy_pass` 写成 `http://backend/`（带 URI），转发路径会被 location 前缀替换，结果又不一样——这是第 6 章的主题。

---

下一章讲连接：一个反向代理请求为什么占两个连接、上游 keepalive 池为什么经常「开了等于没开」、以及连接数到底该怎么算。
