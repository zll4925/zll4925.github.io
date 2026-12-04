<!-- part: 第一部分　容器到底轻在哪 -->

# 第一章　容器不是小虚拟机，是一个被约束的进程

::: note 本章要回答
容器和虚拟机的差别到底在哪一层？为什么容器里 `free -h` 看到的是宿主机的内存？能不能不用 Docker，手工造一个容器出来？
:::

## 虚拟机隔离的是硬件，容器隔离的是视图

先看两者启动时发生了什么。

启动一台虚拟机，流程是：Hypervisor 分配虚拟 CPU 和内存 → 加载客户机内核 → 客户机内核初始化驱动 → 挂载根文件系统 → 启动 init。这中间有一个完整的操作系统引导过程，所以耗时以秒计（优化过的也能到几百毫秒，但那是特例）。

启动一个容器，流程是：内核创建一个新进程 → 给这个进程设置一组 namespace → 给它套上 cgroup 限制 → 把它的根目录切到镜像的合并目录 → execve 目标程序。**没有引导过程，因为不需要引导——内核已经在了。**

```text
虚拟机                              容器
┌──────────────────────┐            ┌──────────────────────┐
│  App A               │            │  App A     App B     │
├──────────────────────┤            ├──────────────────────┤
│  Bins/Libs           │            │  Bins/Libs Bins/Libs │
├──────────────────────┤            ├──────────────────────┤
│  Guest OS（完整内核）│            │  Docker Engine       │
├──────────────────────┤            ├──────────────────────┤
│  Hypervisor          │            │  Host OS（共享内核） │
├──────────────────────┤            ├──────────────────────┤
│  Host OS             │            │  Hardware            │
├──────────────────────┤            └──────────────────────┘
│  Hardware            │
└──────────────────────┘
```

差别一目了然：虚拟机每台都有自己的内核，容器共用宿主机的内核。这一条差别派生出后面所有的差别——启动快、密度高、镜像小，以及「内核版本必须兼容」「容器逃逸等于拿到宿主机」。

## namespace：让它看不见

Linux 内核提供了七种 namespace。Docker 默认全部启用（cgroup namespace 在 cgroup v2 下默认开启）。

| namespace | 隔离的东西 | 不隔离的东西 |
|---|---|---|
| `mnt` | 挂载点列表、`/proc/mounts` | 底层块设备 |
| `pid` | 进程 ID 编号空间、`ps` 能看到谁 | 宿主机仍能看到全部进程 |
| `net` | 网卡、路由表、iptables、端口空间 | 物理网卡（通过 veth 接入） |
| `ipc` | System V IPC、POSIX 消息队列 | — |
| `uts` | hostname、domainname | — |
| `user` | UID/GID 映射、capabilities | 默认不开启 |
| `cgroup` | cgroup 层级视图 | 实际配额由父 cgroup 决定 |

注意第三列。namespace 只做**视图隔离**，不做资源隔离。`pid` namespace 让容器里的 `ps` 只看到自己的进程，但宿主机上 `ps` 依然能看到容器里的进程，只是 PID 不同。

验证一下。宿主机上启动一个容器：

```bash
docker run -d --name demo nginx:alpine
docker inspect -f '{{.State.Pid}}' demo
# 3847
```

在宿主机上看这个 PID：

```bash
ps -p 3847 -o pid,ppid,comm
#   PID  PPID COMMAND
#  3847  3821 nginx
```

进容器里看：

```bash
docker exec demo ps aux
# PID   USER     TIME  COMMAND
#     1 root      0:00 nginx: master process nginx -g daemon off;
#    31 nginx     0:00 nginx: worker process
```

同一个进程，宿主机上是 3847，容器里是 1。这不是两个进程，是一个进程的两套编号。`/proc` 在 `pid` namespace 里被重新映射了。

## cgroups：让它用不了太多

namespace 解决「看不见」，cgroups 解决「用不多」。

cgroup（control group）是内核的一套资源计量与限制机制。它是一棵树，每个节点可以设置配额，子节点继承父节点的约束。

cgroup v2 下，Docker 为每个容器在 `/sys/fs/cgroup/system.slice/docker-<id>.scope/` 建一个目录。里面是一堆伪文件，读写即配置：

```bash
# 限制为 1 个 CPU（每 100ms 周期内最多用 100ms）
cat /sys/fs/cgroup/system.slice/docker-*/cpu.max
# 100000 100000

# 内存上限 512MB
cat /sys/fs/cgroup/system.slice/docker-*/memory.max
# 536870912

# 当前用量
cat /sys/fs/cgroup/system.slice/docker-*/memory.current
# 187432960
```

三个最常打交道的控制器：

| 控制器 | 管什么 | 关键文件 |
|---|---|---|
| `cpu` | CPU 时间分配与上限 | `cpu.max`、`cpu.weight`、`cpu.stat` |
| `memory` | 内存用量与上限 | `memory.max`、`memory.current`、`memory.events` |
| `pids` | 进程/线程数上限 | `pids.max`、`pids.current` |

`pids` 这个控制器值得单独提一句。它限制的是「这个 cgroup 里能有多少个任务（进程+线程）」。默认不限制，但一旦你设了，一个疯狂 fork 的程序会被挡住而不是拖垮整台机器：

```bash
docker run --pids-limit 100 nginx:alpine
```

这是防 fork bomb 最直接的手段。

## 手工造一个容器

理解了上面两节，就能不用 Docker 造一个容器出来。整个过程只有四步。

::: warn 需要 root
下面的命令需要 root 权限，而且会改变当前 shell 的 namespace。建议在虚拟机或一次性环境里做，不要在生产机上试。
:::

**第一步：创建新的 namespace 并 fork**

```bash
unshare --pid --net --mount --uts --ipc --fork --mount-proc /bin/bash
```

`--fork` 是必须的：`unshare` 自己先进入新 namespace，再 fork 出子进程。没有 `--fork` 的话，新 PID namespace 里的第一个进程会是 `unshare` 本身，而它一退出整个 namespace 就没了。

`--mount-proc` 会重新挂载 `/proc`，否则 `ps` 读到的还是宿主机的进程表。

执行完，`ps aux` 里只剩 bash 自己，`hostname` 可以随便改，`ip link` 只能看到一张 down 掉的 `lo`。

**第二步：准备一个根文件系统**

namespace 只隔离了视图，根文件系统还是宿主机的。需要一个独立的 rootfs：

```bash
mkdir -p /tmp/myroot
# 用 busybox 做一个最小 rootfs
docker export $(docker create busybox) | tar -C /tmp/myroot -xf -
```

**第三步：切根**

```bash
# 老办法
chroot /tmp/myroot /bin/sh

# 更彻底的办法（runc 用的就是这个）
# pivot_root 会把旧根挂到新根下面，然后卸载掉
```

`chroot` 只是改变进程看到的 `/`，但进程仍然可以通过已经打开的 fd 或者 `..` 逃出去。`pivot_root` 更严格，它把旧根整体移走并卸载，进程没有退路。

**第四步：套上 cgroup 限制**

```bash
mkdir /sys/fs/cgroup/demo
echo "200000 100000" > /sys/fs/cgroup/demo/cpu.max     # 2 核
echo "268435456" > /sys/fs/cgroup/demo/memory.max      # 256MB
echo $$ > /sys/fs/cgroup/demo/cgroup.procs
```

到这里，你就有了一个「容器」：独立的 PID、网络、挂载、主机名，独立的根文件系统，被限制在 2 核 256MB。

Docker 做的事，本质就是把这四步自动化，再加上镜像分发、网络配置、日志收集。

## 为什么容器里的 `free` 和 `nproc` 不准

这是新手最常困惑的地方。容器限制 512MB，`free -h` 却显示宿主机有 32GB；限制 0.5 核，`nproc` 却显示 16。

原因是 `free` 和 `nproc` 读的是 `/proc/meminfo` 和 `/proc/cpuinfo`，而这两个文件由内核生成，反映的是**宿主机**的硬件，不是 cgroup 配额。`/proc` 没有被 cgroup 虚拟化。

要知道真实配额，得读 cgroup 文件：

```bash
# cgroup v2
cat /sys/fs/cgroup/memory.max
cat /sys/fs/cgroup/cpu.max

# cgroup v1（老系统）
cat /sys/fs/cgroup/memory/memory.limit_in_bytes
cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us
```

很多程序因此会误判自己的资源。JVM 在 JDK 8u191 之前完全不看 cgroup，直接按 `nproc` 和 `/proc/meminfo` 算默认堆大小——这就是「容器限制 512M，JVM 却按 32GB 机器去申请堆」的根源。第 17 章会详细讲这件事。

::: tip 一句话记住
容器 = 一个普通进程 + 一组 namespace（看不见）+ 一组 cgroup 限制（用不多）+ 一个独立的根文件系统。没有魔法，全是内核现成的能力。
:::
