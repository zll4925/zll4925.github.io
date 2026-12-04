# 第 18 章　连接与线程模型

"数据库连不上了"——这句话背后可能是连接数打满、线程耗尽、内存不够，或者只是 DNS 解析慢。这一章把连接的生命周期拆开。

## 18.1 一个连接的开销

连接建立时，MySQL 要做：

```text
1. TCP 三次握手
2. 读取客户端证书（如果开 SSL）
3. 认证（查 mysql.user，验证密码）
4. 加载权限（查 mysql.db、mysql.tables_priv 等）
5. 分配线程栈（默认 256KB–1MB）
6. 初始化会话变量
```

第 3、4 步是**查表**。如果 `mysql.user` 表很大，或者没有索引（极少见），每次连接要几毫秒。

第 5 步是**内存**。`thread_stack` 默认 1MB（8.0 是 256KB + 动态），1000 个连接就是 256MB–1GB。

所以：**短连接是灾难**。

```text
QPS 1000，每个请求新建连接
→ 每秒 1000 次 TCP + 认证 + 权限加载
→ 数据库一半的 CPU 花在连接上
```

这就是为什么必须用连接池。

## 18.2 线程模型

```text
连接 → 线程（one-thread-per-connection）
         ↓
     等待请求（阻塞在 socket read）
         ↓
     收到 SQL → 执行 → 返回
         ↓
     等待下一个请求
```

每个连接一个线程，线程在等待时**阻塞**。这带来两个问题：

**问题一：线程数 = 连接数**。1000 个连接 = 1000 个线程，OS 的线程调度开销显著。

**问题二：线程栈占内存**。即使连接空闲，栈也占着。

### 8.0 的改进：线程池

社区版 8.0 没有线程池（企业版有）。但 8.0 优化了线程栈：

```sql
SHOW VARIABLES LIKE 'thread_stack';   -- 默认 1MB（5.7）/ 256KB（8.0 部分版本）
```

Percona 和 MariaDB 提供线程池插件，用"少量线程 + 事件驱动"处理大量连接。

::: note 什么时候需要线程池
当 `Threads_running`（正在执行的线程）远小于 `Threads_connected`（总连接）时，线程池有价值。

比如：500 个连接，但同一时刻只有 20 个在执行。500 个线程里 480 个在阻塞等 socket，浪费内存和调度。

但如果 `Threads_running` 经常接近 `Threads_connected`（说明都在干活），线程池没用——CPU 才是瓶颈。
:::

## 18.3 关键指标

```sql
SHOW STATUS LIKE 'Threads%';
SHOW STATUS LIKE 'Connections';
SHOW STATUS LIKE 'Aborted%';
```

| 指标 | 含义 | 关注点 |
|---|---|---|
| `Threads_connected` | 当前连接数 | 接近 `max_connections` 要告警 |
| `Threads_running` | 正在执行的线程 | 长期 > CPU 核数 × 2，说明有堆积 |
| `Threads_created` | 创建过的线程总数 | 增长快说明连接频繁重建 |
| `Connections` | 累计连接数 | 除以运行时间 = 每秒新建连接数 |
| `Aborted_connects` | 连接失败次数 | 认证失败、超时 |
| `Aborted_clients` | 客户端异常断开 | 应用崩溃、网络问题 |

### 一个判断连接池是否合理的公式

```text
理想连接数 ≈ CPU 核数 × 2 + 磁盘数
```

这不是 MySQL 特有的，是"OLTP 系统并发度"的通用经验值。8 核机器，16–20 个并发连接就能跑满。

**连接数超过这个值，吞吐不会提升，只会增加延迟**（因为线程切换和锁竞争）。

::: warn 一个反直觉的事实
把 `max_connections` 从 500 调到 2000，QPS 不会提升，但**平均延迟会上升**。

因为更多连接意味着更多并发事务，锁竞争加剧，每个事务要等更久。

正确的做法是**减少连接数**（用连接池限制），让每个请求更快完成。
:::

## 18.4 连接池的四个参数

以 HikariCP 为例：

```java
HikariConfig config = new HikariConfig();
config.setMaximumPoolSize(20);        // 最大连接数
config.setMinimumIdle(5);             // 最小空闲
config.setConnectionTimeout(3000);    // 获取连接超时（ms）
config.setMaxLifetime(1800000);       // 连接最大存活（30分钟）
config.setIdleTimeout(600000);        // 空闲超时（10分钟）
config.setValidationTimeout(3000);
```

### `maximumPoolSize` 怎么定

**不是越大越好**。公式：

```text
pool_size = (核心数 × 2) + 有效磁盘数
```

8 核 + SSD，就是 17–18。但实际上：

```text
总连接数 = 应用实例数 × pool_size
```

如果 10 个实例，每个 20，就是 200 个连接。数据库要能承受 200 个并发。

**如果数据库扛不住，应该减少 pool_size，而不是增加数据库连接数**。

### `maxLifetime` 为什么重要

它必须**小于** MySQL 的 `wait_timeout`：

```sql
SHOW VARIABLES LIKE 'wait_timeout';   -- 默认 28800（8小时）
```

如果 `maxLifetime` > `wait_timeout`，连接会被 MySQL 单方面断开，而池子不知道，下次借用时报错。

**推荐**：`maxLifetime` = `wait_timeout` × 0.8。

::: warn 主从切换时的连接问题
切换后，旧连接指向已经挂掉的主库。连接池不会立即感知，要等到用的时候才发现。

所以：
- `maxLifetime` 不要设太长（30 分钟以内）
- 配置 `validationQuery`（比如 `SELECT 1`）和 `testWhileIdle`
- 更好的是用 ProxySQL，让 Proxy 处理切换

第 16 章讲过这个事故：切换 30 秒，应用恢复 5 分钟，就是因为连接池没感知。
:::

## 18.5 `wait_timeout` 与 `interactive_timeout`

两个参数都控制"空闲连接多久被断开"：

| 参数 | 作用对象 |
|---|---|
| `wait_timeout` | 非交互连接（应用连接） |
| `interactive_timeout` | 交互连接（mysql 客户端） |

**坑**：客户端连接时如果带 `CLIENT_INTERACTIVE` 标志，用的是 `interactive_timeout`。很多人只改了 `wait_timeout`，发现不生效，就是因为客户端用了交互模式。

**建议**：两个设成一样，比如 600 秒（10 分钟）。

```ini
wait_timeout = 600
interactive_timeout = 600
```

::: note 设太短的副作用
如果 `wait_timeout` 是 60 秒，而应用的连接池 `maxLifetime` 是 30 分钟，会出现：

```text
连接空闲 61 秒 → MySQL 断开 → 池子还以为有效 → 借用时报 "MySQL server has gone away"
```

所以两个参数必须配合。经验：`wait_timeout` 略大于 `maxLifetime`，或者反过来让 `maxLifetime` 明显小于 `wait_timeout`。
:::

## 18.6 连接数打满怎么办

**现象**：

```text
ERROR 1040 (HY000): Too many connections
```

连 `mysql` 客户端都连不上（因为连接数满了）。

### 紧急处理

MySQL 给超级用户留了一个连接槽（`max_connections + 1`），但前提是你有 `CONNECTION_ADMIN` 权限。

```bash
# 用 root 连（可能也连不上）
mysql -u root -p

# 如果连不上，用 gdb 或者重启
```

8.0 提供了 `admin_port`：

```ini
admin_address = 127.0.0.1
admin_port = 33062
```

通过这个端口连，不受 `max_connections` 限制。

```bash
mysql -h 127.0.0.1 -P 33062 -u root -p
```

连上后：

```sql
-- 看谁占着连接
SELECT user, host, db, command, time, state, info
FROM information_schema.PROCESSLIST
ORDER BY time DESC LIMIT 20;

-- 杀掉空闲连接
SELECT CONCAT('KILL ', id, ';') FROM information_schema.PROCESSLIST
WHERE command = 'Sleep' AND time > 600;

-- 临时提高上限（重启失效）
SET GLOBAL max_connections = 1000;
```

### 根因排查

连接打满通常是这三个原因：

| 原因 | 特征 | 解法 |
|---|---|---|
| 连接泄漏 | `Sleep` 连接持续增长，不释放 | 修应用（忘记 close） |
| 慢查询堆积 | `Threads_running` 高，大量 `Sending data` | 优化 SQL |
| 连接风暴 | `Connections` 速率突增 | 检查是否有重试风暴 |

::: tip 一句话记住
**连接数打满，90% 是应用的问题，不是数据库的。** 先看 `Sleep` 连接有多少、`time` 多长——如果大量 600 秒以上的 Sleep，就是泄漏。
:::

## 18.7 一个真实的连接泄漏

**现象**：每天早上 9 点，连接数从 50 涨到 500，然后报 `Too many connections`。

**排查**：

```sql
SELECT command, COUNT(*), MAX(time) 
FROM information_schema.PROCESSLIST 
GROUP BY command;
```

```text
+---------+----------+-----------+
| command | COUNT(*) | MAX(time) |
+---------+----------+-----------+
| Sleep   |      480 |     32000 |
| Query   |       20 |         3 |
+---------+----------+---------+
```

480 个 Sleep 连接，最长的空闲了 32000 秒（9 小时）。

**根因**：一个报表导出功能，每次导出创建一个连接，但异常分支没有 `close()`。每天早上跑批，泄漏几十个，一周就满了。

**修复**：用 try-with-resources 保证关闭。

```java
try (Connection conn = ds.getConnection();
     PreparedStatement ps = conn.prepareStatement(sql)) {
    // ...
}
```

**加固**：
1. `wait_timeout` 从 8 小时改成 10 分钟（自动清理泄漏连接）
2. 监控 `Threads_connected` 的日环比

## 18.8 本章小结

- 短连接是灾难，必须用连接池。
- 理想连接数 ≈ CPU 核数 × 2 + 磁盘数，超过只会增加延迟。
- `maxLifetime` 必须小于 `wait_timeout`，否则会"MySQL server has gone away"。
- `wait_timeout` 和 `interactive_timeout` 要一起改。
- 连接打满先看 `Sleep` 连接的数量和时长，判断是否泄漏。
- 8.0 的 `admin_port` 能在连接满时救急。

::: do 动手试试
1. 查连接相关指标：
```sql
SHOW STATUS LIKE 'Threads%';
SHOW STATUS LIKE 'Aborted%';
SHOW VARIABLES LIKE '%timeout';
```
2. 统计当前连接的状态分布：
```sql
SELECT command, COUNT(*), MAX(time) FROM information_schema.PROCESSLIST GROUP BY command;
```
3. 算你的 `maxLifetime` / `wait_timeout` 比值，是否小于 1。
:::
