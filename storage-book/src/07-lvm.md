# 第 7 章　LVM：在线扩容与它的边界

LVM（逻辑卷管理）解决的是一个非常实际的问题：**分区建好之后想扩，怎么办？**

这一章讲 LVM 的三层结构、在线扩容的完整流程，以及五个会让人"扩容后数据没了"的操作。

## 7.1 三层结构

```text
物理层    PV（Physical Volume）     /dev/sdb, /dev/sdc
   ↓                                  ↓ 划分成 PE（物理扩展块，默认 4MB）
中间层    VG（Volume Group）          vg_data（把多个 PV 合成一个池）
   ↓
逻辑层    LV（Logical Volume）        lv_mysql（从池里切出一块）

   [sdb 1TB] ┐
              ├─→ vg_data (3TB) ─┬─→ lv_mysql (2TB, xfs)
   [sdc 1TB] ┤                  └─→ lv_log   (500GB, xfs)
   [sdd 1TB] ┘
```

| 层 | 命令前缀 | 作用 |
|---|---|---|
| PV | `pvcreate`/`pvdisplay` | 把块设备纳入 LVM 管理 |
| VG | `vgcreate`/`vgextend` | 把多个 PV 合成池 |
| LV | `lvcreate`/`lvextend` | 从池里分配空间 |

**最核心的优势：LV 可以跨多个 PV，且可以随时从池中加 PV 扩容。**

## 7.2 在线扩容：完整流程（3 步）

```bash
# 场景：/data 是 lv_data，挂 ext4，现在要扩 500G
df -h /data
# Filesystem               Size  Used Avail Use% Mounted on
# /dev/mapper/vg_data-lv_data  500G  480G  20G   96% /data

# ① 扩 LV
lvextend -L +500G /dev/mapper/vg_data-lv_data
# 或扩到指定大小
lvextend -L 1T /dev/mapper/vg_data-lv_data
# 或用掉池里全部剩余
lvextend -l +100%FREE /dev/mapper/vg_data-lv_data

# ② 扩文件系统（按文件系统类型选一条）
resize2fs /dev/mapper/vg_data-lv_data          # ext4
xfs_growfs /data                                # xfs（注意用挂载点）

# ③ 验证
df -h /data
```

**关键点：LV 扩容和文件系统扩容是两件事。** 只做第一步，`df` 不会变。

## 7.3 五个会丢数据的操作

| 操作 | 后果 | 正确做法 |
|---|---|---|
| **LV 缩容** | ext4 可缩（要先 umount + `e2fsck -f` + `resize2fs` + `lvreduce`），xfs 不可缩 | **先缩文件系统，再缩 LV**，顺序反了必丢数据 |
| **`pvremove` 前没迁数据** | 该 PV 上的数据丢失 | 先 `pvmove /dev/sdb` |
| **`vgreduce` 时 PV 还有数据** | 报错或丢数据 | 先 `pvmove` 清空 |
| **RAID 成员盘做 PV** | LVM 绕过了 RAID 的冗余 | 用 RAID 设备（`/dev/md0`）做 PV |
| **快照满了** | 快照失效，数据不可用 | 监控快照使用率，> 80% 扩容或合并 |

### 缩容的正确流程（ext4）

```bash
umount /data
e2fsck -f /dev/mapper/vg_data-lv_data
resize2fs /dev/mapper/vg_data-lv_data 800G      # 先缩文件系统
lvreduce -L 800G /dev/mapper/vg_data-lv_data    # 再缩 LV
mount /data
```

**顺序是"文件系统 → LV"，原因是文件系统需要知道"你的空间变少了"，而 LV 缩小如果先做，超出的部分会直接丢失。**

## 7.4 快照：LVM 的快照和你想的不一样

```bash
lvcreate -L 20G -s -n lv_data_snap /dev/vg_data/lv_data
```

LVM 快照是**写时复制（CoW）**，不是完整副本：

```text
创建快照时：快照几乎是空的，只记录"原始 LV 的某个时点"状态
原始 LV 有写入时：被修改的块先复制到快照，再写入原位置
快照满 20G 之后：快照失效（invalid）
```

| 事实 | 影响 |
|---|---|
| 快照大小 ≠ 数据大小 | 20G 快照可以"拍"1TB 的 LV |
| 快照空间被"变化量"消耗 | 写入越多，消耗越快 |
| 快照满了就失效 | 需要监控 + 预留足够空间 |
| 快照久了性能下降 | 读要跨快照和原卷 |

**快照是"临时回滚工具"，不是备份。** 一般只在备份窗口内存在几个小时。

## 7.5 pvmove：不停机的数据迁移

要换一块盘，但业务不能停：

```bash
# 把 sdb 上的数据全部迁移到 sdd
pvmove /dev/sdb /dev/sdd

# 迁移会限速（默认较保守，可以调整）
pvmove --max-throughput 200M /dev/sdb /dev/sdd

# 迁完之后从 VG 移除
vgreduce vg_data /dev/sdb
pvremove /dev/sdb
```

`pvmove` 的过程中如果中断，可以重新执行续传。**但要先做备份**——`pvmove` 是"在不冗余的状态下搬数据"。

## 7.6 thin provisioning：一个双刃剑

```bash
lvcreate -T -L 10T -n lv_thinpool vg_data       # 建 10T 的池（实际没分配）
lvcreate -V 5T -T vg_data/lv_thinpool -n lv_vm1 # 给虚拟机一个 5T 的盘
```

**好处**：虚拟机以为自己有 5T，实际只占用用到的部分，超售率高。

**坏处**：

| 问题 | 后果 |
|---|---|
| 池满了 | 所有 LV 写入失败 |
| 没有监控 | 突然全挂 |
| 删除文件不释放 | 需要 `fstrim` |

监控薄池使用率：

```bash
lvs -o lv_name,lv_size,data_percent,metadata_percent vg_data
# 关键：Data% 超过 80% 就要扩容
```

**生产建议：薄池保留 20% 以上余量，且必须有 `data_percent > 80%` 的告警。**

## 7.7 LVM 在线扩容的边界

| 限制 | 说明 |
|---|---|
| 文件系统必须支持在线扩容 | ext4、xfs 支持；不支持的要 umount |
| PV 必须在同一 VG | 跨 VG 不能直接扩 |
| `lvextend` 只能扩不能缩（对 xfs） | xfs 不支持缩 |
| RAID 之上的 LVM 扩容 | 要先扩 RAID 再扩 PV 再扩 LV |
| 云盘扩容 | 要先在云控制台扩盘，然后 `pvresize` |

云上的完整链路：

```bash
# 1. 云控制台把云盘从 500G 扩到 1T
# 2. 让内核重新识别磁盘大小
echo 1 > /sys/class/block/nvme0n1/device/rescan
# 或
partprobe /dev/nvme0n1

# 3. 如果分区占满了整盘，要先扩分区
growpart /dev/nvme0n1 1

# 4. 扩 PV
pvresize /dev/nvme0n1p1

# 5. 扩 LV
lvextend -l +100%FREE /dev/vg_data/lv_data

# 6. 扩文件系统
xfs_growfs /data
```

**第 3 步最容易漏**：如果盘上有一个分区（`/dev/sda1`），云盘扩容后分区还是原来的大小，`pvresize` 只能扩到分区大小。

::: do 一套可以直接复用的扩容脚本骨架
```bash
#!/bin/bash
set -euo pipefail
DISK=$1; PART=$2; LV=$3; MNT=$4
growpart /dev/$DISK $PART
pvresize /dev/${DISK}${PART}
lvextend -l +100%FREE /dev/$LV
FS=$(df -T "$MNT" | awk 'NR==2{print $2}')
case "$FS" in
  xfs)  xfs_growfs "$MNT" ;;
  ext*) resize2fs "/dev/$LV" ;;
  *) echo "unsupported fs: $FS"; exit 1 ;;
esac
df -h "$MNT"
```
:::

## 7.8 这一章要记住的四件事

1. 扩容是三步：`lvextend` → 扩文件系统 → 验证。
2. 缩容顺序是"文件系统 → LV"，反了必丢数据，xfs 干脆不支持缩。
3. LVM 快照是 CoW，满即失效，不是备份。
4. 云盘扩容不要漏了 `growpart` 扩分区。
