# 第 16 章　存储故障处置手册

前面各章讲原理，这一章给"出事的时候照着做"的清单。

每一条都是"先做什么、看什么、判断标准、下一步"，不给"综合判断"这种没法执行的建议。

## 16.1 故障分类速查

| 现象 | 最可能的原因 | 跳到 |
|---|---|---|
| 写入报 `No space left on device`，但 `df` 有空间 | inode 耗尽 | 16.2 |
| `df` 100% 但 `du` 加起来不多 | 已删除未释放 | 16.3 |
| 所有 IO 卡住，进程 D 状态 | NFS 服务端不可达 | 16.4 |
| `iostat` 延迟高，IOPS 低 | 介质/链路问题 | 16.5 |
| 一块盘掉线 | 硬件故障 | 16.6 |
| 文件系统不可挂载 | 元数据损坏 | 16.7 |
| 读写报 `Input/output error` | 坏道 | 16.8 |

## 16.2 inode 耗尽

```bash
# 确认
df -i
# IUse% 100%  ← 就是这个

# 找出 inode 大户
for d in /*; do echo "$(find $d -xdev -type f 2>/dev/null | wc -l) $d"; done | sort -rn | head

# 常见位置
find /var/spool -maxdepth 2 -type d -exec sh -c 'echo "$(ls -U {} | wc -l) {}"' \;
```

| 判断 | 动作 |
|---|---|
| 是日志/缓存小文件 | 清理 + 改成打包或对象存储 |
| 是应用生成（如 session） | 改存储方式（Redis） |
| 是邮件队列积压 | 清空队列 |
| 确实需要大量小文件 | 换 xfs（动态 inode） |

## 16.3 已删除未释放

```bash
# 找出
lsof +L1 2>/dev/null | awk 'NR==1 || $7>1073741824'
# 或
lsof | grep -i deleted | awk '{s+=$8} END {print s/1024/1024/1024" GB"}'
```

| 情况 | 动作 |
|---|---|
| 是日志文件（fd 1/2） | `: > /proc/<pid>/fd/1` 清空 |
| 是数据文件 | 需要重启进程（否则无法释放） |
| 不确定 | 先记下 PID 和文件路径，评估后再动 |

**注意：`/proc/<pid>/fd/N` 的写入只对普通文件有效，对 socket/pipe 无效。**

## 16.4 NFS 卡死

```bash
# 判断是不是 NFS
mount | grep nfs
ps -eo stat,pid,cmd | awk '$1 ~ /D/'

# 看 NFS 统计
nfsstat -c | head -20
# 重点：retrans 是否持续增长、timeout 是否增加

# 测试服务端是否可达
showmount -e <nfs-server>
rpcinfo -p <nfs-server>
```

| 判断 | 动作 |
|---|---|
| 服务端网络不通 | 修网络；客户端 `mount -o remount,soft,timeo=10` 临时解卡 |
| 服务端进程挂了 | 服务端重启 `nfs-server` |
| 服务端磁盘满了 | 服务端清理 |
| 需要立即恢复业务 | `umount -l`（lazy），然后重启应用 |

**`umount -l` 之后，挂载点会"消失"，但进程仍持有文件句柄，数据可能丢失。只在"业务优先"时使用。**

## 16.5 IO 延迟高

```bash
iostat -xz 1 5
# 看 r_await/w_await、aqu-sz
```

| 特征 | 判断 | 动作 |
|---|---|---|
| await 高 + aqu-sz 高 | 队列拥堵 | 查是哪个进程（`iotop`），限速 |
| await 高 + aqu-sz 低 | 单次 IO 慢 | `ioping` 测设备，查坏道/链路 |
| await 高 + `%util` 100% | 设备饱和 | 拆分负载或换盘 |
| 某块盘独高 | 单盘问题 | SMART 检查 |

再往下一层：

```bash
# 看是不是 RAID 重建
cat /proc/mdstat
dmesg -T | grep -iE "resync|recovery|rebuild"

# 看是不是网络存储
mount | grep -E "nfs|cifs|iscsi"
```

## 16.6 磁盘掉线

```bash
# 确认
dmesg -T | grep -iE "offline|failed|reset|timeout" | tail -20

# 磁盘列表
lsblk
cat /proc/mdstat
storcli /c0 /vall show        # 硬件 RAID
```

| 情况 | 动作 |
|---|---|
| 单盘在 RAID1/10 中掉线 | 换盘 + 重建 |
| RAID5/6 掉一块 | **先备份**，再换盘 |
| RAID5 掉两块 | **立即备份**，不要重建（会彻底毁掉） |
| 系统盘掉线 | 从备份/镜像恢复 |

## 16.7 文件系统不可挂载

```bash
# 1. 看日志
dmesg -T | tail -50
journalctl -u systemd-fsck@dev-sdb1

# 2. 只读检查
e2fsck -fn /dev/sdb1       # ext4
xfs_repair -n /dev/sdb1    # xfs

# 3. 如果盘本身有错误，先做镜像
ddrescue -d -r3 /dev/sdb1 /backup/sdb1.img /backup/sdb1.log
```

**顺序：镜像 → 在镜像上修 → 验证 → 回写原盘（或换盘）。**

## 16.8 坏道

```bash
# 定位坏道
smartctl -a /dev/sdb | grep -E "Reallocated|Pending|Uncorrectable"
dmesg -T | grep -i "I/O error.*sector"

# 用 badblocks 扫描（非破坏性，很慢）
badblocks -sv /dev/sdb

# 读测试（有风险，会触发坏道暴露）
badblocks -nsv /dev/sdb
```

| 坏道数 | 判断 |
|---|---|
| 少量（< 10）且不增长 | 可继续用，加强监控 |
| 持续增长 | 立即换盘 |
| 出现 `Uncorrectable` | 立即换盘，且先备份 |

## 16.9 一张"黄金十分钟"清单

```text
第 1 分钟：确认现象（df -h、df -i、iostat、dmesg）
第 2 分钟：判断影响范围（哪些服务不可用）
第 3 分钟：决定"救业务"还是"救数据"
第 5 分钟：执行最小动作（重启服务 / 切换 / 限流）
第 8 分钟：验证（服务是否恢复）
第 10 分钟：向群里同步状态
```

**"救业务还是救数据"这个判断，是存储故障里最重要的一次决策。** 两者常常冲突：

| 场景 | 救业务 | 救数据 |
|---|---|---|
| NFS 卡死 | `umount -l` + 重启应用 | 等待或修网络 |
| RAID5 掉两块 | 强上（可能彻底毁掉） | 先 dd 备份，再试 |
| 磁盘满 | 直接删文件 | 先查后删 |

**默认应该"先救数据"**，除非业务影响达到 P1 且数据有备份。

::: tip 一句话记住
**存储故障处置的顺序：停写 → 镜像 → 只读挂载 → 拷数据 → 修。** 跳过任何一步都会放大损失。
:::

## 16.10 这一章要记住的四件事

1. `df` 有空间但写不进去，第一查 `df -i`。
2. NFS 卡死先用 `remount,soft` 解卡，再修根因。
3. RAID5 掉两块时，绝对不要重建。
4. "救业务还是救数据"必须提前想好，而不是现场纠结。
