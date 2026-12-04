# 第 20 章　参数调优：真正重要的只有十几个

MySQL 有 500 多个参数。网上的"调优模板"通常给你 50 个，其中 40 个不该动。

这一章只讲**真正影响性能的十几个**，以及一个判断标准：**这个参数改变了什么行为？**

如果答不出来，就别改。

## 20.1 一个前提：先测再调

参数调优的收益，90% 来自三个参数：

```ini
innodb_buffer_pool_size      # 缓存多少数据页
innodb_flush_log_at_trx_commit  # 提交时刷不刷盘
sync_binlog                  # binlog 刷不刷盘
```

这三个决定了"内存够不够"和"写入多快"。其他参数加起来的影响通常不超过 20%。

::: warn 不要抄别人的 my.cnf
不同的硬件、不同的负载，最优参数完全不同。一台 128GB 内存的 OLTP 库和一台 8GB 的分析库，参数应该差很多。

而且很多"调优模板"是 2010 年代机械盘时代的，比如 `innodb_flush_method=O_DSYNC`，在 SSD 上已经不适用。
:::

## 20.2 内存相关（最重要）

### `innodb_buffer_pool_size`

第 17 章详述。**设为可用内存的 70–80%**。

```ini
innodb_buffer_pool_size = 48G
```

### `innodb_buffer_pool_instances`

```ini
innodb_buffer_pool_instances = 8
```

规则：每个 instance 至少 1GB。48GB / 8 = 6GB，合适。

### `innodb_log_buffer_size`

redo log 的内存缓冲。默认 16MB。

```ini
innodb_log_buffer_size = 64M
```

大事务多的时候（一次改几万行），16MB 不够，会频繁刷盘。但也不宜太大——它只在事务提交前有用，提交后就清了。

**判断**：`Innodb_log_waits` 大于 0，说明 buffer 不够。

```sql
SHOW STATUS LIKE 'Innodb_log_waits';
```

### 每连接缓冲区

这些参数是**按需分配**的，但连接多时总额很可观：

```ini
sort_buffer_size = 2M          # 排序缓冲
join_buffer_size = 2M          # JOIN 缓冲（无索引时用）
read_buffer_size = 1M          # 顺序扫描缓冲
read_rnd_buffer_size = 2M      # 随机读缓冲
```

::: warn 别设太大
一个复杂查询可能用多个 buffer（多表 JOIN 时每个表一个 join_buffer）。1000 个连接 × 7MB = 7GB。

而且这些是**每次操作分配、用完释放**，频繁分配释放本身有开销。

**建议**：`sort_buffer_size` 和 `join_buffer_size` 不要超过 4MB。如果排序慢，先优化 SQL（加索引避免排序），而不是加大 buffer。
:::

## 20.3 写入相关

### `innodb_flush_log_at_trx_commit`

第 11 章详述。

| 值 | 丢数据 | 性能 |
|---|---|---|
| 1 | 不丢 | 基准 |
| 2 | 丢 1 秒（OS 崩溃） | 2–5× |
| 0 | 丢 1 秒 | 3–10× |

**核心交易库必须 1**。

### `sync_binlog`

第 12 章详述。**生产必须 1**。

### `innodb_flush_method`

控制 InnoDB 怎么打开数据文件。

| 值 | 行为 | 适用 |
|---|---|---|
| `fsync` | 用 OS 的 write + fsync | 默认（Unix） |
| `O_DSYNC` | 用 O_SYNC 打开，每次写都同步 | 机械盘 |
| `O_DIRECT` | 绕过 OS page cache | **SSD 推荐** |
| `O_DIRECT_NO_FSYNC` | O_DIRECT 且不 fsync | 8.0 新增，SSD |

**为什么 SSD 推荐 `O_DIRECT`**：避免数据同时存在 InnoDB 的 Buffer Pool 和 OS 的 page cache 里，浪费内存。

```ini
innodb_flush_method = O_DIRECT
```

::: note Windows 上不一样
Windows 没有 `O_DIRECT`，值是 `unbuffered` 或 `normal`。云上（RDS）通常已经设好了，不要改。
:::

### `innodb_io_capacity`

控制后台刷脏页的速率。默认 200。

```ini
innodb_io_capacity = 2000        # SSD
innodb_io_capacity_max = 4000
```

**怎么定**：等于磁盘的 IOPS。

- 机械盘（15000 转）：200
- 普通 SSD：2000–5000
- NVMe：10000+

设太小，脏页刷不出去，会触发"强制刷"（阻塞用户线程）。设太大，IO 打满影响读。

**判断**：

```sql
SHOW STATUS LIKE 'Innodb_buffer_pool_pages_dirty';
```

脏页比例长期 > 75%，说明 `io_capacity` 太小。

## 20.4 并发相关

### `innodb_thread_concurrency`

限制同时进入 InnoDB 的线程数。默认 0（不限制）。

```ini
innodb_thread_concurrency = 0     # 让 OS 调度
```

**建议保持 0**。除非你发现 `Threads_running` 很高而 CPU 利用率低（说明在等锁），可以设成 CPU 核数的 2 倍试试。

### `max_connections`

第 18 章详述。**不要设太大**。

```ini
max_connections = 500
```

配合应用侧连接池限制。

### `thread_cache_size`

缓存空闲线程，避免频繁创建销毁。

```ini
thread_cache_size = 64
```

**判断**：`Threads_created` 增长快（每秒几十个），说明 cache 太小。

```sql
SHOW STATUS LIKE 'Threads_created';
```

## 20.5 复制相关

### `replica_parallel_workers`

```ini
replica_parallel_workers = 8      # 等于从库 CPU 核数
```

### `binlog_group_commit_sync_delay`

```ini
binlog_group_commit_sync_delay = 0     # 默认不等待
```

设成 1000（1ms）能合并更多事务，提升吞吐，但增加延迟。**高并发写入可以试**。

### `slave_preserve_commit_order`

```ini
slave_preserve_commit_order = ON      # 默认 ON（8.0）
```

保证从库的提交顺序和主库一致。关掉能提升并行度，但可能导致主从数据不一致（尤其是用 binlog 做恢复时）。**不要关**。

## 20.6 一个真实的参数调优

**背景**：8 核 32GB，SSD，OLTP 业务，QPS 3000，写入占 40%。

**初始配置**（默认）：

```ini
innodb_buffer_pool_size = 128M
innodb_flush_log_at_trx_commit = 1
sync_binlog = 1
innodb_io_capacity = 200
```

**问题**：CPU 60%，但 QPS 上不去；`iostat` 显示 `%util` 80%，`await` 20ms。

**分析**：

```sql
SHOW STATUS LIKE 'Innodb_buffer_pool_read%';
-- read_requests: 5,000,000,000
-- reads: 800,000,000  → 命中率 84%
```

数据 20GB，Buffer Pool 128MB，命中率低，大量随机读。

`innodb_io_capacity=200` 对 SSD 太低，脏页刷不出去。

**调整**：

```ini
innodb_buffer_pool_size = 24G
innodb_buffer_pool_instances = 8
innodb_io_capacity = 2000
innodb_io_capacity_max = 4000
innodb_flush_method = O_DIRECT
innodb_log_buffer_size = 64M
```

**结果**：

| 指标 | 前 | 后 |
|---|---|---|
| 命中率 | 84% | 99.6% |
| QPS | 3000 | 11000 |
| CPU | 60% | 45% |
| 磁盘 await | 20ms | 1.2ms |

**注意**：`innodb_flush_log_at_trx_commit` 和 `sync_binlog` 都保持 1，没有牺牲持久性。

::: tip 一句话记住
**先把内存给够，再调 IO 能力，最后才考虑牺牲持久性。** 90% 的性能问题在第一步就解决了。
:::

## 20.7 不该动的参数

这些参数经常被"调优模板"建议修改，但通常有害：

| 参数 | 常见建议 | 为什么不建议 |
|---|---|---|
| `query_cache_size` | 设 128M | 8.0 已移除；5.7 下高并发时是负优化（全局锁） |
| `innodb_change_buffering` | all | 默认 all，不用改 |
| `innodb_autoinc_lock_mode` | 0 | 默认 2 更快，改 0 会降低并发插入 |
| `tmp_table_size` | 设很大 | 大了会 OOM，临时表应该优化 SQL 避免 |
| `max_heap_table_size` | 设很大 | 同上 |
| `table_open_cache` | 设 10000 | 太大浪费内存，用 `Table_open_cache_misses` 判断 |

::: warn query_cache 是历史教训
MySQL 5.7 的 query cache 在高并发下是**负优化**——每次写操作都要失效相关缓存，全局锁竞争严重。

8.0 直接移除了它。如果你的 5.7 还开着，**关掉**：

```ini
query_cache_type = 0
query_cache_size = 0
```

用 Redis 做缓存，不要用 query cache。
:::

## 20.8 怎么验证调优有效

不要凭感觉。用这三个指标：

**① 吞吐**：`Questions` / `Com_*` 的每秒增量

```sql
SHOW GLOBAL STATUS LIKE 'Questions';
-- 隔 10 秒再看一次，差值 / 10 = QPS
```

**② 延迟**：`performance_schema` 里的 P99

```sql
SELECT EVENT_NAME, 
       ROUND(SUM_TIMER_WAIT/1000000000/COUNT_STAR, 2) AS avg_ms,
       COUNT_STAR
FROM performance_schema.events_statements_summary_by_digest
ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;
```

**③ 资源**：CPU、IO、内存

```bash
iostat -x 1 5
vmstat 1 5
```

::: note 用 sysbench 做基准测试
改参数前先跑基准，改完再跑，对比才有意义。

```bash
sysbench oltp_read_write --threads=16 --time=300 \
  --mysql-host=127.0.0.1 --mysql-db=test prepare
sysbench oltp_read_write --threads=16 --time=300 \
  --mysql-host=127.0.0.1 --mysql-db=test run
```

**注意**：sysbench 的负载和你的真实业务可能差很远。它的价值在于"对比"，不在于"绝对值"。
:::

## 20.9 一份可以直接用的配置

针对 16 核 64GB、SSD、OLTP 主库：

```ini
[mysqld]
# 内存
innodb_buffer_pool_size = 48G
innodb_buffer_pool_instances = 8
innodb_log_buffer_size = 64M

# 持久性（不妥协）
innodb_flush_log_at_trx_commit = 1
sync_binlog = 1
innodb_flush_method = O_DIRECT

# IO
innodb_io_capacity = 4000
innodb_io_capacity_max = 8000
innodb_read_io_threads = 8
innodb_write_io_threads = 8

# 并发
max_connections = 800
thread_cache_size = 100

# 复制
binlog_format = ROW
binlog_row_image = FULL
binlog_expire_logs_seconds = 604800
gtid_mode = ON
enforce_gtid_consistency = ON

# 超时
wait_timeout = 600
interactive_timeout = 600

# 慢日志
slow_query_log = ON
long_query_time = 0.5
min_examined_row_limit = 1000

# 安全
innodb_print_all_deadlocks = ON
```

这份配置的特点是：**只调了必要的，没有"玄学参数"**。

## 20.10 本章小结

- 90% 的收益来自三个参数：Buffer Pool、redo 刷盘、binlog 刷盘。
- Buffer Pool 设 70–80% 内存，SSD 用 `O_DIRECT`。
- `innodb_io_capacity` 等于磁盘 IOPS，太小会导致强制刷脏页。
- 每连接缓冲区不要设太大，1000 连接 × 7MB = 7GB。
- `query_cache` 是负优化，5.7 也该关。
- 调优必须用基准测试验证，不能凭感觉。

::: do 动手试试
1. 对比你的配置和 20.9 的清单，找出差异项，逐个判断"要不要改、为什么"。
2. 用 sysbench 跑一次基准，记录 QPS 和 P99。
3. 改一个参数（比如 `innodb_io_capacity`），再跑一次，看是否有变化。
:::
