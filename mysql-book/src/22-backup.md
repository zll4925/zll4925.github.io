<!-- part: 第六部分　运维：备份、拆分与故障 -->
# 第 22 章　备份与恢复

备份的价值不在于"备了"，而在于"能恢复"。

一个从没验证过的备份，等于没有备份。这一章讲清物理备份和逻辑备份的取舍、xtrabackup 的原理、以及时间点恢复的完整流程。

## 22.1 两种备份

| | 逻辑备份 | 物理备份 |
|---|---|---|
| 工具 | `mysqldump`、`mydumper` | `xtrabackup`、`Clone Plugin` |
| 内容 | SQL 语句 | 数据文件 |
| 速度 | 慢（要执行 SQL） | 快（直接拷文件） |
| 体积 | 小（压缩后） | 大 |
| 跨版本 | ✅ 可以 | ⚠️ 通常不行 |
| 跨平台 | ✅ | ⚠️ |
| 恢复速度 | 慢（要重放 SQL） | 快 |
| 一致性 | 需要 `--single-transaction` | 内置 |

**选择**：

- 小库（< 50GB）：`mysqldump` 够用，简单可靠
- 大库（> 50GB）：`xtrabackup`，速度快
- 跨版本迁移：`mysqldump`
- 云上：用云厂商的备份服务

## 22.2 mysqldump 的正确用法

```bash
mysqldump \
  --single-transaction \      # 关键：一致性快照，不锁表
  --master-data=2 \           # 记录 binlog 位点（注释形式）
  --set-gtid-purged=ON \      # 记录 GTID
  --routines \                # 导出存储过程
  --triggers \                # 导出触发器
  --events \                  # 导出事件
  --default-character-set=utf8mb4 \
  --databases shop \
  | gzip > shop_$(date +%F).sql.gz
```

**`--single-transaction` 是关键**。它在一个事务里导出所有表，保证一致性，且不锁表。

但它有两个前提：
1. 表必须是 InnoDB（MyISAM 不支持事务）
2. 导出期间不能有 DDL（DDL 会破坏快照）

::: warn `--single-transaction` 的隐蔽问题
它启动一个 `REPEATABLE READ` 事务，导出的数据是"事务开始时刻"的快照。

如果导出耗时 30 分钟，这 30 分钟里：
- undo log 不能清理（`History list length` 增长）
- 磁盘可能被 undo 撑满

**大库要分批导出**，或者用 xtrabackup。
:::

### `--master-data` 的作用

```sql
-- 输出文件里会有：
-- CHANGE MASTER TO MASTER_LOG_FILE='mysql-bin.000123', MASTER_LOG_POS=4567890;
```

这行注释记录了"备份对应哪个 binlog 位点"，是时间点恢复的起点。

`=1` 会写成可执行语句（恢复时会自动执行），`=2` 写成注释（推荐，手动控制）。

## 22.3 xtrabackup 的原理

xtrabackup 是 Percona 开发的物理备份工具，核心是**热备份**：

```text
1. 启动后台线程，持续拷贝数据文件（ibd）
2. 同时，记录拷贝期间的 redo log（因为文件在变）
3. 拷贝完成后，执行一次"崩溃恢复"式的 redo 应用
4. 得到一个一致的数据目录
```

**关键点**：它不需要锁表，也不需要停服务。因为它靠 redo log 把"拷贝期间的变化"补上。

### 完整备份

```bash
xtrabackup --backup \
  --target-dir=/backup/full \
  --user=root --password=xxx

# 准备（应用 redo，使数据一致）
xtrabackup --prepare --target-dir=/backup/full
```

**`--prepare` 是必须的**。没有它，备份是"崩溃状态"的数据文件，不能直接用。

### 增量备份

```bash
# 第一次增量（基于 full）
xtrabackup --backup \
  --target-dir=/backup/inc1 \
  --incremental-basedir=/backup/full

# 第二次增量（基于 inc1）
xtrabackup --backup \
  --target-dir=/backup/inc2 \
  --incremental-basedir=/backup/inc1
```

**恢复增量**：

```bash
# 1. prepare full（注意 --apply-log-only）
xtrabackup --prepare --apply-log-only --target-dir=/backup/full

# 2. 合并 inc1
xtrabackup --prepare --apply-log-only --target-dir=/backup/full \
  --incremental-dir=/backup/inc1

# 3. 合并 inc2（最后一个不加 --apply-log-only）
xtrabackup --prepare --target-dir=/backup/full \
  --incremental-dir=/backup/inc2

# 4. 恢复
xtrabackup --copy-back --target-dir=/backup/full
```

::: warn `--apply-log-only` 只在中间步骤用
最后一次合并**不能加** `--apply-log-only`，否则回滚阶段不会执行，数据不一致。

这个细节很容易搞错，而且错了不一定报错——可能恢复出来的数据看起来正常，但有未提交的事务残留。
:::

## 22.4 时间点恢复（PITR）

这是最重要的恢复场景：**恢复到误操作之前的那一刻**。

### 完整流程

```text
1. 找到最近的全量备份（比如昨天凌晨 2 点）
2. 恢复到新实例
3. 从备份的位点开始，重放 binlog 到误操作之前
4. 跳过误操作
5. 继续重放
6. 验证，切换
```

### 具体操作

**第 1 步：恢复全备**

```bash
xtrabackup --prepare --target-dir=/backup/full
xtrabackup --copy-back --target-dir=/backup/full
chown -R mysql:mysql /var/lib/mysql
systemctl start mysqld
```

**第 2 步：确认备份的位点**

```bash
head -30 /backup/full/xtrabackup_binlog_info
# 输出：
# mysql-bin.000120  4567890  3E11FA47-...:1-5000
```

**第 3 步：找到误操作的位置**

```bash
mysqlbinlog --base64-output=decode-rows -v \
  --start-position=4567890 \
  /var/lib/mysql/mysql-bin.000120 \
  /var/lib/mysql/mysql-bin.000121 \
  > /tmp/binlog.sql
```

在输出里搜索误操作：

```bash
grep -n "DELETE FROM \`shop\`.\`orders\`" /tmp/binlog.sql
```

找到类似：

```text
# at 1234567
#261203 14:32:11 server id 1  end_log_pos 1234890 CRC32 0x...
### DELETE FROM `shop`.`orders`
### WHERE
###   @1=1001
###   @2='2025-06-01'
```

误操作开始于 `at 1234567`，结束于 `end_log_pos 1234890`。

**第 4 步：重放到误操作之前**

```bash
mysqlbinlog \
  --start-position=4567890 \
  --stop-position=1234567 \
  /var/lib/mysql/mysql-bin.000120 \
  /var/lib/mysql/mysql-bin.000121 \
  | mysql -h 127.0.0.1 -u root -p shop
```

**第 5 步：跳过误操作，继续重放**

```bash
mysqlbinlog \
  --start-position=1234890 \
  /var/lib/mysql/mysql-bin.000121 \
  | mysql -h 127.0.0.1 -u root -p shop
```

::: tip 一句话记住
**恢复的核心是"位置"，不是"时间"。** `--start-position` 精确到字节，`--start-datetime` 只精确到秒，且受时区影响。
:::

## 22.5 备份策略

一个可用的策略需要回答四个问题：

| 问题 | 典型答案 |
|---|---|
| 多久备一次？ | 全备每天，增量每小时 |
| 保留多久？ | 7 天（够覆盖"发现问题的延迟"） |
| 存在哪？ | 本地 + 异地（或对象存储） |
| 怎么验证？ | 每周自动恢复一次到测试库，跑校验 |

### 3-2-1 原则

```text
3 份副本（1 份生产 + 2 份备份）
2 种介质（本地磁盘 + 对象存储）
1 份异地
```

### 保留策略

```text
每日全备：保留 7 天
每周全备：保留 4 周
每月全备：保留 12 个月
binlog：保留 7 天（和全备对齐）
```

::: warn binlog 保留时间决定了 RPO 的上限
如果 binlog 只保留 7 天，而你第 10 天才发现数据被误删，就无法恢复到误删之前——只能恢复到 7 天前的全备，丢失 10 天的数据。

所以 **binlog 保留时间 ≥ 全备周期 + 问题发现延迟**。
:::

## 22.6 备份验证

**这是最容易被忽略的一步**。

```bash
# 每周自动执行
1. 从对象存储拉取最新全备
2. 恢复到临时实例
3. 执行校验查询
4. 对比主库的行数、校验和
5. 记录恢复耗时
```

校验查询：

```sql
-- 行数对比
SELECT COUNT(*) FROM orders;

-- 校验和（MySQL 8.0 有 CHECKSUM TABLE，但对大表很慢）
CHECKSUM TABLE orders;

-- 更好的方式：抽样对比
SELECT MD5(GROUP_CONCAT(id ORDER BY id)) FROM (
  SELECT id FROM orders ORDER BY id LIMIT 10000 OFFSET 5000000
) t;
```

::: warn 一个真实的教训
某公司备份了三年，从没恢复过。真出事时发现：
1. 备份文件是空的（脚本有 bug，`mysqldump` 失败但退出码是 0）
2. 恢复脚本依赖一个已经不存在的路径

**备份验证必须自动化，且必须真的恢复出可用的实例。**
:::

## 22.7 云上的备份

如果用 RDS：

- 自动备份（通常保留 7 天，可延长）
- 支持"按时间点恢复"（PITR），精度到秒
- 可以恢复到新实例（不影响原实例）

```text
限制：
- 备份存储有上限（超出收费）
- 跨区域恢复需要额外配置
- 恢复到新实例的耗时不保证（大库可能几小时）
```

::: note 云备份也要自己验证
云厂商保证"备份存在"，但不保证"能恢复到你要的状态"。

定期做一次"恢复到新实例 + 校验数据"，确认流程可用、耗时可控。
:::

## 22.8 本章小结

- 逻辑备份慢但通用，物理备份快但要版本匹配。
- `mysqldump` 必须加 `--single-transaction`，且表必须是 InnoDB。
- xtrabackup 靠 redo log 做热备份，`--prepare` 必须执行。
- 增量备份恢复时，中间步骤要 `--apply-log-only`，最后一步不加。
- PITR 用 `--start-position`，不要用时间。
- 备份策略要回答四个问题，遵循 3-2-1 原则。
- 备份必须验证，否则等于没有。

::: do 动手试试
1. 用 `mysqldump` 导出一个库，看文件头部的 `CHANGE MASTER TO` 注释。
2. 做一次完整的时间点恢复演练：全备 → 造数据 → 模拟误删 → 恢复到误删前。
3. 跑 `python lab7-backup/backup.py`，它模拟了全备 + binlog 重放，并计算不同恢复策略的 RPO/RTO。
:::
