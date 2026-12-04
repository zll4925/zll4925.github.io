# 第 28 章　数据库运维:最不敢碰,也最不能不管

在所有组件里,数据库有个特殊地位:**应用挂了可以重启,数据库挂了可能公司就没了。**

所以运维对数据库的态度应该是:**平时极其保守,出事极其果断。** 保守体现在"变更必须演练",果断体现在"该切主就切主,别犹豫"。

这一章以 MySQL 为主(国内存量最大),思路对 PostgreSQL 同样适用。

## 第一件事:备份能不能恢复

数据库运维的第一原则不是"性能",是**"我能不能在任何时间点把数据救回来"**。

两套工具,用途不同:

| 工具 | 特点 | 适合 |
|---|---|---|
| `mysqldump` | 逻辑备份,导出 SQL;慢,锁表风险 | 小库(<50G)、单表恢复 |
| `xtrabackup` | 物理备份,热备不锁表,快 | 生产库的标准选择 |

生产的标准组合是:**每周一次全量 + 每天增量 + binlog 持续归档**。这样才能做到 **PITR(按时间点恢复)**——比如"恢复到今天 10:03:22,也就是那条误删语句执行前一秒"。

```bash
# 全量物理备份
xtrabackup --backup --target-dir=/backup/full/$(date +%F) --user=backup --password=xxx

# 准备(apply log),否则恢复出来是不一致的
xtrabackup --prepare --target-dir=/backup/full/2026-12-02

# 恢复:先停库,清空 datadir,再 copy-back
systemctl stop mysqld
xtrabackup --copy-back --target-dir=/backup/full/2026-12-02
chown -R mysql:mysql /var/lib/mysql
systemctl start mysqld
```

::: warn 备份的三条铁律
1. **备份文件不能和数据库在同一块盘**——盘坏了两个一起没。
2. **必须定期做恢复演练**——没恢复过的备份不算备份。
3. **备份任务必须有成功/失败告警**——静默失败的备份是最贵的失败(第 4、23 章都栽在这上面)。
:::

## 第二件事:主从与延迟

几乎所有生产库都是"一主多从":写主库,读从库。

```
应用写 → 主库 → binlog → 从库 relay log → 从库重放 → 可读
```

关键在于**复制是异步的**,所以从库永远"慢一点"。运维必须盯的指标:

```sql
SHOW SLAVE STATUS\G
--  Seconds_Behind_Master: 0 表示跟上了,几百表示落后几秒
--  Slave_IO_Running / Slave_SQL_Running: 必须都是 Yes
--  Last_Error: 一旦非空,复制就断了
```

**经典故障**:"我刚下的单,刷新就查不到了。" 原因是写主读从,主从延迟 2 秒。

解法有三层:关键读走主库、延迟超过阈值时自动降级到主库、业务上做"写后延迟读"。

::: note 复制断了怎么办
先看 `Last_Error`。最常见的是"从库执行某条语句报错"(比如主库有而从库没有的表)。

处理原则:**不要盲目 `SET GLOBAL SQL_SLAVE_SKIP_COUNTER=1` 跳过错**,那会让主从数据永久不一致。正确做法是找出差异、修数据、再重启复制。**跳过错误的次数,应该被记录并复盘。**
:::

## 第三件事:慢查询

数据库 80% 的性能问题,来自几条写得烂的 SQL。

```ini
# my.cnf
slow_query_log = 1
long_query_time = 1          # 超过 1 秒记录
log_queries_not_using_indexes = 1
```

```sql
-- 看哪条 SQL 最耗时(需要 performance_schema)
SELECT digest_text, count_star, avg_timer_wait/1e12 avg_s
FROM performance_schema.events_statements_summary_by_digest
ORDER BY sum_timer_wait DESC LIMIT 10;

EXPLAIN SELECT * FROM orders WHERE user_id = 10293;
-- 重点看:type(ALL 全表扫描最差)、key(用了哪个索引)、rows(扫描行数)
```

**运维不需要会写复杂 SQL,但必须能看懂 `EXPLAIN` 的三列**:有没有走索引、扫了多少行、有没有临时表和排序。

## 第四件事:连接与锁

**连接池耗尽**是仅次于慢查询的第二大故障,而且征兆很典型:

```
CPU 不高 + 连接数打满 + 大量 Sleep 连接 + 应用报"获取连接超时"
```

```sql
SHOW VARIABLES LIKE 'max_connections';     -- 上限
SHOW STATUS LIKE 'Threads_connected';      -- 当前
SHOW PROCESSLIST;                           -- 谁在占着
-- 找长事务
SELECT trx_id, trx_started, trx_mysql_thread_id, trx_query
FROM information_schema.innodb_trx
ORDER BY trx_started LIMIT 5;
```

一个漏了 `commit` 的事务会锁住行,后续请求全排队,连接池被占满,最后全站超时。**这类故障的根因永远在代码里,但止损动作在运维手上**(杀掉长事务、临时扩连接池、限流)。

## 第五件事:变更(最容易出事)

**大表加索引、加字段,是线上事故的高发区。** 因为 MySQL 5.6 之前 `ALTER TABLE` 会锁表,几千万行的表能锁几十分钟。

现代做法:

```bash
# gh-ost:在线改表,不锁主库,可暂停可回滚
gh-ost --host=主库 --database=shop --table=orders \
  --alter="ADD INDEX idx_user_created (user_id, created_at)" \
  --allow-on-master --execute
```

三条铁律:

1. **DDL 必须走工单 + 评审**,不许在客户端手敲。
2. **变更前先看表大小**(`SELECT table_rows FROM information_schema.tables`),大表用在线工具。
3. **变更要能回滚**——加字段可以删,但删字段就是单向门,先"改名为废弃"观察一周再说。

## 运维要盯的八个指标

| 指标 | 告警阈值参考 | 说明 |
|---|---|---|
| 连接数使用率 | > 80% | 打满就是全站超时 |
| 慢查询数/分钟 | 突增 3 倍 | 通常是新发布引入的 |
| 主从延迟 | > 10s | 影响读一致性 |
| QPS / TPS | 对比基线 | 突降比突增更危险 |
| InnoDB 缓冲池命中率 | < 99% | 低了说明内存不够 |
| 磁盘剩余 | < 20% | 数据库写满会直接崩 |
| 锁等待时长 | > 5s | 长事务/死锁的前兆 |
| 备份成功标记 | 每天检查 | 最容易被忽略 |

::: tip 一句话记住
数据库运维的全部功夫,可以压缩成两句话:**平时保证"能恢复",高峰保证"能扛住"。** 其他都是细节。
:::

::: do 动手试试
在测试库上做一遍完整流程:
1. 用 `mysqldump` 备份一个库;
2. 故意 `DELETE` 掉一张表的一半数据;
3. 从备份恢复,再用 binlog 做一次"恢复到误删前一秒";
4. 记录整个恢复耗时——**这个数字就是你的 RTO**。
:::
