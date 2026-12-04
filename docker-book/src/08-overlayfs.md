<!-- part: 第三部分　存储：写时复制与持久化 -->

# 第八章　overlay2 与写时复制

::: note 本章要回答
在容器里改一个 500MB 文件里的一个字节，会发生什么？为什么容器跑久了磁盘会满？`/var/lib/docker` 里的空间到底被谁占了？
:::

## 三个目录，一个挂载点

第 2 章看过 overlay2 的目录结构，这里展开讲每个目录的作用。

```text
/var/lib/docker/overlay2/<container-id>/
├── diff/      ← 可写层。容器的所有修改都在这里，以「相对镜像的差异」形式存在
├── work/      ← overlayfs 内部用的临时目录，不要动
├── merged/    ← 挂载点。容器进程看到的 / 就是这里
├── lower      ← 文本文件，内容是只读层的短 ID，冒号分隔
└── link       ← 这个容器目录的短 ID
```

只读层在 `/var/lib/docker/overlay2/<layer-id>/diff/`，和容器目录同级。

挂载时内核把两者拼起来：

```bash
mount -t overlay overlay \
  -o lowerdir=/var/lib/docker/overlay2/l/ABC:/var/lib/docker/overlay2/l/DEF:/var/lib/docker/overlay2/l/GHI \
  -o upperdir=/var/lib/docker/overlay2/<container-id>/diff \
  -o workdir=/var/lib/docker/overlay2/<container-id>/work \
  /var/lib/docker/overlay2/<container-id>/merged
```

`l/ABC` 是一个符号链接，指向真正的层目录。用短 ID 是因为 `lowerdir` 参数有长度限制（内核参数总长度 4096 字节），完整 ID 太长，叠十几层就超了。

## 写时复制：第一次写，整个文件搬家

读一个文件时，overlayfs 从上往下找，找到第一个就返回，不复制。

写一个**位于下层**的文件时，情况不同：

```text
1. 内核发现文件在 lowerdir，不在 upperdir
2. 把整个文件从 lowerdir 复制到 upperdir
3. 在 upperdir 的副本上执行写操作
4. 之后所有读写都走 upperdir
```

注意第 2 步：**复制整个文件，不是只复制要改的部分。**

这有个直接的、可测量的后果。做个实验：

```bash
# 造一个含 500MB 文件的镜像
docker build -t bigfile - <<'EOF'
FROM debian:12
RUN dd if=/dev/zero of=/big bs=1M count=500
EOF

docker run -d --name t bigfile sleep 3600

# 看可写层现在有多大
du -sh /var/lib/docker/overlay2/*/diff 2>/dev/null | sort -h | tail -3
# 几 KB —— 因为还没写过任何东西

# 改一个字节（追加一行）
docker exec t sh -c 'echo x >> /big'

# 再看
du -sh /var/lib/docker/overlay2/*/diff 2>/dev/null | sort -h | tail -3
# 500M —— 整个文件被复制了一遍
```

改一个字节，代价是复制 500MB。在 SSD 上这大约需要 1 到 2 秒，在这期间写操作被阻塞。

这个机制解释了一整类问题：

- **数据库放容器里性能差**：每次随机写都可能触发 copy-up（尤其是大文件）
- **容器启动后磁盘突然涨**：应用启动时改了配置文件，触发了大文件复制
- **日志文件不能放可写层**：日志持续追加，文件一直增长，但 copy-up 只在第一次发生——所以更准确的问题是「日志会一直涨到把磁盘占满」

## 内存也会翻倍

copy-up 的代价不只是磁盘。文件被复制到 upperdir 之后，同一份数据在 page cache 里可能出现两份——一份对应 lowerdir 的 inode，一份对应 upperdir 的 inode。

对于「读多写少」的大文件（比如模型权重、大字典），如果容器里改了一下，宿主机内存里就可能有两份副本。

更隐蔽的是 `mmap`。程序用 `mmap` 映射一个下层文件，然后写它，触发 copy-up，内核需要把整个文件的页都复制过来——这时候是**内存**先撑不住。

## 可写层只增不减

容器的可写层没有「清理」机制。容器运行期间写入的所有东西——日志、临时文件、下载的包、core dump——都留在 `diff/` 里，直到容器被删除。

一个跑了一个月的容器，可写层可能有 20GB，其中 19GB 是日志。

看谁占的：

```bash
# 容器可写层大小
docker ps -s
# CONTAINER ID   NAMES   SIZE
# a8b1c2d3e4f5   app     18.2GB (virtual 205MB)

# 精确到目录
du -sh /var/lib/docker/overlay2/<id>/diff
du -ah /var/lib/docker/overlay2/<id>/diff | sort -rh | head -10
```

`docker ps -s` 的 `SIZE` 列是可写层，括号里的 `virtual` 是「可写层 + 镜像层」的总和。很多人看 `virtual` 以为容器占了两百多 MB，其实真正新增的只有 18GB 那一列。

## 四个空间，别混为一谈

`docker system df` 会给出四行：

```text
TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE
Images          24        8         12.4GB    8.1GB (65%)
Containers      31        6         18.2GB    17.9GB (98%)
Local Volumes   9         3         240GB     180GB (75%)
Build Cache     142       0         3.2GB     3.2GB
```

四个数字含义完全不同：

| 类型 | 是什么 | 什么时候释放 |
|---|---|---|
| Images | 所有镜像的只读层（已去重） | `docker image prune` |
| Containers | 所有容器的可写层 | 删除容器时 |
| Local Volumes | 数据卷 | `docker volume prune`（**会删数据**） |
| Build Cache | 构建缓存的中间层 | `docker builder prune` |

注意 `Containers` 那行：18.2GB 里 17.9GB 可回收，意思是「删掉那 25 个已停止的容器就能省出来」。而 `ACTIVE` 那 6 个在跑的，删不掉也不该删。

这里最容易出事故的是 `docker system prune -a --volumes`——它会把没在用的卷也删了。如果某个数据库容器的卷恰好「没在用」（容器停了），数据就没了。

## rename 在 overlayfs 上会失败

这是一个非常隐蔽的坑，很多程序在容器里报 `Invalid cross-device link` 就是这个原因。

overlayfs 的 lowerdir 和 upperdir 位于不同的「设备」（虽然是同一个物理磁盘）。当程序对一个下层目录做 `rename()`，内核要么做 copy-up（复制整个目录树），要么返回 `EXDEV`。

两种情况会返回 `EXDEV`：

- 目录里有 hardlink，且 hardlink 指向目录外
- 目录被标记为 `redirect_dir=off`（某些内核版本默认关）

实践中会遇到的具体场景：

```bash
# 在容器里
mv /usr/share/doc /tmp/doc
# mv: cannot move '/usr/share/doc' to '/tmp/doc': Invalid cross-device link
```

解决办法有三个：

1. 先 `cp -a` 再 `rm`（放弃原子性）
2. 挂一个 volume 到那个目录
3. 构建镜像时就把目录放好，运行时不要移动

`git` 在容器里偶尔失败也是同类问题——它用 rename 做原子写。

## 什么时候不该用 overlay2

overlay2 适合「读多写少、文件不大」的场景。三类负载不适合：

| 负载 | 问题 | 替代方案 |
|---|---|---|
| 数据库 | 大文件随机写触发 copy-up | volume（直接挂宿主机目录） |
| 高频写日志 | 可写层无限增长 | volume + 日志轮转 |
| 大量小文件 | inode 消耗 + 层查找开销 | volume |

第三点值得展开。overlay2 每个层在 `/var/lib/docker/overlay2/<id>/diff/` 下存一份完整目录结构，小文件多的时候 inode 消耗是普通文件系统的 2 到 3 倍。

```bash
df -i /var/lib/docker
# Filesystem      Inodes  IUsed    IFree IUse% 
# /dev/sda1      6553600 5891234   662366   90%
```

inode 用满的表现是：磁盘还有空间，但创建任何文件都报 `No space left on device`。这个错误信息极具误导性，第 25 章会专门讲怎么识别。

::: tip 一句话记住
overlay2 的写时复制是「整个文件搬家」，不是「改哪复制哪」。所以大文件、频繁写、数据库这三类负载，一律挂 volume，不要放在可写层。
:::
