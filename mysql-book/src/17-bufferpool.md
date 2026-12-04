<!-- part: 第五部分　性能：从 Buffer Pool 到慢查询 -->
# 第 17 章　Buffer Pool：MySQL 最该调的参数

如果只能调一个 MySQL 参数，那一定是 `innodb_buffer_pool_size`。

原因很简单：**MySQL 的所有性能问题，最终都归结为"要不要读磁盘"**。Buffer Pool 命中，读内存，微秒级；不命中，读磁盘，毫秒级。差三个数量级。

这一章讲清 Buffer Pool 怎么工作、命中率怎么算、以及为什么"命中率 99%"仍然可能很慢。

## 17.1 它是什么

Buffer Pool 是一块**在 MySQL 进程内**的内存区域，缓存的是**数据页**（16KB）。

```text
┌─────────────────────────────────────────┐
│           Buffer Pool（默认 128MB）      │
│  ┌────┐ ┌────┐ ┌────┐ ┌────┐            │
│  │页 1│ │页 2│ │页 3│ │页 4│  ...       │
│  │干净│ │脏  │ │干净│ │脏  │            │
│  └────┘ └────┘ └────┘ └────┘            │
│    ↑ 哈希表：space_id + page_no → 页     │
└─────────────────────────────────────────┘
         ↕ 缺页时从磁盘读
┌─────────────────────────────────────────┐
│               磁盘 .ibd                  │
└─────────────────────────────────────────┘
```

关键点：

- 它缓存的是**页**，不是行。读一行也要把整个 16KB 页读进来。
- 页有两种状态：**干净页**（和磁盘一致）、**脏页**（已修改未刷盘）。
- 用哈希表定位页，用 LRU 链表管理淘汰。

## 17.2 该设多大

```sql
SHOW VARIABLES LIKE 'innodb_buffer_pool_size';
```

默认 **128MB**——这是个"能跑起来"的值，不是"能用"的值。

**经验公式**：

```text
buffer_pool_size = 可用内存 × 0.7 ~ 0.8
```

具体：

| 服务器内存 | 建议值 |
|---|---|
| 8GB | 5GB |
| 16GB | 11GB |
| 32GB | 24GB |
| 64GB | 48GB |
| 128GB | 96GB |

留 20–30% 给：
- 连接缓冲区（`sort_buffer_size` 等 × 连接数）
- 各种内部结构
- OS 的页缓存（虽然 InnoDB 用 O_DIRECT，但仍有开销）

::: warn 不要设成"内存 - 2GB"
很多教程说"留 2GB 给系统"，这在 128GB 的机器上就是浪费 30GB。

正确做法：留 20%，并监控 `Innodb_buffer_pool_pages_free`。如果长期大于总页数的 10%，说明设大了，可以给 OS 或调小。

反过来，如果 `Innodb_buffer_pool_wait_free` 持续增长，说明 Buffer Pool 不够——要淘汰脏页才能读新页，用户在等。
:::

### 在线调整

8.0 支持在线调整（5.7 也支持，但要按 chunk 逐步）：

```sql
SET GLOBAL innodb_buffer_pool_size = 34359738368;   -- 32GB
```

调整是**异步**的，通过后台线程逐步分配。期间性能会略有下降。

```sql
-- 看调整进度
SHOW STATUS LIKE 'Innodb_buffer_pool_resize_status';
```

## 17.3 LRU 的改良：分代

朴素的 LRU 有个问题：**全表扫描会把整个 Buffer Pool 冲掉**。

```sql
SELECT * FROM huge_table;   -- 扫 100GB，把热数据全挤出去
```

InnoDB 把 LRU 分成两段：

```text
┌────────────────────────────┬────────────────────┐
│      young（热，5/8）       │   old（冷，3/8）    │
│  ◀── 最近访问的            │  新读入的放这里 ──▶ │
└────────────────────────────┴────────────────────┘
        ↑ 晋升                        ↑ 插入点
```

规则：

1. 新读入的页插入到 **old 区的头部**（不是整个 LRU 的头部）
2. 只有**在 old 区待够一定时间**（`innodb_old_blocks_time`，默认 1000ms）后再次被访问，才晋升到 young 区
3. 全表扫描的页进来后，如果在 1 秒内不再访问，就留在 old 区，很快被淘汰

这让"扫一次就不再用的页"不会污染热数据。

::: note 一个调优场景
如果业务是"大量小表全表扫"（比如配置表、字典表），可以把 `innodb_old_blocks_time` 调大（比如 3000ms），进一步保护热数据。

反之，如果是"一次性导入大量数据后立即查询"，调小（比如 0）能让新数据更快进入热区。
:::

## 17.4 命中率怎么算

```sql
SELECT 
  ROUND(100 * (1 - 
    (SELECT VARIABLE_VALUE FROM performance_schema.global_status 
     WHERE VARIABLE_NAME = 'Innodb_buffer_pool_reads') /
    (SELECT VARIABLE_VALUE FROM performance_schema.global_status 
     WHERE VARIABLE_NAME = 'Innodb_buffer_pool_read_requests')
  ), 3) AS hit_rate_pct;
```

- `Innodb_buffer_pool_read_requests`：逻辑读次数（请求页）
- `Innodb_buffer_pool_reads`：物理读次数（真的读了磁盘）

**命中率 = 1 - 物理读 / 逻辑读**。

### 命中率 99% 为什么还慢

这是最容易被误解的地方。

假设 QPS 10000，每次查询读 100 个页：

```text
逻辑读 = 10000 × 100 = 1,000,000 次/秒
命中率 99% → 物理读 10,000 次/秒
```

**每秒 1 万次磁盘读**，即使每次只要 0.1ms，也要 1 秒的 IO 时间。磁盘根本扛不住。

所以：

::: warn 命中率的正确解读
**看绝对物理读次数，不看百分比。**

- 命中率 99.9%，但 QPS 很低 → 可能物理读只有 10 次/秒，没问题
- 命中率 99%，但 QPS 很高 → 物理读 1 万次/秒，磁盘打满

判断标准：`Innodb_buffer_pool_reads` 的增长速率。超过磁盘 IOPS 的 50% 就该警惕。
:::

## 17.5 预读：把随机变顺序

InnoDB 有两种预读，目的是"在你还不需要的时候，先把相邻的页读进来"。

### 线性预读

一个区（64 页）里有 56 个页被顺序访问，就预读**下一个区**。

```ini
innodb_read_ahead_threshold = 56    # 默认
```

### 随机预读

一个区里有 13 个页已经在 Buffer Pool 里，就预读**整个区**。

```ini
innodb_random_read_ahead = OFF      # 8.0 默认关闭
```

::: note 为什么随机预读默认关了
因为 SSD 上预读的收益变小了（随机读也很快），而预读错误会浪费 Buffer Pool 和 IO 带宽。

机械盘上可以开，SSD 上保持关闭。
:::

## 17.6 预热：重启后不要冷启动

MySQL 重启后，Buffer Pool 是空的。所有查询都要读磁盘，性能会下降几十倍，直到热数据重新加载。

解决：**dump / load**。

```ini
innodb_buffer_pool_dump_at_shutdown = ON     # 关闭时导出页号
innodb_buffer_pool_load_at_startup = ON      # 启动时加载
innodb_buffer_pool_dump_pct = 25             # 只导出最热的 25%
```

导出的是一个"页号列表"（不是数据），存在 `ib_buffer_pool` 文件里。启动时按列表去读这些页。

手动触发：

```sql
SET GLOBAL innodb_buffer_pool_dump_now = ON;
SET GLOBAL innodb_buffer_pool_load_now = ON;

-- 看进度
SHOW STATUS LIKE 'Innodb_buffer_pool_load_status';
```

加载是**后台异步**的，不阻塞启动。但加载完成前，性能仍然偏低。

::: tip 一句话记住
**重启不是"恢复原状"，是"回到冷启动"。** 大库重启后可能需要 10–30 分钟才能回到正常性能。dump/load 能把这个时间缩短到几分钟。
:::

## 17.7 多实例

8.0 的 Buffer Pool 分成多个 instance，减少锁竞争：

```ini
innodb_buffer_pool_instances = 8    # 默认 8（当 size >= 1GB）
```

每个 instance 有独立的 LRU 和锁。页按 `space_id % instances` 分配。

规则：
- 总大小 ≥ 1GB 才分多个
- 每个 instance 至少 1GB（否则锁竞争反而更严重）

所以 8GB 的 Buffer Pool，`instances` 设 8 是合适的；4GB 设 4；1GB 设 1。

## 17.8 一个真实的调优案例

**背景**：一台 32GB 内存的 MySQL，`buffer_pool_size` 是默认的 128MB。

**现象**：QPS 800 就打满了 CPU，`iostat` 显示磁盘 util 100%。

**排查**：

```sql
SHOW STATUS LIKE 'Innodb_buffer_pool_read%';
```

```text
Innodb_buffer_pool_read_requests:  8,234,567,890
Innodb_buffer_pool_reads:          1,234,567,890
```

命中率 = 1 - 1234567890/8234567890 = **85%**。

数据总量 20GB，Buffer Pool 只有 128MB——相当于只缓存了 0.6% 的数据。

**调优**：

```sql
SET GLOBAL innodb_buffer_pool_size = 25769803776;   -- 24GB
```

**结果**：

| 指标 | 调整前 | 调整后 |
|---|---|---|
| 命中率 | 85% | 99.7% |
| 物理读/秒 | 12,000 | 180 |
| QPS | 800 | 9,500 |
| CPU | 100% | 35% |

**QPS 提升 11 倍，只改了一个参数。**

::: warn 但这不是万能药
如果数据总量 500GB，Buffer Pool 最多 100GB，命中率永远上不去。这时要做的是：
1. 分库分表（第 23 章）
2. 冷热分离（历史数据归档）
3. 加从库分担读

Buffer Pool 只能解决"数据能装下但没装"的问题，不能解决"数据装不下"。
:::

## 17.9 本章小结

- Buffer Pool 缓存 16KB 数据页，是所有性能的基础。
- 设为可用内存的 70–80%，不要"留 2GB"。
- LRU 分 young/old 两段，防止全表扫描污染热数据。
- 命中率要看绝对物理读次数，99% 也可能很慢。
- 预读把随机 IO 变顺序，SSD 上随机预读建议关。
- dump/load 让重启后快速恢复热数据。
- Buffer Pool 解决"装得下但没装"，不解决"装不下"。

::: do 动手试试
1. 查当前大小和命中率：
```sql
SHOW VARIABLES LIKE 'innodb_buffer_pool_size';
SHOW STATUS LIKE 'Innodb_buffer_pool_read%';
```
2. 算你的"数据总量 / Buffer Pool"比值，超过 10 就该考虑扩容或分库。
3. 执行一次大表全表扫，观察 `Innodb_buffer_pool_pages_free` 的变化，验证 old 区保护。
:::
