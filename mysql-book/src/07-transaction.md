<!-- part: 第二部分　并发：事务、MVCC 与锁 -->
# 第 7 章　事务与隔离级别

事务的四个特性（ACID）人人会背，但**这四个特性在 InnoDB 里分别由什么机制保证**，能说清的人少得多。而一旦说清了，你就知道为什么 `innodb_flush_log_at_trx_commit=0` 会丢数据、为什么 RR 隔离级别下会"看起来像串行"、为什么有些死锁无法避免。

## 7.1 ACID 分别靠什么实现

| 特性 | 实现机制 | 相关章节 |
|---|---|---|
| **A** 原子性 | undo log（回滚日志） | 第 8 章 |
| **C** 一致性 | 由 A、I、D 共同保证，加上业务约束 | — |
| **I** 隔离性 | 锁 + MVCC | 第 8、9 章 |
| **D** 持久性 | redo log（重做日志） | 第 11 章 |

注意 **C（一致性）没有专门的机制**。它是"应用层的约束 + 数据库层的 AID"共同达成的结果。所以当你写了一个转账逻辑，扣了 A 没加 B，那不是数据库的锅。

## 7.2 四种隔离级别

SQL 标准定义了四种，InnoDB 全部支持：

| 级别 | 脏读 | 不可重复读 | 幻读 |
|---|---|---|---|
| READ UNCOMMITTED | ✅ 会 | ✅ 会 | ✅ 会 |
| READ COMMITTED (RC) | ❌ 不会 | ✅ 会 | ✅ 会 |
| REPEATABLE READ (RR) | ❌ 不会 | ❌ 不会 | ⚠️ 部分 |
| SERIALIZABLE | ❌ 不会 | ❌ 不会 | ❌ 不会 |

**InnoDB 默认是 RR**。这一点很重要，因为 Oracle、PostgreSQL、SQL Server 默认都是 RC。很多从 Oracle 迁过来的团队会惊讶地发现"同样的代码行为不一样"。

### 脏读

读到别的事务**未提交**的修改。

```text
T1: BEGIN; UPDATE accounts SET balance = 0 WHERE id = 1;
T2: BEGIN; SELECT balance FROM accounts WHERE id = 1;  -- 读到 0
T1: ROLLBACK;                                          -- T1 回滚了
```

T2 读到的 0 从未真实存在过。

### 不可重复读

同一个事务内，两次读同一行，结果不同。

```text
T1: BEGIN; SELECT balance FROM accounts WHERE id=1;  -- 100
T2: BEGIN; UPDATE accounts SET balance=200 WHERE id=1; COMMIT;
T1: SELECT balance FROM accounts WHERE id=1;         -- 200（变了）
```

### 幻读

同一个事务内，两次执行**同一个范围查询**，第二次多出了行。

```text
T1: BEGIN; SELECT COUNT(*) FROM orders WHERE amount > 100;  -- 10
T2: BEGIN; INSERT INTO orders (amount) VALUES (200); COMMIT;
T1: SELECT COUNT(*) FROM orders WHERE amount > 100;         -- 11（多了）
```

## 7.3 InnoDB 的 RR 其实解决了幻读

标准说 RR 允许幻读，但 **InnoDB 的 RR 在"快照读"下不会幻读**。

原因：MVCC 的 Read View 在事务开始时创建，之后所有快照读都用这个 View。新插入的行的事务 ID 大于 View 的 `max_trx_id`，所以对它不可见。

但**当前读**（`SELECT ... FOR UPDATE`、`UPDATE`、`DELETE`）会读到最新数据，这时可能出现幻读——除非加间隙锁。

::: note 一个经典的矛盾
```sql
-- 事务 A
BEGIN;
SELECT * FROM orders WHERE id = 999;   -- 空
-- 事务 B 插入 id=999 并提交
-- 事务 A 继续
INSERT INTO orders (id, ...) VALUES (999, ...);  -- 报主键冲突！
```

A 明明"没看到"这行，插入却冲突了。这就是**快照读和当前读的不一致**：`INSERT` 是当前读，它要检查唯一约束，看到的是最新数据。

这不是 bug，是 MVCC 的固有特性。理解它，才能理解为什么"先查后插"在并发下不可靠。
:::

## 7.4 怎么改隔离级别

```sql
-- 查看
SELECT @@transaction_isolation;   -- 8.0
SELECT @@tx_isolation;            -- 5.7

-- 会话级
SET SESSION transaction_isolation = 'READ-COMMITTED';

-- 全局（只影响新连接）
SET GLOBAL transaction_isolation = 'READ-COMMITTED';
```

配置文件中：

```ini
[mysqld]
transaction-isolation = READ-COMMITTED
```

## 7.5 RR 还是 RC？这是一个真实的取舍

国内互联网公司大量使用 **RC**，原因有三个：

**① 减少间隙锁，降低死锁概率**

RR 下为了防止幻读，`UPDATE`/`DELETE` 会加**间隙锁（Gap Lock）**，锁住索引记录之间的"空隙"。这大幅提高了死锁概率。

RC 下没有间隙锁（除了外键检查和唯一性检查），死锁少很多。

**② 半一致性读（semi-consistent read）**

RC 下，`UPDATE` 遇到不匹配的行会**立即释放锁**，而不是等到语句结束。这让并发更新不同行的场景吞吐高很多。

**③ 主从复制更安全**

RC 下 binlog 用 ROW 格式时，锁范围小，主从冲突少。

::: warn 但 RC 也有代价
**代价一：不可重复读。** 同一个事务里两次查询结果可能不同。如果业务代码依赖"事务内读到的数据不变"，会出问题。

**代价二：binlog 格式必须是 ROW。** RC 下用 STATEMENT 格式会导致主从不一致（因为语句执行顺序不同）。所以切 RC 必须同时确认 `binlog_format=ROW`。

**代价三：迁移成本。** 从 RR 切到 RC，要重新审视所有依赖"事务内一致性读"的代码。
:::

**我的建议**：新项目用 RC + ROW binlog，老项目保持 RR 不动。切换的收益（减少死锁）通常小于风险（隐藏的行为变化）。

## 7.6 事务的写法规范

事务不只是 `BEGIN ... COMMIT`，写法直接影响锁持有时间。

### ① 事务要短

```sql
-- 坏：事务里调外部接口
BEGIN;
UPDATE inventory SET stock = stock - 1 WHERE sku = 'A001';
CALL external_payment_api(...);   -- 可能耗时 3 秒
COMMIT;
```

这 3 秒里，`sku='A001'` 这一行一直被锁着。所有买这个商品的请求都排队。

**正确做法**：把外部调用移到事务外。

```sql
BEGIN;
UPDATE inventory SET stock = stock - 1 WHERE sku = 'A001' AND stock > 0;
COMMIT;
-- 事务外调支付接口，失败则补偿
```

### ② 按固定顺序访问

多个事务涉及同一批行时，按**相同的顺序**加锁，能避免大部分死锁。

```sql
-- 转账：永远按 id 从小到大加锁
BEGIN;
UPDATE accounts SET balance = balance - 100 WHERE id = 1;  -- 小的先
UPDATE accounts SET balance = balance + 100 WHERE id = 2;  -- 大的后
COMMIT;
```

如果 A 转账给 B 时锁 1→2，B 转账给 A 时锁 2→1，就会死锁。

### ③ 不要在事务里做 DDL

`ALTER TABLE` 会隐式提交当前事务，而且可能锁表。

### ④ 避免大事务

```sql
-- 危险：一次更新 100 万行
UPDATE orders SET status = 3 WHERE created_at < '2025-01-01';
```

这会产生：
- 巨大的 undo log（回滚段膨胀）
- 大量的 binlog（主从延迟）
- 长时间的锁持有
- 可能撑爆 `innodb_log_file_size`

**正确做法**：分批。

```sql
-- 每批 1000 行，循环执行
UPDATE orders SET status = 3 
WHERE created_at < '2025-01-01' AND status != 3 
LIMIT 1000;
```

## 7.7 一个真实的故障：长事务拖垮整个库

某次大促前，一个运维执行了：

```sql
BEGIN;
DELETE FROM order_logs WHERE created_at < '2025-01-01';
-- 卡住了，等了几分钟，Ctrl+C
```

`Ctrl+C` 并不会回滚——它只是中断了客户端，**服务端还在执行回滚**。100 万行的回滚，花了 40 分钟。

这 40 分钟里：
- undo log 持续增长，磁盘水位告警
- `history list length` 暴涨，purge 线程跟不上
- 所有查询都要沿着 undo 链找可见版本，**全库变慢**

::: warn 怎么发现长事务
```sql
SELECT trx_id, trx_state, trx_started,
       TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs,
       trx_rows_locked, trx_rows_modified, trx_query
FROM information_schema.INNODB_TRX
ORDER BY secs DESC;
```

任何超过 60 秒的事务都该告警。超过 600 秒的，直接 kill 掉（`KILL <thread_id>`），但要先确认它在干什么。

**注意**：`KILL` 只是发起回滚，回滚本身可能还要很久。
:::

## 7.8 本章小结

- ACID 里 A 靠 undo、I 靠锁+MVCC、D 靠 redo，C 没有专门机制。
- InnoDB 默认 RR，Oracle/PG 默认 RC，迁移时要特别注意行为差异。
- InnoDB 的 RR 在快照读下不会幻读，但当前读会。
- 快照读和当前读的不一致，是"先查后插"不可靠的根源。
- RC 减少间隙锁和死锁，但要求 binlog 必须是 ROW 格式。
- 事务要短、按固定顺序访问、避免大事务。
- 长事务的危害不只是锁，还有 undo 膨胀导致的**全库变慢**。

::: do 动手试试
1. 开两个会话，把隔离级别设为 RC 和 RR，分别验证"不可重复读"是否发生。
2. 查当前的长事务：
```sql
SELECT trx_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs, trx_query
FROM information_schema.INNODB_TRX ORDER BY secs DESC LIMIT 5;
```
3. 在一个事务里 `SELECT` 后不提交，另开一个会话看 `information_schema.INNODB_TRX` 里的 `trx_rows_locked`。
:::
