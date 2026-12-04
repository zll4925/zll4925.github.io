<!-- part: 第六部分　运维：配置怎么管、故障怎么查 -->
# 第 22 章　配置管理：从手改到灰度

一个团队有 12 台 Nginx，配置是手工改的。

三个月后，你发现：

- 3 台有 `gzip on`，9 台没有
- 2 台的 `proxy_read_timeout` 是 300s，其余是 60s（某次紧急修复只改了两台）
- 1 台的证书是旧的（续期时漏了）

这不是纪律问题，是流程问题。手工维护 12 份配置，漂移是必然的。

这一章讲怎么把配置变成可管理的东西。

## 22.1 配置进 Git，但不直接部署

```text
nginx-config/
├── conf.d/
│   ├── 00-base.conf
│   ├── 10-upstream.conf
│   └── 20-sites/
│       ├── api.conf
│       └── static.conf
├── snippets/
│   ├── proxy_params.conf
│   └── security_headers.conf
├── templates/
│   └── upstream.conf.tmpl      # 带变量的模板
└── tests/
    └── smoke.sh
```

关键原则：**Git 里的是「源」，机器上的是「产物」**。

直接 `git pull` 到 `/etc/nginx` 的问题：

- 不同环境的 upstream 地址不同（开发、预发、生产）
- 敏感信息（证书路径、内部 IP）不该进仓库
- 没有校验环节，拉下来就是生效状态

正确流程：

```text
Git → CI 渲染（注入环境变量）→ nginx -t 校验 → 分发 → reload → 健康检查
```

## 22.2 模板渲染：三种工具

**方式一：envsubst（最简单）**

```nginx
# upstream.conf.tmpl
upstream backend {
    server ${BACKEND_1};
    server ${BACKEND_2};
    keepalive 64;
}
```

```bash
export BACKEND_1=10.0.0.1:8080
export BACKEND_2=10.0.0.2:8080
envsubst < upstream.conf.tmpl > /etc/nginx/conf.d/upstream.conf
```

坑：`envsubst` 会把**所有** `$xxx` 都替换掉，包括 Nginx 自己的变量（`$host`、`$remote_addr`）。

必须限定要替换的变量：

```bash
envsubst '${BACKEND_1} ${BACKEND_2}' < upstream.conf.tmpl > upstream.conf
```

**方式二：consul-template**

从 Consul 拉服务列表，自动渲染 + reload：

```hcl
{{range service "backend"}}
server {{.Address}}:{{.Port}};
{{end}}
```

服务变化时自动更新配置并触发 reload。这是「服务发现 + 配置管理」的经典组合。

**方式三：confd**

和 consul-template 类似，支持 etcd、Consul、环境变量等多种后端。

## 22.3 灰度：三种分流方式

**方式一：按比例（split_clients）**

```nginx
split_clients "${remote_addr}${http_user_agent}" $variant {
    5%      new_backend;
    *       old_backend;
}

server {
    location / {
        proxy_pass http://$variant;
    }
}
```

特点：

- 基于 hash，**同一个用户稳定落在同一组**（不会这次新、下次旧）
- 比例调整后，部分用户的归属会变（hash 取模的基数变了）
- `$variant` 的值必须是 upstream 名字

**方式二：按 cookie / header（最可控）**

```nginx
map $cookie_canary $backend {
    "1"     new_backend;
    default old_backend;
}
```

测试用户手动带上 `Cookie: canary=1` 就能走新版本。适合「内部员工先试」。

**方式三：按权重（upstream weight）**

```nginx
upstream backend {
    server 10.0.0.1:8080 weight=95;   # 老版本
    server 10.0.0.2:8080 weight=5;    # 新版本
}
```

特点：**同一个用户会在两个版本之间跳**。如果新老版本的行为不一致（比如 session 格式变了），用户会看到错乱。

只适合**无状态**的服务，或者新老版本完全兼容的场景。

::: warn 灰度必须能快速回滚
灰度的价值不在于「慢慢放量」，而在于「出问题时能立刻收回」。

前提是：

1. 新版本部署在独立的 upstream 里（不是替换掉老版本的实例）。
2. 回滚只需要改一个变量（`$variant` 全部指向 old）并 reload。
3. 有明确的判断指标（错误率、延迟、业务指标），不是「看起来没问题」。

如果回滚要重新部署，灰度就失去了意义。
:::

## 22.4 校验：三道关

**第一道：语法。**

```bash
nginx -t -c /etc/nginx/nginx.conf.new
```

只检查语法和文件存在性（第 2 章讲过它的局限）。

**第二道：语义。**

```bash
# 用新配置起一个临时实例，监听高位端口，跑真实请求
nginx -c /etc/nginx/nginx.conf.new -g "pid /tmp/nginx-test.pid;" &
curl -H "Host: api.example.com" http://127.0.0.1:18080/health
```

这一步能发现「语法对但上游不通」「location 匹配错」这类问题。

**第三道：差异审查。**

```bash
diff <(nginx -T) <(nginx -T -c /etc/nginx/nginx.conf.new)
```

看实际生效配置的变化。特别注意：

- `proxy_set_header` 有没有被顶掉（第 2 章）
- `location` 顺序有没有变
- `include` 的文件有没有多/少

## 22.5 配置漂移检测

即使有了流程，也要定期检查「机器上的配置」和「Git 里的配置」是否一致。

```bash
#!/bin/bash
# 每天跑一次，有差异就告警
for host in nginx1 nginx2 nginx3; do
    ssh $host nginx -T 2>/dev/null | grep -v '^#' | grep -v '^$' > /tmp/$host.conf
    if ! diff -q /tmp/$host.conf /tmp/expected.conf > /dev/null; then
        echo "DRIFT: $host"
        diff /tmp/$host.conf /tmp/expected.conf | head -20
    fi
done
```

`nginx -T` 会展开所有 `include`，输出的是「真正生效的配置」——这比对比源文件可靠。

## 22.6 一个可用的目录结构

```text
/etc/nginx/
├── nginx.conf                 # 主配置，只放全局
├── conf.d/
│   ├── 00-base.conf           # 基础参数
│   ├── 10-upstream.conf       # 由模板生成，不手改
│   └── 20-sites/
│       ├── api.conf
│       └── static.conf
└── snippets/
    ├── proxy_params.conf      # 公共 proxy_set_header
    ├── ssl.conf               # 公共 TLS 参数
    └── security.conf          # 安全头
```

`nginx.conf` 里：

```nginx
http {
    include /etc/nginx/conf.d/*.conf;
    include /etc/nginx/conf.d/20-sites/*.conf;
}
```

`proxy_params.conf`：

```nginx
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Request-ID      $request_id;
```

每个 `location` 都 `include` 一次，就避开了「数组指令整体替换」的坑。

::: tip 数字前缀不是装饰
`00-`、`10-`、`20-` 的前缀决定了 `include` 的加载顺序（glob 按字典序）。

顺序会影响：

- `upstream` 必须先定义后使用（虽然 Nginx 允许前向引用，但可读性差）
- `map` 必须在 `server` 之前
- 后加载的同名 `server` 会覆盖先加载的（如果 `server_name` 相同）

用数字前缀，顺序一目了然。
:::

---

下一章是排障。502、504、499 各有一棵判断树，按顺序走一遍，能覆盖 80% 的线上问题。
