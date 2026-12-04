<!-- part: 二、Redis -->

# 第 4 章　持久化：RDB、AOF 与混合

> 问“Redis 会不会丢数据”，答案取决于三个配置：`save` 规则、`appendfsync`、`no-appendfsync-on-rewrite`。这三个配置的组合有十几种，能丢 0 秒到 1 小时不等。

## 4.1 RDB：快照的代价

### 它是怎么工作的

```text
BGSAVE 执行流程
──────────────────────────────────────────────
主进程 fork() 出子进程
   ↓ fork 本身要复制页表（大内存时慢）
   ↓ 这段时间主进程被阻塞（"fork 阻塞"）
子进程遍历所有 key，写入临时 RDB 文件
   ↓ 主进程继续服务，写入的页被 COW 复制
子进程写完，rename 临时文件为 dump.rdb
   ↓ 发信号通知主进程
```

**关键点：只有 fork 阶段阻塞主进程，写文件阶段不阻塞。** 但 fork 的耗时与内存大小成正比：

```text
经验值：每 GB 内存 fork 约 1–3 ms（依赖页表大小、THP 是否开启）
16GB Redis → fork 阻塞 20–50ms
64GB Redis → fork 阻塞 100–200ms
```

### fork 阻塞怎么测

```bash
# 方法一：看 latest_fork_usec
redis-cli info stats | grep latest_fork_usec
# latest_fork_usec:28471       ← 28ms，这个值应该关注

# 方法二：延迟监控
redis-cli --latency-history -i 1
# 在 BGSAVE 期间的 max 值就是 fork 的代价

# 方法三：手动触发一次 BGSAVE 观察
redis-cli bgsave
redis-cli info persistence | grep -E 'rdb_last_bgsave_status|rdb_last_cow_size|rdb_last_bgsave_time_sec'
```

### Transparent Huge Pages 是 fork 变慢的主因

```bash
# 检查 THP
cat /sys/kernel/mm/transparent_hugepage/enabled
# [always] madvise never        ← always 是危险的

# Redis 启动日志里的警告
# WARNING you have Transparent Huge Pages (THP) support enabled in your kernel.
```

**为什么 THP 有害**：

```text
普通页 4KB：COW 复制 4KB
THP 页 2MB：COW 复制 2MB

一个 2MB 的页里如果只有 1 个字节被改，也要整页复制 2MB
→ 写放大 512 倍
→ fork 时页表项少（fork 快），但 COW 复制慢（BGSAVE 期间内存暴涨）
```

**关闭方法**：

```bash
echo never > /sys/kernel/mm/transparent_hugepage/enabled
echo never > /sys/kernel/mm/transparent_hugepage/defrag

# 永久生效（/etc/rc.local 或 systemd 的 tmpfiles）
# 或者在 redis-server 的 systemd unit 里写：
# [Service]
# Type=notify
# ExecStartPost=/bin/sh -c 'echo never > /sys/kernel/mm/transparent_hugepage/enabled'
```

### save 规则的真实含义

```conf
save 900 1        # 900 秒内至少有 1 个 key 改变
save 300 10       # 300 秒内至少有 10 个 key 改变
save 60 10000     # 60 秒内至少有 10000 个 key 改变
```

**必须同时满足“时间”和“变更数”才触发。** 这三个规则是“或”关系——任意一条满足就触发。

```text
最坏情况丢多少？
──────────────────────────────
如果 900 秒内改了 1 个 key → 不触发（变更数为 1，满足）
   等等，规则 900/1 意思是"900 秒内 ≥1 次变更"，所以会触发
   
真正的最坏情况：改动很慢
   T=0    发生 1 次写
   T=899  又发生 1 次写 → 距离上次 save 已 899 秒且变更数 2 ≥ 1 → 触发
   
   所以最坏是"两次触发之间的最后一段未落盘的变更"
   理论上可达 900 秒（规则 1 的时间窗口）
```

**如果你不能接受丢 15 分钟，只用 RDB 是不够的。**

### RDB 的优点

```text
① 文件紧凑：同样的数据，RDB 通常比 AOF 小 30–50%
② 恢复极快：直接加载二进制，比回放 AOF 命令快 5–10 倍
③ 适合备份：一个文件，可以拷到任何地方
④ 适合全量同步：主从首次同步用 RDB
```

## 4.2 AOF：追加日志的三个 fsync 策略

```conf
appendonly yes
appendfsync everysec      # always | everysec | no
```

| 策略 | 行为 | 丢多少 | 延迟影响 |
|---|---|---|---|
| `always` | 每个写命令都 fsync | **0**（单机） | 极高（每次写等磁盘，QPS 降到几千） |
| `everysec` | 后台线程每秒 fsync 一次 | **≤ 1 秒** | 低（但有 spike） |
| `no` | 交给操作系统（30 秒刷一次） | **≤ 30 秒** | 最低 |

**`everysec` 的实际行为**：

```text
主线程：写命令 → 写进 AOF buffer → 返回
后台线程：每秒一次 → fsync → 记录

如果上一次 fsync 还没完成（磁盘慢），主线程会被阻塞！
这就是 "aof_delayed_fsync" 指标
```

```bash
redis-cli info persistence | grep -E 'aof_delayed_fsync|aof_current_size|aof_base_size'
# aof_delayed_fsync:0        ← 非 0 说明 fsync 曾经拖住主线程
```

**`aof_delayed_fsync` 增长 = 磁盘跟不上 = 延迟尖峰。** 这个指标比 iostat 更直接地反映了“Redis 视角的磁盘”。

### AOF 重写：解决“文件无限增长”

```text
AOF 记录的是命令，不是数据
INCR counter 100 次 → AOF 里有 100 条命令，实际数据只占 1 个字节

重写：遍历当前内存，生成"重建当前状态所需的最少命令"
INCR 100 次 → 重写成 SET counter 100
```

触发条件：

```conf
auto-aof-rewrite-percentage 100    # 相比上次重写后的大小，增长了 100% 就重写
auto-aof-rewrite-min-size 64mb     # 且文件至少 64MB
```

**重写期间的内存峰值**：

```text
峰值 = used_memory（主进程）
     + COW 复制页（fork 子进程遍历期间被修改的页）
     + aof_rewrite_buf（重写期间新的写命令要缓存起来，重写完成后追加）
```

**`aof_rewrite_buf` 是很多事故的元凶**：如果重写耗时 3 分钟，这 3 分钟内的所有写命令都要缓存在内存里。写入 QPS 高时，这个 buffer 能到几个 GB。

```bash
redis-cli info persistence | grep -E 'aof_rewrite_scheduled|aof_rewrite_in_progress|aof_last_write_status'
redis-cli info memory | grep -E 'used_memory|aof'
```

### fsync 与重写冲突

```conf
no-appendfsync-on-rewrite no      # 默认
```

这个配置的作用：**重写期间是否暂停 fsync**。

- `no`（默认）：重写期间继续 fsync。安全，但主线程可能因为“父进程 fsync 和子进程写盘抢同一块盘”被拖住
- `yes`：重写期间不 fsync。延迟好，但**重写期间的数据可能丢（最多整个重写时长）**

**选择**：延迟敏感且能接受极端情况下丢几分钟 → `yes`；不能丢 → `no` + 用 SSD。

## 4.3 混合持久化：4.0 之后的答案

```conf
aof-use-rdb-preamble yes      # 默认 yes（Redis 5.0+）
```

**混合持久化 = AOF 文件的前半部分是 RDB 格式，后半部分是 AOF 格式。**

```text
aof 文件结构（混合模式）
┌─────────────────────────────┐
│  RDB 格式（完整数据快照）      │  ← 重写时生成，加载极快
├─────────────────────────────┤
│  AOF 格式（重写期间的增量命令）│  ← 正常追加
└─────────────────────────────┘

加载流程：先按 RDB 加载（快），再按 AOF 回放增量（少）
```

**优点**：

```text
① 加载快：比纯 AOF 快 5–10 倍（实测 10GB 数据，纯 AOF 5 分钟 vs 混合 40 秒）
② 文件小：RDB 部分比等价的命令记录紧凑
③ 保留 everysec 的低丢失窗口
```

**代价**：AOF 文件不再是人可读的明文（前半段是二进制）。排查时看不到具体命令。

### 怎么判断当前用的是哪种

```bash
head -c 5 /var/lib/redis/appendonly.aof | xxd
# 00000000: 5245 4449                       REDI  → RDB 格式（混合持久化的前半段）
# 00000000: 2a32 0d0a                       *2..  → 纯 AOF 格式
```

```bash
redis-cli info persistence | grep -E 'aof_enabled|aof_rewrite|aof_use_rdb'
```

## 4.4 加载流程：重启时到底发生了什么

```text
启动
 │
 ├─ appendonly yes？
 │   ├─ 是 → 加载 appendonly.aof（有 .manifest 的话按 manifest）
 │   │      ├─ 前半段是 RDB → 按 RDB 加载
 │   │      └─ 后半段是 AOF → 逐条回放
 │   │      └─ 如果 AOF 尾部有损坏（aof-load-truncated）
 │   │              yes → 截断并警告（默认）
 │   │              no  → 拒绝启动
 │   │
 │   └─ 否 → 加载 dump.rdb
 │
 └─ 加载完成 → 开始服务
```

**这时候数据是最全的吗？不一定。**

```text
如果 AOF 存在但 RDB 更新（比如刚做过 BGSAVE，AOF 落后）
→ Redis 仍然按 AOF 加载（因为 appendonly yes 优先）
→ 丢掉了 RDB 里比 AOF 新的部分
```

**这个行为在事故恢复时非常危险**。如果 AOF 文件损坏且截断了一部分，而 RDB 是完整的，你需要手工决定加载哪个：

```bash
# 强制从 RDB 启动
redis-cli config set appendonly no      # 但这要在运行时改，重启后又会变

# 正确做法：改配置文件
sed -i 's/^appendonly yes/appendonly no/' /etc/redis/redis.conf
systemctl restart redis
# 数据恢复后，再打开 AOF，让它重写一份新的
redis-cli config set appendonly yes
```

## 4.5 持久化与主从的配合

**主从全量同步 = 主库做一次 BGSAVE，把 RDB 发给从库。**

```text
全量同步的内存峰值 = used_memory + COW + 发送缓冲区
```

`repl-backlog-size`（复制积压缓冲区）在增量同步时使用：

```conf
repl-backlog-size 256mb      # 默认 1mb，生产建议 64–512MB
```

**这个值决定了“从库断连多久内能增量同步”**：

```text
可容纳的断连时间 = repl-backlog-size / 写入速率

假设写入 20MB/s，backlog 256MB
→ 断连 12.8 秒内重连，能增量同步
→ 超过就要全量同步（BGSAVE + 传输 RDB，可能几分钟）
```

一个真实事故：某系统写入速率 50MB/s，`repl-backlog-size` 用默认 1MB，网络抖了 2 秒，从库重连时需要全量同步。当时主库 32GB，BGSAVE + 传输花了 **18 分钟**，期间从库不可用，读流量全压到主库，主库被打挂。

**`repl-backlog-size` 的计算公式**：

```conf
repl-backlog-size = 平均写入速率(MB/s) × 可容忍断连秒数 × 2
```

50MB/s × 60 秒 × 2 = 6GB。太大了？那说明该做分片了。

## 4.6 三种方案的对比与选择

| | 纯 RDB | 纯 AOF everysec | 混合持久化 |
|---|---|---|---|
| 丢数据窗口 | 最长 900 秒 | ≤ 1 秒 | **≤ 1 秒** |
| 文件大小 | 最小 | 最大 | 中 |
| 恢复速度 | **最快** | 最慢 | 快 |
| 运行时开销 | fork + COW | 持续写盘 | fork + 持续写盘 |
| 可读性 | 二进制 | 明文命令 | 前半二进制 |
| 磁盘 IO | 周期性 | 持续（每秒 fsync） | 持续 |
| 推荐场景 | 纯缓存，可丢 | 极少用 | **通用** |

### 落地配置

```conf
# 通用生产配置
appendonly yes
appendfsync everysec
aof-use-rdb-preamble yes
auto-aof-rewrite-percentage 100
auto-aof-rewrite-min-size 4gb

# 保留 RDB 作为二级备份（可选，但推荐）
save 900 1
save 300 10

# 集群/主从规模较大时
repl-backlog-size 256mb
repl-diskless-sync yes
repl-diskless-sync-delay 5
```

### `repl-diskless-sync` 的取舍

```conf
repl-diskless-sync yes       # 主库直接把 RDB 通过 socket 发给从库，不落盘
repl-diskless-sync-delay 5   # 等待 5 秒，让多个从库一起连上，一次 fork 服务全部
```

| | 磁盘模式 | 无盘模式 |
|---|---|---|
| 主库磁盘 | 需要一块临时空间 | **不需要** |
| 网络要求 | 低 | 高（RDB 直接过网络） |
| 多个从库 | 各读一次磁盘 | 一次 fork 广播给所有从库 |
| 适合 | 磁盘快 | 磁盘慢、从库多 |

::: warn 小心踩坑
**`repl-diskless-sync-delay 5` 意味着从库要等 5 秒才开始同步。** 这在“从库故障后快速恢复”的场景下是 5 秒的服务抖动。如果从库数量少（1–2 个），把这个值调到 0 更好。
:::

## 4.7 持久化故障排查

### 症状一：`MISCONF Redis is configured to save RDB snapshots...`

```bash
redis-cli info persistence | grep rdb_last_bgsave_status
# rdb_last_bgsave_status:err

# 原因：BGSAVE 失败（磁盘满、权限、fork 失败）
redis-cli config get dir
# 检查 dir 是否可写、是否有空间

df -h /var/lib/redis
ls -la /var/lib/redis/dump.rdb
```

**这个错误会让所有写命令被拒绝**（这是 Redis 的保护机制：既然不能持久化，就不该接受写）。应急开关：

```bash
redis-cli config set stop-writes-on-bgsave-error no    # 临时绕过，很快改回来
```

### 症状二：AOF 加载失败，Redis 起不来

```bash
# 日志里
# Bad file format reading the append only file: make a backup of your AOF file...
# or use ./redis-check-aof --fix <filename>

redis-check-aof --fix /var/lib/redis/appendonly.aof
# 会告诉你损坏位置，并询问是否截断
```

**先备份再修**：

```bash
cp /var/lib/redis/appendonly.aof /tmp/aof.bak.$(date +%s)
redis-check-aof --fix /var/lib/redis/appendonly.aof
```

### 症状三：`rdb_last_cow_size` 巨大

```bash
redis-cli info persistence | grep rdb_last_cow_size
# rdb_last_cow_size:8589934592      ← 8GB 的 COW
```

**`cow_size / used_memory` 超过 50% 说明 BGSAVE 期间几乎所有页都被改了**——这时候需要：

1. 关 THP
2. 降低 `save` 频率（减少 BGSAVE 次数）
3. 扩容（让 COW 占比下降）

### 症状四：磁盘 IO 一直高但看不出是谁

```bash
# 看 AOF 写入速率
redis-cli info persistence | grep -E 'aof_current_size|aof_base_size'
# 两次采样算增量

# 看 fsync 情况
cat /proc/$(pgrep -o redis-server)/io
# write_bytes / fsync 次数

# 用 iotop 看
iotop -oPa -d 1
```

## 4.8 备份策略：持久化不等于备份

**这是最容易混淆的一点**：Redis 的 RDB/AOF 是“运行时持久化”，不是“备份”。

```text
持久化解决的问题：进程崩溃/重启后数据还在
备份解决的问题：数据被改坏了/删了，能不能回到昨天

如果误执行了 FLUSHALL：
  持久化：AOF 里会记录 FLUSHALL，RDB 下次快照就是空的
  → 数据全丢
  备份：昨天的备份还在
  → 能恢复到昨天
```

### 一个可用的 Redis 备份方案

```bash
#!/bin/bash
# /usr/local/bin/redis-backup.sh
set -euo pipefail

DEST=/backup/redis/$(date +%Y%m%d_%H%M%S)
mkdir -p "$DEST"
HOST=${REDIS_HOST:-127.0.0.1}
PORT=${REDIS_PORT:-6379}

# 1. 在从库上触发 BGSAVE（绝不从主库触发）
redis-cli -h "$HOST" -p "$PORT" bgsave

# 2. 等待完成
while [ "$(redis-cli -h "$HOST" -p "$PORT" info persistence | grep rdb_bgsave_in_progress | cut -d: -f2 | tr -d '\r')" != "0" ]; do
  sleep 1
done

# 3. 校验状态
STATUS=$(redis-cli -h "$HOST" -p "$PORT" info persistence | grep rdb_last_bgsave_status | cut -d: -f2 | tr -d '\r')
if [ "$STATUS" != "ok" ]; then
  echo "BGSAVE failed" >&2
  exit 1
fi

# 4. 复制 RDB（用 rdb 的 rdbtools 或直接 cp）
DIR=$(redis-cli -h "$HOST" -p "$PORT" config get dir | tail -1)
cp "$DIR/dump.rdb" "$DEST/dump.rdb"

# 5. 校验文件完整性
redis-check-rdb "$DEST/dump.rdb"

# 6. 记录元信息
{
  echo "host=$HOST port=$PORT"
  echo "time=$(date -Iseconds)"
  echo "dbsize=$(redis-cli -h "$HOST" -p "$PORT" dbsize)"
  echo "size=$(stat -c%s "$DEST/dump.rdb")"
} > "$DEST/meta.txt"

# 7. 保留 14 天
find /backup/redis -maxdepth 1 -type d -mtime +14 -exec rm -rf {} +

echo "backup ok: $DEST"
```

**关键要求**：

1. **从从库备份**，不在主库触发 BGSAVE
2. **校验 `rdb_last_bgsave_status`**，不能只看文件存在
3. **`redis-check-rdb` 验证**，损坏的备份比没有备份更危险
4. **记录 dbsize**，恢复时能对比

::: tip 一句话记住
**持久化救的是“进程”，备份救的是“人”。**
`FLUSHALL`、误改配置、逻辑 bug 写坏数据——这些持久化一个都救不了，只有备份能。
:::

::: warn 小心踩坑
- **THP 不关，fork 和 COW 都会失控**。这是 Redis 部署检查清单的第一项。
- **`aof_delayed_fsync > 0` 说明磁盘在拖慢主线程**，加 SSD 或换 `no-appendfsync-on-rewrite yes`。
- **`appendonly yes` 时启动优先加载 AOF**，RDB 里的新数据会被忽略。
- **`repl-backlog-size` 默认 1MB 太小**，一次网络抖动就可能触发全量同步。
- **AOF 损坏先备份再 `--fix`**，`--fix` 会截断文件且不可逆。
:::

::: note 补充说明
Redis 7.0 引入了 multi-part AOF（`appenddirname`），AOF 从单文件变成“base 文件 + incr 文件 + manifest”的目录结构。这个改动让重写不再需要 fork 后复制整个 AOF，也避免了单文件过大的问题。如果你的版本是 7.0+，备份时要把整个 `appendonlydir/` 目录一起备，别再只拷 `appendonly.aof`。
:::

::: do 动手试试
测一次真实的“fork 阻塞”：

```bash
# 1. 灌入足够数据（至少 4GB，否则看不出）
redis-cli debug populate 2000000 "value:0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"

# 2. 确认内存
redis-cli info memory | grep used_memory_human

# 3. 开一个终端持续测延迟
redis-cli --latency-history -i 1

# 4. 另一个终端反复触发 BGSAVE
for i in 1 2 3; do redis-cli bgsave; sleep 3; done

# 5. 观察延迟尖峰和 latest_fork_usec
redis-cli info stats | grep latest_fork_usec

# 6. 打开 THP 再测一次，对比差异
echo always > /sys/kernel/mm/transparent_hugepage/enabled    # 测试机专用！
```
:::
