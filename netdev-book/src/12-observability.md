<!-- part: 五、观测与运维 -->
# 第 12 章　网络可观测性：把不可见的东西变成数字

第 1 章说过一句话：**CRC 错误在涨，是物理层的铁证——而它默认不在任何监控里。**

这一章讲怎么把它补进去，以及补什么、怎么补、补了之后看什么。

## 12.1 SNMP 采了什么，漏了什么

SNMP 是网络设备监控的事实标准。但它的局限很大：

采得到的：

```text
接口状态（up/down）
接口流量（InOctets / OutOctets）
接口速率（ifSpeed）
错误包数（ifInErrors / ifOutErrors）
丢弃包数（ifInDiscards / ifOutDiscards）
设备 CPU / 内存
设备温度
```

采不到（或者默认没采）：

```text
CRC 错误（在厂商私有 MIB 里）
光功率（在厂商私有 MIB 里）
队列深度（部分支持）
丢包位置（几乎都不支持）
每跳延迟（完全不支持）
```

**关键认知：`ifInErrors` 不等于 CRC 错误。**

```text
ifInErrors  = 所有接收错误的汇总（包括 CRC、帧对齐、超长、超短）
CRC 错误    = 只统计校验失败的

很多时候 ifInErrors 全是 0，因为厂商实现不同，
或者因为 CRC 错误被单独放在私有 MIB 里。
```

所以第 1 章那个案例里，`ethtool -S eth0 | grep crc` 能看到 `rx_crc_errors: 18432`，但 SNMP 的 `ifInErrors` 可能是 0。

### 怎么采私有 MIB

```bash
# 1. 先确认设备支持哪些 MIB（用 snmpwalk 遍历企业 OID）
snmpwalk -v2c -c public 10.0.0.1 1.3.6.1.4.1

# 2. 找到厂商的 OID 前缀
#    Cisco:  1.3.6.1.4.1.9
#    华为:   1.3.6.1.4.1.2011
#    H3C:    1.3.6.1.4.1.25506
#    Juniper:1.3.6.1.4.1.2636

# 3. 用 snmpwalk 找具体的 CRC 计数器
snmpwalk -v2c -c public 10.0.0.1 1.3.6.1.4.1.9.2.2.1.2.1.10
# 或者直接看接口统计表
snmpwalk -v2c -c public 10.0.0.1 1.3.6.1.2.1.2.2.1
```

**这个活儿很枯燥**，每个厂商的 OID 都不一样，而且不同型号之间有差异。替代方案是：

1. 用厂商提供的 MIB 文件（`.mib`），让 snmp_exporter 的 generator 自动生成配置
2. 用网络设备管理平台（华为 eSight、Cisco DNA、或者开源的 LibreNMS / Zabbix 模板）

## 12.2 gNMI / Telemetry：SNMP 的替代者

SNMP 的两个根本问题：

1. **拉模式（polling）**：每 5 分钟采一次，采不到瞬时峰值。而且设备数量多时，采集本身消耗设备 CPU。
2. **计数器是累计值**：你要算差值，要处理计数器回绕（32 位计数器满了会归零）。

**Streaming Telemetry** 解决这两个问题：

```text
推送模式：设备主动把数据推给采集器
高频：可以 1 秒甚至 100ms 一次
结构化：用 gNMI / gRPC，返回 protobuf 或 JSON
订阅：只推你关心的路径
```

```bash
# 用 gnmic 采集（开源工具）
gnmic -a 10.0.0.1:57400 -u admin -p pass \
      --insecure \
      subscribe --path "/interfaces/interface[name=Ethernet1]/state/counters"

# 输出是结构化的 JSON / protobuf，直接能进 Prometheus
```

```yaml
# gnmic 配置：订阅多个路径，推给 Prometheus
targets:
  sw01:
    address: 10.0.0.1:57400
    username: admin
    password: pass
    skip-verify: true

subscriptions:
  if-counters:
    paths:
      - /interfaces/interface/state/counters
      - /interfaces/interface/state/oper-status
    stream-mode: sample
    sample-interval: 10s
  optics:
    paths:
      - /components/component/transceiver/state
    stream-mode: sample
    sample-interval: 60s

outputs:
  prom:
    type: prometheus
    listen: :9273
```

::: note 补充说明
**Telemetry 的落地成本高于 SNMP。** 它需要：

1. 设备支持 gNMI（多数现代交换机支持，老设备不行）
2. 一个采集器（gnmic / telegraf / 厂商方案）
3. TLS 证书管理
4. 数据量比 SNMP 大 100 倍以上（1 秒一次 vs 5 分钟一次）

现实的做法：**核心设备上 Telemetry，接入设备继续 SNMP。** 因为接入设备的数量和变更频率都高，不值得投入。
:::

## 12.3 最有误导性的指标：端口流量

"端口流量"是所有人第一眼看的指标，但它几乎不说明任何问题。

```text
端口流量 500Mbps（千兆口）
→ 是正常还是异常？

答案：不知道。取决于：
  - 这个口的基线是多少（平时 100M 还是 400M？）
  - 是持续还是突发
  - 同一时间其他口是多少
```

**真正有意义的是这几个：**

| 指标 | 为什么有用 |
|---|---|
| **带宽利用率（P95）** | 看长期趋势，不要看瞬时 |
| **接口错误率** | CRC / 帧错误，直接指向物理问题 |
| **丢包率** | 队列溢出，指向拥塞 |
| **队列深度** | 拥塞的早期信号（但多数设备不暴露） |
| **突发度（burst）** | 平均值低但峰值高，是丢包的主因 |

### 为什么"平均利用率 30%"还会丢包

因为流量是突发的。5 分钟的平均值把突发磨平了。

```text
真实情况：每 5 分钟里，可能有 10 秒是 100%（打满），其余时间 20%
平均 = (10×100 + 290×20) / 300 = 22.7%

看起来"很空闲"，但那 10 秒里队列溢出、丢包。
```

这就是为什么监控要采**秒级**数据，或者用 P95/P99 而不是平均值。

## 12.4 丢包怎么测

丢包是网络最难定位的问题之一，因为它**无处不在又难以复现**。

### 方法一：主动探测

```bash
# ping 的局限：默认间隔 1 秒，且 ICMP 可能被限速
ping -c 100 -i 0.2 10.2.3.4 | tail -3
# 100 packets transmitted, 99 received, 1% packet loss

# 更好的工具：mtr（持续探测，显示每一跳的丢包）
mtr -n -c 100 -r 10.2.3.4
#                                         Loss%  Snt  Last  Avg  Best  Wrst StDev
# 1. 10.1.0.1                              0.0%  100   0.3  0.3   0.2   0.5   0.1
# 2. 10.1.1.5                              0.0%  100   1.2  1.4   1.0   3.2   0.4
# 3. 10.2.0.1                              0.0%  100   2.1  2.3   1.8   5.1   0.6
# 4. 10.2.3.4                              1.0%  100  15.2 15.8  14.9  22.1   1.2
```

**读 mtr 的关键：中间跳的丢包如果下一跳恢复了，那通常是路由器限速（ICMP 优先级低），不是真丢包。**

```text
跳 2 丢 30%，跳 3 和跳 4 都 0%  → 跳 2 只是在限制 ICMP，实际转发正常
跳 2 丢 0%，跳 3 丢 1%，跳 4 丢 1% → 跳 2→3 之间真丢包
```

### 方法二：被动测量

```bash
# 从 TCP 连接算重传率（最准确，因为测的是真实业务流量）
ss -tin state established | grep -A1 "10.2.3.4" | grep -o "retrans:[0-9/]*"
# retrans:3/120  → 120 个包里重传了 3 个 = 2.5%

# 或者用 netstat
netstat -s | grep -i retrans
#     1234 segments retransmitted
#     56789 segments sent out
# → 2.2% 重传率
```

**这是最有价值的丢包指标**——它不需要额外探测，测的就是业务真实流量的体验。

### 方法三：流量镜像 + 分析

在生产交换机上做端口镜像（SPAN），把流量复制到分析设备，计算丢包。

成本高，但能看到"谁在丢、丢什么"。

## 12.5 延迟怎么测

| 层面 | 工具 | 精度 | 局限 |
|---|---|---|---|
| **ICMP** | ping | 毫秒 | 会被限速、优先级低 |
| **TCP 握手** | `curl -w`、hping3 | 毫秒 | 需要端口可达 |
| **HTTP 请求** | 应用 APM | 毫秒 | 包含服务端处理时间 |
| **硬件时间戳** | 专用设备（如 Kalpana） | 纳秒 | 昂贵 |

```bash
# curl 的分阶段计时（最实用）
curl -o /dev/null -s -w "
  dns:      %{time_namelookup}s
  connect:  %{time_connect}s
  tls:      %{time_appconnect}s
  ttfb:     %{time_starttransfer}s
  total:    %{time_total}s
" https://example.com/api

# 各阶段的意义：
# dns      → DNS 解析耗时
# connect  → TCP 握手（含 DNS）
# tls      → TLS 握手（含前面）
# ttfb     → 首字节时间（含前面 + 服务端处理）
# total    → 全部
```

**这个输出能直接定位延迟在哪一段：**

```text
dns 0.002s, connect 0.003s, tls 0.05s, ttfb 0.06s, total 0.07s
→ DNS 和 TCP 都快，TLS 花了 47ms，服务端处理 10ms

dns 0.5s, connect 0.501s, tls 0.55s, ttfb 1.55s, total 1.6s
→ DNS 花了 500ms（第一个凸起），服务端处理 1s（第二个凸起）
```

::: tip 一句话记住
**`curl -w` 的五段计时，是应用侧定位网络延迟最快的工具。** 它把"总耗时 1.6 秒"拆成 DNS / TCP / TLS / 服务端，一眼看出哪一段是瓶颈。

比 `ping` 和 `traceroute` 都更有价值，因为它测的是真实请求路径。
:::

## 12.6 一套可落地的网络监控指标

如果只能选十个指标进监控系统，选这十个：

| 指标 | 采集方式 | 告警条件 |
|---|---|---|
| **接口 up/down** | SNMP `ifOperStatus` | 生产口 down |
| **CRC 错误增量** | 私有 MIB 或 `ethtool -S` | 5 分钟内 > 0 |
| **接口流量 P95** | SNMP `ifHCInOctets` | > 基线 2 倍，或 > 70% 带宽 |
| **丢包率（队列）** | SNMP `ifOutDiscards` | 增量 > 0 |
| **TCP 重传率** | `node_exporter` 的 `node_netstat_Tcp_RetransSegs` | > 0.5% |
| **光功率** | 私有 MIB 或 `ethtool -m` | 低于阈值 3dB |
| **BGP/OSPF 邻居状态** | SNMP 或 Telemetry | 非 Established/Full |
| **设备 CPU** | SNMP | > 70% 持续 5 分钟 |
| **会话表使用率** | 防火墙 SNMP | > 70% |
| **DNS 解析延迟** | `blackbox_exporter` | P99 > 100ms |

```yaml
# blackbox_exporter：主动探测配置
modules:
  http_2xx:
    prober: http
    timeout: 5s
    http:
      preferred_ip_protocol: ip4
      ip_protocol_fallback: false

  tcp_connect:
    prober: tcp
    timeout: 5s

  dns_example:
    prober: dns
    dns:
      query_name: "example.com"
      query_type: "A"
      valid_rcodes: ["NOERROR"]
```

```yaml
# Prometheus 配置
scrape_configs:
  - job_name: 'blackbox-http'
    metrics_path: /probe
    params:
      module: [http_2xx]
    static_configs:
      - targets:
        - https://example.com/api/health
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_target
      - source_labels: [__param_target]
        target_label: instance
      - target_label: __address__
        replacement: blackbox-exporter:9115
```

::: warn 小心踩坑
**`node_exporter` 的 `node_netstat_Tcp_RetransSegs` 是累计值**，要用 `rate()` 才能看出问题：

```promql
# 错：看累计值，永远在涨
node_netstat_Tcp_RetransSegs

# 对：重传速率
rate(node_netstat_Tcp_RetransSegs[5m])

# 更准：重传率（重传数 / 总发送数）
rate(node_netstat_Tcp_RetransSegs[5m])
  / rate(node_netstat_Tcp_OutSegs[5m])
```

另外：这个指标是**主机级别**的，不区分连接。一台机器上可能有一个连接在疯狂重传，其他都正常，但汇总指标看不出来。要看连接级别的，用 `ss -tin`。
:::

## 12.7 告警的噪音问题

网络监控最大的问题不是"采不到"，是"采了太多，全是噪音"。

```text
典型的噪音来源：
1. 每个接口 up/down 都告警 → 一天几百条
2. CRC 错误每有一个就告警 → 涨 1 个也报
3. 带宽超 60% 就告警 → 高峰期天天报
4. mtr 中间跳丢包告警 → 其实只是 ICMP 限速
```

**降噪的三条原则：**

1. **区分"事件"和"趋势"**。接口 down 是事件（立即告警），带宽缓慢上涨是趋势（周报里看）。
2. **设置合理的阈值和时间窗口**。`CRC 错误 > 0 持续 5 分钟` 比 `CRC 错误 > 0` 有意义得多。
3. **告警要有可执行的动作**。如果收到告警后你不知道该做什么，这个告警就不该存在。

## 12.8 从零搭一套：踩过的坑按顺序排

前面几节讲的是"采什么"。这一节讲"怎么采起来"——从一台交换机都没有监控，到有一个能用的看板，中间有六个地方会卡住。

### 12.8.1 第一步：把设备的 OID 摸清楚

不要一上来就写配置。先花半小时，在一个型号上把 OID 摸清，再复制到同型号的几十台上。

```bash
# 1) 确认 SNMP 通，看设备自报身份
snmpget -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.1.1.0      # sysDescr
snmpget -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.1.5.0      # sysName

# 2) 看接口清单（这一步决定后面所有 per-interface 指标的索引）
snmpwalk -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.2.2.1.2
# IF-MIB::ifDescr.1 = STRING: GigabitEthernet1/0/1
# IF-MIB::ifDescr.2 = STRING: GigabitEthernet1/0/2
#                        ↑ 末尾这个数字就是 ifIndex

# 3) 关键：ifIndex 不等于端口号，也不稳定
snmpwalk -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.31.1.1.1.1
# IF-MIB::ifName.1 = STRING: Gi1/0/1
# IF-MIB::ifName.2 = STRING: Gi1/0/2
```

::: warn 小心踩坑
**`ifIndex` 会在设备重启、插拔板卡、或者软件升级后变化。** 你在 Grafana 里按 `ifIndex=1013` 建的图，某天升级完就成了别的口，而且不会有任何告警——图还是能画出来，只是画的是另一个口的流量。

这是网络监控里**最隐蔽的一次事故**：监控看着正常，实际上看错了端口。

解法只有一个：**用 `ifName` 或 `ifAlias` 做标签，不用 `ifIndex`。** snmp_exporter 的 `if_mib` 模块默认就会把 `ifName`、`ifAlias` 抓出来，配置里必须留着：

```yaml
# snmp.yml 里 if_mib 模块的关键部分
metrics:
  - name: ifHCInOctets
    oid: 1.3.6.1.2.1.31.1.1.1.6
    type: counter
    indexes:
      - labelname: ifIndex
        type: gauge
    lookups:
      - labels: [ifIndex]
        labelname: ifName        # ← 必须有
        oid: 1.3.6.1.2.1.31.1.1.1.1
      - labels: [ifIndex]
        labelname: ifAlias       # ← 来描述更该有
        oid: 1.3.6.1.2.1.31.1.1.1.18
```
:::

`ifAlias` 是运维能给设备留的**唯一注释位**。它的值是你在交换机上敲的 `description`：

```bash
# 交换机侧
interface GigabitEthernet1/0/12
 description to-core-sw01-Eth1/0/12 | 2024-03-11 zhang | 单模10G
```

```bash
# 监控侧就能自动带上
snmpwalk -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.31.1.1.1.18
# ifAlias.12 = STRING: to-core-sw01-Eth1/0/12 | 2024-03-11 zhang | 单模10G
```

::: tip 一句话记住
**`ifAlias` 是网络监控的"资产管理系统"。** 一条好的 description 写清"对端是谁、什么时候接的、谁接的、什么模块"，能省掉未来三年的"这根线通到哪"的争论。

而它不需要额外系统——就在设备配置里，跟着配置备份一起走。
:::

### 12.8.2 第二步：用 snmp_exporter 的 generator 生成配置，不要手写

手写 `snmp.yml` 是一份体力活，而且极易出错（OID 少一位、类型写成 gauge）。正确做法是用 generator 从 MIB 文件自动生成。

```bash
# 1) 装 generator（和 snmp_exporter 同一个仓库发布）
wget https://github.com/prometheus/snmp_exporter/releases/download/v0.26.0/snmp_exporter-0.26.0.linux-amd64.tar.gz
tar xzf snmp_exporter-*.tar.gz && cd snmp_exporter-*/

# 2) 把厂商 MIB 放进 mibs/ 目录
#    Cisco:  CISCO-IF-EXTENSION-MIB, CISCO-ENTITY-SENSOR-MIB ...
#    华为:   HUAWEI-IF-EXT-MIB, HUAWEI-ENTITY-EXTENT-MIB ...
#    通用:   IF-MIB, ENTITY-MIB, ENTITY-SENSOR-MIB（这三个几乎所有设备都支持）
cp /path/to/mibs/* mibs/

# 3) 写 generator.yml，声明你要哪些模块
cat > generator.yml <<'EOF'
auths:
  public_v2:
    version: 2
    community: R3ad0nly!

modules:
  # 通用接口模块
  if_mib:
    walk: [sysUpTime, interfaces, ifXTable]
    lookups:
      - source_indexes: [ifIndex]
        lookup: ifAlias
      - source_indexes: [ifIndex]
        lookup: ifName
    overrides:
      ifAlias:
        ignore: true    # 只作为 label，不作为 metric
      ifName:
        ignore: true
      ifDescr:
        ignore: true
      ifType:
        ignore: true

  # 光模块（多数设备的收发功率在 ENTITY-SENSOR-MIB 或厂商扩展里）
  optics:
    walk: [entPhysicalTable, entSensorValueTable]
    lookups:
      - source_indexes: [entPhysicalIndex]
        lookup: entPhysicalName

  # 设备健康
  system:
    walk: [sysUpTime, hrSystemUptime, hrProcessorLoad]
EOF

# 4) 生成 snmp.yml
./generator generate -m mibs/ -g generator.yml -o snmp.yml
```

生成的 `snmp.yml` 会有几百行，但**不要手改它**——改 `generator.yml` 重新生成。手改的结果是下次升级时全部丢失。

```bash
# 5) 起 snmp_exporter
./snmp_exporter --config.file=snmp.yml &
```

```yaml
# 6) Prometheus 侧：多目标采集（这是 snmp_exporter 的标准用法）
scrape_configs:
  - job_name: 'snmp'
    scrape_interval: 60s
    metrics_path: /snmp
    params:
      module: [if_mib]
      auth: [public_v2]
    static_configs:
      - targets:
          - 10.0.0.1     # core-sw01
          - 10.0.0.2     # core-sw02
          - 10.0.1.1
        labels:
          site: 'bj-A'
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_target
      - source_labels: [__param_target]
        target_label: instance
      - target_label: __address__
        replacement: snmp-exporter:9116
```

::: note 补充说明
`replacement: snmp-exporter:9116` 这个 relabel 是 snmp_exporter 架构的核心：**Prometheus 并不直接连设备，而是把设备 IP 作为参数发给 exporter**，由 exporter 去采集。

所以 exporter 的部署位置很关键——它必须能访问到所有设备的 161 端口。放错 VLAN 是这套东西搭不起来的第一原因。
:::

### 12.8.3 第三步：私有 MIB 的 OID 怎么找

这是最耗时的一步。三个可落地的办法：

**办法一：从 MIB 文件里搜关键词。** 比 snmpwalk 全网段高效得多。

```bash
# 在 MIB 目录里搜 crc / error / optical / temp
grep -ril 'crc' mibs/ | head
# mibs/CISCO-IF-EXTENSION-MIB

grep -A3 -i 'crcErrors\|crcAlignErrors' mibs/CISCO-IF-EXTENSION-MIB
# ciscoIfExtCrcErrors OBJECT-TYPE
#     SYNTAX      Counter32
#     ::= { ciscoIfExtEntry 6 }
#     ↑ 有了这个名字，就能顺着 ciscoIfExtEntry 找到完整 OID
```

**办法二：snmpwalk 整棵子树，人工筛。** 慢，但一定要做一次。

```bash
# 走厂商私有树（以 Cisco 为例），输出到文件再筛
snmpwalk -v2c -c 'R3ad0nly!' -On 10.0.0.1 1.3.6.1.4.1.9 > cisco-walk.txt
wc -l cisco-walk.txt        # 通常几万行

# 用 grep 筛出可能相关的（数值类计数器）
grep -E '\.(9|2011|25506)\.' cisco-walk.txt | awk -F'= ' '{print $2}' | head -50

# 更实用：找"值在变"的 OID
# 采两次，间隔 10 秒，对比差异
snmpwalk -v2c -c 'R3ad0nly!' -On 10.0.0.1 1.3.6.1.4.1.9 > a.txt
sleep 10
snmpwalk -v2c -c 'R3ad0nly!' -On 10.0.0.1 1.3.6.1.4.1.9 > b.txt
diff <(sort a.txt) <(sort b.txt) | head -30
# ↑ 值在变的就是计数器，其中一部分是错误类
```

**办法三：直接问厂商，或用厂商的 MIB 包。** 很多厂商的 MIB 包里有 Excel 或 PDF 的 OID 对照表，比爬树快十倍。

各家厂商的私有树前缀（记这几行就够开始）：

| 厂商 | 企业 OID | 常见 CRC 计数器所在 MIB |
|---|---|---|
| Cisco | `1.3.6.1.4.1.9` | `CISCO-IF-EXTENSION-MIB` |
| 华为 | `1.3.6.1.4.1.2011` | `HUAWEI-IF-EXT-MIB` |
| H3C | `1.3.6.1.4.1.25506` | `hh3c-if-ext` / `H3C-IF-EXT-MIB` |
| 锐捷 | `1.3.6.1.4.1.4881` | `RUIJIE-INTERFACE-MIB` |
| Juniper | `1.3.6.1.4.1.2636` | `JUNIPER-MIB` 里的 `jnxIfTable` |
| Arista | `1.3.6.1.4.1.30065` | 多数用标准 ENTITY-SENSOR |

::: warn 小心踩坑
**同一个 OID 在不同固件版本上可能语义不同。** 更常见的是：**同一个指标在不同型号上 OID 不同**。

比如华为 CE 系列和 S 系列的 CRC 计数器就不在同一个位置。这意味着你的 `snmp.yml` 要按型号拆成多个 module，而不是"一套配置打天下"。

落地方式：

```yaml
modules:
  if_mib_ce:      # 华为 CE 交换机
  if_mib_s:       # 华为 S 系列
  if_mib_cisco:   # Cisco
```

然后在 Prometheus 里按设备型号分配 module（用文件服务发现或按 job 拆）。
:::

### 12.8.4 第四步：光功率怎么采

光功率是**最有预警价值的指标之一**——它衰减是个缓慢过程，从 -6dBm 掉到 -18dBm 可能花三个月，这段时间你完全来得及换线。

但它的采集是所有指标里最不标准的。

```bash
# 服务器侧（Linux + 支持 DDM 的网卡）
ethtool -m eth0 | grep -A2 'Laser output power\|Receiver signal average optical power'
#   Laser output power:        0.5231 mW / 2.81 dBm
#   Receiver signal average optical power: 0.0493 mW / -13.07 dBm

# 交换机的数字光模块（DOM/DDM）
# 多数设备在 ENTITY-SENSOR-MIB 里，索引是 entPhysicalIndex
snmpwalk -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.99.1.1.1.4
# entSensorValue.1001 = INTEGER: 2      ← 值
snmpwalk -v2c -c 'R3ad0nly!' 10.0.0.1 1.3.6.1.2.1.47.1.1.1.1.7
# entPhysicalName.1001 = STRING: Optical Module 0/1/1
```

标准 MIB 里的问题是 `entSensorValue` 是个整数，单位在另一张表（`entSensorScale`，值 1/2/3... 表示 milli/micro...）。这套映射绕，容易读错。

**更可靠的做法：** 让 snmp_exporter 的 generator 按 `entPhysicalClass` 过滤，只抓光模块那几行，并且用 `regex_extracts` 做单位换算。或者干脆用厂商的 Telemetry 路径（`/components/component/transceiver/state`），它直接给你结构化的小数。

### 12.8.5 第五步：主机侧不用 SNMP，用 eBPF

服务器不需要 SNMP——你有 root 和内核。但 `node_exporter` 只能看到 `/proc/net` 里聚合过的数字（主机级重传、主机级丢包）。**它看不到"哪个连接在重传"、"哪个进程在耗带宽"。**

这就是 eBPF 的用武之地：

```bash
# 1) 按进程看网络吞吐（bcc 工具集）
/usr/share/bcc/tools/tcpretrans -T
# TIME     PID    COMM    LADDR        RADDR          T°  RET  TYPE
# 10:22:31 8812   java    10.1.0.5:5432 10.1.2.9:44122  R   3    RTO
# ↑ 哪个进程在重传，一眼看到

# 2) 看哪个进程打开了哪些连接
/usr/share/bcc/tools/tcpconnlat -t
# 建连延迟分布

# 3) 按进程统计带宽（不是按接口）
/usr/share/bcc/tools/tcptop
# PID    COMM       LADDR         RADDR         RX_KB  TX_KB
# 8812   java       10.1.0.5:5432 10.1.2.9:44122  1204   8812
```

::: tip 一句话记住
**`node_exporter` 回答"这台机器网络怎么样"，eBPF 回答"这台机器上哪个进程的网络怎么样"。** 前者用来做容量规划，后者用来定位问题。

排障时从前者发现问题、从后者找到责任人——这是两个不同的动作，不能用一个工具做。
:::

eBPF 的落地成本在于：**需要 4.9+ 内核和 `CAP_BPF` 权限**，而且 bcc/bpftrace 的工具输出是人读的，不是指标。要进监控得自己写 exporter：

```bash
# 用 bpftrace 出一条持续输出的指标（适合快速排查）
bpftrace -e '
kprobe:tcp_retransmit_skb {
  @retrans[comm] = count();
}
interval:s:10 { print(@retrans); clear(@retrans); }
'
```

这个 3 行的 bpftrace 脚本，在"某台机器重传率高但不知道为什么"的现场，比任何 SNMP 都有用——它直接告诉你重传发生在哪个进程。

### 12.8.6 第六步：看板别做"大而全"

搭完采集，第一件事往往是"把所有指标都放上去"。这是错的。

一张有 40 个 panel 的看板，在故障时没人看得下去。**故障时的看板要能在 5 秒内回答一个问题。**

一个可用的网络看板应该是三层：

```text
第一层（全局，1 屏 8 个 panel）：
  接口 down 数 / BGP 邻居非 Established 数 / CRC 错误总量（增量）
  各站点带宽 P95 / TCP 重传率 TOP5 / 设备 CPU 告警数
  光功率低于阈值的模块数 / 会话表使用率最高值
  → 这一层的唯一目的：判断"是不是有事"

第二层（按设备/站点钻取，点第一层的 panel 跳过来）：
  这台设备的所有接口流量、错误、光功率时序
  → 目的：判断"哪个设备"

第三层（单接口详情，点第二层的接口跳过来）：
  这个接口 30 天的历史、基线对比、最近的变更记录
  → 目的：判断"是否异常"
```

```promql
# 第一层里最该有的六个查询

# 1) 接口 down 数（排除人为 shutdown 的）
count(ifOperStatus{ifAlias!~".*planned.*"} == 2)
  - count(ifOperStatus{ifAdminStatus=="down"})

# 2) CRC 错误速率 TOP5（必须先做 rate，否则是累计值没意义）
topk(5, rate(ifInErrors{job="snmp"}[5m]))

# 3) 带宽利用率 P95（按接口，看长期）
quantile_over_time(0.95,
  rate(ifHCInOctets{job="snmp"}[5m]) * 8
  / on(instance,ifName) ifSpeed
  [1h:5m])

# 4) TCP 重传率
sum(rate(node_netstat_Tcp_RetransSegs[5m])) by (instance)
  / sum(rate(node_netstat_Tcp_OutSegs[5m])) by (instance) > 0.005

# 5) BGP 邻居非 Established（取值 6 才是 Established）
count(bgp_peer_state{job="snmp"} != 6)

# 6) 光功率低于阈值的模块（-18dBm 以下）
count(optics_rx_power_dbm < -18)
```

::: warn 小心踩坑
`rate(ifHCInOctets[5m]) * 8` 得到的是 **bit/s**。但 `ifSpeed` 在千兆口上常常返回 `4294967295`（32 位满值，即"10M 以上但不知道具体多少"），于是算出来的利用率小得离谱，看起来"带宽永远很闲"。

正确做法是用 `ifHighSpeed`（单位是 Mbps，标准 MIB `1.3.6.1.2.1.31.1.1.1.15`）：

```promql
rate(ifHCInOctets{job="snmp"}[5m]) * 8
  / (ifHighSpeed{job="snmp"} * 1000000)
```

这个错误极其常见，而且**它让监控看起来一切正常**——最危险的那种错。
:::

## 12.9 一个真实的"监控全绿，业务在丢包"

某电商的订单接口，业务侧 P99 从 80ms 涨到 240ms，错误率从 0.05% 涨到 0.8%。持续了六天。

**监控上一切正常：**

```text
设备 CPU：          12%
接口流量：          P95 320Mbps（千兆口，32%）
ifInErrors：        0
ifOutDiscards：     0
TCP 重传率（主机）： 0.02%
光功率：            -4.2 dBm（正常范围）
BGP 邻居：          全部 Established
```

六天里换了两个方向查：

**第一次错误方向：查应用。** 加日志、看 GC、看慢 SQL、看连接池，全都正常。应用团队坚持"我们没问题，是网络"。

**第二次错误方向：查链路质量。** `ping` 一万个包，丢包 0%；`mtr` 逐跳，全 0%；`iperf3` 打流，能跑到 940Mbps。于是网络团队坚持"我们也没问题"。

第六天，一个人做了件不一样的事：**在业务服务器上抓包，只看重传。**

```bash
tcpdump -i eth0 -n 'tcp[tcpflags] & tcp-syn != 0 or tcp[13] & 4 != 0' -w retrans.pcap -c 5000
tshark -r retrans.pcap -Y "tcp.analysis.retransmission" | wc -l
```

结果是：**重传集中在少数几条连接上，且重传的时间间隔几乎完全相同——都是 200ms 左右。**

再看这几条连接的特征：**都是从同一个网段出去的、都走同一个网关、都是大包。**

于是查那个网段的交换机：

```bash
# 在那个网段的接入交换机上，看接口错误
show interfaces counters errors
# Port       FCS-Err    Xmit-Err   Rcv-Err   UnderSize  OutDiscards
# Gi1/0/14   1,204,882  0          1,204,882 0          0
```

**FCS 错误 120 万。** 而 `ifInErrors` 是 0。

为什么是 0？因为这台交换机的 `ifInErrors` 只统计**交换机软件栈层面**的接收错误，而 FCS 错误在**硬件转发芯片**上就被计数了，走了另一条路径——在厂商私有 MIB 的 `ciscoIfExtCrcErrors` 里。而那个 OID，他们的监控从来没配。

**那六天里所有"正常"的指标，都恰好是那些"不漏"的指标。**

根因是光纤端面污染。第 1 章说过：**1μm 的灰尘约等于 1-2dB 的衰减**，而且它是渐进的——灰尘吸附、受潮、凝结，衰减一点点变大。表现出来是**大包（1518 字节）比小包更容易出错**，因为同样的误码率下，长帧被截断的概率更高。

所以 `ping`（默认 56 字节）0% 丢包，`iperf3` 单条大象流能跑满（因为 TCP 会重传，看起来只是"稍微慢一点"），而真实业务的短连接——**每建一次连，就要重传一次，200ms 就没了。**

修复：换一根跳线，清洁两端端面。P99 从 240ms 回到 82ms。

::: tip 一句话记住
**这个案例里最重要的不是 FCS 错误，是"六天"。**

两队的判断都没错——从他们各自的数据看，确实一切正常。问题在于**他们的数据源都漏掉了同一块**：他们都在看"应用层/协议层"的指标，而没有一个人尝试**换一个观测角度**（抓包看重传的时间间隔）。

第 14 章的十二个案例里，每一个的转折点都不是"推理更聪明"，而是"换了个角度看同一个事实"。

这里换的角度是：**不看有没有丢包，看丢包的间隔。**
:::

## 12.10 本章小结

三句话：

**第一句：`ifInErrors` 不等于 CRC 错误。** 真正的物理层证据通常在厂商私有 MIB 里，或者只能从服务器的 `ethtool -S` 拿。

**第二句：平均利用率有极大误导性。** 突发流量 10 秒打满、290 秒空闲，平均值看起来"很闲"，但那 10 秒在丢包。要采秒级数据，看 P95/P99。

**第三句：TCP 重传率是最有价值的网络指标。** 它不需要额外探测，测的就是真实业务的体验。

下一章把这些工具和方法组织成一套流程：**排障方法论**。从物理层往上查还是从上往下查、二分法怎么用、什么时候该"一刀切"、以及"谁的锅"这个争论怎么用数据终结。
