<!-- part: 第二部分　主机与网络：基线、通道与边界 -->
# 第 5 章　Linux 基线：那些「配了但没生效」的加固项

主机加固是所有安全的起点。但这一章不打算给你一份 CIS Benchmark 的复制粘贴——那种清单有 300 多项，照着做完你也不知道哪几项真的重要。

这一章讲三件事：**哪几项收益最高、为什么很多加固配了没生效、以及怎么验证它真的生效了。**

## 5.1 加固的优先级：先做这六项

按「被利用的频率 × 修复成本」排序，前六项覆盖了绝大部分主机入侵场景。

| 优先级 | 项目 | 挡什么 | 成本 |
|---|---|---|---|
| 1 | 关闭不需要的服务与端口 | 扫描器入口 | 低 |
| 2 | SSH 加固（禁 root、禁密码） | 暴力破解、横向移动 | 低 |
| 3 | 最小权限账号 | 提权、误操作 | 中 |
| 4 | 文件权限（敏感文件 600） | 凭证泄露 | 低 |
| 5 | 内核参数（ASLR、SYN cookies） | 内存攻击、SYN flood | 低 |
| 6 | 审计日志（auditd） | 事后无法追溯 | 中 |

后面那些（比如「禁用 USB 存储」「设置屏保」）在服务器场景下收益很低，别把时间花在那里。

## 5.2 第一项：你到底开了多少端口

最常见的入侵入口不是漏洞，是**一个忘了关的服务**。

```bash
# 看监听中的端口（-l 监听，-n 数字，-t TCP，-u UDP，-p 进程）
ss -lntup

# 输出示例
Netid State  Local Address:Port   Process
tcp   LISTEN 0.0.0.0:22            sshd
tcp   LISTEN 0.0.0.0:6379          redis-server     ← 危险
tcp   LISTEN 127.0.0.1:3306        mysqld           ← 安全
tcp   LISTEN 0.0.0.0:9200          java             ← 危险
```

判断标准很简单：**`0.0.0.0` 或 `::` 表示监听所有网卡，`127.0.0.1` 表示只监听本机。**

`0.0.0.0:6379` 的 Redis 如果没密码，任何人扫到就能写文件、拿 shell。这是过去五年最经典的入侵方式之一。

### 改监听地址比关防火墙更彻底

很多人第一反应是「用防火墙挡住」。但防火墙规则会配错、会被临时放开、会在迁移时忘带。

更彻底的做法是**让服务根本不监听外部网卡**：

```bash
# Redis：只监听本机
# /etc/redis/redis.conf
bind 127.0.0.1 ::1
protected-mode yes

# MySQL：只监听本机
# /etc/mysql/mysql.conf.d/mysqld.cnf
bind-address = 127.0.0.1
```

改完之后即使防火墙全开，外部也连不上——因为服务根本没在那个地址上监听。

::: tip 一个检查习惯
每次装完一个中间件，先跑一次 `ss -lntup`，看它监听了什么。

如果它监听了 `0.0.0.0` 而你不知道为什么，那就是一个待确认的风险。

大部分中间件的默认配置是「方便你从任何地方连」，这在开发机上是优点，在生产机上是灾难。
:::

## 5.3 第二项：SSH 加固

SSH 是运维的生命线，也是攻击者的首选目标——因为它是唯一一个「必须对外开放且能执行命令」的服务。

### 六条必改配置

```bash
# /etc/ssh/sshd_config

# ① 禁止 root 直接登录（先用普通用户登录再 sudo）
PermitRootLogin no

# ② 禁止密码登录，只用密钥
PasswordAuthentication no
PubkeyAuthentication yes

# ③ 限制可登录用户
AllowUsers deploy ops
# 或按组：AllowGroups ssh-users

# ④ 关闭空密码
PermitEmptyPasswords no

# ⑤ 限制认证尝试次数（默认 6 次太多）
MaxAuthTries 3
MaxSessions 4

# ⑥ 缩短登录超时
LoginGraceTime 30
ClientAliveInterval 300
ClientAliveCountMax 2
```

改完必须做一件事：**先确认新配置能登录，再断开当前连接。**

```bash
# 语法检查
sshd -t

# 用新配置开一个测试端口，验证能登录
/usr/sbin/sshd -p 2222 -o "PermitRootLogin no" -o "PasswordAuthentication no"
# 另开一个终端：ssh -p 2222 deploy@host
# 能登录了再改正式配置并 reload
```

::: warn 把自己锁在门外的经典操作
```bash
# 直接改配置然后重启
vim /etc/ssh/sshd_config     # 改错了
systemctl restart sshd       # 连接断了
# 然后发现 key 没配对，密码也禁了，进不去了
```

正确顺序永远是：

```text
① 改配置
② sshd -t 检查语法
③ 在另一个终端用新配置测试登录
④ 确认能登录
⑤ 才 reload 正式服务
```

reload 而不是 restart：reload 不会断开已有连接，restart 会。
:::

### 密钥的安全细节

```bash
# 生成密钥：优先 ed25519（比 RSA 短且快）
ssh-keygen -t ed25519 -a 100 -C "deploy@prod"

# 如果必须用 RSA，至少 3072 位
ssh-keygen -t rsa -b 4096
```

`-a 100` 是 KDF 轮数，让私钥文件本身加密更强（防止私钥文件被偷后暴力破解口令）。

`authorized_keys` 的权限必须是 `600`，否则 sshd 会拒绝使用：

```bash
chmod 700 ~/.ssh
chmod 600 ~/.ssh/authorized_keys
```

如果权限不对，日志里会有：

```text
Authentication refused: bad ownership or modes for file /home/deploy/.ssh/authorized_keys
```

### 限制来源 IP

如果运维有固定出口 IP，直接在 SSH 层限制：

```bash
# /etc/ssh/sshd_config
Match Address 10.0.0.0/8,203.0.113.0/24
    PasswordAuthentication yes
Match all
    PasswordAuthentication no
```

或者在防火墙层限制（第 8 章）。

## 5.4 第三项：账号与权限

### 查有没有多余的账号

```bash
# UID 为 0 的账号（除了 root 都是后门）
awk -F: '$3==0 {print $1}' /etc/passwd

# 能登录 shell 的账号
awk -F: '$7 !~ /(nologin|false)$/ {print $1, $7}' /etc/passwd

# 空密码账号
awk -F: '$2=="" {print $1}' /etc/shadow
```

第一条最值得定期跑。攻击者拿到 root 后常见操作之一就是加一个 UID 为 0 的隐藏账号：

```text
support:x:0:0::/root:/bin/bash
```

`awk -F: '$3==0'` 一秒钟就能发现它。

### sudo 的粒度

```bash
# 错误：给全权限
deploy ALL=(ALL) NOPASSWD: ALL

# 正确：只给需要的命令
deploy ALL=(root) NOPASSWD: /bin/systemctl restart app, /usr/bin/journalctl -u app
```

`NOPASSWD` 要不要开？看场景。

- 自动化脚本需要 → 开，但只给具体命令
- 人工操作 → 不开，强制输密码（多一道确认）

如果一定要开，至少限制命令列表，并且**不要给 `vim`、`less`、`find` 这类能逃逸到 shell 的命令**：

```text
sudo vim /etc/passwd     # 在 vim 里 :!bash 就拿到 root shell
sudo less /var/log/x     # 在 less 里 !bash 同样
sudo find / -exec bash \; # 直接执行
```

这叫 **GTFOBins**（Get The Fuck Out Bins）——一个整理了「哪些程序能逃逸到 shell」的清单。给 sudo 权限前应该查一遍。

### 共享账号：审计的敌人

```text
root / app / admin / ops
```

如果日志里全是这些名字，出了事你查不出是谁。第 3 章讲过，这里再强调一次：**消灭共享账号是审计的前提。**

## 5.5 第四项：文件权限

### 敏感文件清单

```bash
# 全局可写的目录（除了 /tmp /var/tmp）
find / -xdev -type d -perm -0002 ! -path "/tmp/*" ! -path "/var/tmp/*" 2>/dev/null

# 全局可写的文件
find / -xdev -type f -perm -0002 2>/dev/null

# 没有属主的文件（可能被删除后残留）
find / -xdev -nouser -o -xdev -nogroup 2>/dev/null | head
```

### 几个必查的文件

```bash
# SSH 私钥不能是 644
ls -l ~/.ssh/id_*

# 配置文件里的密码
grep -rn "password\|passwd\|secret\|token" /etc/ --include="*.conf" 2>/dev/null | head

# 历史命令里可能有明文密码
cat ~/.bash_history | grep -i "pass\|token" | head
```

最后一条经常被忽略。很多人习惯 `mysql -u root -pMyPassword`，这条命令就躺在 `.bash_history` 里。

### umask

新建文件的默认权限由 umask 决定。默认 `022` 意味着新文件是 `644`（所有人可读）。

对存密钥的目录，应该设 `027` 或 `077`：

```bash
# /etc/profile 或用户的 ~/.bashrc
umask 027    # 新文件 640，新目录 750
```

## 5.6 第五项：内核参数

`sysctl` 里有一批和安全相关的参数。挑几个收益高的：

```bash
# /etc/sysctl.d/99-security.conf

# ① 开启 ASLR（地址空间随机化），防内存攻击
kernel.randomize_va_space = 2

# ② 防 SYN flood
net.ipv4.tcp_syncookies = 1
net.ipv4.tcp_max_syn_backlog = 4096

# ③ 禁止 ICMP 重定向（防路由劫持）
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0

# ④ 禁止源路由
net.ipv4.conf.all.accept_source_route = 0

# ⑤ 记录伪造的包（用于排查）
net.ipv4.conf.all.log_martians = 1

# ⑥ 禁止 SUID 提权的核心转储泄露
fs.suid_dumpable = 0

# ⑦ 限制 dmesg（防止内核地址泄露给普通用户）
kernel.dmesg_restrict = 1

# ⑧ 限制 ptrace（防止进程注入）
kernel.yama.ptrace_scope = 1
```

应用：

```bash
sysctl -p /etc/sysctl.d/99-security.conf
```

### 第 ⑦ ⑧ 项值得展开

`kernel.dmesg_restrict = 1` 和 `kernel.yama.ptrace_scope = 1` 是近几年新增的高价值项：

- **dmesg 泄露内核地址**：很多内核提权漏洞需要知道内核符号地址，`dmesg` 会打印这些地址
- **ptrace 允许进程注入**：同用户的进程可以 attach 到你的进程，读内存、改执行流。开了 `ptrace_scope=1` 之后只能 attach 子进程

这两项对正常业务几乎无影响，但对攻击者增加了实质难度。

## 5.7 第六项：审计日志

`auditd` 能记录「谁在什么时候对哪个文件做了什么」。

```bash
# 安装
apt install auditd    # Debian/Ubuntu
yum install audit     # RHEL/CentOS
```

最小可用的规则集：

```bash
# /etc/audit/rules.d/security.rules

# 监控关键文件的修改
-w /etc/passwd -p wa -k identity
-w /etc/shadow -p wa -k identity
-w /etc/sudoers -p wa -k privilege
-w /etc/ssh/sshd_config -p wa -k sshd

# 监控权限提升
-a always,exit -F arch=b64 -S execve -F euid=0 -F auid>=1000 -k root_cmd

# 监控删除操作
-a always,exit -F arch=b64 -S unlink,unlinkat,rename -F auid>=1000 -k delete

# 监控网络连接（可选，量大）
# -a always,exit -F arch=b64 -S connect -k network
```

`-k` 是标签，方便查询：

```bash
ausearch -k identity -ts today
ausearch -k root_cmd -ts recent | tail -20
```

::: warn auditd 的坑：日志会被刷掉
auditd 默认日志在 `/var/log/audit/audit.log`，如果磁盘满了会停止记录（或覆盖）。

生产环境必须：

```bash
# ① 日志外发到 SIEM 或日志平台
# ② 设置磁盘告警
# ③ 配置 logrotate 但不要删太快
# ④ 加 -e 2 让规则不可修改（需要重启才能改）
```

最后一条 `-e 2` 很重要：攻击者拿到 root 后第一件事往往是 `auditctl -D` 清空规则。设了 `-e 2` 之后规则被锁定，必须重启才能改——而重启会留下痕迹。
:::

## 5.8 怎么验证「真的生效了」

这是本章最重要的一节。**加固最常见的失败不是「没配」，而是「以为配了」。**

写一个检查脚本，每条加固项都对应一个断言：

```python
import subprocess, os, stat

def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
    return ok

results = []

# 1. root 不能直接登录
out = subprocess.run(["sshd", "-T"], capture_output=True, text=True).stdout
results.append(check("PermitRootLogin no", "permitrootlogin no" in out.lower()))

# 2. 密码登录关闭
results.append(check("PasswordAuthentication no",
                     "passwordauthentication no" in out.lower()))

# 3. 没有 UID 0 的多余账号
uid0 = subprocess.run(["awk", "-F:", "$3==0 {print $1}", "/etc/passwd"],
                      capture_output=True, text=True).stdout.split()
results.append(check("只有一个 UID 0 账号", uid0 == ["root"], str(uid0)))

# 4. ASLR 开启
aslr = open("/proc/sys/kernel/randomize_va_space").read().strip()
results.append(check("ASLR=2", aslr == "2", aslr))

# 5. shadow 权限
mode = oct(os.stat("/etc/shadow").st_mode)[-3:]
results.append(check("/etc/shadow 权限 <= 640", mode in ("640", "600", "000"), mode))

print(f"\n{sum(results)}/{len(results)} 通过")
```

这个脚本的价值不在于跑一次，而在于**放进 CI 或定时任务，每天跑一遍**。配置会漂移——有人为了排查问题临时改了 SSH 配置，忘了改回来。

## 小结

- 优先级：关端口 > SSH 加固 > 账号权限 > 文件权限 > 内核参数 > 审计
- `ss -lntup` 看监听地址，`0.0.0.0` 是危险信号
- 改监听地址比加防火墙更彻底
- SSH 改配置的顺序：改 → 检查语法 → 另开终端测 → reload
- `awk -F: '$3==0'` 查隐藏 root 账号，一秒见效
- sudo 不要给能逃逸到 shell 的命令（GTFOBins）
- 内核参数里 `dmesg_restrict` 和 `ptrace_scope` 性价比最高
- 加固要写断言脚本，每天跑，防止配置漂移

下一章单独讲 SSH——因为它值得一整章。
