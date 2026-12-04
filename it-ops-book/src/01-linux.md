<!-- part: 第一部分 · 地基 -->
# 第 1 章　Linux:运维的主战场

想象你搬进一栋没有电梯按钮、没有门牌号的大楼。你不知道有几层、哪扇门通哪里,只能靠一张纸条上的"暗号"进出。这张纸条,就是命令行。

Linux 就是这栋楼。它没有桌面、没有鼠标,但**它跑着全世界 90% 以上的服务器**——你手机里的 App、你刷的短视频、银行转账的后台,几乎都睡在 Linux 上。原因很简单:免费、稳定、省资源、能远程操作。运维如果不熟 Linux,就像医生不会拿手术刀。

## 先记住这张地图

Linux 的一切都挂在 `/` 下面,一切皆文件(连硬盘、网卡都是文件)。

| 路径 | 放什么 | 你什么时候会去 |
|---|---|---|
| `/etc` | 所有配置文件 | 改 Nginx、SSH、DNS 配置 |
| `/var/log` | 日志 | 排查故障必看 |
| `/var/lib` | 应用数据 | 数据库文件常在这 |
| `/home` | 普通用户的家 | 放脚本、放密钥 |
| `/root` | root 的家 | 切到 root 后就在这 |
| `/usr/bin` | 命令本体 | 找 `nginx` 装哪了 |
| `/opt` | 第三方软件 | 手装的软件常放这 |
| `/tmp` | 临时文件 | 重启会清空,**别放重要东西** |
| `/proc` | 内核的"体检报告" | `cat /proc/cpuinfo` 看 CPU |

::: tip 一句话记住
配置在 `/etc`,日志在 `/var/log`,数据在 `/var/lib`。这三个目录记死了,排查问题就能找到东西。
:::

## 二十个命令,覆盖 80% 的日常工作

不用背手册,先把这些练成肌肉记忆:

**① 我在哪、有什么**

```bash
pwd                 # 我现在在哪个目录
ls -lh              # 列出文件,带大小(human 可读)
cd /etc/nginx       # 进目录; cd - 回上一次; cd ~ 回家
cat file.conf       # 一次性看完(小文件)
less file.conf      # 分页看(大文件),按 / 搜索,q 退出
tail -f app.log     # 实时滚动看日志(最常用,按 Ctrl+C 停)
```

**② 找东西**

```bash
grep -n "error" app.log            # 在文件里搜关键字,带行号
grep -rn "listen" /etc/nginx/      # 递归搜整个目录
find /var/log -name "*.log" -mtime +7   # 找 7 天前修改的日志
which nginx                        # 命令装在哪
```

**③ 权限:运维最容易翻车的地方**

```bash
ls -l /etc/passwd
# -rw-r--r-- 1 root root 2841 Dec 2 10:00 /etc/passwd
#  │└┬┘└┬┘└┬┘   │    │
#  │ │  │  └── 其他人:只读(r--)
#  │ │  └───── 同组人:只读(r--)
#  │ └──────── 所有者:读写(rw-)
#  └────────── 文件类型: - 普通文件, d 目录, l 链接
```

权限只有三个字母:**r 读(4)、w 写(2)、x 执行(1)**。加起来就是数字:`rwx` = 7,`rw-` = 6,`r-x` = 5。所以 `chmod 644` 就是"自己能改,别人只能看",`chmod 755` 是"自己能改,别人能看能进"。

```bash
chmod 644 index.html        # 常用:网页、配置文件
chmod 755 start.sh          # 常用:目录、可执行脚本
chown -R www:www /data/site # 把属主改成 www 用户(网站目录标准操作)
```

> **千万不要 `chmod -R 777`。** 这是新手最经典的自残行为:它等于把家门钥匙插在门上,还贴了张纸说"随便进"。安全问题我们第 24 章专门讲。

**④ 进程:谁在吃我的 CPU**

```bash
ps -ef | grep nginx     # 看某个程序的进程
top                     # 实时看资源占用(按 P 按 CPU 排,按 M 按内存排)
free -h                 # 看内存
df -h                   # 看磁盘(满了会导致各种诡异故障)
du -sh /var/log/*       # 看谁占空间大
kill -9 12345           # 强杀进程 12345(先试 kill -15 优雅退出)
```

**⑤ 服务:开机自启与重启**

现在主流 Linux 都用 systemd 管服务,记住这四条就够:

```bash
systemctl status nginx     # 看状态(挂了会红字,先看这个)
systemctl restart nginx    # 重启
systemctl enable nginx     # 开机自启
journalctl -u nginx -n 100 --no-pager   # 看这个服务最近 100 行日志
```

**⑥ 装软件**

```bash
# Ubuntu / Debian
apt update && apt install -y nginx
# CentOS / Rocky / 麒麟
yum install -y nginx        # 或 dnf install -y nginx
```

## 一个真实的"运维一天"

早上 9 点,监控告警:某台机器磁盘 92%。

```bash
ssh ops@10.0.1.23                  # 登上去
df -h                              # 确认:/ 分区只剩 8%
du -sh /var/log/* | sort -h        # 排序找大户
# 发现 /var/log/nginx/access.log 有 30G
ls -lh /var/log/nginx/           # 看一眼时间
# access.log 已经好几个月没切割了
gzip access.log                  # 先压缩(从 30G 变 1.5G)
kill -USR1 $(cat /run/nginx.pid) # 通知 Nginx 重开日志文件
```

十分钟解决,业务无感。但真正该做的是:**配 logrotate 做日志轮转**,让它以后自动切割——这才是运维的思维,不是"救完就算",而是"让它别再犯"。

::: warn 新手三大自残操作
1. `rm -rf /` 或 `rm -rf *`——敲之前一定 `pwd` 确认目录,重要操作先 `mv` 到备份目录。
2. 全程用 root 干活——应该用普通用户 + `sudo`,误操作的杀伤力会小很多。
3. 改配置不备份——`cp nginx.conf nginx.conf.bak.20261202` 只要一秒,能救命。
:::

::: do 动手试试
1. 建一个用户 `useradd -m dev1`,给他设密码,用 `su - dev1` 切过去看看他的家目录。
2. 在 `/tmp` 建个脚本 `hello.sh`,输出当前时间,用 `chmod +x` 加执行权限后运行它。
3. 用 `top` 找到最吃 CPU 的进程,用 `kill` 干掉它(可以自己起一个 `yes > /dev/null` 来试)。
:::
