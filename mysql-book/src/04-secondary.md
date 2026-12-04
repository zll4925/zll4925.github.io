# 第 4 章　二级索引、回表与覆盖索引

上一章说了主键查询为什么快。但线上 80% 的查询走的是**二级索引**，而二级索引的代价结构完全不同——它多了一次"回表"。

这一章把回表的成本算清楚，然后说明覆盖索引为什么能省掉它，以及为什么它有时候反而是负担。

## 4.1 二级索引里存了什么

InnoDB 的二级索引叶子节点，存的是 **索引列 + 主键值**。

```sql
CREATE TABLE orders (
  id BIGINT PRIMARY KEY,
  user_id BIGINT,
  status TINYINT,
  amount DECIMAL(10,2),
  KEY idx_user (user_id)
);
```

`idx_user` 的叶子节点长这样：

```text
(user_id=100, id=5)  →  (user_id=100, id=8)  →  (user_id=101, id=2)  → ...
```

注意两点：

**第一，它不存整行。** 除了 `user_id` 和 `id`，其他列（`status`、`amount`）都不在这里。

**第二，它按 `(user_id, id)` 排序。** 因为 `user_id` 可能重复，InnoDB 用主键作为"决胜键"让排序唯一。这个细节很重要——它意味着 `WHERE user_id = 100` 的结果天然按 `id` 排序。

## 4.2 回表：一次查询两次树查找

```sql
SELECT * FROM orders WHERE user_id = 100;
```

执行过程：

```text
1. 在 idx_user 上定位 user_id=100 的第一条 → 拿到 id=5
2. 回表：在聚簇索引上查 id=5 → 拿到整行
3. 回到 idx_user，读下一条 → id=8
4. 回表查 id=8
5. ... 重复 k 次
```

**代价 = k 次二级索引读 + k 次主键树查找。**

每次主键树查找是 3 层，虽然根和中间层在内存，但**叶子页大概率不在**（因为主键是随机的，和 user_id 的顺序无关）。所以 k 次回表 ≈ k 次随机 IO。

这就是"回表很贵"的本质：**它把一次顺序的索引扫描，变成了 k 次随机 IO。**

::: tip 一句话记住
二级索引查询的代价 ≈ 索引扫描（顺序）+ 回表次数 × 随机 IO。**降低回表次数**是优化的核心，不是降低扫描行数。
:::

## 4.3 覆盖索引：不回表

如果查询需要的列**全都在索引里**，就不需要回表。这叫**覆盖索引（Covering Index）**。

```sql
-- 需要 status，但 idx_user 里没有 → 必须回表
SELECT status FROM orders WHERE user_id = 100;

-- 只需要 user_id 和 id → 覆盖索引，不回表
SELECT id FROM orders WHERE user_id = 100;
```

`EXPLAIN` 里的标志是 `Extra: Using index`。

```sql
EXPLAIN SELECT id FROM orders WHERE user_id = 100;
```

```text
+----+-------+------+-------------+
| id | type  | key  | Extra       |
+----+-------+------+-------------+
|  1 | ref   | idx_user | Using index |
+----+-------+------+-------------+
```

`Using index` 和 `Using where` 的区别要分清：

| Extra | 含义 |
|---|---|
| `Using index` | 覆盖索引，不回表 |
| `Using where` | 需要在 Server 层过滤（索引没能完全过滤） |
| `Using index condition` | 索引条件下推（ICP），在引擎层过滤 |
| `Using index; Using where` | 覆盖索引，但仍有条件需要在 Server 层判断 |

## 4.4 把查询改成覆盖索引

最常见的优化：把 `SELECT *` 改成只取需要的列，并把这些列放进索引。

```sql
-- 慢：回表 1 万次
SELECT id, amount, created_at FROM orders 
WHERE user_id = 100 AND status = 2 ORDER BY created_at DESC LIMIT 20;

-- 优化：建联合索引，覆盖所有需要的列
ALTER TABLE orders ADD KEY idx_u_s_c (user_id, status, created_at, amount);
```

现在这条查询：
- `user_id` 定位、`status` 过滤、`created_at` 排序，全部在索引内完成
- `amount` 也在索引里 → 完全覆盖
- `Extra: Using index`，**零回表**

代价是索引变宽：`(8 + 1 + 5 + 5 + 8)` ≈ 27 字节/行。1000 万行约 270MB 的额外索引空间。

::: note 覆盖索引的边界
覆盖索引不是"把所有列都塞进索引"。索引越宽：
1. 占空间越多（可能超过表本身）
2. 写入越慢（每次 INSERT/UPDATE 都要维护）
3. 页内能放的记录越少，树越高

经验法则：**只覆盖高频查询真正需要的 3–5 列**。如果一条查询需要 20 列，那它本来就不该走索引——应该按主键查。
:::

## 4.5 索引条件下推（ICP）

MySQL 5.6 引入了 ICP（Index Condition Pushdown）。它解决的问题是：**索引里能过滤的条件，不要留到回表后再过滤**。

```sql
SELECT * FROM orders WHERE user_id = 100 AND amount > 500;
```

索引是 `idx_user(user_id)`。

**没有 ICP**：
```text
1. 扫 idx_user，找到 user_id=100 的所有行（假设 1000 行）
2. 回表 1000 次
3. 在 Server 层过滤 amount > 500，剩 50 行
```
浪费了 950 次回表。

**有 ICP**：
```text
1. 扫 idx_user，找到 user_id=100 的行
2. 检查 amount > 500 —— 但 amount 不在索引里！
```
等等，这个例子不成立。ICP 的前提是**条件涉及的列在索引里**。

正确的例子：

```sql
ALTER TABLE orders ADD KEY idx_u_a (user_id, amount);
SELECT * FROM orders WHERE user_id = 100 AND amount > 500;
```

**没有 ICP**：扫 `idx_u_a` 找到 `user_id=100` 的所有行，全部回表，再过滤 `amount`。
**有 ICP**：扫 `idx_u_a` 时直接判断 `amount > 500`（`amount` 在索引里），不满足的**不回表**。

`EXPLAIN` 显示 `Extra: Using index condition`。

::: warn ICP 的一个限制
ICP 只能下推**索引中存在的列**上的条件。如果条件是 `status = 2` 而 `status` 不在索引里，ICP 无能为力。

这就是为什么"把过滤条件也放进联合索引"往往比"多加一个索引"更有效——它同时实现了过滤下推和覆盖。
:::

## 4.6 联合索引的列顺序

`KEY idx(a, b, c)` 的排序是：先按 a，a 相同按 b，b 相同按 c。

这个排序规则决定了它能支持哪些查询：

| 查询条件 | 能否用索引 | 用到几列 |
|---|---|---|
| `a=1` | ✅ | a |
| `a=1 AND b=2` | ✅ | a, b |
| `a=1 AND b=2 AND c=3` | ✅ | a, b, c |
| `a=1 AND c=3` | ⚠️ | 只用 a，c 无法用于定位 |
| `b=2` | ❌ | 完全用不上 |
| `a=1 AND b>2 AND c=3` | ⚠️ | a, b 用于定位，c 无法用于定位（范围后失效） |

最后一行是关键：**范围条件会"截断"后续列的使用**。因为 `b > 2` 之后，`c` 在索引里不再全局有序，只能逐行判断。

不过 5.6+ 的 ICP 能缓解：`c=3` 虽然不能定位，但可以在索引层过滤，避免回表。

**列顺序的三条原则**：

1. **等值条件在前，范围条件在后。**
2. **区分度高的列在前**（但要结合查询模式，见第 5 章的反例）。
3. **排序/分组用的列放在最后**，这样能避免 filesort。

```sql
-- 查询：WHERE user_id=? AND status=? ORDER BY created_at DESC
-- 索引：(user_id, status, created_at)  ← 定位 + 过滤 + 排序全覆盖
-- 索引：(user_id, created_at, status)  ← 排序用不上，要 filesort
```

## 4.7 一个真实的优化案例

某电商的订单列表接口，P99 从 200ms 涨到 3s。

**原始 SQL**：
```sql
SELECT * FROM orders 
WHERE shop_id = ? AND status IN (1,2,3) 
ORDER BY created_at DESC LIMIT 20;
```

**原始索引**：`idx_shop(shop_id)`，`idx_status(status)`

**EXPLAIN**：
```text
type: ref, key: idx_shop, rows: 480000, Extra: Using where; Using filesort
```

扫 48 万行，全部回表，然后排序取前 20。

**第一次尝试**：加 `(shop_id, status, created_at)`。

```text
type: range, key: idx_shop_status_created, rows: 480000, Extra: Using where; Using filesort
```

还是 filesort！因为 `status IN (1,2,3)` 是**三个等值区间的并集**，每个区间内 `created_at` 有序，但三个区间合起来不有序。MySQL 无法用索引完成全局排序。

**最终方案**：改成三次查询 + 归并，或者改业务逻辑。

```sql
-- 方案 A：如果三个状态的结果可以分开展示
SELECT * FROM orders WHERE shop_id=? AND status=1 ORDER BY created_at DESC LIMIT 20;
-- 分别查三次，应用层归并

-- 方案 B：用冗余列把"是否活跃订单"物化成一个布尔值
ALTER TABLE orders ADD COLUMN is_active TINYINT AS (status IN (1,2,3)) STORED;
ALTER TABLE orders ADD KEY idx_shop_active_time (shop_id, is_active, created_at);
```

方案 B 把 `IN` 变成了等值条件，索引就能同时完成定位、过滤、排序。代价是多一个生成列（写入时有微小开销）。

::: tip 一句话记住
`IN` 和 `OR` 会破坏索引的有序性，导致后续列无法用于排序。遇到 `WHERE a IN (...) ORDER BY b`，要么拆查询，要么把 `IN` 物化成等值条件。
:::

## 4.8 本章小结

- 二级索引叶子存"索引列 + 主键"，不存整行。
- 回表 = 每个匹配行一次主键树查找，是随机 IO，是二级索引的主要成本。
- 覆盖索引（`Using index`）能消除回表，代价是索引变宽。
- ICP 让索引内的条件在引擎层过滤，减少回表次数。
- 联合索引的列顺序：等值在前、范围在后、排序列放最后。
- `IN` 会破坏后续列的有序性，无法用于排序。

::: do 动手试试
1. 对比这三条 SQL 的 `EXPLAIN` 和实际耗时：
```sql
EXPLAIN SELECT * FROM orders WHERE user_id = 100;
EXPLAIN SELECT id FROM orders WHERE user_id = 100;
EXPLAIN SELECT user_id, id FROM orders WHERE user_id = 100;
```
2. 用 `SHOW STATUS LIKE 'Handler_read%'` 看回表次数（`Handler_read_key` 的增长量）。
3. 造一个 `WHERE a IN (1,2,3) ORDER BY b` 的查询，验证 filesort 的存在，然后改用生成列方案。
:::
