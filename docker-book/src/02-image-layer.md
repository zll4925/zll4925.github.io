# 第二章　镜像是一摞只读层，不是一份文件快照

::: note 本章要回答
为什么在 Dockerfile 里删掉一个 500MB 的文件，镜像反而更大了？为什么十个基于 alpine 的镜像只占一份空间？`docker history` 里那些 `<missing>` 是什么？
:::

## 一层一层叠出来的文件系统

镜像不是压缩包。它是一组**只读层**的有序叠加，每一层只记录「相对下一层改了什么」。

`docker history` 能看到这个叠加过程，从上往下是「新的在上」：

```bash
docker history nginx:1.25 --format "table {{.Size}}\t{{.CreatedBy}}" --no-trunc | head -12
```

```text
SIZE      CREATED BY
0B        CMD ["nginx" "-g" "daemon off;"]
0B        STOPSIGNAL SIGQUIT
0B        EXPOSE 80
4.19kB    RUN /docker-entrypoint.sh nginx -v
8.19kB    COPY docker-entrypoint.sh / # buildkit
62.2MB    RUN set -x && groupadd --system --gid 101 nginx ...
54.3MB    RUN /bin/sh -c set -x && apt-get update && apt-get install ...
83.5MB    ADD file:0e8b1a1c... in /
```

八层，最下面的 83.5MB 是 Debian 基础系统，往上依次是 apt 装的依赖、创建 nginx 用户、拷贝启动脚本、安装 nginx 本体。

注意那些 `0B` 的层。`CMD`、`EXPOSE`、`STOPSIGNAL` 这些指令不改变文件系统，只写入镜像的元数据（config），所以不产生实际的层数据。它们仍然是「一层」，因为镜像的 config 是以层的方式链式存储的。

## 层的两个性质：内容寻址与不可变

每一层有一个 ID，这个 ID 是层内容的 SHA-256。这叫**内容寻址**（content-addressable）。它带来两个直接后果。

**第一，相同内容只存一份。**

十个镜像都用 `alpine:3.19` 作为基础层，这十个镜像在磁盘上共享同一份 7MB 的 alpine 层，不是十份 70MB。你在 `docker images` 里看到每个镜像都标着 7MB，但 `docker system df` 显示的总量会小得多：

```bash
docker system df -v
```

```text
Images space usage:

REPOSITORY    TAG      IMAGE ID       SIZE      SHARED SIZE   UNIQUE SIZE
app-a         latest   1a2b3c4d5e6f   142MB     7.05MB        135MB
app-b         latest   2b3c4d5e6f7a   138MB     7.05MB        131MB
app-c         latest   3c4d5e6f7a8b   151MB     7.05MB        144MB
```

`SHARED SIZE` 那一列就是共享的部分。三个镜像加起来「看起来」是 431MB，实际占用 7 + 135 + 131 + 144 = 417MB。

**第二，层不可变，只能新增。**

任何对文件系统的修改，都发生在最上面那层**可写层**（container layer）。这一层是容器启动时新建的，容器删掉就没了。下面所有层都是只读的，永远不会被修改。

## 删除一个文件，为什么镜像不变小

这是最反直觉的一条。

假设你有这样一个 Dockerfile：

```dockerfile
FROM debian:12
RUN apt-get update && apt-get install -y build-essential
RUN rm -rf /var/lib/apt/lists/*
```

第一层 `debian:12` 约 74MB。第二层装了 build-essential，约 340MB。第三层删掉了 apt 缓存，看起来省了 30MB。

但实际结果：镜像约 414MB，**比不删还大一点**。

原因在 overlayfs 的删除语义。删除一个位于下层（lowerdir）的文件，overlayfs 不能真的去改下层——下层是只读的、可能被其他镜像共享。它只能在上层（upperdir）创建一个特殊的**whiteout 文件**：一个主次设备号都是 0 的字符设备。

```bash
# 在 overlay2 的 upperdir 里能看到这些 0:0 的字符设备
ls -la /var/lib/docker/overlay2/<id>/diff/var/lib/apt/lists/
# c--------- 1 root root 0, 0 ... auxfiles
# c--------- 1 root root 0, 0 ... lock
```

读取时，overlayfs 看到这个标记，就把下层的同名文件「遮住」。文件数据一个字节都没少，只是看不见了。

所以：

```text
层 1  debian:12                    74MB   （含 /var/lib/apt/lists 的空目录）
层 2  apt-get install build-essential  340MB （写入 lists 缓存 + 装包）
层 3  rm -rf /var/lib/apt/lists/*   +几 KB （只是 whiteout 标记）
────────────────────────────────────────────
合计                                414MB
```

如果写成一条 `RUN`：

```dockerfile
RUN apt-get update \
 && apt-get install -y build-essential \
 && rm -rf /var/lib/apt/lists/*
```

那么「下载缓存 → 装包 → 删缓存」都发生在同一层里。同一层内部的删除是真的删除——因为这一层还没提交，文件系统操作直接生效。最终这一层只记录「装完的包」，缓存根本没进层。

这一条规则可以推广成一句：**同一个 `RUN` 里做的「先写后删」，才是真的删；跨 `RUN` 的删除，只是遮住。**

## overlay2 是怎么把层拼起来的

Docker 默认的存储驱动是 `overlay2`。它为每个运行中的容器在 `/var/lib/docker/overlay2/` 下建一个目录，结构是：

```text
/var/lib/docker/overlay2/<container-id>/
├── lower     # 一个文本文件，内容是所有只读层的短 ID，用 : 分隔
├── lowerdir  # 符号链接指向 lower
├── upper/    # 可写层，容器的所有修改都在这里
├── work/     # overlayfs 内部使用的临时目录
└── merged/   # 挂载点，容器看到的根文件系统
```

挂载时，内核把 `lowerdir` 列表（从新到旧）和 `upperdir` 一起传给 overlayfs：

```bash
mount -t overlay overlay \
  -o lowerdir=/l/ABC:/l/DEF:/l/GHI,upperdir=/.../upper,workdir=/.../work \
  /.../merged
```

读取一个文件时，overlayfs **从最上层往下找，找到第一个就停**。这就是为什么「上层能遮住下层」。

写入一个已存在的文件时，触发**写时复制**（copy-up）：内核先把整个文件从下层复制到上层，然后在副本上修改。注意是**整个文件**，不是只复制要改的那几个字节。

这一点有实际后果。一个 2GB 的数据库文件，你在容器里改一个字节，内核会先复制 2GB。所以数据库这类「大文件频繁随机写」的场景，绝不能用容器可写层存数据——必须用 volume（第 8、9 章细讲）。

`lowerdir` 的长度有限制。老内核（4.19 之前）单个 `lowerdir` 参数最多 128 层，而 overlayfs 的查找是**线性**的：读一个文件，最坏情况要穿过所有层。层数越多，文件打开越慢。

实践建议：**层数控制在 20 层以内**。合并相邻的 `RUN`，把不常变的放前面。

## 镜像 ID、层 ID、digest 是三样东西

这三个概念经常被混用。

| 名称 | 是什么 | 怎么算 | 会变吗 |
|---|---|---|---|
| 层 ID | 单个层的标识 | `sha256(层内容)` | 内容不变就不变 |
| 镜像 ID | 镜像 config 的哈希 | `sha256(config JSON)` | 任何一层变、任何元数据变都会变 |
| RepoDigest | 仓库里的 manifest 摘要 | `sha256(manifest)` | 推送后由仓库计算 |

`docker images` 显示的 `IMAGE ID` 是镜像 ID（截断的）。`docker pull nginx@sha256:xxx` 里的那个是 manifest digest。

这里有个重要的安全含义：**tag 是可变的，digest 不是。**

```bash
docker pull nginx:1.25              # 明天可能指向另一个镜像
docker pull nginx@sha256:a8b1c2...  # 永远是同一个
```

生产环境用 digest 而不是 tag，原因在第 20 章会展开。

## 一个能验证全部结论的小实验

```bash
# 1) 看层数与总大小
docker image inspect nginx:1.25 --format '{{len .RootFS.Layers}} layers'
# 8 layers

# 2) 看每层的大小
docker history nginx:1.25 --format "{{.Size}}\t{{.ID}}" --no-trunc

# 3) 验证「共享层」
docker pull nginx:1.25-alpine
docker system df -v | head -20
# 两个 nginx 镜像的 SHARED SIZE 会体现出共同的基础层

# 4) 验证「删除只是 whiteout」
docker run --rm -it debian:12 bash -c \
  'dd if=/dev/zero of=/tmp/big bs=1M count=500 && rm /tmp/big && ls -la /tmp'
# 容器内 /tmp 是空的，但这不影响镜像大小——
# 因为这是可写层，容器删掉就没了
```

::: tip 一句话记住
镜像是一摞只读层，层只增不减。跨层的删除只是盖了个「此处无文件」的牌子，数据还在下面。要真删，必须在同一层里完成「写」和「删」。
:::
