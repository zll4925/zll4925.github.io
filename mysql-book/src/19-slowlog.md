# 第 19 章　慢查询定位：从日志到火焰图

慢查询优化是运维日常里最高频的工作。但大部分人的流程是错的：先看慢日志 → 找到最慢的 SQL → 加索引。

正确流程应该是：**先确认它是不是真的"慢查询"，再确认它是不是"值得优化"，最后才动手。**

因为一条每天执行 1 次、耗时 3 秒的报表 SQL，和一条每秒执行 1000 次、耗时 50ms 的 SQL，后者的总耗时是前者的 16000 倍。

## 19.1 慢查询日志

```ini
slow_query_log = ON
slow_query_log_file = /var/log/mysql/slow.log
long_query_time = 1              # 超过 1 秒记录
log_queries_not_using_indexes = OFF   # 别开，会刷爆日志
```

`log_queries_not_using_indexes` 看起来很有用，但它会记录所有没走索引的查询——包括那些"扫 10 行小表"的。生产环境开了，日志一天几十 GB，反而没人看。

更好的做法是用 `min_examined_row_limit` 过滤：

```ini
min_examined_row_limit = 1000    # 扫描少于 1000 行的不记录
```

### 日志格式

```text
# Time: 2026-12-03T14:32:11.123456+08:00
# User@Host: app[app] @ 10.0.0.5 []  Id: 12345
# Query_time: 3.245678  Lock_time: 0.000123 Rows_sent: 20  Rows_examined: 480000
SET timestamp=1764743531;
SELECT * FROM orders WHERE shop_id = 100 AND status = 2 ORDER BY created_at DESC LIMIT 20;
```

关键字段：

| 字段 | 含义 | 判断 |
|---|---|---|
| `Query_time` | 总耗时 | — |
| `Lock_time` | 等锁时间 | 占比高 → 锁问题 |
| `Rows_sent` | 返回行数 | — |
| `Rows_examined` | 扫描行数 | 与 `Rows_sent` 的比值是关键 |

**`Rows_examined / Rows_sent` 是判断索引好坏的黄金指标**：

```text
比值 = 1       → 完美（精准定位）
比值 = 10      → 可接受
比值 = 1000    → 索引有问题
比值 = 100000  → 严重问题，全表扫
```

上面这条：480000 / 20 = **24000**，典型的问题 SQL。

## 19.2 用 `mysqldumpslow` 聚合

原始慢日志是逐条的，几千行看不出规律。先聚合：

```bash
mysqldumpslow -s t -t 20 /var/log/mysql/slow.log
```

```text
Count: 1523  Time=3.24s (4936s)  Lock=0.00s (0s)  Rows=20.0 (30460), app[app]@10.0.0.5
  SELECT * FROM orders WHERE shop_id = N AND status = N ORDER BY created_at DESC LIMIT N
```

`-s t` 按总耗时排序（`at` 平均、`c` 次数、`r` 返回行数），`-t 20` 取前 20。

**注意 `Count` 列**。如果一条 SQL 平均只要 10ms，但 Count 是 100 万，总耗时 10000 秒，它比一条 3 秒但只跑 1 次的 SQL 重要得多。

```bash
# 按总耗时排序（默认）
mysqldumpslow -s t -t 20 slow.log

# 按执行次数排序
mysqldumpslow -s c -t 20 slow.log
```

## 19.3 用 `pt-query-digest` 做专业分析

`mysqldumpslow` 太简单。`pt-query-digest` 能做**指纹聚合**（把参数不同的同一条 SQL 归为一类）并给出详细报告。

```bash
pt-query-digest /var/log/mysql/slow.log > report.txt
```

报告结构：

```text
# 1.2s user time, 30ms system time, 25.36M rss, 98.12M vsz
# Overall: 12.34k total, 5 unique, 0.02 QPS, 0.45x concurrency
# Time range: 2026-12-01 00:00:00 to 2026-12-03 14:00:00

# Profile
# Rank Query ID           Response time   Calls R/Call  V/M   Item
# ==== ================== =============== ===== ======= ===== ============
#    1 0x8A3B...          4500.0000 36.5%  1200  3.7500  0.02 SELECT orders
#    2 0x2C1D...          3200.0000 26.0% 15000  0.2133  0.05 SELECT users
```

**核心看三列**：

- `Response time` + 百分比：总耗时占比
- `Calls`：执行次数
- `R/Call`：平均每次耗时

第 1 名：1200 次 × 3.75 秒 = 4500 秒
第 2 名：15000 次 × 0.21 秒 = 3200 秒

两者总耗时接近，但优化策略完全不同：
- 第 1 名：单次太慢，要优化 SQL/索引
- 第 2 名：单次还行但太频繁，要考虑缓存或减少调用

::: tip 一句话记住
**优化优先级 = 总耗时占比 × 优化难度倒数。** 先做"总耗时高且容易优化"的，不要盯着"单次最慢"的。
:::

## 19.4 一条慢 SQL 的诊断流程

拿到一条慢 SQL，按这个顺序：

### 第 1 步：看执行计划

```sql
EXPLAIN SELECT ...;
```

重点看：
- `type`：是不是 `ALL` 或 `index`
- `key`：是不是 `NULL`
- `rows`：估算扫描行数
- `Extra`：有没有 `Using filesort` / `Using temporary`

### 第 2 步：看真实行数

```sql
EXPLAIN ANALYZE SELECT ...;
```

对比 `rows`（估算）和 `actual rows`（真实）。差 10 倍以上，说明统计信息有问题。

### 第 3 步：看实际耗时分布

```sql
SET profiling = 1;
SELECT ...;
SHOW PROFILE FOR QUERY 1;
```

```text
+----------------------+----------+
| Status               | Duration |
+----------------------+----------+
| starting             | 0.000045 |
| checking permissions | 0.000008 |
| Opening tables       | 0.000021 |
| optimizing           | 0.000015 |
| statistics           | 0.000032 |
| preparing            | 0.000018 |
| executing            | 0.000003 |
| Sending data         | 3.245123 |   ← 99% 在这里
| end                  | 0.000012 |
+----------------------+----------+
```

`Sending data` 占了 99%。这个状态名的含义是"**从引擎读数据并发送给客户端**"，它包含了引擎层的读取时间。

### 第 4 步：定位到具体原因

| 现象 | 原因 |
|---|---|
| `Sending data` 占比高 + `Rows_examined` 大 | 索引问题，扫太多行 |
| `Sending data` 占比高 + `Rows_examined` 小 | 回表太多，或大字段 |
| `Sorting result` 占比高 | `Using filesort`，排序没走索引 |
| `Creating tmp table` 占比高 | 临时表，`GROUP BY` 或子查询 |
| `Lock_time` 占比高 | 锁等待 |
| `Copying to tmp table` 占比高 | 临时表太大，写磁盘 |

## 19.5 五个典型模式

### 模式 1：`SELECT *` + 大字段

```sql
SELECT * FROM articles WHERE user_id = 100;
```

表里有 `content LONGTEXT`，平均 100KB/行。返回 20 行 = 2MB 传输。

**优化**：

```sql
SELECT id, title, created_at FROM articles WHERE user_id = 100;
```

减少 99% 的 IO 和网络传输。

### 模式 2：深分页

```sql
SELECT * FROM orders ORDER BY id LIMIT 1000000, 20;
```

MySQL 要扫描 100 万零 20 行，丢弃前 100 万行。

**优化**：

```sql
-- 方案 A：记住上次的 id（游标分页）
SELECT * FROM orders WHERE id > 1000000 ORDER BY id LIMIT 20;

-- 方案 B：延迟关联
SELECT o.* FROM orders o
JOIN (SELECT id FROM orders ORDER BY id LIMIT 1000000, 20) t ON o.id = t.id;
```

方案 B 的原理：子查询只取 id（覆盖索引，不回表），拿到 20 个 id 后再回表。扫描量还是 100 万，但少了 100 万次回表。

### 模式 3：`COUNT(*)` 大表

```sql
SELECT COUNT(*) FROM orders WHERE status = 2;
```

InnoDB 没有"行数缓存"（MyISAM 有），必须真的数。

**优化**：
- 用近似值：`SHOW TABLE STATUS` 的 `Rows`（误差 30–50%）
- 维护计数表（写时 +1）
- 用 Redis 计数

### 模式 4：`OR` 导致索引失效

```sql
SELECT * FROM orders WHERE user_id = 100 OR shop_id = 200;
```

**优化**：

```sql
SELECT * FROM orders WHERE user_id = 100
UNION ALL
SELECT * FROM orders WHERE shop_id = 200 AND user_id != 100;
```

### 模式 5：隐式类型转换

```sql
-- phone 是 VARCHAR
SELECT * FROM users WHERE phone = 13800138000;
```

索引失效，全表扫。

**优化**：加引号。

```sql
SELECT * FROM users WHERE phone = '13800138000';
```

## 19.6 一个完整的优化案例

**慢日志**：

```text
# Query_time: 8.234  Rows_sent: 20  Rows_examined: 1200000
SELECT * FROM orders 
WHERE user_id = 12345 AND status IN (1,2,3) 
ORDER BY created_at DESC LIMIT 20;
```

**第 1 步：EXPLAIN**

```text
type: ref, key: idx_user, rows: 1200000, Extra: Using where; Using filesort
```

扫 120 万行（这个用户的全部订单），全部回表，然后排序。

**第 2 步：分析**

`IN (1,2,3)` 破坏了 `created_at` 的有序性，所以必须 filesort。

**第 3 步：尝试方案**

方案 A：加 `(user_id, status, created_at)`

```text
type: range, key: idx_u_s_c, rows: 1200000, Extra: Using where; Using filesort
```

还是 filesort（因为 `IN` 是三个区间）。

方案 B：改成生成列

```sql
ALTER TABLE orders ADD COLUMN is_active TINYINT AS (status IN (1,2,3)) STORED;
ALTER TABLE orders ADD KEY idx_u_a_c (user_id, is_active, created_at);
```

```sql
SELECT id, amount, created_at FROM orders 
WHERE user_id = 12345 AND is_active = 1 
ORDER BY created_at DESC LIMIT 20;
```

```text
type: ref, key: idx_u_a_c, rows: 20, Extra: Using index
```

**扫 20 行，零回表，耗时 3ms。从 8.2 秒到 3 毫秒，2700 倍。**

## 19.7 本章小结

- 优化优先级看总耗时，不看单次耗时。
- `Rows_examined / Rows_sent` 是判断索引好坏的黄金指标。
- `mysqldumpslow` 做基础聚合，`pt-query-digest` 做指纹分析。
- 诊断流程：EXPLAIN → EXPLAIN ANALYZE → PROFILE → 定位状态。
- 五个典型模式：`SELECT *`、深分页、`COUNT(*)`、`OR`、隐式转换。
- 生成列能把 `IN` 变成等值条件，恢复索引有序性。

::: do 动手试试
1. 打开慢日志，跑几条慢 SQL，用 `mysqldumpslow -s t` 看结果。
2. 用 `SHOW PROFILE` 看一条查询的时间分布。
3. 跑 `python lab6-slowlog/slowlog.py`，它会解析一份模拟慢日志、做指纹聚合、并按"总耗时"排序给出优化建议。
:::
