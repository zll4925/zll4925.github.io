<!-- part: 第三部分　日志：崩溃了为什么不丢数据 -->
# 第 11 章　redo log：WAL 与写入路径

一条 `UPDATE` 提交后，MySQL 告诉你"成功了"。但此时数据页可能还在内存里，磁盘上还是旧值。如果下一秒断电，这条更新会丢吗？

答案是**不会**，靠的就是 redo log。这一章讲清 WAL（Write-Ahead Logging）到底解决了什么问题，以及 `innodb_flush_log_at_trx_commit` 那三个值到底意味着什么。

## 11.1 先看问题：为什么不能直接改数据页

假设没有 redo log，每次 `UPDATE` 都直接改磁盘上的数据页。

问题一：**随机 IO 太慢**。一行数据在某个 16KB 页里，页在磁盘的某个位置。改一行要：读页（随机 IO）→ 改 → 写回（随机 IO）。一次更新两次随机 IO，QPS 上不去。

问题二：**一次事务改多行，要多次随机 IO**。一个事务改了 100 行，散落在 100 个页里，就是 200 次随机 IO。

问题三：**页只写一半会坏**。16KB 的页写到第 8KB 时断电，页就损坏了（partial write）。

## 11.2 WAL 的思路

WAL 的核心思想：**把"随机写"变成"顺序写"，把"写数据页"推迟**。

```text
传统：改数据页 → 写磁盘（随机）
WAL： 写 redo log（顺序）→ 事务提交成功 → 后台慢慢刷数据页
```

redo log 是**追加写**的，顺序 IO 比随机 IO 快一到两个数量级（机械盘 100 倍，SSD 也有 5–10 倍）。

代价是：**读的时候可能读到旧数据页**。所以要有一套机制保证"读之前先把 redo 应用上去"——这就是崩溃恢复。

## 11.3 redo log 里存什么

redo log 记录的是**物理逻辑日志**：对某个页的某个偏移做了什么修改。

```text
MLOG_WRITE_STRING: space=2, page=4, offset=100, len=8, data=0x00000000000000C8
```

意思是"2 号表空间的第 4 页，偏移 100 处，写入 8 字节的值 200"。

它不是"把 balance 改成 200"这种逻辑描述，而是"页内某个位置的值变成什么"。这让重放变得极其简单快速——不需要再执行 SQL、不需要再查索引。

::: note 为什么是"物理逻辑"
"物理"指它定位到页和偏移；"逻辑"指它不记录整页，只记录变化的部分。

如果记录整页（物理日志），一个 16KB 页改 1 字节也要写 16KB，太浪费。
如果记录 SQL（逻辑日志），重放时要重新执行，不确定性强（比如 `NOW()` 的结果会变）。
物理逻辑日志是折中：定位精确，体积小。
:::

## 11.4 redo log 的结构

8.0.30 之前是固定大小的一组文件：

```ini
innodb_log_file_size = 1G
innodb_log_files_in_group = 2
# 总大小 2G
```

8.0.30 之后改成 `#innodb_redo/` 目录下的一组文件，可以动态调整：

```ini
innodb_redo_log_capacity = 2G
```

内部是一个**环形缓冲区**：

```text
┌──────────────────────────────────────────┐
│  [已写入磁盘] [待写入] [可复用] [正在写]  │
└──────────────────────────────────────────┘
      ↑                              ↑
   checkpoint                     write pos
```

- **write pos**：当前写到哪
- **checkpoint**：哪些已经刷到数据页，可以覆盖

两者之间的空间就是"还没落盘的数据页对应的 redo"。如果 write pos 追上 checkpoint，说明 redo 满了，必须**停下来刷脏页**（这就是"fuzzy checkpoint"）。

::: warn redo log 太小的后果
```ini
innodb_log_file_size = 128M   # 太小
```

高写入场景下，redo 很快写满，InnoDB 被迫频繁刷脏页。表现是：
- `Innodb_data_pending_fsyncs` 高
- 周期性出现"性能抖动"（每秒几千 QPS 突然掉到几百）
- `SHOW ENGINE INNODB STATUS` 里 `Log sequence number` 和 `Last checkpoint at` 差距很小

经验值：**redo log 总大小能容纳 1–2 小时的写入量**。写入量大的库，2–8GB 是常见的。
:::

## 11.5 三个刷盘时机

redo log 从产生到落盘，经过三层：

```text
1. redo log buffer（内存，默认 16MB）
        ↓  write（写到 OS page cache）
2. OS page cache
        ↓  fsync（真正落盘）
3. 磁盘
```

`innodb_flush_log_at_trx_commit` 控制**事务提交时**做到哪一步：

| 值 | 行为 | 丢数据风险 | 性能 |
|---|---|---|---|
| **1** | 提交时 write + fsync | 不丢（除非磁盘坏） | 最慢 |
| **0** | 提交时啥也不做，每秒由后台线程 fsync | 丢最近 1 秒 | 最快 |
| **2** | 提交时 write，每秒 fsync | 丢最近 1 秒（OS 崩溃时） | 快 |

**默认是 1**，这是金融级场景必须的。

### 值 0 和 2 的区别

- **0**：连 write 都不做，数据还在 MySQL 进程的 buffer 里。MySQL 进程崩溃 → 丢 1 秒；OS 崩溃 → 丢 1 秒。
- **2**：write 到 OS cache，但没 fsync。MySQL 进程崩溃 → 不丢（OS cache 还在）；**OS 崩溃或断电 → 丢 1 秒**。

所以 2 比 0 安全一点点，但都达不到"提交即持久"。

::: warn 生产环境的取舍
把 `innodb_flush_log_at_trx_commit` 从 1 改成 0，写入性能能提升 3–10 倍（取决于磁盘）。但代价是**可能丢 1 秒的数据**。

这个决定不能由 DBA 单方面做。必须问业务：丢 1 秒的订单，能接受吗？

常见做法：
- 核心交易库：必须 1
- 日志/埋点库：可以 0 或 2
- 从库：可以 2（因为主库有）
:::

## 11.6 一条 UPDATE 的完整路径

```sql
UPDATE accounts SET balance = 200 WHERE id = 1;
```

```text
1. 从 Buffer Pool 找到 id=1 的页；没有就从磁盘读进来
2. 记录 undo log（旧值 balance=100）→ 写入 undo 表空间
3. 修改 Buffer Pool 里的页（balance=200），页变成"脏页"
4. 写 redo log 到 log buffer：
   - 数据页的修改
   - undo 页的修改
5. 事务提交时（flush=1）：redo buffer → fsync 到磁盘
6. 返回"成功"给客户端
7. 后台线程异步把脏页刷到磁盘（可能几秒后，也可能几分钟后）
```

**关键点在第 5 步和第 7 步**：提交时只保证 redo 落盘，数据页可以慢慢刷。这就是"提交快、写入快"的原因。

如果第 6 步之后立刻断电：
- redo log 已经在磁盘上
- 重启时重放 redo，把 balance=200 写回数据页
- 数据不丢

## 11.7 脏页刷新的四个触发条件

脏页不能无限积累，四个时机会触发刷盘：

| 触发条件 | 说明 |
|---|---|
| redo log 快满 | 必须刷，否则无法继续写 |
| Buffer Pool 不够 | 要淘汰页，脏页必须先刷 |
| 系统空闲 | 后台线程慢慢刷 |
| 正常关闭 | 全部刷完 |

第一种最危险，因为它会**阻塞用户线程**。表现是周期性的"卡顿"。

```sql
-- 看脏页比例
SELECT 
  (SELECT VARIABLE_VALUE FROM performance_schema.global_status 
   WHERE VARIABLE_NAME='Innodb_buffer_pool_pages_dirty') /
  (SELECT VARIABLE_VALUE FROM performance_schema.global_status 
   WHERE VARIABLE_NAME='Innodb_buffer_pool_pages_total') AS dirty_ratio;
```

超过 75% 就该警惕，超过 90% 会开始明显卡顿。

## 11.8 组提交：让 fsync 变少

每次事务提交都 fsync，代价很高（一次 fsync 在 SSD 上约 0.1–1ms，机械盘 5–10ms）。

InnoDB 用**组提交（group commit）**优化：多个事务的 redo 一起 fsync 一次。

```text
没有组提交：
T1 提交 → fsync → T2 提交 → fsync → T3 提交 → fsync   （3 次 fsync）

有组提交：
T1, T2, T3 都提交 → 合并成一次 fsync                   （1 次 fsync）
```

这让 `flush_log_at_trx_commit=1` 的吞吐能接近 `=2`。

8.0 的组提交分三段（flush、sync、commit），每段都可以合并。参数：

```ini
binlog_group_commit_sync_delay = 0        # 微秒，故意等待以合并更多事务
binlog_group_commit_sync_no_delay_count = 0
```

设 `sync_delay=1000`（1ms）能让更多事务合并，提升吞吐，但增加延迟。默认 0 是不等待。

## 11.9 本章小结

- WAL 把随机写变成顺序写，代价是读可能读到旧页。
- redo log 是物理逻辑日志：定位到页和偏移，记录变化。
- redo log 是环形缓冲，write pos 追上 checkpoint 就要刷脏页。
- `innodb_flush_log_at_trx_commit` 三个值：1 不丢、0 丢 1 秒、2 丢 1 秒（OS 崩溃）。
- 一条 UPDATE 只保证 redo 落盘，数据页异步刷。
- 脏页比例超过 75% 要警惕，超过 90% 会卡顿。
- 组提交让多个事务共享一次 fsync，是 `=1` 也能高性能的关键。

::: do 动手试试
1. 查当前配置：
```sql
SHOW VARIABLES LIKE 'innodb_flush_log_at_trx_commit';
SHOW VARIABLES LIKE 'innodb_redo_log_capacity';
```
2. 看 LSN 和 checkpoint 的差距：
```sql
SHOW ENGINE INNODB STATUS\G
-- 找 Log sequence number / Last checkpoint at
```
差距接近 redo 总大小时，说明 redo 太小。
3. 在测试库把 `flush_log_at_trx_commit` 改成 0，用 `sysbench` 对比写入吞吐。
:::
