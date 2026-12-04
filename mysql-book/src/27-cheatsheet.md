# 第 27 章　速查表

## 27.1 关键参数

| 参数 | 建议值 | 作用 |
|---|---|---|
| `innodb_buffer_pool_size` | 内存 × 0.75 | 缓存数据页，最重要 |
| `innodb_buffer_pool_instances` | 每 1GB 一个，最多 8 | 减少锁竞争 |
| `innodb_flush_log_at_trx_commit` | 1（核心库） | 提交即持久 |
| `sync_binlog` | 1 | binlog 提交即落盘 |
| `innodb_flush_method` | O_DIRECT（SSD） | 绕过 OS page cache |
| `innodb_io_capacity` | 磁盘 IOPS（SSD 2000+） | 后台刷脏页速率 |
| `innodb_log_buffer_size` | 64M | redo 缓冲 |
| `binlog_format` | ROW | 主从一致 |
| `binlog_row_image` | FULL | 可恢复 |
| `binlog_expire_logs_seconds` | 604800（7 天） | binlog 保留 |
| `gtid_mode` | ON | 自动定位复制位点 |
| `max_connections` | 500–800 | 配合连接池 |
| `wait_timeout` | 600 | 空闲连接断开 |
| `replica_parallel_workers` | CPU 核数 | 并行重放 |
| `long_query_time` | 0.5 | 慢日志阈值 |
| `lock_wait_timeout` | 5（DDL 时） | 避免 MDL 雪崩 |

## 27.2 容量估算

```text
每页行数 = (16384 − 200) / 行大小
叶子页数 = 总行数 / (每页行数 × 填充率)
扇出     = 16384 / (主键长 + 6)
树高     = ceil(log_扇出(叶子页数)) + 1
表大小   ≈ 纯数据 / 填充率 + 二级索引 + 碎片   （经验：算出来 × 2）
```

| 主键类型 | 填充率 | 备注 |
|---|---|---|
| 自增 BIGINT | ~100% | 尾部追加 |
| 随机 BIGINT | ~69.7% | ln2 |
| 随机 UUID | ~70% | 键长还压低扇出 |

## 27.3 锁速查

| 条件（唯一索引） | 锁范围 |
|---|---|
| `= 存在值` | 记录锁 |
| `= 不存在值` | 间隙锁 |
| `>= v` | `(前一个, v]` 及其后所有 |
| `> v` | `(v, 下一个]` 及其后所有 |
| `<= v` | `v` 之前所有间隙 + 记录 `v` |
| `< v` | `v` 之前所有间隙 |
| `IN (a,b)` | 记录 a、b（无间隙） |
| 无索引 | 所有记录 + 所有间隙（≈ 锁表） |

| 锁类型 | `LOCK_MODE` |
|---|---|
| 记录锁 | `X` / `X,REC_NOT_GAP` |
| 间隙锁 | `X,GAP` |
| Next-Key | `X`（默认） |
| 插入意向 | `X,GAP,INSERT_INTENTION` |

## 27.4 隔离级别

| 级别 | 脏读 | 不可重复读 | 幻读 |
|---|---|---|---|
| RU | ✓ | ✓ | ✓ |
| RC | ✗ | ✓ | ✓ |
| RR（默认） | ✗ | ✗ | 快照读 ✗ / 当前读 ✓ |
| SERIAL | ✗ | ✗ | ✗ |

**RR vs RC 唯一差别**：Read View 建一次 vs 每次建。

## 27.5 排查命令

```sql
-- 当前连接与状态
SELECT command, COUNT(*), MAX(time) FROM information_schema.PROCESSLIST
GROUP BY command;

-- 长事务
SELECT trx_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs, trx_query
FROM information_schema.INNODB_TRX ORDER BY secs DESC LIMIT 10;

-- 锁与等待
SELECT * FROM performance_schema.data_locks;
SELECT * FROM performance_schema.data_lock_waits;

-- 死锁
SHOW ENGINE INNODB STATUS\G   -- 找 LATEST DETECTED DEADLOCK

-- 复制状态
SHOW REPLICA STATUS\G
-- 看 Replica_IO_Running / Replica_SQL_Running / Seconds_Behind_Source
--    Retrieved_Gtid_Set vs Executed_Gtid_Set

-- 慢查询 TOP
SELECT DIGEST_TEXT, COUNT_STAR, SUM_TIMER_WAIT/1e12 AS total_sec,
       SUM_ROWS_EXAMINED/SUM_ROWS_SENT AS ratio
FROM performance_schema.events_statements_summary_by_digest
ORDER BY SUM_TIMER_WAIT DESC LIMIT 20;

-- 无用/冗余索引
SELECT * FROM sys.schema_unused_indexes;
SELECT * FROM sys.schema_redundant_indexes;

-- 表大小
SELECT TABLE_NAME, TABLE_ROWS,
       ROUND(DATA_LENGTH/1024/1024,2) AS data_mb,
       ROUND(INDEX_LENGTH/1024/1024,2) AS index_mb
FROM information_schema.TABLES WHERE TABLE_SCHEMA='db'
ORDER BY DATA_LENGTH DESC LIMIT 10;
```

## 27.7 关键状态名

| 状态 | 含义 | 常见原因 |
|---|---|---|
| `Sending data` | 读数据 + 发给客户端 | 扫太多行、回表多、大字段 |
| `Sorting result` | 排序 | `Using filesort` |
| `Creating tmp table` | 建临时表 | `GROUP BY` / 子查询 |
| `Copying to tmp table` | 往临时表写 | 临时表太大，落盘 |
| `Waiting for table metadata lock` | 等 MDL | 有长事务或未提交事务 |
| `Locked` | 等行锁 | 有事务持有锁 |
| `update` | 正在更新 | 正常，看持续时长 |
| `statistics` | 收集统计信息 | 表多、连接多 |

## 27.8 诊断决策表

| 现象 | 最可能原因 | 第一个命令 |
|---|---|---|
| CPU 100%，QPS 不变 | 慢查询 / 全表扫 | `events_statements_summary_by_digest` |
| 连接数满 | 泄漏 / 慢查询堆积 | `PROCESSLIST GROUP BY command` |
| 全库卡死 | MDL 等待 | `metadata_locks` |
| 主从延迟 | 大事务 / 单线程 | `SHOW REPLICA STATUS` |
| 磁盘满 | binlog / undo / 临时表 | `du -sh /var/lib/mysql/*` |
| 死锁频繁 | 加锁顺序不一致 | `SHOW ENGINE INNODB STATUS` |
| 查询突然变慢 | 统计信息 / 隐式转换 | `EXPLAIN` |
| 切换后不恢复 | 连接池 / DNS | 应用日志 |
| 表文件不缩小 | DELETE 只打标记 | `OPTIMIZE TABLE` |

## 27.9 DDL 速查

| 操作 | 算法 | 锁 |
|---|---|---|
| 加列（末尾） | INSTANT | 无 |
| 加列（指定位置） | INSTANT（8.0.29+） | 无 |
| 删列 | INSTANT（8.0.29+）/ INPLACE | 短暂 |
| 加二级索引 | INPLACE | 无（切换时短暂） |
| 删索引 | INPLACE | 无 |
| 改列类型 INT→BIGINT | COPY | **全程** |
| 加主键 | COPY | **全程** |
| 改字符集 | COPY | **全程** |
| 加外键 | INPLACE（`foreign_key_checks=OFF`） | 短暂 |

**DDL 前三件事**：

```sql
SET SESSION lock_wait_timeout = 5;                    -- 1. 避免无限等
SELECT * FROM information_schema.INNODB_TRX
WHERE TIMESTAMPDIFF(SECOND, trx_started, NOW()) > 10;  -- 2. 查长事务
ALTER TABLE ... , ALGORITHM=INPLACE, LOCK=NONE;        -- 3. 明确指定，避免静默降级
```

## 27.10 备份速查

```bash
# 逻辑备份（小库）
mysqldump --single-transaction --master-data=2 --set-gtid-purged=ON \
  --routines --triggers --events --databases shop | gzip > shop.sql.gz

# 物理备份（大库）
xtrabackup --backup --target-dir=/backup/full
xtrabackup --prepare --target-dir=/backup/full
xtrabackup --copy-back --target-dir=/backup/full

# 时间点恢复
mysqlbinlog --start-position=4567890 --stop-position=1234567 \
  mysql-bin.000120 | mysql -h new_host
mysqlbinlog --start-position=1234890 mysql-bin.000121 | mysql -h new_host
```

**PITR 三步**：恢复全备 → 重放到误操作前 → 跳过误操作继续重放。

**永远用 `--start-position`，不要用 `--start-datetime`。**

## 27.11 复制速查

```sql
-- 主库
CREATE USER 'repl'@'%' IDENTIFIED BY 'xxx';
GRANT REPLICATION SLAVE ON *.* TO 'repl'@'%';

-- 从库
CHANGE REPLICATION SOURCE TO
  SOURCE_HOST='10.0.0.2', SOURCE_USER='repl', SOURCE_PASSWORD='xxx',
  SOURCE_AUTO_POSITION=1;
START REPLICA;

-- 监控四个点
-- 1. Replica_IO_Running = Yes
-- 2. Replica_SQL_Running = Yes
-- 3. Seconds_Behind_Source < 10
-- 4. Last_IO_Error / Last_SQL_Error 为空
```

| 错误码 | 含义 | 处理 |
|---|---|---|
| 1062 | 主键冲突 | 确认从库那条记录该不该存在 |
| 1032 | 找不到记录 | `pt-table-sync` 修复或重建 |
| 1064 | 语法错误 | 改 ROW 格式 |

## 27.12 分片速查

| 算法 | 扩容迁移 | 热点 | 逐键重算 |
|---|---|---|---|
| 取模 | 80% | 无 | 是 |
| 一致性哈希 | 1/N | 无 | 是 |
| 范围分片 | 1/(2N) | **有** | 否 |
| 预分片 | 1/N（整片） | 无 | 否 |

**分片键四要求**：高基数、均匀分布、高频查询条件、不可变。

**预分片原则**：一次定 32/64 片，扩容只搬片，不改算法。

## 27.13 实验速查

```bash
cd mysql-labs
python run_all.py               # 8 个实验，约 8 秒
python 00-setup/check-env.py    # 环境自检

python lab1-btree/btree.py      # 页分裂
python lab2-index/index_cost.py # 索引临界点
python lab3-mvcc/mvcc.py        # MVCC 可见性
python lab4-lock/lock.py        # 锁范围 + 死锁
python lab5-repl/repl.py        # 复制延迟
python lab6-slowlog/slowlog.py  # 慢日志分析
python lab7-backup/backup.py    # PITR
python lab8-shard/shard.py      # 分片扩容
```

## 27.14 十条最该记住的

1. **IO 单位是 16KB 页，不是行。**
2. **主键越短，扇出越大，树越矮。**
3. **回表是随机 IO，是二级索引的主要成本。**
4. **RR 和 RC 只差"Read View 建一次还是每次建"。**
5. **间隙锁之间互不冲突。**
6. **崩溃恢复看 redo 的 prepare 状态 + binlog 的 XID。**
7. **RPO 由备份频率、binlog 保留、发现延迟三者共同决定。**
8. **Buffer Pool 决定 90% 的性能。**
9. **优化优先级看总耗时，不看单次耗时。**
10. **DDL 前必须设 `lock_wait_timeout`，并清理长事务。**

::: tip 最后一句话
这十条里，有八条是"反直觉"的。数据库运维的难点从来不是记不住命令，而是**直觉是错的**。

遇到问题时，先问一句："我的直觉会不会错了？"——然后去看执行计划、锁视图、状态计数器。
:::
