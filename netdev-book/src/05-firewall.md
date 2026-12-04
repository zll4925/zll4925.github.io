<!-- part: 三、边界与流量 -->
# 第 5 章　防火墙：策略看起来是对的，为什么不通

防火墙是网络里最"看起来简单、实际最复杂"的设备。配置界面上一行行策略，读起来像自然语言："允许 10.1.0.0/24 访问 10.2.0.10 的 3306 端口"。但如果通了是运气，不通是常态。

这一章要建立的核心认知：**防火墙不只看"允许还是拒绝"，它还在维护状态。而状态是你看不见的。**

## 5.1 五元组与策略匹配

一条策略通常由这几部分构成：

```text
源地址      目的地址     协议   源端口   目的端口   动作
10.1.0.0/24 10.2.0.10    TCP    any      3306      permit
```

匹配规则和路由的最长匹配完全不同：**防火墙是"从上往下，第一条匹配就停"。**

```text
规则 1: deny   any any any any          ← 如果这条在最上面
规则 2: permit 10.1.0.0/24 → 10.2.0.10:3306
```

结果：永远不会走到规则 2。**顺序即语义。**

::: warn 小心踩坑
**策略顺序是防火墙事故的第一大来源。** 三个典型场景：

1. **插入新策略时放错了位置**：放在了一条宽泛的 deny 下面，等于没配。
2. **默认策略在最上面**：某些设备的初始配置里有 `deny ip any any` 打头。
3. **隐式拒绝**：所有防火墙末尾都有一条看不见的 `deny any any`。你以为"没配就是通"，实际是"没配就是不通"。

**改策略之前，先看完整列表和顺序，用 `show` 导出当前配置。** 这和 ch2 的 `allowed vlan` 是同一类问题。
:::

### 隐式拒绝与显式拒绝的区别

```text
隐式拒绝（默认）：包被静默丢弃，发送方看到的是"超时"
显式拒绝（deny + reject）：回一个 ICMP/ TCP RST，发送方立即知道"被拒绝"

排障影响：
  超时  → 你不知道是防火墙拦了、还是路由不通、还是对端没开
  拒绝  → 明确知道某个设备主动拒绝了
```

**排障期建议用 reject，稳定后再改回默认。** 但要注意：`reject` 会暴露设备存在（攻击者能扫描到），所以对外网接口不要用。

## 5.2 状态检测：一把双刃剑

无状态防火墙检查每个包的五个字段。**状态防火墙额外维护一张会话表（session table）**，记住"这条连接是从内部发起的"。

```text
内部 10.1.0.5:51234 → 外部 8.8.8.8:443    SYN     创建会话
外部 8.8.8.8:443 → 内部 10.1.0.5:51234    SYN-ACK 命中会话，放行（虽然方向是"进"）
外部 8.8.8.8:443 → 内部 10.1.0.5:51234    ACK     命中会话，放行
...
外部 任意 → 内部 10.1.0.5:22              SYN     没有会话，且策略不允许 → 丢弃
```

这就是为什么"内网访问外网"不需要写回程策略——**回程流量靠会话表放行，不靠策略。**

### 会话表满了会怎样

```bash
# 查看会话数（华为）
display firewall session table verbose | count
display firewall session statistics

# Cisco ASA
show conn count
show conn detail

# Linux iptables
conntrack -C          # 当前连接数
conntrack -S          # 统计，看 insert_failed
sysctl net.netfilter.nf_conntrack_max    # 上限
```

会话表满的症状非常有辨识度：

- **已经建立的连接继续正常**（它们在表里）
- **新连接全部失败**（无法插入表）
- 表现为"服务时好时坏"，因为老连接在超时释放后腾出位置，新连接又能进来

```bash
# 判断是不是这个问题
conntrack -S | grep insert_failed
# insert_failed 增长 → 表满了
```

**什么会让会话表爆？**

- 连接泄漏（应用不断建连接不释放）
- 短连接风暴（大量 HTTP 短连接，TIME_WAIT 占用表项）
- 攻击（SYN flood）
- 会话超时设太长（`tcp_timeout` 默认可能是 24 小时）

```bash
# 缩短超时可以显著降低表占用
sysctl -w net.netfilter.nf_conntrack_tcp_timeout_established=3600
```

::: tip 一句话记住
**"老连接正常、新连接失败"这个模式，几乎必然是连接跟踪表满。** 因为它对已在表中的流量完全透明，只挡住新的。

这个症状很容易被误判成"应用有问题"——因为重启应用后短暂恢复了（表被清空）。
:::

### 状态检测与非对称路由的冲突

状态防火墙假设**流量是对称的**：去和回走同一个设备。

如果 ECMP 或者策略路由导致去程和回程走不同的防火墙，回程的包到了另一台防火墙，那台没有对应的会话，直接丢弃。

```text
       ┌── FW1 ──┐
客户端 ─┤         ├─ 服务器
       └── FW2 ──┘

去程走 FW1（FW2 没有会话）
回程走 FW2（FW2 找不到会话）→ 丢
```

**解法**：

1. 让防火墙做主备（同一时间只有一台转发）
2. 防火墙之间同步会话表（Cisco 的 failover、华为的 HRP）
3. 规划成对称路径（不用 ECMP 跨防火墙）

## 5.3 NAT：四种类型与它们的坑

NAT 把私有地址翻译成公网地址。四种常见形态：

| 类型 | 方向 | 用途 |
|---|---|---|
| **SNAT**（源 NAT） | 出方向，改源地址 | 内网访问互联网 |
| **DNAT**（目的 NAT） | 入方向，改目的地址 | 端口映射，把公网端口映射到内网服务器 |
| **静态 NAT** | 一对一固定映射 | 服务器需要固定公网 IP |
| **PAT / 端口复用** | 多对一，用端口区分 | 最常见，一个公网 IP 供多人用 |

### NAT 的五个坑

**坑一：NAT 池耗尽。**

一个公网 IP 理论上能提供 65535 个端口，扣掉保留端口，实际约 64000 个并发连接。如果内网有 10 万人同时上网，一个 IP 不够。

症状：一部分人能用，一部分人不能——**取决于谁先抢到端口**。

```bash
# Linux 上 NAT 是 conntrack 做的，看表占用
conntrack -C
# 或者
cat /proc/sys/net/netfilter/nf_conntrack_count
```

**坑二：NAT 与协议不兼容。**

有些协议在载荷里携带 IP 地址（FTP 的 PORT 命令、SIP 的 SDP、H.323）。NAT 只改包头，不改载荷，所以这些协议在 NAT 后面会失败。

解法：应用层网关（ALG），或者用被动模式（FTP PASV）。

**FTP 是经典案例**：

```text
主动模式（PORT）：
  客户端告诉服务器"你连我的 IP:端口"
  → NAT 改了源 IP，但载荷里的 IP 还是私有的
  → 服务器去连私有 IP，失败

被动模式（PASV）：
  服务器告诉客户端"你连我的 IP:端口"
  → 只涉及服务器侧，NAT 后面没问题
```

**所以：客户端在 NAT 后面，FTP 必须用被动模式。**

**坑三：DNAT 之后的源地址。**

DNAT 把公网 IP 映射到内网 IP 时，服务器看到的源地址是**经过 SNAT 之后的地址**。如果没配 SNAT（或者叫"发夹 NAT / Hairpin NAT"），内网客户端访问公网 IP 时，回包会直接发给内网客户端，绕过防火墙，导致连接失败。

```text
内网客户端 10.1.0.5 访问 203.0.113.10（这是同一台服务器 10.2.0.10 的公网映射）

1. 包到防火墙，DNAT 成 10.2.0.10
2. 服务器收到，源地址是 10.1.0.5，回包直接发给 10.1.0.5
3. 10.1.0.5 期待的源是 203.0.113.10，收到的是 10.2.0.10
4. 被丢弃（不符合期望的连接）
```

**解法**：加一条 SNAT，让回包也经过防火墙（hairpin / NAT loopback）。

**坑四：NAT 隐藏了真实源 IP。**

服务器看到的都是 NAT 设备的地址，无法做基于 IP 的访问控制或日志审计。

解法：`X-Forwarded-For`（七层）、PROXY protocol（四层）、或者 TOA 模块。

**坑五：NAT 与 IPsec / 加密协议。**

IPsec 的 AH 模式对包头做完整性校验，NAT 一改源地址，校验就失败。所以 NAT 后面必须用 ESP + NAT-T（UDP 4500 封装）。

## 5.4 Linux 主机防火墙：四套工具、一个内核

前面三节讲的都是网络设备。但真实环境里，**拦你最久的往往不是机房里那台防火墙，而是本机内核里的这层包过滤。**

它有四套用户态工具，底层是两个内核框架：

```text
┌──────────────────────────────────────────────────────────┐
│  用户态工具              │  实际写入的内核框架            │
├──────────────────────────┼───────────────────────────────┤
│  iptables（legacy）      │  x_tables（老的，已弃用）       │
│  iptables-nft            │  nf_tables（兼容层，翻译后写入） │
│  nftables（nft）         │  nf_tables                    │
│  firewalld               │  nftables（或 iptables，看后端）│
│  ufw                     │  iptables / nftables          │
└──────────────────────────────────────────────────────────┘
```

**关键认知：firewalld 和 ufw 不是新的防火墙，它们是 nftables/iptables 的"配置管理层"。** 你写的 zone、service、rich rule，最后都会变成 nftables 规则。所以排查时**必须看最终生效的规则，不是看 firewalld 的配置** —— 这一条是本节的中心。

```bash
# 判断你这台机器实际在用哪套
iptables --version
# iptables v1.8.7 (nf_tables)     ← 注意括号，这是 nftables 兼容层
# iptables v1.8.4 (legacy)        ← 真正的老 iptables

nft --version
# nftables v1.0.6 (Lester Gooch #5)

systemctl is-active firewalld ufw
```

::: warn 小心踩坑
**`iptables` 命令在 RHEL 8+ / Debian 10+ 上默认是 `iptables-nft`**，也就是把 iptables 语法翻译成 nftables 规则。这时候：

- `iptables -L` 和 `nft list ruleset` **看的是同一批规则**（只是显示格式不同）
- 但如果系统里同时存在 legacy 和 nft 两套规则，你可能只看到其中一套
- `iptables-save` 保存下来的东西，`nft` 不认；反之亦然

**这是一个"两套规则集并存"的陷阱。** 判断方法：`nft list ruleset` 有内容，同时 `iptables-legacy -L` 也有内容 → 你踩到了。
:::

### 5.4.1 iptables：四表五链

```text
filter（过滤）：INPUT / FORWARD / OUTPUT       ← 最常用，90% 的规则在这
nat（地址转换）：PREROUTING / OUTPUT / POSTROUTING
mangle（改包头）：所有链（TTL、TOS、MARK）
raw（连接跟踪前）：PREROUTING / OUTPUT（NOTRACK）

包的流向：
  网卡进来 → PREROUTING(raw→mangle→nat) → [路由决策]
                                          ├→ INPUT(mangle→filter) → 本机进程
                                          └→ FORWARD(mangle→filter) → POSTROUTING → 出去
  本机进程 → OUTPUT(raw→mangle→nat→filter) → [路由决策] → POSTROUTING
```

记法：**nat 表只在前三个位置出现（进、出、转发后），filter 表只在 INPUT/FORWARD/OUTPUT。**

### 5.4.2 iptables 的六个动作

| 动作 | 行为 | 什么时候用 |
|---|---|---|
| `ACCEPT` | 放行，不再匹配后续规则 | 白名单 |
| `DROP` | 静默丢弃，无任何回应 | **对外的默认策略** |
| `REJECT` | 丢弃并回 ICMP/RST | 排障期、内网 |
| `LOG` | 记录日志，**继续匹配下一条** | 排障 |
| `RETURN` | 从当前链返回到调用链 | 自定义链 |
| `SNAT/DNAT/MASQUERADE` | 地址转换 | nat 表专用 |

**`LOG` 不终止匹配** —— 这一点和防火墙设备的 `log` 行为不同。你可以 `LOG` 之后再 `DROP`：

```bash
iptables -A INPUT -p tcp --dport 3306 -j LOG --log-prefix "DROP-MYSQL: " --log-level 4
iptables -A INPUT -p tcp --dport 3306 -j DROP
```

### 5.4.3 一条规则怎么读

```bash
iptables -A INPUT -i eth0 -p tcp -s 10.1.0.0/24 --dport 22 -m state --state NEW -j ACCEPT
        │       │     │      │                │              │                    │
        │       │     │      │                │              │                    └ 动作
        │       │     │      │                │              └ 状态匹配（NEW/ESTABLISHED/RELATED）
        │       │     │      │                └ 扩展匹配模块（-m 加载后才有）
        │       │     │      └ 源地址
        │       │     └ 协议
        │       └ 入接口
        └ 追加到哪条链（-A 追加 / -I 插入 / -R 替换 / -D 删除）
```

**`-m` 是 iptables 最反直觉的部分**：`--dport`、`--state`、`--mac-source` 这些选项都必须先用 `-m <模块>` 加载才能用。老版本上某些模块不写 `-m` 也能工作（隐式加载），但这是不推荐的做法。

常用模块：

| 模块 | 提供什么 | 例子 |
|---|---|---|
| `state` / `conntrack` | 连接状态 | `-m state --state ESTABLISHED,RELATED` |
| `multiport` | 多个端口，一条规则搞定 | `-m multiport --dports 80,443,8080` |
| `iprange` | 地址范围 | `-m iprange --src-range 10.0.0.5-10.0.0.20` |
| `limit` | 速率限制 | `-m limit --limit 5/min -j LOG` |
| `recent` | 记录最近访问的 IP | 防暴力破解 |
| `comment` | 给规则加备注 | `-m comment --comment "allow-nfs"` |
| `set` | 匹配 ipset | `-m set --match-set blacklist src` |
| `string` | 载荷内容匹配 | 性能差，慎用 |

::: tip 一句话记住
**先写 `-m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT`，再写具体策略。**

否则你会遇到"出去的包能发，回来的包被拦" —— 因为回包的方向是 `INPUT`，而你的 `INPUT` 默认 `DROP`。

这一条规则是 Linux 状态防火墙的地基，几乎每个生产配置的第一行都是它。
:::

### 5.4.4 自定义链：结构化你的规则

规则超过 30 条就该分链。自定义链让你可以"跳进去判断，决定完再跳回来"。

```bash
# 建三条业务链
iptables -N WEB
iptables -N DB
iptables -N ADMIN

# INPUT 只看协议和端口，分发到对应链
iptables -A INPUT -j ADMIN
iptables -A INPUT -p tcp -m multiport --dports 80,443 -j WEB
iptables -A INPUT -p tcp --dport 3306 -j DB
iptables -A INPUT -j DROP

# WEB 链里写具体规则
iptables -A WEB -m conntrack --ctstate NEW -j ACCEPT
iptables -A WEB -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT

# DB 链：只允许应用服务器
iptables -A DB -s 10.1.0.0/24 -m conntrack --ctstate NEW -j ACCEPT
iptables -A DB -j RETURN      # 不匹配就退回 INPUT 继续
```

`RETURN` 的语义是"这条链判断完了，回到调用它的地方"。**不加 `RETURN` 也不加 `-j` 的话，走到链尾会自动返回** —— 效果一样，但显式写出来更好读。

**自定义链的两个坑**：

1. **删除自定义链前必须先清空**：`iptables -F WEB && iptables -X WEB`
2. **自定义链不会被自动引用** —— 你必须从 `INPUT`/`FORWARD` 跳进来，否则它永远不执行

### 5.4.5 规则持久化：为什么重启就没了

iptables 的规则在内存里，**重启即丢失**。这是新手最容易踩的坑。

| 发行版 | 持久化方式 |
|---|---|
| Debian/Ubuntu | `apt install iptables-persistent`；规则存 `/etc/iptables/rules.v4` |
| RHEL/CentOS 7 | `service iptables save` → `/etc/sysconfig/iptables` |
| RHEL 8+ | **用 firewalld**，不要直接用 iptables |
| 通用（自己写） | systemd unit 里 `ExecStart=/sbin/iptables-restore < /etc/iptables/rules.v4` |

```bash
# Debian/Ubuntu
iptables-save > /etc/iptables/rules.v4
ip6tables-save > /etc/iptables/rules.v6
netfilter-persistent save

# 恢复
iptables-restore < /etc/iptables/rules.v4

# 验证：重启后比对
iptables-save | md5sum
```

::: warn 小心踩坑
**`iptables-save` 只保存当前 netns 的规则，而且不保存 ipset。**

如果你用了 `ipset`（大规模黑名单、GeoIP 封禁），必须额外 `ipset save`。恢复时也必须先 `ipset restore`，再 `iptables-restore` —— 否则规则里引用的 set 不存在，整批规则加载失败。

```bash
ipset save > /etc/iptables/ipsets.conf
ipset restore < /etc/iptables/ipsets.conf
```

而且**容器里不要用 iptables 持久化** —— 容器生命周期比规则短，重启就重建了。
:::

### 5.4.6 nftables：语法完全不同的下一代

nftables 从内核 3.13 开始存在，RHEL 8 / Debian 10 / Ubuntu 20.04 起成为默认。它不是 iptables 的升级版，而是一次**重新设计**。

三个根本变化：

| | iptables | nftables |
|---|---|---|
| 表的组织 | 固定四表，不能新增 | **可以自定义表** |
| 规则集合 | 只能线性匹配 | **支持 set / map，O(1) 查找** |
| 语法 | `-A INPUT -p tcp --dport 22 -j ACCEPT` | `tcp dport 22 accept` |
| 原子更新 | `iptables-restore` 全量替换 | **`nft -f` 原生原子** |
| 双栈 | `iptables` 和 `ip6tables` 两套 | **一套 ruleset 同时管 v4/v6** |
| NAT | 独立表 | 在同一 ruleset 里 |

```bash
# 完整格式（带表名和链类型）
nft add table inet filter
nft add chain inet filter input '{ type filter hook input priority 0; policy drop; }'
nft add rule inet filter input tcp dport 22 accept

# 简写（现代写法）
nft add table inet myfw
nft add chain inet myfw in '{ type filter hook input priority 0; policy accept; }'
nft add rule inet myfw in tcp dport { 22, 80, 443 } accept
```

注意 `tcp dport { 22, 80, 443 }` —— **花括号是匿名 set，不是三条规则**。这是 nftables 最实用的特性：一条规则匹配多个值，内核用哈希查找。

### nftables 的五个概念

```bash
# 1. 表（table）—— 自己命名，按协议族划分
nft add table inet filter     # inet = 同时管 IPv4 + IPv6
nft add table ip  nat         # ip   = 只管 IPv4
nft add table ip6 mangle      # ip6

# 2. 链（chain）—— 必须在表里，带 hook 和 priority
nft add chain inet filter input '{ type filter hook input priority 0; policy drop; }'
#   type: filter / nat / route
#   hook: prerouting / input / forward / output / postrouting
#   priority: 数字越小越早（filter 用 0，nat 用 -100/100）
#   policy: accept / drop（默认策略）

# 3. 规则（rule）—— 直接写在链里
nft add rule inet filter input ct state established,related accept
nft add rule inet filter input iif lo accept
nft add rule inet filter input tcp dport 22 accept

# 4. 命名集合（set）—— 可复用的地址/端口列表
nft add set inet filter blacklist '{ type ipv4_addr; flags interval; }'
nft add element inet filter blacklist { 1.2.3.4, 5.6.7.0/24 }
nft add rule inet filter input ip saddr @blacklist drop

# 5. map —— set 的升级版，可以做"查表得到动作"
nft add map inet filter portmap '{ type inet_service : verdict; }'
nft add element inet filter portmap { 80 : accept, 443 : accept, 23 : drop }
nft add rule inet filter input tcp dport vmap @portmap
```

::: tip 一句话记住
**nftables 的核心优势是"集合"，不是语法。**

iptables 里封 10000 个 IP 要写 10000 条规则，每条都要线性匹配。nftables 里是一个 `set`，查找是 O(1)。

这个差别在 DDoS 防护和 GeoIP 封禁的场景下是数量级的。
:::

### 一份完整的 nftables 配置

```bash
#!/usr/sbin/nft -f
# /etc/nftables.conf

flush ruleset

table inet filter {
    set blacklist {
        type ipv4_addr
        flags interval
        elements = { 1.2.3.0/24, 5.6.7.8 }
    }

    chain input {
        type filter hook input priority 0; policy drop;

        # 1. 已建立的连接
        ct state established,related accept
        ct state invalid drop

        # 2. 环回
        iif lo accept

        # 3. 黑名单
        ip saddr @blacklist drop

        # 4. ICMP（限速，防 ping flood）
        ip protocol icmp icmp type { echo-request, destination-unreachable, time-exceeded } \
            limit rate 10/second accept

        # 5. SSH 只允许内网
        ip saddr 10.1.0.0/24 tcp dport 22 ct state new accept

        # 6. Web
        tcp dport { 80, 443 } ct state new accept

        # 7. 日志（限速！否则会被打爆）
        limit rate 5/minute log prefix "nft-drop: " level warn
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
# 生效
nft -f /etc/nftables.conf
systemctl enable --now nftables

# 查看（这是唯一权威的"当前生效规则"）
nft list ruleset
```

::: warn 小心踩坑
**日志必须限速。** 上面第 7 条如果写成 `log` 不加 `limit`，被扫描时会把 `/var/log/kern.log` 写到撑满磁盘，进而导致整个系统故障。

iptables 里同样的问题：
```bash
# 错
iptables -A INPUT -j LOG
# 对
iptables -A INPUT -m limit --limit 5/min -j LOG
```

这是"防火墙把自己搞挂"的最常见方式。
:::

### iptables 到 nftables 的对照

| 需求 | iptables | nftables |
|---|---|---|
| 放行端口 | `-A INPUT -p tcp --dport 22 -j ACCEPT` | `tcp dport 22 accept` |
| 多端口 | `-m multiport --dports 80,443` | `tcp dport { 80, 443 }` |
| 状态 | `-m state --state ESTABLISHED` | `ct state established` |
| 源网段 | `-s 10.0.0.0/8` | `ip saddr 10.0.0.0/8` |
| 接口 | `-i eth0` | `iifname "eth0"` |
| 默认拒绝 | `iptables -P INPUT DROP` | 链定义里 `policy drop` |
| 拒绝 | `-j REJECT` | `reject` |
| 日志 | `-j LOG --log-prefix X` | `log prefix "X"` |
| NAT | `-t nat -A POSTROUTING -j MASQUERADE` | `oifname "eth0" masquerade` |
| 计数器 | `-L -v` | `nft -a list ruleset`（看 `counter`） |

迁移可以参考 `iptables-nft-restore`，或者用 `iptables-translate`：

```bash
iptables-translate -A INPUT -p tcp --dport 22 -j ACCEPT
# nft add rule ip filter INPUT tcp dport 22 counter accept
```

**注意 `iptables-translate` 的输出需要你自己整理** —— 它只做逐条翻译，不会合并成 set，也不会考虑链的结构。

### 5.4.7 firewalld：以"区域"为中心的抽象

firewalld 是 RHEL/CentOS/Fedora 的默认。它在 nftables/iptables 之上加了一层**区域（zone）**的概念。

核心思想：**同一台机器，不同网卡可以有不同的信任级别。**

```text
网卡 eth0（公网）  → zone: public    → 只放 22, 80, 443
网卡 eth1（内网）  → zone: internal  → 放更多，包括数据库
网卡 eth2（管理）  → zone: trusted   → 全放
```

### 九个预定义区域

| 区域 | 默认行为 |
|---|---|
| `drop` | 丢弃所有入站，不回任何响应 |
| `block` | 拒绝所有入站（回 ICMP 拒绝），只有本机发起的连接能回 |
| `public` | 默认区域，放行 ssh、dhcpv6-client |
| `external` | 用于 NAT 出口，放行 ssh，做了 masquerade |
| `internal` | 内部网络，放行 ssh、mdns、samba-client、dhcpv6 |
| `dmz` | 隔离区，放行 ssh |
| `work` | 工作环境，放行 ssh、dhcpv6-client |
| `home` | 家庭，放行 ssh、mdns、samba-client、dhcpv6 |
| `trusted` | **全放** |

```bash
# 看当前哪个区域是默认
firewall-cmd --get-default-zone
firewall-cmd --get-active-zones
# public
#   interfaces: eth0

# 看某个区域开了什么
firewall-cmd --zone=public --list-all
# public (active)
#   target: default
#   interfaces: eth0
#   services: dhcpv6-client ssh
#   ports:
#   forward-ports:
#   rich rules:
```

### 三种配置方式，选一种

```bash
# 方式一：service（预定义的端口组，最推荐）
firewall-cmd --permanent --add-service=http
firewall-cmd --permanent --add-service=https
firewall-cmd --reload

# 方式二：port（临时、非标准端口）
firewall-cmd --permanent --add-port=8080/tcp
firewall-cmd --permanent --add-port=5000-5010/udp

# 方式三：rich rule（复杂条件，最强）
firewall-cmd --permanent --add-rich-rule='
  rule family="ipv4"
  source address="10.1.0.0/24"
  port port="3306" protocol="tcp"
  accept'
```

`service` 的定义在 `/usr/lib/firewalld/services/*.xml`。查某个服务包含哪些端口：

```bash
firewall-cmd --info-service=http
# http
#   ports: 80/tcp
#   protocols:
#   source-ports:
#   modules:
#   destination:
```

**三类规则的区别很关键**：

| 类型 | 粒度 | 限制 | 排在最前还是最后 |
|---|---|---|---|
| service | 端口组 | 只能加端口 | 按 zone 顺序 |
| port | 单个端口/范围 | 不能限源 | 在 service 之后 |
| rich rule | 任意（源/目的/端口/日志/限速） | 无 | **最后，但优先级可调** |

### rich rule 的五种形态

```bash
# 1. 限源 + 端口
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.1.0.0/24 port port=3306 protocol=tcp accept'

# 2. 限速（防暴力破解）
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.0.0.0/8 service name=ssh limit value=3/m accept'

# 3. 拒绝 + 日志
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=192.168.100.0/24 reject'

# 4. 端口转发
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=203.0.113.5 forward-port port=8080 protocol=tcp to-port=80'

# 5. 按时间（工作时间才放行）
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.1.0.0/24 service name=ssh accept' \
             --add-rich-rule='rule family=ipv4 source address=10.1.0.0/24 service name=ssh reject' 
```

rich rule 的优先级由 `priority` 参数控制（-32768 到 32767），默认 0：

```bash
firewall-cmd --permanent --add-rich-rule='rule priority="-10" family=ipv4 source address=1.2.3.4 drop'
```

### firewalld 的三个大坑

::: warn 小心踩坑
**坑一：`--permanent` 和运行时是两套状态。**

```bash
firewall-cmd --add-port=8080/tcp            # 只改了运行时，重启丢失
firewall-cmd --permanent --add-port=8080/tcp # 只改了永久配置，当前不生效
firewall-cmd --reload                        # 把永久配置加载到运行时
```

**所以正确的动作永远是：加 `--permanent` → `--reload` → 验证。**

`--reload` 会**清空运行时状态并重建** —— 如果有人在运行时做了临时改动（没加 `--permanent`），reload 会把它抹掉。

**坑二：`--reload` 会短暂断开连接。**

reload 的瞬间规则被重建，现有连接可能被丢。SSH 连接上执行 reload 有时会把自己踢下线。

安全的做法是用 `--complete-reload`？不 —— 那个更激进（连 conntrack 都清）。正确的做法是：

```bash
# 用 at 或 nohup 延迟执行，给自己留后路
echo "firewall-cmd --reload" | at now + 1 minute
```

或者先确认 `ssh` service 在 zone 里是开的。

**坑三：rich rule 写错了不报错。**

```bash
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.1.0.0/24 port port=99999 protocol=tcp accept'
# success    ← 端口越界也不报错！
```

这种行为在 0.9 之后改善了，但仍有遗漏。**每次改完必须 `--list-all` 确认规则真的在，然后从客户端实测。**
:::

### 5.4.8 ufw：Ubuntu 的简化封装

ufw（Uncomplicated Firewall）的目标就是"简单"。它是 iptables 的薄封装。

```bash
# 基础
ufw status verbose
ufw enable
ufw disable

# 规则：默认拒绝入站，允许出站
ufw default deny incoming
ufw default allow outgoing

# 放行端口
ufw allow 22/tcp
ufw allow 80,443/tcp          # 多端口
ufw allow 5000:5010/udp       # 端口范围

# 限源
ufw allow from 10.1.0.0/24 to any port 3306 proto tcp

# 限速（防暴力破解，6 次/30 秒）
ufw limit ssh

# 删除（按规则号）
ufw status numbered
ufw delete 3

# 应用配置（ufw 的 profile 机制，类似 firewalld 的 service）
ufw allow 'Nginx Full'
```

ufw 的配置文件在 `/etc/ufw/` 下，规则持久化是**自动的**（每次 `ufw allow` 都立即写入文件），不需要 `--permanent` + `reload`。这是它比 firewalld 好用的一点。

但 ufw 的抽象层次低：

- 没有 zone 概念（只有全局的默认策略）
- 不支持 rich rule 那样的复杂条件
- 规则顺序是**按添加顺序**，而不是按类型分组

::: note 补充说明
**ufw 和 Docker 的冲突比 iptables 更严重。**

Docker 直接写 iptables，绕过了 ufw 的管理。所以：

```bash
ufw deny 8080/tcp
docker run -p 8080:80 nginx
# 8080 依然可以从外部访问
```

因为 Docker 在 `nat` 表和 `FORWARD` 链里插了规则，而 ufw 只改 `INPUT`。

解法：
1. 让 Docker 只监听 127.0.0.1：`-p 127.0.0.1:8080:80`
2. 在 `DOCKER-USER` 链里加规则
3. `/etc/docker/daemon.json` 里设 `"iptables": false`（自己管所有规则）
:::

### 5.4.9 五套工具的选型

| 场景 | 选什么 | 为什么 |
|---|---|---|
| RHEL/CentOS 8+ 服务器 | **firewalld** | 系统默认，和 SELinux 配套，别硬改 |
| Ubuntu/Debian 简单服务器 | **ufw** | 够用，配置直观 |
| 需要复杂规则 / 高性能 | **nftables 直接写** | set O(1)，原子更新 |
| 老系统（CentOS 7 及以前） | **iptables** | 没得选 |
| Kubernetes 节点 | **iptables/nftables + kube-proxy** | 别和 k8s 抢规则，用 `DOCKER-USER` 或专门的链 |
| 需要 GeoIP / 大规模黑名单 | **nftables + set**，或 ipset | 线性匹配会崩 |

**一条实用原则：不要在同一台机器上混用两套工具。**

firewalld 和 ufw 同时开着，或者手工 iptables 规则和 firewalld 混用 —— 规则会互相覆盖，排查时你会看到两套规则集，而只有一套生效。

```bash
# 检查有没有混用
systemctl is-active firewalld
systemctl is-active ufw
nft list ruleset | head -20
iptables-save | head -20
```

### 5.4.10 排查：到底是哪条规则在丢包

这是本节最实用的部分。四个判据，从便宜到贵。

**判据一：看计数器。**

```bash
# iptables：pkts 列增长最快的，就是命中最多（可能也是丢包最多）的
iptables -L INPUT -n -v --line-numbers
# pkts      bytes target     prot opt in  out  source        destination
# 12834   987654 DROP       tcp  --  *   *    0.0.0.0/0     0.0.0.0/0  tcp dpt:3306

# nftables：需要规则里有 counter（默认会加）
nft -a list ruleset | grep -B2 -A2 counter
# 带 # handle 12 的那条，counter packets 12834 bytes 987654
```

**判据二：日志。**

```bash
# iptables 加日志（限速！）
iptables -I INPUT -p tcp --dport 3306 -m limit --limit 5/min -j LOG --log-prefix "DROP-MYSQL: "

# nftables 加日志
nft add rule inet filter input tcp dport 3306 limit rate 5/minute log prefix "DROP-MYSQL: " drop

# 看日志
dmesg -T | grep DROP-MYSQL
journalctl -k | grep DROP-MYSQL
tail -f /var/log/kern.log | grep DROP-MYSQL
```

**判据三：conntrack。**

```bash
conntrack -S
# cpu=0  found=0 invalid=1324 insert=0 insert_failed=0 drop=8 early_drop=0 error=0 search_restart=0
#                     ↑ 无效包                 ↑ 表满        ↑ 被丢

# 看某条连接的状态
conntrack -L -p tcp --dport 3306

# 看是否有连接被标记为 UNREPLIED（只有单向）
conntrack -L | grep UNREPLIED
```

**判据四：临时全放，二分定位。**

```bash
# 极端手段：临时改策略为 ACCEPT，验证是不是防火墙的问题
iptables -P INPUT ACCEPT
# 如果问题消失 → 是防火墙；如果没变 → 不是

# 立刻改回来！
iptables -P INPUT DROP
```

::: tip 一句话记住
**`conntrack -S` 的 `drop` 和 `insert_failed` 两个计数，是最被低估的排障信号。**

- `insert_failed` 涨 → 会话表满了
- `drop` 涨 → 有包被连接跟踪模块丢弃（可能是 `invalid`，也可能是策略）

这两个数字在任何一个"偶发超时"的排查里都该先看一眼。
:::

### 5.4.11 一个真实的"防火墙没问题"

```text
报障：新上线的服务，本机 curl 正常，从其他机器访问超时。

15:00  检查 firewalld
       firewall-cmd --list-all
       # public: services: ssh dhcpv6-client
       #         ports: 8080/tcp          ← 端口开了

15:08  检查端口监听
       ss -tlnp | grep 8080
       # LISTEN 0 128 127.0.0.1:8080    ← 只监听 loopback！

15:10  根因：应用配置里写了 bind-address=127.0.0.1

15:15  改成 0.0.0.0，问题解决
```

**这是一个典型的"防火墙背锅"案例。** 症状（外部不通、本机通）和防火墙拦截一模一样，但根因在应用的监听地址。

**区分方法**：

| | 防火墙拦 | 只监听 loopback |
|---|---|---|
| 本机 `curl` | 通 | 通 |
| 本机 `curl` 对端 IP | **不通** | **不通** |
| `ss -tlnp` | 显示 `0.0.0.0:8080` | 显示 `127.0.0.1:8080` |
| 抓包（对端） | 有 SYN，无回应 | 有 SYN，回 RST |
| 抓包（本机） | **看不到包** | **看得到包** |

**最后一行是决定性的**：在本机上抓包，如果能看到 SYN 进来，说明包已经过了防火墙，问题在后面（监听地址、应用）。

```bash
# 在服务端抓，同时从客户端访问
tcpdump -i any -n port 8080
# 有 SYN 进来，没 SYN-ACK → 应用没监听在正确地址
# 没有 SYN 进来 → 防火墙拦了
```

## 5.5 tc：流量控制与限速

防火墙决定"过不过"，`tc` 决定"过多快"。这是两个完全不同的问题，但现场经常混着问："帮我把这个 IP 限速到 10M"——那是 `tc`；"帮我把这个 IP 封掉"——那是防火墙。

`tc` 是整本书里命令最长、参数最难记的工具，但它解决的问题很实在：**限速、整形、优先级、丢包与延迟注入**。前三个是生产需要，最后一个是实验需要——本书第 16 章的八个实验里，一半靠 `tc netem` 造出来的故障。

### 5.5.1 三个概念：qdisc、class、filter

```text
报文 → [入队列] → qdisc（排队规则）→ [可选：class 分类] → 出接口
                     └─ filter 决定报文进哪个 class
```

| 概念 | 作用 | 一句话理解 |
|---|---|---|
| **qdisc** | 队列规则，挂在接口上的"排队方式" | 这个口怎么排队 |
| **class** | 分类，qdisc 内部再分层 | 队伍分几条 |
| **filter** | 过滤器，决定报文进哪个 class | 谁排哪条队 |

qdisc 分两类：

- **无类 qdisc**（classless）：只能整口限速，不能分队列。`pfifo_fast`（默认）、`fq_codel`、`tbf`、`netem`、`sfq`
- **有类 qdisc**（classful）：能分队列、能给不同队列不同待遇。`htb`、`hfsc`、`prio`、`cbq`

::: tip 一句话记住
**限速是"整口"，QoS 是"分队列"。** 只有一个需求（这个 IP 不超过 10M）用 `tbf` 或者 `htb` 单 class；要让"数据库备份不抢占业务流量"才需要 `htb` 多 class + filter。
:::

### 5.5.2 看现状：动手前先看默认是什么

```bash
tc qdisc show dev eth0
# qdisc noqueue 0: root refcnt 2
# 或
# qdisc fq_codel 0: root refcnt 2 limit 10240p flows 1024 quantum 1514 ...

tc -s qdisc show dev eth0        # 带统计（发了多少、丢了多少、排队多久）★
tc -s class show dev eth0        # 有类 qdisc 的各个 class 统计
tc filter show dev eth0          # 过滤器
tc -d qdisc show dev eth0        # 带详细参数
```

`tc -s` 输出的几个关键字段：

| 字段 | 含义 |
|---|---|
| `Sent N bytes N pkt` | 通过量 |
| `dropped N` | 被这个 qdisc 丢了多少（限速生效的直接证据）★ |
| `overlimits N` | 超过速率限制的次数 |
| `backlog Np` | 当前排队积压（**持续不为 0 说明瓶颈在这儿**）★ |
| `requeues N` | 重排队次数 |

::: warn 小心踩坑
**`tc qdisc add` 第二次会报 `Exclusivity flag on`。** 因为 root 位置已经有 qdisc（哪怕是默认的），必须先 `tc qdisc del dev eth0 root` 再 add，或者用 `tc qdisc replace`。

另外：**`tc` 的配置重启就没了，而且没有任何持久化机制。** 要持久化只能写进 systemd unit、`/etc/rc.local`、或发行版的 network-scripts（RHEL 系用 `tc` 相关的 ifup 脚本）。这一点比 iptables 更糟——iptables 至少还有 `iptables-save`。
:::

### 5.5.3 `tbf`：最简单的限速

TBF（Token Bucket Filter）令牌桶限速。适合"整口限速"或"某个网段限速"。

```bash
# 把 eth0 出方向限到 10Mbit，允许突发 20kbyte，桶容量 30kbyte
tc qdisc add dev eth0 root tbf rate 10mbit burst 20k latency 50ms
```

三个参数的关系（新手最容易搞错的地方）：

| 参数 | 含义 | 怎么定 |
|---|---|---|
| `rate` | 长期平均速率 | 你要的上限 |
| `burst` | 桶深度（字节），决定**能突发多快** | 至少 `rate/8 * 0.01`，太小会把大包全丢 |
| `latency` | 允许的最大排队延迟 | 决定桶的另一种算法，`burst = rate * latency` |

::: warn 小心踩坑
**`burst` 设太小，限速会变成"丢包"而不是"排队"。** 因为桶里没令牌，包直接被丢——表现是 TCP 疯狂重传、吞吐远低于设定值。

一个经验值：`burst` 至少设成 `rate(bps)/8 * 0.005`（5 毫秒的量）。1Gbit 限速时 `burst` 至少 625k。默认的 15k 在高速率下完全不够。
:::

只限某个目标网段（`tbf` 本身不能分类，要配 `htb` 或者用 filter + `police`）：

```bash
# 方式一：htb 单 class + filter（推荐）
tc qdisc add dev eth0 root handle 1: htb default 30
tc class add dev eth0 parent 1: classid 1:1 htb rate 1gbit
tc class add dev eth0 parent 1:1 classid 1:10 htb rate 10mbit ceil 10mbit
tc class add dev eth0 parent 1:1 classid 1:30 htb rate 1gbit ceil 1gbit
tc filter add dev eth0 parent 1: protocol ip prio 1 u32 \
    match ip dst 10.2.3.0/24 flowid 1:10
```

### 5.5.4 `htb`：真正用得上的 QoS

HTB（Hierarchical Token Bucket）是生产环境的主力。核心是两个参数的区别，这是 HTB 的全部精髓：

- **`rate`（保证速率）**：这个 class **至少**能拿到多少。空闲带宽可以借给别人。
- **`ceil`（上限速率）**：这个 class **最多**能拿到多少。

```text
                  1: root (1000mbit)
                  ├─ 1:10  业务   rate 600m  ceil 1000m   ← 空闲时可借满
                  ├─ 1:20  备份   rate 300m  ceil 300m    ← 封顶，不能抢
                  └─ 1:30  其他   rate 100m  ceil 1000m
```

这个结构的意思是：业务和其他的保证量只占 700m，但空闲时可以借到 1G；备份无论何时不超过 300m，**永远不会挤占业务**。这就是"备份任务不影响线上"的正确做法——不是靠调度时间，是靠带宽上限。

完整命令：

```bash
# 1) 根 qdisc
tc qdisc add dev eth0 root handle 1: htb default 30

# 2) 根 class（整口带宽）
tc class add dev eth0 parent 1: classid 1:1 htb rate 1gbit ceil 1gbit

# 3) 子 class
tc class add dev eth0 parent 1:1 classid 1:10 htb rate 600mbit ceil 1gbit
tc class add dev eth0 parent 1:1 classid 1:20 htb rate 300mbit ceil 300mbit
tc class add dev eth0 parent 1:1 classid 1:30 htb rate 100mbit ceil 1gbit

# 4) 每个叶子 class 挂一个队列（sfq/fq_codel 防止单一 flow 占满）
tc qdisc add dev eth0 parent 1:10 handle 110: sfq perturb 10
tc qdisc add dev eth0 parent 1:20 handle 120: sfq perturb 10

# 5) 分类规则
tc filter add dev eth0 parent 1: protocol ip prio 1 u32 \
    match ip dport 3306 0xffff flowid 1:20          # 数据库备份端口
tc filter add dev eth0 parent 1: protocol ip prio 2 u32 \
    match ip dst 10.1.0.0/24 flowid 1:10            # 业务网段
```

::: tip 一句话记住
**`rate` 是"保底"，`ceil` 是"上限"，`default` 是"没匹配上就走这条"。** 一个 HTB 树里所有子 class 的 `rate` 之和不能超过父 class 的 `rate`，否则 `tc` 直接报错。

还有一条：**`ceil` 只约束"自己借多少"，不保证"一定能借到"。** 空闲带宽的分配是竞争的，谁也保证不了。
:::

几个常用 filter 写法：

```bash
# 按目的 IP
tc filter add dev eth0 parent 1: protocol ip u32 match ip dst 10.2.3.4/32 flowid 1:10

# 按源 IP
tc filter add dev eth0 parent 1: protocol ip u32 match ip src 10.2.0.0/16 flowid 1:20

# 按端口（0xffff 是掩码，全匹配）
tc filter add dev eth0 parent 1: protocol ip u32 match ip dport 80 0xffff flowid 1:10

# 按 fwmark（和 iptables 配合，最灵活）
iptables -t mangle -A OUTPUT -p tcp --dport 3306 -j MARK --set-mark 20
tc filter add dev eth0 parent 1: protocol ip handle 20 fw flowid 1:20
```

最后这种 `fwmark` 组合是最实用的：**iptables 负责"识别"，tc 负责"处置"**。识别逻辑可以写得非常复杂（多条件、连接状态、限速模块），而 tc 只认一个数字。

### 5.5.5 `fq_codel`：几乎应该默认打开的东西

`fq_codel`（Fair Queuing with Controlled Delay）不是限速工具，它是**抗缓冲区膨胀（bufferbloat）**的排队算法。

原理：按 flow 哈希分成多个队列公平调度，并对排队时间过长的包做**优先丢弃**——丢的是"排太久的包"，不是"新来的包"。这样 TCP 能更快感知拥塞并降速，而不是让队列越积越满、延迟从 5ms 涨到 500ms。

```bash
# 换掉默认队列（现代内核默认已经是 fq_codel，但老系统可能是 pfifo_fast）
tc qdisc replace dev eth0 root fq_codel

# 看参数
tc -s qdisc show dev eth0
```

什么场景值得做：**出口带宽小、并发连接多的机器**（比如办公网出口、VPN 网关、小带宽云主机）。现象是"带宽没跑满但延迟很高、看视频卡"，`tc -s` 里 `backlog` 持续为正，这时候换成 `fq_codel` 通常立竿见影。

::: note 补充说明
`fq_codel` 是**无类** qdisc，不能和 HTB 的分层共存于同一个挂载点。但可以叠加：`htb` 在 root，每个叶子 class 下面挂 `fq_codel`。这就是 5.5.4 里挂 `sfq` 的位置——现代做法是挂 `fq_codel`。
:::

### 5.5.6 `netem`：在实验室里造出真实的网络故障

`netem`（Network Emulator）是这本书第 16 章八个实验的基础，也是**验证超时、重试、熔断逻辑是否写对了**的唯一可靠手段。你在本地永远复现不出"200ms 抖动 + 0.5% 丢包"的网络，只能造。

```bash
# 延迟 100ms（±10ms 抖动，正态分布）
tc qdisc add dev eth0 root netem delay 100ms 10ms

# 延迟 + 抖动 + 相关性 25%（相邻包的抖动有关联，更真实）
tc qdisc add dev eth0 root netem delay 100ms 20ms 25%

# 丢包 1%
tc qdisc add dev eth0 root netem loss 1%

# 丢包 0.5%，带 25% 相关（连续丢，模拟真实的突发丢包）
tc qdisc add dev eth0 root netem loss 0.5% 25%

# 包重复 1%
tc qdisc add dev eth0 root netem duplicate 1%

# 包损坏 0.1%
tc qdisc add dev eth0 root netem corrupt 0.1%

# 乱序 25%（延迟 50% 的包，其中 25% 提前发）
tc qdisc add dev eth0 root netem delay 50ms reorder 25% 50%

# 组合：延迟 + 丢包 + 限速（最接近跨城专线的真实状态）★
tc qdisc add dev eth0 root handle 1: netem delay 30ms 5ms loss 0.1%
tc qdisc add dev eth0 parent 1: handle 2: tbf rate 20mbit burst 32k latency 400ms

# 只对某个 IP 生效（netem 无类，得靠 prio + filter 分流）
tc qdisc add dev eth0 root handle 1: prio
tc qdisc add dev eth0 parent 1:3 handle 30: netem delay 300ms loss 2%
tc filter add dev eth0 protocol ip parent 1: prio 1 u32 \
    match ip dst 10.2.3.4/32 flowid 1:3
```

::: warn 小心踩坑
**`netem` 在 root 上做，影响的是整个接口，包括你的 SSH。** 你在远程机器上执行 `tc qdisc add dev eth0 root netem delay 3000ms`，这条命令完成的那一刻你就掉线了——而且连不回去（因为每个包都延迟 3 秒，SSH 握手超时）。

保命写法三种：

```bash
# 1) 加一个自动回滚的定时任务（最稳）
tc qdisc add dev eth0 root netem delay 3000ms; sleep 60; tc qdisc del dev eth0 root &

# 2) 在 netem 外面套 prio，只对目标 IP 生效（推荐）
# 3) 用 ip netns 做（实验环境首选，完全不影响真实接口）
```

第三种是本书实验的标准做法：`ip netns` 里的一套虚拟接口，怎么折腾都不影响宿主机。
:::

::: tip 一句话记住
**`netem` 是"验证代码在坏网络下是否还正确"的工具，不是"排查坏网络"的工具。** 排查坏网络用 `mtr` 和 `tcpdump`；`netem` 用来复现。

而且要注意：`netem` 的 `loss` 是**独立随机**的，真实网络丢包是**突发**的。要对齐现实，必须加相关性参数（`loss 1% 25%`）。
:::

### 5.5.7 一个完整的限速案例

需求：一台备份服务器，出口 1G，要求备份流量不超过 200M，且不能影响业务；同时对某个遗留系统限制 10M。

```bash
# 清空已有配置
tc qdisc del dev eth0 root 2>/dev/null

# 根队列
tc qdisc add dev eth0 root handle 1: htb default 10

# 根 class
tc class add dev eth0 parent 1: classid 1:1 htb rate 1gbit ceil 1gbit

# 业务（默认）
tc class add dev eth0 parent 1:1 classid 1:10 htb rate 800mbit ceil 1gbit
tc qdisc add dev eth0 parent 1:10 handle 110: fq_codel

# 备份（硬上限 200M）
tc class add dev eth0 parent 1:1 classid 1:20 htb rate 50mbit ceil 200mbit
tc qdisc add dev eth0 parent 1:20 handle 120: fq_codel

# 遗留系统（硬上限 10M）
tc class add dev eth0 parent 1:1 classid 1:30 htb rate 2mbit ceil 10mbit
tc qdisc add dev eth0 parent 1:30 handle 130: fq_codel

# 分类规则
tc filter add dev eth0 parent 1: protocol ip prio 1 u32 \
    match ip dport 873 0xffff flowid 1:20          # rsync
tc filter add dev eth0 parent 1: protocol ip prio 2 u32 \
    match ip dport 2049 0xffff flowid 1:20         # NFS
tc filter add dev eth0 parent 1: protocol ip prio 3 u32 \
    match ip dst 10.9.8.0/24 flowid 1:30           # 遗留系统

# 验证
tc -s qdisc show dev eth0
tc -s class show dev eth0        # 看每个 class 的 Sent 和 dropped
```

`tc -s class show` 是验证限速是否真的生效的地方——如果 `1:20` 的 `Sent` 一直涨但 `dropped` 是 0，说明它根本没到 `ceil`，限速没被触发；如果 `dropped` 在涨，说明限速生效了，同时也要注意"是否设得太严"。

### 5.5.8 排障：`tc` 不生效的四种原因

| 现象 | 原因 | 怎么确认 |
|---|---|---|
| 完全没限速 | qdisc 挂在错接口上 | `tc qdisc show dev eth0` 看 root 是不是你的配置 |
| 完全没限速 | 限的是出方向，但流量是入方向 | `tc` 只管 egress；ingress 要用 `ifb` |
| 丢包严重、吞吐远低 | `burst` 太小 | `tc -s` 看 `dropped` 和 `overlimits` |
| filter 不匹配 | `flowid` 写错，或 `default` 接走了 | 临时把 `default` 设成一个明显不同的 class 试 |

**入方向限速**是个常被问到的问题，因为 `tc` 原生只做 egress。方案是 `ifb`（Intermediate Functional Block）：

```bash
# 1) 加载并建 ifb
modprobe ifb numifbs=1
ip link set dev ifb0 up

# 2) 把 eth0 的入流量重定向到 ifb0
tc qdisc add dev eth0 handle ffff: ingress
tc filter add dev eth0 parent ffff: protocol ip u32 \
    match u32 0 0 action mirred egress redirect dev ifb0

# 3) 在 ifb0 上做出方向限速（对 ifb0 是 egress，对 eth0 就是 ingress）
tc qdisc add dev ifb0 root handle 1: htb default 10
tc class add dev ifb0 parent 1: classid 1:1 htb rate 100mbit
tc class add dev ifb0 parent 1:1 classid 1:10 htb rate 10mbit ceil 10mbit
```

::: warn 小心踩坑
**`tc` 的 `ingress` 重定向会消耗额外 CPU**，而且 `mirred redirect` 的语法因内核版本略有差异（老内核用 `action mirror`）。高流量网关上这一步可能直接吃掉一个核。

能用交换机/路由器做限速就别在主机上做。
:::

## 5.6 防火墙策略的排障方法

### 方法一：二分法定位拦在哪

不需要看策略列表，用工具直接测：

```bash
# 从内到外，逐跳测
nc -zv 10.2.0.10 3306              # 直连（绕过防火墙的策略）
nc -zv <防火墙内网口> 3306
nc -zv <防火墙外网口> 3306
nc -zv <公网映射地址> 3306
```

哪一跳开始失败，问题就在那一跳。

### 方法二：抓包看 RST 还是超时

这是最有力的判据：

| 现象 | 含义 |
|---|---|
| SYN 出去，无任何回应 | 包被**静默丢弃**（防火墙 DROP 策略、路由不通） |
| SYN 出去，收到 RST | 包到了，但**目标端口没开**，或者被 REJECT |
| SYN 出去，收到 ICMP unreachable | 路由问题（no route to host） |
| SYN 出去，SYN-ACK 回来 | 通了，问题在更上层 |

```bash
# 在防火墙的内外两个接口同时抓
# 外侧
tcpdump -i eth0 -n host 203.0.113.10 and port 3306
# 内侧
tcpdump -i eth1 -n host 10.2.0.10 and port 3306

# 如果外侧有包、内侧没有 → 防火墙拦了
# 如果内侧有包、外侧没有回包 → 服务器没回
```

### 方法三：看防火墙自己的日志

```bash
# Cisco ASA
show logging | include deny
# %ASA-4-106023: Deny tcp src outside:203.0.113.5/51234 dst inside:10.2.0.10/3306 by access-group "OUTSIDE_IN"

# 华为
display firewall session table verbose
display firewall statistic system
# 或者开日志
```

那行日志直接告诉你：**哪条 ACL 拦的、源是谁、目的是谁、哪个接口进来的。** 这是最快的定位方式——前提是日志是开的。

::: tip 一句话记住
**防火墙的 deny 日志必须开。** 它是最直接的证据，一行就顶你自己推半小时。

代价是磁盘和 CPU（如果被扫描，日志会爆）。所以通常只对关键策略开，或者限速。
:::

## 5.7 一个真实的"NAT 池耗尽"

```text
时间：周一 09:10（上班高峰）
现象：部分用户访问外网服务超时，重试有时能成功。
      内网互访正常，服务器访问外网正常，只有"客户端 → 互联网"受影响。

09:15 查防火墙会话数
      show conn count → 64821
      show conn detail | include "max" → 上限 65000
      → 接近满

09:20 确认是 PAT 池耗尽
      只有 1 个公网 IP 做 PAT，理论上限约 64000 连接
      实际 8 点开始爬升，9 点达到 64000

09:25 临时处理：加一个公网 IP 进池子
      → 会话数降到 32000，故障消失

根因（当天下午查到）：
  某内部系统从上周五开始，每个请求新建一个 HTTP 连接且不复用，
  也没有设 connect timeout。泄漏的连接在防火墙里要等 24 小时才超时释放。
  周五上的版本，周一高峰爆发。
```

**三层修复**：

| 层次 | 措施 |
|---|---|
| 应急 | 加公网 IP，或者缩短 `tcp_timeout` |
| 短期 | 应用改连接池复用，设合理的超时 |
| 长期 | 监控会话表使用率（超过 70% 告警），加入容量规划 |

::: note 补充说明
这类问题的通用模式：**"某个资源被慢速泄漏，在流量高峰时撞上限"**。

它和 ch13 讲的 JVM 线程泄漏、ch3 讲的连接池耗尽，是同一种病。区别只是资源不同——这次是防火墙的会话表。

**判断方法：看这个资源的用量曲线是不是"只涨不落"。** 如果 24 小时内有明显的锯齿（涨到高峰、低谷时回落），说明是正常波动；如果是一条持续向上的斜线，就是泄漏。
:::

## 5.8 本章小结

三句话：

**第一句：策略是"第一条匹配即停"，顺序就是语义。** 改任何策略之前先导出完整配置，确认插入位置。

**第二句："老连接正常、新连接失败"是会话表满的签名。** 这个症状极容易被误判成应用问题，因为重启应用（清空表）会短暂恢复。

**第三句：抓包的判据是 RST 还是超时。** 超时意味着静默丢弃，RST 意味着到达但端口没开。这两个现象指向完全不同的排查方向。

下一章讲**负载均衡**：四层和七层有什么区别、健康检查为什么把好机器摘了、会话保持带来的容量倾斜、以及"后端拿不到真实 IP"的五种解法。
