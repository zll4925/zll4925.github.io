<!-- part: 第六部分 · 生产化：性能、故障与云原生 -->
# 第 15 章　存储性能调优：把每一层都调对

存储调优的难点不在"知道参数"，而在"知道调哪个参数有用"。这一章按层给出优先级，从收益最大、风险最小的开始。

## 15.1 调优的优先级

```text
① 架构（拆分、分层、缓存）        ← 收益最大
② 文件系统参数（noatime、块大小）  ← 收益大，风险小
③ 应用 IO 模式（批量、异步）       ← 收益大，需改代码
④ 内核参数（队列、预读）           ← 收益中
⑤ 硬件（换盘、加卡）               ← 收益大但成本高
```

**很多人的顺序是倒着来的**：先买硬件，再调内核，最后才看架构。

## 15.2 文件系统层

| 参数 | 默认 | 建议 | 效果 |
|---|---|---|---|
| `noatime` | 关闭 | **开启** | 减少 5～15% 写 IO |
| `commit=600`（ext4） | 5 秒 | 数据库盘可设 600（配合 barrier） | 减少 fsync 次数 |
| `nobarrier`（ext4） | 有 barrier | 有 BBU 时可关 | 提升写性能 |
| `allocsize`（xfs） | 4K | 大文件可设 1M | 减少碎片 |
| 块大小 | 4K | 顺序大文件可用 64K+ | 提升吞吐 |

**最值得做的只有一个：`noatime`。** 它几乎无风险，且在很多场景下能减少 10% 以上的写。

## 15.3 内核层

```bash
# 预读大小（对顺序读有影响）
cat /sys/block/sda/queue/read_ahead_kb     # 默认 128
echo 4096 > /sys/block/sda/queue/read_ahead_kb

# 队列深度
echo 1024 > /sys/block/nvme0n1/queue/nr_requests

# 脏页比例（写多的场景）
sysctl vm.dirty_ratio=10            # 默认 20，降低可减少突发写入
sysctl vm.dirty_background_ratio=5
sysctl vm.dirty_expire_centisecs=3000
sysctl vm.swappiness=1              # 数据库机器应该很低
```

| 参数 | 调大的效果 | 风险 |
|---|---|---|
| `read_ahead_kb` | 顺序读更快 | 随机读浪费 IO |
| `nr_requests` | 并发更高 | 延迟增加 |
| `dirty_ratio` | 减少写抖动 | 太低会频繁刷盘 |
| `swappiness` | 减少换出 | 内存不足时 OOM |

**`vm.swappiness=1` 是数据库机器的标配。** 默认值 60 会让内核在内存压力下换出页缓存，导致数据库延迟暴涨。

## 15.4 应用层：最能改变结果的一层

| 模式 | 改善 | 怎么改 |
|---|---|---|
| 小 IO 合并成大批量 | 吞吐 5～10 倍 | 批量写、缓冲 |
| 同步改异步 | 延迟 ↓ | 异步刷盘、组提交 |
| 随机改顺序 | HDD 上 10 倍 | 日志结构化（LSM）、追加写 |
| 减少 fsync | 显著 | 组提交（MySQL 的 `binlog_group_commit_sync_delay`） |
| 加缓存 | 显著 | Buffer Pool、Page Cache |

一个具体例子（MySQL 的组提交）：

```ini
# 原来每次提交都要 fsync 两次（redo + binlog）
# 开启组提交：延迟一点，把多个事务的 fsync 合并
binlog_group_commit_sync_delay = 1000       # 微秒
binlog_group_commit_sync_no_delay_count = 10

效果：800 QPS 的写入场景，fsync 次数从 1600/s 降到 200/s
```

## 15.5 一个完整的压测方法

不要"感觉快了"，要"测出来"。

```bash
# 1. 顺序写测试（模拟日志）
fio --name=seqwrite --filename=/data/test --size=4G --bs=1M \
    --rw=write --iodepth=32 --ioengine=libaio --direct=1

# 2. 随机读测试（模拟数据库读）
fio --name=randread --filename=/data/test --size=4G --bs=4k \
    --rw=randread --iodepth=64 --ioengine=libaio --direct=1 \
    --numjobs=4 --runtime=60

# 3. 混合读写（模拟 OLTP）
fio --name=mixed --filename=/data/test --size=4G --bs=8k \
    --rw=randrw --rwmixread=70 --iodepth=32 --ioengine=libaio --direct=1

# 4. 延迟测试
fio --name=lat --filename=/data/test --size=1G --bs=4k \
    --rw=randread --iodepth=1 --ioengine=libaio --direct=1
```

**看四个数字：IOPS、带宽（MB/s）、平均延迟、P99 延迟。**

`iodepth=1` 测出来的是"单次 IO 延迟"，这才是应用真实感受到的（如果应用不是并发的话）。

## 15.6 一个调优前后的真实对比

某 Symfony 应用（PHP）部署在 NFS 上，页面加载 3.2 秒。

| 项 | 调优前 | 调优后 | 改动 |
|---|---|---|---|
| 框架文件读取 | NFS（每次 stat + read） | 本地 SSD + OPcache | 移到本地 |
| 上传目录 | NFS | 对象存储 | 改存储方式 |
| 日志 | 同步写 NFS | 异步写本地 + 定期同步 | 改模式 |
| `realpath_cache` | 默认 | `realpath_cache_size=4096k` | 参数 |
| 页面加载 | **3.2s** | **0.4s** | — |

**最大的收益来自"把代码放本地"，而不是"调 NFS 参数"。**

## 15.7 调优的三个反模式

| 反模式 | 表现 | 问题 |
|---|---|---|
| 只看吞吐不看延迟 | 带宽跑满但用户抱怨慢 | 队列深度过高 |
| 一次性调多个参数 | 不知道哪个起作用 | 无法归因 |
| 在生产上直接调 | 出问题难回滚 | 应先压测环境验证 |

**正确做法：一次只改一个，改完压测，记录结果。**

::: tip 一句话记住
**存储调优的顺序是：先改架构，再改参数，最后换硬件。** 反过来做，钱花了，问题还在。
:::

## 15.8 这一章要记住的四件事

1. `noatime` 是性价比最高的一个参数。
2. 数据库机器 `vm.swappiness=1`。
3. 应用层的 IO 模式（批量、异步、顺序）比内核参数影响更大。
4. 压测要看 P99 延迟，不只看 IOPS 和带宽。
