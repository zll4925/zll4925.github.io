<!-- part: 第四部分　网络：看不见的地址转换 -->

# 第十一章　五种网络模式与它们的真实差别

::: note 本章要回答
为什么默认 bridge 网络里的两个容器不能互相用容器名访问，换成自定义网络就可以？`--network host` 到底省了什么？
:::

## 五种模式一览

```bash
docker network ls
```

```text
NETWORK ID     NAME      DRIVER    SCOPE
a1b2c3d4e5f6   bridge    bridge    local
b2c3d4e5f6a7   host      host      local
c3d4e5f6a7b8   none      null      local
```

这是三个默认网络。加上「共享容器网络」和「自定义网络」，一共五种用法。

| 模式 | 容器看到的网卡 | 能否访问外网 | 隔离性 | 典型用途 |
|---|---|---|---|---|
| `bridge`（默认） | `eth0` 172.17.0.x | 能（NAT） | 中 | 单机普通服务 |
| 自定义 bridge | `eth0` 172.18.0.x | 能（NAT） | 中，且支持名字解析 | **推荐默认** |
| `host` | 宿主机的全部网卡 | 能（直接用） | 无 | 性能敏感、需要真实源 IP |
| `none` | 只有 `lo` | 不能 | 完全 | 纯计算任务、离线批处理 |
| `container:<id>` | 和另一个容器共用 | 跟随对方 | 无（两者共享） | K8s Pod 的实现原理 |

## bridge：默认但不好用

`docker run` 不指定网络时，容器接入 `bridge` 网络。它的实现是：

```text
容器内 eth0 (172.17.0.2)
    ↕ veth pair（一对虚拟网线，两端互通）
宿主机 veth3a4b5c (接在 docker0 上)
    ↕
docker0 网桥 (172.17.0.1/16)
    ↕
宿主机 eth0 (192.168.1.10)
```

`veth pair` 是内核提供的一种虚拟设备：创建时成对出现，从一端发出去的数据包会从另一端出来。所以容器和宿主机之间像是插了一根网线。

`docker0` 是一个 Linux 网桥（类似虚拟交换机），所有容器的 veth 都接在它上面。它的 IP 是 `172.17.0.1`，是容器的默认网关。

出网时，源地址 `172.17.0.2` 被 SNAT 成宿主机的 `192.168.1.10`（一条 iptables MASQUERADE 规则）。所以外面看到的是宿主机的 IP，不是容器的。

**默认 bridge 最大的问题：不支持名字解析。**

```bash
docker run -d --name db postgres:16
docker run --rm --link db:db alpine ping -c1 db
```

`--link` 是老办法，已经废弃。不加 `--link`，容器里 `ping db` 直接失败：

```text
ping: bad address 'db'
```

因为默认 bridge 网络没有内嵌 DNS，容器只能用 IP 互相访问。而 IP 是动态分配的，重启就变。

## 自定义 bridge：多一个 DNS

```bash
docker network create app-net
docker run -d --name db --network app-net postgres:16
docker run --rm --network app-net alpine ping -c1 db
# PING db (172.18.0.2): 56 data bytes
```

就多了一行 `--network app-net`，名字解析就能用了。

原因是：Docker 在自定义网络上启用了内嵌 DNS 服务器（监听 `127.0.0.11:53`），它会解析同一网络内的容器名、容器别名、以及 `--network-alias`。

这个差别是设计上的历史遗留——默认 bridge 为了兼容早期的 `--link` 机制，没有启用 DNS。新项目应该一律用自定义网络。

```bash
# compose 会自动创建自定义网络，所以 compose 里用服务名访问是正常的
services:
  app:
    environment:
      DB_HOST: db        # 直接写服务名
  db:
    image: postgres:16
```

compose 默认创建一个 `<项目名>_default` 的自定义 bridge 网络，所有服务自动加入。这就是「compose 里能用服务名」的原因。

## host：没有隔离，但有真实 IP

```bash
docker run --network host nginx
```

容器直接使用宿主机的网络 namespace：没有 veth，没有 NAT，没有端口映射。容器里的 `nginx` 监听 80，宿主机上就是 80。

好处：

- **性能**：省掉 veth 和 NAT 的开销，高吞吐场景能提升 5% 到 15%
- **真实源 IP**：服务看到的客户端 IP 就是真实 IP，不是 `172.17.0.1`
- **任意端口**：不需要预先规划端口映射

坏处：

- **端口冲突**：两个 host 模式的容器不能都监听 80
- **没有隔离**：容器能改宿主机的 iptables、能抓宿主机所有网卡的包
- **`-p` 参数失效**：host 模式下 `-p` 会被忽略并给警告

host 模式在 Linux 上可用。在 Docker Desktop（Mac/Windows）上，host 模式实际指向的是虚拟机，不是你的 Mac，所以效果和预期不同。

## none：完全离线

```bash
docker run --network none alpine ip addr
# 1: lo: <LOOPBACK,UP,LOWER_UP> ...
```

只有 `lo`。没有 `eth0`，没有任何对外连接。

用途：

- **安全隔离**：处理敏感数据的任务，确保不会外传
- **纯计算**：CPU 密集的批处理，不需要网络
- **调试网络问题**：排除网络干扰，确认问题在应用还是网络

## container：共享另一个容器的网络

```bash
docker run -d --name app myapp
docker run --rm --network container:app nicolaka/netshoot tcpdump -i eth0
```

第二个容器和 `app` 共享同一个网络 namespace：同样的网卡、同样的 IP、同样的端口空间。所以它能抓到 `app` 的所有流量，而且不需要额外配置。

这正是 **K8s Pod 的实现原理**。一个 Pod 里的所有容器共享网络 namespace，所以它们能用 `localhost` 互相访问，端口不能重复。

K8s 里那个负责建网络 namespace 的「隐形容器」叫 pause 容器，它的作用就是「占住 namespace，让业务容器加进来」。

## 网络诊断的四个命令

```bash
# 1) 看容器接了哪些网络、IP 是多少
docker inspect app --format '{{json .NetworkSettings.Networks}}' | jq

# 2) 看网桥上有哪些接口
brctl show docker0
# 或者新版
ip link show master docker0

# 3) 看 veth 的对应关系（容器内 eth0 对应宿主机哪个 veth）
docker exec app cat /sys/class/net/eth0/iflink
# 15
ip link | grep "^15:"
# 15: veth3a4b5c@if14: <BROADCAST,MULTICAST,UP,LOWER_UP>

# 4) 抓包
docker run --rm --net container:app nicolaka/netshoot tcpdump -i eth0 -nn
```

第 3 条特别有用。容器里的 `eth0` 和宿主机上的 `vethXXX` 是同一根网线的两端，通过 `iflink` 号能对上。

## 一个常被问的问题：容器能 ping 通外网，但外部访问不了容器

这不是网络配置问题，是**没有做端口映射**。

```bash
docker run -d nginx          # 容器能出网，但外面访问不了
docker run -d -p 8080:80 nginx   # 外面能访问 8080
```

默认 bridge 网络下，容器 IP（172.17.0.x）只在宿主机内部可见，外部网络不知道这个地址。要让外部访问，必须通过 `-p` 把宿主机端口映射进去。

下一章讲这个映射到底是怎么实现的。

::: tip 一句话记住
默认 bridge 能通但不能用名字，自定义 bridge 才有内嵌 DNS。生产环境一律自建网络，别用默认的 `docker0`。
:::
