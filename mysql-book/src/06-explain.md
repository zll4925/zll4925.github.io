# 第 6 章　EXPLAIN 逐列精读

`EXPLAIN` 是数据库运维最重要的一个命令。但大多数人只看 `type` 和 `key` 两列，其他列跳过。这一章把 12 列全部过一遍，重点是**那些容易误读的**。

## 6.1 先看一个完整输出

```sql
EXPLAIN SELECT o.id, o.amount, u.name
FROM orders o
JOIN users u ON o.user_id = u.id
WHERE o.status = 2 AND o.created_at > '2026-01-01'
ORDER BY o.created_at DESC
LIMIT 20;
```

```text
+----+-------------+-------+------------+------+------------------+---------+---------+------------------+------+----------+------------------------------------+
| id | select_type | table | partitions | type | possible_keys    | key     | key_len | ref              | rows | filtered | Extra                              |
+----+-------------+-------+------------+------+------------------+---------+---------+------------------+------+----------+------------------------------------+
|  1 | SIMPLE      | o     | NULL       | ref  | idx_s_c,idx_u_s_c| idx_s_c | 2       | const            | 8432 |    33.33 | Using index condition; Using filesort |
|  1 | SIMPLE      | u     | NULL       | eq_ref| PRIMARY         | PRIMARY | 8       | db.o.user_id     |    1 |   100.00 | NULL                               |
+----+-------------+-------+------------+------+------------------+---------+---------+------------------+------+----------+------------------------------------+
```

## 6.2 `id`：执行顺序，不是编号

`id` 越大越先执行；相同 `id` 从上到下执行。

```sql
EXPLAIN SELECT * FROM t1 WHERE id IN (SELECT id FROM t2);
```

如果输出里出现两个不同的 `id`，说明有子查询被物化。8.0 之后很多子查询会被改写成半连接（semi-join），`id` 就都是 1 了。

## 6.3 `select_type`：这一行是什么

| 值 | 含义 |
|---|---|
| `SIMPLE` | 简单查询，无子查询/UNION |
| `PRIMARY` | 最外层查询 |
| `SUBQUERY` | 子查询（非相关） |
| `DEPENDENT SUBQUERY` | 相关子查询，**每行执行一次** |
| `DERIVED` | 派生表（`FROM` 里的子查询） |
| `UNION` | UNION 的第二个及以后 |
| `UNION RESULT` | UNION 的临时表 |

看到 `DEPENDENT SUBQUERY` 要警惕：它意味着子查询会被外层每一行触发一次。

```sql
-- 危险：外层 10 万行 → 子查询执行 10 万次
SELECT * FROM orders o
WHERE o.amount > (SELECT AVG(amount) FROM orders WHERE user_id = o.user_id);
```

## 6.4 `type`：访问类型（最重要的一列）

从好到坏：

| type | 含义 | 典型场景 |
|---|---|---|
| `system` | 表只有一行 | 系统表 |
| `const` | 主键/唯一索引等值，最多一行 | `WHERE id = 1` |
| `eq_ref` | 联表时被驱动表用主键/唯一索引 | `JOIN ON u.id = o.user_id` |
| `ref` | 非唯一索引等值 | `WHERE user_id = 100` |
| `range` | 索引范围扫描 | `WHERE id > 100` |
| `index` | 全索引扫描 | 覆盖索引但扫全表 |
| `ALL` | 全表扫描 | 无索引 |

::: warn `index` 不比 `ALL` 好多少
很多人以为 `type=index` 是"走了索引"，比 `ALL` 好。实际上 `index` 是**扫描整棵索引树**，如果索引不是覆盖的，还要回表——比 `ALL` 可能更慢。

真正的区别是：`ALL` 扫聚簇索引（数据页），`index` 扫二级索引（更小的页）。如果索引很窄，`index` 确实快一些，但仍然是 O(n)。

`Extra` 里有 `Using index` 才是真的覆盖。
:::

`type` 里还有一个 `index_merge`，表示"用了两个索引然后合并"。看到它通常意味着索引设计有问题——正常应该是用一个联合索引。

## 6.5 `possible_keys` vs `key`

- `possible_keys`：理论上可用的索引
- `key`：实际选的

如果 `possible_keys` 有值但 `key` 是 `NULL`，说明优化器**主动放弃**了所有索引。原因通常是：估算走索引代价更高（命中行数太多）。

这时可以用 `FORCE INDEX` 强制，但要先确认强制后真的更快：

```sql
EXPLAIN SELECT * FROM orders FORCE INDEX(idx_status) WHERE status = 2;
```

::: note 什么时候该用 FORCE INDEX
只在两种情况下用：
1. 统计信息明显失真，`ANALYZE TABLE` 也修不好（比如数据倾斜极端）。
2. 优化器对 `LIMIT` 的估算不准（它不知道你会提前停止）。

其他情况应该改 SQL 或改索引，而不是强制。`FORCE INDEX` 是止痛药，不是解药。
:::

## 6.6 `key_len`：用了索引的多少字节

这一列能告诉你**联合索引用到了第几列**。

`key_len` 的计算规则（以 `utf8mb4` 为例）：

| 类型 | 长度 |
|---|---|
| `TINYINT` | 1 |
| `INT` | 4 |
| `BIGINT` | 8 |
| `DATETIME` | 5 |
| `DATE` | 3 |
| `VARCHAR(n)` | n × 4 + 2（变长） |
| `CHAR(n)` | n × 4 |
| 可空列 | +1 |

举例：索引 `(user_id BIGINT, status TINYINT, created_at DATETIME)`，都可空。

```text
只用 user_id:           8 + 1 = 9
用 user_id + status:    9 + 1 + 1 = 11
用全部三列:             11 + 5 + 1 = 17
```

看到 `key_len = 9`，就知道只用了第一列——如果预期是用三列，说明后面两列没生效。

这是排查"索引为什么没全用上"最快的办法。

## 6.7 `rows` 与 `filtered`：估算的假象

`rows` 是**估算**要扫描的行数，`filtered` 是估算的过滤后剩余百分比。

```text
rows = 8432, filtered = 33.33
```

意味着优化器认为会扫 8432 行，其中 33% 满足条件，最终约 2810 行。

真实值是 `rows × filtered / 100`。这个数字**经常错得很离谱**，因为：
- 它基于采样统计，不精确
- 多列条件的相关性被假设为独立（实际上强相关）

**验证方法**：用 `EXPLAIN ANALYZE`（8.0.18+），它会真的执行并给出实际行数：

```sql
EXPLAIN ANALYZE SELECT ...;
```

```text
-> Index lookup on o using idx_s_c (status=2)  
   (cost=1204.5 rows=8432) (actual time=0.08..45.2 rows=61230 loops=1)
```

对比 `rows=8432` 和 `actual rows=61230`——**估错了 7 倍**。这就是选错索引的直接原因。

::: tip 一句话记住
`EXPLAIN` 的 `rows` 是猜的，`EXPLAIN ANALYZE` 的 `actual rows` 是真的。判断"优化器是不是选错了"，只看前者会得出错误结论。
:::

## 6.8 `Extra`：信息量最大的一列

| 值 | 含义 | 好/坏 |
|---|---|---|
| `Using index` | 覆盖索引，不回表 | ✅ 好 |
| `Using index condition` | ICP，索引内过滤 | ✅ 好 |
| `Using where` | Server 层过滤 | ⚠️ 一般 |
| `Using filesort` | 需要额外排序 | ❌ 坏 |
| `Using temporary` | 用了临时表 | ❌ 很坏 |
| `Using join buffer` | 被驱动表无索引，用内存缓冲 | ❌ 坏 |
| `Using MRR` | 多范围读，把随机 IO 变顺序 | ✅ 好 |
| `Impossible WHERE` | 条件恒假，不执行 | — |

**`Using filesort` 不一定真的"用文件"**。如果排序数据小于 `sort_buffer_size`，是在内存里排的。但无论内存还是磁盘，它都是**额外的一趟排序**，无法用索引顺序避免。

**`Using temporary` 几乎总是性能杀手**。常见触发：

```sql
-- GROUP BY 的列和 ORDER BY 的列不一致
SELECT status, COUNT(*) FROM orders GROUP BY status ORDER BY COUNT(*) DESC;

-- DISTINCT 配合 ORDER BY 不同列
SELECT DISTINCT user_id FROM orders ORDER BY created_at;
```

## 6.9 优化器为什么选错索引

这是本章的核心问题。四个原因：

### ① 统计信息不准

```sql
SHOW VARIABLES LIKE 'innodb_stats_persistent_sample_pages';  -- 默认 20
```

20 个页对一张 1000 万行的表来说太少了。数据分布倾斜时，采样严重偏离。

**解法**：临时调高再 `ANALYZE`。

```sql
SET SESSION innodb_stats_persistent_sample_pages = 1000;
ANALYZE TABLE orders;
```

### ② 代价模型不考虑"数据在不在内存"

优化器假设所有页都要从磁盘读，代价相同。但实际上热数据的页在 Buffer Pool 里，读它几乎免费。

这导致：优化器认为"走索引要 1000 次随机 IO"，实际这些页都在内存，可能比全表扫还快。反过来也可能。

### ③ `LIMIT` 的估算失真

```sql
SELECT * FROM orders WHERE status = 2 ORDER BY created_at LIMIT 20;
```

优化器不知道"只取 20 行就停"，它按"扫完所有匹配行"估算。如果它认为 `idx_status` 要扫 60 万行，而 `idx_created` 有序只需扫 20 行（但每行要回表判断 status），它可能选错。

**解法**：MySQL 8.0 有"prefer_ordering_index"优化，但仍会错。可以试 `FORCE INDEX`。

### ④ 索引基数失真

`Cardinality` 是估算的。如果它认为 `status` 有 1000 个不同值（实际只有 6 个），就会误判索引很有价值。

**检查**：

```sql
SELECT INDEX_NAME, COLUMN_NAME, CARDINALITY 
FROM information_schema.STATISTICS 
WHERE TABLE_NAME = 'orders';
```

## 6.10 用 optimizer_trace 看优化器在想什么

8.0 提供了 `optimizer_trace`，能打印优化器的完整决策过程：

```sql
SET optimizer_trace = 'enabled=on';
SELECT * FROM orders WHERE status = 2 AND user_id = 100;
SELECT TRACE FROM information_schema.OPTIMIZER_TRACE\G
SET optimizer_trace = 'enabled=off';
```

输出是一大段 JSON，关键看这几段：

```json
{
  "rows_estimation": [
    {
      "table": "orders",
      "potential_range_indexes": [
        {"index": "idx_status", "usable": true, "key_parts": ["status"]},
        {"index": "idx_user", "usable": true, "key_parts": ["user_id"]}
      ]
    }
  ],
  "considered_execution_plans": [
    {
      "plan": "orders using idx_status",
      "cost": 120450.5
    },
    {
      "plan": "orders using idx_user", 
      "cost": 320.8
    }
  ],
  "chosen_plan": "orders using idx_user"
}
```

如果 `chosen_plan` 的 cost 明明比另一个高，那就是 bug 或者统计信息问题。

::: note optimizer_trace 的输出很大
一条复杂查询的 trace 可能有几 MB。建议用 `\G` 输出到文件再看，或者在测试库上跑。

8.0.22+ 还可以用 `EXPLAIN FORMAT=JSON` 得到更简洁的代价信息：

```sql
EXPLAIN FORMAT=JSON SELECT ...;
```
:::

## 6.11 本章小结

- `type` 从 `const` 到 `ALL` 依次变差，但 `index` 不比 `ALL` 好多少。
- `key_len` 能算出联合索引用到第几列，是排查"索引没全用上"最快的办法。
- `rows` 是估算，`EXPLAIN ANALYZE` 才给真实行数。
- `Using filesort` 和 `Using temporary` 是要优先消除的。
- 优化器选错索引的四个原因：统计信息不准、代价模型不考虑缓存、`LIMIT` 估算失真、基数失真。
- `optimizer_trace` 能看到优化器的完整决策过程。

::: do 动手试试
1. 对一条慢查询，同时跑 `EXPLAIN` 和 `EXPLAIN ANALYZE`，对比 `rows` 和 `actual rows` 的差距。
2. 用 `key_len` 判断一条联合索引查询到底用了几列。
3. 打开 `optimizer_trace`，看一条有两三个候选索引的查询，优化器是怎么算代价的。
4. 把 `innodb_stats_persistent_sample_pages` 从 20 调到 500，`ANALYZE` 后再看执行计划是否变化。
:::
