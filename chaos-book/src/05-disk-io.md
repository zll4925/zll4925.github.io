<!-- part: 二、基础设施故障 -->
# 第 5 章　磁盘与 IO 故障

> 磁盘故障是“三级延迟放大器”：磁盘慢 10 倍，数据库慢 3 倍，应用慢 2 倍，用户感觉慢 1 倍（因为有缓存和超时兜底）。但如果放大到了临界点，就是雪崩。这一章讲怎么精确制造磁盘的四种故障。

## 5.1 磁盘的四种故障

```text
① 慢（最常见的软故障）
   延迟升高，但还能读写
   → 老化、RAID 重建、云盘 IOPS 用尽、网络存储抖动

② 满（最常见的硬故障）
   空间或 inode 用尽
   → 日志暴涨、临时文件、备份残留

③ 坏（少见的致命故障）
   读写报 EIO
   → 坏道、控制器故障、云盘到达寿命

④ 无（最脆弱的故障）
   设备消失
   → 云盘 detach、NFS 断连、iSCSI 会话丢失
```

## 5.2 慢：精确制造 IO 延迟

```bash
# ═══ 方法一：fio 制造竞争（最真实，也最容易控制）═══
# 目标：让 /var/lib/mysql 的 P99 延迟从 1ms 涨到 20ms

# ① 先测基线
fio --name=baseline --filename=/var/lib/mysql/fio-test \
    --size=1G --bs=16k --rw=randwrite --iodepth=16 --numjobs=2 \
    --time_based --runtime=30 --group_reporting
# 关注 clat 的 p99

# ② 背景压力（在另一个终端跑）
fio --name=chaos --filename=/var/lib/mysql/fio-chaos \
    --size=2G --bs=64k --rw=write --iodepth=32 --numjobs=8 \
    --time_based --runtime=300 --group_reporting

# ③ 再测业务视角
mysql -e "SET profiling=1; SELECT COUNT(*) FROM orders; SHOW PROFILES;"
```

```bash
# ═══ 方法二：用 dmsetup 制造"精确延迟"（不消耗真实 IO）═══
# 这是 chaos-mesh 底层用的方式，非常精确

# ① 创建一个 200MB 的 loop 设备
dd if=/dev/zero of=/tmp/chaos-disk.img bs=1M count=200
LOOP=$(losetup -f --show /tmp/chaos-disk.img)
echo "loop: $LOOP"

# ② 用 delay 目标包一层（读延迟 50ms，写延迟 200ms）
SECTORS=$(blockdev --getsz $LOOP)
dmsetup create chaos-delay --table "0 $SECTORS delay $LOOP 0 50 $LOOP 0 200"

# ③ 格式化并挂载
mkfs.ext4 /dev/mapper/chaos-delay
mkdir -p /mnt/chaos
mount /dev/mapper/chaos-delay /mnt/chaos

# ④ 测一下（应该能看到精确的延迟）
fio --name=t --filename=/mnt/chaos/f --size=10M --bs=4k \
    --rw=randread --iodepth=1 --runtime=10 --group_reporting
# clat 的 avg 应该约 50ms

# ⑤ 清理
umount /mnt/chaos
dmsetup remove chaos-delay
losetup -d $LOOP
rm -f /tmp/chaos-disk.img
```

```bash
# ═══ 方法三：用 dm-error / dm-flakey 制造更复杂的场景 ═══
# 只让 10% 的 IO 失败
dmsetup create chaos-flaky --table \
  "0 $SECTORS flakey $LOOP 0 3600 10"
#                                  ↑  ↑    ↑
#                              偏移  上 下     ↑ 失效持续
#                                 运行秒数   周期
# 含义：每 3600 秒里，前 10 秒的 IO 会失败

# 所有 IO 都失败（模拟"盘坏了"）
dmsetup create chaos-error --table "0 $SECTORS error"

# 只读（模拟"盘变只读"）
dmsetup create chaos-ro --table "0 $SECTORS linear $LOOP 0"
blockdev --setro /dev/mapper/chaos-ro
```

```bash
# ═══ 观测：判断是不是"慢" ═══
iostat -x 1 3
# Device  r/s    w/s   rkB/s   wkB/s  await  r_await w_await aqu-sz %util
# sda     120    340   1920    5440   18.4   12.1    22.3    6.2    98
#                                              ↑                ↑     ↑
#                                       读等待ms  队列长度      利用率

# 关键判读：
# await 高 + %util 100% → 磁盘饱和（真的被压满了）
# await 高 + %util 30%  → 磁盘自己慢（不只是压力问题）
# await 低 + %util 100% → 这是 SSD 的正常现象（并行度高）

# 更精细：看延迟的分位数（iostat 只有平均）
# 用 bpftrace 或者 ioping
ioping -c 20 -i 0.1 /var/lib/mysql
# min/avg/max/mdev = 0.12/2.4/18.2/4.1 ms
```

```promql
# Prometheus 的关键指标（node_exporter）
# ① 设备延迟（平均）
rate(node_disk_io_time_seconds_total[5m])

# ② 队列深度（饱和判断）
rate(node_disk_io_time_weighted_seconds_total[5m])

# ③ 更准的：用 node_exporter 的 diskstats
node_disk_read_time_seconds_total / node_disk_reads_completed_total
node_disk_write_time_seconds_total / node_disk_writes_completed_total

# ④ 判断"是压力还是慢"
# 如果 io_time 接近 1（100% util）→ 饱和
# 如果 io_time 低但延迟高 → 磁盘本身慢
```

::: warn 小心踩坑
- **`iostat` 的 `await` 是平均值**。一个 500ms 的尖峰在 100 次采样里只占 5ms 平均，完全看不出来。要看 P99 用 `ioping` 或 bpftrace。
- **`%util` 对 SSD/NVMe 没有意义**。SSD 可以并行处理几十个请求，`%util=100` 时还能继续压。要看 `aqu-sz`（队列深度）。
- **云盘的 IOPS 是有限额的**（比如 5000 IOPS）。超过就排队，延迟指数上升。这个限额在云控制台的“磁盘性能”里能看到，但很多人不知道。
- **`iostat` 第一行的数据是自启动以来的平均**，不是当前的。用 `iostat -x 1 3` 看后面几行。
:::

## 5.3 满：空间与 inode

```bash
# ═══ 制造空间耗尽（瞬间）═══
# fallocate 是瞬间分配（不写数据，只占元数据）
AVAIL=$(df --output=avail -B1 /var | tail -1)
fallocate -l $((AVAIL - 104857600)) /var/chaos-fill
df -h /var
# /dev/sda1  100G  100G  100M  100%  /

# ═══ 制造空间耗尽（真实写入，更慢但更接近真实）═══
dd if=/dev/zero of=/var/chaos-fill2 bs=1M status=progress

# ═══ 制造 inode 耗尽 ═══
df -i /var
# Filesystem  Inodes  IUsed  IFree IUse% 
# /dev/sda1  6.5M    1.2M   5.3M  19%

mkdir -p /var/chaos-inodes
cd /var/chaos-inodes
# 每个文件占 1 个 inode（空文件也占）
for i in $(seq 1 500000); do
  : > file_$i
  [ $((i % 50000)) -eq 0 ] && echo "created $i"
done
df -i /var
# IUse% 会涨到 100%

# 清理（inode 的清理比空间慢）
cd /
rm -rf /var/chaos-inodes
```

**空间耗尽时，操作系统会发生什么**：

```text
① ext4/xfs 会变成只读（保留 5% 给 root 的除外）
   错误："No space left on device" / "Read-only file system"

② 正在写的进程收到 ENOSPC
   → 日志写不进
   → 数据库无法提交
   → 容器无法启动（不能写 /var/lib/kubelet）

③ kubelet 检测到 DiskPressure
   → 开始驱逐 Pod
   → 但驱逐本身也要写 etcd（如果 etcd 也满了，就全挂）

④ 最坏情况：节点从"有压力"变成"完全不可用"
   → 因为它连日志都写不了，systemd 都可能起不来
```

```bash
# ═══ 排查：到底是空间还是 inode ═══
df -h          # 空间
df -i          # inode
# 如果 df -h 有空间但 df -i 满了 → inode 问题

# ═══ 找占空间最多的 ═══
du -sh /* 2>/dev/null | sort -rh | head
du -sh /var/* 2>/dev/null | sort -rh | head
du -sh /var/log/* 2>/dev/null | sort -rh | head

# ═══ 找"已删除但被占用"的文件（最常见的原因）═══
lsof +L1 | head -20
# 或者
lsof | grep deleted | awk '{sum+=$7} END {print sum/1024/1024" MB"}'

# 典型场景：
#   nginx 的日志被 rotate 了，但 nginx 还持有文件句柄
#   → rm 了但空间没释放
#   → 直到重启 nginx 才释放
#   解决：用 kill -USR1 让 nginx 重开日志文件
```

```bash
# ═══ 找 inode 最多的目录 ═══
# 慢但最准
find / -xdev -type f 2>/dev/null | sed 's|/[^/]*$||' | sort | uniq -c | sort -rn | head

# 快（只统计一层）
for d in /var/*; do
  echo "$(ls -A $d 2>/dev/null | wc -l) $d"
done | sort -rn | head

# 或者用 ncdu
ncdu -x /
```

## 5.4 坏：EIO 故障

```bash
# ═══ 用 dm-error 制造"读就报错" ═══
dd if=/dev/zero of=/tmp/bad.img bs=1M count=100
LOOP=$(losetup -f --show /tmp/bad.img)
SECTORS=$(blockdev --getsz $LOOP)
dmsetup create chaos-bad --table "0 $SECTORS error"

# 现在任何对 /dev/mapper/chaos-bad 的读写都会得到 EIO
dd if=/dev/mapper/chaos-bad of=/dev/null bs=4k count=1
# dd: error reading: Input/output error

# 清理
dmsetup remove chaos-bad
losetup -d $LOOP
```

```bash
# ═══ 模拟"部分扇区坏"（更真实）═══
# 用 flakey 让特定时间段的 IO 失败
dmsetup create chaos-partial --table \
  "0 $SECTORS flakey $LOOP 0 60 5"
# 每 60 秒里有 5 秒的 IO 会失败

# ═══ 观测 EIO 的影响 ═══
dmesg | grep -iE 'I/O error|blk_update_request|EXT4-fs error|XFS'
journalctl -k | grep -i 'i/o error'

# 文件系统层面的反应：
#   ext4 → 重挂为只读（默认行为）
#   xfs  → 关闭文件系统（shutdown）
#   然后所有 IO 都失败，应用全部报错
```

```text
EIO 的连锁反应（在数据库上最典型）：

① 数据库读到 EIO
   → InnoDB 检测到页损坏
   → 报 "Database page corruption" 或者直接 crash
   
② MySQL crash
   → 启动时做 crash recovery
   → 如果坏的是 redo log → 可能起不来
   → 如果坏的是数据页 → 可能丢数据
   
③ 如果主库挂，从库接管
   → 但如果坏的是共享存储（SAN），两个都挂

关键认知：EIO 不是"读不到"，是"读到但校验失败"。
  应用拿到的是 -EIO，它无法区分"磁盘坏了"还是"文件被删了"。
```

## 5.5 无：设备消失

```bash
# ═══ 方法一：loop 设备 detach ═══
losetup -d $LOOP
# 已经挂载的文件系统会变成"Stale file handle"
ls /mnt/chaos
# ls: cannot access '/mnt/chaos': Stale file handle

# 恢复
losetup /dev/loop0 /tmp/chaos-disk.img
mount /dev/mapper/chaos-delay /mnt/chaos
# 可能需要 fsck

# ═══ 方法二：NFS 断开 ═══
# 在服务端（NFS server）停掉服务
systemctl stop nfs-server
# 客户端会卡住（默认是 hard mount，会一直重试）
# 关键：卡住的进程连 kill -9 都杀不掉（在 D 状态）
ps -o pid,stat,wchan,cmd -C nginx
# STAT 显示 D（不可中断睡眠）

# 恢复
systemctl start nfs-server

# ═══ 方法三：云盘 detach（云环境）═══
# aws ec2 detach-volume --volume-id vol-xxx --instance-id i-xxx --force
# 或者用云控制台
```

```text
设备消失的三种表现：

① 立刻失败（本地盘被拔）
   → 应用收到 EIO，快速失败
   → 影响面清楚

② 挂住（NFS / iSCSI 断连）
   → 进程进入 D 状态（不可中断睡眠）
   → kill -9 无效
   → 进程数会越积越多，最终耗尽 PID
   → 这是最危险的：系统看起来"活着"但什么都不能做

③ 数据仍在但不可访问（云盘短暂脱机）
   → 恢复后一切正常，但期间的所有写入都失败了
   → 数据一致性问题
```

```bash
# ═══ 排查 D 状态进程 ═══
ps -eo pid,stat,wchan:30,cmd | awk '$2 ~ /D/'
# 输出示例：
# 1234  D    nfs_wait_on_request  [nginx]

# 多少个 D 状态进程？
ps -eo stat | grep -c '^D'

# 如果 > 10，系统基本已经不能正常工作了

# ═══ 缓解（不能彻底解决）═══
# 1. 用 soft mount + 短超时
mount -t nfs -o soft,timeo=30,retrans=3 nfs:/export /mnt

# 2. 但 soft mount 有数据风险（可能丢写）
# 推荐：hard mount + 短一点的 timeo
mount -t nfs -o hard,timeo=50,retrans=2 nfs:/export /mnt
# timeo 单位是 0.1 秒，50 = 5 秒
```

::: warn 小心踩坑
- **NFS 的默认 mount 参数是问题的根源**。默认 `hard,intr` 且 `timeo=600`（60 秒），意味着一次挂起要等 60 秒重试，且进程不可杀。
- **`df` 卡住就是有挂载点不可达**。`df -h` 挂住时，用 `mount` 看有哪些挂载，逐个排查。
- **云盘 detach 后重新 attach，路径可能变了**（`/dev/nvme1n1` 变成 `/dev/nvme2n1`）。用 UUID 挂载。
- **不要用 `rm -rf` 清 inode 耗尽的目录**。会因为需要遍历大量文件而非常慢，而且可能因为 inode 耗尽连目录操作都失败。用 `find -delete` 分批。
:::

## 5.6 磁盘实验的设计要点

```yaml
# 一个完整的磁盘实验定义
experiment: disk-latency-impact
target: mysql-master (1 个实例)

injection:
  type: disk_delay
  device: /dev/nvme0n1         # 数据盘
  read_delay: 20ms
  write_delay: 50ms
  duration: 120s

steady_state:
  primary:
    - order_create_success_rate >= 0.995
    - order_create_p99 <= 0.5
  secondary:
    - mysql_slow_queries_rate
    - mysql_innodb_row_lock_waits
    - app_thread_pool_active

expected_failure_mode:
  # 预期（假设）：延迟升高但成功率不变
  # 如果真的发生，会看到：
  - mysql 的 InnoDB 日志写盘变慢
  - 事务提交延迟升高
  - 如果 >50ms，可能出现锁等待超时
  - 应用侧的连接池被占满（因为事务时间长）

abort_conditions:
  - order_create_success_rate < 0.98
  - mysql_connection_usage > 0.9
  - 持续 30 秒
```

```text
磁盘实验的"三个不要"：

① 不要在数据盘上做"满"的实验
   → 数据库写满 = 直接挂，恢复要几个小时
   → 用独立的测试盘

② 不要在"只有一块盘"的系统上做延迟实验
   → 延迟会同时影响操作系统、日志、应用
   → 无法归因

③ 不要做"设备消失"的实验（除非是云上的临时盘）
   → 恢复需要 fsck，可能失败
   → 数据风险不可接受
```

## 5.7 一个真实的磁盘故障链

```text
背景：某日志平台，ES 集群 6 个数据节点。
      每节点 2TB SSD。

实验：给其中一个节点注入 30ms 的写延迟（模拟 SSD 老化）
      假设：这个节点的写入变慢，但集群自动均衡，整体吞吐下降 < 10%

结果：整体写入吞吐下降 65%，且 30 分钟后出现大量写入失败。

定位过程：
① 那个节点的写入确实慢了 30 倍
② 但问题不在"慢"，在"慢导致的连锁"：
   - ES 的写入是"分片"级别，某个分片的主分片在这个节点上
   - 该分片的写入阻塞 → 客户端重试 → 其他节点也收到重试
   - 重试导致其他节点的写入放大 3 倍
   - 其他节点也开始排队
③ 更严重的一块：
   ES 的写线程池队列满了（默认 200）
   → 返回 429 拒绝
   → 客户端（Logstash）重试
   → 重试的打到了其他节点
   → 多米诺

真正的问题：
  ① ES 的分片分配策略不看节点健康度，只看容量
  ② 客户端没有"指数退避"，是立即重试
  ③ 没有"写入失败的降级"（比如先落本地文件）

改进：
  ① 给慢节点加 `cluster.routing.allocation.exclude` 排除
  ② 客户端重试改成指数退避
  ③ 加"写入队列水位"的告警

二次实验：
  同样的 30ms 延迟
  整体吞吐下降 8%（符合预期）
```

::: tip 一句话记住
磁盘故障的四个类型要分开测：**慢、满、坏、无**。
其中"慢"最能暴露设计问题（因为不报错，只是变慢），"无"最能暴露系统加固问题（D 状态进程）。
做实验时优先测"慢"——它是最常见、最温和、也最能学到东西的。
:::

::: note 补充说明
`dmsetup` 的 table 格式是 `start_sector num_sectors target_type target_args`。`delay` 目标的两个参数是"读延迟 写延迟"（单位毫秒）。`flakey` 的参数是 `up_interval down_interval [num_features] [feature_args]`，意思是"每 up_interval 秒里，down_interval 秒的 IO 会失败"。这些参数在 `Documentation/admin-guide/device-mapper/` 里有完整说明，值得读一遍——chaos-mesh 的 IOChaos 就是包装了这一层。
:::

::: do 动手试试
```bash
# 1. 测你现在的磁盘真实延迟分布（比 iostat 准）
ioping -c 50 -i 0.05 /var/lib/mysql 2>/dev/null || ioping -c 50 -i 0.05 .
# 关注 max 和 mdev（波动）

# 2. 检查 inode 水位
df -i | awk 'NR==1 || $5+0 > 50 {print}'
# 超过 50% 的行会显示出来

# 3. 找已删除但被占用的文件（最常见的"空间不见了"原因）
lsof +L1 2>/dev/null | head -10

# 4. 检查是否有云盘 IOPS 限额（云环境）
# 不同云的命令不同，一般是看控制台的磁盘性能面板
# 或者用云 CLI 查

# 5. 做一次"小规模满盘"实验（测试盘！）
mkdir -p /tmp/disk-test
mount -t tmpfs -o size=50M tmpfs /tmp/disk-test
df -h /tmp/disk-test
dd if=/dev/zero of=/tmp/disk-test/fill bs=1M 2>&1 | tail -2
# dd: error writing '/tmp/disk-test/fill': No space left on device
ls -lh /tmp/disk-test/
umount /tmp/disk-test
```
:::
