<!-- part: 第六部分　安全：边界有多硬 -->

# 第十八章　容器里的 root，到底是不是 root

::: note 本章要回答
容器默认以 root 运行，这个 root 和宿主机的 root 是什么关系？为什么 `--privileged` 等于把宿主机交出去？user namespace 解决了什么？
:::

## 两个 UID 0

在 Linux 里，UID 0 是 root。这个身份是**内核层面**的概念，不是 namespace 层面的。

容器默认不启用 user namespace（Docker 的 `userns-remap` 默认关闭）。这意味着：

```text
容器里的 UID 0  ==  宿主机上的 UID 0
```

不是「类似」，是**同一个**。内核看到的是同一个数字，同一个身份。

那为什么容器里的 root 不能随便 `mount`、不能 `reboot`、不能改宿主机进程？

因为还有三层限制：

| 限制 | 限制了什么 | 能绕过吗 |
|---|---|---|
| capabilities | 拆分了 root 的特权 | 部分可以（见第 19 章） |
| seccomp | 限制能调用的系统调用 | 默认配置下很难 |
| namespace | 限制能看见和影响的范围 | 取决于配置 |

所以更准确的说法是：**容器里的 root 是「被削权的 root」——身份一样，能力被裁掉了大半。**

这个区别在「挂载了宿主机目录」时会立刻暴露。

## 挂载目录时的权限穿透

```bash
docker run --rm -v /srv/data:/data alpine \
  sh -c 'echo hacked > /data/test.txt'
```

执行完，在宿主机上看：

```bash
ls -l /srv/data/test.txt
# -rw-r--r-- 1 root root 12 Dec  3 10:22 test.txt
```

属主是 `root`。因为容器里的 UID 0 就是宿主机的 UID 0，它写的文件属主自然就是 root。

如果这个目录是 `/etc`，容器里的 root 就能改宿主机的配置。如果是 `/root/.ssh`，就能植入公钥。

这就是「挂载宿主机目录是高风险操作」的原因——不是因为 Docker 有漏洞，而是因为你把宿主机的文件系统交给了一个 UID 0 的进程。

## `--privileged`：把所有限制拆掉

```bash
docker run --privileged alpine
```

这一个参数做了四件事：

1. **给全部 capabilities**（默认只给 14 个，`--privileged` 给全部 41 个）
2. **给所有设备访问权限**（挂载宿主机的 `/dev`）
3. **关闭 seccomp 过滤**
4. **关闭 AppArmor / SELinux 限制**

效果上，这个容器里的 root 和宿主机的 root 几乎没有区别。它可以：

- 挂载宿主机的块设备（`mount /dev/sda1 /mnt`）
- 加载内核模块（`insmod`）
- 修改内核参数（`sysctl -w`）
- 访问宿主机的所有进程（如果 `--pid=host`）

这就是为什么「`--privileged` 只应该出现在调试场景，且用完立刻删除」。

::: warn 生产环境的红线
CI runner、构建容器、监控 agent 这类「需要访问宿主机」的组件，最容易被图省事加上 `--privileged`。一旦这个容器被攻破（比如 CI 里跑了一个恶意 PR 的构建脚本），攻击者直接拿到宿主机 root。

正确的做法是「最小权限」：只加真正需要的 capability，只挂真正需要的设备。第 19 章会讲怎么逐个确认。
:::

## 挂载 `docker.sock`：比 privileged 更危险

```bash
docker run -v /var/run/docker.sock:/var/run/docker.sock myapp
```

这是很多「容器管理工具」的标准用法（Portainer、Watchtower、CI runner）。它的危险性经常被低估。

`docker.sock` 是 Docker daemon 的 API 入口。能访问它，就能：

```bash
# 在宿主机上起一个挂载了 / 的容器
docker run -v /:/host --privileged alpine chroot /host
```

也就是说，**能访问 `docker.sock` 等于拥有宿主机 root**，不需要任何提权技巧。

这类容器的风险等级应该等同于 `--privileged`，甚至更高——因为它看起来「只是挂了一个 socket 文件」。

如果确实需要，用只读代理（如 `docker-socket-proxy`）限制可调用的 API：

```bash
docker run -d --name docker-proxy \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -e CONTAINERS=1 -e IMAGES=1 -e POST=0 \
  -p 2375:2375 tecnativa/docker-socket-proxy
```

`POST=0` 禁止所有写操作，`CONTAINERS=1` 只允许读容器列表。

## user namespace：把 UID 0 映射出去

Docker 支持启用 user namespace 重映射：

```json
// /etc/docker/daemon.json
{
  "userns-remap": "default"
}
```

重启后，Docker 创建一个 `dockremap` 用户，并把容器的 UID 0 映射到宿主机的 UID 100000 起的一段：

```text
容器内 UID    宿主机 UID
0         →   100000
1         →   100001
...
65535     →   165535
```

效果：

- 容器里的 root 在宿主机上只是一个普通用户（100000）
- 它写的文件属主是 100000，不是 root
- 即使容器被攻破，攻击者拿到的是宿主机的 100000，不是 root

这就是「容器逃逸也拿不到宿主机 root」的实现方式。

代价：

| 限制 | 说明 |
|---|---|
| 不能挂载宿主机目录并保留属主 | 挂载的目录属主会显示为 `nobody` |
| 不能 `--privileged` | 特权容器和 userns 不兼容 |
| 端口映射受限 | 需要额外的配置 |
| 部分镜像启动失败 | 镜像里如果有硬编码的 UID/GID 假设 |

所以 userns-remap 在单机上用得多，在 K8s 里用得少（K8s 有自己的 `userns` 支持，但直到 1.30 还是 alpha/beta 阶段）。

## 不启用 userns 时的防护手段

既然 userns 有兼容性问题，实践中更常见的是这四条：

**第一，镜像里不要用 root 运行。**

```dockerfile
RUN groupadd -r app && useradd -r -g app -u 10001 app
USER 10001
```

**第二，启动时强制非 root。**

```bash
docker run --user 10001:10001 myapp
```

如果镜像里的程序需要写某些目录，提前 `chown` 好。

**第三，根文件系统只读。**

```bash
docker run --read-only --tmpfs /tmp myapp
```

这样即使被入侵，攻击者也无法修改 `/bin`、`/usr` 里的二进制。

**第四，丢弃所有 capabilities，按需加回。**

```bash
docker run --cap-drop=ALL --cap-add=NET_BIND_SERVICE myapp
```

第 19 章展开。

## 一个检查清单

判断一个容器「有多危险」，按这四条打勾：

```text
□ 以 root 运行？              → USER 指令 / --user
□ 挂载了 docker.sock？        → 风险等同 privileged
□ 是 --privileged？           → 风险等同宿主机 root
□ 挂载了宿主机敏感目录？      → /etc, /root, /var/lib/docker, /
```

四条全是「否」，这个容器的爆炸半径基本被限制在它自己里面。

有一条是「是」，就要评估：这个容器被攻破后，攻击者能做什么？

一个实用的自查命令：

```bash
docker inspect app --format '
  User:        {{.Config.User}}
  Privileged:  {{.HostConfig.Privileged}}
  CapAdd:      {{.HostConfig.CapAdd}}
  CapDrop:     {{.HostConfig.CapDrop}}
  Readonly:    {{.HostConfig.ReadonlyRootfs}}
  Binds:       {{.HostConfig.Binds}}
  PIDMode:     {{.HostConfig.PidMode}}
  NetMode:     {{.HostConfig.NetworkMode}}
'
```

输出的每一项都对应一个风险点。`Binds` 里如果出现 `/var/run/docker.sock`、`/`、`/etc`，就是高危。

::: tip 一句话记住
不启用 user namespace 时，容器里的 UID 0 就是宿主机的 UID 0，只是能力被裁掉了。所以「挂载宿主机目录」和「`--privileged`」这两件事，风险远大于它们看起来的样子。
:::
