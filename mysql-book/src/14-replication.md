<!-- part: 第四部分　复制与高可用 -->
# 第 14 章　主从复制：三个线程与一次完整的同步

主从复制的原理可以用一句话说完：**主库把 binlog 发给从库，从库重放**。但这句话漏掉了所有出问题的地方——位点、并行、半同步、延迟。

这一章从"一条 INSERT 怎么到从库"开始，把复制链路走一遍。

## 14.1 三个线程

```text
主库                                    从库
┌──────────────┐                  ┌──────────────────┐
│ 用户线程      │                  │  SQL 线程         │
│   ↓ 写        │                  │   ↑ 重放          │
│ binlog       │                  │  relay log        │
│   ↓          │   ──网络──▶      │   ↑ 写入          │
│ dump 线程 ①   │                  │  IO 线程 ②        │
└──────────────┘                  └──────────────────┘
```

| 线程 | 在哪 | 干什么 |
|---|---|---|
| **dump 线程** | 主库 | 读 binlog，发给从库 |
| **IO 线程** | 从库 | 接收 binlog，写入 relay log |
| **SQL 线程** | 从库 | 读 relay log，重放 |

一条 `INSERT` 的旅程：

```text
1. 主库执行 INSERT，写 binlog
2. 从库的 IO 线程向主库发起 COM_BINLOG_DUMP，带上"我要从哪个位点开始"
3. 主库的 dump 线程读 binlog，通过网络发给从库
4. 从库 IO 线程收到，写入本地 relay log
5. 从库 SQL 线程读 relay log，执行（ROW 格式下是直接改行）
```

两个位点要注意：

- `Read_Master_Log_Pos`：IO 线程读到哪（网络传输进度）
- `Exec_Master_Log_Pos`：SQL 线程执行到哪（重放进度）

**复制延迟 = `Read_Master_Log_Pos` 和 `Exec_Master_Log_Pos` 的差距**，不是时间差。

## 14.2 延迟的两个来源

延迟可能来自两处：

**来源一：IO 线程跟不上（网络或主库压力）**

```text
Seconds_Behind_Master 增长，但 Exec_Master_Log_Pos 和 Read_Master_Log_Pos 几乎相等
```

说明 binlog 还没传过来。原因：网络带宽不够、主库 dump 线程被阻塞、主库 binlog 太大。

**来源二：SQL 线程跟不上（从库重放慢）**

```text
Read_Master_Log_Pos 远大于 Exec_Master_Log_Pos
```

说明 binlog 已经收到了，但重放不完。原因：从库硬件差、单线程重放、大事务。

::: warn `Seconds_Behind_Master` 会骗人
它算的是"SQL 线程正在执行的事务的时间戳"和"当前时间"的差。

三种情况下它会显示 0 但实际有延迟：
1. IO 线程断了（它显示 NULL，但很多人不看）
2. 主库长时间没有写入（没有新事务，自然"不延迟"）
3. 大事务正在执行（时间戳是事务开始的，不是当前的）

**更可靠的做法**：用 `pt-heartbeat` 打心跳，或者对比主从的实际数据。
:::

## 14.3 并行复制

5.6 之前，从库只有一个 SQL 线程，重放是串行的。主库 16 核并发写，从库 1 核串行重放，延迟必然增长。

MySQL 的并行复制演进了三代：

### 第一代：按库并行（5.6）

```ini
slave_parallel_workers = 8
slave_parallel_type = DATABASE
```

不同库的事务可以并行。问题是：**单库多表无效**。而现实中大量系统是单库的。

### 第二代：按组提交并行（5.7）

```ini
slave_parallel_type = LOGICAL_CLOCK
```

原理：主库上在同一组提交（group commit）里的事务，说明它们**没有锁冲突**，可以在从库并行重放。

这是重大突破，因为它不依赖库的数量。

但有个限制：只有"同时提交"的事务才能并行。如果主库是串行提交的（低并发），从库也只能串行。

### 第三代：WRITESET（8.0）

```ini
binlog_transaction_dependency_tracking = WRITESET
```

原理：记录每个事务**改了哪些行**（用 hash 表示）。只要两个事务改的行不重叠，就能并行——不管它们是否同时提交。

这让低并发场景也能并行，效果显著。

| 版本 | 并行依据 | 单库多表 | 低并发 |
|---|---|---|---|
| 5.6 DATABASE | 库 | ❌ | ❌ |
| 5.7 LOGICAL_CLOCK | 组提交 | ✅ | ❌ |
| 8.0 WRITESET | 行集合 | ✅ | ✅ |

::: tip 一句话记住
并行复制的演进方向是：**从"粗粒度"（库）到"细粒度"（行）**。粒度越细，能并行的机会越多。
:::

## 14.4 半同步复制

默认的异步复制有个致命问题：**主库提交成功，但 binlog 还没到从库时主库挂了，数据就丢了**。

半同步复制（semi-sync）解决这个问题：

```text
1. 主库提交事务，写 binlog
2. 等待至少 N 个从库确认"我收到了"（写入 relay log）
3. 收到确认后才返回"成功"给客户端
```

注意：只等"收到"，不等"执行完"。所以叫"半"同步。

配置：

```sql
-- 主库
INSTALL PLUGIN rpl_semi_sync_master SONAME 'semisync_master.so';
SET GLOBAL rpl_semi_sync_master_enabled = 1;
SET GLOBAL rpl_semi_sync_master_timeout = 1000;   -- 1 秒

-- 从库
INSTALL PLUGIN rpl_semi_sync_slave SONAME 'semisync_slave.so';
SET GLOBAL rpl_semi_sync_slave_enabled = 1;
```

8.0.26+ 改名为 `rpl_semi_sync_source` / `rpl_semi_sync_replica`。

### 超时降级

`rpl_semi_sync_master_timeout = 1000` 意味着：等 1 秒还没确认，就**降级为异步**，继续提交。

这个设计很务实——它保证"从库全挂时主库还能写"，代价是"这期间的数据可能丢"。

```sql
-- 看降级了多少次
SHOW STATUS LIKE 'Rpl_semi_sync_master_no_tx';   -- 降级次数
SHOW STATUS LIKE 'Rpl_semi_sync_master_yes_tx';  -- 成功次数
```

`no_tx` 持续增长，说明从库一直跟不上，半同步形同虚设。

::: warn 半同步不能防"主库挂了从库也挂了"
它只保证"至少一个从库收到了"。如果那个从库也挂了，数据还是没了。

真正的强一致需要 **组复制（Group Replication）** 或 **Paxos 类协议**，代价是更高的延迟。
:::

## 14.5 复制的四种拓扑

### ① 一主一从

```text
Master ──▶ Slave
```

最简单，用于备份或读扩展。

### ② 一主多从

```text
         ┌──▶ Slave 1（读）
Master ──┼──▶ Slave 2（读）
         └──▶ Slave 3（备份）
```

主库的 dump 线程要为每个从库服务，从库多了主库压力大。

### ③ 级联复制

```text
Master ──▶ Slave 1 ──▶ Slave 2
                  └──▶ Slave 3
```

Slave 1 既做从库又做主库（`log_slave_updates=ON`）。减轻主库压力，但增加延迟。

### ④ 双主

```text
Master A ⇄ Master B
```

两个主库互为主从。写入可以分散到两边（但要注意自增 ID 冲突和写冲突）。

::: warn 双主的两个坑
**坑一：自增 ID 冲突。**

```ini
# A
auto_increment_increment = 2
auto_increment_offset = 1    # A 产生 1,3,5,7...
# B
auto_increment_increment = 2
auto_increment_offset = 2    # B 产生 2,4,6,8...
```

**坑二：同一条记录在两边同时改，会冲突。** 后同步的一方会报错，或者覆盖。

双主只适合"一边写、另一边待命"（active-passive），不适合双写。
:::

## 14.6 复制的常见故障

### ① 1062 主键冲突

```text
Last_SQL_Error: Could not execute Write_rows event on table db.t;
Duplicate entry '100' for key 'PRIMARY'
```

原因：从库上已经有了这条记录。常见于：
- 有人在从库上手动写了数据
- 主从切换后，旧主库的数据被同步回来

**处理**：确认从库那条记录是否该存在。不该存在就删掉，然后 `START REPLICA`。

### ② 1032 找不到记录

```text
Last_SQL_Error: Could not execute Update_rows event on table db.t;
Can't find record in 't'
```

原因：`UPDATE` 的目标行在从库不存在。通常是主从数据已经不一致。

**处理**：用 `pt-table-sync` 修复，或者全量重建。

### ③ 1064 语法错误

通常是 STATEMENT 格式 + 版本差异导致的。改成 ROW 格式即可。

### ④ 从库延迟持续增长

见第 15 章。

## 14.7 复制状态的正确读法

```sql
SHOW REPLICA STATUS\G
```

关键字段：

```text
Replica_IO_Running: Yes          ← 必须是 Yes
Replica_SQL_Running: Yes         ← 必须是 Yes
Seconds_Behind_Source: 0
Last_IO_Error:                   ← 必须为空
Last_SQL_Error:                  ← 必须为空
Retrieved_Gtid_Set: 3E11FA47-...:1-1000
Executed_Gtid_Set:  3E11FA47-...:1-1000
Auto_Position: 1
```

::: warn 监控必须覆盖的四个点
1. `Replica_IO_Running` 和 `Replica_SQL_Running` 都是 Yes
2. `Seconds_Behind_Source` 不超过阈值（比如 10 秒）
3. `Last_IO_Error` 和 `Last_SQL_Error` 为空
4. GTID 差值不超过阈值

只监控 `Seconds_Behind_Source` 是不够的——它可能是 NULL（IO 线程断了），而 NULL 在很多监控系统里不触发告警。
:::

## 14.8 本章小结

- 复制靠三个线程：主库 dump、从库 IO、从库 SQL。
- 延迟有两个来源：网络传输（IO 线程）和重放（SQL 线程），看两个位点的差距判断。
- 并行复制三代：按库（5.6）→ 按组提交（5.7）→ 按行集合（8.0）。
- 半同步只保证"收到"，不保证"执行"，超时会降级为异步。
- 双主要配 `auto_increment_increment` 和 `offset`，且不能双写。
- 监控不能只看 `Seconds_Behind_Source`，要覆盖四个点。

::: do 动手试试
1. 查看从库状态，重点看 `Retrieved_Gtid_Set` 和 `Executed_Gtid_Set` 的差异。
2. 在主库执行一条大 `UPDATE`，观察从库的延迟变化和两个位点的差距。
3. 跑 `python lab5-repl/repl.py`，模拟单线程 vs 并行复制的延迟曲线。
:::
