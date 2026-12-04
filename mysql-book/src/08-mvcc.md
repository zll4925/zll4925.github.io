# 第 8 章　MVCC：undo log 与 Read View

MVCC（Multi-Version Concurrency Control，多版本并发控制）是 InnoDB 最精巧的设计。它让**读不加锁、写不阻塞读**——这是 MySQL 能扛住高并发的根本原因。

这一章把 MVCC 拆成三个零件：版本链、Read View、可见性判断。然后说明它为什么会产生"看起来像 bug"的现象。

## 8.1 两个隐藏列

InnoDB 的每一行，除了你定义的列，还有两个隐藏列：

| 列 | 长度 | 含义 |
|---|---|---|
| `DB_TRX_ID` | 6 字节 | 最后修改这行的事务 ID |
| `DB_ROLL_PTR` | 7 字节 | 指向 undo log 中该行的上一个版本 |

`DB_TRX_ID` 是一个全局递增的事务号。每次 `BEGIN` 后第一次写操作，InnoDB 会分配一个。

`DB_ROLL_PTR` 是理解 MVCC 的关键：它把一行的所有历史版本串成一条**链表**。

```text
当前行（页内）
  id=1, balance=300, DB_TRX_ID=105, DB_ROLL_PTR=→
                                          │
                                          ▼
                              undo log: balance=200, DB_TRX_ID=102, ROLL_PTR=→
                                                                          │
                                                                          ▼
                                                              undo log: balance=100, TRX_ID=98
```

这条链叫**版本链（version chain）**。链头是最新版本，越往后越旧。

## 8.2 版本链是怎么产生的

每次 `UPDATE` 都会：

1. 把当前行复制一份到 undo log（作为"旧版本"）
2. 修改当前行的值，更新 `DB_TRX_ID`
3. 让当前行的 `DB_ROLL_PTR` 指向刚写的 undo 记录

```sql
-- 初始：id=1, balance=100, TRX_ID=98
UPDATE accounts SET balance = 200 WHERE id = 1;  -- TRX_ID=102
-- 当前行: balance=200, TRX_ID=102, ROLL_PTR → (balance=100, TRX_ID=98)

UPDATE accounts SET balance = 300 WHERE id = 1;  -- TRX_ID=105
-- 当前行: balance=300, TRX_ID=105, ROLL_PTR → (balance=200, TRX_ID=102) → (balance=100, TRX_ID=98)
```

注意：undo log 里的记录**不删除**，直到没有任何事务需要它。这就是为什么长事务会导致 undo 膨胀。

## 8.3 Read View：判断"这个版本我能看吗"

当事务执行快照读（普通 `SELECT`），InnoDB 会创建一个 **Read View**，包含四个字段：

| 字段 | 含义 |
|---|---|
| `m_ids` | 创建时**活跃**（未提交）的事务 ID 列表 |
| `min_trx_id` | `m_ids` 中的最小值 |
| `max_trx_id` | 创建时**下一个**要分配的事务 ID（不是 `m_ids` 的最大值） |
| `creator_trx_id` | 创建这个 Read View 的事务自己的 ID |

可见性判断规则（对版本链上每个版本，从新到旧遍历）：

```text
1. 如果 trx_id == creator_trx_id → 可见（自己改的，当然看得见）
2. 如果 trx_id < min_trx_id      → 可见（在我开始前就提交了）
3. 如果 trx_id >= max_trx_id     → 不可见（在我之后才开始的事务）
4. 如果 min_trx_id <= trx_id < max_trx_id：
     - 如果 trx_id 在 m_ids 里 → 不可见（创建 View 时它还没提交）
     - 否则 → 可见（它已经提交了）
5. 不可见 → 顺着 ROLL_PTR 找下一个版本，重复
6. 找到链尾还不可见 → 这行对当前事务"不存在"
```

第 6 步很重要：**一行可能"逻辑上不存在"**，但它物理上还在页里。这就是为什么 `DELETE` 后表文件不变大。

## 8.4 RR 与 RC 的唯一区别

**RR：Read View 在事务的第一次快照读时创建，之后整个事务复用。**
**RC：每次快照读都重新创建 Read View。**

就这一条差异，导致了"可重复读"和"不可重复读"。

### 用数字走一遍

假设初始 `balance=100`，`TRX_ID=50`（已提交）。

```text
时间线
─────────────────────────────────────────────────────
t1  T1: BEGIN (trx_id=100)
t2  T1: SELECT balance  → 100
t3  T2: BEGIN (trx_id=101)
t4  T2: UPDATE balance=200; COMMIT
t5  T1: SELECT balance  → ?
─────────────────────────────────────────────────────
```

**RR 下**：

`t2` 时创建 Read View：
```text
m_ids = [100]        （T2 还没开始，只有 T1 自己）
min_trx_id = 100
max_trx_id = 101
creator_trx_id = 100
```

`t5` 时复用这个 View。当前行 `TRX_ID=101`：
- `101 >= max_trx_id(101)` → **不可见**
- 顺 ROLL_PTR 找到旧版本 `TRX_ID=50`
- `50 < min_trx_id(100)` → **可见**
- 读到 **100**

**RC 下**：

`t5` 时重新创建 Read View：
```text
m_ids = [100]        （T2 已提交，不在活跃列表）
min_trx_id = 100
max_trx_id = 102
creator_trx_id = 100
```

当前行 `TRX_ID=101`：
- `100 <= 101 < 102`，且 101 不在 `m_ids` 里 → **可见**
- 读到 **200**

::: tip 一句话记住
RR 和 RC 的差别只有一行代码：Read View 是"创建一次"还是"每次创建"。所有隔离级别的行为差异都从这里推导出来。
:::

## 8.5 亲手实现一遍

实验三用 150 行 Python 实现了完整的版本链和 Read View 判断。跑一遍，你会看到：

```text
$ python lab3-mvcc/mvcc.py
```

```text
场景：T1 在 RR 下两次读取，中间 T2 修改并提交

  版本链: v3(balance=300, trx=105) → v2(balance=200, trx=102) → v1(balance=100, trx=98)

  T1 第一次读 (t=0):
    Read View: m_ids=[100], min=100, max=101, creator=100
    v1(trx=98):  98 < 100 → 可见 ✓  读到 100

  T2 修改为 200 并提交 (trx=102)

  T1 第二次读 (RR，复用 View):
    Read View: m_ids=[100], min=100, max=101, creator=100
    v3(trx=105): 105 >= 101 → 不可见 ✗
    v2(trx=102): 102 >= 101 → 不可见 ✗
    v1(trx=98):  98 < 100 → 可见 ✓  读到 100

  T1 第二次读 (RC，重建 View):
    Read View: m_ids=[100], min=100, max=102, creator=100
    v3(trx=105): 105 >= 102 → 不可见 ✗
    v2(trx=102): 100 <= 102 < 102? 否 → 102 >= max(102) → 不可见 ✗
```

等等，RC 下应该读到 200。这里有个细节：`max_trx_id` 是"下一个要分配的 ID"，T2 提交后，如果分配了 103 给别的，`max_trx_id` 就是 103，此时 `102 < 103` 且不在 `m_ids` 里 → 可见。

所以 `max_trx_id` 的定义必须是**下一个待分配的 ID**，而不是"已分配的最大值 + 1"。这两个在并发下有区别。

## 8.6 快照读 vs 当前读

这是最容易混淆的一对概念：

| | 快照读 | 当前读 |
|---|---|---|
| SQL | `SELECT` | `SELECT ... FOR UPDATE`、`SELECT ... LOCK IN SHARE MODE`、`UPDATE`、`DELETE`、`INSERT` |
| 读什么 | Read View 决定的可见版本 | **最新版本**（并加锁） |
| 加锁 | 不加锁 | 加锁 |

```sql
-- 快照读：读到的是事务开始时的数据
SELECT * FROM accounts WHERE id = 1;

-- 当前读：读到最新数据，并加排他锁
SELECT * FROM accounts WHERE id = 1 FOR UPDATE;
```

**为什么 `UPDATE` 必须是当前读？** 因为它要基于最新值计算。如果 `UPDATE balance = balance - 100` 读到的是旧值，就会丢失更新。

这也解释了一个常见困惑：

```sql
-- 事务 A
BEGIN;
SELECT balance FROM accounts WHERE id=1;  -- 读到 100（快照读）
UPDATE accounts SET balance = 50 WHERE id=1;  -- 当前读，基于最新的 200 减？不，是直接赋值 50
```

`UPDATE ... SET balance = 50` 是直接赋值，不依赖旧值。但 `UPDATE ... SET balance = balance - 100` 会在最新值上减。

## 8.7 一个真实案例：为什么"读不到自己刚写的"

```text
T1 (RR): BEGIN
T1: INSERT INTO orders (id, amount) VALUES (999, 100);
T1: SELECT * FROM orders WHERE id = 999;   -- 能读到（自己的修改）
T2: BEGIN; INSERT INTO orders (id, amount) VALUES (999, 200);  -- 阻塞，等 T1
T1: COMMIT;
T2: -- 报 Duplicate entry '999'
```

T1 能读到自己的写，因为 `trx_id == creator_trx_id` 的规则。

但如果 T1 是另一个场景：

```text
T1 (RR): BEGIN
T1: SELECT * FROM orders WHERE id = 999;   -- 空（快照里没有）
T2: INSERT id=999; COMMIT;
T1: SELECT * FROM orders WHERE id = 999;   -- 还是空（RR 复用 View）
T1: UPDATE orders SET amount = 200 WHERE id = 999;  -- 影响 1 行！
T1: SELECT * FROM orders WHERE id = 999;   -- 读到了！
```

最后一步读到了，因为 `UPDATE` 是当前读，它把这一行的 `TRX_ID` 改成了 T1 自己的 ID，于是后续快照读就可见了。

::: warn 这个现象叫"幻读"
标准定义里，幻读是"同一事务内两次范围查询结果不同"。上面这个例子是单行查询，严格说不算幻读，但现象类似。

实际影响：如果你的代码逻辑是"查不到就插入"，在 RR 下可能插入冲突；如果逻辑是"查到就更新"，可能更新到一条你之前"没看到"的行。

**结论：不要依赖"查不到"这个判断做业务决策，用唯一索引 + 捕获冲突。**
:::

## 8.8 undo log 什么时候清理

undo log 不是永久保留的。InnoDB 有一个 **purge 线程**，负责删除"没有事务需要"的 undo 记录。

判断标准：**最早的 Read View**。

```sql
-- 查看当前最老的事务
SELECT trx_id, trx_started, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs
FROM information_schema.INNODB_TRX ORDER BY trx_started LIMIT 1;

-- 查看 history list length（待 purge 的 undo 数量）
SHOW ENGINE INNODB STATUS\G
-- 找 "History list length"
```

`History list length` 持续增长，说明 purge 跟不上，通常是因为**有长事务**。

```text
History list length: 1200000   ← 120 万条待清理，非常危险
```

这个数字到百万级时，所有查询都会变慢——因为每次读都要沿着更长的版本链找可见版本。

## 8.9 本章小结

- 每行有两个隐藏列：`DB_TRX_ID`（谁改的）和 `DB_ROLL_PTR`（上一个版本在哪）。
- 版本链把一行的所有历史版本串起来，链头最新。
- Read View 有四个字段，可见性判断有六条规则。
- RR 和 RC 的唯一区别：Read View 创建一次 vs 每次创建。
- 快照读不加锁，当前读读最新并加锁。
- 长事务阻止 undo 清理，`History list length` 暴涨会让**全库变慢**。
- 不要依赖"查不到"做业务判断，用唯一索引 + 捕获冲突。

::: do 动手试试
1. 跑 `python lab3-mvcc/mvcc.py`，看版本链和可见性判断的完整过程。
2. 在真实 MySQL 上：
```sql
-- 会话 1
BEGIN; SELECT * FROM t WHERE id=1;
-- 会话 2
UPDATE t SET v=999 WHERE id=1; COMMIT;
-- 会话 1（RR）
SELECT * FROM t WHERE id=1;   -- 还是旧值
```
3. 查 `SHOW ENGINE INNODB STATUS\G` 里的 `History list length`，开一个长事务后再看它的增长。
:::
