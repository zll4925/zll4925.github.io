# 第三章　一次 `docker run` 到底发生了什么

::: note 本章要回答
从敲下回车到进程跑起来，中间经过了几个组件？为什么容器里的 PID 1 收不到 `SIGTERM`？`docker stop` 为什么要等 10 秒？
:::

## 六个组件，一条链

`docker run nginx` 这一条命令，背后是六个进程依次接力。

```text
① docker CLI
      │  HTTP over /var/run/docker.sock
      ▼
② dockerd（守护进程）
      │  gRPC
      ▼
③ containerd
      │  fork + exec
      ▼
④ containerd-shim-runc-v2
      │  exec
      ▼
⑤ runc
      │  clone + pivot_root + cgroup + execve
      ▼
⑥ nginx（容器的 PID 1）
```

每一层的职责：

| 组件 | 干什么 | 为什么不合并 |
|---|---|---|
| `docker` CLI | 解析参数，拼 JSON，发 HTTP | 客户端/服务端分离，可以远程连 |
| `dockerd` | 镜像、网络、卷、API、认证 | Docker 自己的编排逻辑 |
| `containerd` | 容器生命周期、镜像拉取、快照 | 可被 K8s 直接调用（CRI） |
| `shim` | 容器的父进程，收集退出码、转发信号 | 让 containerd 重启不影响容器 |
| `runc` | 按 OCI spec 真正创建进程 | 创建完就退出，不需要常驻 |
| 容器进程 | 你的应用 | — |

`runc` 的定位值得强调：它只做一件事——**创建**。创建完就退出，不负责后续。所以你在 `ps` 里找不到 `runc` 进程，只能找到 `shim` 和你的应用。

```bash
ps -ef | grep -E "containerd|shim|nginx"
```

```text
root  1024     1  containerd
root  3821  1024  /usr/bin/containerd-shim-runc-v2 -namespace moby -id a8b1... -address ...
root  3847  3821  nginx: master process nginx -g daemon off;
```

注意 PID 关系：`nginx` 的父进程是 `shim`（3821），不是 `dockerd`，也不是 `containerd`。这条父子关系是关键——它保证了 `dockerd` 重启时容器不退出。

## runc 做的五件事

`runc` 拿到一份 OCI Runtime Spec（一个 JSON，`docker run` 的参数最终都被翻译成它），然后依次：

**1. clone 出带 namespace 的子进程**

```c
clone(child_func, stack, CLONE_NEWPID | CLONE_NEWNET | CLONE_NEWNS |
                       CLONE_NEWUTS | CLONE_NEWIPC | SIGCHLD, ...)
```

**2. 切换根文件系统**

`pivot_root(new_root, put_old)`，把旧根挂到 `new_root/.pivot_root`，然后 `umount` 掉。比 `chroot` 严格，进程没有退路。

**3. 设置 cgroup 限制**

把子进程的 PID 写进 `cgroup.procs`，然后写 `cpu.max`、`memory.max`、`pids.max`。

**4. 降权**

- 丢弃大部分 capabilities，只保留 14 个（第 19 章细讲）
- 设置 `no_new_privs`，防止 setuid 提权
- 加载 seccomp 过滤器，限制能调用的系统调用

**5. execve**

```c
execve("/usr/sbin/nginx", ["nginx", "-g", "daemon off;"], envp);
```

到这一步，`runc` 的使命结束，进程交给 `shim` 托管。

## 为什么 PID 1 收不到 SIGTERM

这是容器运维里最高频的坑，根源在内核的 PID 1 语义。

在 Linux 里，PID 1 是特殊的：

- **它不响应没有注册 handler 的信号。** 内核对 PID 1 的默认处置是「忽略」，因为内核假设 PID 1 是 init，应该自己决定怎么处理信号。SIGTERM、SIGINT、SIGQUIT 发给 PID 1，如果它没注册 handler，就直接丢弃。
- **它负责回收孤儿进程。** 容器里所有孤儿进程都会被挂到 PID 1 下面。如果 PID 1 不调用 `wait()`，僵尸进程会堆积。

现在看一个典型的错误写法：

```dockerfile
CMD ["sh", "-c", "java -jar /app.jar"]
```

容器启动后，PID 1 是 `sh`，`java` 是 `sh` 的子进程（PID 7 左右）。`docker stop` 发 SIGTERM 给 PID 1（`sh`）——`sh` 没有注册 handler，信号被丢弃。`sh` 不转发给 `java`。10 秒后 `dockerd` 发 SIGKILL，`java` 被强杀，正在处理的请求全部断开。

正确写法有三种：

```dockerfile
# 1) exec 形式，让 java 直接成为 PID 1
CMD ["java", "-jar", "/app.jar"]

# 2) 用 exec 让 sh 把进程替换掉
CMD ["sh", "-c", "exec java -jar /app.jar"]

# 3) 加一个 init 进程（tini 或 docker 的 --init）
CMD ["java", "-jar", "/app.jar"]
# 启动时：docker run --init ...
```

`--init` 会插入一个极小的 init（`docker-init`，就是 tini），它作为 PID 1 负责转发信号和回收僵尸进程，你的应用变成 PID 7。代价是多一个进程，收益是信号语义正确、不会有僵尸。

验证一下差别：

```bash
# 错误写法：观察 10 秒超时
docker run -d --name bad --stop-timeout 10 alpine sh -c "sleep 3600"
time docker stop bad
# real  0m10.0xxs

# 正确写法：立即退出
docker run -d --name good --init alpine sleep 3600
time docker stop good
# real  0m0.3xxs
```

第二个能立刻停，因为 `sleep` 作为 PID 1 收到 SIGTERM 后默认动作就是退出。

## 退出码是容器留给你的唯一线索

容器退出后，`docker ps -a` 的 `STATUS` 列会显示退出码。这个数字是排查的第一入口。

| 退出码 | 含义 | 常见原因 |
|---|---|---|
| 0 | 正常退出 | 一次性任务完成 |
| 1 | 应用错误 | 代码抛异常、配置缺失 |
| 125 | Docker 自身出错 | 参数非法、`docker run` 命令写错 |
| 126 | 命令不可执行 | 文件没有执行权限、架构不匹配 |
| 127 | 命令找不到 | `CMD` 里的路径不存在、`PATH` 不对 |
| 137 | 128 + 9 = SIGKILL | OOM 被杀、`stop` 超时后强杀 |
| 139 | 128 + 11 = SIGSEGV | 段错误，常见于原生库崩溃 |
| 143 | 128 + 15 = SIGTERM | `docker stop` 正常停止 |

137 是最需要区分的。它有两个完全不同的来源：

- **OOM**：内核内存不足，`oom-killer` 杀掉进程
- **stop 超时**：`docker stop` 发 SIGTERM 后 10 秒没退出，升级为 SIGKILL

区分方法：

```bash
docker inspect <container> --format '{{.State.OOMKilled}}'
# true  → 是 OOM
# false → 是 stop 超时
```

这个字段比退出码本身更有价值。第 24 章会把这条排查链完整展开。

## 时间线：从敲回车到端口可用

把上面所有步骤串起来，一条 `docker run -d -p 8080:80 nginx` 的实际耗时分布大致是：

```text
 0ms    CLI 解析参数、连接 socket
 2ms    dockerd 收到请求
 3ms    检查本地有没有 nginx 镜像
        ├─ 没有 → 拉取（首次可能 5~30s，取决于网络）
        └─ 有   → 跳过
 5ms    创建容器可写层（overlay2 建目录、挂载）
 8ms    创建网络端点（veth pair、分配 IP、写 iptables）
 12ms   生成 OCI spec
 14ms   containerd 创建 task
 18ms   shim 启动
 25ms   runc clone + pivot_root + cgroup
 38ms   execve nginx
 45ms   nginx 开始监听 80
 48ms   dockerd 返回容器 ID
```

所以镜像在本地的情况下，从 `docker run` 到端口可用大约是 **50 毫秒**。这就是「容器启动快」的真实含义——它不启动操作系统，只启动一个进程。

对比一下：同样一个 nginx，在虚拟机上从开机到服务可用，通常是 15 到 40 秒。

::: tip 一句话记住
`docker run` 的本质是「让 runc 按 OCI spec 创建一个被 namespace 和 cgroup 约束的进程」。CLI、dockerd、containerd、shim 都只是传话的，真正干活的是 runc，而 runc 创建完就退出了。
:::
