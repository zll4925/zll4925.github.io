# 第 15 章　复制延迟：从秒级到小时级

复制延迟是 MySQL 运维里最常见、也最容易被误判的问题。

"延迟 30 秒"这个数字背后可能是完全不同的原因：网络带宽打满、单线程重放跟不上、一个大事务卡住、或者从库磁盘 IO 饱和。**不定位到具体原因就调参，等于瞎猜。**

这一章把延迟的六种原因、对应的诊断方法、以及每种的实际解法讲清。

## 15.1 延迟的度量

先明确一件事：`Seconds_Behind_Master`（8.0.26+ 叫 `Seconds_Behind_Source`）**不是真正的延迟**。

它的算法：

```text
延迟 = 从库当前时间 - 正在执行的事务的 binlog 时间戳
```

三个失效场景：

| 场景 | 表现 | 实际 |
|---|---|---|
| 主库 5 分钟没写入 | 显示 0 | 无延迟（正确） |
| 大事务执行中 | 显示 300（事务开始时间） | 可能正在推进 |
| IO 线程断了 | 显示 NULL | 无限延迟 |

**真正可靠的度量**：心跳表。

```sql
-- 主库每秒更新
CREATE TABLE heartbeat (
  id INT PRIMARY KEY,
  ts TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)
);
REPLACE INTO heartbeat (id) VALUES (1);

-- 从库查
SELECT TIMESTAMPDIFF(MICROSECOND, ts, NOW(6))/1000000 AS lag_seconds 
FROM heartbeat;
```

或者用 `pt-heartbeat`：

```bash
pt-heartbeat --daemonize --update --host=master --database=test
pt-heartbeat --monitor --host=slave --database=test
```

## 15.2 六种原因

### ① 大事务

**特征**：延迟突然从 0 跳到几百秒，然后缓慢下降。

**诊断**：

```sql
-- 从库上看正在执行什么
SHOW PROCESSLIST;
-- 找 State = "executing" 或 "update" 的

-- 看 relay log 里的事务大小
SHOW REPLICA STATUS\G
-- Relay_Log_Space 突然增大
```

**根因**：一个事务在主库执行了 10 分钟，从库也要执行 10 分钟。这 10 分钟里，后面的事务全部排队。

**解法**：拆小事务。

```sql
-- 坏
DELETE FROM logs WHERE created_at < '2025-01-01';   -- 100 万行

-- 好
-- 循环执行，每批 5000 行，批间 sleep 0.1s
DELETE FROM logs WHERE created_at < '2025-01-01' LIMIT 5000;
```

### ② 单线程重放跟不上

**特征**：延迟缓慢增长，不回落。`Read_Master_Log_Pos` 远大于 `Exec_Master_Log_Pos`。

**诊断**：

```sql
SHOW VARIABLES LIKE 'replica_parallel_workers';   -- 如果是 0 或 1，就是单线程
SHOW VARIABLES LIKE 'replica_parallel_type';
```

**解法**：开并行复制。

```ini
replica_parallel_workers = 8
replica_parallel_type = LOGICAL_CLOCK
binlog_transaction_dependency_tracking = WRITESET   # 8.0
```

::: note 并行度设多少
经验值：**等于从库 CPU 核数**，最多 16。

设太大反而有害：线程切换开销、锁竞争、以及"协调线程"成为瓶颈。

另外，如果主库是低并发写入（比如单线程压测），并行复制无法生效——因为没有可并行的事务。
:::

### ③ 从库硬件不足

**特征**：延迟稳定在一个值，`iostat` 显示磁盘 util 100%。

**诊断**：

```bash
iostat -x 1
# 看 %util 和 await
```

**根因**：从库的磁盘比主库慢，或者 Buffer Pool 太小导致频繁读盘。

**解法**：
- 从库的 `innodb_buffer_pool_size` 至少和主库一样大（从库也要读数据页来改）
- 用 SSD
- 从库不要跑其他服务

### ④ 主库 binlog 太大 / 网络带宽不足

**特征**：`Read_Master_Log_Pos` 增长很慢，`Seconds_Behind` 增长但 `Exec_Master_Log_Pos` 紧跟 `Read_Master_Log_Pos`。

**诊断**：

```bash
# 看网络流量
sar -n DEV 1
# 或
iftop -i eth0
```

**解法**：
- 提高网络带宽（同机房、万兆网）
- 减少 binlog 体积（`binlog_row_image=MINIMAL`，但有风险）
- 用压缩协议：`SOURCE_COMPRESSION_ALGORITHMS = zstd`（8.0.18+）

### ⑤ 从库上有长查询

**特征**：延迟波动，`SHOW PROCESSLIST` 里有长时间运行的 `SELECT`。

**根因**：从库既要重放，又要服务读请求。长查询占用 CPU 和 IO，重放被拖慢。

**解法**：
- 把大查询路由到专门的从库
- 限制从库的查询时间（`max_execution_time`）
- 增加从库数量，分离"重放"和"服务读"

### ⑥ DDL 阻塞

**特征**：延迟突然卡住，`SHOW PROCESSLIST` 显示 `Waiting for table metadata lock`。

**根因**：从库重放 `ALTER TABLE` 时，如果有查询正在访问这张表，DDL 要等 MDL 锁。

**解法**：用 `gh-ost` 或 `pt-online-schema-change`（第 21 章详述）。

## 15.3 一张诊断决策表

| 现象 | 最可能的原因 | 第一步查什么 |
|---|---|---|
| 延迟突增后缓慢下降 | 大事务 | `SHOW PROCESSLIST` 看 `executing` |
| 延迟持续增长不回落 | 单线程重放 | `replica_parallel_workers` |
| 延迟稳定 + 磁盘 util 100% | 硬件不足 | `iostat -x` |
| IO 位点增长慢 | 网络/主库 | `sar -n DEV` |
| 延迟波动 + 有长查询 | 从库读压力 | `SHOW PROCESSLIST` |
| 延迟卡死 + MDL 等待 | DDL 阻塞 | `performance_schema.metadata_locks` |

## 15.4 秒杀场景的延迟

这是最典型的场景：主库 QPS 从 1000 涨到 20000，从库延迟从 0 涨到 300 秒。

**为什么？**

```text
主库：16 核，并行处理 20000 QPS
从库：并行复制 8 线程
```

如果主库的写入是"高并发小事务"，并行复制能跟上。但秒杀场景往往是：

1. **热点行更新**：所有请求抢同一行库存。主库靠行锁串行化，从库也必须串行。
2. **大事务**：下单时插入订单 + 扣库存 + 写日志，一个事务改多张表。

第 1 种情况，并行复制**无能为力**——因为改的是同一行，必须串行。

::: warn 秒杀的延迟无法靠调参解决
如果业务是"抢同一行"，从库必须串行重放，延迟必然增长。

真正的解法在业务层：
1. **库存分桶**：把 1 个库存行拆成 10 个，分散竞争
2. **异步扣减**：先写队列，后台批量扣
3. **从库不参与秒杀读**：秒杀期间读请求走缓存
:::

## 15.5 延迟的业务影响

延迟本身不是问题，**"读到旧数据"才是问题**。

三种典型场景：

### 场景一：写后读不一致

```text
用户下单 → 写主库 → 立即跳转订单页 → 读从库（还没同步）→ 看不到订单
```

**解法**：
1. 写后的一段时间内强制读主库（"主库读窗口"，比如 1 秒）
2. 用 session 粘性：同一用户的请求都路由到主库
3. 用 GTID 判断：从库的 `Executed_Gtid_Set` 包含刚写的事务才读

```sql
-- 方案 3 的实现
SELECT WAIT_FOR_EXECUTED_GTID_SET('3E11FA47-...:1001', 1);
-- 最多等 1 秒，等到就返回 0，超时返回 1
```

### 场景二：跨库 JOIN 拿到不一致数据

分库分表后，跨库查询要在应用层拼装。如果两个库的从库延迟不同，拼出来的数据是"不同时刻"的。

**解法**：跨库查询走主库，或者用冗余字段避免 JOIN。

### 场景三：报表数据缺失

报表读从库，延迟导致"刚才的交易没统计进去"。

**解法**：报表用专门的从库（延迟容忍度高），或者用离线数仓。

## 15.6 一个真实的延迟排查

**现象**：某电商从库延迟从 0 涨到 800 秒，持续 2 小时，然后自己恢复了。

**排查过程**：

**第 1 步：看延迟曲线**

延迟是"阶梯式"上升的，每 10 分钟涨 100 秒左右，不是平滑增长。

**第 2 步：看主库在做什么**

```sql
SELECT * FROM performance_schema.events_statements_summary_by_digest
ORDER BY SUM_TIMER_WAIT DESC LIMIT 5;
```

发现一个 `DELETE FROM cart WHERE updated_at < ?`，执行了 40 分钟。

**第 3 步：确认是从库重放慢**

```sql
SHOW REPLICA STATUS\G
-- Read_Master_Log_Pos: 987654321
-- Exec_Master_Log_Pos: 123456789
```

差 800MB，确认是重放跟不上。

**第 4 步：看从库在干什么**

```sql
SHOW PROCESSLIST;
-- 一个 SQL 线程卡在 "delete from cart where ..."
```

**根因**：一个清理购物车的定时任务，`DELETE` 了 200 万行。这个事务在主库执行了 40 分钟（分批了，但每批还是很大），从库重放也要 40 分钟。期间所有后续事务排队。

**为什么延迟是阶梯式？** 因为主库每 10 分钟提交一批（每批 50 万行），从库每重放一批就落后更多。

**解决**：
1. 把批量从 50 万降到 5000
2. 加 `sleep`，让从库有时间追
3. 这个任务改到从库执行（`sql_log_bin=0`）

::: tip 一句话记住
延迟排查的顺序：**先确认是真延迟（用心跳表），再看是传输慢还是重放慢（比两个位点），最后定位具体事务（PROCESSLIST + 慢日志）**。
:::

## 15.7 本章小结

- `Seconds_Behind_Master` 会骗人，用 `pt-heartbeat` 或心跳表。
- 六种原因：大事务、单线程重放、硬件不足、网络、从库长查询、DDL 阻塞。
- 诊断顺序：真延迟 → 传输 vs 重放 → 具体事务。
- 秒杀场景的延迟如果源于"抢同一行"，并行复制无效，要在业务层解决。
- 延迟的业务影响是"读到旧数据"，解法是主库读窗口或 GTID 等待。
- 大事务是延迟的头号原因，拆小是唯一解法。

::: do 动手试试
1. 部署 `pt-heartbeat`，对比它和 `Seconds_Behind_Master` 的差异。
2. 在主库执行一个大 `UPDATE`（10 万行），观察从库延迟曲线。
3. 跑 `python lab5-repl/repl.py`，它会对比单线程、按库并行、按行并行三种模式在"热点行"和"分散行"两种负载下的延迟。
:::
