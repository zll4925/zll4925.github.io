<!-- part: 第八部分　排障与收尾 -->

# 第二十四章　容器起不来：退出码与排查顺序

::: note 本章要回答
`docker ps` 显示 `Exited (1)`，第一步该看什么？退出码 137 有两种完全不同的原因，怎么区分？容器状态是 `Created` 一直不动是怎么回事？
:::

## 第一步永远是看状态

```bash
docker ps -a --format "table {{.Names}}\t{{.Status}}\t{{.Image}}"
```

```text
NAMES    STATUS                      IMAGE
web      Up 2 hours                  myapp:1.2.3
api      Exited (1) 3 minutes ago    myapp:1.2.3
db       Restarting (1) 5 seconds ago postgres:16
cache    Created                     redis:7
```

四种状态对应四条完全不同的排查路径：

| 状态 | 含义 | 下一步 |
|---|---|---|
| `Exited (N)` | 进程退出了，退出码 N | 看日志，按退出码查 |
| `Restarting (N)` | 反复退出重启 | 同上，但要注意「为什么重启」 |
| `Created` | 创建了但没启动 | 看 `State.Error`，通常是镜像/资源问题 |
| `Up` 但访问不了 | 进程活着，但服务不可用 | 查端口、监听地址、健康检查 |

先把这个状态拿准，再往下走。很多人一上来就 `docker logs`，但如果状态是 `Created`，根本没有日志。

## 一次性拿到所有关键信息

```bash
docker inspect api --format '
  Status:    {{.State.Status}}
  ExitCode:  {{.State.ExitCode}}
  OOMKilled: {{.State.OOMKilled}}
  Error:     {{.State.Error}}
  StartedAt: {{.State.StartedAt}}
  FinishedAt:{{.State.FinishedAt}}
  Restarts:  {{.RestartCount}}
'
```

六行输出，能定位大部分问题：

- `OOMKilled: true` → 内存不够，不用看别的
- `Error` 非空 → 启动阶段就失败了，错误原因写在这里
- `RestartCount` 很大 → 反复重启，看日志找第一次失败的原因
- `FinishedAt` 和 `StartedAt` 相差几毫秒 → 进程一启动就退，是命令或配置问题

## 退出码详解

### 0：正常退出

一次性任务（批处理、迁移脚本）跑完就该是 0。

但如果是「服务类容器」退出码 0，说明主进程提前结束了。常见原因：

```dockerfile
# 反例：nginx 以前台模式运行，但这行写成了后台
CMD ["nginx"]
```

`nginx` 不带 `-g "daemon off;"` 会 fork 到后台，前台进程立刻退出，容器结束。

类似的还有：

- `CMD ["service", "nginx", "start"]`（SysV 脚本，启动完就返回）
- `CMD ["systemctl", "start", "app"]`（容器里没有 systemd）
- 启动脚本最后一行忘了 `exec` 或前台运行

**判断方法：** `docker ps -a` 里 `STATUS` 是 `Exited (0)` 但 `Up` 时间只有几百毫秒。

### 1：应用错误

最宽泛的一类。代码抛异常、配置缺失、依赖连不上，都是 1。

```bash
docker logs api --tail 100
```

日志里通常是：

```text
Traceback (most recent call last):
  ...
KeyError: 'DATABASE_URL'
```

或者：

```text
Error: Cannot find module '/app/server.js'
```

退出码 1 本身不提供信息，必须看日志。

### 125：Docker 自己出错

```text
docker: Error response from daemon: ...
```

这个退出码来自 `docker run` 命令本身，不是容器。参数写错、镜像不存在、端口冲突，都是 125。

```bash
docker run --memory=1x nginx
# docker: Error response from daemon: Invalid value for memory
# 退出码 125
```

### 126 / 127：命令问题

| 退出码 | 含义 | 常见原因 |
|---|---|---|
| 126 | 命令不可执行 | 文件没有 `+x`、shebang 指向的解释器不存在、架构不匹配 |
| 127 | 命令找不到 | `CMD` 里的路径错了、`PATH` 不包含它 |

```dockerfile
# 127 的典型：命令名拼错或不在 PATH 里
CMD ["nodejs", "server.js"]     # 镜像里叫 node，不叫 nodejs
```

排查：

```bash
# 看镜像里到底有没有这个命令
docker run --rm --entrypoint sh myapp -c 'which node; ls -l /usr/local/bin'
```

架构不匹配的表现是 `exec format error`：

```text
standard_init_linux.go:228: exec user process caused: exec format error
```

原因是在 arm64 机器上跑了 amd64 的镜像（或者反过来）。用 `docker buildx` 构建多架构镜像解决。

### 137：SIGKILL，两种来源

这是最需要区分的退出码。`137 = 128 + 9`，表示进程收到 SIGKILL。

**来源一：OOM。**

```bash
docker inspect api --format '{{.State.OOMKilled}}'
# true
```

**来源二：`docker stop` 超时。**

`docker stop` 先发 SIGTERM，等 10 秒（默认），进程还没退出就发 SIGKILL。这种情况 `OOMKilled` 是 `false`。

```bash
docker inspect api --format '{{.State.OOMKilled}}'
# false
```

第二种情况的根因通常是第 3 章讲的「PID 1 不响应 SIGTERM」。修法是加 `--init` 或者用 exec 形式的 `CMD`。

第三种可能：**手动 `docker kill`**。这个没有痕迹，只能靠操作记录。

### 139：段错误

`139 = 128 + 11`，SIGSEGV。通常是原生库崩溃：

- 用了不兼容的 glibc/musl
- 内存越界（C/C++ 扩展）
- 硬件指令集不匹配（在旧 CPU 上跑 AVX-512 编译的二进制）

```bash
docker run --rm myapp sh -c 'ldd /app/binary'
# 检查动态库依赖是否齐全
```

### 143：SIGTERM，正常停止

`143 = 128 + 15`。这是 `docker stop` 的正常结果——应用收到了 SIGTERM 并退出。

看到 143 不用担心，它表示「优雅停止成功」。

### 其他常见信号

| 退出码 | 信号 | 含义 |
|---|---|---|
| 130 | SIGINT (2) | Ctrl+C |
| 134 | SIGABRT (6) | 断言失败、`abort()` |
| 135 | SIGBUS (7) | 内存对齐错误、mmap 问题 |
| 136 | SIGFPE (8) | 除零 |
| 139 | SIGSEGV (11) | 段错误 |
| 152 | SIGXCPU (24) | 超过 CPU 时间限制 |

## 状态是 `Created` 不动

```bash
docker ps -a
# cache    Created    redis:7
```

容器创建了但没启动。看 `State.Error`：

```bash
docker inspect cache --format '{{.State.Error}}'
```

常见的三种：

**第一，镜像拉不下来。**

```text
No such image: redis:7
```

或者网络问题：

```text
Get "https://registry-1.docker.io/v2/": dial tcp: i/o timeout
```

**第二，资源不足。**

```text
failed to create task for container: failed to create shim task:
OCI runtime create failed: ... no space left on device
```

磁盘满了，创建不了可写层。

**第三，端口已经被占用（但还没到启动阶段）。**

这种情况通常报 125，不会停在 `Created`。

## `Restarting` 循环

```bash
docker ps -a
# db    Restarting (1) 5 seconds ago    postgres:16
```

容器在「启动 → 崩溃 → 重启」之间循环。Compose 的 `restart: unless-stopped` 和 K8s 的控制器都会导致这个现象。

排查要点：**看第一次失败的日志，不是最后一次。**

```bash
docker logs db --tail 200
```

如果日志被刷屏了，先停掉重启策略：

```bash
docker update --restart=no db
docker stop db
docker logs db
```

K8s 里有 `CrashLoopBackOff`，重启间隔指数增长（10s、20s、40s…最长 5 分钟），比 Docker 的固定间隔好一些。

## `Up` 但访问不了

进程活着，`docker ps` 显示 `Up`，但 `curl` 不通。四个可能：

```bash
# 1) 端口映射了吗
docker port api
# 空 → 没有 -p

# 2) 服务监听在哪个地址
docker exec api ss -lntp
# LISTEN 0 128 127.0.0.1:8000   ← 只监听回环，外部访问不了

# 3) 容器内能不能访问
docker exec api curl -s localhost:8000/healthz

# 4) 从宿主机访问容器 IP
docker inspect -f '{{.NetworkSettings.IPAddress}}' api
curl http://172.17.0.2:8000
```

第 2 步是最常见的坑：应用监听 `127.0.0.1` 而不是 `0.0.0.0`。容器内的回环和外部流量是两回事。

很多框架默认监听 `127.0.0.1`（为了安全），容器里必须改成 `0.0.0.0`：

```bash
# Flask
flask run --host 0.0.0.0

# uvicorn
uvicorn app:main --host 0.0.0.0

# Node
app.listen(8000, '0.0.0.0')
```

## 一份排查清单

```text
1. docker ps -a                 → 状态是什么
2. docker inspect               → ExitCode / OOMKilled / Error / RestartCount
3. docker logs --tail 100       → 应用说了什么
4. 按退出码对照表定位            → 137 要区分 OOM 和 stop 超时
5. 进不去容器？                  → docker run --rm -it --entrypoint sh image
6. 状态是 Created？              → 看 State.Error，多半是镜像或磁盘
7. Up 但访问不了？               → 端口映射 + 监听地址
```

第 5 条值得强调。如果容器一启动就退，`docker exec` 是进不去的。这时候可以覆盖入口：

```bash
docker run --rm -it --entrypoint sh myapp
```

这样不执行原来的 `CMD`，直接给你一个 shell，可以在里面手动跑启动命令，看真实报错。

::: tip 一句话记住
排查容器启动问题，先看 `docker inspect` 的四个字段（Status、ExitCode、OOMKilled、Error），再看日志。137 一定要区分是 OOM 还是 stop 超时——`OOMKilled` 字段是唯一可靠的判据。
:::
