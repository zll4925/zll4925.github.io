<!-- part: 第二部分 · 文件系统：文件是怎么被存的 -->
# 第 3 章　文件系统：inode、块与络印

"这个文件多大？"——这个看起来最简单的问题，在 Linux 上可以有四个不同的答案。

```bash
ls -l file        # 显示 3.2G  ← 文件长度（逻辑大小）
du -h file        # 显示 1.1G  ← 实际占用块
du --apparent-size -h file   # 3.2G
stat file         # 看 blocks 字段
```

原因在于：**文件系统里，"文件"不是一个连续的字节流，而是一组元数据 + 一组数据块。**

## 3.1 文件系统的三个核心结构

```text
┌──────────────────────────────────────────────┐
│ 超级块（Superblock）：文件系统的全局信息        │
├──────────────────────────────────────────────┤
│ inode 表：每个文件的元数据（权限、大小、块指针）│
│  [inode 1] [inode 2] [inode 3] ...           │
├──────────────────────────────────────────────┤
│ 数据块：实际内容（通常 4KB 一块）              │
│  [块 0][块 1][块 2][块 3] ...                  │
└──────────────────────────────────────────────┘
```

| 结构 | 存什么 | 不存什么 |
|---|---|---|
| inode | 权限、所有者、大小、时间戳、块指针、链接数 | **文件名** |
| 目录项（dentry） | 文件名 → inode 号的映射 | 文件内容 |
| 数据块 | 文件内容 | — |

**关键认知：文件名存在目录里，不在 inode 里。** 这解释了两个现象：

1. 硬链接为什么可以有两个名字指向同一份数据；
2. 为什么"改文件名"不会改变 inode 号，但"跨分区移动"会。

## 3.2 inode 耗尽：一个比"磁盘满"更隐蔽的故障

```bash
df -h /data
# Filesystem      Size  Used Avail Use% Mounted on
# /dev/sdb1       500G   47G  453G   9% /data     ← 还有 453G！

df -i /data
# Filesystem      Inodes  IUsed    IFree IUse% Mounted on
# /dev/sdb1      3276800 3276800      0  100% /data   ← inode 用完了
```

此时新建文件会报 `No space left on device`，**但磁盘还有 90% 空**。

| 现象 | 原因 |
|---|---|
| 无法创建新文件但 `df -h` 有空间 | inode 耗尽 |
| 大量小文件（会话、缓存、日志切片） | 每个文件占一个 inode |
| ext4 的 inode 数在格式化时固定 | 不能动态增加（可用 `resize2fs` 有限调整） |

**xfs 的 inode 是动态分配的**，所以 xfs 上几乎不会遇到这个问题——这是 xfs 适合"大量小文件"场景的原因之一。

排查哪个目录小文件最多：

```bash
# 找出 inode 占用最多的目录
find /data -xdev -type d -printf '%p\n' | while read d; do
  echo "$(find "$d" -maxdepth 1 -type f | wc -l) $d"
done | sort -rn | head -10
```

**解决方案不是"删文件"，是"改变存储方式"**：小文件归档成打包文件、用对象存储、或换 xfs。

## 3.3 已删除但空间没释放

这是"磁盘满"最经典的根因。

```bash
df -h /data
# 已用 100%

du -sh /data/*
# 加起来只有 40G   ← 差了 60G
```

原因：**某个进程还打开着一个已经 `rm` 掉的文件**。`rm` 只是删除了目录项，inode 和数据块要等所有打开的句柄关闭才释放。

```bash
# 找出这类文件
lsof +L1
# or
lsof | grep deleted

# 输出示例
# java  12345  app  1w  REG  8,1  64424509440  12345  /var/log/app.log (deleted)
```

**处理方式**（按推荐顺序）：

| 方式 | 说明 | 风险 |
|---|---|---|
| 重启进程 | 最干净 | 业务中断 |
| `: > /proc/12345/fd/1` | 清空而不关闭句柄 | 低（日志会被截断） |
| 用 logrotate 的 `copytruncate` | 提前预防 | 有极短时间丢日志 |

**根本解法：写日志的程序必须支持"收到信号后重新打开文件"**（比如 Nginx、Java 的 logback），这样才能用 `logrotate` 的正常模式（rename + 发信号）。

## 3.4 挂载覆盖：另一个"空间消失"的原因

```bash
df -h
# /dev/sdb1  500G  400G  100G  /data

# 但进去看
du -sh /data
# 40G
```

可能的原因：**有人在 `/data` 上又挂载了一个设备**，原来的内容被"盖住"了，占着空间但看不到。

```bash
mount | grep /data
# /dev/sdc1 on /data type xfs ...
# 这时 /dev/sdb1 的内容还在，只是被遮住了

# 验证：在 /data 下面创建文件，然后 umount 看它去哪了
mount --bind /dev/sdb1 /mnt/check   # 用 bind 挂到别处看
```

这类事故通常发生在"换盘"或"扩容"操作之后，**很多人以为数据丢了，其实是挂载叠加。**

## 3.5 稀疏文件与空洞

```bash
ls -l /var/lib/mysql/ibdata1
# -rw-r----- 1 mysql mysql 12G   ← 逻辑大小 12G

du -h /var/lib/mysql/ibdata1
# 3.2G                            ← 实际占用 3.2G
```

这是**稀疏文件（sparse file）**：逻辑大小包含"空洞"（未写入的区域），空洞不占物理块。

哪些场景会产生：

| 场景 | 是否正常 |
|---|---|
| 数据库表空间预分配 | 正常 |
| `fallocate` 创建的大文件 | 正常 |
| `dd` 创建的空镜像 | 正常（可用 `status=progress` 看实际写入） |
| 日志被 `truncate` 后 | 可能产生大量空洞 |

**注意：`cp` 一个稀疏文件会把它变成实心的。** 用 `cp --sparse=always` 或 `rsync -S` 保留稀疏性，否则备份体积会暴涨 4 倍。

## 3.6 ext4 与 xfs：选哪个

| | ext4 | xfs |
|---|---|---|
| inode | 格式化时固定 | 动态分配 |
| 小文件性能 | 好 | 一般 |
| 大文件性能 | 好 | 更好 |
| 最大文件 | 16TB | 8EB |
| 缩容 | 支持 | **不支持** |
| 在线扩容 | 支持 | 支持 |
| 崩溃恢复 | `fsck` 慢 | 元数据日志，恢复快 |
| 默认发行版 | Debian/Ubuntu | RHEL/CentOS |

**选择建议：**

| 场景 | 推荐 |
|---|---|
| 系统盘、小文件多 | ext4 |
| 数据库、大文件 | xfs |
| 需要缩容 | ext4（xfs 只能扩不能缩） |
| RHEL 系 | xfs（默认） |

**xfs 不支持缩容**这一条经常在"盘用不了那么大了想回收"时变成障碍。所以分区/卷不要一次给太大。

## 3.7 常用挂载参数

| 参数 | 作用 | 推荐场景 |
|---|---|---|
| `noatime` | 不更新文件访问时间 | **几乎所有场景**（减少写 IO） |
| `nodiratime` | 不更新目录访问时间 | 同上 |
| `nobarrier` | 关闭写屏障（危险） | 有电池保护的 RAID 卡 |
| `data=writeback`（ext4） | 元数据写入性能更好，但崩溃后可能不一致 | 数据库不建议 |
| `discard` | 实时 TRIM | SSD，但可能有性能抖动 |
| `allocsize=1m`（xfs） | 预分配块大小 | 大文件顺序写 |

最常用的组合：

```text
/data  xfs   defaults,noatime,nodiratime   0 0
```

::: do 检查你的机器
```bash
mount | grep -E "/data|/var" | head
```
如果 90% 的挂载都没有 `noatime`，那你每天在为一堆"没人看的访问时间"写磁盘。
:::

## 3.8 这一章要记住的五件事

1. 文件名在目录里，不在 inode 里；inode 存元数据和块指针。
2. **`df -h` 有空间但写不进去 → 先查 `df -i`（inode）。**
3. `df` 和 `du` 对不上 → 查 `lsof | grep deleted` 和挂载叠加。
4. 稀疏文件会让"大小"和"占用"差几倍，备份要用 `-S`。
5. xfs 不能缩容，分区别一次给太大。
