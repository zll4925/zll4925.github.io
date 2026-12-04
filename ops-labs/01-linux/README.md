# 实验 1 · Linux 排查基本功

对应《IT 运维入门到实战》第 1、3、30 章。

**目标**：不是背命令，而是形成"先看什么、再看什么"的肌肉记忆。

---

## 四个脚本

| 脚本 | 什么时候用 | 关键点 |
|---|---|---|
| `check.sh` | 接手一台陌生机器 / 每天早上的巡检 | 9 个区块，任何一项标红就先处理它 |
| `net.sh` | "网站打不开" | 四步定位：DNS → 路由 → 端口 → 应用层 |
| `disk.sh` | "磁盘满了" | 分区 → inode → 已删除未释放 → 大目录 → 大文件 |
| `port.sh` | "端口被占了 / 外部连不上" | 重点看监听地址是 `0.0.0.0` 还是 `127.0.0.1` |

```bash
bash 01-linux/check.sh
bash 01-linux/net.sh www.baidu.com 443
bash 01-linux/disk.sh /var
bash 01-linux/port.sh 22
```

---

## 三个必做的练习（自己制造故障，再修好）

### 练习 A：load 高但 CPU 闲

```bash
# 制造：4 个进程疯狂写磁盘
for i in 1 2 3 4; do
  dd if=/dev/zero of=/tmp/io-test-$i bs=1M count=3000 oflag=direct &
done
# 观察：load 会升到 4 以上，但 top 里 %Cpu 的 idle 还很高、wa 很高
bash 01-linux/check.sh | grep -A2 "负载"
# 清理
kill %1 %2 %3 %4 2>/dev/null; rm -f /tmp/io-test-*
```

**你要能说出**：load average 统计的是"运行中 + 不可中断睡眠"的进程数，
磁盘 IO 阻塞的进程算在不可中断睡眠里，所以 IO 慢会推高 load，但不消耗 CPU。
→ **load 高先看 `wa`，`wa` 高就是磁盘/存储的问题。**

---

### 练习 B：磁盘满了，但 du 对不上 df

```bash
# 制造：打开一个大文件后删掉它（句柄还在）
dd if=/dev/zero of=/tmp/bigfile bs=1M count=500
exec 3>/tmp/bigfile
rm /tmp/bigfile          # df 不减，du 找不到
df -h /tmp; du -sh /tmp  # 对比这两个数
bash 01-linux/disk.sh /tmp   # 第 3 节会把它找出来
exec 3>&-                # 关闭句柄，空间立刻释放
```

**你要能说出**：Linux 的文件是"引用计数"的，删名字只是减一个引用，
进程还握着 fd 就不算真正删除。这是 `df` 和 `du` 不一致的头号原因，
第二号原因是挂载点被覆盖（`mount --bind` 到了非空目录）。

---

### 练习 C：服务只听 127.0.0.1

```bash
# 制造：一个只听本机的 HTTP 服务
python3 -m http.server 8888 --bind 127.0.0.1 &
bash 01-linux/port.sh 8888       # 第 2 节会明确告诉你"只听本机"
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8888   # 200
# 从另一台机器访问你的 IP:8888 会失败
kill %1
```

**你要能说出**：`0.0.0.0` 表示"所有网卡"，`127.0.0.1` 表示"只有本机回环"。
Nginx、MySQL、Redis 默认都可能只听本机，这是"部署完外部访问不了"的第一嫌疑人。

---

## 命令速记

```bash
# 看负载与 CPU
uptime; top -bn1 | head -12; vmstat 1 5

# 看内存（MemAvailable 才是真的可用）
free -h; cat /proc/meminfo | head -5

# 看磁盘（-x 不跨文件系统）
df -hT; df -i; du -xhd1 / | sort -rh | head

# 看进程（按内存排、看线程）
ps aux --sort=-%mem | head; top -H -p <pid>

# 看端口与连接
ss -lntp; ss -s; ss -tn state established | head

# 看日志（journal 优先，比翻文件快）
journalctl -u nginx --since "10 min ago" -p err
journalctl -k | grep -i -E "oom|kill"

# 看开机启动与定时任务
systemctl list-units --type=service --state=running
crontab -l; ls /etc/cron.d/
```

---

## 常见报错

| 现象 | 原因 | 处理 |
|---|---|---|
| `bash: bc: command not found` | 缺计算工具 | `apt install bc`，或脚本里改用 awk |
| `ss: command not found` | 精简镜像 | `apt install iproute2` |
| `check.sh` 里中文变乱码 | 终端不是 UTF-8 | `export LANG=C.UTF-8` |
| `Permission denied` 读 /var/log | 普通用户 | `sudo`，或把用户加入 `adm` 组 |
