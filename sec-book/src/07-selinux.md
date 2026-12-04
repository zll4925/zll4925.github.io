# 第 7 章　SELinux：那个所有人都在关掉的东西

如果你问十个运维「SELinux 怎么配」，大概有七个会说「`setenforce 0`」。

这是最典型的**安全措施被当成障碍**的例子。SELinux 确实会让「本来能跑的东西跑不起来」，但那些「本来能跑」的东西里，有一部分正是攻击者在用的。

这一章讲清楚：它到底在挡什么、为什么总是挡住你、以及怎么在不关掉它的前提下把事做完。

## 7.1 它解决的是 DAC 解决不了的问题

传统 Linux 权限叫 **DAC**（Discretionary Access Control，自主访问控制）：文件的属主决定谁能访问。

DAC 的问题是**权限太粗**：

```text
nginx 进程以 nginx 用户运行
nginx 用户对 /var/www 有读写权限
→ nginx 进程能读写 /var/www 下任何文件
→ 如果 nginx 被攻破（比如上传漏洞），攻击者能改任意页面
```

DAC 无法表达「这个进程只能读这个目录下的 HTML，不能碰配置文件」。

**MAC**（Mandatory Access Control，强制访问控制）解决这个：由系统策略决定「哪个进程能访问哪个资源」，**不受属主意志影响**。

SELinux 就是 Linux 上的 MAC 实现。

```text
DAC：你是 root，所以你能删任何文件
MAC：即使你是 root，SELinux 策略不允许，你就是不能
```

最后这句话是 SELinux 最大的价值：**它能限制 root。**

很多容器逃逸、提权漏洞的最终目标是拿到 root。拿到 root 之后，DAC 就失效了。但如果 SELinux 在 enforcing 模式，root 仍然受策略约束——攻击者还得再突破一层。

## 7.2 三种模式

```bash
getenforce
# Enforcing     强制执行策略，违规操作被拒绝并记录
# Permissive    只记录不阻止，用于调试
# Disabled      完全关闭，需要重启
```

运行时切换（不重启）：

```bash
setenforce 0    # 切到 Permissive
setenforce 1    # 切回 Enforcing
```

永久配置在 `/etc/selinux/config`：

```bash
SELINUX=enforcing
SELINUXTYPE=targeted
```

::: warn 为什么不能长期停在 Permissive
Permissive 看起来「既能跑又没风险」，实际上它是**最危险的配置**：

- 策略违规只写日志，不阻止——你失去了防护
- 日志量巨大，很快就会被忽略
- 团队会形成「反正 Permissive 也能跑」的习惯

它只应该作为**调试的临时状态**，用 `ausearch` 看完拒绝记录后立刻切回 Enforcing。
:::

## 7.3 核心概念：标签，不是路径

SELinux 的判断依据不是文件路径，而是**安全上下文**（security context），也就是标签。

```bash
ls -Z /var/www/html/index.html
# -rw-r--r--. root root system_u:object_r:httpd_sys_content_t:s0
#                        └──────┬──────┘ └──────────┬──────────┘
#                            用户             类型（最关键）
```

进程也有标签：

```bash
ps -eZ | grep nginx
# system_u:system_r:httpd_t:s0  nginx
#                  └──┬───┘
#                   域（domain）
```

策略规则的本质是：**「`httpd_t` 这个域，能不能访问 `httpd_sys_content_t` 这个类型」。**

```text
allow httpd_t httpd_sys_content_t : file { read getattr open };
```

这条规则说：httpd 进程可以读标记为 `httpd_sys_content_t` 的文件。

**跟文件在哪个目录、属主是谁、权限是 644 还是 777 都无关。**

这就是为什么「`chmod 777` 还是不行」——权限位是 DAC，SELinux 根本不看它。

## 7.4 最常见的场景：改了网站根目录

这是 SELinux 新手遇到的第一个坑。

```bash
# 把网站文件放到 /data/www
cp -r /var/www/html/* /data/www/
# 改 nginx 配置指向 /data/www
systemctl reload nginx

# 访问 → 403 Forbidden
```

查日志：

```bash
tail /var/log/audit/audit.log | grep denied
```

```text
type=AVC msg=audit(1701234567.123:456): avc:  denied  { read } for
  pid=1234 comm="nginx" name="index.html" dev="sda1" ino=12345
  scontext=system_u:system_r:httpd_t:s0
  tcontext=unconfined_u:object_r:default_t:s0
  tclass=file permissive=0
```

关键在 `tcontext`：文件被标记成了 `default_t`，而 nginx 只能读 `httpd_sys_content_t`。

修法：

```bash
# 给目录打上正确的标签
semanage fcontext -a -t httpd_sys_content_t "/data/www(/.*)?"
restorecon -Rv /data/www
```

`restorecon` 才是真正打标签的命令。`semanage fcontext` 只是**登记规则**——告诉系统「以后这个路径应该是什么标签」。

::: tip 为什么要有 semanage 这一层
因为 `restorecon` 是根据 `/etc/selinux/targeted/contexts/files/file_contexts` 这个文件来打标签的。

直接 `chcon` 也能改标签，但**重启或 `restorecon` 之后会被还原**——因为规则文件里没有记录。

```bash
chcon -t httpd_sys_content_t /data/www/index.html   # 临时，会被还原
semanage fcontext -a -t httpd_sys_content_t "/data/www(/.*)?"  # 永久
restorecon -Rv /data/www                            # 应用
```

生产环境永远用第二种。
:::

## 7.5 端口：另一个常被忽略的维度

SELinux 不只管文件，也管网络端口。

```bash
# 让 nginx 监听 8080
# 改配置 → 重启 → 报错 bind() to 0.0.0.0:8080 failed (13: Permission denied)
```

原因：`httpd_t` 默认只被允许监听特定端口（80、443、8008、8080 等，具体看策略）。

查哪些端口被允许：

```bash
semanage port -l | grep http_port_t
```

```text
http_port_t  tcp  80, 81, 443, 488, 8008, 8009, 8443, 9000
```

如果要用 8081：

```bash
semanage port -a -t http_port_t -p tcp 8081
```

或者先确认这个端口没被别的类型占用：

```bash
semanage port -l | grep 8081
```

如果已经被占用（比如属于 `ssh_port_t`），需要先删掉再添加：

```bash
semanage port -d -t ssh_port_t -p tcp 8081
semanage port -a -t http_port_t -p tcp 8081
```

## 7.6 布尔值：不用改策略的开关

有些行为策略作者做成了开关，叫 boolean：

```bash
# 查看所有
getsebool -a | grep httpd

# 看某个的具体含义
semanage boolean -l | grep httpd_can_network_connect
```

```text
httpd_can_network_connect  (off, off)  Allow httpd to can network connect
```

这是最常遇到的一个：**nginx 做反向代理时连不上后端。**

```bash
# 现象
curl localhost:8080 → 502
error.log: connect() failed (13: Permission denied) while connecting to upstream
```

原因：`httpd_t` 默认不允许主动发起网络连接。

```bash
setsebool -P httpd_can_network_connect on
```

`-P` 是持久化，不加的话重启失效。

其他常用的：

```bash
# 允许连数据库
setsebool -P httpd_can_network_connect_db on

# 允许访问用户家目录
setsebool -P httpd_enable_homedirs on

# 允许执行 CGI
setsebool -P httpd_enable_cgi on
```

**遇到「网络不通但防火墙没问题」时，先查 boolean。**

## 7.7 排障的标准流程

SELinux 挡了东西，按这四步走：

```text
① 确认是 SELinux 挡的
② 看具体拒绝了什么
③ 判断是「标签错了」还是「策略不允许」
④ 用最小改动修复
```

### ① 确认

```bash
# 临时切 Permissive，如果问题消失，就是 SELinux
setenforce 0
# 测试
setenforce 1     # 记得切回来
```

### ② 看拒绝记录

```bash
# 最近的 AVC 拒绝
ausearch -m avc -ts recent

# 或者直接看 audit.log
grep "avc:  denied" /var/log/audit/audit.log | tail -20

# 用 sealert 做人类可读的解释（需要 setroubleshoot 包）
sealert -a /var/log/audit/audit.log
```

`sealert` 的输出会直接告诉你「怎么修」，比读 AVC 原文省事得多。

### ③ 判断

看 `tcontext`：

| tcontext | 含义 | 修法 |
|---|---|---|
| `default_t` | 文件没打标签 | `semanage fcontext` + `restorecon` |
| `user_home_t` | 文件在用户家目录 | 移到标准目录，或改标签 |
| `var_t` | 在 /var 下但类型不对 | 用 `semanage fcontext` |
| 类型正确但仍拒绝 | 策略不允许 | 加 boolean 或写自定义策略 |

### ④ 修复：优先级从高到低

```text
1. 改配置（把文件放到标准位置）     ← 最推荐
2. 改标签（semanage fcontext）      ← 次选
3. 开 boolean                       ← 功能开关
4. 写自定义策略（audit2allow）      ← 最后手段
```

::: warn audit2allow 是个陷阱
```bash
ausearch -m avc -ts recent | audit2allow -M mypol
semodule -i mypol.pp
```

这两行能「一键解决」所有 SELinux 问题。它做的事是：**把所有被拒绝的操作，全部变成允许。**

这意味着你刚刚把 SELinux 对这个服务的保护**全部关掉了**，只是形式上还在 Enforcing。

正确用法是**读它生成的规则，判断每一条是否真的必要**：

```bash
ausearch -m avc -ts recent | audit2allow
```

输出会告诉你「为了让这个操作通过，需要允许什么」。如果看到 `allow httpd_t shadow_t:file read`——那是让 web 服务读密码文件，绝对不该允许，说明你的配置本身有问题。
:::

## 7.8 AppArmor：另一个选择

Ubuntu 默认用 AppArmor 而不是 SELinux。两者目标相同，实现不同：

| | SELinux | AppArmor |
|---|---|---|
| 模型 | 类型强制（标签） | 路径为基础 |
| 粒度 | 细，能到单个文件 | 粗，按路径 |
| 学习曲线 | 陡 | 缓 |
| 生态 | RHEL/CentOS 系 | Ubuntu/SUSE |
| 默认状态 | targeted（只约束部分服务） | 约束部分服务 |

AppArmor 的配置直观得多：

```bash
# /etc/apparmor.d/usr.sbin.nginx
/usr/sbin/nginx {
  #include <abstractions/base>
  /etc/nginx/** r,
  /var/www/** r,
  /var/log/nginx/** w,
  deny /etc/shadow r,
}
```

```bash
aa-status              # 看状态
aa-complain nginx      # 切到只记录
aa-enforce nginx       # 切回强制
```

如果新系统选型，Ubuntu 上用 AppArmor 成本更低。核心思想是一样的：**限制进程能访问什么，而不是限制用户。**

## 7.9 容器里的 SELinux

如果宿主机开了 SELinux，容器默认会继承一套约束。这会导致挂载卷访问失败：

```bash
docker run -v /data:/data nginx
# 容器里读 /data 报 Permission denied
```

原因：宿主机的 `/data` 标签是 `default_t`，容器的进程域访问不了。

修法：

```bash
# 方案一：给挂载加 SELinux 标签（:z 表示共享，:Z 表示私有）
docker run -v /data:/data:z nginx

# 方案二：给宿主机目录打 container_file_t 标签
semanage fcontext -a -t container_file_t "/data(/.*)?"
restorecon -Rv /data
```

`:z` 和 `:Z` 的区别：

```text
:z  多个容器共享，标签为 system_u:object_r:container_file_t:s0:c1,c2
:Z  只给一个容器用，标签带唯一 MCS 类别
```

K8s 里对应的字段是 `seLinuxOptions`，第 17 章会讲。

## 小结

- SELinux 是 MAC，能限制 root；DAC 只能限制普通用户
- 三种模式，Permissive 只能临时用
- 判断依据是标签不是路径，`chmod 777` 对它无效
- 改目录用 `semanage fcontext` + `restorecon`，别用 `chcon`
- 端口要 `semanage port -a`
- 网络不通先查 `httpd_can_network_connect` 这类 boolean
- `audit2allow` 会一键关掉所有保护，用之前先读规则
- 容器挂载加 `:z` / `:Z`

下一章讲网络边界：**防火墙怎么配才不会形同虚设。**
