# 第九章　数据卷、绑定挂载与 tmpfs

::: note 本章要回答
`-v /data` 和 `-v mydata:/data` 有什么区别？为什么容器删了数据还在，有时候又没了？Mac 上 `npm install` 为什么慢十倍？
:::

## 三种挂载，各有各的位置

Docker 支持三种把外部数据接进容器的方式。它们的差别不在「能不能写」，而在「数据存在哪、活多久」。

| | volume | bind mount | tmpfs |
|---|---|---|---|
| 数据位置 | `/var/lib/docker/volumes/<name>/_data` | 宿主机任意路径 | 内存 |
| 生命周期 | 独立于容器，需显式删除 | 独立于容器，由宿主机管理 | 容器停止即消失 |
| 谁管理 | Docker | 你 | 内核 |
| 性能（Linux） | 原生 | 原生 | 最快（不落盘） |
| 性能（macOS） | 较快 | 慢 10 到 100 倍 | 快 |
| 备份 | 起临时容器 tar | 直接 tar 宿主机路径 | 不需要 |
| 跨主机迁移 | 需要导出导入 | 依赖宿主机目录结构 | 不需要 |
| 适合 | 数据库、应用数据 | 配置文件、开发时代码 | 缓存、临时文件、密钥 |

## volume：Docker 管的目录

```bash
docker volume create pgdata
docker run -d --name pg -v pgdata:/var/lib/postgresql/data postgres:16
```

数据实际存在 `/var/lib/docker/volumes/pgdata/_data`。这个目录的属主、权限由 Docker 在创建时设好，容器里的进程可以直接写。

**关键性质：volume 的生命周期和容器无关。**

```bash
docker rm -f pg              # 容器删了
docker volume ls             # pgdata 还在
docker run -d --name pg2 -v pgdata:/var/lib/postgresql/data postgres:16
# 数据还在
```

这正是「容器无状态、数据有状态」的实现方式。容器可以随便删，数据在卷里。

要删卷必须显式：

```bash
docker volume rm pgdata
```

或者用 `docker rm -v`（删容器时一起删匿名卷，注意**只对匿名卷有效**，命名卷不受影响）。

这个区别很重要：`docker rm -v` 不会删命名卷，所以 `docker compose down -v` 才是危险的——它会把 compose 文件里定义的命名卷也删掉。

## 匿名卷：那个没名字的坑

```bash
docker run -d -v /var/lib/mysql mysql:8
```

没写冒号左边，Docker 会自动创建一个匿名卷，名字是一串 64 位 hash：

```bash
docker volume ls
# DRIVER    VOLUME NAME
# local     3f8a2b1c9d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a
```

匿名卷的问题：

- 名字不可读，不知道是哪个容器的
- 容器删了之后变成「孤儿卷」，`docker volume ls` 里越积越多
- `docker volume prune` 会删掉所有没被使用的卷——如果某个容器的匿名卷里存着数据，而容器恰好停了，就一起没了

`Dockerfile` 里的 `VOLUME /data` 也会产生匿名卷，而且更隐蔽——你甚至没在 `docker run` 里写 `-v`。

::: warn 生产环境禁用匿名卷
所有需要持久化的目录，都用命名卷或 bind mount。`docker volume prune` 之前先 `docker volume ls -f dangling=true` 看一眼有哪些孤儿卷，确认里面没有数据。
:::

## bind mount：直接挂宿主机目录

```bash
docker run -d -v /srv/app/config:/app/config:ro myapp
```

宿主机 `/srv/app/config` 直接出现在容器里的 `/app/config`，`ro` 表示只读。

这是开发时最常用的方式——改宿主机上的代码，容器里立刻生效，不用重新构建。

三个必须知道的细节：

**第一，`-v` 会自动创建宿主机目录，`--mount` 不会。**

```bash
docker run -v /nonexistent/path:/data alpine ls /data
# 正常，Docker 创建了 /nonexistent/path，属主 root

docker run --mount type=bind,source=/nonexistent/path,target=/data alpine ls /data
# docker: Error response from daemon: invalid mount config:
# bind source path does not exist
```

这个差异有实际意义：`--mount` 的严格性能在启动时就暴露「路径写错了」，而 `-v` 会静默创建一个空目录，应用启动后发现配置全是默认值。

**第二，bind mount 不做 UID 映射。**

容器里的进程以 UID 10001 运行，往 bind mount 的目录写文件，宿主机上看到的属主就是 10001。如果宿主机没有这个 UID，`ls -l` 显示数字：

```bash
ls -ln /srv/app/data
# drwxr-xr-x 2 10001 10001 4096 Dec  3 10:22 .
```

反过来，容器里的进程如果不是 root，就写不了宿主机上属主是 root 的目录，会报 `Permission denied`。这是「容器里写不了挂载目录」的最常见原因。

解决办法：让容器以宿主机上对应目录的 UID 运行（`--user $(id -u):$(id -g)`），或者提前 `chown` 好目录。

**第三，`:ro` 要写，别省。**

```bash
-v /etc/localtime:/etc/localtime:ro
```

配置文件、证书、时区文件这类「只读输入」，一律加 `:ro`。否则容器里的进程一旦有 bug 或者被入侵，能直接改宿主机的文件。

## tmpfs：只在内存里

```bash
docker run --tmpfs /tmp:size=64m,mode=1777 alpine
```

数据只在内存，容器停止就没了。适合三类场景：

- 临时文件（`/tmp`）
- 缓存（不关心丢失）
- 密钥（不希望落盘）

第三点值得强调。把密钥用 tmpfs 挂进容器，比用环境变量或文件更安全——它永远不会写到磁盘上，`docker inspect` 也看不到。

## 性能：Linux 上和你想的不一样

在 Linux 上，volume 和 bind mount 的性能差别很小（都在 5% 以内），因为两者最终都是本地文件系统。真正的差别在 macOS 和 Windows 上。

Docker Desktop 在 Mac 上跑在一个轻量虚拟机里。bind mount 的每次文件操作都要经过 `osxfs` 或 `VirtioFS` 这一层虚拟化转发，延迟增加一个数量级：

```text
操作            原生 ext4    bind mount（Mac）    volume（Mac）
创建 10000 个小文件   1.2s        38s                2.1s
npm install（600 包） 18s         4分20秒            22s
```

这就是「Mac 上跑 `npm install` 特别慢」的原因——`node_modules` 在 bind mount 里。

解决办法：把 `node_modules` 放在容器自己的 volume 里，只把源码 bind mount 进去：

```yaml
services:
  app:
    image: node:20
    working_dir: /app
    volumes:
      - .:/app                    # 源码，实时同步
      - node_modules:/app/node_modules   # 依赖，放在卷里，快
volumes:
  node_modules:
```

这样源码改动立刻可见，而依赖的读写走 volume，速度接近原生。

## 一个完整的 compose 示例

```yaml
services:
  app:
    build: .
    volumes:
      - ./config:/app/config:ro          # 配置只读
      - appdata:/app/data                # 应用数据，命名卷
      - /tmp                             # 匿名卷，临时文件
    tmpfs:
      - /run/secrets:size=1m             # 密钥，只在内存
  db:
    image: postgres:16
    volumes:
      - pgdata:/var/lib/postgresql/data
      - ./init.sql:/docker-entrypoint-initdb.d/init.sql:ro
volumes:
  appdata:
  pgdata:
```

这个例子里四种挂载都用上了：只读配置、命名卷、匿名卷、tmpfs。

## 备份与恢复

**volume 的备份**要起一个临时容器，把卷挂进去，打包：

```bash
docker run --rm \
  -v pgdata:/data:ro \
  -v $(pwd):/backup \
  alpine tar czf /backup/pgdata-$(date +%F).tar.gz -C /data .
```

恢复反过来：

```bash
docker run --rm \
  -v pgdata:/data \
  -v $(pwd):/backup \
  alpine sh -c "cd /data && tar xzf /backup/pgdata-2026-12-03.tar.gz"
```

注意备份时加 `:ro`，避免意外修改。恢复时不加。

**bind mount 的备份**简单得多，直接 tar 宿主机路径：

```bash
tar czf appdata-$(date +%F).tar.gz -C /srv/app data/
```

这也是 bind mount 的一个优势：备份工具、监控、审计都能直接访问，不需要通过 Docker。

## 跨主机迁移

volume 不能直接 `scp` 走——它的路径包含 Docker 内部结构，而且 `_data` 目录的属主可能是容器 UID。

正确做法是用上面的 `tar` 方式导出，在目标机器上导入。或者干脆用支持分布式的存储驱动（NFS、CephFS），让多台机器挂同一个卷。

后者在 Swarm 和 K8s 里很常见，单机 Docker 用得少。

::: tip 一句话记住
volume 是「Docker 管的数据」，bind mount 是「你管的数据」，tmpfs 是「不落盘的数据」。容器可以随便删，但这三种挂载的删除语义完全不同——尤其别在生产机上敲 `docker volume prune`。
:::
