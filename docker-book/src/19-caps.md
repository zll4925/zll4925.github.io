# 第十九章　capabilities 与 seccomp：把 root 拆开

::: note 本章要回答
Docker 默认给容器 14 个 capabilities，这些分别是干什么的？为什么 `CAP_SYS_ADMIN` 被叫做「新的 root」？一个程序到底需要哪些 cap，怎么查出来？
:::

## root 不是一个开关，是四十一个开关

传统 Unix 的权限模型是二元的：要么是 root（UID 0，什么都能做），要么不是。

Linux 从 2.2 开始引入 **capabilities**，把 root 的特权拆成一组独立的位。每个位代表一类操作：

```text
CAP_CHOWN            改文件属主
CAP_DAC_OVERRIDE     绕过文件读写权限检查
CAP_NET_BIND_SERVICE 绑定 1024 以下的端口
CAP_NET_RAW          使用原始套接字（ping、抓包）
CAP_SYS_ADMIN        挂载、设置 namespace、大量系统管理操作
CAP_SYS_PTRACE       跟踪其他进程（调试器）
CAP_SYS_MODULE       加载内核模块
...
```

Linux 5.9 之后一共 **41 个**。一个进程的 capabilities 是这 41 位的位图。

关键点：**root 之所以「什么都能做」，是因为它拥有全部 41 个位。** 如果把某些位拿掉，root 就做不了对应的事——但仍然是 root。

这就给了「以 root 运行但削权」的可能。

## Docker 默认给的 14 个

Docker 启动容器时，给的不是全部 41 个，而是精选的 14 个：

| capability | 允许什么 | 为什么给 |
|---|---|---|
| `CHOWN` | 改文件属主 | 装包、改配置常用 |
| `DAC_OVERRIDE` | 绕过文件权限 | 同上 |
| `FOWNER` | 改非自己拥有的文件 | 同上 |
| `FSETID` | 保留 setuid 位 | 同上 |
| `KILL` | 杀任意进程 | 容器内需要 |
| `SETGID` / `SETUID` | 切换 UID/GID | 降权启动需要 |
| `SETPCAP` | 修改 capabilities | 降权需要 |
| `NET_BIND_SERVICE` | 绑 1024 以下端口 | 监听 80/443 |
| `NET_RAW` | 原始套接字 | `ping` 需要 |
| `SYS_CHROOT` | `chroot` | 某些启动脚本用 |
| `MKNOD` | 创建设备文件 | 少见但保留 |
| `AUDIT_WRITE` | 写审计日志 | 内核审计 |
| `SETFCAP` | 设置文件 capabilities | 装包时用 |

查一个容器实际有哪些：

```bash
docker run --rm alpine grep Cap /proc/self/status
# CapInh: 0000000000000000
# CapPrm: 00000000a80425fb
# CapEff: 00000000a80425fb
# CapBnd: 00000000a80425fb
```

那个十六进制数就是位图。解码：

```bash
capsh --decode=00000000a80425fb
# 0x00000000a80425fb=cap_chown,cap_dac_override,cap_fowner,cap_fsetid,
# cap_kill,cap_setgid,cap_setuid,cap_setpcap,cap_net_bind_service,
# cap_net_raw,cap_sys_chroot,cap_mknod,cap_audit_write,cap_setfcap
```

14 个，和表格对得上。

## 四个字段的含义

`/proc/self/status` 里有四个 Cap 字段，容易搞混：

| 字段 | 含义 |
|---|---|
| `CapInh` | 可继承的（exec 时传给子进程） |
| `CapPrm` | 当前允许的（进程真正拥有的） |
| `CapEff` | 当前生效的（实际能用的） |
| `CapBnd` | 边界（这套能力最多能给到哪） |

通常 `Prm` 和 `Eff` 相同。`Bnd` 是「上限」——即使你 `cap-add`，也不能超过 `Bnd`。

Docker 默认的 `Bnd` 就是那 14 个，所以容器里再怎么提权也拿不到 `SYS_ADMIN`。

## `CAP_SYS_ADMIN`：为什么叫「新的 root」

这一个 capability 包含了太多东西：

```text
mount / umount
设置 namespace（unshare、setns）
访问 /dev 下的设备
修改 AppArmor 策略
设置 hostname
调用 quotactl（磁盘配额）
使用 fanotify
...
```

因为它的能力范围太广，Linux 社区一直有「拆分 SYS_ADMIN」的提案，但至今没有完成。结果是：**给了 `SYS_ADMIN`，几乎等于给了 root。**

```bash
docker run --cap-add=SYS_ADMIN alpine
```

这个容器可以：

- 挂载宿主机的 `/dev/sda1` 到容器里（如果设备文件存在）
- 用 `unshare` 创建新的 user namespace，然后在里面获得完整权限
- 修改 cgroup 配置

所以 `--cap-add=SYS_ADMIN` 的风险等级应该按 `--privileged` 来评估。

同样的高危 cap 还有：

| capability | 能做什么 | 风险 |
|---|---|---|
| `SYS_ADMIN` | 挂载、namespace、设备 | 极高 |
| `SYS_PTRACE` | 跟踪任意进程，读写其内存 | 高（可注入代码） |
| `SYS_MODULE` | 加载内核模块 | 极高（直接改内核） |
| `NET_ADMIN` | 改网络配置、iptables | 中高（可劫持流量） |
| `DAC_READ_SEARCH` | 读任意文件（绕过权限） | 高 |
| `BPF` | 加载 eBPF 程序 | 高（可挂内核钩子） |

## 最小权限的实践方法

原则很简单：**先全丢，再逐个加回。**

```bash
docker run --cap-drop=ALL --cap-add=NET_BIND_SERVICE nginx
```

然后看它报什么错，补什么 cap。

具体怎么知道一个程序需要哪些 cap？三种方法。

**方法一：看它启动时用了什么。**

```bash
# 在容器里跑 strace，看有没有 EPERM
strace -f -e trace=capset,setuid,setgid ./app 2>&1 | grep -i "eperm\|cap"
```

**方法二：逐步减，看什么时候坏。**

```bash
# 先 --cap-drop=ALL，跑一遍，记录报错
docker run --cap-drop=ALL myapp
# 报 "operation not permitted" 时，看是哪个操作
```

**方法三：用 `getcap` 看二进制文件需要的 cap。**

```bash
getcap -r / 2>/dev/null
# /usr/bin/ping cap_net_raw=ep
# /usr/bin/traceroute cap_net_raw=ep
```

这个命令列出「通过文件 capability 而不是 UID 获得特权」的程序。`ping` 就是典型——它不需要 root，只需要 `NET_RAW`。

## seccomp：限制系统调用

capabilities 管的是「特权操作」，seccomp 管的是「能调用哪些系统调用」。

Docker 默认加载一个 seccomp profile，禁用了大约 **44 个** 系统调用，包括：

```text
add_key, keyctl, request_key     ← 内核密钥环，容器用不到
mount, umount2                   ← 挂载（除非有 SYS_ADMIN）
ptrace                           ← 调试（部分允许）
bpf                              ← eBPF
kexec_load                       ← 加载新内核
init_module, finit_module        ← 加载内核模块
perf_event_open                  ← 性能计数器（有信息泄露风险）
userfaultfd                      ← 用户态缺页处理（有利用价值）
```

被禁用的 syscall 调用时返回 `EPERM`（而不是 `ENOSYS`），程序会看到「operation not permitted」。

查看当前容器的 seccomp 状态：

```bash
docker run --rm alpine grep Seccomp /proc/self/status
# Seccomp: 2
# Seccomp_filters: 1
```

`2` 表示 SECCOMP_MODE_FILTER（BPF 过滤），`0` 表示未启用。

关闭 seccomp（不推荐）：

```bash
docker run --security-opt seccomp=unconfined myapp
```

自定义 profile：

```json
{
  "defaultAction": "SCMP_ACT_ERRNO",
  "architectures": ["SCMP_ARCH_X86_64"],
  "syscalls": [
    {
      "names": ["read", "write", "open", "close", "stat", "fstat",
                "mmap", "mprotect", "munmap", "brk", "exit_group"],
      "action": "SCMP_ACT_ALLOW"
    }
  ]
}
```

```bash
docker run --security-opt seccomp=/path/to/profile.json myapp
```

`SCMP_ACT_ERRNO` 是默认拒绝，只放行列出的。这种「白名单」模式的防护效果最好，但配置成本高——一个正常的程序会调用上百个 syscall。

实践中更常见的是「用默认 profile，额外禁用几个高危的」：

```json
{
  "defaultAction": "SCMP_ACT_ALLOW",
  "syscalls": [
    {
      "names": ["ptrace", "bpf", "userfaultfd"],
      "action": "SCMP_ACT_ERRNO"
    }
  ]
}
```

## 三个层次的组合

```bash
docker run \
  --user 10001:10001 \
  --cap-drop=ALL \
  --cap-add=NET_BIND_SERVICE \
  --security-opt no-new-privileges \
  --read-only \
  --tmpfs /tmp \
  myapp
```

这五条组合起来：

| 参数 | 防什么 |
|---|---|
| `--user` | 不以 root 运行 |
| `--cap-drop=ALL` | 没有任何特权 |
| `--cap-add` | 只补必需的一个 |
| `no-new-privileges` | 禁止通过 setuid 提权 |
| `--read-only` | 不能改文件系统 |

`no-new-privileges` 值得单独说。它设置内核的 `PR_SET_NO_NEW_PRIVS` 位，效果是「这个进程及其子进程，永远不能通过 execve 获得新特权」。

挡住的是 setuid 二进制（比如 `/usr/bin/passwd`）和文件 capability。即使容器里有这类文件，也提不了权。

## 一个权衡

这套配置的代价是排障变难：

```bash
# 想 exec 进去看看，发现没有 shell
docker exec -it app sh
# OCI runtime exec failed: exec failed: unable to start container process:
# exec: "sh": executable file not found in $PATH
```

distroless 镜像本来就没有 shell。这时候要么用 `kubectl debug` 的临时容器（K8s），要么用 `docker run --pid=container:app --net=container:app` 挂一个调试容器进去。

安全性和可运维性永远是一对矛盾。我的建议是：**生产环境全开，预发环境开一半，开发环境只开 `--user` 和 `--cap-drop=ALL`。**

::: tip 一句话记住
capabilities 把 root 拆成 41 个开关，Docker 默认给 14 个。`SYS_ADMIN`、`SYS_PTRACE`、`SYS_MODULE` 这三个等价于半个 root，任何场景下加它们之前都要想清楚。
:::
