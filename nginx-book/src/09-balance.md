<!-- part: 第二部分　代理与流量：请求怎么被转出去 -->
# 第 9 章　负载均衡：四种算法与它们的代价

```nginx
upstream backend {
    server 10.0.0.1:8080;
    server 10.0.0.2:8080;
    server 10.0.0.3:8080;
}
```

不写任何算法，就是轮询（round-robin）。

Nginx 开源版提供四种：轮询、`least_conn`、`ip_hash`、`hash`。它们的差别不在「平时怎么分」，而在**节点变化时怎么反应**。

## 9.1 轮询与权重

```nginx
upstream backend {
    server 10.0.0.1:8080 weight=3;    # 处理 3/5 的流量
    server 10.0.0.2:8080 weight=1;
    server 10.0.0.3:8080 weight=1;
    server 10.0.0.4:8080 backup;      # 前三个都挂了才用
    server 10.0.0.5:8080 down;        # 手动下线
}
```

默认是**加权轮询**，而且是「平滑」的：权重 3:1:1 不会出现 `A A A B C` 这种连续命中，而是 `A B A C A`——这是 Nginx 的 `smooth weighted round-robin` 算法，避免瞬时压力集中。

`backup` 和 `down` 是运维的两个开关：

- `backup`：平时不接流量，主组全不可用时才启用。
- `down`：直接排除。改配置时用它做「优雅下线」的第一步。

## 9.2 least_conn：按当前连接数选

```nginx
upstream backend {
    least_conn;
    server 10.0.0.1:8080;
    server 10.0.0.2:8080;
}
```

选当前活跃连接数最少的实例。适合**请求耗时差异大**的场景——轮询会把请求平均分配，但如果有些请求要 100ms、有些要 5 秒，慢请求会堆积在某个实例上，`least_conn` 能自动避开。

不适合的场景：所有请求耗时都很均匀时，`least_conn` 和轮询几乎没差别，还多了统计开销。

## 9.3 ip_hash：同一个 IP 落到同一个实例

```nginx
upstream backend {
    ip_hash;
    server 10.0.0.1:8080;
    server 10.0.0.2:8080;
}
```

算法：取客户端 IPv4 的**前三段**（`/24`）做哈希，IPv6 取前三段（`/64`）。

```text
203.0.113.45  → 取 203.0.113 → hash → 实例 1
203.0.113.99  → 取 203.0.113 → hash → 实例 1   ← 同一个 /24，落同一台
203.0.114.10  → 取 203.0.114 → hash → 实例 2
```

这带来两个问题：

1. **同一个出口 IP 后面的所有用户粘在一起**。公司、学校、运营商 NAT 后面可能有几千人，全落到一台实例。
2. **节点增减时，大量 IP 会重新分配**。因为取模的基数变了。

第 2 点是致命的：加一台机器，可能 50% 的会话失效。

## 9.4 hash：自定义键，可加一致性哈希

```nginx
upstream backend {
    hash $cookie_sessionid consistent;
    server 10.0.0.1:8080;
    server 10.0.0.2:8080;
    server 10.0.0.3:8080;
}
```

不加 `consistent` 时，是「取模」：`hash(key) % N`。N 从 3 变成 4，几乎所有 key 都会换实例。

加了 `consistent`，用一致性哈希环：节点变化时只影响相邻的一段。

实测数据（`nginx-labs/lab4-balance/`，1000 个 key，3 台扩到 4 台）：

| 算法 | 需要迁移的 key 比例 | 说明 |
|---|---|---|
| 取模（`hash` 不带 consistent） | 75.1% | 几乎全变 |
| 一致性哈希（`hash ... consistent`） | 24.6% | 接近理论值 1/(N+1) |
| `ip_hash` | 约 50% | 取模 + /24 聚合，实际取决于 IP 分布 |
| 轮询 | 0%（但无粘性） | 本来就不保证粘性 |

一致性哈希的理论迁移量是 `1/(N+1)`：3 → 4 台时约 25%。实测 24.6%，吻合。

::: note 一致性哈希也有代价
它只保证「大部分 key 不动」，不保证「负载均衡」。

如果 key 分布不均匀（比如某些 sessionid 特别热），一致性哈希环上的虚拟节点不够多，就会出现「一台机器扛 60% 流量」。Nginx 的 `hash ... consistent` 用的是 `ngx_http_upstream_consistent_hash`，每个真实节点只映射到一个点，没有虚拟节点机制——所以它的均衡性不如 Ketama。

流量倾斜明显时，要么换 `least_conn`，要么在应用层做分片（比如把 key 加前缀打散）。
:::

## 9.5 健康检查：开源版只有被动

```nginx
upstream backend {
    server 10.0.0.1:8080 max_fails=3 fail_timeout=30s;
    server 10.0.0.2:8080 max_fails=3 fail_timeout=30s;
}
```

- `max_fails=3`：30 秒内失败 3 次，标记为不可用
- `fail_timeout=30s`：标记后 30 秒内不再尝试；30 秒后放一个请求过去试探（半开）

「失败」的判定取决于 `proxy_next_upstream` 里配了哪些条件。

**这就是开源版的全部健康检查能力：被动、事后、有延迟。**

它的问题很明显：一个实例挂了，要等 3 个真实用户请求失败（每个可能等 60 秒超时），才会被摘掉。这 3 个用户就是「被牺牲的探针」。

商业版（NGINX Plus）有 `health_check` 指令，可以主动探测：

```nginx
# 商业版语法，开源版不支持
health_check interval=5s fails=2 passes=2 uri=/health;
```

开源版的替代方案有三种：

**方案一：外部探测 + 改配置 + reload**

```bash
# 一个脚本，每 5 秒探测一次，失败就调 API 摘节点
curl -sf http://10.0.0.1:8080/health || nginx_api_remove 10.0.0.1
```

需要 `nginx-plus` 的 API 或者自己生成配置再 reload。

**方案二：用 OpenResty / lua-resty-upstream-healthcheck**

```lua
# 在 init_worker 里起一个定时器，主动探测 upstream，用 shared dict 记录状态
# 再配合 balancer_by_lua 动态选择
```

这是开源方案里最成熟的，能实现接近商业版的主动检查。

**方案三：把健康检查交给上游注册中心**

Consul、Nacos、K8s Service 都能做健康检查。让 Nginx 从注册中心拉健康的实例列表（配合 `balancer_by_lua` 或 DNS），而不是自己探测。

::: warn fail_timeout 设太短的副作用
`fail_timeout=30s` 意味着 30 秒后会把请求放给一个可能还没恢复的实例。

如果上游是「启动要 60 秒」的 Java 应用，30 秒的试探会一直失败，然后又被标记 30 秒——形成「每 30 秒牺牲一个请求」的循环。

对启动慢的应用，`fail_timeout` 要设得比启动时间长（比如 120s），或者干脆用主动检查。
:::

## 9.6 一个容易被忽略的配置

```nginx
upstream backend {
    server 10.0.0.1:8080;
    server 10.0.0.2:8080;
    keepalive 64;
    keepalive_requests 1000;
    keepalive_timeout 60s;
}
```

`keepalive` 是**每个 worker** 的池子。4 个 worker × 64 = 256 条上游连接。

如果后端只有 2 个实例，每个实例平均 128 条长连接——有些后端（比如老版本的 Tomcat）对单 IP 的连接数有限制，可能会拒绝。

这种情况要么调小 `keepalive`，要么在后端调大 `maxConnections`。

---

下一章讲缓存。`proxy_cache` 的配置项不多，但「为什么命中率只有 30%」的原因有七八种，而且大部分不在缓存配置里。
