<!-- part: 第一部分　地基：一条 SQL 怎么走完 -->
# 第 1 章　一次查询的一生

一条 `SELECT` 从客户端发出到结果返回，中间要经过至少七个环节。绝大多数"这条 SQL 为什么慢"的问题，答案就藏在这七个环节中的某一个。

这一章不讨论优化，只做一件事：**把路径走一遍**，让你知道每个环节在干什么、可能在哪里卡住。

## 1.1 七层结构

```text
客户端
  │  ① TCP 连接 / 认证 / 权限
  ▼
连接层（Connection Layer）
  │  ② 解析 SQL 文本 → 语法树
  ▼
解析器（Parser）
  │  ③ 语义检查、改写、决定用哪个索引
  ▼
优化器（Optimizer）
  │  ④ 生成执行计划，交给执行器
  ▼
执行器（Executor）
  │  ⑤ 按计划调用存储引擎接口
  ▼
存储引擎（InnoDB）
  │  ⑥ Buffer Pool / 索引 / 锁 / 事务
  ▼
磁盘
```

前四层是 **Server 层**，所有存储引擎共用；第五层往后是**引擎层**，InnoDB、MyISAM、Memory 各有实现。这个分层解释了 MySQL 的很多行为，比如：

- 为什么 `EXPLAIN` 里能看到 `Using filesort`（Server 层做的排序），但看不到"页分裂"（引擎层的事）。
- 为什么有的参数（`sort_buffer_size`）对所有引擎生效，有的（`innodb_buffer_pool_size`）只对 InnoDB 生效。
- 为什么 MyISAM 不支持事务——事务是引擎层实现的，Server 层不管。

## 1.2 第 ① 步：连接

客户端连上来，MySQL 先做三件事：TCP 握手、认证、查权限。

这一步最常见的坑是**连接数**。`max_connections` 默认 151，看起来够用，但每个连接都要占内存：

```text
每连接内存 ≈ (sort_buffer_size + join_buffer_size + read_buffer_size + ...) 
            + 线程栈（默认 256KB~1MB）
```

一个连接按 1MB 估算，500 个连接就是 500MB。1000 个连接，光连接开销就 1GB。这就是为什么"把 max_connections 调到 5000"往往会让服务器更快地 OOM，而不是更能扛。

::: warn 连接不是越多越好
MySQL 的并发模型是**一个连接一个线程**（8.0 之前）。1000 个连接就是 1000 个线程，线程切换的开销会吃掉大量 CPU。真正的解法是**在应用侧用连接池限制并发**，而不是在数据库侧放大上限。

经验值：`max_connections` 设为"应用实例数 × 每实例池大小 × 1.2"，然后监控 `Threads_connected` 和 `Threads_running`。后者长期超过 CPU 核数的 2 倍，说明有慢查询在堆积。
:::

连接建立后，MySQL 会为这个连接分配一块**线程栈**和若干**会话缓冲区**。注意：`sort_buffer_size` 这类参数是**按需分配**的，不是连接一建立就占满。所以"1000 个连接 × 256KB 排序缓冲 = 256MB"这种算法是错的——只有当 1000 个连接同时做排序时才会真的占这么多。但那种情况本身就是灾难。

## 1.3 第 ② 步：解析

SQL 文本进来，先做**词法分析**（切成 token）再**语法分析**（拼成语法树）。

```sql
SELECT id, name FROM users WHERE age > 18 ORDER BY id DESC LIMIT 10
```

解析后得到的是一棵树：

```text
Select
├── fields: [id, name]
├── from: users
├── where: age > 18
├── order: id DESC
└── limit: 10
```

这一步只检查**语法**，不检查表和列是否存在。所以 `SELECT * FROM 不存在的表` 报的是 `Table doesn't exist`，而 `SELEC * FROM users` 报的是 `You have an error in your SQL syntax`——两者发生在不同阶段。

::: note 为什么 SQL 注入防不住"语法合法"的攻击
`' OR 1=1 --` 拼进去之后，整条 SQL 语法完全合法，解析器不会报错。防注入只能靠**参数化查询**，让数据永远不进解析器。这是原理层面的结论，不是"最佳实践"层面的建议。
:::

## 1.4 第 ③ 步：优化器

这是全书最重要的一层，也是第 6 章的主题。这里先建立直觉。

优化器要做的事：**在所有可行的执行方案里，挑一个代价最小的**。它考虑的因素包括：

| 决策 | 例子 |
|---|---|
| 用哪个索引 | 走 `idx_age` 还是 `idx_name`，还是全表扫 |
| 多表连接的顺序 | A join B 还是 B join A |
| 是否用覆盖索引 | 能不能不回表 |
| 是否用临时表 | `GROUP BY` 能不能用索引避免排序 |
| 子查询是否物化 | `IN (子查询)` 转成半连接 |

它的判断依据是**代价模型**：读一页数据算多少成本，读一行索引算多少成本，排序算多少成本。这些系数是硬编码的（`server_cost` 和 `engine_cost` 两张表可以调，但极少有人调）。

关键点：**代价模型依赖统计信息，而统计信息是采样出来的**。默认 `innodb_stats_persistent_sample_pages = 20`，也就是每张表只采 20 个页来估算基数。一张 1000 万行的表，20 个页大概 3000 行——用 3000 行推断 1000 万行的分布，误差可想而知。

这就是"优化器选错索引"的根本原因。第 6 章会详细展开。

## 1.5 第 ④ 步：执行器

执行器拿到执行计划，按计划调用存储引擎的接口。InnoDB 提供给 Server 层的接口叫 **handler API**，核心就几个：

```text
ha_index_init()      打开索引
ha_index_read_map()  按索引读一行
ha_rnd_next()        读下一行（全表扫）
ha_write_row()       写一行
```

一个 `WHERE age > 18` 的查询，执行器大致这样跑：

```text
1. 调用 index_read 定位到第一个 age > 18 的记录
2. 循环调用 index_next 读下一行
3. 每读到一行，回表取 name（如果不是覆盖索引）
4. 判断是否满足其他条件
5. 满足就发给客户端
```

这里有一个常被忽略的细节：**`LIMIT` 是在执行器层截断的，不是引擎层**。所以 `LIMIT 10` 并不意味着"只读 10 行"——如果前 10 行都不满足 `WHERE` 条件，引擎会一直读到满足为止。

## 1.6 第 ⑤ 步：存储引擎

InnoDB 收到"读第 N 行"的请求后，做的事情是：

```text
1. 在 Buffer Pool 里找这个页
2. 找不到 → 从磁盘读进来（可能触发淘汰）
3. 在页内二分查找定位记录
4. 检查 MVCC 可见性（这个版本对我可见吗？）
5. 加锁（如果是 SELECT ... FOR UPDATE）
6. 返回记录
```

第 4 步是 MySQL 和很多数据库不同的地方：**读到的行不一定"存在"**。你读到的可能是一个已经被删除、但对当前事务仍然可见的历史版本。这是 MVCC 的核心，第 8 章详述。

## 1.7 每一步的耗时量级

把上面的流程量化，你就有了一把尺子：

| 环节 | 典型耗时 | 什么时候会变成瓶颈 |
|---|---|---|
| TCP + 认证 | 0.1–1ms | 短连接、连接风暴 |
| 解析 | 10–50μs | 极少成为瓶颈 |
| 优化 | 50–500μs | 表特别多、连接表特别多 |
| 执行（内存命中） | 1–10μs/行 | 扫描行数太多 |
| 执行（磁盘读） | 100μs–10ms/页 | 随机 IO、Buffer Pool 太小 |
| 网络传输 | 取决于结果集大小 | 大结果集、跨机房 |

由此得到一条重要结论：

::: tip 一句话记住
**优化 SQL 的本质是减少"行数"和"页数"，不是减少"语句数"。** 一条扫描 100 万行的 SQL，比 1000 条各扫 1 行的 SQL 慢得多——但后者会被连接和解析开销拖累。真正该做的是让每次访问都只碰必要的行。
:::

## 1.8 用 profiling 验证

MySQL 8.0 提供了 `performance_schema` 和 `SHOW PROFILE`（已废弃但仍可用）。更推荐的是：

```sql
-- 打开性能洞察
SET profiling = 1;
SELECT COUNT(*) FROM orders WHERE status = 'paid';
SHOW PROFILE FOR QUERY 1;
```

输出会告诉你时间花在 `Sending data`、`Sorting result` 还是 `Opening tables` 上。这些状态名的含义在第 19 章有完整对照表。

8.0 更推荐用 `performance_schema.events_statements_history_long`：

```sql
SELECT EVENT_ID, SQL_TEXT, TIMER_WAIT/1e9 AS ms, ROWS_EXAMINED, ROWS_SENT
FROM performance_schema.events_statements_history_long
WHERE SQL_TEXT LIKE '%orders%'
ORDER BY TIMER_WAIT DESC LIMIT 10;
```

`ROWS_EXAMINED / ROWS_SENT` 这个比值是判断索引好坏的**第一指标**。比值接近 1，说明索引精准；比值 1000，说明扫了大量无用行。

## 1.9 本章小结

- 一条 SQL 经过连接、解析、优化、执行、引擎五层，每层都可能成为瓶颈。
- Server 层和引擎层的分界，解释了很多"为什么这个参数对这个引擎无效"的问题。
- 优化器的决策依赖采样统计信息，这是"选错索引"的根源。
- `LIMIT` 在执行器层截断，不代表引擎只读那么多行。
- 判断索引好坏的第一指标是 `ROWS_EXAMINED / ROWS_SENT`。

::: do 动手试试
1. 在真实 MySQL 上执行 `SET profiling = 1;` 然后跑几条不同复杂度的 SQL，看 `SHOW PROFILE` 里时间分布。
2. 查 `SHOW STATUS LIKE 'Handler_read%'`，理解每个计数器对应哪种访问方式：
   - `Handler_read_key`：走索引定位
   - `Handler_read_next`：索引顺序扫描
   - `Handler_read_rnd_next`：全表扫描
3. 对比一条走索引和一条全表的 SQL，看这三个计数器的差异。
:::
