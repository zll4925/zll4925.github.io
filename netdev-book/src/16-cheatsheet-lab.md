<!-- part: 七、收尾 -->
# 第 16 章　速查表与实验

这一章是全书的两件工具：一张能贴在工位上的表，和八个能在虚拟机上跑完的实验。

## 16.1 五步物理层检查

```bash
#!/bin/bash
# phys-check.sh <interface>
IF=${1:-eth0}
echo "=== [1] Link ==="
ip link show $IF | head -1
echo "=== [2] Negotiation ==="
ethtool $IF 2>/dev/null | grep -E "Speed|Duplex|Link detected|Auto"
echo "=== [3] Errors ==="
ip -s link show $IF | tail -3
echo "=== [4] Counters ==="
ethtool -S $IF 2>/dev/null | grep -iE "err|drop|crc|frame|carrier|collision"
echo "=== [5] Optical ==="
ethtool -m $IF 2>/dev/null | grep -iE "power|temperature|bias" || echo "  not optical"
```

| 步骤 | 看什么 | 异常含义 |
|---|---|---|
| 1 | 灯 / `Link detected` | 不亮 = 物理断 |
| 2 | Speed / Duplex | 千兆口显示 100M = 线或端口问题；Half = 协商失败 |
| 3 | `RX errors` / `collisions` | 增长 = 物理层或双工问题 |
| 4 | `crc` / `frame` | **增长 = 物理层铁证** |
| 5 | `-40 dBm` | 没有光，物理断链 |

## 16.2 线缆与光模块速查

| 类型 | 速率 | 距离 | 备注 |
|---|---|---|---|
| Cat5e | 1G | 100m | 下限，够用 |
| Cat6 | 1G / 10G | 100m / **55m** | 10G 只有 55m |
| Cat6a | 10G | 100m | 万兆标准 |
| OM3 | 10G | 300m | 水蓝色 |
| OM4 | 10G | 400m | 紫色 |
| 单模 OS2 | 10G+ | 10km+ | 黄色 |

```text
模块型号：  10GBASE-SR / LR / ER / CR / T
            └速率┘ └─────────┘
  SR = 多模 850nm，100-300m
  LR = 单模 1310nm，10km
  ER = 单模 1550nm，40km
  CR = 铜缆 DAC
  T  = RJ45 电口
```

| 收光功率 | 含义 |
|---|---|
| -40 dBm | 没有光（断链） |
| -1 ~ -11 dBm | 10G SR 正常范围 |
| 贴着下限 | 余量不足，随时可能掉 |
| 过高（>-1） | 距离太近，要加衰减器 |

## 16.3 网络排障命令速查

```bash
# ---- 本机 ----
ip addr show                      # IP 与掩码
ip route show                     # 路由表
ip route get <IP>                 # 内核实际转发决策 ★
ip neigh show                     # ARP 表
ss -tlnp                          # 监听端口
ss -tin state established         # 连接 + 重传/队列信息 ★
ip -s link show eth0              # 接口错误统计
ethtool eth0                      # 速率/双工
ethtool -S eth0                   # 详细计数器（CRC 等）★
ethtool -m eth0                   # 光功率

# ---- 连通性 ----
ping -c 4 <IP>
ping -M do -s 1472 <IP>           # 测 MTU ★
arping -c 2 -I eth0 <IP>          # 二层可达
mtr -n -c 100 -r <IP>             # 逐跳丢包统计 ★
traceroute -T -p 443 <IP>         # TCP traceroute（穿 ICMP 封锁）

# ---- 端口 ----
nc -zv <IP> <port>
timeout 3 bash -c "echo > /dev/tcp/<IP>/<port>" && echo open

# ---- 应用侧延迟分段 ----
curl -o /dev/null -s -w "dns:%{time_namelookup} conn:%{time_connect} tls:%{time_appconnect} ttfb:%{time_starttransfer} total:%{time_total}\n" https://host/path

# ---- DNS ----
dig +short <name>
dig @8.8.8.8 <name>               # 指定服务器
dig +trace <name>                 # 完整解析链路 ★
getent hosts <name>               # 应用实际看到的结果 ★
resolvectl flush-caches           # 清 systemd-resolved 缓存

# ---- 抓包 ----
tcpdump -i any -n host <IP> and port <port>
tcpdump -i any -n -s 0 -A host <IP> and port 80     # 看载荷
tcpdump -i any 'tcp[tcpflags] & tcp-syn != 0'       # 只看 SYN
tcpdump -i any -w /tmp/cap.pcap -C 100 -W 5         # 环形缓冲

# ---- tc 流量控制 ----
tc -s qdisc show dev eth0         # 队列与丢包统计 ★
tc -s class show dev eth0         # 各 class 的通过量与丢弃
tc qdisc replace dev eth0 root fq_codel          # 抗缓冲膨胀
tc qdisc add dev eth0 root tbf rate 10mbit burst 64k latency 50ms   # 整口限速
tc qdisc add dev eth0 root netem delay 100ms loss 1%                # 造故障 ★

# ---- 抓包分析 ----
tshark -r cap.pcap -q -z follow,tcp,ascii,0
tshark -r cap.pcap -Y "tcp.analysis.retransmission" | wc -l
tshark -r cap.pcap -Y "tcp.analysis.zero_window" | wc -l
tshark -r cap.pcap -Y "tcp.flags.reset==1" -T fields -e ip.src -e ip.dst
```

## 16.4 关键数字表

| 数字 | 含义 |
|---|---|
| **1500** | 以太网 MTU（载荷） |
| **1550** | VXLAN 环境需要的物理 MTU |
| **1450** | VXLAN 环境容器内应设的 MTU |
| **4094** | 最大 VLAN 数 |
| **64 字节** | 以太网最小帧 |
| **254** | /24 的可用主机数 |
| **510** | /23 的可用主机数 |
| **30 秒** | STP 收敛（Blocking→Forwarding） |
| **1-3 秒** | RSTP 收敛 |
| **100ms-3s** | ATS 切换时间 |
| **0ms** | 在线式 UPS 切换 |
| **4-20ms** | STS 切换 |
| **12** | UPS 电池 25→35°C 寿命减半 |
| **18-27°C** | ASHRAE 推荐进风温度 |
| **5.5-15°C** | ASHRAE 推荐露点 |
| **80%** | 物理层故障占比 |
| **300 秒** | DNS 变更前应降到的 TTL |

## 16.5 八个实验

这些实验在一个 Linux 虚拟机上就能跑完，大部分需要 root（建 netns）。

### 实验 1：用 network namespace 造一个"两台机器"

`network namespace` 是最便宜的网络实验室。一台机器能造出任意拓扑。

```bash
# 建两个 netns
ip netns add ns1
ip netns add ns2

# 用 veth pair 连起来
ip link add veth1 type veth peer name veth2
ip link set veth1 netns ns1
ip link set veth2 netns ns2

# 配地址
ip netns exec ns1 ip addr add 10.0.0.1/24 dev veth1
ip netns exec ns2 ip addr add 10.0.0.2/24 dev veth2

# 起来
ip netns exec ns1 ip link set veth1 up
ip netns exec ns1 ip link set lo up
ip netns exec ns2 ip link set veth2 up
ip netns exec ns2 ip link set lo up

# 测试
ip netns exec ns1 ping -c 2 10.0.0.2
```

**观察点**：`ip netns exec ns1 ip neigh show` 能看到 ARP 表项。用 `ip netns exec ns1 tcpdump -i veth1` 抓包，用 `ns2 tcpdump -i veth2` 对比——**这是"两端同时抓包"的最小可复现环境**。

**清理**：

```bash
ip netns del ns1
ip netns del ns2
```

### 实验 2：制造 MTU 问题

```bash
# 承实验 1 的环境，把 ns2 的 MTU 改成 1400
ip netns exec ns2 ip link set veth2 mtu 1400

# 从 ns1 ping 大包
ip netns exec ns1 ping -M do -s 1472 -c 2 10.0.0.2
# ping: local error: Message too long, mtu=1500    ← 本机拒绝
# 或者到对端被丢

# 减小
ip netns exec ns1 ping -M do -s 1372 -c 2 10.0.0.2
# 成功（1400 = 1372 + 28）
```

**观察点**：用 `ping -M do` 逐级找到可用 MTU。这就是第 14.6 节那个案例的复现。

### 实验 3：看 TCP 三次握手与四次挥手

```bash
# 终端 1（ns2）：起一个监听
ip netns exec ns2 nc -l -p 9000

# 终端 2：抓包
ip netns exec ns1 tcpdump -i veth1 -n -S port 9000

# 终端 3：连接
ip netns exec ns1 nc 10.0.0.2 9000
# 输入一些内容，然后 Ctrl-C
```

**观察点**：抓包里依次看到 `[S]`、`[S.]`、`[.]`（三次握手），然后 `[P.]`（数据），最后 `[F.]`、`[.]`、`[F.]`、`[.]`（四次挥手）。**`-S` 参数显示绝对序号**，能看清 seq/ack 的关系。

### 实验 4：制造并观察重传

```bash
# 用 tc 制造 10% 丢包（在 ns1 的出方向）
ip netns exec ns1 tc qdisc add dev veth1 root netem loss 10%

# 传一个大文件
ip netns exec ns2 nc -l -p 9000 > /dev/null &
ip netns exec ns1 dd if=/dev/zero bs=1M count=50 | nc 10.0.0.2 9000

# 同时抓包
ip netns exec ns1 tcpdump -i veth1 -n port 9000 -w /tmp/loss.pcap

# 分析重传率
tshark -r /tmp/loss.pcap -Y "tcp.analysis.retransmission" | wc -l
tshark -r /tmp/loss.pcap -Y "tcp" | wc -l
```

**观察点**：重传率应该接近 10%。然后把丢包改成 1%，再测一次——**你会看到吞吐不是线性下降，而是断崖式下降**（拥塞控制的窗口减半机制）。

**清理**：`ip netns exec ns1 tc qdisc del dev veth1 root`

### 实验 5：制造延迟，看它对吞吐的影响

```bash
# 加 50ms 延迟（RTT 变成 100ms）
ip netns exec ns1 tc qdisc add dev veth1 root netem delay 50ms

# 测吞吐
ip netns exec ns1 dd if=/dev/zero bs=1M count=20 | nc 10.0.0.2 9000
# 记录耗时，算吞吐

# 改成 5ms，再测
```

**观察点**：吞吐 ≈ 窗口大小 / RTT。100ms RTT 下，即使带宽 10Gbps，单条 TCP 也可能只有几十 Mbps（因为默认窗口只有几 MB）。这就是**带宽时延积（BDP）**的直观体现，也是为什么长肥管道（Long Fat Network）需要调大窗口。

### 实验 6：VLAN 隔离

```bash
# 在 veth 上建 VLAN 子接口
ip netns exec ns1 ip link add link veth1 name veth1.10 type vlan id 10
ip netns exec ns1 ip link add link veth1 name veth1.20 type vlan id 20
ip netns exec ns2 ip link add link veth2 name veth2.10 type vlan id 10

ip netns exec ns1 ip addr add 10.10.0.1/24 dev veth1.10
ip netns exec ns1 ip addr add 10.20.0.1/24 dev veth1.20
ip netns exec ns2 ip addr add 10.10.0.2/24 dev veth2.10

ip netns exec ns1 ip link set veth1.10 up
ip netns exec ns1 ip link set veth1.20 up
ip netns exec ns2 ip link set veth2.10 up

# VLAN 10 内能通
ip netns exec ns1 ping -c 2 10.10.0.2      # 通

# ns2 没有 VLAN 20，从 ns1 的 vlan20 ping 不通
ip netns exec ns1 ping -c 2 -I veth1.20 10.10.0.2    # 不通
```

**观察点**：用 `tcpdump -i veth1 -e` 看 VLAN tag（`vlan 10`）。你会发现：**带 tag 的帧在物理接口上能看到，但需要 `-e` 参数才显示 MAC 层信息。**

### 实验 7：用 iptables 模拟防火墙

```bash
# 在 ns2 上拒绝 9000 端口
ip netns exec ns2 iptables -A INPUT -p tcp --dport 9000 -j DROP

# 从 ns1 连
ip netns exec ns1 nc -zv 10.0.0.2 9000
# 挂住（超时）——因为 DROP 是静默丢弃

# 改成 REJECT
ip netns exec ns2 iptables -R INPUT 1 -p tcp --dport 9000 -j REJECT

ip netns exec ns1 nc -zv 10.0.0.2 9000
# 立即返回 "Connection refused"——因为 REJECT 回了 ICMP/RST
```

**观察点**：**DROP 表现为超时，REJECT 表现为拒绝。** 这就是第 5.5 节讲的判据，你亲手造出来一次，以后看到就知道。

### 实验 8：DNS 解析的全过程

```bash
# 用 dig +trace 看完整链路
dig +trace www.example.com

# 看每一级返回了什么
# 1. 根服务器返回：com. 的 NS
# 2. com 服务器返回：example.com. 的 NS
# 3. example.com 的权威返回：A 记录

# 对比缓存查询（不带 +trace）
dig www.example.com | grep "Query time"
# 第一次可能 20-100ms，第二次 0-1ms（因为本地缓存）
```

**观察点**：`+trace` 会显示每一级的 `Query time` 和返回。如果某一级超时，就能定位是哪个环节的问题。

::: do 动手试试
八个实验里，**最值得做的是实验 3、4、7**。

- **实验 3** 让你对"三次握手"从概念变成画面。抓包里那三行，以后在任何故障分析里都会用到。
- **实验 4** 让你亲眼看到"1% 丢包 ≠ 1% 性能下降"。这个反直觉的事实，是理解 TCP 拥塞控制的关键。
- **实验 7** 让你把 `DROP` 和 `REJECT` 的差别变成肌肉记忆——它在排障里能省掉大量猜测。

三个实验加起来不到一小时，但会用在整个职业生涯里。
:::

## 16.6 一张排障决策卡

前面所有内容压成一张卡，可以打印出来放在值班桌上。

```text
┌─────────────────────────────────────────────────────────┐
│  第一步：是什么症状？                                     │
├─────────────────────────────────────────────────────────┤
│  完全不通                                                │
│    → 看灯 → ip route get → ping 网关 → nc 端口 → 抓包     │
│                                                          │
│  时通时不通                                              │
│    → 别单次探测，用 mtr -c 100                            │
│    → 查 CRC 计数、接口 flap 次数、STP 拓扑变更日志         │
│                                                          │
│  慢但通                                                  │
│    → curl -w 分五段（dns/conn/tls/ttfb/total）            │
│    → ss -tin 看重传率                                     │
│    → 抓包看 ZeroWindow（应用）还是 Retransmission（网络）  │
│                                                          │
│  部分机器不通                                            │
│    → 找对照组：通的不通的差在哪（IP/VLAN/交换机/时间）      │
│    → 差异点就是范围，在范围内二分                          │
│                                                          │
│  大包不通小包通                                          │
│    → 100% 是 MTU：ping -M do -s 1472                      │
│    → 有 Overlay 就减 50（VXLAN）或 24（IPIP）             │
└─────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────┐
│  第二步：卡在哪个判据上？                                 │
├─────────────────────────────────────────────────────────┤
│  SYN 出去，无回应     → 丢在中间（路由/防火墙 DROP）       │
│  SYN 出去，回 RST     → 到了，端口没开或被 REJECT          │
│  SYN 出去，SYN-ACK 回 → 通了，查更上层                    │
│  ZeroWindow           → 接收方应用读太慢                  │
│  Retransmission       → 网络丢包，查 CRC 和链路           │
│  收光 -40dBm          → 物理断链，别查协议                │
└─────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────┐
│  第三步：怎么证明是谁的问题？                              │
├─────────────────────────────────────────────────────────┤
│  两端同时抓包 + NTP 同步                                  │
│    左边有、右边没有  → 丢在中间，网络的锅                  │
│    左边没有          → 本机没发，应用的锅                  │
│    右边有请求无响应  → 服务端卡住，应用的锅                │
└─────────────────────────────────────────────────────────┘
```

这张卡的价值在于：**它把"我该看什么"从需要思考变成不需要思考。** 凌晨三点的时候，你需要的不是判断力，是一张清单。

## 16.7 日常该做的五件事

这一章讲的都是"出事了怎么办"。但真正降低故障率的，是平时的五件事。

**第一件：把 CRC 错误和重传率接进监控。**

第 1 章和第 12 章反复说过：这两个指标默认不在任何监控里，而它们是物理层和链路质量最直接的证据。

```yaml
# node_exporter 自带重传指标，只要配个告警规则
- alert: HighTCPRetransmitRate
  expr: |
    rate(node_netstat_Tcp_RetransSegs[5m])
      / rate(node_netstat_Tcp_OutSegs[5m]) > 0.005
  for: 10m
```

交换机的 CRC 需要私有 MIB 或者 SNMP Exporter 的 generator，工作量大但一次性。

**第二件：每个机柜装一个温湿度传感器。**

不是机房墙上那个，是机柜进风口。一个几十块，一百个机柜几千块。

**第三件：双电源真的分开。**

拿张表，逐个机柜核对：每台服务器的电源 1 和电源 2，是不是接在不同的 PDU 上，两个 PDU 是不是来自不同的 UPS。

**第四件：标签和文档保持同步。**

每次变更（换线、换端口、加设备）同时更新标签和文档。做不到"实时同步"，至少做到"每月核对一次"。

**第五件：每季度做一次"拔线演练"。**

选一个非关键机柜，随机拔一根线，看多久能恢复、能不能从文档找到这根线是干什么的、有没有备件。

**这个演练能发现的问题，比任何监控都多。**

::: tip 一句话记住
**故障率的降低，90% 来自"平时做的准备"，10% 来自"出事时的能力"。**

而所有人的精力分配，恰好是反过来的——大家都很擅长救火，都不擅长防火。
:::

## 16.8 全书回顾

十六章，如果要压成五条：

**第一条：80% 的故障在物理层，80% 表现为偶发。** 所以查物理层最划算，而要查"偶发"就必须用累计计数器（CRC、重传率），不能靠单次探测。

**第二条：`ping` 通证明不了任何事。** 它测的是零星小包，对物理层错误、MTU 问题、端口封锁、应用层故障全都不敏感。真正有信息量的是：CRC 计数、重传率、`curl -w` 的分段计时。

**第三条：抓包是唯一的真相来源，而两端同时抓是核武器。** 左边有、右边没有，就把"谁的锅"从争论变成事实。

**第四条：配置错误比硬件故障更常见。** Trunk 的 `allowed vlan` 是覆盖、防火墙是第一条匹配即停、双电源插在同一个 PDU 上、DNS 改了不生效——这些都是配置层面的，而且都不报警。

**第五条：机房是基础设施，不是背景。** 供电、制冷、布线决定了 IT 设备能不能正常工作。而这些恰恰是运维最少看、也最不了解的部分。

最后一句：

> **网络没有"应该通"这回事，只有"证据显示它通了"。**
>
> 你觉得应该通，是因为你配了 IP、配了 VLAN、配了策略。但网线可以老化、光模块可以脏、交换机可以环路、MTU 可以不对。所有的"应该"，都需要一个观测点来验证。
>
> 排障能力的差别，不在于懂多少协议，而在于**知道去哪里看**。
