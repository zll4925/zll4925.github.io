<!-- part: 第三部分　TLS 与安全：加密、协议与边界 -->
# 第 14 章　访问控制与鉴权：三道闸的顺序

Nginx 在 ACCESS 阶段（第 7 阶段）执行访问控制。这里有三个模块：

```text
① allow / deny           → ngx_http_access_module（IP 白名单）
② auth_basic             → ngx_http_auth_basic_module（用户名密码）
③ auth_request           → ngx_http_auth_request_module（外部鉴权）
```

它们之间的组合由 `satisfy` 决定：`satisfy all`（默认，全部通过才放行）或 `satisfy any`（任一通过即可）。

## 14.1 allow/deny：顺序决定结果

```nginx
location /admin/ {
    deny  192.168.1.0/24;
    allow 192.168.1.100;
    allow 10.0.0.0/8;
    deny  all;
}
```

规则是**从上往下，第一个匹配的生效**。

上面的配置里，`192.168.1.100` 会被第一条 `deny 192.168.1.0/24` 拦住——因为它属于这个网段，而 `deny` 排在前面。

正确写法是把更具体的放前面：

```nginx
location /admin/ {
    allow 192.168.1.100;      # 特例先放行
    deny  192.168.1.0/24;     # 再拦整个网段
    allow 10.0.0.0/8;
    deny  all;                # 兜底
}
```

`deny all` 必须放最后，作为默认拒绝。这是「白名单」模式。

::: warn 忘了 deny all 等于没配
```nginx
location /admin/ {
    allow 10.0.0.0/8;
}
```

没有 `deny all` 时，**不在 10.0.0.0/8 里的请求会被放行**——因为没有任何规则匹配它，默认动作是 allow。

这类配置在代码审查时极难发现，因为「看起来像是限制了内网访问」。实际上它什么都没限制。
:::

## 14.2 auth_basic：最简鉴权

```bash
# 生成密码文件（-c 是创建，第二次不要加 -c 否则覆盖）
htpasswd -c /etc/nginx/.htpasswd admin
```

```nginx
location /admin/ {
    auth_basic           "Restricted";
    auth_basic_user_file /etc/nginx/.htpasswd;
}
```

`auth_basic` 的值是浏览器弹窗里显示的提示文字。设为 `off` 可以关闭（用于在子 location 里取消父级的鉴权）。

它的局限很明显：明文密码（虽然文件里是哈希）、没有会话、每个请求都要验证一次、无法登出。只适合内部工具和临时保护。

## 14.3 auth_request：把鉴权交给外部服务

```nginx
location /api/ {
    auth_request /_auth;
    auth_request_set $user_id $upstream_http_x_user_id;
    proxy_set_header X-User-Id $user_id;
    proxy_pass http://backend;
}

location = /_auth {
    internal;
    proxy_pass http://auth-service/verify;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header X-Original-URI $request_uri;
}
```

工作方式：

```text
客户端请求 /api/users
  → ACCESS 阶段发起一个子请求到 /_auth
  → 子请求走完整流程，转发到 auth-service/verify
  → 返回 2xx：放行，继续处理原请求
  → 返回 401/403：直接把状态码返回给客户端
  → 返回其他：500
```

几个必须写的细节：

- **`internal;`**：`/_auth` 不能被外部直接访问，否则攻击者可以绕过业务逻辑直接调鉴权接口。
- **`proxy_pass_request_body off;` + `Content-Length ""`**：鉴权不需要请求体，关掉能省一次上游传输（尤其是上传接口）。
- **`auth_request_set`**：把鉴权响应里的头（比如用户 ID）提取成变量，再传给业务上游。这是 SSO 集成的关键。

::: note 子请求的成本
`auth_request` 每个请求都会发起一次内部子请求，子请求又要连一次鉴权服务。

这意味着：**QPS 翻倍**（业务 + 鉴权），**延迟增加一次 RTT**。

如果鉴权服务是 HTTP 调用，50ms 的鉴权会让所有接口都多 50ms。常见的优化是：

1. 鉴权服务本地化（同机房、Unix socket）。
2. 鉴权结果缓存（Nginx 侧用 `proxy_cache` 缓存鉴权响应，key 用 token）。
3. 用 JWT 替代远程校验（本地验签，无需网络调用）。
:::

## 14.4 satisfy：组合逻辑

```nginx
location /admin/ {
    satisfy any;              # 任一通过即可

    allow 10.0.0.0/8;
    deny  all;

    auth_basic "Restricted";
    auth_basic_user_file /etc/nginx/.htpasswd;
}
```

`any` 的效果：内网 IP **或** 密码正确，任一满足就放行。

`all`（默认）：必须同时满足。

这个组合常用于「内网免密，外网要密码」：

```nginx
satisfy any;
allow 10.0.0.0/8;
deny  all;
auth_basic "Restricted";
auth_basic_user_file /etc/nginx/.htpasswd;
```

注意 `satisfy` 只作用于 ACCESS 阶段的两个模块（`access` 和 `auth_basic`），`auth_request` 不受它控制——`auth_request` 总是「必须通过」。

## 14.5 JWT：用 njs 或 lua 本地验签

`auth_request` 的替代方案是本地验签，避免每个请求都调一次鉴权服务。

用 njs（Nginx 官方的 JavaScript 模块）：

```javascript
// /etc/nginx/njs/jwt.js
function verify(r) {
    var token = r.headersIn['Authorization'];
    if (!token || !token.startsWith('Bearer ')) {
        r.error('missing token');
        r.return(401);
        return;
    }
    // 验签 + 检查 exp
    if (!verifySignature(token.slice(7))) {
        r.return(401);
        return;
    }
    r.return(204);
}
export default { verify };
```

```nginx
js_import jwt from /etc/nginx/njs/jwt.js;

location /api/ {
    js_access jwt.verify;
    proxy_pass http://backend;
}
```

优点是零网络开销；缺点是密钥要分发到每台 Nginx，轮换麻烦，而且 njs 的加密库能力有限（HMAC 可以，RSA 验签要看版本）。

## 14.6 几个必须配的安全项

```nginx
server {
    server_tokens off;                          # 隐藏版本号

    # 限制请求方法
    if ($request_method !~ ^(GET|HEAD|POST|PUT|DELETE|OPTIONS)$) {
        return 405;
    }

    # 限制请求体大小
    client_max_body_size 10m;

    # 限制请求头大小（防慢速攻击）
    client_header_buffer_size 1k;
    large_client_header_buffers 4 8k;

    # 上传目录禁止执行
    location ~* ^/uploads/.*\.(php|jsp|asp|sh)$ {
        deny all;
    }
}
```

`server_tokens off` 只是把 `Server: nginx/1.24.0` 变成 `Server: nginx`。要彻底隐藏，得改源码里的 `NGINX_VER` 或者用 headers-more 模块。

::: warn 文件上传目录的经典漏洞
用户上传 `shell.php` 到 `/uploads/`，如果 Nginx 把这个目录交给 PHP-FPM 处理，就直接 getshell。

即使你「只允许上传图片」，也要防：

1. 上传目录**不解析任何脚本**（上面的 `location ~*` 只是其中一种，更彻底的是单独一个 `location /uploads/ { }` 只做静态返回）。
2. 校验文件头（magic bytes），不只校验扩展名。
3. 上传目录和静态资源目录分开，最好不同域名（避免同源）。
:::

## 14.7 一个完整的鉴权骨架

```nginx
# 内网直通，外网走 SSO
geo $is_internal {
    default 0;
    10.0.0.0/8   1;
    172.16.0.0/12 1;
}

map $is_internal $auth_mode {
    1  "off";
    0  "sso";
}

server {
    location /api/ {
        auth_request /_sso;
        error_page 401 = @login_redirect;
        proxy_pass http://backend;
    }

    location = /_sso {
        internal;
        proxy_pass http://sso/verify;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
    }

    location @login_redirect {
        return 302 https://sso.example.com/login?next=$scheme://$host$request_uri;
    }
}
```

用 `geo` 判断来源，`map` 决定策略——这比在 `if` 里写逻辑安全得多（第 3 章讲过 `if` 的限制）。

---

第四部分进入性能。第一个问题是：`worker_processes` 到底该设多少，`worker_connections` 和 `worker_rlimit_nofile` 之间是什么关系。
