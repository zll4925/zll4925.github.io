# 第 5 章　索引设计：从"加索引"到"设计索引"

前面两章讲清了索引怎么工作。这一章讲**怎么决定建什么索引**——这是运维里最高频、也最容易做错的决策。

一个常见的误区是"哪个字段在 `WHERE` 里就给哪个建索引"。按这个思路，一张表很快会有 15 个索引，写入慢一倍，而查询并没有变快多少。

## 5.1 选择性：索引的第一个指标

**选择性（Selectivity）= 不重复的值数 / 总行数。**

```sql
SELECT 
  COUNT(DISTINCT status) / COUNT(*) AS sel_status,
  COUNT(DISTINCT user_id) / COUNT(*) AS sel_user,
  COUNT(DISTINCT order_no) / COUNT(*) AS sel_order
FROM orders;
```

```text
sel_status  = 6 / 1000000    = 0.000006   ← 极差
sel_user    = 800000/1000000 = 0.8        ← 好
sel_order   = 1000000/1000000= 1.0        ← 完美（唯一）
```

直觉上，选择性越高的列越适合建索引。但这条规则有个重要的例外，见 5.4。

`SHOW INDEX` 里的 `Cardinality` 列就是 MySQL 估算的不重复值数：

```sql
SHOW INDEX FROM orders;
```

```text
+-------+------------+----------+--------------+-------------+-----------+
| Table | Key_name   | Seq_in_index | Column_name | Cardinality | ...     |
+-------+------------+----------+--------------+-------------+-----------+
| orders| PRIMARY    | 1        | id           |     9876543 |         |
| orders| idx_user   | 1        | user_id      |      798234 |         |
| orders| idx_status | 1        | status       |           6 |         |
+-------+------------+----------+--------------+-------------+-----------+
```

::: warn Cardinality 是估算值
它来自采样（默认 20 个页），不是精确统计。所以：
- 表刚导入大量数据后，`Cardinality` 可能是错的，需要 `ANALYZE TABLE`。
- 数据分布倾斜时（比如 99% 的行 `status=1`），估算可能严重偏离。

`ANALYZE TABLE orders;` 会重新采样。但注意它**不锁表**，只是重新统计，代价不高。
:::

## 5.2 前缀索引：长字符串怎么建索引

`VARCHAR(255)` 的 `email` 列，直接建索引要 255 字节。1000 万行就是 2.5GB。

**前缀索引**只索引前 N 个字符：

```sql
ALTER TABLE users ADD KEY idx_email (email(20));
```

代价是：`WHERE email = 'a@b.com'` 能用，但 `ORDER BY email` 不能用（前缀有序不代表全值有序），而且**必须回表**确认完整值（因为前缀相同不代表全等）。

选多长的前缀？目标是"前缀的选择性接近全列的选择性"：

```sql
SELECT 
  COUNT(DISTINCT LEFT(email, 10)) / COUNT(*) AS p10,
  COUNT(DISTINCT LEFT(email, 15)) / COUNT(*) AS p15,
  COUNT(DISTINCT LEFT(email, 20)) / COUNT(*) AS p20,
  COUNT(DISTINCT email) / COUNT(*)           AS full
FROM users;
```

```text
p10 = 0.72   p15 = 0.94   p20 = 0.99   full = 1.00
```

选 15 或 20 就够，再长收益递减。

::: note 一个更优的替代：倒序索引
邮箱、URL 这类字段，**后缀的区分度往往高于前缀**（`@gmail.com`、`@qq.com` 的重复率极高）。

MySQL 8.0 支持函数索引：

```sql
ALTER TABLE users ADD KEY idx_email_rev ((REVERSE(email)));
```

查询时要写成 `WHERE REVERSE(email) = REVERSE(?)`，比较别扭。更实用的做法是加一个 `email_domain` 生成列。
:::

## 5.3 索引失效的六种情况

这一节是面试高频，但更重要的是**理解为什么失效**。

### ① 对索引列做函数运算

```sql
-- 失效
SELECT * FROM orders WHERE DATE(created_at) = '2026-01-01';

-- 有效
SELECT * FROM orders WHERE created_at >= '2026-01-01' 
                       AND created_at <  '2026-01-02';
```

原因：B+ 树按 `created_at` 的**原始值**排序，不按 `DATE(created_at)` 排序。要按函数结果查找，只能逐行算。

MySQL 8.0.13+ 可以用函数索引解决：

```sql
ALTER TABLE orders ADD KEY idx_date ((DATE(created_at)));
```

### ② 隐式类型转换

```sql
-- phone 是 VARCHAR，传了数字 → 失效
SELECT * FROM users WHERE phone = 13800138000;

-- 正确
SELECT * FROM users WHERE phone = '13800138000';
```

原因：MySQL 比较 `VARCHAR` 和数字时，会把**字符串转成数字**（而不是把数字转成字符串）。于是变成 `CAST(phone AS SIGNED) = 13800138000`，等价于对索引列做函数运算。

这个坑在 Java/Go 里特别常见——参数类型传错，索引直接失效，而且**不报错**。

### ③ 前导模糊匹配

```sql
-- 失效
SELECT * FROM users WHERE name LIKE '%张%';

-- 有效
SELECT * FROM users WHERE name LIKE '张%';
```

原因：B+ 树按前缀排序。`'%张%'` 要求"任意位置包含张"，无法定位起点。

### ④ OR 连接非索引列

```sql
-- 如果 status 没索引，整条失效
SELECT * FROM orders WHERE user_id = 100 OR status = 2;
```

原因：`OR` 要求两边都能用索引，否则只能全表扫。可以拆成 `UNION`：

```sql
SELECT * FROM orders WHERE user_id = 100
UNION
SELECT * FROM orders WHERE status = 2;
```

### ⑤ 联合索引不满足最左前缀

```sql
-- 索引 (a, b, c)
WHERE b = 2              -- 失效
WHERE a = 1 AND c = 3    -- 只用 a
WHERE a > 1 AND b = 2    -- 只用 a（范围截断）
```

### ⑥ 使用 `!=` 或 `NOT IN`

```sql
SELECT * FROM orders WHERE status != 2;
```

原因：`!=` 意味着"除了 2 以外的所有值"，通常命中大部分行，优化器判断走索引不如全表扫。

不过这条**不是绝对的**：如果 `status != 2` 只排除很少的行（比如 `status` 99% 都是 2），优化器仍可能走索引。**能不能走取决于代价估算，不是语法规则。**

::: tip 一句话记住
索引失效的根因只有两个：**索引列被"加工"了**（函数、类型转换），或者**无法利用有序性**（前导模糊、不满足最左前缀、范围截断）。
:::

## 5.4 选择性高就一定好吗——一个反例

考虑一个"待审核"队列：

```sql
CREATE TABLE tasks (
  id BIGINT PRIMARY KEY,
  status TINYINT,       -- 0=待审核, 1=通过, 2=拒绝
  created_at DATETIME,
  ...
);
```

数据分布：99.5% 是 `status=1`（已通过），0.5% 是 `status=0`（待审核）。

`status` 的选择性极低（3/100万）。按 5.1 的规则，它不该建索引。

但实际业务里最频繁的查询是：

```sql
SELECT * FROM tasks WHERE status = 0 ORDER BY created_at LIMIT 20;
```

这条查询要扫 5000 行（0.5% × 100万），如果没有索引就是全表扫 100 万行。

**所以 `status` 应该建索引**——不是因为它选择性高，而是因为**高频查询只命中极少行**。

::: warn 选择性的正确用法
不要看"整体选择性"，要看"**这条查询命中多少行**"。

- 查询命中 0.5% 的行 → 索引极有价值（即使整体选择性低）
- 查询命中 60% 的行 → 索引没价值（即使整体选择性高）

判断依据是 `WHERE` 条件在**实际数据分布**下命中的比例。这就是为什么"统计信息准确"这么重要。
:::

## 5.5 索引数量的成本

每个二级索引的代价：

| 成本 | 说明 |
|---|---|
| 空间 | 索引列 + 主键，乘以行数 |
| 写入 | 每次 INSERT 要插 N+1 棵树；UPDATE 修改索引列要删+插 |
| 优化时间 | 表上索引越多，优化器评估的候选计划越多 |
| Buffer Pool | 索引页挤占数据页的缓存空间 |

实测（实验二的数据）：一张 100 万行的表，从 3 个索引加到 10 个索引，`INSERT` 吞吐下降约 **45%**。

经验值：**单表索引不超过 5–6 个**。超过就该审视是不是查询模式有问题。

## 5.6 一套可执行的索引设计流程

不要凭感觉加索引。按这个流程走：

**第一步：找出 TOP 20 慢查询**

```sql
SELECT DIGEST_TEXT, COUNT_STAR, 
       SUM_TIMER_WAIT/1e12 AS total_sec,
       SUM_ROWS_EXAMINED/SUM_ROWS_SENT AS exam_ratio
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME = 'your_db'
ORDER BY SUM_TIMER_WAIT DESC LIMIT 20;
```

**第二步：按"表 + 查询模式"分组**

同一张表上的多条慢查询，往往能用**一个联合索引**同时覆盖。比如：

```text
Q1: WHERE user_id=? AND status=? ORDER BY created_at
Q2: WHERE user_id=? ORDER BY created_at
Q3: WHERE user_id=? AND status=? AND amount>?
```

一个 `(user_id, status, created_at, amount)` 就能覆盖三条（Q2 用前两列定位 + 第三列排序）。

**第三步：检查是否已有索引可复用**

```sql
SELECT * FROM sys.schema_unused_indexes;      -- 从没用过的索引
SELECT * FROM sys.schema_redundant_indexes;   -- 冗余索引（前缀重复）
```

`sys` 库这两个视图非常有用。`schema_redundant_indexes` 能找出 `(a)` 和 `(a,b)` 这种冗余——前者完全被后者覆盖。

**第四步：验证**

加索引前先用 `EXPLAIN` 看计划，加完后对比 `Handler_read_*` 计数器和实际耗时。**不要相信"加了索引就一定快"**。

## 5.7 一个完整的案例

某后台的"用户订单查询"，支持按用户、状态、时间范围组合筛选。

```sql
-- 查询模式（按频率排序）
-- 60%: WHERE user_id=? AND status=? ORDER BY created_at DESC
-- 25%: WHERE user_id=? ORDER BY created_at DESC  
-- 10%: WHERE status=? AND created_at BETWEEN ? AND ?
--  5%: WHERE order_no=?
```

**设计**：

```sql
-- 覆盖前两种（60% + 25%），一个索引搞定
ALTER TABLE orders ADD KEY idx_u_s_c (user_id, status, created_at);

-- 第三种：status 在前，因为 created_at 是范围
ALTER TABLE orders ADD KEY idx_s_c (status, created_at);

-- 第四种：唯一索引
ALTER TABLE orders ADD UNIQUE KEY uk_order_no (order_no);

-- 删掉原来单列的 idx_user 和 idx_status（被上面覆盖）
ALTER TABLE orders DROP KEY idx_user, DROP KEY idx_status;
```

结果：索引数从 4 个变成 3 个，写入反而更快，三条查询全部 `Using index` 或 `Using index condition`。

::: tip 一句话记住
索引设计不是"给每个 WHERE 列建索引"，而是**找出查询模式的公共前缀，用最少的索引覆盖最多的查询**。三个精心设计的联合索引，胜过十个单列索引。
:::

## 5.8 本章小结

- 选择性 = 不重复值 / 总行数，但判断标准是"这条查询命中多少行"，不是整体选择性。
- 前缀索引适合长字符串，长度选到"选择性接近全列"即可。
- 索引失效的根因是"索引列被加工"或"无法利用有序性"。
- 索引有写入成本，单表控制在 5–6 个以内。
- 用 `sys.schema_unused_indexes` 和 `sys.schema_redundant_indexes` 清理无用索引。
- 设计流程：找慢查询 → 按表分组 → 找公共前缀 → 验证。

::: do 动手试试
1. 跑 `sys.schema_redundant_indexes`，看看你的库有多少冗余索引。
2. 造一个 `VARCHAR` 手机号列，分别用数字和字符串查询，对比 `EXPLAIN` 的 `key` 列。
3. 对一张大表，用 5.6 的流程走一遍，记录加索引前后的 `Handler_read_key` 变化。
:::
