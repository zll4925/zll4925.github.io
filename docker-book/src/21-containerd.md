<!-- part: 第七部分　运行时与编排衔接 -->

# 第二十一章　containerd、CRI 与 dockershim 的移除

::: note 本章要回答
「K8s 1.24 之后不能用 Docker 了」这句话对吗？为什么节点上 `docker ps` 看不到 Pod？`crictl` 和 `docker` 有什么区别？
:::

## 一句话结论

「K8s 不能用 Docker 了」是**错的**。

准确的说法是：**K8s 不再通过 Docker 的 API 来管理容器，改为直接对接符合 CRI 标准的运行时（通常是 containerd）。**

镜像仍然兼容。你用 `docker build` 构建的镜像，在 K8s 1.24+ 上照样能跑，因为镜像格式是 OCI 标准，不是 Docker 私有的。

这个区别很重要：换掉的是「运行时接口」，不是「镜像格式」。

## 调用链的变化

**1.24 之前：**

```text
kubelet
  │  CRI
  ▼
dockershim（kubelet 内置的一个适配层）
  │  Docker API
  ▼
dockerd
  │  containerd API
  ▼
containerd
  │  OCI
  ▼
runc
  │
  ▼
容器进程
```

**1.24 之后：**

```text
kubelet
  │  CRI
  ▼
containerd（或 CRI-O）
  │  OCI
  ▼
runc
  │
  ▼
容器进程
```

少了 `dockershim` 和 `dockerd` 两层。

注意 `dockerd` 本来就在用 `containerd`——Docker 从 2017 年就把容器生命周期管理拆给了 containerd，自己只保留镜像构建、网络、卷、CLI 这些上层功能。

所以「移除 dockershim」的本质是：**跳过 Docker 的上层，直接和它下面的 containerd 说话。**

## 为什么要移除

三个原因：

**第一，维护负担。** `dockershim` 是 kubelet 里的一段特殊代码，专门为了兼容 Docker 的 API。Docker 不走 CRI，所以需要一层翻译。这层代码由 K8s 团队维护，但 Docker 的 API 由 Docker 公司演进，两边节奏不一致。

**第二，多一层调用。** 每次创建容器，kubelet → dockershim → dockerd → containerd → runc，四跳。去掉中间两层，延迟更低，故障点更少。

**第三，生态分裂。** CRI 是 K8s 定义的接口，containerd、CRI-O、以及后来的各种运行时都实现了它。继续维护一个只服务 Docker 的特例，不符合「标准化」的方向。

时间线：

```text
2016  CRI 接口引入
2020  K8s 1.20 标记 dockershim 废弃
2022  K8s 1.24 正式移除
```

## 现在节点上怎么排查容器

这是运维现场最常见的困惑。

**问题：** 在 K8s 1.24+ 的节点上执行 `docker ps`，看不到任何 Pod。

```bash
docker ps
# CONTAINER ID   IMAGE   COMMAND   CREATED   STATUS   PORTS   NAMES
# （空的，即使节点上跑着 40 个 Pod）
```

**原因：** Pod 的容器是由 containerd 直接创建的，不经过 dockerd。`docker ps` 查的是 dockerd 的记录，自然看不到。

**解法一：`crictl`**

```bash
crictl ps
# CONTAINER   IMAGE   CREATED   STATE   NAME   ATTEMPT   POD ID
# a8b1c2d3e4f5  nginx  2 hours ago  Running  web  0  3f8a...
```

`crictl` 是 CRI 的命令行客户端，直接和容器运行时对话。它支持 `ps`、`logs`、`exec`、`inspect`、`images` 等常用操作。

配置它连哪个运行时：

```bash
# /etc/crictl.yaml
runtime-endpoint: unix:///run/containerd/containerd.sock
image-endpoint: unix:///run/containerd/containerd.sock
timeout: 10
```

**解法二：`nerdctl`**

```bash
nerdctl -n k8s.io ps
```

`nerdctl` 是 containerd 的「Docker 兼容」CLI，命令和 `docker` 几乎一样。`-n k8s.io` 指定命名空间——K8s 的容器在 `k8s.io` 这个 namespace 里，和 containerd 自己的 `default` 分开。

**解法三：`crictl` 的常用命令对照**

| docker | crictl | 说明 |
|---|---|---|
| `docker ps` | `crictl ps` | 只看运行中的 |
| `docker ps -a` | `crictl ps -a` | 包括已退出 |
| `docker logs <id>` | `crictl logs <id>` | 日志 |
| `docker exec -it <id> sh` | `crictl exec -it <id> sh` | 进容器 |
| `docker inspect <id>` | `crictl inspect <id>` | 详情 |
| `docker images` | `crictl images` | 镜像列表 |
| `docker stats` | `crictl stats` | 资源使用 |

一个重要的差异：`crictl` 的容器 ID 是**容器级别**的，一个 Pod 通常有多个容器（业务容器 + pause 容器）。而 `docker ps` 在旧版本里看到的是整个 Pod。

## 镜像还能用 `docker build` 吗

能。三种方式并存：

```bash
# 1) 本地构建，推到仓库，节点拉取
docker build -t registry/app:v1 .
docker push registry/app:v1

# 2) 用 buildkit / buildx 构建多架构镜像
docker buildx build --platform linux/amd64,linux/arm64 -t registry/app:v1 --push .

# 3) 用 kaniko / buildah 在集群内构建（不需要 Docker daemon）
kaniko --destination registry/app:v1
```

镜像的格式是 **OCI Image Spec**，由 Docker 主导制定但已经标准化。`docker build`、`buildah`、`kaniko`、`buildkit` 产出的都是符合这个规范的镜像，任何 CRI 运行时都能跑。

所以「Docker 不能用了」这个说法，混淆了两件事：

| 说法 | 对不对 |
|---|---|
| K8s 不再用 Docker 作为容器运行时 | 对 |
| Docker 构建的镜像不能在 K8s 跑 | 错 |
| 节点上不能用 `docker` 命令排查 | 对（要用 `crictl`） |
| `Dockerfile` 不能用了 | 错 |

## containerd 和 dockerd 的关系

很多人以为这是两个竞争产品。不是。

```text
dockerd
  ├── 镜像构建（BuildKit）
  ├── 镜像分发（pull/push）
  ├── 网络（bridge、overlay）
  ├── 卷管理
  ├── Docker API
  └── containerd  ← 容器生命周期管理
        └── runc
```

`dockerd` 是「全家桶」，`containerd` 是其中的「容器管理」那部分。装 Docker 的时候，containerd 会一起装上。

所以一个装了 Docker 的机器，`containerd` 也在跑：

```bash
systemctl status containerd
systemctl status docker
```

K8s 只是选择直接和 `containerd` 对话，绕开 `dockerd`。

## CRI 是什么

CRI（Container Runtime Interface）是 K8s 定义的一组 gRPC 接口，包含两个服务：

```text
RuntimeService
  ├── RunPodSandbox       创建 Pod 的网络和命名空间（pause 容器）
  ├── CreateContainer     创建容器
  ├── StartContainer      启动
  ├── StopContainer       停止
  ├── RemoveContainer     删除
  ├── ExecSync / Exec     执行命令
  ├── ListContainers      列表
  └── ...

ImageService
  ├── PullImage           拉镜像
  ├── RemoveImage         删镜像
  ├── ListImages          列表
  └── ImageStatus         查状态
```

任何实现了这两个服务的运行时，都能被 K8s 使用。目前主流的三个：

| 运行时 | 特点 | 用在哪 |
|---|---|---|
| containerd | 功能全、生态好、Docker 也在用 | 大多数集群 |
| CRI-O | 专为 K8s 设计，更轻 | OpenShift |
| Kata Containers | 每个 Pod 一个轻量 VM | 强隔离场景 |

## 一个常见的迁移问题

从 Docker 运行时迁移到 containerd 时，会遇到这几件事：

**第一，cgroup driver 要改。**

Docker 默认用 `cgroupfs`，containerd 默认用 `systemd`。不一致会导致 kubelet 起不来：

```text
failed to run Kubelet: misconfiguration: kubelet cgroup driver: "systemd"
is different from docker cgroup driver: "cgroupfs"
```

改 containerd 配置：

```toml
# /etc/containerd/config.toml
[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]
  SystemdCgroup = true
```

**第二，镜像的存储位置变了。**

Docker 的镜像在 `/var/lib/docker`，containerd 的在 `/var/lib/containerd`。迁移后原来的本地镜像没了，需要重新拉。

**第三，`docker` 命令的脚本要改。**

很多运维脚本里有 `docker ps | grep`、`docker logs`，迁移后全部失效，要换成 `crictl`。

**第四，日志路径变了。**

Docker 的容器日志在 `/var/lib/docker/containers/<id>/<id>-json.log`，containerd 的在 `/var/log/pods/<namespace>_<pod>_<uid>/<container>/`。如果日志采集器按路径抓，要改配置。

::: tip 一句话记住
K8s 1.24 移除的是 dockershim（一层适配代码），不是 Docker 镜像。镜像格式是 OCI 标准，谁都认；但节点上排查要用 `crictl`，`docker ps` 看不到 Pod。
:::
