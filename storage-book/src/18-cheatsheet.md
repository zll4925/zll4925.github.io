# 第 18 章　速查表

## 18.1 快速判断表

| 现象 | 第一检查 | 命令 |
|---|---|---|
| 写不进去，df 有空间 | inode | `df -i` |
| df 与 du 差很多 | 已删除未释放 | `lsof +L1` |
| IO 慢 | 延迟与队列 | `iostat -xz 1` |
| 谁在 IO | 进程 | `iotop -oPa` |
| 设备本身慢 | 设备延迟 | `ioping -c 10 /data` |
| 盘要坏 | SMART | `smartctl -a /dev/sdX` |
| RAID 状态 | mdstat | `cat /proc/mdstat` |
| RAID 卡 | 缓存/BBU | `storcli /c0 show all` |
| 文件系统损坏 | 只读检查 | `e2fsck -fn` / `xfs_repair -n` |
| NFS 卡死 | retrans | `nfsstat -c` |
| 云盘扩容没生效 | 分区 | `growpart` + `pvresize` |

## 18.2 容量换算

```text
厂商 1TB = 1000GB = 1000×1000×1000×1000 字节
系统显示 = 931GiB（标为 "931G"）
差值 ≈ 7%

实际需要容量 =
  数据量 × 1.05（块填充）× 1.2（冗余）
         × 副本数 × 1.3（快照+写放大）× 1.2（安全水位）

例：10TB 数据，2 副本 → 约 39TB
```

## 18.3 容量预警

```promql
# 按剩余天数预警（6 小时增量外推 4 天）
predict_linear(node_filesystem_avail_bytes{mountpoint="/data"}[6h], 4*86400) < 0

# inode 使用率
node_filesystem_files_free{fstype!="tmpfs"} / node_filesystem_files{fstype!="tmpfs"} < 0.1
```

## 18.4 RAID 选择

| 场景 | 级别 | 备注 |
|---|---|---|
| 数据库 OLTP | RAID 10 | 随机写敏感 |
| 日志盘 | RAID 1 | 顺序写 |
| 文件服务器 | RAID 6 | 容量优先 |
| 大数据 | RAID 0 / JBOD | 靠上层副本 |
| 备份 | RAID 6 | 大容量 |

```text
写惩罚：RAID5 = 4，RAID6 = 6
规则：总容量 > 12TB 慎用 RAID 5
```

## 18.5 LVM 三段式

```bash
lvextend -l +100%FREE /dev/vg/lv_data && \
  xfs_growfs /data            # xfs 用挂载点
  # resize2fs /dev/vg/lv_data  # ext4 用设备

# 缩容（仅 ext4，且必须先缩文件系统）
umount /data && e2fsck -f /dev/vg/lv_data && \
resize2fs /dev/vg/lv_data 800G && lvreduce -L 800G /dev/vg/lv_data
```

## 18.6 IO 栈排障顺序

```text
1. iostat -xz 1          → 哪块盘、延迟多少
2. iotop -oPa            → 哪个进程
3. pidstat -d 1          → 读写比例、块大小
4. ioping -c 10 <path>   → 排除设备本身
5. dmesg | tail          → 有无 IO 错误、RAID 重建
6. blktrace              → 时间花在排队还是设备
```

## 18.7 文件系统选择

| | ext4 | xfs |
|---|---|---|
| 小文件 | 好 | 一般 |
| 大文件 | 好 | 更好 |
| inode | 固定 | 动态 |
| 缩容 | 支持 | 不支持 |
| 崩溃恢复 | 慢 | 快 |
| 默认 | Ubuntu | RHEL |

## 18.8 挂载参数

```text
通用：  defaults,noatime,nodiratime
SSD：   + discard（或 fstrim.timer）
数据库：+ noatime,nobarrier（有 BBU 时）
NFS：   vers=4.2,hard,timeo=600,retrans=3,rsize=1M,wsize=1M,nconnect=8,_netdev
数据盘：fstab 最后一列设 0（不自动 fsck）
```

## 18.9 每月巡检清单

```bash
# 1. 容量趋势
df -h; df -i

# 2. 磁盘健康
for d in /dev/sd?; do smartctl -H -A $d | grep -E "overall|Reallocated|Pending"; done

# 3. RAID
cat /proc/mdstat; storcli /c0 /vall show 2>/dev/null

# 4. 已删除未释放
lsof +L1 2>/dev/null | awk '$7>1073741824'

# 5. 最大的 20 个文件
find /data -xdev -type f -size +1G -printf '%s %p\n' | sort -rn | head -20

# 6. 快照/薄池
lvs -o lv_name,lv_size,data_percent
# ceph df / ceph osd df（若使用 Ceph）
```

## 18.10 关键保险

```bash
# 1. 定时 fstrim（SSD）
systemctl enable --now fstrim.timer

# 2. 数据盘不在启动时自动 fsck
/dev/sdb1  /data  xfs  defaults,noatime  0 0
#                                        ↑ 0

# 3. 日志轮转监控
# 单个日志文件 > 2GB 告警

# 4. 快照生命周期（云上）
# 自动清理 > 30 天的快照
```

## 18.11 五分钟定位一个"磁盘慢"

```bash
# 一条命令看完关键指标
iostat -xz 1 3 | awk 'NR<=3 || $1 ~ /^(sd|nvme|vd)/'

# 判断口诀
#   await 高 + aqu-sz 高  → 打满，拆负载或限速
#   await 高 + aqu-sz 低  → 单次慢，查坏道/网络存储
#   IOPS 低 + await 低    → 没负载，问题不在存储
```

## 18.12 关键命令速记

```bash
df -h / df -i / du -h --max-depth=1 / find -xdev -size +1G
lsblk -f / blkid / mount / findmnt
iostat -xz / iotop -oPa / pidstat -d / ioping / fio
smartctl -a / badblocks -nsv
e2fsck -fn / xfs_repair -n / ddrescue
lvextend / lvreduce / pvmove / vgcreate / lvs
mdadm --detail / cat /proc/mdstat
nfsstat / showmount / exportfs
rbd / ceph -s / ceph health detail
kubectl get pv,pvc / volumeattachment
```
