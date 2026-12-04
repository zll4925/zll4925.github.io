<!-- part: 第四部分　容器与云原生：隔离、权限与策略 -->
# 第 15 章　容器不是沙箱

「容器是轻量级虚拟机」——这句话误导了整整一代人。

容器不是虚拟机。它和宿主机**共享同一个内核**。这意味着内核里的任何漏洞，都可能成为从容器跳到宿主机的通道。

这一章讲清楚：容器到底隔离了什么、哪些配置等于「没隔离」、以及怎么检测一个容器是否危险。

## 15.1 隔离靠什么

容器用 Linux 的两个机制做隔离：

```text
namespace   隔离「看得见什么」
cgroup      隔离「能用多少」
```

### namespace 的七种

| namespace | 隔离的内容 | 不加会怎样 |
|---|---|---|
| PID | 进程 ID | 容器里能看到宿主机所有进程 |
| NET | 网络栈 | 共享宿主机网络和端口 |
| MNT | 挂载点 | 能看到宿主机文件系统 |
| UTS | 主机名 | 共享 hostname |
| IPC | 进程间通信 | 能访问宿主机的共享内存 |
| USER | 用户 ID | 容器内 root = 宿主机 root |
| CGROUP | cgroup 视图 | 能看到宿主机的资源限制 |

**关键是 USER namespace。** 默认情况下（Docker 不开启 userns-remap），容器里的 `root`（UID 0）**就是宿主机的 root**。

```bash
# 容器内
id
# uid=0(root) gid=0(root)

# 宿主机上，这个进程的 UID 也是 0
ps -o uid,cmd -p <容器内进程在宿主机的 PID>
# UID  CMD
#   0  /bin/sh
```

这就是为什么「容器逃逸」这么严重：**一旦你突破了 namespace，你就是宿主机的 root。**

### cgroup 限制什么

```text
CPU      能用多少核
内存      能用多少（超了 OOM Kill）
IO       读写带宽
PID      能起多少进程
```

cgroup 是「资源限制」，不是「安全隔离」。它能防「一个容器吃光宿主机资源」，但防不住逃逸。

## 15.2 五条逃逸路径

### 路径一：`--privileged`

```bash
docker run --privileged myimage
```

这个参数做了什么：

```text
✓ 所有 capabilities 全开
✓ 关闭 seccomp / AppArmor
✓ 挂载所有设备（/dev 全可见）
✓ 可以访问宿主机所有内核接口
```

**`--privileged` 等于「没有容器」。** 容器里的 root 可以直接挂载宿主机的磁盘：

```bash
# 容器内（privileged）
mount /dev/sda1 /mnt
chroot /mnt
# 现在是宿主机的 root shell
```

检测：

```bash
# 找所有 privileged 容器
docker ps -q | xargs docker inspect --format '{{.Name}} {{.HostConfig.Privileged}}' | grep true
```

K8s 里对应的是 `securityContext.privileged: true`，第 17 章讲怎么用 PSA 禁止。

### 路径二：挂载 `docker.sock`

```bash
docker run -v /var/run/docker.sock:/var/run/docker.sock myimage
```

看起来只是挂了个文件，实际上：**容器内的进程可以通过这个 socket 控制宿主机上的 Docker daemon。**

```text
→ 创建一个新容器，挂载宿主机根目录
→ chroot 进去
→ 拿到宿主机 root
```

`docker.sock` 是 root 等价物。挂了它，前面所有的隔离都白做。

检测：

```bash
docker ps -q | xargs docker inspect \
  --format '{{.Name}} {{range .Mounts}}{{.Source}} {{end}}' | grep docker.sock
```

### 路径三：`hostPath` 挂载敏感目录

```yaml
volumes:
- hostPath:
    path: /            # 挂宿主机根目录
  name: root
```

或者挂这些：

```text
/etc              改宿主机配置
/var/lib/docker   Docker 数据目录
/proc             读内核信息、改内核参数
/sys              设备与内核接口
/root             root 家目录（可能有密钥）
```

`/proc` 特别危险：挂了 `/proc/sys` 就能改内核参数，`kernel.core_pattern` 可以被改成执行任意程序。

### 路径四：危险 capabilities

Linux 把 root 的权限拆成了几十个 capability。默认 Docker 给了 14 个，其中几个很危险：

| capability | 能做什么 |
|---|---|
| `CAP_SYS_ADMIN` | 挂载文件系统、改 namespace——**事实上的 root** |
| `CAP_SYS_PTRACE` | 注入其它进程 |
| `CAP_NET_ADMIN` | 改网络配置、抓包 |
| `CAP_SYS_MODULE` | 加载内核模块——直接 root |
| `CAP_DAC_READ_SEARCH` | 绕过文件权限读任意文件 |
| `CAP_SYS_RAWIO` | 直接访问硬件 |

`CAP_SYS_ADMIN` 是最常见的「为了让它能跑」而加上的，加上之后基本等于 privileged。

检测：

```bash
docker ps -q | xargs docker inspect \
  --format '{{.Name}} {{.HostConfig.CapAdd}}'
```

### 路径五：内核漏洞

前面四条都是「配置问题」，这一条是「内核本身有洞」。

```text
Dirty COW (CVE-2016-5195)      写只读内存
Dirty Pipe (CVE-2022-0847)     写只读文件
runc 逃逸 (CVE-2019-5736)      覆盖宿主机 runc 二进制
cgroup v1 release_agent 逃逸    需要 CAP_SYS_ADMIN
```

这类漏洞没法靠配置防，只能：

```text
✓ 及时更新内核
✓ 用 gVisor / Kata Containers 这类「真沙箱」运行时
✓ 减少容器内的权限（即使有漏洞，也利用不了）
```

## 15.3 一个「安全容器」应该长什么样

```yaml
# K8s Pod 的安全配置
securityContext:
  runAsNonRoot: true          # 不允许 root
  runAsUser: 10001
  readOnlyRootFilesystem: true # 根文件系统只读
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]             # 丢掉所有 capability
    add: ["NET_BIND_SERVICE"] # 只加必要的
  seccompProfile:
    type: RuntimeDefault      # 默认 seccomp 规则
```

对应的 Docker 命令：

```bash
docker run \
  --user 10001:10001 \
  --read-only \
  --cap-drop ALL \
  --cap-add NET_BIND_SERVICE \
  --security-opt no-new-privileges \
  --security-opt seccomp=default.json \
  --pids-limit 100 \
  --memory 512m \
  myimage
```

逐条解释：

| 参数 | 作用 |
|---|---|
| `--user` | 不用 root 跑 |
| `--read-only` | 根文件系统只读，防止写 webshell |
| `--cap-drop ALL` | 丢掉所有特权 |
| `--security-opt no-new-privileges` | 禁止 setuid 提权 |
| `--security-opt seccomp` | 限制系统调用 |
| `--pids-limit` | 防 fork 炸弹 |

::: warn 只读根文件系统会带来什么
大部分镜像默认往 `/tmp`、`/var/cache`、`/run` 写东西，只读之后会报错。

解决：把这些目录挂成 `emptyDir` 或 `tmpfs`。

```yaml
volumeMounts:
- name: tmp
  mountPath: /tmp
- name: cache
  mountPath: /var/cache/nginx
volumes:
- name: tmp
  emptyDir: {}
- name: cache
  emptyDir: {}
```

改造一次有点麻烦，但收益很大：**即使应用被 RCE，攻击者也写不进 webshell。**
:::

## 15.4 seccomp：限制系统调用

容器共享内核，意味着容器里的进程能调用宿主机的所有系统调用（syscall）。内核的攻击面就是 syscall 的攻击面。

seccomp 允许你「只放行需要的 syscall」：

```json
{
  "defaultAction": "SCMP_ACT_ERRNO",
  "architectures": ["SCMP_ARCH_X86_64"],
  "syscalls": [
    {
      "names": ["read", "write", "open", "close", "stat", "fstat",
                "mmap", "mprotect", "munmap", "brk", "exit", "exit_group",
                "rt_sigaction", "rt_sigprocmask", "ioctl", "access",
                "pipe", "select", "sched_yield", "clone", "execve",
                "wait4", "kill", "uname", "fcntl", "getdents",
                "getcwd", "readlink", "gettimeofday", "getpid",
                "socket", "connect", "accept", "sendto", "recvfrom"],
      "action": "SCMP_ACT_ALLOW"
    }
  ]
}
```

```bash
docker run --security-opt seccomp=profile.json myimage
```

Docker 默认已经带了一个 seccomp 配置（禁止了 `mount`、`reboot`、`swapon` 等约 44 个危险 syscall）。**不要用 `--security-opt seccomp=unconfined` 关掉它。**

K8s 里用 `RuntimeDefault`：

```yaml
securityContext:
  seccompProfile:
    type: RuntimeDefault
```

## 15.5 检测：怎么发现危险容器

写一个检查脚本，把「危险配置」变成可执行的断言：

```python
import json, subprocess

def inspect_all():
    ids = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True).stdout.split()
    return [json.loads(subprocess.run(["docker", "inspect", i],
                                      capture_output=True, text=True).stdout)[0]
            for i in ids]

DANGEROUS_CAPS = {"SYS_ADMIN", "SYS_PTRACE", "SYS_MODULE", "DAC_READ_SEARCH", "SYS_RAWIO"}

def audit(c):
    name = c["Name"].lstrip("/")
    hc = c["HostConfig"]
    issues = []

    if hc.get("Privileged"):
        issues.append("privileged 模式")
    if hc.get("NetworkMode") == "host":
        issues.append("host 网络")
    if hc.get("PidMode") == "host":
        issues.append("host PID")

    caps = set(hc.get("CapAdd") or [])
    if caps & DANGEROUS_CAPS:
        issues.append(f"危险 capabilities: {caps & DANGEROUS_CAPS}")

    for m in c.get("Mounts") or []:
        src = m.get("Source", "")
        if "docker.sock" in src:
            issues.append("挂载 docker.sock")
        if src in ("/", "/etc", "/proc", "/sys", "/root", "/var/lib/docker"):
            issues.append(f"挂载敏感目录 {src}")

    if not c["Config"].get("User"):
        issues.append("以 root 运行")

    return name, issues

bad = 0
for c in inspect_all():
    name, issues = audit(c)
    if issues:
        bad += 1
        print(f"✗ {name}")
        for i in issues:
            print(f"    - {i}")
    else:
        print(f"✓ {name}")

print(f"\n{len(inspect_all())} 个容器，{bad} 个有风险")
```

这个脚本可以直接放进巡检。**大部分团队的输出会很吓人**——因为 `--privileged` 和 `docker.sock` 挂载在 CI、监控、日志采集这类场景里非常常见。

## 15.6 一个真实的权衡

严格的安全配置会让一些东西跑不起来。常见的冲突：

```text
监控 agent       需要 hostPID / hostPath 读 /proc
日志采集         需要挂载 /var/lib/docker/containers
CI runner        需要 docker.sock 跑 docker build
Nginx            需要 80 端口（<1024 需要 CAP_NET_BIND_SERVICE）
```

处理原则：**按信任级别分层，不要为了统一而降低所有容器的安全等级。**

```text
系统级组件（监控、日志）  单独命名空间，允许特权，但严格限制能拉取的镜像
业务应用                  严格模式，不允许任何特权
CI runner                 独立集群或独立节点，与生产隔离
```

**「哪些容器需要特权」这个问题，答案应该是「很少，且都在独立节点上」。**

## 小结

- 容器和宿主机共享内核，不是虚拟机
- 默认情况下容器内 root = 宿主机 root（没开 userns-remap）
- 五条逃逸路径：privileged、docker.sock、hostPath、危险 capability、内核漏洞
- `--privileged` 等于没有容器
- `docker.sock` 是 root 等价物
- 安全容器：非 root、只读根、drop ALL caps、no-new-privileges、seccomp
- 检测脚本要能跑，大部分环境一跑就有发现
- 特权容器要隔离到独立节点

下一章讲 K8s 的权限模型：**一条 RBAC 规则是怎么被求值的。**
