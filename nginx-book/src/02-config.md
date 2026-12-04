<!-- part: 第一部分　地基：一个请求怎么被接住 -->
# 第 2 章　配置模型：指令、上下文与继承

Nginx 的配置文件看起来就是「大括号套大括号」，但它不是 CSS，也不是 JSON。它有三条规则，每一条都能让配置「写了却不生效」：

1. **指令有上下文限制**——有些指令只能写在 `http` 里，写进 `location` 直接报错。
2. **继承是「就近覆盖」，不是「合并」**——子块出现同名指令，父块的这条指令对子块完全失效。
3. **数组型指令是整体替换**——不是追加，是清空重来。

第 3 条是 90% 的「`proxy_set_header` 为什么不生效」的答案。

## 2.1 配置文件是一棵树

```text
main                       ← 全局，进程级
├── events                 ← 连接处理
│   ├── worker_connections
│   └── use
├── http                   ← 所有 HTTP 相关
│   ├── (http 级指令：log_format、gzip、limit_req_zone …)
│   ├── upstream backend   ← 上游组定义
│   ├── server             ← 一个虚拟主机
│   │   ├── listen / server_name
│   │   ├── location /     ← 一个 URI 规则
│   │   └── location /api/
│   └── server
└── (stream / mail 等其他模块，和 http 平级)
```

每个块能写哪些指令，是**编译期**就定死的。`worker_connections` 写在 `http` 里，`nginx -t` 会直接报：

```text
"worker_connections" directive is not allowed here
```

这不是运行时检查，是解析阶段就拒绝。所以这类错误永远不会漏到生产。

## 2.2 继承：不是「覆盖」，是「就近」

看一段常见的配置：

```nginx
http {
    gzip on;
    gzip_types text/css application/javascript;

    server {
        listen 80;

        location /static/ {
            gzip off;
        }

        location /api/ {
            # 这里没有写 gzip
        }
    }
}
```

问：`/api/` 的响应会压缩吗？

会。因为 `/api/` 这个块里**没有出现** `gzip` 指令，所以它继承 `http` 块的 `on`。而 `/static/` 里出现了 `gzip off`，它用自己的。

规则很干净：**某个块里出现了这条指令，就用块里的值；没出现，就往上找最近的祖先。**

麻烦的是数组型指令。`gzip_types` 就是一个数组：

```nginx
http {
    gzip_types text/css application/javascript application/json;

    server {
        location /api/ {
            gzip_types application/json;    # ← 只写了这一个
        }
    }
}
```

`/api/` 的 `gzip_types` 不是「在父级基础上加一个」，而是**只有 `application/json`**。`text/css` 和 `application/javascript` 全没了。

这就是「整体替换」。判断方法很简单：看指令的文档里，值是不是可以写多个。能写多个的，基本都遵循整体替换。

::: warn 最经典的踩坑：proxy_set_header
```nginx
server {
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

    location /api/ {
        proxy_set_header X-Request-ID $request_id;   # ← 只加了一条
        proxy_pass http://backend;
    }
}
```

结果：`/api/` 的请求发到上游时，**没有 `Host`、没有 `X-Real-IP`、没有 `X-Forwarded-For`**，只有一个 `X-Request-ID`。

因为 `proxy_set_header` 是数组型指令，`location` 里出现一条，就把 `server` 里的三条整体顶掉了。

正确写法是**把父级的全部重复一遍**：

```nginx
location /api/ {
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Request-ID $request_id;
    proxy_pass http://backend;
}
```

或者把公共部分抽成 `include` 文件，每个 `location` 都 include 一次。这是生产配置里最常见的组织方式。
:::

## 2.3 哪些指令「写了但不生效」

有三类情况，表现形式都是「配置没报错，但行为不对」。

**第一类：指令在错误的上下文里，但那个上下文恰好也允许。**

`if` 是最典型的。`if` 在 `location` 里只能安全地包 `return` 和 `rewrite`，包别的东西会出现诡异行为——因为 `if` 在 Nginx 里是一个**独立的配置上下文**，它里面的指令会创建一个新的 location 配置，而 `try_files`、`proxy_pass` 这类指令在这个上下文里的行为和你想的不一样。

```nginx
# 错误：if 里放 proxy_pass
location / {
    if ($http_user_agent ~* "bot") {
        proxy_pass http://bot_backend;   # 不会按你预期工作
    }
    proxy_pass http://web_backend;
}
```

正确做法是用 `map` 算出一个变量，或者拆成两个 `location`：

```nginx
map $http_user_agent $backend {
    default     web_backend;
    ~*bot       bot_backend;
}

server {
    location / {
        proxy_pass http://$backend;
    }
}
```

**第二类：指令被更具体的块覆盖了，但你以为它在生效。**

```nginx
http {
    client_max_body_size 100m;

    server {
        location /upload/ {
            client_max_body_size 10m;   # ← 上传反而更小
        }
    }
}
```

`/upload/` 的上传限制是 10MB，不是 100MB。因为就近原则。

**第三类：指令需要重新加载才生效。**

`nginx -s reload` 之后，**已经建立的连接**仍然由旧 worker 处理，用的是旧配置。新配置只对**新连接**生效。这就是为什么「改了配置，用 `curl` 测还是老行为」——你的 `curl` 复用了 keepalive 连接，或者你测的是旧 worker。

## 2.4 include 与变量

`include` 是纯文本拼接，在解析阶段完成：

```nginx
include /etc/nginx/conf.d/*.conf;
include /etc/nginx/snippets/proxy_params.conf;
```

它没有作用域概念——被 include 的文件内容，就相当于原地粘贴。所以一个 `snippets/proxy_params.conf` 可以同时被 `http` 级和 `location` 级 include，效果取决于粘在哪。

变量用 `$` 开头，分两类：

| 类型 | 例子 | 求值时机 |
|---|---|---|
| 内置变量 | `$host`、`$request_uri`、`$remote_addr` | 用到时才算，且多数只算一次 |
| 自定义变量 | `set $foo ...`、`map` 生成 | 赋值时算 |

内置变量的求值是**惰性**的：一条请求如果没用到 `$upstream_response_time`，Nginx 就不会去算它。这个设计对性能很重要——`log_format` 里加十几个变量，成本并不高，因为只在写日志时算一次。

但 `$request_uri` 和 `$uri` 是两个东西，这一点必须记住：

```text
请求行：GET /api/users?id=1 HTTP/1.1

$request_uri  = /api/users?id=1     ← 原始，未解码，含参数
$uri          = /api/users          ← 经过 rewrite 后，已解码，不含参数
$args         = id=1
$document_uri = $uri（同义）
```

`rewrite` 改的是 `$uri`，不改 `$request_uri`。所以日志里想看「客户端到底请求了什么」，用 `$request_uri`；想在上游看到「Nginx 最终决定转发什么」，用 `$uri`。

::: note map 是被低估的工具
`map` 在 `http` 级定义，把「一个变量的值」映射成「另一个变量」，支持正则和 `hostnames`：

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

map $uri $cache_ttl {
    ~^/static/   30d;
    ~^/api/      0;
    default      1h;
}
```

它比 `if` 安全得多，因为 `map` 只做值计算，不参与请求处理流程。凡是「根据某个条件选一个值」的需求，都应该先想 `map`。
:::

## 2.5 `nginx -t` 检查不出来的错

`nginx -t` 只做三件事：语法解析、指令上下文检查、部分文件路径存在性检查。

它**不会**检查：

| 检查不出来的问题 | 后果 | 怎么发现 |
|---|---|---|
| `upstream` 里的主机名解析不到 | 启动报错或运行时 502 | `nginx -T` 看展开后的配置 |
| `proxy_pass` 指向的端口没人监听 | 502 | 手动 `curl` 上游 |
| `location` 顺序导致正则永远匹配不到 | 请求走错后端 | 第 5 章的匹配实验 |
| `proxy_set_header` 被整体替换 | 上游拿不到 Host | 上游打日志看头部 |
| 证书链不完整 | 部分客户端握手失败 | `openssl s_client -showcerts` |
| `worker_connections` 太小 | 高峰期 `worker_connections are not enough` | 看 error.log |

`nginx -T`（大写）会输出**展开 include 之后**的完整配置，这是排查「include 到底粘了什么」的唯一可靠手段：

```bash
nginx -T | less
nginx -T | grep -n "proxy_set_header"
```

::: tip 上线前的三个动作
1. `nginx -t -c /path/to/new.conf` —— 用新配置做语法检查，不影响运行中的实例。
2. `nginx -T -c /path/to/new.conf | diff - <(nginx -T)` —— 看实际生效的配置差异，比看源文件靠谱。
3. 在预发环境跑一遍真实流量，重点看 `error.log` 的 `warn` 级别——很多配置问题只在这里露头。
:::

---

下一章进入 Nginx 最核心、也最少被讲清楚的部分：11 个请求处理阶段。`rewrite` 为什么不生效、`return` 为什么能跳过鉴权、`try_files` 到底在哪个阶段跑，答案全在那里。
