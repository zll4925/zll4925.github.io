# 第 2 章　IO 栈与性能诊断

上一章讲介质，这一章讲"从应用到介质之间的那几层"。**绝大多数"磁盘慢"的问题，根因不在盘上，而在中间这几层。**

## 2.1 IO 栈的五层

```text
应用（fio / mysql / nginx）
   ↓ read()/write()/pread()
VFS（虚拟文件系统）—— 统一的接口抽象
   ↓
页缓存（Page Cache）—— 读缓存 + 写缓冲
   ↓
具体文件系统（ext4 / xfs / btrfs）
   ↓
块设备层：bio → request → 调度器（none / mq-deadline / bfq）
   ↓
设备驱动 / 多队列（blk-mq）
   ↓
硬件（RAID 卡 / NVMe / HDD）
```

**每一层都可以"骗"你**：

| 层 | 谎言 | 验证方式 |
|---|---|---|
| 页缓存 | 写返回成功 ≠ 已落盘 | `fsync` 后测，或用 `O_DIRECT` |
| 文件系统 | 文件大小 ≠ 占用空间 | `du` vs `ls -l` |
| 块层 | 队列已满但没报错 | `iostat` 的 `aqu-sz` |
| RAID 卡缓存 | "写完毕"其实是写进缓存 | BBU 状态、`WriteBack` 策略 |
| 云盘 | 标称 IOPS 是"峰值"不是"持续" | 压测持续 1 小时以上 |

## 2.2 四个必须会的工具

### iostat：第一眼判断

```bash
iostat -xz 1
```

关键列逐一看：

| 列 | 含义 | 怎么用 |
|---|---|---|
| `r/s`、`w/s` | 每秒读写次数 | 判断是读多还是写多 |
| `rkB/s`、`wkB/s` | 吞吐 | 算平均 IO 大小 |
| `r_await`、`w_await` | 平均延迟（ms） | **最重要**，SSD 应 < 1ms |
| `aqu-sz` | 平均队列长度 | > 2 说明在排队 |
| `%util` | 设备繁忙比例 | SSD 上不准确 |
| `rareq-sz`、`wareq-sz` | 平均请求大小 | 判断是 4K 随机还是 1M 顺序 |

**一个判断口诀：**

```text
await 高 + aqu-sz 高 → 盘本身慢或队列拥堵
await 高 + aqu-sz 低 → 单次 IO 就慢（网络存储、坏道）
IOPS 高 + await 低  → 正常工作
IOPS 低 + await 低  → 没有负载，不是问题
```

### iotop：谁在 IO

```bash
iotop -oPa          # 只看有 IO 的进程，累计模式
```

注意 `-o` 表示"只显示有 IO 的"，`-P` 显示进程而不是线程，`-a` 累计。**不带 `-o` 会让满屏的 0 掩盖真正的问题进程。**

### pidstat / ioping：定位到具体进程与延迟

```bash
pidstat -d 1 5       # 每个进程的读写 KB/s
ioping -c 10 /data   # 单独测这个目录的 IO 延迟（毫秒级）
```

`ioping` 是排查"到底是不是盘的问题"的利器：**它绕过文件系统缓存，直接测设备延迟**。

### blktrace：看到块层的真相

```bash
blktrace -d /dev/sdb -o - | blkparse -i -
```

能看到每个 IO 的 `Q`（入队）、`G`（合并）、`I`（插入调度）、`D`（下发）、`C`（完成）时间戳，从而判断**时间花在排队还是设备**。

## 2.3 三种 IO 模式的效果对比

| 模式 | 写路径 | 延迟 | 适用 |
|---|---|---|---|
| **Buffered write** | 写页缓存即返回 | 微秒级 | 日志、临时文件 |
| **fsync write** | 写页缓存 + 刷盘后返回 | 毫秒级 | 数据库提交 |
| **O_DIRECT** | 绕过页缓存，直接到设备 | 设备延迟 | 数据库（InnoDB） |

**为什么数据库要用 O_DIRECT？**

```text
用 Buffered + fsync：
  数据先写页缓存（内核管），再由内核刷到盘
  问题：MySQL 的 Buffer Pool 和 OS 的 Page Cache 各存一份，双份内存
       + 内核刷盘时机不可控 → 崩溃时可能丢

用 O_DIRECT：
  数据直接到盘，内核不缓存
  MySQL 的 Buffer Pool 是唯一缓存 → 内存利用率高、行为可预测
```

实测差距（InnoDB 在 1TB 库上）：`O_DIRECT` 相比 `fsync` 模式，内存占用减少约 40%，且预防了"双重缓存导致的脏页堆积"。

## 2.4 队列深度：一个被忽略的参数

```bash
cat /sys/block/nvme0n1/queue/nr_requests       # 队列深度
cat /sys/block/nvme0n1/queue/scheduler         # 调度器
cat /sys/block/nvme0n1/queue/rotational        # 1=HDD 0=SSD
```

| 盘类型 | 推荐调度器 | 队列深度 |
|---|---|---|
| NVMe SSD | `none`（mq-deadline 也可） | 1024+ |
| SATA SSD | `mq-deadline` | 256 |
| HDD | `mq-deadline` 或 `bfq` | 64～256 |

**SSD 上设成 `bfq`（为 HDD 设计的调度器）会显著降低性能**，因为它会尝试"排序以减少寻道"，而 SSD 根本不需要。

## 2.5 IO 隔离：别让备份拖垮业务

```bash
# 方法一：cgroup v2 限制进程 IO
systemd-run --scope -p IOReadBandwidthMax="/dev/sdb 100M" \
            -p IOWriteBandwidthMax="/dev/sdb 50M" \
            /usr/bin/rsync -a /data /backup

# 方法二：ionice（老方式，仅 CFQ/BFQ 有效）
ionice -c2 -n7 -p $(pgrep -f backup)

# 方法三：fio 测试时用 --rate_iops 限速
fio --rate_iops=1000 ...
```

**一个真实的数字**：某数据库服务器做全量备份时，业务 P99 从 12ms 涨到 320ms。加上 `IOReadBandwidthMax=80M` 后，P99 回到 45ms，备份时间从 40 分钟延长到 95 分钟。**这个交换几乎永远是值得的。**

## 2.6 一个完整的诊断流程

```text
1. 全局：iostat -xz 1，看哪块盘异常
      ↓ 延迟高？
2. 定位进程：iotop -oPa，看是哪个进程
      ↓ 是业务进程？
3. 看模式：pidstat -d，看读还是写、块大小
      ↓ 4K 随机写？
4. 看设备：ioping 测延迟，排除设备本身
      ↓ 设备正常？
5. 看队列：aqu-sz、nr_requests，是否排队
      ↓ 队列不满但慢？
6. 看文件系统：df -i（inode）、dmesg（错误）、
   mount 参数（noatime、barrier）
```

每一层都能给出一个明确的"是/否"，而不是"再观察一下"。

## 2.7 一个常见的误判

某团队看到 `iostat` 里某块盘 `%util = 100%`，结论"盘打满了，要扩容"。加盘之后依然 100%。

实际情况是：**这块盘是软件 RAID1 的成员盘，内核报告的是 RAID 层的队列，而 RAID 重建正在进行**。重建期间所有写都要同时写两份，IO 翻倍。

**教训：先看 `dmesg | grep -i raid` 和 `/proc/mdstat`，确认没有后台任务在抢 IO。**

```bash
cat /proc/mdstat           # 看 RAID 是否在 resync / recovery
dmesg | tail -50           # 看是否有 IO 错误、超时
```

::: tip 一句话记住
**"磁盘慢"这三个字，90% 的答案在应用、页缓存、调度器、RAID 重建这四层里，不在磁盘本身。**
:::

## 2.8 这一章要记住的四件事

1. `await` 比 `%util` 可靠，`aqu-sz` 告诉你是否在排队。
2. 数据库用 `O_DIRECT` 避免双重缓存，日志盘要独立。
3. SSD 上不要用 `bfq` 调度器。
4. 排查 IO 问题必须排除"RAID 重建 / 后台任务"在抢 IO。
