# 第 10 章　死锁：从检测到预防

死锁不是 bug，是并发系统的必然产物。只要有两个以上的事务，以不同的顺序竞争两个以上的资源，就可能死锁。

MySQL 的处理方式是：**检测到就回滚代价最小的那个**。所以死锁本身不可怕，可怕的是**频繁死锁**和**看不出来为什么死锁**。

## 10.1 一个最小的死锁

```text
T1: BEGIN; UPDATE t SET c=1 WHERE id=1;   -- 锁 id=1
T2: BEGIN; UPDATE t SET c=2 WHERE id=2;   -- 锁 id=2
T1: UPDATE t SET c=1 WHERE id=2;          -- 等 T2
T2: UPDATE t SET c=2 WHERE id=1;          -- 等 T1 → 死锁
```

等待图：

```text
T1 ──等待──▶ T2
 ▲            │
 └────等待────┘
```

InnoDB 每 10ms 检查一次等待图（由 `innodb_deadlock_detect` 控制，默认 ON），发现环就回滚**持有锁最少**的事务。

回滚的那个会收到：

```text
ERROR 1213 (40001): Deadlock found when trying to get lock;
try restarting transaction
```

## 10.2 读死锁日志

```sql
SHOW ENGINE INNODB STATUS\G
```

找 `LATEST DETECTED DEADLOCK` 段：

```text
------------------------
LATEST DETECTED DEADLOCK
------------------------
2026-11-20 14:32:11 0x7f8b2c0a1700
*** (1) TRANSACTION:
TRANSACTION 4210, ACTIVE 3 sec starting index read
mysql tables in use 1, locked 1
LOCK WAIT 3 lock struct(s), heap size 1136, 2 row lock(s), undo log entries 1
MySQL thread id 12, OS thread handle 140237, query id 88 localhost root updating
UPDATE orders SET status = 2 WHERE id = 100

*** (1) HOLDS THE LOCK(S):
RECORD LOCKS space id 2 page no 4 n bits 72 index PRIMARY of table `db`.`orders`
trx id 4210 lock_mode X locks rec but not gap
Record lock, heap no 2 PHYSICAL RECORD: n_fields 5; compact format; info bits 0
 0: len 8; hex 0000000000000064; asc        d;;   ← id=100

*** (1) WAITING FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 2 page no 4 n bits 72 index PRIMARY of table `db`.`orders`
trx id 4210 lock_mode X locks rec but not gap waiting
Record lock, heap no 4 PHYSICAL RECORD: n_fields 5
 0: len 8; hex 00000000000000c8; asc        ;;;   ← id=200

*** (2) TRANSACTION:
TRANSACTION 4211, ACTIVE 2 sec starting index read
...
*** (2) HOLDS THE LOCK(S):
 0: len 8; hex 00000000000000c8; asc        ;;;   ← id=200
*** (2) WAITING FOR THIS LOCK TO BE GRANTED:
 0: len 8; hex 0000000000000064; asc        d;;   ← id=100

*** WE ROLL BACK TRANSACTION (2)
```

**怎么读**：

1. 看两个事务的 `HOLDS`（持有什么）和 `WAITING FOR`（等什么）
2. T1 持有 100 等 200；T2 持有 200 等 100 → 环
3. 最后一行 `WE ROLL BACK TRANSACTION (2)` 告诉你回滚了谁

`hex` 字段是主键值的十六进制。`0000000000000064` = 100，`00000000000000c8` = 200。

::: tip 一个快速的换算方法
日志里的 `hex` 是二进制，不方便看。可以先用 `SELECT HEX(100)` 之类的确认，或者直接看 `asc` 后面的可读部分（如果是字符串主键）。

数字主键的话，记住 `0x64=100`、`0xC8=200` 这类常见值就够快速判断了。
:::

## 10.3 五种常见的死锁模式

### 模式 1：相反顺序更新同一批行

```sql
-- 事务 A
UPDATE accounts SET balance = balance - 100 WHERE id = 1;
UPDATE accounts SET balance = balance + 100 WHERE id = 2;

-- 事务 B（相反顺序）
UPDATE accounts SET balance = balance - 50 WHERE id = 2;
UPDATE accounts SET balance = balance + 50 WHERE id = 1;
```

**解法**：按固定顺序（比如 id 升序）加锁。

```sql
-- 无论谁转给谁，都按 id 小的先锁
UPDATE accounts SET balance = balance - 100 WHERE id = 1;
UPDATE accounts SET balance = balance + 100 WHERE id = 2;
```

### 模式 2：唯一键冲突导致的死锁

```sql
-- 表：id 主键，uk_a 唯一索引
-- T1
INSERT INTO t (id, a) VALUES (1, 100);
-- T2
INSERT INTO t (id, a) VALUES (2, 100);   -- 唯一键冲突，等待
-- T1
INSERT INTO t (id, a) VALUES (2, 200);   -- 需要 id=2 的锁，但 T2 持有 → 死锁
```

这类死锁很隐蔽，因为 SQL 看起来毫无关联。

**解法**：`INSERT ... ON DUPLICATE KEY UPDATE` 或者先 `SELECT` 检查（但要注意 7.3 说的快照读问题）。

### 模式 3：间隙锁 + 插入

```sql
-- T1
SELECT * FROM t WHERE id BETWEEN 5 AND 10 FOR UPDATE;  -- 锁 (0,5],(5,10]
-- T2
SELECT * FROM t WHERE id BETWEEN 8 AND 15 FOR UPDATE;  -- 锁 (5,10],(10,15]
-- T1
INSERT INTO t VALUES (7, ...);   -- 等 T2 的 (5,10] 间隙锁
-- T2
INSERT INTO t VALUES (12, ...);  -- 等 T1 的 ... 
```

两个范围查询部分重叠，各自持有对方需要的间隙锁。

**解法**：改用 RC 隔离级别（没有间隙锁），或者缩小范围。

### 模式 4：`INSERT ... SELECT` 从同表读

```sql
INSERT INTO t2 SELECT * FROM t1 WHERE ...;
```

`INSERT ... SELECT` 会对源表加共享锁（在 RR 下）。如果同时有另一个事务在改 `t1`，可能死锁。

**解法**：`SET SESSION transaction_isolation = 'READ-COMMITTED'`，或者先 `SELECT` 到应用层再插入。

### 模式 5：不同索引导致的锁顺序

```sql
-- 表有 idx_a 和 idx_b
-- T1: 走 idx_a
UPDATE t SET ... WHERE a = 1;
-- T2: 走 idx_b
UPDATE t SET ... WHERE b = 1;
```

两个事务用不同的索引加锁，加锁顺序不同（一个按 a 的顺序，一个按 b 的顺序），可能死锁。

**解法**：让查询走同一个索引，或者用 `FORCE INDEX`。

## 10.4 死锁检测 vs 死锁超时

```ini
innodb_deadlock_detect = ON       # 默认开
innodb_lock_wait_timeout = 50     # 默认 50 秒
```

**死锁检测（ON）**：主动检查等待图，发现环立即回滚。代价是每次加锁都要检查，高并发下有 CPU 开销。

**死锁超时**：等不到锁就超时回滚。不消耗检测 CPU，但响应慢（默认 50 秒）。

::: warn 什么时候该关掉死锁检测
在**极高并发**（几千 QPS 同时更新同一批行）的场景，死锁检测的 CPU 开销可能成为瓶颈。这时可以关掉它，靠 `innodb_lock_wait_timeout` 兜底。

但这是个 trade-off：关掉后，死锁要等到超时才释放，可能是 50 秒。所以必须同时把 `innodb_lock_wait_timeout` 调小（比如 5 秒）。

绝大多数场景不该关。
:::

## 10.5 死锁的预防清单

按有效性排序：

| 措施 | 有效性 | 成本 |
|---|---|---|
| 按固定顺序访问 | ⭐⭐⭐⭐⭐ | 改代码 |
| 缩短事务 | ⭐⭐⭐⭐⭐ | 改代码 |
| 用 RC 隔离级别 | ⭐⭐⭐⭐ | 行为变化风险 |
| 减少间隙锁（用唯一索引等值） | ⭐⭐⭐⭐ | 改索引 |
| 加索引避免全表扫 | ⭐⭐⭐⭐ | 加索引 |
| 降低并发（队列化） | ⭐⭐⭐ | 架构改动 |
| 捕获死锁并重试 | ⭐⭐⭐ | 改代码 |

**"捕获并重试"是最后一道防线，不是解决方案**。死锁频繁时，重试只会让情况更糟（更多重试 → 更多竞争）。

## 10.6 应用层怎么处理死锁

死锁回滚是**正常现象**，应用必须能处理。

```python
import pymysql
import time

def update_with_retry(conn, sql, params, max_retry=3):
    for attempt in range(max_retry):
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
            conn.commit()
            return True
        except pymysql.err.OperationalError as e:
            conn.rollback()
            code = e.args[0]
            # 1213 = 死锁，1205 = 锁等待超时
            if code in (1213, 1205) and attempt < max_retry - 1:
                time.sleep(0.05 * (2 ** attempt))   # 指数退避
                continue
            raise
    return False
```

三个要点：

1. **必须 `rollback`**。死锁后事务已被回滚，但连接状态需要清理。
2. **指数退避**。立即重试会加剧竞争。
3. **限制重试次数**。3 次还失败，说明不是偶发，应该报错让人看。

## 10.7 一个真实案例：批量导入引发的死锁风暴

某次数据迁移，用 20 个线程并发 `INSERT ... ON DUPLICATE KEY UPDATE` 到同一张表。

结果：每秒几十次死锁，迁移速度只有预期的 1/10。

**分析**：`ON DUPLICATE KEY UPDATE` 在遇到冲突时，会先加共享锁检查，再升级为排他锁。20 个线程并发，锁升级的顺序不确定，形成环。

**解决**：

1. 按主键排序后再插入（保证加锁顺序一致）
2. 降低并发到 4
3. 改用 `REPLACE INTO`（虽然它会删+插，但锁行为更简单）

最终速度提升了 6 倍。

::: tip 一句话记住
死锁的根因永远是"**加锁顺序不一致**"。找到那个不一致的地方（可能是 SQL 顺序、可能是索引选择、可能是并发线程），就能根治。重试只是掩盖。
:::

## 10.8 本章小结

- 死锁是并发系统的必然产物，InnoDB 检测到就回滚代价最小的事务。
- 读死锁日志的关键是看 `HOLDS` 和 `WAITING FOR` 的对应关系。
- 五种常见模式：相反顺序、唯一键冲突、间隙锁重叠、`INSERT...SELECT`、不同索引。
- 死锁检测有 CPU 开销，极高并发下可以关掉，但要同时调小超时。
- 预防的核心是"固定加锁顺序"，重试是最后防线。
- 应用层必须捕获 1213 并重试，且要指数退避。

::: do 动手试试
1. 造一个最小死锁，看 `SHOW ENGINE INNODB STATUS` 的输出。
2. 用 `performance_schema.data_lock_waits` 实时观察等待关系。
3. 跑 `python lab4-lock/lock.py`，它会模拟 4 种死锁场景并画等待图。
4. 把隔离级别改成 RC，重跑间隙锁那个场景，观察死锁是否消失。
:::
