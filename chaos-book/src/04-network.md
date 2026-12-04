<!-- part: 二、基础设施故障 -->

# 第 4 章　网络故障：延迟、丢包、分区、DNS

> 网络是唯一一个“所有服务都依赖、但没有人负责”的层。它慢 50ms，你的 P99 就慢 50ms；它丢 1% 的包，你的有效吞吐可能掉 30%。这一章把网络的四种故障拆开，每一种都给出“注入方式 + 观测方法 + 应用层会怎样”。

## 4.1 延迟：最温柔的杀手

```bash
# ═══ 注入 ═══
# 单向 50ms（RTT 会增加 100ms）
tc qdisc add dev eth0 root netem delay 50ms

# 带抖动：50ms ± 10ms，30% 相关
tc qdisc add dev eth0 root netem delay 50ms 10ms 30%

# 只对特定目标（避免影响 SSH）
tc qdisc add dev eth0 root handle 1: prio
tc filter add dev eth0 parent 1:0 protocol ip prio 1 u32 \
  match ip dst 10.0.0.0/24 flowid 1:3
tc qdisc add dev eth0 parent 1:3 handle 30: netem delay 50ms

# ═══ 观测 ═══
# 1. RTT
ping -c 100 -i 0.01 <target> | tail -3
# rtt min/avg/max/mdev = 50.1/50.3/52.8/0.5 ms

# 2. 分位延迟（ping 只有 min/avg/max，要看分布）
mtr --report --report-cycles 100 <target>

# 3. 应用的 P99（最关键）
# 从 APM / Prometheus 看

# 4. TCP 层的 RTT
ss -i dst <target>
# 输出里有 rtt:50.2/0.5 （rtt/变化量）
```

**延迟如何放大成故障**：

```text
一个请求要经过 6 个串联的服务调用，每个 50ms：
  正常：50 × 6 = 300ms
  加 20ms 延迟到每个：70 × 6 = 420ms   ← 变成 1.4 倍

为什么是乘法不是加法：
  因为每个服务的超时是独立配置的。
  如果 A 的超时是 500ms，B 的延迟让 A 的调用变 70ms，
  A 内部还要再调 B、C... 
  A 的总耗时 = 70 + 70 + 70 = 210ms（而不是 150 + 20）

更严重的放大：
  线程池。如果每个请求从 300ms 变 420ms，
  同样大小的线程池能处理的 QPS 就下降 29%。
  → 如果原来跑在 70% 负载，现在到 90%，接近崩溃点。
```

```yaml
# 实验设计：验证"50ms 延迟会不会打挂"
假设: 给 inventory-service 的所有响应加 50ms 延迟，
      订单创建的成功率仍 >= 99.5%，P99 <= 500ms
      
观测点:
  - 订单创建 P99（主指标）
  - 订单服务的线程池 active 数（关键：看是否堆积）
  - inventory-service 的调用量（看是否重试放大）

预期失败模式（如果假设被推翻）:
  - 线程池 active 数线性上涨 → 说明没有异步化
  - 调用量放大 > 1.2 倍 → 说明有重试
  - P99 上涨 > 200ms → 说明是串行调用
```

## 4.2 丢包：比延迟更危险

```bash
# ═══ 注入 ═══
# 均匀丢 5%
tc qdisc add dev eth0 root netem loss 5%

# 突发丢包（更真实：拥塞时是连续丢）
tc qdisc add dev eth0 root netem loss 5% 50%
#                                                    ↑ 相关性 50%

# 按流量丢（用 netem + 概率分布）
tc qdisc add dev eth0 root netem loss gemodel 1% 10% 70% 0.1%
#                                               ↑   ↑   ↑   ↑
#                                          起始概率 结束概率
```

**丢包的真实影响（关键认知）**：

```text
很多人以为"丢 1% 的包 = 1% 的请求失败"。完全错。

TCP 的行为：
  ① 丢 1 个包 → 触发快速重传（3 个重复 ACK）→ 立刻重传
  ② 如果连续丢 → 触发 RTO（超时重传）→ 至少等 200ms
  ③ 更糟 → 触发拥塞控制 → 拥塞窗口减半 → 吞吐腰斩

实测数据（1Gbps 链路，1500 字节 MTU）：
  丢包率 0.01%  → 吞吐 100%（几乎无影响）
  丢包率 0.1%   → 吞吐 95%
  丢包率 1%     → 吞吐 60%     ← 关键拐点
  丢包率 3%     → 吞吐 25%
  丢包率 5%     → 吞吐 8%
  丢包率 10%    → 基本不可用

这意味着：1% 的丢包会让你的吞吐掉 40%，延迟 P99 涨 10 倍以上。
```

```bash
# 观测：怎么看是丢包的问题
# ① 重传率（最关键）
netstat -s | grep -E 'retrans|timeout'
# 输出示例：
#   1234 segments retransmitted
#   56 timeouts

# 计算重传率
RETRANS=$(netstat -s | grep 'segments retransmitted' | awk '{print $1}')
TOTAL=$(netstat -s | grep 'segments send out' | awk '{print $1}')
echo "重传率: $(echo "$RETRANS*100/$TOTAL" | bc)%"

# ② 更好的方式：ss 看单个连接的
ss -tin dst <target>
# 输出里的 retrans 字段

# ③ 用 tcpdump 数重复 ACK
tcpdump -i eth0 -nn 'tcp[tcpflags] & tcp-ack != 0' -c 1000 | \
  awk '{print $1}' | uniq -c | sort -rn | head
```

```promql
# Prometheus 里的关键指标（node_exporter）
rate(node_netstat_Tcp_RetransSegs[5m])
/ rate(node_netstat_Tcp_OutSegs[5m])
# > 0.001（0.1%）就要看，> 0.01（1%）是严重问题
```

::: warn 小心踩坑
- **应用层的"请求成功率"看不出来丢包**。因为 TCP 帮你重传了，应用只看到"慢"，没看到"失败"。
- **只有 P99 涨、P50 不变，很可能是丢包**（因为大部分包还是正常传）。
- **云环境的丢包可能被 SLB/安全组提前丢弃**，tc 限不到那部分。
- **`tc netem loss` 是单向的**。要双向丢包，两端都要配。
:::

## 4.3 网络分区：最需要设计的故障

```bash
# ═══ 注入方式一：iptables DROP（单点分区）═══
# 模拟"A 到 B 断，B 到 A 通"（非对称分区，最阴险）
iptables -A OUTPUT -d 10.0.0.5 -j DROP

# 模拟完全分区（双向）
iptables -A INPUT -s 10.0.0.5 -j DROP
iptables -A OUTPUT -d 10.0.0.5 -j DROP
# 另一种配置（用一个 ipset 更清晰）
ipset create partitioned hash:ip
ipset add partitioned 10.0.0.5
iptables -A INPUT -m set --match-set partitioned src -j DROP
iptables -A OUTPUT -m set --match-set partitioned dst -j DROP

# ═══ 注入方式二：模拟"网络恢复后"的场景（关键）═══
# 分区 60 秒，然后恢复，观察恢复期的行为
# 恢复后最常见的问题：
#   ① 积压的请求瞬间涌入
#   ② 重连风暴
#   ③ 缓存集体失效后的雪崩
#   ④ 主从的脑裂后数据冲突

# ═══ 注入方式三：AZ 级别的分区 ═══
# 在云上直接把两个 AZ 之间的流量阻断
# 或者用 NetworkPolicy（K8s）
kubectl apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: deny-cross-az
  namespace: prod
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
  ingress:
  - from:
    - podSelector: {}
        # 只允许同 namespace（用 namespaceSelector 做更复杂的）
  egress:
  - to:
    - podSelector: {}
EOF
```

**分区的三种类型（必须区分对待）**：

```text
类型一：对等分区（对称）
  A ←X→ B（双向都不通）
  表现：连接立刻失败（因为收不到 SYN-ACK 或者连接被 RST）
  → 如果配了超时，会等超时
  → 如果没有，会永久挂住

类型二：非对称分区（单向）
  A → B 通，B → A 不通
  表现：A 能发请求，但收不到响应
  → 这是最阴险的：A 以为发了，B 以为没收到
  → 会导致大量重复请求（如果 A 有重试）

类型三：延迟分区（不是真的断，是慢到超时）
  A ←300ms→ B
  表现：所有请求都超时，但 TCP 连接是通的
  → 从"连接状态"看不出来问题
  → 只从"应用成功率"看
```

```yaml
# 实验：验证"分区后能不能自愈"
假设: 把 order-service 与 payment-service 之间做 60 秒完全分区，
      分区期间支付成功率必然为 0，
      分区恢复后 30 秒内成功率回到 99%。
      
关键观测:
  - 分区期间：是否有请求卡在"已发送未响应"状态（线程池堆积）
  - 分区期间：是否重复发起支付（重试导致重复扣款）
  - 恢复瞬间：是否有请求风暴（所有等待的连接同时重试）
  - 恢复后：是否所有连接都重连成功（有没有"死连接"）

失败模式（常见）:
  ① 分区期间线程池被占满 → 恢复后仍然不可用（需要重启）
  ② 分区期间的请求在恢复后被重放 → 重复支付
  ③ 恢复后连接池没有清理死连接 → 部分请求永远失败
```

## 4.4 DNS 故障：被低估的杀手

```bash
# ═══ 注入方式一：让 DNS 超时 ═══
cp /etc/resolv.conf /tmp/resolv.bak
cat > /etc/resolv.conf <<'EOF'
nameserver 192.0.2.1    # TEST-NET-1，不可达
options timeout:5 attempts:3
EOF
# 效果：每次 DNS 解析要等 15 秒（5 × 3）
# 如果应用的重试是 3 次，一次请求要等 45 秒
time curl http://nonexistent.example.com

# 恢复
cp /tmp/resolv.bak /etc/resolv.conf

# ═══ 注入方式二：返回错误 IP ═══
# 方法：改 /etc/hosts（最简单）
echo "127.0.0.1 api.payment.example.com" >> /etc/hosts

# 或者起一个假的 DNS
# dnsmasq 可以用 --address 参数把所有查询指向特定 IP

# ═══ 注入方式三：返回 NXDOMAIN ═══
# 用 dnsmasq 配 --address=/example.com/
# 或者直接清空 resolv.conf 里的 search 域

# ═══ 注入方式四：DNS 慢（不是超时，是慢）═══
# 起一个 dnsmasq 加延迟
# 这个最难发现：所有请求都变慢 200ms，但都成功
```

```text
DNS 故障的三种表现，应用层的反应完全不同：

① NXDOMAIN（域名不存在）
   → 立刻返回错误
   → 应用通常报"UnknownHostException"
   → 容易发现，但也容易被"重试"放大

② 超时（DNS 服务器不响应）
   → 每次解析等 timeout × attempts
   → 应用看起来"卡住"
   → 最容易导致线程池耗尽

③ 返回错误的 IP
   → 连接能建立，但连到了错误的服务
   → 最危险：可能是安全事故（DNS 劫持）
   → 应用不报错，但数据流向错误
```

```bash
# ═══ DNS 的关键观测指标 ═══
# ① 解析耗时
cat > /tmp/dns-bench.sh <<'EOF'
#!/bin/bash
DOMAIN=${1:-api.example.com}
for i in $(seq 1 20); do
  S=$(date +%s%N)
  dig +short $DOMAIN > /dev/null 2>&1
  E=$(date +%s%N)
  echo $(( (E - S) / 1000000 ))
done | sort -n | awk '
  {a[NR]=$1} END {
    printf "min=%dms p50=%dms p99=%dms max=%dms\n", a[1], a[int(NR/2)], a[int(NR*0.99)], a[NR]
  }'
EOF
chmod +x /tmp/dns-bench.sh
/tmp/dns-bench.sh

# ② 缓存命中率（如果你的应用有本地 DNS 缓存）
# Java: 看 InetAddress 的缓存（默认 30 秒）
# Go: net.Resolver 默认无缓存

# ③ ndots 放大效应（K8s 环境特别注意）
cat /etc/resolv.conf
# 如果是：
#   search prod.svc.cluster.local svc.cluster.local cluster.local
#   options ndots:5
# 那么 "redis" 这个域名会被尝试解析 5 次：
#   redis.prod.svc.cluster.local
#   redis.svc.cluster.local
#   redis.cluster.local
#   redis.<你的域名>
#   redis
# 每次都要 1 个查询 → 5 倍放大
```

::: warn 小心踩坑
- **K8s 的 `ndots:5` 会让外部域名解析耗时 5 倍**。访问外部 API 时，`api.stripe.com` 会被尝试 5 次。解决：用 `api.stripe.com.`（末尾加点）表示绝对域名，或者配 `ndots:2`。
- **改 `/etc/resolv.conf` 会影响所有进程**，包括 SSH（如果 SSH 也在做 DNS 反查）。
- **DNS 超时的等待是同步阻塞的**。一个线程在等 DNS，什么都做不了。
- **`/etc/hosts` 的修改在容器重启后丢失**（如果容器没挂载）。
:::

## 4.5 网络故障的排查顺序

```text
症状：请求失败 / 变慢
  │
  ├─ 1. 能 ping 通吗？（网络层）
  │    ├─ 不通 → 路由 / 防火墙 / 网卡
  │    └─ 通 ↓
  │
  ├─ 2. 能建立 TCP 连接吗？（传输层）
  │    $ nc -zv -w 3 host port
  │    ├─ 不通 → 端口未监听 / 安全组 / iptables
  │    ├─ 通但慢 → 握手慢（网络延迟 / 后端 accept 队列满）
  │    └─ 通 ↓
  │
  ├─ 3. 有 TLS 问题吗？（表示层）
  │    $ openssl s_client -connect host:port -servername host
  │    ├─ 证书错 → 证书过期 / SAN 不匹配
  │    └─ 正常 ↓
  │
  ├─ 4. 应用层有响应吗？
  │    $ curl -v -w '\ntime_total=%{time_total}\n' http://host/path
  │    ├─ 有响应但慢 → 后端处理慢（不是网络问题）
  │    ├─ 无响应 → 后端卡住 / 请求被丢
  │    └─ 正常 ↓
  │
  └─ 5. 那问题在别处（DNS / 重试放大 / 超时配置）
```

```bash
# 一键排查脚本
cat > /tmp/netdiag.sh <<'EOF'
#!/bin/bash
HOST=$1
PORT=$2

echo "=== 1. DNS ==="
time getent hosts $HOST

echo ""
echo "=== 2. Ping（ICMP，可能被禁）==="
ping -c 3 -W 2 $HOST

echo ""
echo "=== 3. TCP 连接 ==="
time nc -zv -w 3 $HOST $PORT

echo ""
echo "=== 4. HTTP 延迟分解 ==="
curl -o /dev/null -s -w "
  dns:      %{time_namelookup}s
  connect:  %{time_connect}s
  tls:      %{time_appconnect}s
  first:    %{time_starttransfer}s
  total:    %{time_total}s
" https://$HOST:$PORT/ 2>/dev/null || echo "  (非 HTTP)"

echo ""
echo "=== 5. 路由 ==="
mtr -r -c 10 $HOST

echo ""
echo "=== 6. 丢包与重传 ==="
netstat -s | grep -E 'retrans|timeout|reset'
EOF
chmod +x /tmp/netdiag.sh
```

```text
curl 的时间分解最有价值：

  time_namelookup    DNS 解析耗时
  time_connect       TCP 握手完成（含 DNS）
  time_appconnect    TLS 握手完成（含以上）
  time_starttransfer 收到第一个字节（含以上）
  time_total        全部完成

诊断规则：
  time_connect - time_namelookup 大  → 网络 RTT 高
  time_appconnect - time_connect 大 → TLS 慢（证书链长/CPU 不足）
  time_starttransfer - time_appconnect 大 → 后端处理慢
  time_total - time_starttransfer 大 → 响应传输慢（带宽/大响应体）
```

## 4.6 一个真实的网络故障实验记录

```text
背景：某 SaaS 服务，客户反馈"偶尔很慢"，
      但监控上 P50 正常、P99 正常，只有 P99.9 很高。

实验 1：注入 1% 丢包
  假设：1% 丢包会让 P99 从 200ms 涨到 500ms 以内
  结果：P99 涨到 2.1 秒，P99.9 涨到 8 秒
  → 假设被推翻
  → 认知：1% 丢包的影响是 10 倍延迟，不是 2.5 倍

实验 2：查为什么这么严重
  ① 应用用的是短连接（每次请求新建 TCP）
     → 丢一个 SYN 就要等 1 秒重传
  ② TCP 的初始 RTO 是 1 秒（Linux 默认）
     → 丢包后第一次重传是 1 秒后，第二次 2 秒，第三次 4 秒
  ③ 而且没有开 TCP Fast Open

  改：改成连接池 + 开 keepalive

实验 3：验证改进
  同样的 1% 丢包
  P99: 2.1s → 380ms
  P99.9: 8s → 1.2s

最终结论：
  客户反馈的"偶尔很慢"，根本原因是
  ① 网络确实有 0.1-1% 的丢包（跨地域链路）
  ② 应用的短连接设计把丢包的影响放大了 10 倍
  
  这两个因素单独看都不算"故障"，
  但组合起来就成了"用户能感知的慢"。
  
  而这个问题压测永远发现不了——压测环境网络是干净的。
```

::: tip 一句话记住
网络故障里最反直觉的两件事：
**① 1% 丢包 ≈ 40% 吞吐损失 + 10 倍延迟**（不是 1% 的请求失败）
**② 延迟是乘法的**（串联调用越深，放大越狠）
所以网络实验一定要看**线程池水位**和**重传率**，不要只看成功率。
:::

::: note 补充说明
Linux 的 TCP 重传时间是可以调的：`net.ipv4.tcp_retries2` 控制数据重传次数（默认 15 次，约 15 分钟才放弃），`net.ipv4.tcp_syn_retries` 控制 SYN 重传（默认 6 次，约 127 秒）。如果你想让"连接失败"更快暴露，把 `tcp_syn_retries` 调到 3（约 7 秒）。但要注意：调小会让"短暂抖动"变成"连接失败"，需要和应用层的重试策略配合。
:::

::: do 动手试试
```bash
# 1. 测你到关键依赖的真实网络质量（选一个生产依赖）
# 注意：只 ping 不做注入
mtr -r -c 100 <your-dependency> | tail -5

# 2. 测 DNS 解析耗时
for d in api.example.com redis.prod.svc.cluster.local; do
  echo -n "$d: "
  /tmp/dns-bench.sh $d 2>/dev/null || echo "(脚本要先创建)"
done

# 3. 分解一次 HTTP 请求的耗时
curl -o /dev/null -s -w '
  dns:   %{time_namelookup}
  tcp:   %{time_connect}
  tls:   %{time_appconnect}
  first: %{time_starttransfer}
  total: %{time_total}
' https://<your-api>/health

# 4. 看当前的 TCP 重传率
R=$(netstat -s | grep 'segments retransmitted' | awk '{print $1}')
T=$(netstat -s | grep 'segments send out' | awk '{print $1}')
echo "重传率: $(awk "BEGIN{printf \"%.4f%%\", $R*100/$T}")"

# 5. 检查 ndots 设置（K8s 环境必查）
cat /etc/resolv.conf | grep -E 'ndots|search'
# 如果 ndots:5，外部域名用 "example.com." 结尾可以省 4 次查询
```
:::
