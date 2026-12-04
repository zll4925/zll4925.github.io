<!-- part: 二、二层与三层 -->
# 第 4 章　IP 与路由：掩码、最长匹配、以及 BGP 为什么难

二层解决"同一个网段内怎么找到对方"，三层解决"跨网段怎么走"。

这一层是运维出错最多的一层，因为**掩码写错一个数字，可以让整个网段静默地只剩一半可用**，而且不会有任何报错。

## 4.1 掩码：一个数字的灾难

`192.168.1.10/24` 里的 `/24` 表示前 24 位是网络号。

```text
/24 = 255.255.255.0
可用地址：192.168.1.1 ~ 192.168.1.254
网络地址：192.168.1.0（不能用）
广播地址：192.168.1.255（不能用）
主机数：254
```

### 掩码写错的三种后果

**后果一：本该通的通不了。**

```text
机器 A：192.168.1.10/24   认为 192.168.2.5 是"别的网段"，发给网关
机器 B：192.168.2.5/16    认为 192.168.1.10 是"同网段"，直接 ARP

结果：A 发给网关，网关也不知道 192.168.2.5 在哪（因为网关的掩码是 /24）
      → 不通
```

**后果二：本该隔离的能通。**

```text
两个业务本来要用不同网段隔离，但其中一个写了 /16，把另一个也包进来了。
结果：跨业务的流量直接走二层，绕过了防火墙。
```

这是一个**安全问题**，不只是连通性问题。

**后果三：地址冲突。**

两个不同网段用了相同的地址范围（比如都用 192.168.1.0/24），如果它们在同一个二层域里，就会冲突。如果被路由器隔开，则是"地址重叠"，会导致路由混乱。

### 常用掩码速查

| CIDR | 掩码 | 可用主机数 | /24 的倍数 |
|---|---|---|---|
| /30 | 255.255.255.252 | 2 | — |
| /29 | 255.255.255.248 | 6 | — |
| /28 | 255.255.255.240 | 14 | — |
| /27 | 255.255.255.224 | 30 | — |
| /26 | 255.255.255.192 | 62 | — |
| /25 | 255.255.255.128 | 126 | — |
| **/24** | **255.255.255.0** | **254** | 1 |
| /23 | 255.255.254.0 | 510 | 2 |
| /22 | 255.255.252.0 | 1022 | 4 |
| /20 | 255.255.240.0 | 4094 | 16 |
| /16 | 255.255.0.0 | 65534 | 256 |

```bash
# Linux 上算子网（ipcalc 需要安装）
ipcalc 192.168.1.10/24
# 或者用 python 一行
python3 -c "import ipaddress; n=ipaddress.ip_network('192.168.1.0/24'); print(n.netmask, n.num_addresses)"
```

::: tip 一句话记住
**`/24` 有 254 个可用地址，`/23` 有 510 个。** 很多人以为"翻倍就是 508"，实际是 510——因为网络地址和广播地址各只有一个，不是每半段各一个。

更常错的是：`192.168.1.0/23` 的地址范围是 `192.168.0.0 ~ 192.168.1.255`，**不是 `192.168.1.0 ~ 192.168.2.255`**。奇数开头的 /23 是无效的（网络地址必须是 2 的倍数）。
:::

## 4.2 路由表与最长匹配

路由器的核心是一张表：

```text
目的网络          下一跳           出接口    度量
0.0.0.0/0        10.0.0.1        eth0     0        ← 默认路由
10.0.0.0/8       直连            eth1     0
10.1.0.0/16      10.0.0.2        eth0     10
10.1.5.0/24      10.0.0.3        eth0     5
```

**最长匹配原则**：来一个包去 `10.1.5.100`，四条路由都"匹配"（因为都在范围内），选**掩码最长**的那条（`/24`），走 `10.0.0.3`。

这个原则解释了一个常见困惑：**"我明明配了默认路由，为什么不通？"** 因为有一条更具体的路由匹配到了，而它是错的。

```bash
# 查看路由表
ip route show
# default via 10.0.0.1 dev eth0 proto static
# 10.0.0.0/24 dev eth0 proto kernel scope link src 10.0.0.10
# 10.1.5.0/24 via 10.0.0.3 dev eth0

# 查某个地址会走哪条路由
ip route get 10.1.5.100
# 10.1.5.100 via 10.0.0.3 dev eth0 src 10.0.0.10 uid 0
```

**`ip route get` 是排障最有用的一条命令。** 它直接告诉你"内核会怎么转发这个包"，包括源地址选择、出接口、下一跳。

### 路由优先级（Linux）

同一目的网络有多条路由时，Linux 按这个顺序选：

1. **metric 小的优先**
2. metric 相同 → 按路由类型（直连 > 静态 > 动态）
3. 仍然相同 → 可能做 ECMP（多路径负载均衡）

```bash
# 加一条带 metric 的路由
ip route add 10.2.0.0/16 via 10.0.0.4 dev eth0 metric 100

# 查看所有路由（含 metric）
ip route show table all
```

### 策略路由

有时候你需要的不是"目的地址决定路由"，而是"源地址决定路由"——比如两条出口线路，不同业务走不同线路。

```bash
# 创建路由表（编号 100，名字 custom）
echo "100 custom" >> /etc/iproute2/rt_tables

# 在 custom 表里加路由
ip route add default via 10.0.1.1 dev eth1 table custom

# 规则：源地址是 10.0.5.0/24 的，查 custom 表
ip rule add from 10.0.5.0/24 table custom

# 查看规则
ip rule show
# 0:	from all lookup local
# 32765:	from 10.0.5.0/24 lookup custom
# 32766:	from all lookup main
# 32767:	from all lookup default
```

策略路由在多线接入的场景下几乎必需，但它的调试成本高——**因为 `ip route get` 要加 `from` 才能看到真实路径**：

```bash
ip route get 8.8.8.8 from 10.0.5.10
```

## 4.3 静态路由与动态路由

| | 静态 | 动态（OSPF/BGP） |
|---|---|---|
| 配置 | 手工写每一条 | 协议自动学习 |
| 收敛 | 立即（但不会自动适应） | 秒级到分钟级 |
| 适用 | 小型网络、末梢、默认路由 | 中大型、多路径、冗余 |

静态路由的经典问题：**写了去的路，忘了回的路。**

```text
A ──── R1 ──── R2 ──── B

R1 上有：ip route add 192.168.2.0/24 via R2
R2 上没有回程路由：A 的网段 192.168.1.0/24 怎么走？

结果：A ping B，请求到了 B，B 的回包发给 R2 的默认路由（可能指向互联网）
     → 超时。而 B 上抓包能看到"收到请求，也发了回复"。
```

**双向确认原则**：任何跨网段的连通性问题，都要在**两端同时**看路由表。

```bash
# 在 B 上抓包看回包发了没有
tcpdump -i any -n icmp
# 如果看到 "echo request" 但没有 "echo reply" → 请求没被处理
# 如果看到 reply 但 A 收不到 → 回程路由问题
```

## 4.4 OSPF：内部网关协议

OSPF 用于一个自治系统（AS）内部，核心是**链路状态**：每台路由器把自己知道的链路状态广播出去，所有路由器拼出完整的拓扑图，各自算最短路径（Dijkstra）。

### 邻居建立的七个状态

```text
Down → Init → 2-Way → ExStart → Exchange → Loading → Full
```

排障时只需要记住三个关键点：

| 卡在 | 原因 |
|---|---|
| `Init` | 单向收到 Hello，对端没收到我们的 |
| `2-Way` | 双方都收到了，但还在选 DR/BDR（广播网络上正常会停在这里） |
| `ExStart` / `Exchange` | **MTU 不一致**（最常见的卡点） |
| `Loading` | LSA 传输出问题 |

::: warn 小心踩坑
**OSPF 邻居卡在 ExStart，90% 是 MTU 不一致。**

因为 OSPF 的 DBD（数据库描述）包在协商阶段不允许分片。两端 MTU 不同，大的 DBD 包被丢弃，状态机就一直重试。

**两个解法**：
```bash
# 解法一：把两端 MTU 改成一致（推荐）
interface Gi0/1
 mtu 9000

# 解法二：让 OSPF 忽略 MTU 检查（应急）
interface Gi0/1
 ip ospf mtu-ignore
```

这个坑在"一端配了 Jumbo Frame、另一端忘了"的环境里极其常见。
:::

### OSPF 的常用命令

```bash
# Cisco
show ip ospf neighbor              # 邻居状态
show ip ospf interface brief       # 接口上的 OSPF 参数
show ip route ospf                 # OSPF 学到的路由
show ip ospf database              # 链路状态数据库

# 华为
display ospf peer
display ospf interface
display ospf routing

# Linux（FRR）
vtysh -c "show ip ospf neighbor"
```

### OSPF 的三类区域

```text
Area 0（骨干区域）：所有其他区域必须连着它
Area 1、2...（普通区域）：可以有完整的 LSA
Stub / NSSA：不允许外部 LSA 进入，减少表项
```

**规则：所有非骨干区域必须通过 ABR 连到 Area 0。** 如果两个区域直接相连而不经过 Area 0，OSPF 不会建立邻接——这是设计上的防环机制。

## 4.5 BGP：为什么两个邻居建不起来

BGP 是互联网的粘合剂，也是运维最难掌握的一个协议。它的配置不难，难在**状态机**和**策略**。

### BGP 的六个状态

```text
Idle → Connect → Active → OpenSent → OpenConfirm → Established
```

| 卡在 | 常见原因 |
|---|---|
| `Idle` | 没有去往邻居的路由，或者被 shutdown |
| `Active` | **TCP 179 连不上**——路由不通、被防火墙拦、对端没配 |
| `OpenSent` | 收到 TCP 但 Open 报文有问题（版本、AS 号） |
| `OpenConfirm` | 认证失败、Hold Time 不匹配 |
| `Established` | 正常 |

### 三个最经典的建不起来的原因

**原因一：`update-source` 没配。** 路由器有多个接口，BGP 用哪个源地址去连邻居？默认用出口接口的地址，而对端可能只认某个特定的 loopback 地址。

```bash
router bgp 65001
 neighbor 10.0.0.2 remote-as 65002
 neighbor 10.0.0.2 update-source Loopback0     ← 必须指定
```

**原因二：eBGP 多跳。** eBGP 默认要求邻居直连（TTL=1）。如果隔了一台路由器，需要：

```bash
neighbor 10.0.0.2 ebgp-multihop 2
```

**原因三：`next-hop-self` 没配。** iBGP 传路由时不会改下一跳。如果 A 从 eBGP 学到一条路由，传给 iBGP 邻居 B，B 看到的下一跳还是外部地址——但 B 可能不知道怎么去那个外部地址。

```bash
router bgp 65001
 neighbor 10.0.0.3 remote-as 65001
 neighbor 10.0.0.3 next-hop-self
```

```bash
# 排障命令
show ip bgp summary
# Neighbor    V  AS    MsgRcvd MsgSent  TblVer  InQ OutQ Up/Down  State/PfxRcd
# 10.0.0.2    4  65002   1234    1250     45      0   0   1d02h    120
#                        ↑                                          ↑
#                     正常收发                              Established + 收到120条路由
#
# 如果 State 列显示 "Active" 或 "Idle" → 没建起来

show ip bgp neighbors 10.0.0.2        # 详细信息，看最后错误
show tcp brief | include 179          # TCP 层是否连上
```

## 4.6 ECMP：多路径负载均衡

当有多条等价的路径时，路由协议会同时使用它们。

```bash
# Linux 加多条等价路由
ip route add 10.2.0.0/16 \
  nexthop via 10.0.0.4 dev eth0 weight 1 \
  nexthop via 10.0.0.5 dev eth0 weight 1

# 查看
ip route show 10.2.0.0/16
# 10.2.0.0/16
#	nexthop via 10.0.0.4 dev eth0 weight 1
#	nexthop via 10.0.0.5 dev eth0 weight 1
```

Linux 的 ECMP 哈希默认基于**源 IP + 目的 IP**（可调）：

```bash
# 查看当前哈希策略
sysctl net.ipv4.fib_multipath_hash_policy
# 0 = 按 L3（源+目的 IP）
# 1 = 按 L4（加端口）

# 改成按 L4 哈希，让同一条连接的两端流量也能分散
sysctl -w net.ipv4.fib_multipath_hash_policy=1
```

::: warn 小心踩坑
**ECMP 按流哈希，所以单条大流量只走一条路径。** 这和链路聚合是同一个问题。

另外：**ECMP 不保证对称。** A→B 走路径 1，B→A 可能走路径 2。如果中间有状态防火墙，这会导致会话被丢弃（因为防火墙只看到单向流量）。

这是"跨机房访问偶发超时"的经典原因之一。解法是让防火墙做非对称路由处理，或者规划成对称路径。
:::

## 4.7 一个完整的排障流程

从一台机器"不通"到定位，这个顺序可以覆盖 90% 的情况。

```bash
# 第 1 步：本机地址和路由
ip addr show
ip route show
ip route get <目标IP>          # 内核实际会怎么走

# 第 2 步：二层可达性（同网段才需要）
arping -c 2 <目标IP>
ip neigh show <目标IP>

# 第 3 步：三层可达性
ping -c 4 <网关>
ping -c 4 <目标IP>

# 第 4 步：路径
traceroute -n <目标IP>          # ICMP
# 或
traceroute -T -p 443 <目标IP>   # TCP，穿透 ICMP 封锁
# 或
mtr -n -c 20 <目标IP>           # 持续统计，看每跳丢包

# 第 5 步：端口
nc -zv <目标IP> 443
# 或
timeout 3 bash -c "echo > /dev/tcp/<目标IP>/443" && echo open || echo closed

# 第 6 步：抓包（最重要的一步）
tcpdump -i any -n host <目标IP> and port 443 -c 20
```

**关键是第 6 步。** 前面五步只是缩小范围，抓包才能看到真相：

| 抓到什么 | 说明 |
|---|---|
| SYN 发出，没有 SYN-ACK | 对端没收到（路由/防火墙），或对端没监听 |
| SYN 发出，有 RST 回来 | 对端收到了，但端口没开，或被防火墙 REJECT |
| SYN 发出，SYN-ACK 回来，但没有 ACK | 本机的问题（或中间设备丢包） |
| 完全没有包 | 路由问题，包根本没出去 |
| 大量重传 | 中间丢包，物理层或拥塞 |

```bash
# 同时抓两端（最有效的方法）
# 在客户端
tcpdump -i any -n host 10.2.3.4 -w /tmp/client.pcap
# 在服务端
tcpdump -i any -n host 10.1.2.3 -w /tmp/server.pcap

# 对比两个 pcap：发出的包在另一端有没有收到
```

::: tip 一句话记住
**两端同时抓包，是网络排障的核武器。** 它能把"包丢在哪一段"这个问题变成"左边有、右边没有，所以丢在中间"这样一个确定的事实。

几乎所有"扯不清是谁的问题"的故障，都是因为没人做这件事。
:::

## 4.8 iproute2：`ip` 命令的完整用法

前面几节用的都是 `ip`，但只用了它的一小部分。`ip` 不是"新版 ifconfig"，它是**内核网络对象的统一操作接口**——`ifconfig` 只看得到接口和地址，而 `ip` 能操作地址、路由、策略、邻居、隧道、VRF、命名空间，所有东西。

这一节把实际运维里真正会用到的部分过一遍。

### 4.8.1 对象、动作、参数：`ip` 的语法是固定的

```text
ip  [ -4 | -6 ]  OBJECT  COMMAND  [ ARGS ]
     └─ 协议族    └─ 对象   └─ 动作
```

七个对象，覆盖内核网络栈的每一层：

| 对象 | 对应什么 | 常用动作 |
|---|---|---|
| `link` | 网卡、veth、bond、vlan、bridge | `show` `set` `add` `del` |
| `addr` | IP 地址（IPv4/IPv6） | `show` `add` `del` `flush` |
| `route` | 路由表 | `show` `add` `del` `get` `replace` |
| `rule` | 策略路由规则 | `show` `add` `del` |
| `neigh` | ARP/NDP 邻居表 | `show` `add` `del` `flush` |
| `netns` | 网络命名空间 | `add` `del` `exec` `list` |
| `tunnel` | IPIP/GRE/VXLAN/VXLAN-GPE | `show` `add` `del` |

```bash
ip -br addr                 # -br = brief，一行一个接口，最常用
ip -br link                 # 只看 up/down 和 MAC
ip -4 -br addr              # 只看 IPv4
ip -6 route show table all  # 看所有路由表（含 local/main/default）
ip -s -s link show eth0     # 两层统计（-s 一次是概要，两次是明细）
```

::: warn 小心踩坑
**`ip addr add 10.0.0.5/24 dev eth0` 不会让接口 up。** 新建的 link（veth、dummy、bridge）默认是 `DOWN` 状态，地址加了也不通。必须先 `ip link set dev eth0 up`。

反过来还有一个更隐蔽的坑：`ip addr del` 删掉最后一个地址时，内核会把接口置为 down，连 IPv6 的 link-local 都没有了。
:::

### 4.8.2 `ip route`：路由表不只有 main

`ip route show` 默认只看 `main` 表。内核实际有四张表在跑：

| 表 | 编号 | 谁写进去的 | 什么时候看 |
|---|---|---|---|
| `local` | 255 | 内核自动（本机所有地址） | 想知道"哪些地址被判为本机" |
| `main` | 254 | 你（`ip route add`） | 日常 |
| `default` | 253 | 动态路由协议（部分场景） | 少见 |
| `unspec` | 0 | 保留 | — |

```bash
ip route show table all | head -20   # 四张表一起看

# 一条 main 表里的路由长什么样
# default via 10.1.0.1 dev eth0 proto static metric 100
#   10.1.0.0/24 dev eth0 proto kernel scope link src 10.1.0.50
#   10.2.0.0/16 via 10.1.0.254 dev eth0

ip route get 10.2.3.4
# 10.2.3.4 via 10.1.0.254 dev eth0 src 10.1.0.50 uid 0
#     cache
```

`ip route get` 输出的 `src` 是**内核选定的源地址**，这是它比 `ip route show` 强的地方。多网卡机器上源地址选错，是"能通但对方回包回不来"的根源。

```bash
# 指定从哪个源去访问，验证源地址选择
ip route get 10.2.3.4 from 10.1.0.51

# 加一条带度量的路由（metric 小的优先）
ip route add 10.3.0.0/16 via 10.1.0.253 dev eth0 metric 50

# replace：不存在就加，存在就改（比 add 安全，不会因为已存在而报错）
ip route replace 10.3.0.0/16 via 10.1.0.252 dev eth0

# 黑洞路由：丢掉，并回 ICMP 不可达
ip route add blackhole 10.9.0.0/16

# 不可达：明确告诉发送方"这个网段不存在"
ip route add unreachable 10.9.0.0/16

# 删除
ip route del 10.3.0.0/16 via 10.1.0.253
```

::: tip 一句话记住
**`blackhole` 和 `unreachable` 的区别是回不回包。** 黑洞静默丢弃（对端表现为超时），不可达回 ICMP（对端表现为 `No route to host`，秒失败）。

排查时"超时"和"拒绝"是两个不同的方向：超时说明包进了黑洞或被 `DROP`，秒失败说明有设备明确拒绝了它。
:::

### 4.8.3 策略路由：一个"我能访问别人，别人访问不了我"的标准答案

默认情况下**所有流量共用一张路由表**，按目的地址选路。但现实里经常需要"按源地址选路"——比如双线机房，电信用户从电信口回，联通用户从联通口回。这就要**策略路由（policy routing）**。

原理是三张东西的配合：

```text
报文 → [rule 表：按什么条件选哪张表] → [指定的路由表] → 出接口
```

```bash
# 场景：一台双线服务器，eth0 接电信 100.64.1.10/24，eth1 接联通 100.65.1.10/24
# 目标：从 100.65.x.x 进来的流量，回包必须从 eth1 出去

# 1) 新建一张自定义路由表（编号 1-252 可用，名字写在 /etc/iproute2/rt_tables）
echo "100 unicom" >> /etc/iproute2/rt_tables

# 2) 往这张表里写"从这里出去怎么走"
ip route add default via 100.65.1.1 dev eth1 table 100
ip route add 100.65.1.0/24 dev eth1 src 100.65.1.10 table 100

# 3) 写规则：源地址是联通段的，查表 100
ip rule add from 100.65.1.10 lookup 100 priority 100

# 4) 看规则（数字小的先匹配）
ip rule show
# 0:      from all lookup local
# 100:    from 100.65.1.10 lookup unicom
# 32766:  from all lookup main
# 32767:  from all lookup default
```

::: warn 小心踩坑
`ip rule` 的三个优先级数字是内置的：**0（local）最高，32766（main）其次，32767（default）最后**。你新加的规则必须落在 0 和 32766 之间，否则永远不会命中。

`ip rule add` 不加 `priority` 时，内核会挑一个空位（通常是 32765），这会导致你以为是"第一条"的规则实际排在很后面。**永远显式写 priority。**
:::

策略路由最经典的两个用途：

```bash
# 用途一：强制某源 IP 的流量走特定网关（多出口分流）
ip rule add from 192.168.10.0/24 lookup 200 priority 200
ip route add default via 172.16.0.1 table 200

# 用途二：让本机访问某个目标时不用 VPN 隧道（拆分流）
ip rule add to 10.0.0.0/8 lookup main priority 150
```

排查策略路由，顺序永远是"规则 → 表 → 最终决策"：

```bash
ip rule show                      # 规则命中哪张表
ip route show table 100           # 那张表里有什么
ip route get 8.8.8.8 from 100.65.1.10   # 带源地址，看内核的真实决策 ★
```

::: tip 一句话记住
**`ip route get` 不带 `from` 时用的是"本机发起"的视角，带 `from` 才是"转发别人流量"的视角。** 策略路由出问题，90% 是因为查的时候忘了 `from`。

而且要注意 `ip rule` 对**转发流量**（`forward`）和**本机流量**（`local`）是统一生效的——它不区分方向，只看源/目的/防火墙标记。
:::

### 4.8.4 VRF：把一台机器切成几个"独立的三层设备"

VRF（Virtual Routing and Forwarding）比策略路由更彻底：它不是"选哪张表"，而是**把接口、路由表、ARP 表整组绑定**，形成互不可见的独立路由域。等价于在一台 Linux 上模拟出多台三层交换机。

最典型的场景：**同一台服务器同时放两个客户的业务，两边都用 `10.0.0.0/8`，地址冲突但必须隔离。**

```bash
# 1) 建 VRF
ip link add vrf-custA type vrf table 1001
ip link add vrf-custB type vrf table 1002
ip link set vrf-custA up
ip link set vrf-custB up

# 2) 把物理口/子接口绑进 VRF
ip link set eth1 master vrf-custA
ip link set eth2 master vrf-custB

# 3) 在 VRF 里配地址（注意配置和查询都要带 vrf）
ip addr add 10.0.0.5/24 dev eth1
ip route add default via 10.0.0.1 table 1001

# 4) 查的时候必须指定
ip route show vrf vrf-custA
ip addr show vrf vrf-custA

# 5) 从某个 VRF 里执行命令（诊断必用）
ip vrf exec vrf-custA ping -c 2 10.0.0.1
ip vrf exec vrf-custA ssh 10.0.0.1
```

::: warn 小心踩坑
**VRF 里的接口，地址在默认命名空间里看不见。** 不写 `vrf vrf-custA` 就会得到空结果，然后误判"地址没配上"。

第二个坑：VRF 只隔离**三层转发**。两个 VRF 之间的互访需要显式拉线（veth 对）或者由上层设备做策略。它们不像 VLAN 那样能在同一个广播域里靠 tag 分开。
:::

### 4.8.5 `ip neigh`：ARP 表不是只读的

```bash
ip neigh show                       # 全部邻居
ip neigh show dev eth0              # 指定接口
ip -s neigh show                    # 带命中统计
ip neigh show 10.1.0.254            # 单个
```

`ip neigh` 的第二列是**状态**，这是排障的关键信息：

| 状态 | 含义 | 说明 |
|---|---|---|
| `REACHABLE` | 最近确认可达 | 正常 |
| `STALE` | 曾经可达，但已过期 | **正常**，下次用会重新确认 |
| `DELAY` | 过期后发包了，正在等确认 | 短暂状态 |
| `PROBE` | 正在发 ARP 探测 | 短暂状态 |
| `FAILED` | 解析失败 | 对端真不在，或 VLAN 不对 |
| `INCOMPLETE` | 发了 ARP 没回应 | 与 FAILED 类似，出现更早 |
| `PERMANENT` | 静态绑定 | 不老化 |

```bash
# 手工清一条（换了设备但 MAC 还是旧的）
ip neigh del 10.1.0.254 dev eth0
ip neigh flush dev eth0                   # 清整个接口
ip neigh flush all                        # 清全部

# 静态绑定（防止 ARP 欺骗，或对端不响应 ARP）
ip neigh add 10.1.0.254 lladdr 00:11:22:33:44:55 dev eth0 nud permanent
```

::: tip 一句话记住
**`STALE` 不是故障。** 大量 `STALE` 是 Linux 的正常行为——它意味着缓存里还有记录，但需要重新确认。

真正要看的是 `FAILED` 和 `INCOMPLETE`：**这两种状态成片出现，说明二层断了**（VLAN 不通、网线松、对端关机、ARP 被隔离）。
:::

### 4.8.6 地址与接口的干净操作

```bash
# 加第二个地址（同一接口多 IP，最常用的VIP 做法）
ip addr add 10.1.0.60/24 dev eth0

# 加一个不带掩码的附加地址（避免自动生成同网段路由）
ip addr add 10.1.0.60/32 dev eth0

# 改 MAC
ip link set dev eth0 address 00:11:22:33:44:66
ip link set dev eth0 down && ip link set dev eth0 up    # 改完要 down/up 才生效

# 改 MTU
ip link set dev eth0 mtu 9000

# 改队列长度（高吞吐场景下丢包的一个隐藏原因）
ip link set dev eth0 txqueuelen 10000

# 打开/关闭接口
ip link set dev eth0 down
ip link set dev eth0 up

# 看接口是否混杂模式、是否 up、MTU、qdisc
ip -d link show eth0
```

`-d`（detail）会打出接口的驱动信息和各种属性，排查 bond/vlan/bridge 时比 `ip link show` 有用得多：

```bash
ip -d link show type bond        # 看 bond 的模式、心跳间隔
ip -d link show type vlan        # 看 VLAN id 和父接口
ip -d link show type bridge      # 看 bridge 的 STP、ageing 参数
```

### 4.8.7 命令速查

```bash
# ---- 看 ----
ip -br addr                      # 一行一个接口 ★
ip -br link                      # up/down
ip route show table all          # 所有路由表
ip -s -s link show eth0          # 完整错误统计
ip -d link show eth0             # 驱动细节

# ---- 决策 ----
ip route get <IP>                # 内核怎么走 ★
ip rule show                     # 策略路由规则
ip route get <IP> from <SRC>     # 带源地址的决策 ★

# ---- 改 ----
ip addr add/del/change <IP/MASK> dev <IF>
ip link set dev <IF> up|down|mtu|address|txqueuelen
ip route add/replace/del <NET> via <GW> dev <IF> [metric N] [table N]
ip rule add from <SRC> lookup <TABLE> priority <N>
ip neigh del/flush/add ...

# ---- 命名空间（实验必用）----
ip netns add ns1
ip netns exec ns1 <cmd>
ip link set veth1 netns ns1
ip netns list
ip netns del ns1
```

## 4.9 本章小结

三句话：

**第一句：`ip route get` 比 `ip route show` 有用十倍。** 它告诉你内核的真实决策，包括源地址选择和下一跳。

**第二句：任何跨网段问题，都要在两端同时看。** 单向通、回程路由缺失、非对称路径，这些都只有两端对比才看得出来。

**第三句：OSPF 卡 ExStart 查 MTU，BGP 卡 Active 查路由和 179。** 这两个是最常见的，占了邻居建不起来的绝大多数。

下一章进入边界：**防火墙**。五元组怎么匹配、状态检测为什么是双刃剑、NAT 的四种类型、以及为什么"策略看起来是对的但就是不通"。
