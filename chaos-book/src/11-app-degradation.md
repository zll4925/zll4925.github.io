<!-- part: 四、中间件与依赖故障 -->
# 第 11 章　依赖故障下的应用退化

> 前面三章都在注入"下游怎么坏"。这一章要回答一个更难的问题：**下游坏了，你的应用会怎么死？**大多数应用不是被下游拖死的，是被自己拖死的——重试放大、线程池耗尽、连接池泄漏、缓存击穿。这些失效模式有名字、有模式、可以提前测出来。

## 11.1 依赖失效的六种"自杀方式"

故障从下游传到上游，不是一条直线，而是一个放大器。下面这六种模式，覆盖了 90% 的"下游小故障 → 上游大崩盘"：

| 模式 | 触发条件 | 放大倍数 | 典型症状 |
|---|---|---|---|
| 线程池耗尽 | 同步调用 + 无隔离 | 全额 | 整个服务所有接口 500 |
| 重试风暴 | 重试 + 无退避/无预算 | 3–10 倍 | 下游 QPS 反升 |
| 连接池泄漏 | 异常路径未归还 | 累积 | 慢速枯竭，几小时~几天 |
| 缓存击穿 | 热点 key 失效 | 无上限 | 数据库被打挂 |
| 惊群/重连风暴 | 广播式重连 | 节点数 × 连接数 | 刚恢复又立刻挂 |
| 队列反压 | 无界队列 | 内存打满 | OOM 或 GC 停顿 |

这六种里，**前四种只能靠演练发现**，后两种看监控能发现。

::: tip 一句话记住
下游给你带来的是"延迟"，你自己给自己带来的是"雪崩"。演练的重点不是测下游能扛多少，是测**你的应用在下游变慢时会对自己做什么**。
:::

## 11.2 线程池耗尽：最常见也最致命

### 11.2.1 失效机理

一个典型的 Java Web 应用：

```
Tomcat 线程池 (200)
  └─ 调用 inventory-service（同步 HTTP，超时 10s）
       └─ inventory-service 变慢（每请求 10s）
```

当 inventory 的响应时间从 50ms 变成 10s：
- 每个请求占用 Tomcat 线程 10 秒
- 200 个线程在 10 秒内全部被占满
- 之后的请求**排队**，而不是被拒绝
- 用户看到的是"转圈"，不是"报错"
- 连 `/actuator/health` 也拿不到线程——**健康检查失败，被负载均衡摘掉**

最后一条是最讽刺的：**服务明明还活着，但因为健康检查拿不到线程，被判定为死了**。

```bash
# ═══ 注入：让下游变慢 ═══
# 用 tc 给上游到下游的链路加 9 秒延迟
# 在上游 Pod 内：
tc qdisc add dev eth0 root netem delay 9000ms

# 或者用 HTTPChaos 只延迟特定接口（更精准）
```

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata:
  name: inventory-slow-10s
spec:
  mode: all                    # 打所有副本，保证命中
  selector: { namespaces: [app], labelSelectors: { app: inventory-service } }
  target: Request
  port: 8080
  path: "/api/v1/inventory/*"
  delay: "9s"
  duration: "5m"
```

### 11.2.2 观测：三个数就够

```bash
# ═══ 1. Tomcat 线程池状态（JMX / actuator）═══
curl -s http://order-service:8080/actuator/metrics/tomcat.threads.busy | jq
# {"name":"tomcat.threads.busy","measurements":[{"value":0.0}]}  ← 正常
# {"name":"tomcat.threads.busy","measurements":[{"value":200.0}]} ← 满载

curl -s http://order-service:8080/actuator/metrics/tomcat.threads.config.max | jq
# 200

# ═══ 2. 请求排队数 ═══
curl -s http://order-service:8080/actuator/metrics/tomcat.connections.queue.size | jq
# 队列长度持续增长 = 正在雪崩

# ═══ 3. 端到端延迟 ═══
# 注入前后对比 P99：
# 注入前：180ms
# 注入后：9000ms+（被 downstream 拖住）
```

如果只看这三个数还不够，加上**健康检查的响应时间**：

```bash
# ═══ 关键实验：注入期间健康检查还能不能通 ═══
while true; do
  S=$(date +%s%N)
  CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
         http://order-service:8080/actuator/health 2>/dev/null || echo "TIMEOUT")
  E=$(date +%s%N)
  echo "$(date +%T) code=$CODE cost=$(( (E-S)/1000000 ))ms"
  sleep 1
done

# 预期：
# 00:01:03 code=200 cost=12ms
# 00:01:04 code=200 cost=15ms
# 00:01:12 code=200 cost=2800ms
# 00:01:13 TIMEOUT               ← 健康检查挂了
# 00:01:14 TIMEOUT
```

::: warn 健康检查和业务共用线程池 = 定时炸弹
这是 K8s 环境里最常见的部署缺陷。`/health` 和 `/api` 共用 Tomcat 线程池，业务一卡，健康检查就挂，Pod 被重启。重启后重新接流量，再次被卡住，无限重启。

**正确的做法**：健康检查用独立的端口（`management.server.port=8081`）+ 独立的线程池。这样即使业务线程池打满，健康检查依然能响应，Pod 不会被误杀。
:::

### 11.2.3 隔离与舱壁

修复方向是**舱壁模式（Bulkhead）**：给每个下游一个独立的线程池，一个下游变慢不拖垮其他下游。

```java
// ═══ Resilience4j Bulkhead：给 inventory 调用单独限并发 ═══
@Bean
public Bulkhead inventoryBulkhead() {
    BulkheadConfig config = BulkheadConfig.custom()
        .maxConcurrentCalls(20)        // 同时最多 20 个
        .maxWaitDuration(Duration.ofMillis(0))   // 满了立刻拒绝
        .build();
    return Bulkhead.of("inventory", config);
}

public InventoryResp query(Long skuId) {
    return Bulkhead.decorateSupplier(inventoryBulkhead,
        () -> inventoryClient.get(skuId))
        .get()   // 或使用 Try.ofSupplier
        .orElseGet(() -> InventoryResp.degraded(skuId));
}
```

**演练验证点**：注入 inventory 变慢后，**其他接口（比如查询订单）的成功率是否保持在基线**。

```bash
# ═══ 注入期间并发测两个接口 ═══
for i in $(seq 1 100); do
  curl -s -o /dev/null -w '%{http_code} ' http://order-service:8080/api/v1/orders/1 &
  curl -s -o /dev/null -w '%{http_code} ' http://order-service:8080/api/v1/inventory/1 &
done; wait
# 如果两个都 500 → 没有隔离
# 如果前者 200、后者 503 → 隔离生效
```

## 11.3 重试风暴

### 11.3.1 一个 3 次重试如何变成 27 倍流量

三层调用链 + 每层 3 次重试：

```
A → B → C
A 对 B 重试 3 次
B 对 C 重试 3 次
单次用户请求 → A 发 3 次到 B → B 各发 3 次到 C = 9 次
如果还有 D 层 = 27 次
```

如果 C 的容量是 1000 QPS，用户流量 100 QPS，正常情况下 C 只用 10%。一旦 C 变慢触发全量重试，C 收到的流量是 **900 QPS**——从 10% 利用率瞬间到 90%，而 C 恰好处于"已经变慢"的状态，直接被打垮。

### 11.3.2 注入与观测

```bash
# ═══ 注入：让 C 有 30% 的请求超时 ═══
kubectl apply -f - <<'YAML'
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata:
  name: c-partial-timeout
  namespace: chaos-testing
spec:
  mode: all
  selector: { namespaces: [app], labelSelectors: { app: service-c } }
  target: Request
  port: 8080
  delay: "3s"
  duration: "5m"
YAML

# B 的超时是 2s → 100% 超时 → 全部重试
# ═══ 观察 C 的 QPS ═══
watch -n2 'curl -s "http://prometheus:9090/api/v1/query?query=
sum(rate(http_requests_total{service=\"service-c\"}[1m]))" | jq -r ".data.result[0].value[1]"'
# 注入前：100
# 注入后：300（3 倍放大）
# 如果看到 900，说明有两层重试叠加
```

### 11.3.3 正确的重试姿势

```yaml
# ═══ 好重试的七个要素 ═══
retry:
  maxAttempts: 3                         # 不含首次
  backoff: exponential                   # 指数退避
  initialInterval: 200ms
  multiplier: 2                          # 200 → 400 → 800
  maxInterval: 2s
  randomizedWaitFactor: 0.5              # 抖动，避免同步重试
  retryOn:                               # 只重试可恢复的错误
    - CONNECT_TIMEOUT
    - CONNECT_ERROR
    - HTTP_502
    - HTTP_503
  noRetryOn:
    - HTTP_400                        # 客户端错误，重试无用
    - HTTP_429                        # 限流，重试会加重
    - HTTP_500_with_non_idempotent_call
```

最关键的一条：**重试预算（Retry Budget）**。

```java
// ═══ 简单实现：滑动窗口统计重试比例 ═══
public class RetryBudget {
    private final AtomicLong requests = new AtomicLong();
    private final AtomicLong retries = new AtomicLong();
    private volatile double budgetRatio = 0.1;   // 最多 10% 的流量可以重试

    public boolean allowRetry() {
        long req = requests.get();
        if (req < 100) return true;              // 样本太少，放行
        return (double) retries.get() / req < budgetRatio;
    }
    public void onRequest() { requests.incrementAndGet(); }
    public void onRetry()   { retries.incrementAndGet(); }
}
```

::: tip 一句话记住
重试预算是"最多 10% 的请求可以重试"。它在正常情况下完全不影响，在故障时把放大倍数锁死在 1.1 倍。没有预算的重试，是雪崩的点火器。
:::

## 11.4 连接池泄漏

### 11.4.1 为什么它最隐蔽

线程池打满、缓存击穿都是**分钟级**爆发的，容易定位。连接池泄漏是**小时到天级**的，症状是"运行三天后莫名变慢，重启就好"。

```java
// ═══ 典型泄漏点：异常路径没有 close ═══
public String query(String sql) {
    Connection conn = dataSource.getConnection();   // 借出
    try {
        Statement st = conn.createStatement();
        ResultSet rs = st.executeQuery(sql);
        // 如果 executeQuery 抛异常，下面不会执行
        return rs.getString(1);
    } finally {
        // ❌ 完全没有归还
    }
}

// ═══ 正确写法 ═══
public String query(String sql) {
    try (Connection conn = dataSource.getConnection();
         Statement st = conn.createStatement();
         ResultSet rs = st.executeQuery(sql)) {
        return rs.getString(1);
    }  // try-with-resources 保证归还
}
```

### 11.4.2 注入：制造泄漏

```bash
# ═══ 方法 1：在代码里故意插入一个不 close 的分支（演练专用分支）═══
# 通过 feature flag 控制，只在演练时打开

# ═══ 方法 2：压测放大泄漏速度 ═══
# 正常情况下每 1 万次请求泄漏 1 个连接
# 用压测在 10 分钟内打 100 万请求 → 泄漏 100 个连接
# HikariCP maximumPoolSize=20 → 几分钟就枯竭

# 压测脚本（瞄准会泄漏的那个接口）
hey -n 1000000 -c 50 -m POST \
  -d '{"orderId":"8823"}' \
  http://order-service:8080/api/v1/orders/leaky-path
```

### 11.4.3 观测

```bash
# ═══ HikariCP 指标（最关键的一页）═══
curl -s http://order-service:8080/actuator/metrics/hikaricp.connections.active | jq
curl -s http://order-service:8080/actuator/metrics/hikaricp.connections.idle | jq
curl -s http://order-service:8080/actuator/metrics/hikaricp.connections.pending | jq
curl -s http://order-service:8080/actuator/metrics/hikaricp.connections.timeout | jq

# 泄漏的典型曲线：
#   active:  2 → 5 → 10 → 18 → 20（到达 max 后卡住）
#   idle:    18 → 15 → 10 → 2 → 0
#   pending: 0 → 0 → 0 → 0 → 5 → 30 → 200  ← 这一项开始飙升就是泄漏
#   timeout: 0 → 0 → 0 → 0 → 0 → 3 → 50     ← 开始有人等不到连接
```

```yaml
# ═══ HikariCP 的泄漏检测（必开）═══
hikari:
  maximumPoolSize: 20
  minimumIdle: 5
  connectionTimeout: 3000
  idleTimeout: 600000
  maxLifetime: 1800000
  leakDetectionThreshold: 20000    # 借出超过 20 秒未归还就打印堆栈
```

```
# 日志输出：
[HikariPool-1 housekeeper] WARN com.zaxxer.hikari.pool.ProxyLeakTask 
  - Connection leak detection triggered for 
  com.mysql.cj.jdbc.ConnectionImpl@3f2a1b on thread http-nio-8080-exec-12, 
  stack trace follows
java.lang.Exception: Apparent connection leak detected
    at com.example.OrderService.query(OrderService.java:88)   ← 泄漏点直接指出来
```

::: warn `leakDetectionThreshold` 千万别设太小
设成 2000ms（2 秒），慢查询会被误报成泄漏，日志刷屏。建议值：**业务 P99 × 3**。如果 P99 是 200ms，就设 600ms~1000ms；如果 P99 是 2 秒，就设 10 秒。
:::

## 11.5 缓存击穿、穿透、雪崩

### 11.5.1 三种"缓存失效"的区别

| 名称 | 机理 | 表现 | 防御 |
|---|---|---|---|
| **穿透** | 查不存在的数据，绕过缓存打 DB | 单个 key，持续 | 空值缓存 / 布隆过滤器 |
| **击穿** | 热点 key 过期瞬间，大量请求打 DB | 单个热点 key，瞬时 | 互斥锁 / 逻辑过期 |
| **雪崩** | 大量 key 同时过期，或缓存集群挂 | 全量，瞬时 | 随机 TTL / 多级缓存 / 熔断 |

### 11.5.2 注入击穿

```bash
# ═══ 精确注入：删掉一个热点 key，同时保持高 QPS ═══
# 1. 先确认它是热点
redis-cli --hotkeys            # 需要 maxmemory-policy 是 lfu
# 或看 monitor 采样

# 2. 制造持续流量
hey -n 200000 -c 200 http://order-service:8080/api/v1/products/8823 &

# 3. 在流量中途删掉 key
sleep 5
redis-cli DEL product:8823

# ═══ 观察数据库 QPS ═══
watch -n1 'mysql -e "SHOW GLOBAL STATUS LIKE \"Questions\""'
# 正常：2000/s
# 击穿瞬间：50000/s  ← 数据库被打满
```

**关键观测**：数据库 QPS 的**瞬时尖峰**。缓存击穿的特征是"持续时间短但幅度极大"，可能只有 200ms，但足以让 DB 连接池打满，然后引发后续的连锁反应。

### 11.5.3 注入雪崩

```bash
# ═══ 让大量 key 在同一秒过期 ═══
# 先批量写入相同 TTL 的 key
python3 - <<'PY'
import redis, time
r = redis.Redis(host='10.0.1.20', port=6379, db=11)
pipe = r.pipeline(transaction=False)
base = int(time.time())
for i in range(50000):
    pipe.setex(f'product:{i}', 60, '{"id":%d}' % i)   # 全部 60 秒
pipe.execute()
print('done')
PY

# 60 秒后，5 万个 key 同时失效
sleep 60
# 观察 DB QPS：瞬间从 2000 涨到 200000+
```

**正确做法**：TTL 加随机偏移。

```java
// ═══ 随机 TTL ═══
int baseTtl = 3600;                          // 1 小时
int jitter  = ThreadLocalRandom.current().nextInt(0, 600);   // 0~10 分钟
redis.setex(key, baseTtl + jitter, value);
```

### 11.5.4 注入穿透

```bash
# ═══ 用不存在的 ID 疯狂请求 ═══
for i in $(seq 1 100000); do
  curl -s "http://order-service:8080/api/v1/products/999999$i" > /dev/null
done
# 每个请求都 cache miss + DB miss → DB 承受全部压力

# ═══ 验证防御：有布隆过滤器的话，DB QPS 应该不变 ═══
```

## 11.6 惊群与重连风暴

这是**恢复期**的故障，最容易被忽视：故障期间服务扛住了，恢复的瞬间却被打垮。

### 11.6.1 场景

```
T+0     Redis 主节点挂
T+30    客户端全部连接失败，重试
T+35    哨兵选出新主
T+35    3000 个客户端同时重连
T+35    新主瞬间收到 3000 个 TCP 连接 + 3000 个请求
T+36    新主 CPU 100%，响应变慢
T+37    客户端超时，再次重连
T+38    更糟
```

这个模式叫 **thundering herd（惊群）**，在故障恢复期极其常见。

### 11.6.2 注入与观测

```bash
# ═══ 制造惊群：先断开所有连接，再同时放开 ═══
# 1. 用 iptables 切断所有客户端到 Redis 的连接
ssh redis-client-pool 'for h in $(cat hosts.txt); do
  ssh $h "iptables -A OUTPUT -p tcp --dport 6379 -j REJECT --reject-with tcp-reset"
done'

# 2. 保持 60 秒（客户端重连失败，进入重试循环）

# 3. 同时放开所有客户端
ssh redis-client-pool 'for h in $(cat hosts.txt); do
  ssh $h "iptables -D OUTPUT -p tcp --dport 6379 -j REJECT --reject-with tcp-reset"
done'

# ═══ 观察 Redis 侧 ═══
watch -n0.5 'redis-cli INFO stats | grep -E "total_connections_received|rejected_connections"'
# total_connections_received 会瞬间跳升几千
```

```bash
# ═══ 观察客户端侧的重连曲线（更关键）═══
# 一个良好的客户端应该有：
#   1. 指数退避（不是固定 1 秒重试）
#   2. 抖动（每个实例的重连时间不同）
#   3. 连接数上限

# 检查 Jedis / Lettuce 配置：
#   Lettuce 默认就是指数退避 + 抖动，比较好
#   Jedis 需要自己配
```

### 11.6.3 防御：抖动是唯一解

```java
// ═══ 重连必须加抖动 ═══
public void reconnect() {
    int attempt = 0;
    while (true) {
        try {
            doConnect();
            return;
        } catch (Exception e) {
            attempt++;
            long base = Math.min(1000L * (1L << Math.min(attempt, 6)), 60000L);
            // 关键：±50% 的随机抖动
            long jitter = (long) (base * (ThreadLocalRandom.current().nextDouble() - 0.5));
            sleep(base + jitter);
        }
    }
}
```

::: warn 没有抖动的重试，故障恢复会变成第二次故障
这是最反直觉的：**你修好故障的那一瞬间，是最危险的时刻**。所有客户端在同一秒重连，会让刚恢复的服务再挂一次。

演练必做：故意制造"故障 60 秒后恢复"，然后看恢复后的 10 秒里，服务是否又被打挂。
:::

## 11.7 一次"依赖退化"的完整演练

### 11.7.1 演练矩阵

这是本章最该带走的东西——**一张验证应用退化能力的矩阵**：

| 注入 | 预期行为 | 验收标准 |
|---|---|---|
| 下游延迟 9s | 熔断打开、返回降级数据 | 主接口成功率 > 95% |
| 下游 100% 503 | 熔断快速失败 | 响应时间 < 50ms |
| 下游超时（部分） | 重试 ≤ 2 次 | 下游 QPS 放大 < 1.5× |
| DB 慢查询 3s | 连接池不满 | `hikaricp.connections.pending` = 0 |
| Redis 主切换 | 缓存降级到本地 | 主接口成功率 > 90% |
| 热点 key 删除 | 单请求回源 | DB QPS 尖峰 < 5× |
| 全部恢复 | 无惊群 | 恢复后 30s 内无二次故障 |

### 11.7.2 执行顺序（从轻到重）

```bash
# ═══ Step 1：单点延迟（验证熔断）═══
kubectl apply -f - <<'YAML'
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata: { name: step1-latency, namespace: chaos-testing }
spec:
  mode: all
  selector: { namespaces: [app], labelSelectors: { app: inventory-service } }
  target: Request
  port: 8080
  delay: "9s"
  duration: "3m"
YAML
sleep 180

# ═══ Step 2：全量失败（验证降级）═══
kubectl apply -f - <<'YAML'
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata: { name: step2-error, namespace: chaos-testing }
spec:
  mode: all
  selector: { namespaces: [app], labelSelectors: { app: inventory-service } }
  target: Response
  port: 8080
  replace: { code: 503 }
  duration: "2m"
YAML
sleep 120

# ═══ Step 3：清空故障（验证惊群）═══
kubectl delete chaos HTTPChaos step1-latency step2-error
# 立刻观察恢复曲线
```

### 11.7.3 判读结果

演练后拿到的不是"通过/失败"，而是**一张能力表**：

```
┌──────────────────┬────────┬────────┬──────────────────────┐
│ 能力             │ 基线   │ 实测   │ 结论                  │
├──────────────────┼────────┼────────┼──────────────────────┤
│ 熔断触发         │ 应触发 │ 未触发 │ ❌ 阈值配太高        │
│ 熔断后响应时间   │ <50ms  │ 9032ms │ ❌ fallback 又去调下游│
│ 重试放大倍数     │ <1.5×  │ 3.2×   │ ❌ 三层都在重试       │
│ 连接池 pending   │ 0      │ 0      │ ✅                    │
│ 健康检查可用     │ 是     │ 否     │ ❌ 共用线程池         │
│ 恢复后二次故障   │ 无     │ 有     │ ❌ 重连无抖动         │
└──────────────────┴────────┴────────┴──────────────────────┘
```

这张表比任何演练报告都有价值——它直接告诉你接下来该改哪几行代码。

## 11.8 本章小结

依赖故障下的应用退化，本质是一个问题：

> **当下游变慢或失败时，你的应用会不会带着更大的伤害回敬它？**

六种自毁模式，每一种都有明确的注入方法和观测点。最重要的是三条：

1. **线程池耗尽是最常见的死法**，而且会连带把健康检查一起拖死，导致 Pod 被误杀重启。
2. **重试是双刃剑**，没有预算的重试会把 30% 的故障放大成 100% 的雪崩。
3. **恢复时刻比故障时刻更危险**，没有抖动的重连会让刚恢复的服务再挂一次。

第四部分（中间件与依赖故障）到此结束。我们已经覆盖了 Redis、MySQL、Kafka、RabbitMQ、RPC，以及应用侧的退化。接下来进入第五部分：**组织与流程**——因为再好的实验，如果不能常态化、不能被人执行、不能沉淀成知识，就只是一次表演。
