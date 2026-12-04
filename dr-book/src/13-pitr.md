# 第 13 章　PITR：误删之后到底能恢复到哪一秒

这是整本书最实用的一章。因为**在真实世界里，"数据被误删/误改"的发生频率，比"机房着火"高上千倍**。

而这一类事故的恢复能力，完全取决于一件事：**你有没有连续归档的日志，以及你知不知道恢复的目标时间点。**

## 13.1 一个完整的误删案例

**14:23:07** 运营在后台执行"批量关闭过期活动"，SQL 漏了 `WHERE app_id = 12`，实际更新了全表 18 万行。

**14:31** 客服开始收到投诉：所有活动都关了。

**14:35** 定位到问题，但此时已经过去了 8 分钟——这 8 分钟里，业务还在继续写这个表。

**问题来了：**

1. 恢复到 14:23:07 之前？——会丢掉 14:23 到现在的 8 分钟正常业务数据。
2. 直接找备份？——最近的备份是凌晨 2 点，会丢 12 小时。
3. 用 binlog 反向补偿？——可以，但要写 18 万行的反向 SQL，风险更高。

**正确答案是第三种变体：用 PITR 恢复到一个临时实例，再从临时实例里把这 18 万行的原值导回来。**

## 13.2 PITR 的原理：三样东西缺一不可

```text
基础备份（全量/物理）  +  连续日志（binlog/WAL）  +  精确的时间点/位点
        ↓                        ↓                          ↓
    恢复到备份时刻            重放中间所有变更            停在你指定的位置
```

| 要素 | 没有会怎样 |
|---|---|
| 基础备份 | 无法确定起点，只能全量重放（可能没有全部历史日志） |
| 连续日志 | 只能恢复到备份时刻，中间的变更全丢 |
| 精确位点 | 恢复到"大概 14:23"，可能恢复多或少 |

## 13.3 MySQL 的 PITR 完整操作

### 前提检查

```sql
-- 1. 必须开 binlog
SHOW VARIABLES LIKE 'log_bin';            -- 要 ON
SHOW VARIABLES LIKE 'binlog_format';      -- 要 ROW
SHOW VARIABLES LIKE 'binlog_row_image';   -- 要 FULL
SHOW VARIABLES LIKE 'sync_binlog';        -- 建议 1

-- 2. GTID 建议开启（定位更简单）
SHOW VARIABLES LIKE 'gtid_mode';          -- 要 ON
```

### 第一步：找到误操作的精确位点

```bash
# 用 binlog 解析工具，找到那条 UPDATE 的位置
mysqlbinlog --base64-output=DECODE-ROWS -v \
  --start-datetime="2026-12-03 14:20:00" \
  --stop-datetime="2026-12-03 14:25:00" \
  /backup/binlog/mysql-bin.000042 | grep -B5 -A20 "UPDATE"

# 输出里会看到：
#   # at 1234567
#   ### UPDATE `shop`.`activity`
#   ### WHERE
#   ###   @1=1234
#   ###   @5=1          ← 原本是 1（开启）
#   ### SET
#   ###   @5=0          ← 被改成 0（关闭）
#   # at 1234890        ← 这个位点是误操作之后的位置
```

**关键：恢复的停止位点应该是 `# at 1234567`（误操作之前），而不是 `1234890`。**

### 第二步：恢复到临时实例

```bash
# 1. 用最近的全量备份恢复一个临时实例（不要动生产！）
xtrabackup --prepare --target-dir=/backup/full-20261203
xtrabackup --copy-back --target-dir=/backup/full-20261203
# 此时数据 = 12月3日02:00 的状态

# 2. 记录全量备份时的位点（备份时 xtrabackup 会写 xtrabackup_binlog_info）
cat /backup/full-20261203/xtrabackup_binlog_info
# mysql-bin.000041    987654321    （GTID 也会在这里）

# 3. 重放 binlog 到误操作之前
mysqlbinlog --start-position=987654321 \
            --stop-position=1234567 \
            /backup/binlog/mysql-bin.000041 /backup/binlog/mysql-bin.000042 \
  | mysql -h 127.0.0.1 -P 3307 -u root -p

# GTID 方式（更简单，不怕位点算错）
mysqlbinlog --skip-gtids \
  --include-gtids='uuid:1-1000' \
  /backup/binlog/mysql-bin.00004* | mysql -h 127.0.0.1 -P 3307 -u root -p
```

### 第三步：从临时实例取回数据

```bash
# 只导回受影响的那张表
mysqldump -h 127.0.0.1 -P 3307 -u root -p \
  --single-transaction --set-gtid-purged=OFF \
  shop activity > /tmp/activity_fixed.sql

# 在生产上：先把这个表改名备份，再导入
mysql -e "RENAME TABLE activity TO activity_broken_20261203;"
mysql < /tmp/activity_fixed.sql
```

**用时要算清楚**：全量恢复 40 分钟 + 重放 binlog 20 分钟 + 取数 2 分钟 ≈ 1 小时。**这就是"PITR 需要多长时间"的真实答案。**

## 13.4 精度问题：你能恢复到"哪一秒"

| 手段 | 精度 | 说明 |
|---|---|---|
| 每日全量 | 1 天 | 只有日粒度 |
| 每小时快照 | 1 小时 | 快照粒度 |
| binlog 重放到分钟 | 1 分钟 | 需人工定位 |
| binlog 重放到事务 | 单事务 | 精确到"某条 SQL 前" |
| 逻辑复制 + 事务标记 | 单事务 | 最精确 |

**注意一个反直觉的点：PITR 并不能"回到误删之前的那一秒"，因为那一秒可能包含一批正常业务。** 你只能选择"停在某个事务之前"，然后手工补回之后的正常业务。

所以生产上更好的做法是：**恢复到一个临时实例，从它里面把被影响的数据导回生产**，而不是整体回滚生产。这样既不丢正常业务，也能修好错误数据。

::: warn 一个致命的细节
`mysqlbinlog` 重放时**默认会重复执行所有事务**，包括那条误删。所以 `--stop-position` 必须精确。位点差一个字节，就可能把误删也重放进去。

保险做法：**永远先恢复到临时实例验证，验证通过再考虑操作生产。**
:::

## 13.5 PostgreSQL 的 PITR

PG 的机制更清晰：基础备份 + WAL 归档 + 恢复目标。

```bash
# 1. 基础备份
pg_basebackup -D /backup/base-20261203 -Ft -z -P

# 2. 归档 WAL（postgresql.conf）
archive_mode = on
archive_command = 'test ! -f /backup/wal/%f && cp %p /backup/wal/%f'

# 3. 恢复：在 recovery.conf（12+ 为 postgresql.conf 参数）
restore_command = 'cp /backup/wal/%f %p'
recovery_target_time = '2026-12-03 14:23:07'
recovery_target_action = 'pause'      -- 暂停，便于检查
```

PG 的一个优势：**`recovery_target_action = 'pause'` 可以让实例停在目标点暂停，人工确认后再继续**，这比 MySQL 的"一次性重放"更安全。

## 13.6 用 PITR 做"时间机器"排查问题

PITR 不只能救火，还能定位问题：

| 用法 | 做法 |
|---|---|
| 对比数据变化 | 恢复到两个时间点，`diff` 两张表 |
| 找出谁改的 | binlog 里有连接的用户和 IP |
| 验证数据修复脚本 | 在恢复的实例上先跑一遍 |
| 事故复盘 | 精确还原事故前后的数据状态 |

从 binlog 里找"谁干的"：

```bash
mysqlbinlog -v --base64-output=DECODE-ROWS /backup/binlog/mysql-bin.000042 \
  | grep -A3 "UPDATE \`shop\`.\`activity\`" | head -20
# 同时查看该事务对应的：
#   # Thread_id=12345
#   # user@host: ops[ops] @ 10.2.3.4 [10.2.3.4]
```

## 13.7 实现 PITR 的最小配置清单

| 要求 | 检查命令 | 期望 |
|---|---|---|
| binlog 开启且为 ROW | `SHOW VARIABLES LIKE 'binlog_format'` | ROW |
| binlog_row_image = FULL | 同上 | FULL |
| binlog 连续归档 | 检查归档目录 | 无断档 |
| 归档校验 | 每日 `mysqlbinlog` 试解析 | 无错误 |
| 保留期覆盖 RTO 需求 | `SHOW BINARY LOGS` | 至少 7 天 |
| 半同步或 GTID | — | 减少位点错乱 |
| 恢复脚本定期演练 | 演练记录 | 每月至少一次 |

::: do 今天就能做的一件事
打开你的 MySQL，执行 `SHOW BINARY LOGS;`，看看最老的 binlog 是哪一天的。**这个日期就是你能做到的"最远回滚点"。** 如果它只有 2 天，那么"一个月前的一次数据错误"你根本回不去。
:::

## 13.8 这一章要记住的四件事

1. PITR = 基础备份 + 连续 binlog/WAL + 精确位点，缺一不可。
2. 位点必须精确到"误操作事务之前"，差一个字节就白做。
3. **永远先恢复到临时实例验证，再操作生产**。
4. binlog 保留期决定你能回滚多远，它比备份频率更重要。
