# 第 13 章　binlog：三种格式与 GTID

binlog 是 MySQL 里唯一一个**跨引擎、跨版本、跨架构**的日志。主从复制靠它，时间点恢复靠它，CDC（变更数据捕获）也靠它。

这一章讲清三件事：三种格式的取舍、GTID 到底解决了什么、以及为什么 `binlog_row_image` 会影响磁盘。

## 13.1 三种格式

```sql
SHOW VARIABLES LIKE 'binlog_format';
```

| 格式 | 记录什么 | 体积 | 一致性 |
|---|---|---|---|
| `STATEMENT` | SQL 原文 | 最小 | 差 |
| `ROW` | 每行的前后值 | 最大 | 好 |
| `MIXED` | 自动切换 | 中等 | 较好 |

### STATEMENT：记录 SQL

```sql
UPDATE orders SET status = 2 WHERE id = 100;
```

binlog 里就是这一句。从库重放时执行同样的 SQL。

**问题**：不确定的函数会导致主从不一致。

```sql
-- 从库执行时 NOW() 可能不同
UPDATE orders SET updated_at = NOW() WHERE id = 100;

-- UUID() 每次不同
INSERT INTO t (id) VALUES (UUID());

-- LIMIT 不带 ORDER BY，结果顺序不确定
UPDATE orders SET status = 2 LIMIT 100;
```

### ROW：记录行变化

```text
### UPDATE `db`.`orders`
### WHERE
###   @1=100          ← 主键
###   @2=1            ← 旧值 status=1
### SET
###   @1=100
###   @2=2            ← 新值 status=2
```

从库不需要执行 SQL，直接改行。**天然一致**。

代价是体积：一条 `UPDATE 100万行` 的语句，ROW 格式会记录 100 万行的前后值，binlog 可能几百 MB。

### MIXED：自动选

默认用 STATEMENT，遇到不确定的函数自动切 ROW。

听起来很聪明，但实际上**判断规则不透明**，出问题时很难排查。所以生产环境基本不用。

::: tip 一句话记住
**生产环境用 ROW，没有例外。** STATEMENT 的不确定性在主从架构下是定时炸弹，MIXED 的"自动判断"让问题更难定位。
:::

## 13.2 ROW 格式的三个子参数

```ini
binlog_row_image = FULL     # 默认
```

| 值 | 记录内容 | 体积 |
|---|---|---|
| `FULL` | 所有列的前后值 | 100% |
| `MINIMAL` | 只记录被改的列 + 主键 | 10–30% |
| `NOBLOB` | 除了 BLOB/TEXT 的所有列 | 60–90% |

`MINIMAL` 看起来很吸引人——体积小很多。但有两个坑：

**坑一：无法用于恢复。** 如果只记录 `SET status=2`，没有其他列的旧值，你没法"反做"这个操作。

**坑二：某些场景会导致主从不一致。** 比如 `UPDATE ... WHERE a=1` 在从库上匹配到了不同的行（因为数据已经不一致了），`MINIMAL` 无法发现。

::: warn 我的建议
**保持 `FULL`**。磁盘便宜，一致性贵。

如果 binlog 太大，优先考虑：
1. 缩短 `binlog_expire_logs_seconds`（默认 30 天，可以改 7 天）
2. 大事务拆小（一次改 100 万行改成 100 次改 1 万行）
3. 用 `MINIMAL` 只针对特定表（8.0 不支持按表设置，只能全局）
:::

## 13.3 binlog 文件管理

```sql
SHOW BINARY LOGS;
```

```text
+------------------+-----------+-----------+
| Log_name         | File_size | Encrypted |
+------------------+-----------+-----------+
| mysql-bin.000120 | 1073741824| No        |
| mysql-bin.000121 | 1073741824| No        |
| mysql-bin.000122 |  524288000| No        |
+------------------+-----------+-----------+
```

控制参数：

```ini
max_binlog_size = 1G                        # 单文件上限（实际可能略超）
binlog_expire_logs_seconds = 2592000        # 30 天（8.0）
expire_logs_days = 30                       # 5.7 的写法，已废弃
```

**清理**：

```sql
-- 手动清理（删除指定文件之前的所有）
PURGE BINARY LOGS TO 'mysql-bin.000122';

-- 按时间清理
PURGE BINARY LOGS BEFORE '2026-11-01 00:00:00';
```

::: warn 清理前必须确认从库已经消费
如果从库还在读 `mysql-bin.000118`，你 `PURGE` 到 `000122`，从库就断了。

安全做法：
```sql
-- 看所有从库的位点
SHOW SLAVE STATUS\G   -- 或 SHOW REPLICA STATUS
-- 找 Master_Log_File 和 Read_Master_Log_Pos
```

最保守的做法：清理到"所有从库中最小的 `Master_Log_File`"之前。
:::

## 13.4 GTID：全局事务 ID

传统的复制靠"文件名 + 偏移量"定位：

```text
Master_Log_File: mysql-bin.000123
Read_Master_Log_Pos: 4567890
```

这套机制有三个问题：

**问题一：切换主库要重新计算位点。** 主库 A 挂了，切到 B，B 的 binlog 文件名和位点完全不同，所有从库都要 `CHANGE MASTER TO` 新位点。

**问题二：位点容易错。** 手动指定位点，少一个 0 就跳到别的事务去了。

**问题三：无法判断"哪些事务已经执行过"。** 从库只能靠位点，位点之前的都认为执行过——但如果中间跳过了一段，它不知道。

GTID（Global Transaction Identifier）解决这三个问题。

### GTID 的格式

```text
3E11FA47-71CA-11E1-9E33-C80AA9429562:1-5
```

- 前面是 `server_uuid`（每个实例唯一）
- 后面是事务序号

一个 GTID 集合可以表示"我执行过哪些事务"：

```text
3E11FA47-...:1-100,
7B2C4D11-...:1-50
```

### GTID 下怎么配置复制

```sql
CHANGE REPLICATION SOURCE TO
  SOURCE_HOST = '10.0.0.2',
  SOURCE_USER = 'repl',
  SOURCE_PASSWORD = 'xxx',
  SOURCE_AUTO_POSITION = 1;      -- 关键：自动定位
```

`SOURCE_AUTO_POSITION=1` 让从库自己算"我缺哪些事务"，然后向主库要。**不需要指定位点**。

主库挂了切到新主库，从库只要改 `SOURCE_HOST` 就行，位点自动算。

::: tip 一句话记住
GTID 把"复制到哪个位置"从**物理位点**变成了**逻辑事务集合**。这是主从切换能自动化的前提。
:::

## 13.5 GTID 的三个限制

GTID 不是银弹，有三个限制：

### ① 不支持 `CREATE TABLE ... SELECT`

因为它在 ROW 格式下会生成两个 GTID（一个建表，一个插数据），无法原子对应。

**解法**：拆成 `CREATE TABLE` + `INSERT ... SELECT`。

### ② 不支持事务内的临时表

```sql
BEGIN;
CREATE TEMPORARY TABLE tmp (...);   -- GTID 下报错
...
COMMIT;
```

**解法**：临时表操作放在事务外，或者用 `SET gtid_next` 特殊处理。

### ③ 一个事务只能有一个 GTID

如果用了 `XA` 或者某些特殊语法，可能产生多 GTID 的事务，导致复制异常。

## 13.6 GTID 的运维命令

```sql
-- 看已执行的 GTID 集合
SELECT @@gtid_executed;

-- 看从库的复制进度
SHOW REPLICA STATUS\G
-- Retrieved_Gtid_Set: 从主库拉到的
-- Executed_Gtid_Set: 已执行的
-- 两者之差就是延迟

-- 跳过某个事务（危险，仅在明确知道后果时用）
SET GTID_NEXT = '3E11FA47-...:101';
BEGIN; COMMIT;
SET GTID_NEXT = 'AUTOMATIC';
```

::: warn 跳过事务是最后手段
`SET GTID_NEXT` 跳过事务会让主从数据永久不一致。只在"这个事务是 DDL 且已经手动执行过"这种明确场景用。

跳过之后必须**记录在案**，并在下次全量重建时消除。
:::

## 13.7 binlog 与 CDC

很多团队用 binlog 做数据同步（同步到 ES、数仓、缓存）。

常用工具：

| 工具 | 特点 |
|---|---|
| Canal | 阿里开源，伪装成从库拉 binlog |
| Debezium | 支持多种数据库，Kafka 生态 |
| Maxwell | 轻量，输出 JSON |
| Flink CDC | 流处理集成 |

它们的共同原理：**伪装成一个从库，用 `COM_BINLOG_DUMP` 命令拉取 binlog**。

```text
应用 → MySQL 主库
         │
         ├── 从库 1（复制）
         ├── 从库 2（复制）
         └── Canal（伪装从库，解析 binlog → Kafka）
```

这意味着 **binlog 的保留时间决定了 CDC 的最大延迟容忍**。如果 CDC 挂了 3 天，而 binlog 只保留 1 天，就再也追不上了，只能全量重建。

::: note CDC 的一个隐患
Canal 伪装成从库，会占用一个复制连接。如果 `max_connections` 紧张，或者主库的 `max_binlog_dump_connections` 有限制，可能影响正常从库。

另外，CDC 拉 binlog 会增加主库的网络和 IO 压力。高写入的库要考虑用"从库的 binlog"（级联复制）。
:::

## 13.8 一个真实的 binlog 膨胀事故

**现象**：某天磁盘告警，`/var/lib/mysql` 使用率从 40% 涨到 95%，一天之内。

**排查**：

```sql
SHOW BINARY LOGS;
```

```text
+------------------+------------+
| Log_name         | File_size  |
+------------------+------------+
| mysql-bin.000201 | 1073741824 |
| mysql-bin.000202 | 1073741824 |
| ...              | ...        |
| mysql-bin.000245 | 1073741824 |
+------------------+------------+
```

45 个 1GB 的文件，一天产生。

**根因**：一个新上线的定时任务，每分钟执行：

```sql
UPDATE user_stats SET updated_at = NOW() WHERE 1=1;
```

这张表有 800 万行。ROW 格式下，每次更新记录 800 万行的前后值——但 `updated_at` 是唯一变化的列，所以每条记录是"主键 + 旧时间 + 新时间"，约 30 字节。

```text
800万 × 30字节 = 240MB / 次
× 1440 次/天 = 345GB / 天
```

**解决**：

1. 立刻 `PURGE` 掉旧 binlog（确认从库位点后）
2. 改 SQL：只更新真正需要的行
3. 加监控：binlog 增长速度告警

::: tip 一句话记住
**ROW 格式下，`UPDATE` 的 binlog 体积 = 影响行数 × 单行记录大小。** 一条"看起来只改一列"的语句，如果影响 800 万行，就是几百 MB。
:::

## 13.9 本章小结

- 三种格式：STATEMENT 不确定、ROW 一致但大、MIXED 不透明。生产用 ROW。
- `binlog_row_image=FULL` 是默认，`MINIMAL` 省空间但无法恢复。
- 清理 binlog 前必须确认所有从库已消费。
- GTID 把复制定位从物理位点变成逻辑事务集合，是自动切换的前提。
- GTID 不支持 `CREATE TABLE ... SELECT` 和事务内临时表。
- CDC 工具伪装成从库拉 binlog，保留时间决定最大延迟容忍。
- ROW 格式下 binlog 体积与影响行数成正比，大事务是磁盘杀手。

::: do 动手试试
1. 看 binlog 配置和文件列表：
```sql
SHOW VARIABLES LIKE 'binlog%';
SHOW BINARY LOGS;
```
2. 用 `mysqlbinlog` 对比 STATEMENT 和 ROW 格式下同一条 `UPDATE` 的记录差异。
3. 跑 `python lab6-slowlog/slowlog.py`，它会解析一份模拟的慢日志并做指纹聚合。
:::
