# 第 24 章　故障案例集

这一章收录 12 个真实场景。每个都按"现象 → 排查 → 根因 → 修复 → 教训"的结构写。

案例都来自公开的故障复盘和常见问题，做了脱敏和简化，但机制是真实的。

## 案例 1：CPU 突然 100%，QPS 没变

**现象**：监控告警 CPU 95%，但 QPS 和平时一样。`SHOW PROCESSLIST` 里有大量 `Sending data`。

**排查**：

```sql
SELECT DIGEST_TEXT, COUNT_STAR, SUM_ROWS_EXAMINED/SUM_ROWS_SENT AS ratio
FROM performance_schema.events_statements_summary_by_digest
ORDER BY SUM_TIMER_WAIT DESC LIMIT 5;
```

发现一条 `SELECT * FROM orders WHERE status = ?`，`ratio` 是 80000。

**根因**：运营上线了一个"全部待处理订单"的导出功能，`status` 只有 6 个值，查"待处理"命中 40% 的行。优化器选了 `idx_status`，扫 400 万行。

**修复**：
1. 紧急：在代理层限流，把这个接口的 QPS 限制到 1
2. 短期：加 `(status, created_at)` 联合索引，并把导出改成分页
3. 长期：所有导出类接口走单独的只读从库

**教训**：**只读查询也能打挂主库。** 导出、报表、后台管理这些"低频"功能，往往是最危险的——因为它们不做性能评审。

## 案例 2：连接数打满，但 Threads_running 很低

**现象**：`Too many connections`，但 `Threads_running` 只有 5。

**排查**：

```sql
SELECT command, COUNT(*), MAX(time) FROM information_schema.PROCESSLIST GROUP BY command;
```

```text
Sleep: 480 个，最长 32000 秒
Query: 20 个
```

**根因**：应用的一个定时任务，每次执行创建连接但异常分支没关闭。跑了一周，泄漏了 480 个。

**修复**：
1. `wait_timeout` 从 8 小时改成 10 分钟
2. 修复应用的连接管理（try-with-resources）
3. 加监控：`Threads_connected` 日环比增长超过 20% 告警

**教训**：**连接泄漏不会立刻爆，会慢慢积累。** 必须监控趋势，不能只监控阈值。

## 案例 3：加索引导致全库卡死

**现象**：执行 `ALTER TABLE orders ADD INDEX ...` 后 30 秒，应用全部超时。

**排查**：

```sql
SELECT * FROM performance_schema.metadata_locks 
WHERE OBJECT_NAME = 'orders';
```

发现一个 `ALTER` 在等 MDL，后面排了 3000 个查询。

```sql
SELECT trx_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS secs
FROM information_schema.INNODB_TRX ORDER BY secs DESC LIMIT 1;
```

一个报表事务已经跑了 900 秒，持有 MDL 共享锁。

**根因**：MDL 是队列的。ALTER 在等长事务，所有新查询排在 ALTER 后面。

**修复**：
1. kill 长事务
2. 之后所有 DDL 都先 `SET SESSION lock_wait_timeout = 5`
3. DDL 前强制检查 `INNODB_TRX`

**教训**：**DDL 前必须检查长事务。** 这是第 21 章反复强调的，因为代价太大。

## 案例 4：主从延迟 300 秒，业务读到旧数据

**现象**：用户下单后刷新订单页，看不到订单。

**排查**：

```sql
SHOW REPLICA STATUS\G
-- Seconds_Behind_Source: 312
-- Read_Master_Log_Pos: 987654321
-- Exec_Master_Log_Pos: 123456789
```

`Read` 远大于 `Exec`，说明 binlog 收到了但重放慢。

```sql
SHOW PROCESSLIST;
-- SQL 线程卡在 "DELETE FROM cart WHERE updated_at < ..."
```

**根因**：清理购物车的定时任务，一次 `DELETE` 200 万行。这个事务在从库重放要 40 分钟，期间所有事务排队。

**修复**：
1. 拆小批量（5000 行一批 + sleep）
2. 这个任务改到从库执行（`SET sql_log_bin = 0`）
3. 写后读加"主库读窗口"（写后 1 秒内读主库）

**教训**：**大事务是延迟的头号原因。** 任何超过 1 万行的 `DELETE`/`UPDATE` 都要拆。

## 案例 5：磁盘突然满了

**现象**：`/var/lib/mysql` 使用率 100%，MySQL 只读。

**排查**：

```bash
du -sh /var/lib/mysql/*
```

```text
120G  #innodb_redo
80G   ibdata1
45G   mysql-bin.000*
30G   #innodb_temp
```

**根因**：两个问题叠加：
1. binlog 保留 30 天，一天产生 1.5GB（有大 `UPDATE`）
2. `ibdata1` 是历史遗留（5.6 之前所有表都在里面），从不收缩

**修复**：
1. `PURGE BINARY LOGS` 到从库位点之后
2. `binlog_expire_logs_seconds` 改成 7 天
3. 重建实例（把 `ibdata1` 里的表迁到独立表空间）

**教训**：**磁盘要监控增长率，不只是使用率。** 按当前增速，还有几天满——这才是有效告警。

## 案例 6：死锁风暴

**现象**：每秒几十次死锁，业务大量报错。

**排查**：

```sql
SHOW ENGINE INNODB STATUS\G
-- 找 LATEST DETECTED DEADLOCK
```

```text
*** (1) HOLDS: PRIMARY id=100
*** (1) WAITING: PRIMARY id=200
*** (2) HOLDS: PRIMARY id=200
*** (2) WAITING: PRIMARY id=100
```

**根因**：20 个线程并发 `INSERT ... ON DUPLICATE KEY UPDATE`，加锁顺序不确定。

**修复**：
1. 按主键排序后再插入
2. 并发从 20 降到 4
3. 应用层加重试（指数退避）

**教训**：**死锁的根因永远是加锁顺序不一致。** 找到那个不一致，就能根治。

## 案例 7：`SELECT COUNT(*)` 把库拖垮

**现象**：一个后台页面加载 30 秒，期间数据库 CPU 涨到 80%。

**排查**：页面调用了 `SELECT COUNT(*) FROM orders WHERE status = 2`，命中 300 万行。

**根因**：InnoDB 没有行数缓存，`COUNT(*)` 要扫索引。300 万行即使走覆盖索引也要几百毫秒，高并发下累积成大问题。

**修复**：
1. 用 `SHOW TABLE STATUS` 的近似值（误差可接受）
2. 维护计数表（写时更新）
3. 前端改成"约 X 条"

**教训**：**精确计数是昂贵的。** 大部分业务场景不需要精确值。

## 案例 8：隐式类型转换导致索引失效

**现象**：一条查询平时 10ms，某天变成 3 秒。

**排查**：

```sql
EXPLAIN SELECT * FROM users WHERE phone = 13800138000;
-- type: ALL, key: NULL
```

**根因**：代码重构时，`phone` 参数从 `String` 改成了 `Long`。MySQL 把 `VARCHAR` 转成数字比较，索引失效。

**修复**：参数改回字符串。

**教训**：**索引失效不报错，只变慢。** 上线前要用 `EXPLAIN` 检查关键查询。

## 案例 9：`ORDER BY RAND()` 打挂数据库

**现象**：推荐位接口 P99 从 50ms 涨到 5 秒。

**排查**：

```sql
SELECT * FROM products ORDER BY RAND() LIMIT 10;
```

**根因**：`ORDER BY RAND()` 会给每一行生成随机数然后排序——全表扫 + 全表排序。100 万行就是 100 万次随机数 + 排序。

**修复**：

```sql
-- 方案：先随机取 id，再查详情
SELECT * FROM products 
WHERE id >= (SELECT FLOOR(RAND() * (SELECT MAX(id) FROM products)))
ORDER BY id LIMIT 10;
```

**教训**：**`ORDER BY RAND()` 是性能杀手**，任何规模的表都不该用。

## 案例 10：主库切换后应用不恢复

**现象**：主库挂了，MHA 30 秒完成切换，但应用 5 分钟才恢复。

**排查**：应用日志显示大量 `Communications link failure`，每次等 30 秒超时。

**根因**：连接池 `maxLifetime=30min`，旧连接指向已挂的主库，不会主动断开。每次借用都超时 30 秒才重连。

**修复**：
1. `maxLifetime` 改成 5 分钟
2. 配置 `validationQuery` + `testWhileIdle`
3. 引入 ProxySQL 做透明切换

**教训**：**切换时间 ≠ 恢复时间。** 高可用必须包含"应用怎么感知"。

## 案例 11：`utf8` 不是 UTF-8

**现象**：用户昵称里的 emoji 存进去变成 `???`。

**排查**：

```sql
SHOW VARIABLES LIKE 'character_set%';
-- character_set_server: utf8
```

**根因**：MySQL 的 `utf8` 是 `utf8mb3`，最多 3 字节，存不下 4 字节的 emoji。

**修复**：

```sql
ALTER TABLE users CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

同时改连接串：`characterEncoding=utf8mb4`。

**教训**：**MySQL 的 `utf8` 是个历史遗留的坑**，永远用 `utf8mb4`。

## 案例 12：备份恢复了，但数据是空的

**现象**：误删数据，从备份恢复，发现备份文件只有 2KB。

**排查**：

```bash
ls -lh /backup/*.sql.gz
# -rw-r--r-- 1 root root 2.0K Dec 01 02:00 shop_2026-12-01.sql.gz
```

**根因**：备份脚本：

```bash
mysqldump ... | gzip > /backup/shop_$(date +%F).sql.gz
```

`mysqldump` 因为密码错误失败了，但 `gzip` 正常退出，整个管道的退出码是 `gzip` 的 0。

**修复**：

```bash
set -o pipefail
mysqldump ... | gzip > /backup/shop_$(date +%F).sql.gz
# 现在管道任一环节失败都会返回非 0
```

并加验证：备份文件大小 < 1MB 就告警。

**教训**：**备份脚本必须检查退出码，且必须验证文件大小和可恢复性。**

## 24.13 一张故障速查表

| 现象 | 最可能的原因 | 第一个命令 |
|---|---|---|
| CPU 100%，QPS 不变 | 慢查询、全表扫 | `events_statements_summary_by_digest` |
| 连接数满 | 泄漏、慢查询堆积 | `PROCESSLIST GROUP BY command` |
| 全库卡死 | MDL 等待 | `metadata_locks` |
| 主从延迟 | 大事务、单线程 | `SHOW REPLICA STATUS` |
| 磁盘满 | binlog、undo、临时表 | `du -sh /var/lib/mysql/*` |
| 死锁频繁 | 加锁顺序不一致 | `SHOW ENGINE INNODB STATUS` |
| 查询突然变慢 | 统计信息、隐式转换 | `EXPLAIN` |
| 切换后不恢复 | 连接池、DNS | 应用日志 |

::: tip 一句话记住
**排查的顺序永远是：现象 → 定位到层（连接/优化器/引擎/复制/存储）→ 找到具体对象（SQL/表/事务）→ 验证假设。** 不要跳过任何一步。
:::
