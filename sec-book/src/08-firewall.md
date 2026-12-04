# 第 8 章　防火墙与网络分段：边界到底划在哪

防火墙是最古老的安全设备，也是最容易配错的一类。配错的方式很有规律：

```text
① 规则顺序错      → 该拒的放行了
② 只做了入站      → 出站全通，木马能回连
③ 内网全通        → 一台中招，全网可达
④ 临时放行没删    → 三个月后还在
```

这一章讲四件事：iptables/nftables 的规则模型、默认拒绝怎么写、分段怎么做、以及怎么验证规则真的生效。

## 8.1 规则是「第一条匹配」，不是「优先级最高」

这是最容易搞错的一点。看这段：

```bash
iptables -A INPUT -p tcp --dport 22 -j ACCEPT
iptables -A INPUT -s 45.148.10.83 -j DROP
```

第二条永远不生效——因为来自 `45.148.10.83` 的 22 端口请求，在第一条就 `ACCEPT` 了。

规则是**从上往下依次匹配，命中即停**。

```text
第 1 条  匹配 → 执行动作，不再往下
第 2 条  ...
最后      没有匹配 → 走链的默认策略（policy）
```

所以正确的顺序原则是：

```text
越具体的规则越靠前
越宽泛的规则越靠后
默认策略设为 DROP
```

## 8.2 默认拒绝：白名单模式

```bash
# 默认拒绝所有
iptables -P INPUT DROP
iptables -P FORWARD DROP
iptables -P OUTPUT ACCEPT     # 出站先放开，下面再收紧

# 放行回环（必须，否则本机服务互相访问都断）
iptables -A INPUT -i lo -j ACCEPT

# 放行已建立的连接（必须，否则响应包进不来）
iptables -A INPUT -m state --state ESTABLISHED,RELATED -j ACCEPT

# 放行具体端口
iptables -A INPUT -p tcp --dport 22 -s 203.0.113.0/24 -j ACCEPT
iptables -A INPUT -p tcp --dport 443 -j ACCEPT
```

第 3 条 `ESTABLISHED,RELATED` 是关键：它让「我主动发起的连接」的响应能回来。

没有它，你会遇到「能出去但回不来」——`curl` 一直挂着，DNS 也解析不了。

::: warn 顺序错了会把自己锁在外面
```bash
iptables -P INPUT DROP          # 先设默认拒绝
iptables -A INPUT -p tcp --dport 22 -j ACCEPT   # 再加放行
```

这两条如果分两次执行，中间那一刻你是连不上的——因为默认拒绝已经生效，而放行规则还没加。

正确做法是一次性提交，或者用 `iptables-restore` 原子加载：

```bash
iptables-save > /tmp/current.rules     # 先备份
# 编辑规则文件
iptables-restore < /tmp/new.rules      # 原子生效
```

另外：如果是在远程 SSH 里操作，**永远先加一条 `ACCEPT` 再改 policy**。
:::

## 8.3 出站也要管

大部分人的防火墙只管入站。这留下一个大洞：**木马连出去不需要入站规则。**

```text
攻击者拿到 shell → 主动连接 C2 服务器（出站 443）
→ 你的入站防火墙完全看不到
```

出站管控的写法：

```bash
# 默认拒绝出站
iptables -P OUTPUT DROP

# 放行回环
iptables -A OUTPUT -o lo -j ACCEPT

# 放行已建立连接
iptables -A OUTPUT -m state --state ESTABLISHED,RELATED -j ACCEPT

# 放行 DNS（UDP 53 到内网 DNS）
iptables -A OUTPUT -p udp --dport 53 -d 10.0.0.2 -j ACCEPT

# 放行 HTTP/HTTPS 到指定范围
iptables -A OUTPUT -p tcp --dport 443 -d 203.0.113.0/24 -j ACCEPT
```

::: tip 出站白名单的现实难度
严格的白名单在真实环境里很难落地：第三方 API 的 IP 会变、CDN 的地址段很大、包管理器要访问很多源。

实际的做法是**分级**：

```text
数据库 / 缓存机器   出站只允许到应用服务器，其余全拒
应用服务器          出站允许 443 到公网，但记录目的域名
跳板机              出站严格白名单
办公网              出站按类别管控（禁 P2P、禁挖矿池）
```

不追求「全白名单」，但至少让**数据库机器不能主动连外网**——这一条能挡住大部分数据外传。
:::

## 8.4 状态跟踪：为什么需要 conntrack

`-m state` 依赖内核的连接跟踪表（conntrack）。

```bash
# 看当前跟踪的连接数
cat /proc/sys/net/netfilter/nf_conntrack_count

# 看上限
cat /proc/sys/net/netfilter/nf_conntrack_max
```

如果连接数接近上限，新连接会被丢弃，表现为「服务时好时坏，没有规律」。

调大：

```bash
sysctl -w net.netfilter.nf_conntrack_max=1048576
# 同时调大 hashsize
```

一个常见的坑：**NAT 环境下的 conntrack 表更容易满**，因为每个 NAT 连接都占一条。

## 8.5 网络分段：比规则更重要的是拓扑

防火墙规则再细，如果所有机器都在一个扁平的 `/16` 里，一台中招就能扫全网。

分段的目标是：**让一台机器被拿下之后，能到达的范围尽可能小。**

### 三段式

```text
┌─────────────────────────────────────────┐
│ DMZ        对外服务，可被公网访问        │
│            只能访问应用层，不能访问数据  │
├─────────────────────────────────────────┤
│ APP        应用服务，只接受 DMZ 和办公网 │
│            可访问数据层                  │
├─────────────────────────────────────────┤
│ DATA       数据库、缓存、对象存储        │
│            只接受 APP，禁止主动外连      │
└─────────────────────────────────────────┘
```

规则矩阵：

| 从 \ 到 | DMZ | APP | DATA | 公网 |
|---|---|---|---|---|
| DMZ | ✗ | ✓ 指定端口 | ✗ | ✗ |
| APP | ✗ | ✓ | ✓ 指定端口 | ✓ 443 |
| DATA | ✗ | ✗ | ✓ 集群内 | ✗ |
| 办公网 | ✓ 运维端口 | ✓ 运维端口 | ✗ | ✓ |

**DATA 行和列基本都是 ✗，这是关键。** 数据库不需要主动连任何地方，也不该被除 APP 外的任何东西连。

### 在 K8s 里怎么分段

K8s 默认是「所有 Pod 可以互相访问」——扁平网络。

```yaml
# 先默认拒绝所有入站
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: prod
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
```

```yaml
# 再放行：app 可以访问 db 的 5432
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: db-allow-app
  namespace: prod
spec:
  podSelector:
    matchLabels: { app: postgres }
  policyTypes: [Ingress]
  ingress:
  - from:
    - podSelector:
        matchLabels: { app: api }
    ports:
    - protocol: TCP
      port: 5432
```

::: warn NetworkPolicy 不生效的三个原因
1. **CNI 不支持**：Flannel 默认不支持 NetworkPolicy，需要 Calico / Cilium / Weave
2. **命名空间不对**：策略只对同 namespace 的 Pod 生效，跨 namespace 要写 `namespaceSelector`
3. **只配了 Ingress 没配 Egress**：出站仍然是全通

验证方法：

```bash
# 从 api pod 里测试连 db
kubectl exec -it deploy/api -- nc -zv postgres 5432

# 从别的 pod 测试（应该失败）
kubectl run test --rm -it --image=busybox -- nc -zv postgres 5432
```

第二条如果成功，说明策略没生效。
:::

## 8.6 云上的安全组：几个反直觉的点

### 安全组是有状态的，NACL 不是

```text
安全组（Security Group）   有状态：放行入站，响应自动放行
NACL（网络 ACL）           无状态：入站出站要分别配
```

所以配 NACL 时忘了配出站，会出现「请求能进来，响应出不去」——客户端一直超时。

### 安全组是「允许」列表，没有「拒绝」

```text
安全组规则只能是 allow
默认拒绝所有未明确允许的流量
```

这意味着你没法写「拒绝某个 IP」——只能通过 NACL 或者 WAF 做。

### 0.0.0.0/0 是最常见的错误

```bash
# 查所有对外开放的端口
aws ec2 describe-security-groups \
  --query "SecurityGroups[?IpPermissions[?IpRanges[?CidrIp=='0.0.0.0/0']]].GroupId"
```

常见不该开给全世界的：

```text
22     SSH        → 限制到跳板机或办公网
3306   MySQL      → 只给应用层安全组
6379   Redis      → 绝对不该开
9200   ES         → 绝对不该开
2375   Docker     → 绝对不该开（等于 root）
6443   K8s API    → 限制到运维网段
```

## 8.7 验证：规则真的生效了吗

配完防火墙必须验证。三个方向都要测：

```bash
# ① 该通的通
curl -I https://your-domain.com/          # 从外部

# ② 该拒的拒
nc -zv your-ip 3306                       # 应该 timeout 或 refused

# ③ 从内部测（这个最容易漏）
# 在 APP 机器上
nc -zv db-host 5432                       # 应该通
# 在 DMZ 机器上
nc -zv db-host 5432                       # 应该不通
```

第 ③ 步最关键：**分段的价值在于「不该通的确实不通」，而不是「该通的通」。**

写成一个可重复的脚本：

```python
import socket

CASES = [
    # (源, 目标, 端口, 期望)
    ("dmz-01",  "app-01",  8080, True),
    ("dmz-01",  "db-01",   5432, False),
    ("app-01",  "db-01",   5432, True),
    ("app-01",  "8.8.8.8", 53,   False),
]

def reachable(host, port, timeout=2):
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False

for src, dst, port, expect in CASES:
    got = reachable(dst, port)
    flag = "OK  " if got == expect else "FAIL"
    print(f"{flag} {src} → {dst}:{port}  期望{'通' if expect else '不通'}，实际{'通' if got else '不通'}")
```

这个脚本应该**在每台机器上跑一遍**——因为「从 A 看能通」和「从 B 看能通」是两回事（规则方向不同）。

## 8.8 nftables：新系统的选择

iptables 在新发行版里逐渐被 nftables 取代。语法更清晰：

```bash
# /etc/nftables.conf
table inet filter {
  chain input {
    type filter hook input priority 0; policy drop;

    iif lo accept
    ct state established,related accept
    ct state invalid drop

    tcp dport 22 ip saddr 203.0.113.0/24 accept
    tcp dport { 80, 443 } accept

    # 限制 ICMP，但不要全禁（影响 PMTU 发现）
    ip protocol icmp icmp type { echo-request } limit rate 10/second accept
  }

  chain forward {
    type filter hook forward priority 0; policy drop;
  }

  chain output {
    type filter hook output priority 0; policy accept;
  }
}
```

```bash
nft -f /etc/nftables.conf
nft list ruleset
```

几个优势：

```text
① 原子加载，不会出现「规则加载一半」的窗口
② 集合（set）原生支持，一条规则匹配多个端口/IP
③ 没有 iptables 那种「链的顺序」心智负担
④ 性能和连接数扩展性更好
```

## 小结

- 规则是「第一条匹配」，不是优先级排序，越具体越靠前
- 默认策略 DROP，但远程操作时先加 ACCEPT 再改 policy
- 出站也要管，否则木马回连完全看不到
- `ESTABLISHED,RELATED` 必须放行，否则响应回不来
- 分段的目标是「一台中招后可达范围最小」，DATA 层应该基本全 ✗
- K8s NetworkPolicy 要先确认 CNI 支持，且 Ingress/Egress 都要配
- 云安全组有状态、只有 allow，`0.0.0.0/0` 是最大风险源
- 验证要三个方向：该通、该拒、从内部测

下一章讲加密：**TLS 到底在保护什么，以及那些「配了等于没配」的选项。**
