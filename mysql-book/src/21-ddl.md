# 第 21 章　大表 DDL 与在线变更

给一张 5000 万行的表加一个字段，会发生什么？

在 MySQL 5.5 之前：**锁表，几十分钟到几小时，业务全停**。
在 5.6 之后：有 Online DDL，大部分情况不锁表。
在现实中：**仍然可能锁表**，因为触发条件很多。

这一章讲清 Online DDL 的三种算法、什么时候会退化成锁表、以及 gh-ost 和 pt-osc 怎么工作。

## 21.1 三种算法

`ALTER TABLE` 的算法由 MySQL 自动选择，也可以用 `ALGORITHM=` 强制：

| 算法 | 行为 | 是否锁表 |
|---|---|---|
| `COPY` | 建新表，逐行拷贝，重建索引 | ❌ 全程锁写 |
| `INPLACE` | 原地修改，不拷贝整表 | ⚠️ 大部分时间不锁 |
| `INSTANT` | 只改元数据 | ✅ 瞬间完成 |

```sql
ALTER TABLE orders ADD COLUMN remark VARCHAR(200), ALGORITHM=INSTANT;
```

如果指定的算法不支持，会报错而不是悄悄降级——这是好事，能提前发现问题。

## 21.2 INSTANT：只改元数据

8.0.12 引入，8.0.29 大幅扩展。

```sql
-- 加列（末尾）
ALTER TABLE t ADD COLUMN c INT, ALGORITHM=INSTANT;   -- 瞬间

-- 加列（指定位置，8.0.29+）
ALTER TABLE t ADD COLUMN c INT AFTER b, ALGORITHM=INSTANT;

-- 删列（8.0.29+）
ALTER TABLE t DROP COLUMN c, ALGORITHM=INSTANT;

-- 改列名
ALTER TABLE t RENAME COLUMN a TO b, ALGORITHM=INSTANT;

-- 改默认值
ALTER TABLE t ALTER COLUMN c SET DEFAULT 0, ALGORITHM=INSTANT;

-- 加/删索引（8.0.12+ 支持加索引 instant? 不支持，索引要 INPLACE）
```

**原理**：不修改数据文件，只在数据字典里加一条记录。读取时按"行的版本"决定要不要补默认值。

::: note INSTANT 的隐藏成本
每次 INSTANT 加列，都会在表的元数据里留下一条"行版本"记录。8.0.29 之前上限是 **64 次**，超过就必须重建表。

8.0.29 之后这个限制还在（`innodb_instant_alter_column_allowed`），但可以设成 `always` 忽略风险。

**实践建议**：INSTANT 加列很爽，但别滥用。加了几十列之后，行解析会变慢。
:::

## 21.3 INPLACE：大部分情况不锁写

这是 Online DDL 的主力。它的原理是：

```text
1. 拿 MDL（元数据锁）的共享锁，允许读写
2. 在后台扫描原表，构建新索引/新结构
3. 期间用户的 DML 记录到 online log（一块内存）
4. 构建完成后，短暂拿排他 MDL
5. 应用 online log 的增量
6. 完成，释放锁
```

**关键在第 4 步**：需要短暂排他。如果这时有长事务在跑，就会**等 MDL**，后面的所有查询都排队。

::: warn MDL 等待是最大的坑
```text
1. 会话 A：BEGIN; SELECT * FROM orders;  -- 长事务，持 MDL 共享锁
2. 会话 B：ALTER TABLE orders ADD INDEX ...;  -- 等 MDL 排他
3. 会话 C：SELECT * FROM orders;  -- 被 B 阻塞（B 在等，C 排在 B 后面）
```

**第 3 步是关键**：MDL 是**队列**的，B 在等，C 就必须排在 B 后面。所以一个长事务能让整张表不可用。

这就是"加个索引把库搞挂了"的真实原因。

**预防**：
```sql
-- 执行 DDL 前先检查长事务
SELECT trx_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs, trx_query
FROM information_schema.INNODB_TRX
WHERE TIMESTAMPDIFF(SECOND, trx_started, NOW()) > 10;
```

有长事务就先 kill 掉，或者等它结束。
:::

### 哪些操作支持 INPLACE 且不锁写

| 操作 | 支持 | 备注 |
|---|---|---|
| 加二级索引 | ✅ | 最常见 |
| 删索引 | ✅ | 只改元数据 |
| 加全文索引 | ❌ | 会锁写（8.0 有改进） |
| 加外键 | ⚠️ | `foreign_key_checks=OFF` 时快 |
| 改列类型（VARCHAR 变长） | ✅ | 只在一定条件下 |
| 改列类型（INT → BIGINT） | ❌ | 要 COPY |
| 加 NOT NULL | ⚠️ | 需要 `ALGORITHM=INPLACE` + 严格模式 |
| 改字符集 | ❌ | 通常要 COPY |
| 加主键 | ❌ | 要 COPY |
| 分区 | ⚠️ | 部分支持 |

**规律**：只涉及"索引结构"的操作通常支持 INPLACE；涉及"行格式"的操作通常要 COPY。

## 21.4 COPY：真的要锁表

```sql
ALTER TABLE orders MODIFY COLUMN amount BIGINT;   -- INT → BIGINT
```

`INT` 是 4 字节，`BIGINT` 是 8 字节。这不是改元数据，是**改每一行的物理存储**。

过程：

```text
1. 建一张新表（新结构）
2. 逐行从旧表读，转换，写入新表
3. 重建所有索引
4. 重命名，删旧表
```

**全程锁写**。5000 万行的表，可能要几小时。

::: warn 5.7 的 `ALGORITHM=INPLACE` 对改类型也不行
有人以为指定 `INPLACE` 就能避免锁表，但 MySQL 会报：

```text
ERROR 1846 (0A000): ALGORITHM=INPLACE is not supported.
Reason: Cannot change column type INPLACE. Try ALGORITHM=COPY.
```

必须用 gh-ost 或 pt-osc。
:::

## 21.5 gh-ost：GitHub 的方案

gh-ost（GitHub Online Schema Transitions）的核心思想：**用 binlog 代替触发器**。

```text
1. 建一张影子表（_orders_gho），结构是新结构
2. 在影子表上执行 ALTER（空表，瞬间）
3. 把原表的数据分批拷贝到影子表（chunk 1000 行）
4. 同时，伪装成从库，读原表的 binlog
5. 把 binlog 里对原表的修改，应用到影子表
6. 数据追平后，用 RENAME 原子切换
```

**优点**：
- 不装触发器（对原表零侵入）
- 可以随时暂停（`--throttle`）
- 可以限速（`--max-load`、`--critical-load`）
- 切换是原子的（`RENAME TABLE`）

**缺点**：
- 需要额外的从库连接（伪装成 replica）
- 需要 binlog 是 ROW 格式
- 不支持外键（会拒绝执行）

```bash
gh-ost \
  --host=127.0.0.1 --port=3306 \
  --database=shop --table=orders \
  --alter="ADD COLUMN remark VARCHAR(200) DEFAULT ''" \
  --chunk-size=1000 \
  --max-load='Threads_running=30' \
  --critical-load='Threads_running=100' \
  --allow-on-master \
  --execute
```

::: note `--allow-on-master` 是危险选项
gh-ost 默认要求连到一个从库（从从库读 binlog），避免影响主库。

`--allow-on-master` 让它直连主库。只有在没有从库，或者从库延迟太大时才用。

生产环境应该连从库，让 gh-ost 的读压力落在从库上。
:::

## 21.6 pt-online-schema-change：Percona 的方案

pt-osc 的核心思想：**用触发器**。

```text
1. 建影子表（_orders_new）
2. 在影子表上 ALTER
3. 在原表上建三个触发器：INSERT / UPDATE / DELETE
   → 这些触发器把变更同步到影子表
4. 分批拷贝原表数据到影子表
5. 拷贝完成后，RENAME 切换
6. 删触发器
```

**优点**：
- 不需要 binlog（任何引擎都能用）
- 成熟稳定，用了十几年

**缺点**：
- 触发器有性能开销（每次写多一次影子表写）
- 触发器会占用原表的命名空间（`tg_` 前缀）
- 如果原表已有触发器，会冲突

```bash
pt-online-schema-change \
  --alter="ADD COLUMN remark VARCHAR(200) DEFAULT ''" \
  --host=127.0.0.1 --user=root --ask-pass \
  D=shop,t=orders \
  --max-load="Threads_running=30" \
  --critical-load="Threads_running=100" \
  --chunk-size=1000 \
  --execute
```

## 21.7 三种方案对比

| | 原生 Online DDL | gh-ost | pt-osc |
|---|---|---|---|
| 加索引 | ✅ 推荐 | 不必要 | 不必要 |
| 改列类型 | ❌ 锁表 | ✅ | ✅ |
| 对原表侵入 | 无 | 无（读 binlog） | 有（触发器） |
| 需要 binlog | 否 | 是（ROW） | 否 |
| 支持外键 | 是 | ❌ | ⚠️ |
| 可暂停/限速 | ❌ | ✅ | ✅ |
| 磁盘空间 | 少（索引） | 2× 表大小 | 2× 表大小 |
| 切换原子性 | 是 | 是 | 是 |

::: tip 选择建议
- **加/删索引**：用原生 Online DDL，最简单。
- **改列类型、加主键、改字符集**：用 gh-ost（如果有 ROW binlog）。
- **没有 binlog 或有外键**：用 pt-osc。
- **表小于 100 万行**：直接 `ALTER`，几秒钟的事，不用折腾。
:::

## 21.8 一个真实的事故：加索引把库搞挂了

**背景**：某电商，订单表 8000 万行，要加一个索引。

**操作**：

```sql
ALTER TABLE orders ADD INDEX idx_shop_status (shop_id, status);
```

**结果**：执行后 30 秒，整个应用的数据库请求全部超时。

**原因**：

```text
T0: 运维执行 ALTER，等 MDL 排他锁
T0: 此时有一个报表事务已经跑了 15 分钟（持 MDL 共享锁）
T0+1s: 应用的 SELECT 请求到达，排在 ALTER 后面
T0+30s: 积压了 3000 个请求，连接池打满
T0+60s: 应用全部超时，监控告警
```

**根因**：那个 15 分钟的报表事务。ALTER 在等它，所有后续查询在等 ALTER。

**正确做法**：

```sql
-- 第 1 步：检查长事务
SELECT trx_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs, trx_query
FROM information_schema.INNODB_TRX ORDER BY secs DESC;

-- 第 2 步：如果有长事务，先 kill 或等
KILL <trx_mysql_thread_id>;

-- 第 3 步：设置 MDL 等待超时（避免无限等）
SET SESSION lock_wait_timeout = 5;

-- 第 4 步：低峰期执行
ALTER TABLE orders ADD INDEX idx_shop_status (shop_id, status), ALGORITHM=INPLACE, LOCK=NONE;
```

::: warn `lock_wait_timeout` 是必须的
默认 `lock_wait_timeout` 是 31536000 秒（一年）。这意味着 DDL 可以无限等下去，期间阻塞所有查询。

**执行任何 DDL 前，先设 `SET SESSION lock_wait_timeout = 5`。** 5 秒拿不到锁就放弃，不会造成雪崩。
:::

## 21.9 大表 DDL 的标准流程

```text
1. 评估
   - 表多大？行数？磁盘剩余空间够 2 倍吗？
   - 操作类型？支持 INSTANT / INPLACE / 必须 COPY？

2. 准备
   - 检查长事务，全部清理
   - 检查从库延迟，确保为 0
   - 确认 binlog 格式（如果用 gh-ost）

3. 演练
   - 在从库或测试库上执行一遍，记录耗时

4. 执行
   - 低峰期
   - SET SESSION lock_wait_timeout = 5
   - 指定 ALGORITHM 和 LOCK，避免静默降级
   - 监控 Threads_running 和从库延迟

5. 验证
   - 表结构正确
   - 索引生效（EXPLAIN）
   - 从库追上
```

## 21.10 本章小结

- 三种算法：INSTANT（改元数据）、INPLACE（原地）、COPY（重建）。
- INSTANT 加列瞬间完成，但次数有限（8.0.29 前 64 次）。
- INPLACE 大部分时间不锁写，但切换时需要短暂 MDL 排他。
- MDL 是队列的，一个长事务能让整张表不可用。
- 改列类型、加主键必须 COPY，用 gh-ost 或 pt-osc。
- gh-ost 读 binlog，pt-osc 用触发器。
- 执行 DDL 前必须设 `lock_wait_timeout`，并清理长事务。

::: do 动手试试
1. 在一张测试表上试 `ALGORITHM=INSTANT` 加列，用 `SHOW WARNINGS` 看是否真的用了 INSTANT。
2. 造一个长事务，然后执行 `ALTER`，观察 MDL 等待（`performance_schema.metadata_locks`）。
3. 跑 `python lab2-index/index_cost.py`，它会算不同索引方案下的 IO 成本，帮你判断"加这个索引值不值"。
:::
