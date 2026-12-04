<!-- part: 二、二层与三层 -->
# 第 3 章　STP 与环路：一分钟打挂一个机房

二层环路的破坏力超出大多数人的想象。

一个千兆交换机，全双工，理论上能处理 148 万个帧/秒。但如果成环，一个广播帧会在环路里**无限复制**——每绕一圈数量翻倍。2 的 20 次方是一百万。**20 圈之后，交换机的 CPU 和背板就被打满了。**

从插错一根线到全网瘫痪，通常不到 60 秒。而且症状是"所有机器都不通"，看起来像核心交换机宕了。

这一章讲：环路为什么这么猛、STP 怎么阻止它、STP 的四种故障模式、以及为什么现代数据中心在抛弃 STP。

## 3.1 环路为什么是灾难

先看一个最简单的情况：两台交换机，两根线互连。

```text
    ┌────────┐              ┌────────┐
    │  SW1   ├──────────────┤  SW2   │
    │        ├──────────────┤        │
    └────────┘              └────────┘
```

现在 SW1 收到一个广播帧（比如 ARP 请求）：

```text
第 1 轮：SW1 从两个口都发出去
        SW2 从两个口都收到！变成 2 份
第 2 轮：SW2 把 2 份都从另一个口发回 SW1
        SW1 收到 2 份，再从两个口发出 → 变成 4 份
第 3 轮：8 份
...
第 20 轮：1,048,576 份
```

**每绕一圈翻一倍。** 千兆线跑满只要几毫秒，所以真实情况是：几十毫秒内链路就打满了。

### 三个连锁反应

1. **广播风暴**：广播帧无限复制，占满所有带宽，正常业务帧排队丢弃。
2. **MAC 表震荡**：同一个源 MAC 不断从两个不同的端口进来，交换机反复覆盖表项，最后 CAM 表错乱。
3. **CPU 打满**：交换机 CPU 要处理 STP BPDU、ARP 学习、可能的 SNMP 请求，被风暴挤死之后，**连管理界面都登不上去**。

这就是为什么"拔掉那根线就好了"——**你同时切断了环路的路径和登录的路径**。

::: warn 小心踩坑
环路最麻烦的一点：**你可能登不上交换机去排查。**

管理口（带外管理）如果走的是同一个二层网络，也会被风暴打挂。这时候唯一的办法是去机房拔线，或者通过 Console 口连。

**所以：核心交换机必须配带外管理（独立的 mgmt 口和独立的网络），并且 Console 线要能随时接到。** 这一条在建设时省下的钱，会在一次故障里十倍还回去。
:::

## 3.2 STP：用一个算法把环变成树

STP（Spanning Tree Protocol，802.1D）的思路上很直接：**把有环的图，剪成一棵没有环的树。**

剪法：

1. 选一个**根桥**（Root Bridge）：所有交换机里 ID 最小的那个。
2. 每台交换机算出**到根的最短路径**。
3. 在每条链路上，选一个**指定端口**（离根更近的那端）。
4. 每台交换机选一个**根端口**（到根最近的端口）。
5. **剩下的端口全部阻塞（Blocking）**——不转发数据，只收 BPDU。

```text
        [根桥 SW1]
         /      \
     Gi0/1     Gi0/2       ← 都是指定端口（DP）
       |          |
    [SW2]      [SW3]
       \          /
        \        /
        [SW4]              ← 这里本来有环
         |
      某个端口被阻塞（Blocking），环被剪断
```

结果：物理上是一个环，逻辑上是一棵树。**冗余还在**——如果一条链路断了，STP 会重新计算，把阻塞的端口打开。

### 端口状态

| 状态 | 转发数据 | 学习 MAC | 接收 BPDU | 持续时间 |
|---|---|---|---|---|
| Blocking | 否 | 否 | 是 | — |
| Listening | 否 | 否 | 是 | 15s |
| Learning | 否 | 是 | 是 | 15s |
| Forwarding | 是 | 是 | 是 | — |
| Disabled | 否 | 否 | 否 | 管理关闭 |

**关键数字：从 Blocking 到 Forwarding 需要 30 秒（15 + 15）。** 这就是经典的"STP 收敛慢"——链路断了，要等 30 秒才能恢复。

### 选举规则：谁的 ID 小谁当根

桥 ID = **优先级（2 字节）+ MAC（6 字节）**

默认优先级是 **32768**。所以：

- 优先级相同 → MAC 小的当根
- 想控制谁当根 → 改优先级（必须是 4096 的倍数）

```bash
# Cisco：让这台交换机成为根桥
spanning-tree vlan 10 priority 4096
# 或者更明确
spanning-tree vlan 10 root primary

# 查看谁是根桥
show spanning-tree vlan 10
# VLAN0010
#   Spanning tree enabled protocol ieee
#   Root ID    Priority    4096
#              Address     0011.2233.4455
#              This bridge is the root            ← 我就是根
#   Bridge ID  Priority    4096
```

::: tip 一句话记住
**根桥必须手动指定。** 如果靠默认值（32768 + MAC 比较），那么"谁的 MAC 小谁当根"——通常是**最早买的那台交换机**，可能是一台放在角落、性能最差的老设备。

结果：全网的流量都往那台老设备汇聚。这是一类非常隐蔽的性能问题。
:::

## 3.3 RSTP：把 30 秒变成 1 秒

RSTP（Rapid STP，802.1w）是 STP 的改进版，核心是**不再被动等待计时器，而是主动协商**。

| | STP (802.1D) | RSTP (802.1w) |
|---|---|---|
| 端口状态 | 5 种 | 3 种（Discarding / Learning / Forwarding） |
| 收敛时间 | 30-50 秒 | 1-3 秒 |
| 协商方式 | 计时器 | 提议/同意（Proposal/Agreement）握手 |
| 边缘端口 | 无 | 有（PortFast，接入终端立即转发） |

```bash
# Cisco：启用 RSTP
spanning-tree mode rapid-pvst

# 接入端口设为边缘（接终端，跳过 STP 计算）
interface Gi0/1
 spanning-tree portfast
 spanning-tree bpduguard enable     # 收到 BPDU 就 err-disable（防环路）
```

**`bpduguard` 极其重要。** 它会在边缘端口收到 BPDU 时立刻关闭端口——这正好防住了最常见的环路原因：**有人把一根网线的两头插在同一个交换机的两个接入端口上。**

```bash
# 如果没有 bpduguard，这种情况会成环：
# 交换机 Gi0/1 ──┬── 网线 ──┬── Gi0/2
#                └──────────┘
# 一个广播帧进去，两个口互相复制

# 有了 bpduguard：
# Gi0/1 收到 Gi0/2 发来的 BPDU（因为是自己发的绕回来了）
# → 立刻 err-disable，环路被切断
```

::: warn 小心踩坑
**PortFast 只能配在接入端口上。** 如果配在交换机互联的端口上，会造成瞬时的环路——因为 PortFast 跳过了 Listening/Learning 阶段，端口一上来就转发。

在 RSTP 里，边缘端口（edge port）也有同样的风险。**规则：接终端的口配 portfast + bpduguard，接交换机的口绝对不能配。**
:::

## 3.4 MSTP：多个 VLAN 共用一棵树

PVST（Per-VLAN STP）会给每个 VLAN 跑一棵独立的树。100 个 VLAN 就是 100 棵，交换机 CPU 吃不消。

MSTP（802.1s）把多个 VLAN 映射到一个"实例"（instance），一个实例跑一棵树。

```bash
# Cisco
spanning-tree mode mst
spanning-tree mst configuration
 name REGION1
 revision 1
 instance 1 vlan 10-20
 instance 2 vlan 30-40

# 关键：所有交换机的 name / revision / 映射必须完全一致
# 不一致会导致实例错乱，可能成环
```

**MSTP 的最大坑：配置不一致。** 同一个域的交换机必须完全相同的 `name`、`revision`、VLAN-实例映射。差一个字，就被认为是不同的域，各自算各自的树，环就剪不掉了。

## 3.5 STP 的五种故障模式

### 故障一：BPDU 被过滤，环路剪不掉

某些接入交换机（尤其是便宜的非网管交换机）**不转发 BPDU**。它在中间，两端也不知道它的存在，STP 认为没有环，但物理上环还在。

```text
[SW1] ── [非网管交换机] ── [SW2]
        ↑
   它不透传 BPDU，STP 看不到这段
```

**判断方法**：`show spanning-tree` 看拓扑是否符合预期。如果两端的拓扑和物理连线对不上，中间有"隐形设备"。

**解法**：接入层不要用非网管交换机做级联。如果必须用，上游端口开 `bpdufilter`（但这样就没保护了），或者干脆用 RSTP + 严格的人工布线规范。

### 故障二：单向链路

一根光纤的收或发断了（模块坏、纤芯断），链路状态显示 up（因为一端还能收到光），但实际只能单向传。

STP 用的是"三握手"（三次 BPDU 交换），单向链路会导致状态机卡住。**更糟的是，在某些情况下，单向链路会让 STP 认为端口可用但实际数据发不出去。**

**解法**：开启 **UDLD**（Cisco）或 **DLDP**（华为），它们会周期性发探测帧，发现单向就关闭端口。

```bash
# Cisco
udld aggressive          # 全局
interface Gi0/1
 udld port aggressive
```

### 故障三：拓扑震荡

链路频繁 up/down（光模块老化、接头松动），每次都要重算 STP，每次 1-30 秒。表现出来是"网络周期性卡顿"。

```bash
# 看端口 up/down 次数
show interfaces Gi0/1 | include "changed state"
# 或者看日志
show logging | include "changed state"
```

**解法**：找到那个 flapping 的端口，换线换模块。STP 参数（比如 `spanning-tree portfast` 或者调整 max-age）只是缓解，不是根治。

### 故障四：根桥被抢占

有人在一台新接入的交换机上配了 `priority 0`（比你的 4096 还小），它就成了新的根桥，全网重算。

这是**运维事故**，不是技术故障。防御手段：

```bash
# Cisco：root guard —— 在指定端口上防止下游成为根
interface Gi0/24
 spanning-tree guard root
```

### 故障五：STP 与虚拟化冲突

VMware 的 vSwitch、KVM 的 Linux bridge 默认不参与 STP（或者有自己的 STP）。物理交换机和虚拟交换机之间的环路，物理 STP 看不到。

**这是虚拟化环境环路的第一大来源**：vSwitch 的两个上行口接到同一台物理交换机的两个口，而 vSwitch 不做 STP。

**解法**：vSwitch 上行口做链路聚合（LACP），而不是两个独立的上行。

## 3.6 现代数据中心：为什么要抛弃 STP

STP 有三个根本问题：

1. **收敛慢**：即使 RSTP 也要 1-3 秒，对存储和数据库不可接受。
2. **浪费带宽**：被阻塞的链路完全不转发。一个"三角形"拓扑，三分之一带宽闲置。
3. **规模受限**：树形结构意味着所有流量都要过根桥，核心成为瓶颈。

替代方案：

| 方案 | 原理 | 优点 | 缺点 |
|---|---|---|---|
| **堆叠/IRF**（华为、H3C） | 多台物理交换机虚拟成一台 | 配置简单，无 STP | 同厂商锁定，堆叠线是单点 |
| **vPC / M-LAG** | 两台交换机跨设备聚合 | 双活，无 STP 阻塞 | 配置复杂，需要 peer-link |
| **EVPN-VXLAN** | 用 BGP 做控制面，用 VXLAN 做数据面 | 大规模，三层到边缘 | 复杂，需要懂 BGP |
| **Spine-Leaf** | 全互联的三层架构 | 任意两点等距延迟 | 需要三层到接入 |

**核心思想都一样：把二层域压小（甚至压到一台交换机里），用三层路由解决规模问题。**

```text
传统三层架构（有大二层域）：
  核心 ← STP 根桥在这里
   ├─ 汇聚
   │   ├─ 接入 ← 终端
   │   └─ 接入
   └─ 汇聚 ...

Spine-Leaf（无 STP）：
      [Spine1]   [Spine2]
       /    \     /    \
   [Leaf1] [Leaf2] [Leaf3] [Leaf4]
     |        |       |       |
   服务器   服务器  服务器  服务器

  每个 Leaf 都是三层网关，VLAN 只在本 Leaf 内
  Leaf 到 Spine 用 ECMP（等价多路径），全部链路都转发
```

## 3.7 现场：环路发生时的第一反应

**第 0 分钟：确认是环路。**

三个信号同时出现，基本就是环路：

```bash
# 1. 交换机 CPU 飙升
show processes cpu sorted | head
# CPU utilization for five seconds: 99%/0%; one minute: 98%

# 2. 所有端口流量同时飙到线速
show interfaces | include "rate"
# 或者看端口灯：全部狂闪

# 3. MAC 表里有大量同一 MAC 在多个端口
show mac address-table | include <同一个MAC>
```

**第 1 分钟：断开。** 不要试图"分析"——环路是自放大系统，多等一秒就多一分钟恢复时间。

操作顺序：

1. 拔掉最近改动过的线（**90% 的环路是"刚刚有人动过线"**）
2. 如果不知道改了什么，从接入层向上逐台断电/拔线
3. 优先拔**新接的那根**

**第 5 分钟：恢复。** 环路断开后，风暴会立刻停止。但要注意：

- CAM 表可能有残留错误条目，需要清一下（`clear mac address-table dynamic`）
- 某些主机会因为 ARP 缓存错误而保持不通，需要等 ARP 老化（或手动清）

**第 30 分钟：找根因。** 查日志：

```bash
# Cisco
show logging | include "err-disable\|BPDU\|loop"
# 有没有 BPDU guard 的触发记录
show spanning-tree inconsistentports
```

如果 `bpduguard` 正常工作了，应该能找到 `err-disabled` 的记录，直接指到是哪个端口：

```text
%SPANTREE-2-BLOCK_BPDUGUARD: Received BPDU on port Gi0/5 with BPDU Guard enabled. Disabling port.
%PM-4-ERR_DISABLE: bpduguard error detected on Gi0/5, putting Gi0/5 in err-disable state
```

::: do 动手试试
在实验环境（不能用生产）做一次可控的环路：

```bash
# 两台交换机（或一台交换机的两个接入口），用一根网线圈起来
# 前提：配好 bpduguard

# 观察：
# 1. 端口多久被 err-disable
# 2. 在 err-disable 之前，CPU 涨到多少
# 3. 日志里那行长什么样

# 恢复
interface Gi0/5
 shutdown
 no shutdown
```

这个实验能让你对"多快"有身体记忆。**环路不是你想象的"慢慢变慢"，是"几十毫秒内完全瘫痪"。**
:::

## 3.8 本章小结

三句话：

**第一句：环路是自放大系统，必须立刻物理切断，不能先分析。** 每多一秒，恢复时间翻倍。第一反应永远是拔线，不是登录。

**第二句：根桥必须手动指定。** 靠默认值等于把网络性能交给"谁买得早"。同时在上联口配 root guard，防止别人抢占。

**第三句：接入端口配 portfast + bpduguard，是防止环路的最后一道防线。** 一个 50 元的非网管交换机，就能让这道防线失效——所以接线规范比配置更重要。

下一章上到三层：**IP 与路由**。子网划分怎么算、掩码写错了会怎样、静态路由和默认路由的优先级、OSPF 为什么邻居起不来、BGP 的两个邻居为什么不一致就建不起来。
