<!-- part: 二、Redis -->

# 第 7 章　缓存三大问题：穿透、击穿、雪崩

> 这三个词经常被混用。它们的区别很明确：
> **穿透**是“查不存在的数据”，**击穿**是“一个热点 key 失效”，**雪崩**是“大批 key 同时失效”。
> 三个问题的解法完全不同，用错方案不但没用，还会加重故障。

## 7.1 三者的界定

```text
穿透（Penetration）
  请求的 key 在缓存和数据库里都不存在
  → 每次请求都穿透到数据库
  → 数据库承受了"本不该有"的查询

击穿（Breakdown）
  一个极热的 key 突然失效（过期/被淘汰）
  → 瞬间大量请求同时发现缓存 miss
  → 全部去查数据库同一个 key

雪崩（Avalanche）
  大量 key 在同一时刻失效，或缓存服务整体不可用
  → 所有请求同时穿透
  → 数据库被瞬间打满
```

**一张表分清**：

| | 涉及 key 数 | 数据是否存在 | 数据库压力 | 持续时间 |
|---|---|---|---|---|
| 穿透 | 多（攻击者构造） | **不存在** | 持续、稳定 | 长期 |
| 击穿 | **1 个** | 存在 | 瞬间极高 | 毫秒–秒级 |
| 雪崩 | 大量 | 存在 | 瞬间极高 | 秒–分钟级 |

## 7.2 穿透：两种成因与三种解法

### 成因一：恶意的无效请求

```text
攻击者用 ID = -1, -2, 999999999 等不存在的值刷接口
每次都绕过缓存（因为查不到就不缓存）
直接打数据库
```

```text
特征：数据库 QPS 高，但慢查询日志里全是主键查询（本该很快）
      缓存命中率明显下降
      请求参数有明显规律
```

### 成因二：业务本身有大量无效查询

```text
场景：用户注册后跳转到详情页，此时异步任务还没写入数据库
      → 查不到 → 缓存 miss → 查库 → 还是查不到 → 不缓存
      → 用户刷新 → 再来一遍
```

### 解法一：缓存空值

```python
def get_user(user_id):
    key = f"user:{user_id}"
    cached = redis.get(key)
    if cached is not None:
        return json.loads(cached) if cached != "NULL" else None

    user = db.query_user(user_id)
    if user is None:
        # 缓存空值，TTL 短一些（比如 60 秒）
        redis.setex(key, 60, "NULL")
        return None

    redis.setex(key, 3600, json.dumps(user))
    return user
```

**优点**：简单，直接把穿透挡住。

**缺点**：

```text
① 大量不同的无效 key 会占满缓存（攻击者用随机 ID 就是内存攻击）
② 数据写入后，空值缓存还在（要等 60 秒或主动删）
```

**针对缺点 ①**：限制空值缓存的总量，或者用布隆过滤器（解法二）。

### 解法二：布隆过滤器

```text
原理：
  一个位数组 + N 个哈希函数
  写入：把 key 用 N 个哈希算出 N 个位置，全置 1
  查询：算出 N 个位置，如果有任何一个为 0 → 一定不存在
                        如果全部为 1 → 可能存在（有误判）

特点：
  ✓ 判断"不存在"是 100% 准确的
  ✗ 判断"存在"有误判率（假阳性）
  ✗ 不支持删除（标准布隆过滤器）
  ✓ 内存极省：1 亿条数据，1% 误判率，约 114MB
```

```python
# Redis 原生布隆过滤器（RedisBloom 模块 / Redis Stack）
import redis
r = redis.Redis()

# 创建（容量 100 万，误判率 0.1%）
r.execute_command('BF.RESERVE', 'user_filter', 0.001, 1000000)

# 写入
r.execute_command('BF.ADD', 'user_filter', 'user:1')

# 查询
exists = r.execute_command('BF.EXISTS', 'user_filter', 'user:1')
# 0 = 一定不存在 → 直接返回 None，不查数据库
# 1 = 可能存在 → 继续走缓存 → 数据库

def get_user(user_id):
    if not r.execute_command('BF.EXISTS', 'user_filter', f'user:{user_id}'):
        return None      # 100% 准确拦截

    key = f'user:{user_id}'
    cached = r.get(key)
    if cached:
        return json.loads(cached)

    user = db.query_user(user_id)
    if user:
        r.setex(key, 3600, json.dumps(user))
    return user
```

**布隆过滤器的三个运维问题**：

```text
① 数据删除后过滤器没删 → 已删除的 ID 还能"可能存在"
   解法：用 Counting Bloom 或定期重建

② 误判率随数据量增长 → 容量估小了，误判率会飙升
   解法：预留 2–3 倍容量

③ 全量数据量大（比如上亿用户），重建过滤器很慢
   解法：用 RedisBloom 的 SCANDUMP/LOADCHUNK 做增量持久化
```

```bash
# 查看过滤器状态
redis-cli BF.INFO user_filter
# Capacity: 1000000
# Size: 500000
# Number of filters: 1
# Number of items inserted: 500000
# Expansion rate: 2
```

### 解法三：接口层参数校验

```python
# 最简单的第一道防线
def get_user(user_id: int):
    if user_id <= 0 or user_id > 10_000_000_000:
        return None     # 直接拒绝，连缓存都不查
    ...
```

**这条看起来“太简单不算方案”，但它挡住了 80% 的恶意扫描**。攻击者用 `-1`、`999999999999` 这种值，根本走不到后面。

## 7.3 击穿：一个 key 引发的血案

### 场景

```text
一个商品详情页，QPS 8 万
缓存 key 商品 ID = 10001，TTL 30 分钟
QPS 8 万意味着每秒有 8 万个请求在查这个 key

第 30 分钟，key 过期
接下来 10 毫秒内，800 个请求同时发现 miss
→ 800 个请求同时查数据库同一个主键
→ 数据库这 800 个查询排队
→ 加上其他请求，数据库连接池瞬间打满
```

**注意：只有 1 个 key 失效，但能打垮数据库。**

### 解法一：互斥锁（只让一个请求去查）

```python
import redis, json, time

def get_product(pid):
    key = f'product:{pid}'
    cached = redis.get(key)
    if cached:
        return json.loads(cached)

    lock_key = f'lock:product:{pid}'
    # SET NX EX 是原子的
    if redis.set(lock_key, '1', nx=True, ex=3):
        try:
            # 双重检查：可能在等锁期间已经被别人填了
            cached = redis.get(key)
            if cached:
                return json.loads(cached)

            product = db.query_product(pid)
            redis.setex(key, 1800, json.dumps(product))
            return product
        finally:
            redis.delete(lock_key)
    else:
        # 没抢到锁，短暂等待后重试
        for _ in range(20):
            time.sleep(0.05)
            cached = redis.get(key)
            if cached:
                return json.loads(cached)
        # 等不到，降级：返回旧数据或默认值
        return get_fallback(pid)
```

**关键细节**：

```text
① 锁的 TTL 必须短（3 秒），否则第一个请求挂了锁不释放 → 死锁
② 必须双重检查，否则等待期间别人已经填好了，你又查一遍
③ 等待方不能无限等，必须有降级
④ 锁的粒度是这个 key，不是全局锁
```

### 解法二：逻辑过期（不真正过期）

```python
def get_product(pid):
    key = f'product:{pid}'
    raw = redis.get(key)
    if raw:
        data = json.loads(raw)
        if data['expire_at'] > time.time():
            return data['payload']
        # 逻辑过期了，但物理还在 → 后台异步刷新，先返回旧值
        trigger_async_refresh(pid)
        return data['payload']

    # 连物理缓存都没有 → 走同步加载
    return load_and_cache(pid)
```

```text
优点：
  ✓ 永不 cache miss（只要物理 key 在）
  ✓ 刷新是异步的，请求永不被阻塞
  ✓ 数据库压力完全可控

缺点：
  ✗ 会返回过期数据（业务要能接受）
  ✗ 需要额外维护 expire_at 字段
  ✗ 刷新失败时会一直返回旧数据（需要监控）
```

**异步刷新的实现**：

```python
def trigger_async_refresh(pid):
    # 用 Redis 的 set NX 做"只让一个人刷新"
    if redis.set(f'refresh:product:{pid}', '1', nx=True, ex=10):
        executor.submit(do_refresh, pid)

def do_refresh(pid):
    try:
        product = db.query_product(pid)
        redis.set(f'product:{pid}', json.dumps({
            'payload': product,
            'expire_at': time.time() + 1800
        }))
    except Exception as e:
        log.error(f'refresh failed: {pid}', e)
        # 注意：不要删 key，让它继续返回旧数据
```

### 解法三：热点数据永不过期 + 主动更新

```text
适用于：数据量不大、更新有明确触发点的场景（比如运营后台改价）

做法：
  1. 缓存不设 TTL
  2. 数据变更时，主动更新缓存（而不是删除）
  3. 有个兜底的定时全量刷新任务
```

**为什么主动更新比删除更好**：

```text
删除：变更是"删缓存"，下一次读会 miss → 一个请求查库 → 击穿风险
更新：变更是"写缓存"，下一次读直接命中 → 无 miss
```

**但主动更新有两个坑**：

```text
坑一：并发更新导致旧数据覆盖新数据
  线程 A 读数据库（旧值），线程 B 改数据库（新值）并写缓存
  线程 A 写缓存（旧值）→ 缓存里是旧值，直到下次更新
  解法：用版本号/CAS，或者加短 TTL 兜底

坑二：更新失败怎么办
  更新缓存失败 → 缓存里还是旧值，且不会过期 → 永久错误
  解法：必须有兜底 TTL（比如 24 小时）
```

## 7.4 雪崩：批量失效与服务不可用

### 成因

```text
① 批量 key 同时过期（最常见）
   凌晨 0 点统一刷新的"日缓存"
   某个定时任务批量预热
   TTL 都是固定的 3600 秒，同一批数据同时写入 → 同时过期

② 缓存服务整体不可用
   Redis 主库挂了，切换 30 秒
   Cluster 某个节点挂了，它负责的 1/3 槽不可用
   网络分区导致大面积不可达

③ 缓存被清空
   FLUSHALL 误操作
   内存满 + 淘汰策略不当，热 key 被淘汰
```

### 解法一：TTL 加随机抖动

```python
# 最便宜、最有效的一招
BASE_TTL = 3600
ttl = BASE_TTL + random.randint(-BASE_TTL // 10, BASE_TTL // 10)
redis.setex(key, ttl, value)
```

```lua
-- 更精确：在 Redis 侧算，避免客户端时钟问题
local base = tonumber(ARGV[1])
local jitter = math.random(0, math.floor(base / 5))   -- 0-20%
redis.call('SETEX', KEYS[1], base + jitter, ARGV[2])
return base + jitter
```

**效果**：

```text
不加抖动：10000 个 key 在同一秒过期 → 那一秒 10000 个查库
加 20% 抖动：10000 个 key 分散在 4320 秒内 → 平均每秒 2.3 个
```

### 解法二：多级缓存

```text
请求 → 本地缓存（Caffeine / Guava，毫秒级）
      ↓ miss
      → Redis（几毫秒）
      ↓ miss
      → 数据库
```

**本地缓存的关键参数**：

```java
Caffeine.newBuilder()
    .maximumSize(100_000)
    .expireAfterWrite(30, TimeUnit.SECONDS)     // 短 TTL
    .refreshAfterWrite(10, TimeUnit.SECONDS)     // 异步刷新
    .recordStats()
    .build();
```

```text
为什么本地缓存 TTL 要短（30 秒）：
  多实例之间的本地缓存不一致，TTL 越长不一致越久
  30 秒的不一致，多数业务能接受

为什么用 refreshAfterWrite 而不是 expireAfterWrite：
  expire：到点删除，下次读要同步加载（击穿）
  refresh：到点后仍返回旧值，异步加载（无击穿）
```

**多级缓存的核心价值**：Redis 整体不可用时，本地缓存还能扛一段时间。

```text
Redis 挂 30 秒：
  无本地缓存 → 100% 流量打数据库 → 数据库崩
  有本地缓存（命中率 60%）→ 40% 打数据库 → 也许能扛
```

### 解法三：限流与降级

```python
# 数据库前的最后一道闸
from redis import Redis
r = Redis()

def acquire_db_token(key, limit=500, window=1):
    """令牌桶：每秒最多 500 个请求到数据库"""
    now = int(time.time())
    pipe = r.pipeline()
    pipe.incr(f'qps:{key}:{now}')
    pipe.expire(f'qps:{key}:{now}', window * 2)
    count, _ = pipe.execute()
    return count <= limit

def get_product(pid):
    cached = redis.get(f'product:{pid}')
    if cached:
        return json.loads(cached)

    if not acquire_db_token('product'):
        # 超限 → 降级
        return get_stale_or_default(pid)

    return load_from_db(pid)
```

**降级返回什么**：

```text
优先级从高到低：
① 本地缓存里的旧值
② Redis 里带逻辑过期的旧值
③ 静态兜底数据（比如"商品信息加载中"）
④ 明确的错误（让前端展示友好提示，而不是白屏）
```

### 解法四：缓存预热

```python
# 服务启动时不接流量，先预热
# K8s 的 readinessProbe 要等预热完才通过

@app.on_event("startup")
async def warmup():
    keys = get_hot_keys()      # 从访问日志/监控里取 Top N
    for k in keys:
        try:
            load_and_cache(k)
        except Exception as e:
            log.warning(f'warmup failed: {k}')
    app.state.ready = True

@app.get("/health/ready")
def ready():
    return {"ready": getattr(app.state, 'ready', False)}
```

```yaml
# K8s 配置
readinessProbe:
  httpGet:
    path: /health/ready
    port: 8080
  initialDelaySeconds: 10
  periodSeconds: 5
  failureThreshold: 30       # 允许 150 秒的预热时间
```

**预热的坑**：如果 20 个实例同时重启，会同时预热，把数据库打满。要加**预热限速 + 错峰**。

## 7.5 三个问题的防护矩阵

| 防护手段 | 穿透 | 击穿 | 雪崩 |
|---|---|---|---|
| 参数校验 | ✓ | | |
| 缓存空值 | ✓ | | |
| 布隆过滤器 | ✓ | | |
| 互斥锁 | | ✓ | |
| 逻辑过期 | | ✓ | |
| 主动更新 | | ✓ | |
| **TTL 抖动** | | | ✓ |
| **多级缓存** | | | ✓ |
| 限流降级 | | ✓ | ✓ |
| 缓存预热 | | ✓ | ✓ |
| 熔断 | | | ✓ |

**必做的三项**（成本最低、收益最高）：

```text
① TTL 全部加抖动 —— 一行代码，挡住雪崩
② 参数校验 —— 十行代码，挡住穿透
③ 数据库前限流 —— 一个中间件，挡住所有极端情况
```

## 7.6 一个完整的示例

把上面所有手段串起来，一个"能扛住各种情况"的读取路径：

```python
import json, time, random, logging
from redis import Redis
from cachetools import TTLCache

r = Redis(decode_responses=True)
local = TTLCache(maxsize=50_000, ttl=30)

def get_product(pid: int):
    # ① 参数校验：挡掉明显非法的
    if not isinstance(pid, int) or pid <= 0 or pid > 10**11:
        return None

    cache_key = f'product:{pid}'

    # ② 本地缓存：最快，扛住 Redis 故障
    if cache_key in local:
        return local[cache_key]

    # ③ Redis 读
    try:
        raw = r.get(cache_key)
    except Exception as e:
        logging.warning(f'redis get failed: {e}')
        raw = None       # Redis 挂了，继续往下走（打到数据库，但有限流兜底）

    if raw:
        if raw == 'NULL':
            return None
        data = json.loads(raw)
        # 逻辑过期检查
        if data.get('_exp', 0) < time.time():
            async_refresh(pid)      # 后台刷新，先返回旧值
        local[cache_key] = data['v']
        return data['v']

    # ④ 布隆过滤器：挡掉不存在的（如果启用了）
    try:
        if r.execute_command('BF.EXISTS', 'product_bf', str(pid)) == 0:
            return None
    except Exception:
        pass    # 过滤器不可用就跳过

    # ⑤ 限流：数据库前的闸门
    if not acquire_db_token('product', limit=500):
        return None     # 或者返回兜底

    # ⑥ 互斥锁：只让一个请求查库
    lock_key = f'lock:product:{pid}'
    if not r.set(lock_key, '1', nx=True, ex=3):
        # 没抢到锁，等别人填好
        for _ in range(10):
            time.sleep(0.05)
            raw = r.get(cache_key)
            if raw and raw != 'NULL':
                data = json.loads(raw)
                local[cache_key] = data['v']
                return data['v']
        return None

    try:
        # 双重检查
        raw = r.get(cache_key)
        if raw and raw != 'NULL':
            data = json.loads(raw)
            local[cache_key] = data['v']
            return data['v']

        product = db.query_product(pid)

        if product is None:
            # 缓存空值，短 TTL
            r.setex(cache_key, 60, 'NULL')
            return None

        # TTL 加抖动
        ttl = 1800 + random.randint(-180, 180)
        r.setex(cache_key, ttl, json.dumps({
            'v': product,
            '_exp': time.time() + ttl
        }))
        local[cache_key] = product
        return product
    finally:
        r.delete(lock_key)
```

**这个函数里每一条 `try/except` 都是故意的**——缓存层不该成为“因为缓存挂了所以业务挂了”的原因。

::: tip 一句话记住
**穿透靠"不该查的不查"，击穿靠"只让一个人查"，雪崩靠"别让它们同时失效"。**
三者的解法没有重叠，搞混了就是白干。
:::

::: warn 小心踩坑
- **`SETNX` + `EXPIRE` 两条命令不是原子的**，中间挂了就是死锁。用 `SET k v NX EX 3`。
- **布隆过滤器不支持删除**，数据删了过滤器还会说"可能存在"。
- **逻辑过期会返回旧数据**，业务必须能接受；并且要监控"刷新失败"。
- **本地缓存的多实例不一致**是必然的，TTL 别设太长。
- **预热不加限速会打垮数据库**，20 个实例同时启动等于 20 倍压测。
:::

::: note 补充说明
Redis 6.2 之后 `SET` 的 `NX`/`EX` 组合是官方推荐写法，替代 `SETNX` + `EXPIRE`。同样，`GETEX`（读并设置过期）和 `GETDEL`（读并删除）也在 6.2 引入，能在一次往返里完成“读+改 TTL”，对热点数据的滑动过期很有用。
:::

::: do 动手试试
用一个小脚本模拟“击穿”，观察有无互斥锁的差异：

```python
import time, threading, random
from redis import Redis

r = Redis(decode_responses=True)
r.flushdb()

db_calls = {'n': 0, 'lock': threading.Lock()}

def fake_db(pid):
    with db_calls['lock']:
        db_calls['n'] += 1
    time.sleep(0.1)      # 模拟数据库 100ms
    return {'id': pid, 'name': 'p' + str(pid)}

def get_without_lock(pid):
    k = f'p:{pid}'
    v = r.get(k)
    if v: return v
    d = fake_db(pid)
    r.setex(k, 60, str(d))
    return d

def run_no_lock():
    db_calls['n'] = 0
    r.flushdb()
    ts = [threading.Thread(target=get_without_lock, args=(1,)) for _ in range(200)]
    [t.start() for t in ts]; [t.join() for t in ts]
    print('无锁：数据库被调用', db_calls['n'], '次')

# 再加一个"有锁"版本（用 GET_FROM_DB_LOCK 的思路）对比
run_no_lock()
# 预期：200 次（全部穿透）
```
:::
