# 第 5 章　文件系统故障与修复

文件系统一旦损坏，处理方式直接决定"丢 1 个文件"还是"丢整个分区"。这一章讲清楚损坏的类型、`fsck` 的真实风险，以及怎么把损失控制到最小。

## 5.1 三种损坏

| 类型 | 原因 | 表现 | 严重度 |
|---|---|---|---|
| **逻辑损坏** | 断电、崩溃、元数据未同步 | `fsck` 报孤儿 inode、目录项错乱 | 中 |
| **介质损坏** | 坏道、SSD 坏块 | 读报 `I/O error`、`dmesg` 有 `Medium Error` | 高 |
| **电磁/固件损坏** | 盘固件 bug、RAID 卡缓存丢失 | 整个文件系统不可挂载 | 极高 |

## 5.2 断电之后的第一步：什么都不做

```text
断电 / 崩溃
   ↓
重新上电后，系统可能：
   a) 自动 fsck 通过 → 正常
   b) 自动 fsck 失败 → 进入 emergency shell
   c) 挂载成功但有损坏 → 逐渐暴露问题
```

**关键原则：在确认情况之前，不要对数据盘做任何写操作。**

| 错误动作 | 后果 |
|---|---|
| 立刻 `fsck -y` | 可能把还能救的数据"修"没了 |
| 重建 RAID | 失去最后的恢复机会 |
| 原地修复并反复重启 | 每次挂载都可能加剧损坏 |

**正确第一步：如果是物理机，先把盘做成镜像。**

```bash
# 用 ddrescue 做镜像（比 dd 强，能跳过坏道继续读）
ddrescue -d -r3 /dev/sdb /mnt/backup/sdb.img /mnt/backup/sdb.log

# 之后所有操作都在镜像上做，原盘不再碰
losetup -f --show /mnt/backup/sdb.img
fsck /dev/loop0
```

## 5.3 fsck：什么情况下能用

| 文件系统 | fsck 工具 | 注意 |
|---|---|---|
| ext4 | `e2fsck` | 可在镜像上反复跑 |
| xfs | `xfs_repair` | 需要日志先重放，`-L` 清日志很危险 |
| btrfs | `btrfs check` | 默认只读，加 `--repair` 有风险 |

```bash
# ext4：只检查不修改
e2fsck -fn /dev/sdb1

# ext4：修复（会交互确认）
e2fsck -f /dev/sdb1

# xfs：先看日志
xfs_repair -n /dev/sdb1      # 只报告
xfs_repair /dev/sdb1         # 修复

# xfs：清空日志（最后手段，会丢未落盘事务）
xfs_repair -L /dev/sdb1
```

::: warn `xfs_repair -L` 是最危险的一个命令
`-L` 会**丢弃日志（log）**。日志里是"最近未落盘的元数据操作"，清掉它意味着这些操作全部丢失——文件可能变成空文件、目录可能丢失条目。

只有在"日志本身损坏，不清就完全无法挂载"时才用，而且必须**先做镜像**。
:::

## 5.4 挂载成只读：最安全的第一步

如果文件系统还能挂载，但读写有问题：

```bash
# 用只读 + 跳过日志恢复的方式挂
mount -o ro,noload /dev/sdb1 /mnt/rescue

# 然后立刻做全量备份（rsync 到另一块盘）
rsync -avh --progress /mnt/rescue/ /mnt/newdisk/
```

**`ro,noload` 的含义是"不重放日志，直接以只读方式呈现当前状态"**——这样既不修改盘，又能把能读的数据读出来。

## 5.5 坏道：`dmesg` 里的信号

```bash
dmesg -T | grep -iE "I/O error|Medium Error|Unrecovered|ata.*fail"
```

典型的坏道日志：

```text
[Mon Dec  1 03:12:44 2026] sd 0:0:0:0: [sdb] tag#0 FAILED Result: hostbyte=DID_OK driverbyte=DRIVER_SENSE
[  +0.000000] sd 0:0:0:0: [sdb] tag#0 Sense Key : Medium Error [current]
[  +0.000000] sd 0:0:0:0: [sdb] tag#0 Add. Sense: Unrecovered read error
[  +0.000000] blk_update_request: I/O error, dev sdb, sector 123456789
```

| 关键词 | 含义 |
|---|---|
| `Medium Error` | 介质错误，物理坏道 |
| `Unrecovered read error` | 读不出来，且无法纠正 |
| `read error, sector N` | 坏道位置 |

**能定位到扇区号，就能定位到哪个文件：**

```bash
# 用 debugfs 查某个块属于哪个 inode
debugfs -R "icheck <block>" /dev/sdb1
debugfs -R "ncheck <inode>" /dev/sdb1
```

## 5.6 RAID 降级后的修复顺序

这是一个非常容易出错的地方：

```text
RAID 降级（一块盘掉线）
   ↓
① 确认是哪块盘、什么原因（dmesg）
   ↓
② 先做备份（RAID 降级状态下数据仍可读，但性能差、且没有冗余了）
   ↓
③ 替换坏盘
   ↓
④ 重建（rebuild）
```

**第 ② 步绝不能跳过。** 重建期间要读取所有盘的全部扇区，如果另一块盘也有隐患，会在重建时暴露，导致整个阵列失效。

重建时间的估算：

```text
重建时间 = 阵列容量 / 重建速率

例：4 × 4TB RAID5，重建速率 80MB/s
   需要读 3 × 4TB = 12TB
   时间 = 12TB / 80MB/s ≈ 43 小时（约 2 天）

有大容量盘的 RAID5，重建经常要 1～3 天
```

## 5.7 一份紧急处置清单

```text
□ 立刻：停止对故障盘的写操作
□ 立刻：截图保留现场（dmesg、df、mount、smartctl）
□ 优先：如果可能，做镜像（ddrescue）
□ 其次：只读挂载，把数据拷出来
□ 判断：能读 → 先备数据；不能读 → 走数据恢复（第 14 章）
□ 修复：在镜像上 fsck，不在原盘
□ 记录：损坏类型、扇区、原因，供后续复盘
```

## 5.8 一个真实的教训

某公司的数据库服务器断电后，运维重启，系统自动进入 `fsck`，交互提示"是否修复"，因为没人值守，脚本自动回车了 200 次 `y`。

结果：`e2fsck` 把大量"孤儿 inode"重新挂回 `/lost+found`，但因为数据文件被 `fsck` 认为"元数据不一致"，部分页被清空。**数据库能启动，但若干张表数据缺失，且备份是 24 小时前的。**

**正确的做法是：数据库盘不应该在启动时自动 fsck。**

```bash
# /etc/fstab 的最后一列（pass，即 fsck 顺序）
/dev/sdb1  /data  xfs  defaults,noatime  0 0
#                                        ↑
#                              0 = 启动时不检查
```

系统盘可以设 `1` 或 `2`，数据盘设 `0`，**由人来决定什么时候 fsck、要不要先备份。**

::: tip 一句话记住
**文件系统故障处置的第一原则：先保数据，再修文件系统。** 修坏了还有镜像，没镜像就是终审判决。
:::

## 5.9 这一章要记住的四件事

1. 断电之后第一件事是"做镜像"，不是 fsck。
2. `xfs_repair -L` 会丢日志，必须在镜像上操作。
3. `ro,noload` 挂载是"既能读取又不修改"的最安全方式。
4. 数据盘在 `fstab` 里设成 `0`，不要让系统自动 fsck。
