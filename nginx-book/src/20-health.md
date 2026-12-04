<!-- part: 第五部分　可用性：改配置和挂机器时怎么办 -->
# 第 20 章　健康检查与 DNS：Nginx 不知道你的服务搬走了

一个真实的事故：

上游服务从 Kubernetes 的一个节点迁移到另一个节点，Service 的 ClusterIP 不变，但后端 Pod IP 变了。Nginx 上的配置是：

```nginx
proxy_pass http://backend-svc;
```

`backend-svc` 解析到旧 IP。Pod 迁移后，旧 IP 没了，Nginx 继续往那里发请求，全部 502。

**Nginx 只在启动时解析一次域名**，之后 DNS 怎么变它都不管。

这个行为让很多从「固定 IP 时代」过来的人踩坑，也是 K8s 环境里 Nginx 配置的核心问题之一。

## 20.1 启动时解析一次

```nginx
upstream backend {
    server backend-svc:8080;
}
```

`backend-svc` 在 **master 启动时**解析一次，结果写进内存。之后：

- DNS 记录变了 → Nginx 不知道
- 旧 IP 下线 → Nginx 继续连，全部失败
- `nginx -s reload` → **重新解析**（这是唯一的刷新方式）

验证：

```bash
# 看 Nginx 实际连的 IP
ss -tnp | grep nginx | awk '{print $5}' | sort | uniq -c
```

如果这里显示的 IP 和 `dig backend-svc` 的结果不一致，就是这个问题。

## 20.2 三种解法

**解法一：用变量，强制运行时解析。**

```nginx
server {
    resolver 10.96.0.10 valid=10s ipv6=off;    # CoreDNS 的地址

    location / {
        set $backend "backend-svc.default.svc.cluster.local:8080";
        proxy_pass http://$backend;
    }
}
```

关键点：

- `proxy_pass` 里用了**变量**，Nginx 就不会在启动时解析，而是在每次请求时按 `resolver` 的 TTL 解析。
- 必须配 `resolver`，否则报 `no resolver defined to resolve ...`。
- `valid=10s` 覆盖 DNS 的 TTL，强制 10 秒刷新一次。

代价：**每次请求都要查一次 DNS**（有缓存，但仍有开销）。而且 `proxy_pass` 用变量后，**不能再用 upstream 块**——负载均衡、`keepalive`、`max_fails` 全部失效。

**解法二：商业版的 `resolve` 参数。**

```nginx
upstream backend {
    zone backend 64k;
    server backend-svc:8080 resolve;
    resolver 10.96.0.10 valid=10s;
}
```

`resolve` 让 upstream 里的域名动态解析，同时保留 upstream 的全部能力（负载均衡、健康检查、keepalive）。

开源版不支持这个参数，`nginx -t` 会报 `invalid parameter "resolve"`。

**解法三：OpenResty 的 `balancer_by_lua`。**

用 Lua 从注册中心（Consul、Nacos、K8s API）拉实例列表，动态设置 upstream。这是开源方案里最完整的，但复杂度高。

::: warn K8s 里的 Service DNS
K8s 的 Service 有两种：

- **ClusterIP**：DNS 解析到一个虚拟 IP，kube-proxy 负责转发。这个 IP **不会变**，所以 Nginx 缓存它没问题——后端 Pod 变化由 kube-proxy 处理。
- **Headless Service**（`clusterIP: None`）：DNS 直接返回所有 Pod IP。Pod 变化时记录会变，**这时候 Nginx 的启动时解析就是灾难**。

用 Headless Service 做 upstream 时，必须用解法一或解法二。
:::

## 20.3 被动健康检查的边界

```nginx
upstream backend {
    server 10.0.0.1:8080 max_fails=3 fail_timeout=30s;
    server 10.0.0.2:8080 max_fails=3 fail_timeout=30s;
}
```

回顾第 9 章：这是开源版唯一的健康检查，被动、事后。

它的三个边界：

**边界一：只有「有请求」才会检查。**

如果 30 秒内没有请求打到某个实例，它挂了也不会被发现。低流量时段，第一个用户就是探针。

**边界二：失败判定依赖 `proxy_next_upstream`。**

如果只配了默认的 `error timeout`，上游返回 500 不算失败——`max_fails` 不会累加。

**边界三：恢复靠「放一个请求过去试」。**

`fail_timeout` 到了之后，Nginx 会把请求发给这个实例。如果它还没恢复，这个请求就失败了，然后重新计数。

对于「启动要 60 秒」的应用，`fail_timeout=30s` 会导致每 30 秒牺牲一个请求。

## 20.4 主动检查的替代方案

开源版没有 `health_check`，但可以用三种方式模拟：

**方式一：外部脚本 + 生成配置 + reload**

```bash
#!/bin/bash
# 每 5 秒检查一次，生成 upstream 配置
healthy=()
for ip in 10.0.0.1 10.0.0.2 10.0.0.3; do
    if curl -sf --max-time 2 "http://$ip:8080/health" >/dev/null; then
        healthy+=("server $ip:8080;")
    fi
done

cat > /etc/nginx/conf.d/upstream.conf <<EOF
upstream backend {
    $(printf '%s\n' "${healthy[@]}")
}
EOF

nginx -t && nginx -s reload
```

缺点：每次变化都 reload，频繁变化时会有 reload 风暴。

**方式二：`down` 标记 + 配置热更新**

不删节点，只标记 `down`，改一个字符也要 reload——没有本质区别。

**方式三：OpenResty + lua-resty-healthcheck**

```lua
local healthcheck = require "resty.healthcheck"
local hc = healthcheck.new({ name = "backend", shm = "healthcheck" })
hc:add_target("10.0.0.1", 8080, { check_interval = 2 })
hc:set_callback(function(target, status) ... end)
```

配合 `balancer_by_lua` 动态选节点，能做到秒级摘除，且不 reload。

这是开源方案里最接近商业版的。

## 20.5 一个容易忽略的：上游连接复用与故障转移的冲突

```nginx
upstream backend {
    server 10.0.0.1:8080;
    server 10.0.0.2:8080;
    keepalive 32;
}
```

连接池里存着到 `10.0.0.1` 的连接。这个实例挂了，池子里的连接变成「半开」状态——Nginx 以为可用，发请求时才发现对端已经关闭。

表现：

```text
upstream prematurely closed connection while reading response header
```

然后触发重试（如果配了），请求变慢但成功。

缓解：

- `keepalive_timeout` 设得比上游的空闲超时短（第 4 章）。
- 配 `proxy_next_upstream error timeout`（默认已有）。
- 上游优雅关闭时，先停止 accept 新连接，等一段时间再退出（让池子里的连接自然过期）。

::: tip 一个排查 DNS 问题的方法
```bash
# 看 Nginx 实际连接的 IP
ss -tnp state established '( dport = :8080 )' | awk '{print $5}' | sort | uniq -c

# 看 DNS 现在解析到哪
getent hosts backend-svc

# 对比两者
```

如果不一致，就是「启动时解析」的问题。`nginx -s reload` 能刷新，但下次 DNS 变化又会不一致。
:::

---

下一章讲高可用。单台 Nginx 挂了怎么办——VIP、keepalived、双活，以及最容易被忽略的「脑裂」。
