<!-- part: 一、物理层 -->
# 第 2 章　以太网与交换：MAC、ARP、VLAN、聚合

物理层把比特送过去，但比特要以某种格式组织起来才有意义。这一层就是**以太网帧**。

这一章的问题都是运维每天遇到的：为什么这台机器 ping 不通同网段的另一台？为什么 VLAN 配对了还是不通？为什么做了链路聚合，实际带宽没翻倍？

## 2.1 一个以太网帧长什么样

```text
┌──────────┬──────────┬──────────┬──────────────┬─────┐
│ 目的 MAC │ 源 MAC   │ 类型/长度│    载荷       │ FCS │
│  6 字节  │  6 字节  │  2 字节  │  46-1500 字节│4 字节│
└──────────┴──────────┴──────────┴──────────────┴─────┘
                                     ↑
                            这就是 MTU 的位置
```

三个数字必须记住：

- **MTU = 1500 字节**：载荷最大值。这是以太网的标准，全世界都按它设计。
- **帧最小 64 字节**：载荷不足 46 字节要填充。这是为了 CSMA/CD 的碰撞检测（早期共享介质时代）。
- **Jumbo Frame = 9000 字节**：数据中心内部的"巨帧"，可以减少大流量时的 CPU 开销。

### MTU：一个被严重低估的故障源

MTU 不匹配的症状非常典型：**小包正常，大包卡死**。SSH 能连上（小包），但 `ls` 一个大目录就卡住（大包）；`ping` 通，但 HTTP 传文件超时。

原因：路径上某一跳的 MTU 比源端小，大包到那里被丢弃，而 ICMP 的 `Fragmentation Needed` 消息可能被防火墙拦了，源端不知道要减小，一直在重传。

```bash
# 标准做法：用 DF（不分片）标志逐级探测
ping -M do -s 1472 -c 2 10.0.0.1
# -s 1472 表示载荷 1472 字节，加 28 字节 IP+ICMP 头 = 1500
# 如果成功，MTU 1500 可用
# 如果失败并提示 "Message too long"，减小 -s 再试

# 二分法脚本
for s in 1472 1400 1300 1200; do
  if ping -M do -s $s -c 1 -W 1 10.0.0.1 >/dev/null 2>&1; then
    echo "MTU $((s+28)) OK"; break
  else
    echo "MTU $((s+28)) FAIL"
  fi
done
```

```bash
# Linux 上查看当前 MTU
ip link show eth0 | grep mtu

# 修改（临时）
ip link set eth0 mtu 9000

# 永久（systemd-networkd 或 NetworkManager）
# /etc/systemd/network/10-eth0.network
# [Link]
# MTUBytes=9000
```

::: warn 小心踩坑
**Jumbo Frame 只在整个路径上的所有设备都支持时才有意义。** 如果服务器配了 9000，但路径上有一台交换机的端口 MTU 是 1500，那么大包会被丢弃。

更麻烦的是：某些交换机会**静默丢弃**超大帧而不发 ICMP，导致源端一直重传直到超时。表现出来就是"TCP 连接建立成功但传不了数据"。

**启用 Jumbo Frame 的前提：从源到目的，所有设备（包括虚拟化层、vSwitch、物理交换机、防火墙）全部配置 9000。少一个都不行。**
:::

### 关于 VXLAN 的额外 MTU 开销

如果用了 VXLAN（K8s 的 Overlay 网络、VMware NSX），要注意封装开销：

```text
原始帧        1500
+ VXLAN 头       8
+ UDP 头         8
+ 外层 IP       20
+ 外层以太网    14
= 需要 1550 的物理 MTU

所以 VXLAN 环境的物理接口通常配 MTU 1600 或 9000。
如果物理 MTU 只有 1500，容器内 MTU 要降到 1450。
```

这就是为什么 K8s 里经常要设 `--pod-mtu=1450`。设错了，就是"Pod 之间 ping 通、但大请求超时"。

## 2.2 MAC 地址与交换机的工作方式

交换机是二层设备，它做的事情只有一件：**根据目的 MAC 决定从哪个端口发出去**。

它维护一张 **MAC 地址表**（也叫 CAM 表）：

```text
MAC 地址            端口       VLAN   老化时间
00:1a:2b:3c:4d:5e    Gi0/1      10     300s
00:1a:2b:3c:4d:5f    Gi0/2      10     300s
```

三条规则：

1. **学习**：收到帧，把"源 MAC → 来源端口"记进表里（覆盖旧的）。
2. **转发**：查目的 MAC，命中就从对应端口发。
3. **泛洪**：查不到（Unknown Unicast）、或者是广播/组播，就从**除来源端口外的所有端口**发。

### MAC 表满了会怎样

CAM 表有容量限制（低端交换机几百到几千条）。如果表满了：

- 新学到的 MAC 无法记录
- 所有 Unknown Unicast 全部泛洪
- 泛洪到所有端口 = 所有端口的带宽和 CPU 都被吃掉

**什么情况会让 MAC 表爆？**

- 虚拟机频繁迁移（每次迁移 MAC 出现在新端口）
- MAC 地址欺骗攻击（攻击者伪造大量源 MAC）
- 生成树震荡（拓扑一直在变，MAC 表一直在学习/老化）
- 环路（同一个 MAC 出现在多个端口，反复覆盖）

```bash
# Cisco：看 MAC 表用量
show mac address-table count
# 输出：Total Mac Addresses for this criterion: 8192 / Max: 8192  ← 满了

# 华为
display mac-address total-number
```

::: warn 小心踩坑
**MAC 表满了的第一个症状不是"慢"，是"部分机器不通"。** 因为表里有的能查到（直接转发），没有的泛洪（也能到，但被限速或丢弃）。

更隐蔽的是：**同一个 MAC 在表里出现在两个端口**（flapping），交换机不知道该走哪个，就一直泛洪。这通常是环路或者网卡故障（网卡在乱发帧）。
:::

### 端口安全

```bash
# Cisco：限制每个端口能学到的 MAC 数
interface Gi0/1
 switchport port-security
 switchport port-security maximum 2
 switchport port-security violation restrict
```

这是防 MAC 泛洪攻击的第一道防线，但会误伤虚拟化环境（一台物理口接 20 个 VM）。所以虚拟化环境的接入端口通常要放开限制。

## 2.3 ARP：IP 到 MAC 的翻译，以及它的坑

IP 包头里只有源 IP 和目的 IP，但以太网帧需要目的 MAC。中间的翻译工作由 ARP 完成。

```text
A (10.0.0.1) 想发数据给 B (10.0.0.2)
1. A 查自己的 ARP 表，有没有 10.0.0.2 的 MAC？
2. 没有 → 发 ARP 广播："谁是 10.0.0.2？告诉 10.0.0.1"
3. 广播到同网段所有机器
4. B 收到，单播回复："我是，我的 MAC 是 xx:xx:xx"
5. A 记录，然后发数据
```

```bash
# 查看 ARP 表
ip neigh show
# 10.0.0.2 dev eth0 lladdr 00:1a:2b:3c:4d:5f REACHABLE

# 状态说明：
# REACHABLE    最近确认可达
# STALE        条目有效但需重新确认
# DELAY        等待确认
# FAILED       解析失败（对端不存在）
# INCOMPLETE   正在解析
```

### ARP 的三个坑

**坑一：ARP 表项是"软状态"。** Linux 的 ARP 表默认条目存活 60 秒（`gc_stale_time`），之后变成 STALE，下次使用前会重新确认。如果对端已经换了网卡（MAC 变了），在这段时间内会发错地方。

虚拟化环境里这是常态：**VM 迁移后 MAC 不变，但如果换了网卡就麻烦。**

**坑二：ARP 欺骗。** 攻击者发伪造的 ARP 应答，宣称"10.0.0.1 的 MAC 是我"，流量就被引到攻击者那里。这就是中间人攻击的基础。

**坑三：免费 ARP（Gratuitous ARP）。** 设备主动广播"我是 X，我的 MAC 是 Y"，不等别人问。用途是：

- 主备切换后，新主立刻宣告"这个 VIP 在我这儿"（**这是 failover 能秒切的关键**）
- 检测 IP 冲突（发出后发现别人也用这个 IP）
- 更新交换机和后端的 ARP 缓存

```bash
# 手动发免费 ARP（主备切换后常用）
arping -c 3 -A -I eth0 10.0.0.100
# -A: ARP reply 模式（主动宣告）
# -I: 指定接口

# 或者用 arping 检测 IP 冲突
arping -D -I eth0 10.0.0.100
# -D: 重复地址检测，如果收到应答说明冲突
```

::: tip 一句话记住
**主备切换（keepalived、VIP 漂移）之后，必须发免费 ARP。** 因为交换机和网关的 ARP 缓存还指向旧机器，新的机器收不到流量。

keepalived 的 `vrrp_gna_interval` 就是干这个的。如果切换后"服务在但是不通"，第一件事是看免费 ARP 有没有发出去。
:::

### 同网段通信 vs 跨网段通信

这个区分是一切排障的基础：

```text
A (10.0.0.1/24) → B (10.0.0.2/24)      同网段
  目的 MAC = B 的 MAC，直接发。

A (10.0.0.1/24) → C (10.1.0.1/24)      跨网段
  目的 MAC = 网关的 MAC，IP 目的 = C
  → 网关收到，查路由，转发
```

**所以"ping 不通同网段但能 ping 通网关"意味着什么？** 说明物理层和二层都通（能到网关），问题在二层寻址（ARP）或者对端主机的防火墙。

```bash
# 一步步确认
ip addr show eth0           # 自己的 IP 和掩码对不对
ip route show               # 默认网关在不在
ip neigh show 10.0.0.2      # ARP 有没有解析出来
arping -c 2 10.0.0.2        # 二层能不能到
ping -c 2 10.0.0.2          # 三层能不能到
```

## 2.4 VLAN：把一个交换机切成多个

VLAN 解决的问题：**一台交换机上，不同部门的机器不能互相访问，但共用硬件。**

原理：在每个以太网帧里插一个 4 字节的 **802.1Q tag**。

```text
普通帧：
┌──────┬──────┬──────┬────────┬─────┐
│ DST  │ SRC  │ Type │  Data  │ FCS │
└──────┴──────┴──────┴────────┴─────┘

带 Tag 的帧：
┌──────┬──────┬────────┬──────┬────────┬─────┐
│ DST  │ SRC  │ 0x8100 │ TCI  │  Type  │ ... │
└──────┴──────┴────────┴──────┴────────┴─────┘
                       ┌──┴──┐
                  PCP(3) DEI(1) VID(12)  ← 12 位，最多 4094 个 VLAN
```

VLAN ID 范围：**1-4094**（0 和 4095 保留）。这就是"最多 4000 多个 VLAN"的由来。

### Access 口与 Trunk 口

| 类型 | 行为 | 用途 |
|---|---|---|
| **Access** | 只属于一个 VLAN，进出都不带 tag | 接终端设备（服务器、PC） |
| **Trunk** | 承载多个 VLAN，帧带 tag 通过 | 交换机之间的上联 |

关键理解：**Access 口是"边缘"，tag 在那里被剥掉；Trunk 是"干线"，tag 在那里被保留。**

```text
服务器 A (VLAN 10) ──[Access Gi0/1]── 交换机 ──[Trunk Gi0/24]── 交换机 ──[Access Gi0/5]── 服务器 B (VLAN 10)

服务器 A 发出的帧：无 tag
交换机入口：打上 VID=10
Trunk 出口：带着 VID=10 发出
对端交换机入口：看到 VID=10，知道属于 VLAN 10
出口 Access 口：剥掉 tag
服务器 B 收到的帧：无 tag
```

### 最常见的 VLAN 故障：Trunk 没放行

```bash
# Cisco：配置 Trunk 并允许特定 VLAN
interface Gi0/24
 switchport mode trunk
 switchport trunk allowed vlan 10,20,30

# 华为
interface GigabitEthernet0/0/24
 port link-type trunk
 port trunk allow-pass vlan 10 20 30
```

**陷阱：`switchport trunk allowed vlan` 是"覆盖"，不是"追加"。**

```bash
# 错：想加 VLAN 40，结果只剩 40
switchport trunk allowed vlan 40

# 对：先加，或者一次性写全
switchport trunk allowed vlan add 40
switchport trunk allowed vlan 10,20,30,40
```

这一条造成了无数起"改了配置之后全网断"。**在生产环境改 allowed vlan 之前，一定先 `show running-config` 抄下当前值。**

```bash
# 检查 Trunk 状态（Cisco）
show interfaces trunk
# Port        Mode    Encapsulation  Status    Native vlan
# Gi0/24      on      802.1q         trunking  1
# Port        Vlans allowed on trunk
# Gi0/24      10,20,30
```

::: warn 小心踩坑
**VLAN 1 是所有端口的默认 native VLAN。** Native VLAN 的意思是"Trunk 上不带 tag 的帧属于哪个 VLAN"。

两端 native VLAN 不一致是经典故障：一端认为不带 tag 的帧属于 VLAN 1，另一端认为属于 VLAN 10。结果是不带 tag 的流量（比如某些管理协议、CDP/LLDP）跑到错误的 VLAN 里。

**安全建议：把 native VLAN 改成不用的 VLAN（比如 999），并且两端一致。** 这也防 VLAN 跳跃攻击。
:::

### 服务器侧配 VLAN

Linux 上配置 VLAN 子接口：

```bash
# 加载模块
modprobe 8021q

# 创建 VLAN 接口
ip link add link eth0 name eth0.10 type vlan id 10
ip addr add 10.0.0.1/24 dev eth0.10
ip link set eth0.10 up

# 查看
ip -d link show eth0.10
```

或者用 NetworkManager：

```bash
nmcli con add type vlan con-name vlan10 dev eth0 id 10 \
      ipv4.method manual ipv4.addresses 10.0.0.1/24
```

**注意：物理交换机上对应的端口必须是 Trunk，并且放行了 VLAN 10。** 如果配成 Access，服务器发出去的带 tag 帧会被丢弃（或者被当成普通帧，取决于厂商）。

## 2.5 链路聚合：为什么带宽没翻倍

两条千兆线绑在一起，期望得到 2G 带宽。实际上**单个 TCP 连接永远只有 1G**。

原因：聚合（LACP / EtherChannel）的负载均衡是**按流**（per-flow）做的，不是按包。

```text
哈希算法通常基于：
  源 MAC + 目的 MAC + 源 IP + 目的 IP + 源端口 + 目的端口
（不同厂商的组合不同）

结果：同一条 TCP 连接的所有包，哈希值相同 → 走同一条物理线
```

所以：

- **很多条小连接** → 分散到多条线，总带宽接近 N×1G
- **一条大连接**（比如数据库主备同步、大文件传输）→ 只走一条线，1G

```bash
# Linux 做 bond（服务器侧）
ip link add bond0 type bond mode 802.3ad
ip link set eth0 master bond0
ip link set eth1 master bond0
ip link set bond0 up

# 看聚合状态
cat /proc/net/bonding/bond0
# Bonding Mode: IEEE 802.3ad Dynamic link aggregation
# MII Status: up
# Slave Interface: eth0
#    MII Status: up
#    Speed: 1000 Mbps
#    Duplex: full
# Slave Interface: eth1
#    MII Status: up
```

### 七种 bond 模式

| 模式 | 名称 | 特点 | 需要交换机配合 |
|---|---|---|---|
| 0 | balance-rr | 轮询，**按包**分散 | 是（可能乱序） |
| 1 | active-backup | 主备，只有一个在工作 | 否 |
| 2 | balance-xor | 按哈希 | 是 |
| 3 | broadcast | 所有包从所有口发 | 是 |
| 4 | **802.3ad (LACP)** | 标准聚合，动态协商 | 是（配置 LACP） |
| 5 | balance-tlb | 发送按负载，接收固定 | 否 |
| 6 | balance-alb | 收发都均衡，用 ARP 协商 | 否 |

**推荐 4（LACP）**：标准、可靠、两边都能检测到对方状态。**如果交换机不支持 LACP，用 1（active-backup）**，简单可靠，至少能容错。

模式 0（balance-rr）虽然叫"轮询"，但它是按包分散的，会导致**乱序**——同一条 TCP 流的包从不同线到达，接收端要重排，性能反而更差。**不要用。**

::: warn 小心踩坑
**LACP 配置时，交换机侧必须是 LACP 模式（active 或 passive），不能是静态的 on 模式。** 两边模式不匹配，聚合起不来。

Cisco 上：
```bash
interface range Gi0/1-2
 channel-group 1 mode active      # LACP active
 # 或者
 channel-protocol lacp
 channel-group 1 mode active
```

另一个常见错误：**把一个聚合组的成员口接到了不同的交换机上（跨设备聚合）。** 只有支持堆叠/M-LAG/vPC 的交换机才能跨设备聚合，普通交换机上这样做会导致 STP 阻塞或环路。
:::

### 检查聚合是否真的在工作

```bash
# Linux 侧
cat /proc/net/bonding/bond0 | grep -E "Mode|MII Status|Aggregator ID"

# 每根线的流量分布（关键！）
sar -n DEV 1 5 | grep eth
# 看看 eth0 和 eth1 的流量是否真的均衡

# 或者用 iftop / nload 分别看
```

如果发现所有流量都走一根线，原因是：

1. 只有一条大连接（per-flow 哈希的固有限制）
2. 哈希算法单一（某些交换机默认只按源 MAC 哈希）
3. 交换机侧配置错误（把聚合当成了独立的两个口）

## 2.6 本章小结

三句话：

**第一句：MTU 问题只影响大包，所以表现为"能连上但传不了数据"。** 遇到这种症状，先用 `ping -M do -s 1472` 测 MTU，再查路径上每一跳。

**第二句：Trunk 上 `allowed vlan` 是覆盖不是追加。** 改之前先抄当前配置。这一条造成的生产事故比任何其他网络配置都多。

**第三句：链路聚合是按流的，不是按包的。** 单条 TCP 永远跑不满聚合带宽，这是设计如此，不是故障。

下一章讲一个"配错一行就全机房瘫"的东西：**STP 与环路**。广播风暴怎么在两分钟内把一个千兆交换机打满、STP 的四个状态、为什么"拔掉那根线就好了"、以及现代数据中心为什么用 MC-LAG 和 EVPN 替代 STP。
