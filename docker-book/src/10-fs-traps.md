# 第十章　容器文件系统的八个陷阱

::: note 本章要回答
为什么 Postgres 容器跑一会儿就崩、报 `could not resize shared memory segment`？为什么容器里的时间是 UTC？为什么日志能把宿主机磁盘写满？
:::

前面三章讲了存储的原理，这一章讲具体会踩的坑。八个陷阱，每个都有明确的症状和解法。

## 一、`/dev/shm` 只有 64MB

这是容器里最经典的坑。

Docker 给每个容器的 `/dev/shm` 默认分配 **64MB**。而很多程序默认认为这个目录很大：

```bash
docker run --rm postgres:16 psql -c "show shared_buffers"
# 128MB —— 但 /dev/shm 只有 64MB
```

Postgres 用 `/dev/shm` 做并行查询的共享内存。一旦并行查询需要的内存超过 64MB：

```text
ERROR:  could not resize shared memory segment "/PostgreSQL.12345" to 134217728 bytes:
No space left on device
```

报错是 `No space left on device`，但 `df -h` 显示磁盘有空间——因为满的是 shm，不是磁盘。这个错误信息极具误导性。

同样的坑还有：

- **Chrome / Puppeteer**：渲染大页面时崩，报 `Failed to allocate shared memory`
- **PyTorch DataLoader**：多 worker 时崩
- **Redis 的某些配置**：`/dev/shm` 用于 RDB 快照

解法：

```bash
docker run --shm-size=1g postgres:16
```

compose 里：

```yaml
services:
  db:
    image: postgres:16
    shm_size: 1gb
```

## 二、日志驱动默认不设上限

Docker 默认用 `json-file` 驱动，**没有大小上限**。一个容器跑三个月，日志可能有 40GB。

```bash
ls -lh /var/lib/docker/containers/<id>/*-json.log
# -rw-r----- 1 root root 38G Dec  3 10:22 a8b1...-json.log
```

这个文件在容器的可写层之外，`docker ps -s` 看不到，`docker system df` 也不统计它。所以经常出现「磁盘满了但不知道谁占的」。

解法有两个层次。

**单容器：**

```bash
docker run --log-opt max-size=10m --log-opt max-file=3 myapp
```

这样单个日志文件最多 10MB，最多保留 3 个，总共 30MB。

**全局（推荐）：**

```json
// /etc/docker/daemon.json
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
```

改完 `systemctl reload docker`。注意：**只对新建的容器生效**，已有容器要重建。

对于需要集中收集日志的场景，用 `fluentd`、`journald` 或 `syslog` 驱动，把日志直接发走，不在本地留。

## 三、容器里是 UTC 时间

容器共享宿主机的内核时钟，`date +%s` 拿到的时间戳是对的。但「本地时间」取决于时区配置，而时区配置在镜像里。

`alpine`、`debian:slim`、`distroless` 这些精简镜像通常**不带 `tzdata`**，所以：

```bash
docker run --rm alpine date
# Thu Dec  3 09:22:41 UTC 2026

docker run --rm -e TZ=Asia/Shanghai alpine date
# Thu Dec  3 09:22:41 UTC 2026   ← 还是 UTC，因为没 tzdata
```

正确做法（两种）：

```dockerfile
# 镜像里装 tzdata
RUN apk add --no-cache tzdata
ENV TZ=Asia/Shanghai
```

```bash
# 或者挂载宿主机的时区文件（推荐，不增加镜像体积）
docker run -v /etc/localtime:/etc/localtime:ro -e TZ=Asia/Shanghai myapp
```

第二种更好，因为时区规则会更新（夏令时、政策变更），挂载宿主机的文件能自动跟随。

时间不对的直接后果：日志时间戳错 8 小时，排查时对不上；JWT 的 `exp` 校验失败；TLS 证书的 `notBefore` 判断错误。

## 四、`ulimit` 继承自 daemon，不是你的 shell

容器里的文件描述符上限来自 `dockerd` 进程，不是你在 shell 里 `ulimit -n` 设的值。

```bash
docker run --rm alpine sh -c 'ulimit -n'
# 1048576（较新版本）
# 1024（老版本或某些发行版）
```

高并发服务（Nginx、Node、Go）需要几万个 fd。1024 显然不够，表现是 `Too many open files`。

```bash
docker run --ulimit nofile=65536:65536 myapp
```

compose：

```yaml
services:
  web:
    ulimits:
      nofile:
        soft: 65536
        hard: 65536
      nproc: 65535
```

## 五、`/etc/hosts` 和 `/etc/resolv.conf` 会被覆盖

容器启动时，Docker 会重写这两个文件：

- `/etc/hosts`：加上容器自己的 hostname 和 IP
- `/etc/resolv.conf`：指向 Docker 的内嵌 DNS（`127.0.0.11`）

所以你在 Dockerfile 里 `COPY` 进去的 `/etc/hosts` 会被覆盖掉。要加静态解析，用 `--add-host`：

```bash
docker run --add-host db.internal:10.0.0.5 myapp
```

`/etc/resolv.conf` 的问题更复杂，第 13 章专门讲。

## 六、`--read-only` 之后很多程序起不来

```bash
docker run --read-only nginx:alpine
# nginx: [emerg] mkdir() "/var/cache/nginx/client_temp" failed (30: Read-only file system)
```

只读根文件系统是个很好的安全实践（第 18 章会讲），但程序总要写点东西——pid 文件、临时文件、缓存。

解法是「只读根 + 几个 tmpfs」：

```bash
docker run --read-only \
  --tmpfs /tmp \
  --tmpfs /var/cache/nginx \
  --tmpfs /var/run \
  nginx:alpine
```

先把根设成只读，再按报错一个个补可写目录。这个过程本身就能让你看清「这个程序到底往哪写东西」。

## 七、僵尸进程堆积

第 3 章讲过 PID 1 的特殊性。这里补一个具体表现：

```bash
docker exec app ps aux | grep -c " Z "
# 47 个僵尸进程
```

容器里的孤儿进程会被挂到 PID 1 下面。如果 PID 1 是应用本身（不是 init），它通常不会调用 `wait()` 回收，僵尸就堆积。

僵尸进程本身不占内存（只占一个进程表项），但数量多了会撞到 `pids.max` 限制，导致新进程创建失败：

```text
fork: Resource temporarily unavailable
```

解法：加 `--init`（第 3 章讲过），或者用 `tini` 作为入口。

## 八、`df` 和 `du` 在容器里对不上

```bash
docker exec app df -h /
# Filesystem      Size  Used Avail Use% Mounted on
# overlay         100G   82G   18G  82% /       ← 宿主机的磁盘

docker exec app du -sh / 
# 1.2G                                       ← 容器自己的数据
```

`df` 报的是宿主机磁盘（因为 overlayfs 的 statfs 透传到底层文件系统），`du` 报的是容器内可见的文件。两个数字差得很远是正常的。

更麻烦的是：`df` 显示 82% 满，但容器里 `du` 加起来只有 1.2G。剩下 80G 是**别的容器**和宿主机的文件占的。容器不知道，也管不了。

这也是「容器里看磁盘不准」的根源。要准确判断，得在宿主机上看。

## 八个陷阱的速查表

| 症状 | 陷阱 | 解法 |
|---|---|---|
| `No space left on device` 但磁盘有空间 | `/dev/shm` 只有 64MB | `--shm-size=1g` |
| 磁盘突然满，找不到大文件 | json-file 日志无上限 | `--log-opt max-size=10m` |
| 时间差 8 小时 | 镜像没 tzdata | 挂 `/etc/localtime` + `TZ` |
| `Too many open files` | ulimit 继承自 daemon | `--ulimit nofile=65536` |
| `/etc/hosts` 改了不生效 | 启动时被覆盖 | `--add-host` |
| `--read-only` 后启动失败 | 程序要写临时目录 | 加 `--tmpfs` |
| `fork: Resource temporarily unavailable` | 僵尸进程撞 pids 上限 | `--init` |
| `df` 和 `du` 对不上 | `df` 透传宿主机 | 到宿主机上查 |

::: tip 一句话记住
容器里的「磁盘、内存、CPU、时间」四个东西，看到的都不一定是自己能用的。`/dev/shm` 64MB、日志无上限、时区在镜像里、ulimit 在 daemon 里——这四条各对应一类经典故障。
:::
