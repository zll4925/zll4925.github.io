<!-- part: 五、观测与运维 -->
# 第 11 章　抓包：一条 TCP 连接的全生命周期

抓包是网络排障的**唯一真相来源**。所有其他手段（日志、监控、计数器）都是间接证据，只有抓包能看到"实际上发了什么、收了吗"。

但大部分人不会抓包——他们会敲 `tcpdump`，然后被几百行输出淹没。这一章讲怎么抓、怎么看、以及怎么从一条连接的时间里读出故障。

## 11.1 TCP 连接的十一个阶段

先建立时间线的直觉。一次 HTTP 请求，在网络层是这样的：

```text
客户端                     服务端
  │                           │
  │──── SYN (seq=x) ─────────→│  1. 第一次握手（发起）
  │←─── SYN-ACK (seq=y,ack=x+1)│  2. 第二次握手（同意）
  │──── ACK (ack=y+1) ───────→│  3. 第三次握手（确认）
  │                           │      ← 连接建立，耗时 1 RTT
  │──── PSH,ACK [请求数据] ──→│  4. 发送请求
  │←─── ACK ──────────────────│  5. 确认
  │←─── PSH,ACK [响应] ───────│  6. 发送响应
  │──── ACK ─────────────────→│  7. 确认
  │                           │      ← 耗时 1 RTT + 服务端处理时间
  │──── FIN,ACK ─────────────→│  8. 主动关闭（客户端）
  │←─── ACK ──────────────────│  9.
  │←─── FIN,ACK ──────────────│ 10. 服务端关闭
  │──── ACK ─────────────────→│ 11. 完成
```

**关键的三个数字：**

```text
建立连接：1 RTT
请求-响应：1 RTT + 处理时间
关闭连接：2 RTT 或 1 RTT（取决于谁先关）

所以一次短连接 HTTP 请求的总延迟 ≈ 2-3 RTT + 服务端处理时间
```

这就是为什么 **CDN 的就近接入能显著降低首屏时间**——它减少的是 RTT，而 RTT 在一次请求里要乘以 2-3。

## 11.2 tcpdump 的过滤表达式

`tcpdump` 的语法是基于 BPF（Berkeley Packet Filter）的。掌握八条就够用了：

```bash
# 1. 按主机
tcpdump -i any host 10.1.2.3

# 2. 按网段
tcpdump -i any net 10.1.0.0/16

# 3. 按端口
tcpdump -i any port 3306

# 4. 按协议
tcpdump -i any tcp
tcpdump -i any icmp

# 5. 组合（and / or / not）
tcpdump -i any host 10.1.2.3 and port 443
tcpdump -i any host 10.1.2.3 and not port 22

# 6. 只抓方向
tcpdump -i any -Q in          # 只抓进来的
tcpdump -i any -Q out         # 只抓出去的

# 7. TCP 标志位
tcpdump -i any 'tcp[tcpflags] & tcp-syn != 0'      # 只看 SYN
tcpdump -i any 'tcp[tcpflags] & (tcp-syn|tcp-rst) != 0'   # SYN 或 RST

# 8. 按包大小（找大包/MTU 问题）
tcpdump -i any 'greater 1000'
tcpdump -i any 'less 100'
```

### 三个最实用的组合

```bash
# 组合一：看连接建立失败（SYN 但没有回应）
tcpdump -i any -n host 10.1.2.3 and port 443 and 'tcp[tcpflags] & tcp-syn != 0'

# 组合二：看重传（同一个 seq 出现两次）
tcpdump -i any -n host 10.1.2.3 and port 443 -w /tmp/cap.pcap
# 然后用 tshark 分析

# 组合三：抓完整的一次 HTTP 请求
tcpdump -i any -n -s 0 host 10.1.2.3 and port 80 -A -c 50
# -A: 以 ASCII 显示载荷（能看到 HTTP 头）
# -s 0: 抓完整包（不截断）
```

::: warn 小心踩坑
**`-i any` 在 Linux 上会同时抓到进出两个方向，同一个包会显示两次。** 而且它抓的是"伪设备"，某些情况下（比如 VLAN tag）显示的和真实接口不同。

**生产环境优先用具体接口名**（`-i eth0`），只在不确定走哪个口时才用 `any`。

另一个坑：**默认 `-s` 是 262144（现代版本）**，但老版本的默认截断是 68 字节——只抓包头，看不到载荷。检查一下 `tcpdump --version`，或者显式写 `-s 0`。
:::

## 11.3 Wireshark 的三个必看视图

抓到 pcap 之后，`tcpdump` 只能看包，看不到"流"。Wireshark（或者命令行版 `tshark`）能重组。

### 视图一：Follow TCP Stream

```text
右键某个包 → Follow → TCP Stream
```

它把整条连接的载荷按时间拼起来，分成两个颜色（客户端发的、服务端发的）。

**这是看应用层问题最快的办法**：HTTP 头对不对、响应体是什么、有没有乱码、TLS 握手是否成功。

```bash
# 命令行等价
tshark -r cap.pcap -q -z follow,tcp,ascii,0
# 0 是 stream index
```

### 视图二：Statistics → TCP Stream Graphs

```text
Wireshark → Statistics → TCP Stream Graphs → Time-Sequence (tcp_trace)
```

它画出**序号 vs 时间**的图。读法：

```text
理想的图：一条直线（斜率 = 带宽）
出现平台（水平线）→ 停顿，说明在等 ACK 或丢包
出现向下的台阶 → 重传（序号回退）
斜率变缓 → 拥塞窗口缩小
```

这个图能一眼看出"这条连接是带宽受限、还是丢包、还是被限速"。

### 视图三：Expert Information

```text
Analyze → Expert Information
```

它把所有异常包按严重程度分类：Error / Warning / Note。

常见的几条：

| 提示 | 含义 |
|---|---|
| `TCP Retransmission` | 重传（超时未确认） |
| `TCP Fast Retransmission` | 快速重传（收到 3 个重复 ACK） |
| `TCP Dup ACK` | 重复 ACK（可能是乱序或丢包） |
| `TCP ZeroWindow` | 接收方缓冲区满，告诉发送方停 |
| `TCP Window Full` | 发送方用完了对方通告的窗口 |
| `TCP RST` | 连接被重置 |
| `TCP Port numbers reused` | 端口复用（可能是短连接风暴） |
| `Connection reset (RST)` | 对端主动断 |

## 11.4 从 pcap 算三个关键指标

### 指标一：重传率

重传率是网络质量最直接的指标。

```bash
# 用 tshark 统计
tshark -r cap.pcap -q -z io,stat,0,"COUNT(tcp.analysis.retransmission)tcp.analysis.retransmission"

# 或者直接数
tshark -r cap.pcap -Y "tcp.analysis.retransmission" | wc -l
tshark -r cap.pcap -Y "tcp" | wc -l
# 重传率 = 前者 / 后者
```

判据：

| 重传率 | 结论 |
|---|---|
| < 0.1% | 正常 |
| 0.1% - 1% | 轻度丢包，长连接可能有感 |
| 1% - 5% | 明显问题，吞吐显著下降 |
| > 5% | 严重，检查物理层 |

**为什么 1% 的丢包会让吞吐掉一半？** 因为 TCP 的拥塞控制：丢一个包，拥塞窗口减半。在带宽时延积大的链路上，恢复窗口需要很多个 RTT。

### 指标二：RTT

```bash
# tshark 能算每条 TCP 流的 RTT
tshark -r cap.pcap -q -z conv,tcp
# 输出里有 Duration 和 Bytes，但 RTT 要看具体包
```

更实用的方式：看第一个 SYN → SYN-ACK 的时间差。

```bash
tshark -r cap.pcap -Y "tcp.flags.syn==1" -T fields -e frame.time_delta_displayed
```

或者直接在 Wireshark 里看 `tcp.analysis.ack_rtt` 字段。

### 指标三：零窗口

```bash
tshark -r cap.pcap -Y "tcp.analysis.zero_window" | wc -l
```

**零窗口意味着接收方处理不过来**（应用层读得太慢，缓冲区满了）。这时候不是网络问题，是应用问题。

```text
TCP ZeroWindow → 接收方缓冲区满
  → 发送方停止发送（等窗口更新）
  → 表现为"传输卡住"，但网络完全正常

常见原因：
  - 应用读取慢（GC 停顿、磁盘 IO 慢）
  - 接收缓冲区设太小（net.ipv4.tcp_rmem）
  - 单连接流量太大，处理不过来
```

::: tip 一句话记住
**看到 `ZeroWindow` 就去查应用，看到 `Retransmission` 就去查网络。** 这两个在抓包结果里长得不一样，但症状都是"慢"。

区分它们，能省掉一半的排查时间。
:::

## 11.5 三个抓包判据

### 判据一：包在哪里消失

```bash
# 客户端抓
tcpdump -i eth0 -n host 10.2.3.4 -w /tmp/client.pcap
# 服务端抓
tcpdump -i eth0 -n host 10.1.2.3 -w /tmp/server.pcap

# 对比：客户端的 SYN 发出去了，服务端的 pcap 里没有
# → 丢在中间
```

这是最有价值的一个判据。**它把"谁的问题"这个争论变成一个确定的事实。**

### 判据二：RST 是谁发的

```bash
# 找 RST 包，看方向
tshark -r cap.pcap -Y "tcp.flags.reset==1" -T fields -e ip.src -e ip.dst -e tcp.srcport -e tcp.dstport
```

| RST 方向 | 含义 |
|---|---|
| 服务端 → 客户端 | 端口没监听，或者被防火墙 REJECT |
| 客户端 → 服务端 | 客户端主动断开（应用关闭、超时） |
| 中间设备 → 双方 | 防火墙/负载均衡主动断开（会话超时） |

**第三种最难查**，因为 RST 的源 IP 看起来是对端，但实际是中间设备伪造的。

### 判据三：SYN 之后有没有 SYN-ACK

```bash
tshark -r cap.pcap -Y "tcp.flags.syn==1 and tcp.flags.ack==0" | wc -l   # SYN 数
tshark -r cap.pcap -Y "tcp.flags.syn==1 and tcp.flags.ack==1" | wc -l  # SYN-ACK 数
```

如果 SYN 远多于 SYN-ACK，说明大量连接建立失败。

```text
SYN 1000，SYN-ACK 300
→ 70% 的连接建立失败

可能原因：
  - 服务端 backlog 满了（tcp_abort_on_overflow）
  - SYN flood 攻击
  - 中间设备限速
  - 服务端 accept 太慢
```

## 11.6 抓包的性能与安全

### 抓包本身有开销

```bash
# 全量抓包在高流量下会消耗大量 CPU 和磁盘
# 1Gbps 满速，pcap 大约 100MB/s

# 缓解手段：
# 1. 用过滤表达式，减少抓包量（在内核层过滤，开销小）
tcpdump -i eth0 -n 'host 10.1.2.3 and port 443'

# 2. 限制抓包数量
tcpdump -c 10000

# 3. 限制抓包时间
timeout 30 tcpdump -i eth0 -w /tmp/cap.pcap

# 4. 用环形缓冲区（覆盖旧的）
tcpdump -i eth0 -w /tmp/cap.pcap -C 100 -W 5
# -C 100: 每个文件 100MB
# -W 5: 保留 5 个文件，循环覆盖
```

::: warn 小心踩坑
**抓包会泄露敏感信息。** HTTP 明文请求里可能有密码、Token、Cookie；数据库流量里有业务数据。

**规则：**
1. 抓到的 pcap 文件要按敏感数据管理（限制访问、及时删除）
2. 不要直接贴到工单/群里
3. 分析完就删，或者脱敏后保存

更严重的一点：**pcap 里有别人的数据。** 生产环境的一个网卡上，可能有几百个租户的流量。抓到的不只是"你要查的那个连接"。
:::

### 容器里抓包

```bash
# 进入容器的网络命名空间
PID=$(docker inspect -f '{{.State.Pid}}' <container>)
nsenter -t $PID -n tcpdump -i eth0 -n

# 或者用 kubectl
kubectl exec -it <pod> -- tcpdump -i eth0 -n

# 如果容器里没有 tcpdump（精简镜像），在节点上抓，指定 veth
# 找到容器的 veth
ip link | grep veth
# 抓那个 veth 对应的 peer
```

## 11.7 一个完整的抓包分析

```text
现象：某 API 的 P99 从 80ms 涨到 1.2s，P50 正常（85ms）。
      只有 1% 的请求慢，平均来看不明显。

抓包（客户端侧，过滤该 API 的端口）：
  tcpdump -i eth0 -n host 10.2.3.4 and port 8080 -w slow.pcap

Wireshark 分析：
1. Expert Information 显示 47 个 "TCP Retransmission"
2. 集中在少数几条连接上
3. 这些连接的 tcp_trace 图上有一个明显的平台（约 1 秒）
4. 检查重传的包：同一个 seq 发了两次，间隔约 200ms（RTO）

进一步：
5. 在服务端同时抓捕，对比
6. 客户端的重传包，在服务端的 pcap 里**没有**
   → 包丢在中间

结论：中间链路丢包（概率很低，约 0.02%），
      但每一次丢包都要等 200ms 的 RTO，
      如果一条连接上丢了 5 次，就是 1 秒。

根因（继续查）：某台交换机的某个端口 CRC 错误在增长。
```

这个案例的关键是**第 6 步**：两端对比，证明包丢在中间。没有这一步，你永远在"是客户端还是服务端"之间猜。

::: do 动手试试
在自己机器上抓一次完整的 HTTP 请求：

```bash
# 终端 1：抓包
sudo tcpdump -i any -n port 80 -c 20 -w /tmp/http.pcap

# 终端 2：发请求
curl -v http://example.com

# 分析
tshark -r /tmp/http.pcap -Y "http" -T fields -e http.request.method -e http.host -e http.response.code
```

然后用 Wireshark 打开，走一遍：
1. Follow TCP Stream 看内容
2. Statistics → TCP Stream Graphs 看时序
3. Expert Information 看异常

**十分钟，就能建立对"一条连接长什么样"的直觉。** 这个直觉后面会一直用到。
:::

## 11.8 本章小结

三句话：

**第一句：抓包是唯一能"看到真相"的手段。** 日志和监控都是间接证据，只有 pcap 能告诉你"这个包到底发出去没有"。

**第二句：两端同时抓，是排障的核武器。** 左边有、右边没有，就把"谁的问题"变成确定的事实。

**第三句：`ZeroWindow` 查应用，`Retransmission` 查网络。** 这两个症状都是"慢"，但根因完全不同。

下一章讲怎么把网络状态变成可监控的指标：**网络可观测性**。SNMP 能采什么、Telemetry 为什么替代它、丢包怎么测、以及为什么"端口流量"这个最常见的指标最有误导性。
