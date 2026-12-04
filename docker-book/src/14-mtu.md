# 第十四章　MTU：那个「ping 得通但网页打不开」的问题

::: note 本章要回答
为什么容器能 `ping` 通外部、`curl` 却卡住不动？VXLAN 为什么要把 MTU 减 50？云上为什么更容易遇到这个问题？
:::

## 一个典型的故障现场

```bash
docker exec app ping -c3 api.example.com
# 3 packets transmitted, 3 received, 0% packet loss    ← 正常

docker exec app curl -v https://api.example.com
# * Connected to api.example.com (203.0.113.5) port 443
# * TLSv1.3 (OUT), TLS handshake, Client hello (1)
# （卡住 30 秒，然后超时）
```

TCP 连接建立了，ClientHello 发出去了，然后什么都没回来。

这种「小包通、大包丢」的现象，九成是 MTU 问题。

## MTU 是什么，为什么会有不匹配

MTU（Maximum Transmission Unit）是一个网络接口能发送的**单个数据帧的最大负载**。以太网的标准值是 1500 字节。

当一个包超过路径上某一段的 MTU，有两种处理方式：

- **分片**（fragmentation）：拆成多个小包。IPv4 允许，但性能和可靠性都差。
- **丢弃 + 通知**：丢弃并回一个 ICMP `Fragmentation Needed`（Type 3 Code 4），告诉发送方「下次发小一点」。

现代网络普遍设置 `DF`（Don't Fragment）标志，走第二条路。这就是 **PMTUD**（Path MTU Discovery）。

问题在于：**ICMP 经常被防火墙拦掉。**

一旦 ICMP 被拦，发送方永远收不到「包太大」的通知，就会一直重传那个大包，一直失败。表现就是「连接建立成功，数据传不过去」。

## 容器里的 MTU 从哪来

容器 `eth0` 的 MTU 继承自它接入的网桥，网桥继承自 daemon 的配置：

```bash
docker exec app ip link show eth0
# 2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue

ip link show docker0
# 3: docker0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500
```

默认都是 1500。单机 bridge 网络下，这个值和宿主机网卡一致，不会出问题。

出问题的是这三种情况：

| 场景 | 实际 MTU | 容器默认 1500 的后果 |
|---|---|---|
| 云主机（AWS/GCE VPC） | 9001（jumbo）或 1460 | 通常没事，但跨 VPC 对等连接可能是 1500 |
| IPsec / WireGuard 隧道 | 1500 - 60~80 = 1420~1440 | 大包全丢 |
| Docker overlay（VXLAN） | 1500 - 50 = 1450 | 大包全丢 |

## VXLAN 为什么减 50

overlay 网络把原始以太网帧整个塞进一个新的 UDP 包里，这个过程叫封装。

```text
原始帧：  [以太网头 14][IP 头 20][TCP 头 20][数据 1460]         = 1514

封装后：  [外层以太网 14][外层 IP 20][UDP 8][VXLAN 8]
          [原始帧 1514]
          ────────────────────────────────────────
          总计 1564 字节
```

外层头一共 50 字节（14 + 20 + 8 + 8）。所以内层能承载的最大帧必须减到 1500 - 50 = 1450。

这就是 overlay 网络默认 MTU 1450 的来历。

如果容器还是按 1500 发包，封装后就是 1550 字节，超过物理网卡的 1500，被丢弃。而且因为是在封装之后才超限，PMTUD 可能根本看不到——外层包被丢，内层完全不知情。

## 怎么确认是 MTU 问题

**方法一：用 `ping` 试探。**

```bash
# -M do 禁止分片，-s 指定负载大小
# 1472 + 8(ICMP头) + 20(IP头) = 1500
docker exec app ping -M do -s 1472 -c1 10.0.0.5

# 失败就逐步减小
docker exec app ping -M do -s 1400 -c1 10.0.0.5
docker exec app ping -M do -s 1372 -c1 10.0.0.5
```

能通过的最大 `-s` 值加 28，就是实际的路径 MTU。

**方法二：抓包看有没有 ICMP。**

```bash
docker run --rm --net container:app nicolaka/netshoot \
  tcpdump -i eth0 -nn 'icmp or (tcp and greater 1400)'
```

如果看到 `ICMP 10.0.0.5 unreachable - need to frag (mtu 1450)`，就确认了。

**方法三：对比大小请求。**

```bash
# 小响应正常
curl -s https://httpbin.org/get

# 大响应卡住
curl -s https://httpbin.org/bytes/3000
```

这个对比很直接：同一个服务，小请求通、大请求不通，基本就是 MTU。

## 三种解法

**解法一：调小容器的 MTU。**

```bash
docker network create --opt com.docker.network.driver.mtu=1450 app-net
```

或者在 daemon.json 里全局设：

```json
{
  "mtu": 1450
}
```

注意 `docker0` 的 MTU 不能直接改（改了会被 Docker 重置），要改 daemon.json 后重启 Docker。

**解法二：放行 ICMP。**

如果 PMTUD 能正常工作，MTU 不匹配也不会导致完全不通——只是会多几次重传。

```bash
# 在防火墙上放行 ICMP type 3 code 4
iptables -A INPUT -p icmp --icmp-type fragmentation-needed -j ACCEPT
```

很多云厂商的安全组默认不放行 ICMP，这是「云上 MTU 问题特别多」的原因。

**解法三：在应用层限制包大小。**

治标不治本，但在改不了网络时能用：

```bash
# 让 TCP 主动把 MSS 调小
iptables -A FORWARD -p tcp --tcp-flags SYN,RST SYN \
  -j TCPMSS --clamp-mss-to-pmtu
```

这条规则会自动把 TCP 握手时的 MSS 值调整到路径 MTU 允许的范围。这是最省事的办法，很多 VPN 和云网关都默认这么做。

## 跨主机通信的三条路

单机 Docker 只有 bridge，容器之间靠 `docker0` 交换。跨主机就需要额外的方案。

| 方案 | 原理 | 开销 | 适用 |
|---|---|---|---|
| Docker overlay（Swarm） | VXLAN 封装 | MTU -50，吞吐 -10% | Swarm 集群 |
| macvlan | 容器直接用物理网卡的 MAC 和 IP | 无封装，接近原生 | 需要容器有独立 IP |
| 第三方 CNI（Calico/Flannel/Cilium） | 各有不同，BGP 路由或 eBPF | 视方案而定 | K8s |

**overlay** 的问题是封装开销，以及 MTU 必须统一。集群里有一台机器 MTU 没配好，就会出现「某些 Pod 之间通、某些不通」的诡异现象。

**macvlan** 看起来最理想——容器直接拿到物理网络的 IP，没有 NAT，没有封装。但它有两个限制：

- 需要网卡支持混杂模式，很多云环境不允许
- 宿主机和容器**不能直接通信**（因为 macvlan 接口和宿主机网卡是平级的，不是父子关系）

第二条经常被忽略，导致「容器能访问外部，但宿主机访问不了容器」。

**Cilium（eBPF）** 是目前性能最好的方案，它绕过 iptables，直接在 socket 层做转发和策略。但要求内核 4.19+，运维复杂度也高。

## 一个排查清单

「容器网络不通」按这个顺序查，能覆盖 90% 的情况：

```bash
# 1) 网卡和 IP 是否存在
docker exec app ip addr show eth0

# 2) 路由是否正确
docker exec app ip route

# 3) 能否到达网关
docker exec app ping -c1 $(docker exec app ip route | awk '/default/{print $3}')

# 4) 能否解析域名
docker exec app getent hosts api.example.com

# 5) 小包是否通
docker exec app ping -c3 -s 56 api.example.com

# 6) 大包是否通（MTU 检测）
docker exec app ping -c3 -M do -s 1472 api.example.com

# 7) TCP 端口是否可达
docker exec app nc -zv api.example.com 443
```

第 5 步和第 6 步的差异，就是 MTU 问题的判定依据。

::: tip 一句话记住
「ping 通但大文件传不了」永远是 MTU 问题。overlay 网络减 50，IPsec 减 60 到 80，云上还要考虑 VPC 对等连接的差异——三层叠加起来，1500 变成 1420 是很常见的。
:::
