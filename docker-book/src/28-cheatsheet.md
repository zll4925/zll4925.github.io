# 第二十八章　速查表

::: note 怎么用
排查时按「症状」找，不要按「命令」找。每一节都是独立的，不用从头读。
:::

## 一、命令速查

### 镜像

| 目的 | 命令 |
|---|---|
| 看层与每层大小 | `docker history <img> --format "{{.Size}}\t{{.CreatedBy}}" --no-trunc` |
| 看层数 | `docker image inspect <img> --format '{{len .RootFS.Layers}}'` |
| 看镜像详情 | `docker image inspect <img>` |
| 导出镜像（含所有层） | `docker save <img> -o img.tar` |
| 按大小排序看谁占空间 | `docker images --format "{{.Size}}\t{{.Repository}}:{{.Tag}}" \| sort -h` |
| 解析 tag 对应的 digest | `docker buildx imagetools inspect <img>` |
| 清理悬空镜像 | `docker image prune` |
| 清理所有未使用镜像 | `docker image prune -a` |

### 容器

| 目的 | 命令 |
|---|---|
| 看可写层大小 | `docker ps -s` |
| 看四个关键状态 | `docker inspect <c> --format '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.State.Error}}'` |
| 看日志（带时间戳） | `docker logs -t --tail 100 <c>` |
| 进不去容器时覆盖入口 | `docker run --rm -it --entrypoint sh <img>` |
| 看容器内监听端口 | `docker exec <c> ss -lntp` |
| 看容器内网络 | `docker exec <c> ip addr; ip route` |
| 看进程树 | `docker exec <c> ps aux` |
| 拷贝文件出来 | `docker cp <c>:/path ./local` |
| 实时资源 | `docker stats --no-stream` |

### 网络

| 目的 | 命令 |
|---|---|
| 看容器接了哪些网络 | `docker inspect <c> --format '{{json .NetworkSettings.Networks}}'` |
| 看容器 IP | `docker inspect -f '{{.NetworkSettings.IPAddress}}' <c>` |
| 看端口映射 | `docker port <c>` |
| 看网桥上的接口 | `ip link show master docker0` |
| 容器 eth0 对应宿主机哪个 veth | `docker exec <c> cat /sys/class/net/eth0/iflink` |
| 抓容器流量 | `docker run --rm --net container:<c> nicolaka/netshoot tcpdump -i eth0 -nn` |
| 建自定义网络并指定 MTU | `docker network create --opt com.docker.network.driver.mtu=1450 <name>` |

### 卷

| 目的 | 命令 |
|---|---|
| 看卷列表 | `docker volume ls` |
| 看孤儿卷 | `docker volume ls -f dangling=true` |
| 看卷的实际路径 | `docker volume inspect <v> --format '{{.Mountpoint}}'` |
| 备份卷 | `docker run --rm -v <v>:/data:ro -v $(pwd):/backup alpine tar czf /backup/v.tgz -C /data .` |
| 恢复卷 | `docker run --rm -v <v>:/data -v $(pwd):/backup alpine sh -c "cd /data && tar xzf /backup/v.tgz"` |

### 系统

| 目的 | 命令 |
|---|---|
| 四类空间占用 | `docker system df` |
| 详细到每个镜像 | `docker system df -v` |
| 清理构建缓存 | `docker builder prune` |
| 看磁盘事件 | `docker events --filter type=container` |

## 二、退出码对照

| 退出码 | 含义 | 第一步 |
|---|---|---|
| 0 | 正常退出 | 服务容器的话，看 CMD 是否前台运行 |
| 1 | 应用错误 | `docker logs --tail 100` |
| 125 | docker 命令本身出错 | 看 `docker run` 的输出，不是容器日志 |
| 126 | 命令不可执行 | `ls -l` 看权限；`exec format error` 是架构不匹配 |
| 127 | 命令找不到 | 看日志里 `exec: xxx: not found` 的 xxx |
| 130 | SIGINT (2) | Ctrl+C |
| 134 | SIGABRT (6) | 断言失败、`abort()` |
| 137 | SIGKILL (9) | **先看 `OOMKilled`**：true 是内存，false 是 stop 超时 |
| 139 | SIGSEGV (11) | 段错误，`ldd` 查动态库 |
| 143 | SIGTERM (15) | 正常停止 |

信号与退出码的换算：`退出码 = 128 + 信号编号`。

## 三、cgroup 文件（v2）

| 目的 | 路径 | 说明 |
|---|---|---|
| 内存上限 | `/sys/fs/cgroup/memory.max` | 字节数，`max` 表示不限 |
| 内存当前用量 | `/sys/fs/cgroup/memory.current` | 含 page cache |
| 内存构成 | `/sys/fs/cgroup/memory.stat` | 看 `anon` 和 `file` |
| OOM 计数 | `/sys/fs/cgroup/memory.events` | 看 `max` 和 `oom_kill` |
| CPU 配额 | `/sys/fs/cgroup/cpu.max` | `quota period`，单位微秒 |
| CPU 权重 | `/sys/fs/cgroup/cpu.weight` | 1 到 10000，默认 100 |
| 限流统计 | `/sys/fs/cgroup/cpu.stat` | 看 `nr_throttled` / `nr_periods` |
| 进程数上限 | `/sys/fs/cgroup/pids.max` | — |

cgroup v1 的对应路径：`/sys/fs/cgroup/memory/memory.limit_in_bytes`、`/sys/fs/cgroup/cpu/cpu.cfs_quota_us`。

**判断内存压力只看一个数**：`memory.stat` 里的 `anon`。`memory.current` 含可回收的 page cache，会误导。

## 四、overlay2 目录结构

```text
/var/lib/docker/overlay2/<container-id>/
├── diff/     可写层（容器的所有修改）
├── work/     overlayfs 内部临时目录，不要动
├── merged/   挂载点，容器看到的 /
├── lower     只读层短 ID 列表，冒号分隔
└── link      本目录的短 ID
```

| 想知道 | 怎么做 |
|---|---|
| 容器可写层多大 | `du -sh /var/lib/docker/overlay2/<id>/diff` |
| 可写层里什么最占空间 | `du -ah .../diff \| sort -rh \| head -20` |
| 有哪些 whiteout | `ls -la .../diff/<path>` 看 `0, 0` 的字符设备 |
| 层挂载参数 | `mount \| grep overlay` |

## 五、网络与 iptables

### 五种网络模式

| 模式 | 隔离 | 名字解析 | 典型用途 |
|---|---|---|---|
| `bridge`（默认） | 中 | **无** | 不推荐 |
| 自定义 bridge | 中 | **有** | 推荐默认 |
| `host` | 无 | 用宿主机 | 性能敏感、要真实源 IP |
| `none` | 完全 | — | 离线计算 |
| `container:<id>` | 与对方共享 | 跟随 | Pod 原理 |

### iptables 链

```text
外部包 → PREROUTING → DOCKER-USER → DOCKER(DNAT) → 路由 → FORWARD → 容器
容器出网 → OUTPUT → POSTROUTING(MASQUERADE) → 外部
```

| 目的 | 命令 |
|---|---|
| 看 DNAT 规则 | `iptables -t nat -L DOCKER -n --line-numbers` |
| 看转发规则 | `iptables -L FORWARD -n` |
| 限制源 IP（**写这里**） | `iptables -I DOCKER-USER -p tcp --dport 8080 ! -s 10.0.0.0/8 -j DROP` |
| 自动修正 MSS | `iptables -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu` |

`DOCKER-USER` 是唯一不会被 Docker 自动改写的链，且位于 `DOCKER` 之前。

### MTU 速查

| 场景 | MTU | 减多少 |
|---|---|---|
| 物理以太网 | 1500 | — |
| VXLAN overlay | 1450 | -50 |
| IPsec | 1400 到 1440 | -60 到 -100 |
| WireGuard | 1420 | -80 |

验证：`ping -M do -s 1472 <ip>`，能通就是 1500；失败就减 100 再试。

## 六、资源参数

| 参数 | cgroup 字段 | 语义 |
|---|---|---|
| `--cpus=1.5` | `cpu.max = 150000 100000` | 硬上限，每 100ms 最多 150ms |
| `--cpu-shares=512` | `cpu.weight ≈ 50` | 竞争权重，空闲时不生效 |
| `--cpuset-cpus=0-3` | `cpuset.cpus` | 绑核，只能用这 4 个 |
| `--memory=512m` | `memory.max` | 含 anon + file + kernel |
| `--memory-reservation=256m` | `memory.high` | 软限制，超了加速回收但不杀 |
| `--memory-swap=512m` | — | 与 `--memory` 相等表示禁用 swap |
| `--pids-limit=100` | `pids.max` | 防 fork bomb |
| `--shm-size=1g` | — | `/dev/shm` 大小，默认 64MB |
| `--ulimit nofile=65536` | — | 文件描述符上限 |

### 运行时内存配置

| 运行时 | 参数 | 建议 |
|---|---|---|
| JVM | `-XX:MaxRAMPercentage=75` | `--memory >= Xmx × 1.4` |
| Node | `--max-old-space-size=384` | limit 的 75% |
| Go | `GOMEMLIMIT=400MiB` | limit 的 80% |
| Python | 无 | 按 worker 数估算 |

## 七、Dockerfile 十二条

| # | 规则 | 一句话 |
|---|---|---|
| 1 | 顺序即语义 | 不常变的放前面 |
| 2 | 写删同层 | 跨层删除只是 whiteout |
| 3 | exec 形式 | `CMD ["java", "-jar", ...]`，不要 shell 形式 |
| 4 | ENTRYPOINT + CMD | 前者定程序，后者给默认参数 |
| 5 | COPY 优于 ADD | ADD 会解压、会绕过缓存 |
| 6 | 必须有 .dockerignore | 否则整个目录传一遍 |
| 7 | ARG 不进镜像，ENV 进 | 都不适合放密钥 |
| 8 | WORKDIR 用绝对路径 | `RUN cd` 只对当前层有效 |
| 9 | USER 放最后 | 装包要在切用户之前 |
| 10 | `COPY --chown` 而非 `RUN chown -R` | 后者多一整层 |
| 11 | EXPOSE 不发布端口 | 必须 `-p` |
| 12 | 不 `apt-get upgrade` | 不可复现 |

## 八、排查清单

### 容器起不来

```text
1. docker ps -a                    状态是什么
2. docker inspect                  四个字段：Status / ExitCode / OOMKilled / Error
3. docker logs --tail 100          第一条异常
4. 按退出码对照                    137 先看 OOMKilled
5. 进不去 → --entrypoint sh        覆盖入口拿 shell
```

### 容器 Up 但访问不了

```text
1. docker port <c>                 有没有 -p
2. docker exec <c> ss -lntp        监听在 0.0.0.0 还是 127.0.0.1
3. docker exec <c> curl localhost  容器内能不能通
4. curl http://<容器IP>:port       绕过映射
5. iptables -t nat -L DOCKER -n    规则在不在
```

第 2 步是最高频的坑：应用监听 `127.0.0.1`，外部流量从 `eth0` 进来，连不上。

### 磁盘满了

```text
1. df -h                空间
2. df -i                inode（也会报 No space left）
3. docker system df     四类占用
4. docker ps -s         可写层
5. du -sh /var/lib/docker/containers/*/*-json.log    日志（不在 df 统计里）
```

### 内存问题

```text
1. docker inspect --format '{{.State.OOMKilled}}'
2. cat /sys/fs/cgroup/memory.max
3. cat /sys/fs/cgroup/memory.current
4. cat /sys/fs/cgroup/memory.stat     看 anon 和 file
5. cat /sys/fs/cgroup/memory.events   看 max 和 oom_kill
```

### 网络不通

```text
1. ip addr / ip route        网卡和路由
2. ping 网关                  二层通不通
3. getent hosts <域名>        DNS（比 nslookup 准）
4. ping -c3 -s 56             小包
5. ping -M do -s 1472         大包（MTU）
6. nc -zv <host> <port>       TCP 可达
```

第 4、5 步的差异就是 MTU 问题的判据。

## 九、危险命令

| 命令 | 风险 |
|---|---|
| `docker system prune -a --volumes` | **会删未被使用的数据卷**，数据库可能没了 |
| `docker volume prune` | 同上，孤儿卷里的数据一起删 |
| `docker rm -f` | 强杀，正在处理的请求全部断开 |
| `docker rmi -f` | 强制删镜像，依赖它的容器会异常 |
| `docker run --privileged` | 等于把宿主机 root 交出去 |
| `docker run -v /var/run/docker.sock:...` | 同上，且更隐蔽 |
| `docker run -v /:/host` | 直接暴露宿主机根目录 |
| `docker build` 不带 `.dockerignore` | 可能把 `.env`、`.git` 打进镜像 |

前三条的共性是：**删了不可恢复**。执行前先 `docker volume ls -f dangling=true` 看一眼。

后四条的共性是：**看起来只是参数**。评估标准是「这个容器被攻破后，攻击者能做什么」。

::: tip 一句话记住
这份速查表里最该记住的是两处：排查容器先看 `OOMKilled` 再看日志，判断磁盘先看 `df -i` 再看 `df -h`。这两个顺序能省掉一半的弯路。
:::
