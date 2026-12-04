# 第 6 章　SSH：唯一必须对外开放的执行通道

上一章把 SSH 加固列为第二优先。这一章单独展开，因为它是**唯一一个「必须对外开放且能执行任意命令」的服务**。

一个配错的 SSH，等于把 root shell 挂在公网上。

## 6.1 先看清楚谁在打你

任何一台公网 SSH 的机器，登录失败日志里都是这样的：

```bash
grep "Failed password" /var/log/auth.log | tail -5
```

```text
Failed password for root from 45.148.10.83 port 40122 ssh2
Failed password for invalid user admin from 185.220.101.4 port 55210 ssh2
Failed password for invalid user ubuntu from 45.148.10.83 port 40124 ssh2
Failed password for invalid user test from 103.99.0.122 port 33120 ssh2
```

这些是自动化扫描器，7×24 小时不停。它们的字典通常包含：

```text
用户名：root, admin, ubuntu, test, oracle, postgres, git, deploy, www
密码：  123456, password, admin123, P@ssw0rd, 1qaz2wsx, root
```

**如果你的机器用密码登录且密码在字典里，被攻破只是时间问题。**

统计一下就知道强度：

```bash
# 一天内失败次数
grep "Failed password" /var/log/auth.log | wc -l

# 按来源 IP 统计
grep "Failed password" /var/log/auth.log \
  | grep -oE "from [0-9.]+" | sort | uniq -c | sort -rn | head
```

一台新上线的公网机器，24 小时内通常有几千到几万次失败尝试。

## 6.2 密钥认证：不是「更安全」，是「唯一可行」

在公网暴露的 SSH 上，密码认证根本不可行——不是因为密码弱，而是因为**攻击者可以无限尝试**。

密钥认证解决这个问题：私钥是 256 位以上的随机数，穷举不可能。

### 生成与部署

```bash
# ① 在本地生成（-t 类型，-a KDF 轮数，-C 注释）
ssh-keygen -t ed25519 -a 100 -C "deploy@2026"

# ② 复制公钥到服务器
ssh-copy-id -i ~/.ssh/id_ed25519.pub deploy@server

# ③ 验证能免密登录后，再关闭密码认证
ssh deploy@server "echo ok"
```

`ssh-copy-id` 做的事很简单：把公钥追加到 `~/.ssh/authorized_keys`，并设好权限。

### 一个容易忽略的点：私钥的口令

生成时会问 passphrase。**一定要设。**

理由：私钥文件如果被偷（笔记本丢失、备份泄露、误提交到 Git），没有口令的私钥就是一把裸钥匙。

设了口令之后，攻击者还需要破解口令才能用。配合 `ssh-agent`，日常使用不需要反复输入：

```bash
# 启动 agent 并加载（只输一次口令）
eval $(ssh-agent -s)
ssh-add ~/.ssh/id_ed25519

# 之后直接 ssh，不用再输
```

### 硬件密钥：更彻底的选择

如果团队有条件，用 YubiKey 之类的 FIDO2 硬件密钥：

```bash
# 生成 resident key，私钥永远不出硬件
ssh-keygen -t ed25519-sk -O resident -O verify-required

# 使用时需要插入 + 触摸 + PIN
ssh deploy@server
```

私钥在硬件里，无法导出。即使笔记本被完全控制，攻击者也拿不到私钥——他需要物理拿到那枚 U 盘。

## 6.3 除了密钥，还能加什么

### 限制来源 IP

```bash
# 方案一：sshd 配置
# /etc/ssh/sshd_config
Match Address 10.0.0.0/8,203.0.113.0/24
    PasswordAuthentication yes
Match all
    PasswordAuthentication no
```

```bash
# 方案二：防火墙（更彻底，连接都建不起来）
iptables -A INPUT -p tcp --dport 22 -s 203.0.113.0/24 -j ACCEPT
iptables -A INPUT -p tcp --dport 22 -j DROP
```

如果运维没有固定 IP（比如经常在咖啡厅），可以用跳板机：

```text
本地 → 跳板机（固定 IP，严格限制）→ 生产机（只允许跳板机）
```

跳板机的访问再套一层 VPN 或零信任网关。

### 端口不是安全措施

把 22 改成 2222 有用吗？

**有一点点用，但不是安全措施。**

它只能躲开「只扫 22 端口」的低级扫描器。真正针对你的攻击者会全端口扫描（`nmap -p-`），几秒钟就能发现 2222。

```text
改端口的收益：减少日志噪音
改端口的问题：增加了运维复杂度，且给人一种「已经安全了」的错觉
```

如果只是为了减少日志噪音，改端口是可以的。但**不要把它当成防护措施**。

### fail2ban：自动封禁

```bash
apt install fail2ban

# /etc/fail2ban/jail.local
[sshd]
enabled = true
port    = ssh
filter  = sshd
logpath = /var/log/auth.log
maxretry = 3
findtime = 600
bantime  = 3600
```

5 次失败封 1 小时。

它的价值在于**减少日志量和资源消耗**，不是防住有备而来的攻击者——攻击者可以换 IP、用代理池。

但配合密钥认证，它能把噪音降到很低。

## 6.4 SSH 隧道：被忽视的风险

SSH 不只能登录，还能转发端口。这是运维常用的功能，也是攻击者常用的**持久化后门**。

### 三种转发

```bash
# ① 本地转发：把远端端口映射到本地
ssh -L 8080:internal-db:3306 user@bastion
# 访问 localhost:8080 等于访问 internal-db:3306

# ② 远程转发：把本地端口暴露到远端（危险）
ssh -R 2222:localhost:22 user@public-server
# 公网服务器的 2222 端口 = 你的机器 22 端口

# ③ 动态转发：SOCKS 代理
ssh -D 1080 user@bastion
```

第 ② 种是攻击者的最爱：**从内网机器主动连出去，把内网的 SSH 暴露到公网。** 这样即使防火墙禁止入站，攻击者也能进来。

### 怎么发现

```bash
# 看当前 sshd 的连接和转发
ss -tnp | grep sshd

# 看有没有异常的 ssh 进程（带 -R 参数）
ps aux | grep "ssh -R"

# 看 authorized_keys 里有没有可疑的 command 限制
cat ~/.ssh/authorized_keys
```

`authorized_keys` 的 `command=` 选项值得单独说。

它本来是个好功能：可以让某个公钥登录后**只能执行指定命令**，比如只允许跑一个备份脚本，不能开 shell。这是限制密钥用途的标准做法。

但它也能被反过来用——把命令设成一个交互式 shell，就成了一个「不需要密码、不受 `PasswordAuthentication` 影响」的入口。安全审计时，凡是看到 `authorized_keys` 里带 `command=` 的条目，都应该确认是不是自己人配的、配的是什么。

攻击者常用这个机制做后门：即使你改了密码、换了密钥，只要那一行还在，他就还能进来。

### 怎么防

```bash
# ① 关闭不需要的转发
# /etc/ssh/sshd_config
AllowTcpForwarding no
AllowStreamLocalForwarding no
# 如果确实需要本地转发，只允许本地
AllowTcpForwarding local

# ② 定期审计 authorized_keys
find / -name authorized_keys 2>/dev/null -exec ls -l {} \;
find / -name authorized_keys 2>/dev/null -exec cat {} \;
```

第 ② 条应该放进巡检脚本。攻击者加一个 key 只需要一行命令，而你可能几个月都不会看那个文件。

::: warn known_hosts 也会泄露信息
`~/.ssh/known_hosts` 记录了「这台机器连过哪些主机」。

攻击者拿到一台机器后，读 `known_hosts` 就知道内网有哪些机器、叫什么名字——这是一张现成的内网拓扑图。

所以：**known_hosts 的权限也应该是 600**，而且不要在里面留下明文的内网域名。
:::

## 6.5 SSH Agent 转发：方便与风险

```bash
ssh -A bastion
```

`-A` 开启 agent 转发：在跳板机上可以用你本地的私钥。这样不用把私钥复制到跳板机。

听起来很安全，实际上有风险：

**跳板机上的 root 可以借用你的 agent 登录任何你能登录的机器。**

```bash
# 在跳板机上（root 权限）
SSH_AUTH_SOCK=/tmp/ssh-xxxx/agent.1234 ssh deploy@prod-db
# 直接进去了，不需要你的私钥
```

所以：

```text
只在完全信任的跳板机上用 -A
生产环境的跳板机如果多人共用，不要用 -A
```

替代方案：在跳板机上放一把专用密钥，用 `command=` 和 `from=` 限制它只能跳特定机器。

## 6.6 服务端配置的完整模板

把前面的内容整合成一份可以直接用的配置：

```bash
# /etc/ssh/sshd_config

# ---------- 认证 ----------
PermitRootLogin no
PasswordAuthentication no
PubkeyAuthentication yes
PermitEmptyPasswords no
AuthenticationMethods publickey
MaxAuthTries 3
MaxSessions 4

# ---------- 访问控制 ----------
AllowGroups ssh-users
LoginGraceTime 30
ClientAliveInterval 300
ClientAliveCountMax 2

# ---------- 转发 ----------
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no

# ---------- 协议 ----------
Protocol 2
KexAlgorithms curve25519-sha256,curve25519-sha256@libssh.org
Ciphers chacha20-poly1305@openssh.com,aes256-gcm@openssh.com
MACs hmac-sha2-512-etm@openssh.com,hmac-sha2-256-etm@openssh.com
HostKeyAlgorithms ssh-ed25519,rsa-sha2-512

# ---------- 日志 ----------
LogLevel VERBOSE
SyslogFacility AUTH
```

`LogLevel VERBOSE` 会记录登录用的密钥指纹，这对审计很重要：

```text
Accepted publickey for deploy from 10.0.1.5 port 51234 ssh2: ED25519 SHA256:abc123...
```

有了指纹，你能知道「是哪把钥匙进来的」。

`AuthenticationMethods publickey` 表示只接受公钥，即使有人用其他方式绕过前面的配置也不行——这是最后一道保险。

## 6.7 验证清单

```bash
# 一条命令看所有关键配置的实际值
sshd -T | grep -Ei "permitrootlogin|passwordauth|permitempty|maxauthtries|allowtcpforwarding|x11forwarding|allowagentforwarding|logLevel"
```

期望输出：

```text
permitrootlogin no
passwordauthentication no
permitemptypasswords no
maxauthtries 3
allowtcpforwarding no
x11forwarding no
allowagentforwarding no
loglevel VERBOSE
```

**`sshd -T` 比看配置文件可靠**，因为它打印的是「实际生效的值」——包括被 `Include` 引入的、被 `Match` 覆盖的。

::: tip 一个常见的「配了没生效」
```bash
# /etc/ssh/sshd_config.d/50-cloud-init.conf
PasswordAuthentication yes
```

云厂商的镜像经常在 `sshd_config.d/` 里放一个文件，把密码认证又打开了。而 `sshd_config` 里的 `Include /etc/ssh/sshd_config.d/*.conf` 通常在文件开头——**后读的覆盖先读的**。

所以你在主配置里写 `PasswordAuthentication no`，被 `50-cloud-init.conf` 里的 `yes` 覆盖了。

用 `sshd -T` 一看就知道。
:::

## 小结

- 公网 SSH 每天被扫几千次，密码认证不可行
- 用 ed25519 密钥，必须设 passphrase，配合 ssh-agent
- 有条件用 FIDO2 硬件密钥，私钥不可导出
- 改端口不是安全措施，只能减少噪音
- `ssh -R` 是常见的持久化后门，用 `AllowTcpForwarding no` 关掉
- 定期审计 `authorized_keys`，攻击者加 key 只要一行命令
- `ssh -A` 在共用跳板机上有风险，跳板机 root 能借用你的 agent
- 用 `sshd -T` 看实际生效值，别看配置文件

下一章讲一个「配了但经常没生效」的机制：**SELinux。**
