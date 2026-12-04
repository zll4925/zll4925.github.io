# 第十三章　容器 DNS：为什么解析不了，或者特别慢

::: note 本章要回答
容器里的 `/etc/resolv.conf` 为什么指向 `127.0.0.11`？`ndots:5` 是什么，为什么会拖慢解析？Alpine 的 DNS 为什么和 Debian 不一样？
:::

## `127.0.0.11` 是什么

进入任何容器的 `/etc/resolv.conf`：

```bash
docker run --rm alpine cat /etc/resolv.conf
```

```text
nameserver 127.0.0.11
options ndots:0
```

`127.0.0.11` 是 Docker 的内嵌 DNS 服务器。它**只在容器的网络 namespace 里存在**——你在宿主机上 `ping 127.0.0.11` 是不通的。

它的工作方式：

```text
容器内进程 → 查询 127.0.0.11:53
    │
    ├─ 是容器名/网络别名？ → 直接返回容器 IP
    │
    └─ 不是？ → 转发给宿主机 /etc/resolv.conf 里的 DNS
```

所以它有两层职责：解析容器名（本地服务发现），以及转发外部域名（复用宿主机的 DNS 配置）。

这也解释了一个常见困惑：容器里的 `/etc/resolv.conf` 看起来「被改了」，实际上是被 Docker 生成了一份新的，宿主机的 DNS 配置通过上游转发间接生效。

## 只有自定义网络才有名字解析

第 11 章提过，这里展开说后果。

```bash
# 默认 bridge
docker run -d --name db postgres:16
docker run --rm alpine getent hosts db
# （无输出，解析失败）

# 自定义网络
docker network create app
docker run -d --name db --network app postgres:16
docker run --rm --network app alpine getent hosts db
# 172.18.0.2      db
```

原因：默认 bridge 网络没有启用内嵌 DNS。这是为了兼容早期 `--link` 机制的遗留设计。

`getent hosts` 是一个好用的排查工具，因为它走的是 glibc 的 `getaddrinfo`，和应用程序走的是同一条路径。而 `nslookup` 会绕过 `/etc/nsswitch.conf`，可能得到不同结果。

精简镜像里通常没有 `dig`、`nslookup`、`ping`，但 `getent` 一般有（busybox 自带）。

## `ndots:5`：一个域名查十二次

`ndots` 是一个容易被忽略但影响巨大的参数。它的含义是：

> 如果域名里的点数少于 `ndots`，先尝试拼接 `search` 域后缀，失败后再按原样查询。

K8s 里的典型配置：

```text
nameserver 10.96.0.10
search default.svc.cluster.local svc.cluster.local cluster.local
options ndots:5
```

当你访问 `api.example.com`（2 个点，小于 5），解析器会依次尝试：

```text
1. api.example.com.default.svc.cluster.local     ← 失败
2. api.example.com.svc.cluster.local             ← 失败
3. api.example.com.cluster.local                 ← 失败
4. api.example.com                               ← 成功
```

4 次查询，每次都要等上游返回 NXDOMAIN。如果上游响应 20ms，这里就是 60ms 的额外延迟。

更糟的是 AAAA 记录。glibc 会先查 AAAA 再查 A（或者并行），每个名字都要查两种记录。上面的 4 次变成 8 次。

这就是「K8s 里访问外部 API 特别慢」的经典原因。

Docker 单机的默认是 `ndots:0`（从宿主机继承，大多数宿主机是 0），所以问题不明显。但如果你手动设了 search 域，就会遇到。

解法有三个：

```yaml
# 1) 用 FQDN（末尾加点），解析器会跳过 search 域
#    api.example.com.

# 2) 改 ndots
services:
  app:
    dns_opt:
      - ndots:1

# 3) K8s 里用 NodeLocal DNSCache + 调小 ndots
```

第一种最省事：在配置里把域名写成 `api.example.com.`（注意末尾的点），解析器就知道这是完整域名，直接查。

## Alpine 的 DNS 行为和 Debian 不同

这是第二个大坑。

`alpine` 用 musl libc，`debian`/`ubuntu` 用 glibc。两者的 DNS 解析器实现不同：

| 行为 | glibc | musl |
|---|---|---|
| A 和 AAAA 查询 | 串行（先 AAAA 再 A，或反之） | 并行 |
| `search` 域数量上限 | 6 | 6 |
| `ndots` 处理 | 严格按配置 | 严格按配置，但默认值不同 |
| `options timeout` | 支持 | 支持 |
| `options attempts` | 支持 | 忽略（只试一次） |
| TCP fallback（截断时） | 支持 | 支持 |

`options attempts` 被忽略这一条影响很大：如果 DNS 服务器偶尔丢包，glibc 会重试 2 次（默认），musl 只试一次就返回失败。表现是「alpine 容器偶尔 DNS 解析失败，但重试就好了」。

还有一个更隐蔽的：musl 在 `/etc/nsswitch.conf` 不存在时，`getaddrinfo` 只查 DNS，不查 `/etc/hosts`。

```bash
# debian 里
docker run --rm --add-host foo:1.2.3.4 debian:12 getent hosts foo
# 1.2.3.4  foo

# alpine 里（没有 nsswitch.conf 时）
docker run --rm --add-host foo:1.2.3.4 alpine getent hosts foo
# 1.2.3.4  foo      ← busybox 的 getent 会查 hosts
# 但如果程序直接调 getaddrinfo，可能查不到
```

所以「alpine 镜像里解析不到 hosts 文件里的条目」是一个真实存在的问题。解法是装 `libc6-compat` 或者显式创建 `/etc/nsswitch.conf`：

```dockerfile
RUN echo "hosts: files dns" > /etc/nsswitch.conf
```

## 三种常见故障

**故障一：`getent hosts` 通，但应用报解析失败。**

应用可能用了自己的解析器（Go 的纯 Go resolver、Node 的 `dns.lookup` 走 libuv），行为可能不同。

Go 程序在 CGO 关闭时用纯 Go 的 DNS 解析器，它读 `/etc/resolv.conf` 但**不读 `/etc/hosts`**（除非配了 `GODEBUG=netdns=cgo`）。

```bash
# 强制 Go 用 cgo 解析器
docker run -e GODEBUG=netdns=cgo mygoapp
```

**故障二：容器内 DNS 解析偶尔超时。**

先看 `resolv.conf` 的 `options`：

```bash
docker exec app cat /etc/resolv.conf
```

如果 `timeout` 很小（1 秒）而上游 DNS 慢，就会超时。调大：

```bash
docker run --dns-opt timeout:5 --dns-opt attempts:3 myapp
```

**故障三：改了宿主机的 DNS，容器里没生效。**

容器的 `/etc/resolv.conf` 在**启动时**生成，之后不会自动更新。改宿主机 `/etc/resolv.conf` 后，已有容器还是用旧的。

要生效必须重启容器。或者显式指定：

```bash
docker run --dns 8.8.8.8 --dns 1.1.1.1 myapp
```

## 全局 DNS 配置

如果所有容器都要用特定的 DNS，改 daemon.json：

```json
{
  "dns": ["10.0.0.2", "10.0.0.3"],
  "dns-opts": ["ndots:2", "timeout:3"],
  "dns-search": ["internal.example.com"]
}
```

改完 `systemctl reload docker`，新容器生效。

注意：一旦在 daemon.json 里设了 `dns`，Docker 就不会再从宿主机 `/etc/resolv.conf` 读 nameserver 了。所以要确保这里写的地址是可达的。

## 排查顺序

```bash
# 1) 容器里的 resolv.conf 是什么
docker exec app cat /etc/resolv.conf

# 2) 能不能解析容器名（自定义网络才有）
docker exec app getent hosts db

# 3) 能不能解析外部域名
docker exec app getent hosts api.example.com

# 4) 直接问上游 DNS（需要 nslookup，alpine 装 bind-tools）
docker exec app nslookup api.example.com 10.0.0.2

# 5) 看是不是 ndots 导致的多余查询
#    用 tcpdump 抓 53 端口
docker run --rm --net container:app nicolaka/netshoot \
  tcpdump -i eth0 -nn port 53
```

第 5 步能直接看到查询序列。如果看到一串 `api.example.com.xxx.svc.cluster.local` 的查询，就是 `ndots` 的问题。

::: tip 一句话记住
容器里的 DNS 是 Docker 的内嵌解析器（`127.0.0.11`），只有自定义网络才解析容器名。解析慢先看 `ndots` 和 `search` 域，解析失败先看是不是用了 alpine 的 musl。
:::
