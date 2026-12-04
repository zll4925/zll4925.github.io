<!-- part: 一、地基 -->
# 第 3 章　故障注入手段全景

> 这一章把“能注入哪些故障”列成一张表，每种都给出**不依赖任何平台的原生命令**。理解了这些，换任何平台都只是配置问题；不理解这些，用平台也只是照着别人抄。

## 3.1 故障类型全景图

```text
┌─────────────────────────────────────────────────────────────────┐
│  资源层                          │  应用层                        │
│                                  │                               │
│  CPU      ← stress-ng            │  异常   ← 代码开关 / 中间件     │
│  内存     ← stress-ng            │  延迟   ← 代码开关 / BPF        │
│  磁盘 IO  ← stress-ng / fio      │  返回错误 ← HTTP 拦截 / 代理    │
│  磁盘空间 ← fallocate / dd       │  挂起   ← SIGSTOP              │
│  文件      ← chmod / rm          │  崩溃   ← kill -9              │
│                                  │                               │
├──────────────────────────────────┼───────────────────────────────┤
│  网络层                          │  中间件层                      │
│                                  │                               │
│  延迟     ← tc netem delay       │  Redis   ← 客户端代理 / 命令    │
│  丢包     ← tc netem loss        │  MySQL   ← 主从切换 / 锁        │
│  乱序     ← tc netem reorder     │  Kafka   ← broker 故障          │
│  重复     ← tc netem duplicate   │  MQ      ← 队列满 / 消费阻塞    │
│  带宽限制 ← tc tbf               │                               │
│  网络分区 ← iptables DROP        │                               │
│  DNS 故障 ← 改 hosts / dnsmasq   │                               │
│  连接耗尽 ← 占满端口              │                               │
└──────────────────────────────────┴───────────────────────────────┘
```

## 3.2 CPU 故障

```bash
# ═══ 基线：先看有多少核 ═══
nproc
# 8

# ═══ 场景一：CPU 打满（压力测试，不是故障注入）═══
# 所有核打满
stress-ng --cpu 0 --timeout 60s

# 指定核打满（更容易控制，8 核打 2 核 = 25%）
stress-ng --cpu 2 --cpu-method matrixprod --timeout 60s

# 只打被 taskset 绑定的核
taskset -c 0-1 stress-ng --cpu 2 --timeout 60s

# ═══ 场景二：模拟"CPU 被其他进程抢走"（更真实）═══
# 用 nice 调度，不影响你的进程的优先级
nice -n -20 stress-ng --cpu 4 --timeout 120s

# ═══ 场景三：单核 100%（验证绑核和隔离）═══
# 如果服务用了 cpuset 绑核，打非绑定核不应该有影响
# 打绑定核应该有明显影响 → 这本身就是一个实验
CPU_OF_SERVICE=2
taskset -c $CPU_OF_SERVICE stress-ng --cpu 1 --cpu-method matrixprod --timeout 60s

# ═══ 场景四：CPU 上下文切换风暴（模拟大量线程竞争）═══
stress-ng --switch 8 --timeout 60s

# ═══ 观察 ═══
top -bn1 | head -15
mpstat -P ALL 1 3
# 指标：每个核的 %usr / %sys / %iowait / %steal
# %steal 高说明宿主机抢了你的 CPU（虚拟机场景要关注）
```

```text
CPU 故障的三种真实形态：

① 自己算得太多（死循环、正则回溯、加密）
   → stress-ng --cpu 能模拟
   
② 被别人抢（邻居 Pod、宿主机上的其他虚拟机）
   → 用 cgroup 限制自己是更真实的模拟
   
③ 上下文切换太多（线程数 = 核数 × 100）
   → stress-ng --switch
```

```bash
# 用 cgroup 限制自己（更真实的"被抢"）
mkdir -p /sys/fs/cgroup/cpu/chaos
echo 50000 > /sys/fs/cgroup/cpu/chaos/cpu.cfs_quota_us   # 0.5 核
echo $$ > /sys/fs/cgroup/cpu/chaos/tasks

# 现在这个 shell 里的进程只有 0.5 核
# 跑一个 CPU 密集的命令，会明显变慢
time (for i in $(seq 1 100000); do echo $i > /dev/null; done)

# 恢复
echo 100000 > /sys/fs/cgroup/cpu/chaos/cpu.cfs_quota_us
```

## 3.3 内存故障

```bash
# ═══ 场景一：内存占用（模拟内存饥饿）═══
# 占 2GB，保持 60 秒
stress-ng --vm 1 --vm-bytes 2G --vm-keep --timeout 60s

# 占 80% 的可用内存（更真实）
TOTAL=$(free -b | awk '/^Mem:/ {print $2}')
BYTES=$((TOTAL * 80 / 100))
stress-ng --vm 1 --vm-bytes $BYTES --vm-keep --timeout 60s

# ═══ 场景二：内存缓慢泄漏（模拟泄漏）═══
# 每 10 秒增加 100MB，最多 2GB
stress-ng --vm 1 --vm-bytes 2G --vm-hang 10 --vm-locked --timeout 300s

# ═══ 场景三：触发 OOM Killer ═══
# 注意：这会杀掉进程，先确认 oom_score_adj 设置正确
cat /proc/self/oom_score_adj
# 找一个不重要进程测试
stress-ng --vm 1 --vm-bytes 95% --timeout 30s
# 看 dmesg 里的 oom-killer 记录
dmesg | tail -30 | grep -i "killed process"

# ═══ 场景四：内存碎片（模拟长时间运行后的碎片）═══
stress-ng --vm 4 --vm-bytes 512M --vm-keep --vm-populate --timeout 120s

# ═══ 观察 ═══
free -h
vmstat 1 5
cat /proc/meminfo | grep -E 'MemAvailable|Dirty|Writeback|Slab'
# MemAvailable 才是真实可用（不是 free）
```

```text
内存故障的关键指标：

  MemAvailable  真实可用内存（4.4 内核后才有，看这个）
  Dirty         脏页（要写回磁盘但还没写的）
  Writeback     正在写回的
  Slab         内核缓存（SUnreclaim 是回收不了的）

如果 Dirty + Writeback 很大，说明磁盘慢，内存里积压了写请求。
这时候"内存不足"的根因其实是磁盘。
```

::: warn 小心踩坑
- **`stress-ng --vm-bytes 95%` 会触发 OOM，可能杀掉关键进程**。生产环境慎用，除非你的 oom_score_adj 已经调好。
- **虚拟机的 `free` 显示的内存含义不同**。balloon driver 会让 guest 的内存“看起来”被占，实际是宿主机在回收。
- **`--vm-keep` 会真的占住内存**，不加这个参数 stress-ng 会反复申请释放，压力小得多。
:::

## 3.4 磁盘 IO 故障

```bash
# ═══ 场景一：顺序写压力（模拟日志写入）═══
stress-ng --hdd 4 --hdd-bytes 1G --timeout 60s

# ═══ 场景二：随机 IO（更接近数据库负载）═══
stress-ng --io 4 --timeout 60s

# ═══ 场景三：混合读写（用 fio，更精确）═══
fio --name=chaos --filename=/tmp/chaos-test \
    --size=1G --rw=randrw --rwmixread=70 \
    --bs=4k --iodepth=32 --numjobs=4 \
    --time_based --runtime=60 --group_reporting

# ═══ 场景四：fsync 延迟（专门打 etcd/MySQL 的痛点）═══
fio --name=fsync --filename=/tmp/fsync-test \
    --size=100M --rw=write --bs=4k --fsync=1 \
    --time_based --runtime=60 --group_reporting

# ═══ 场景五：磁盘空间耗尽 ═══
# 占满到只剩 100MB
AVAIL=$(df --output=avail -B1 /var | tail -1)
fallocate -l $((AVAIL - 104857600)) /var/chaos-fill
# 也可以用 dd（慢但更真实，因为真的写了数据）
# dd if=/dev/zero of=/var/chaos-fill bs=1M count=$((AVAIL/1048576 - 100))

# 清理
rm -f /var/chaos-fill

# ═══ 场景六：inode 耗尽（比空间耗尽更隐蔽）═══
mkdir -p /var/chaos-inodes
cd /var/chaos-inodes
for i in $(seq 1 100000); do touch f$i; done
df -i /var
# 清理
rm -rf /var/chaos-inodes
```

```text
磁盘故障的真实形态排序（按常见程度）：

① 慢（最常见）
   → 磁盘老化、RAID 重建、网络存储抖动、云盘 IOPS 用尽
   → 用 fio 或 dd 制造竞争

② 满（次常见）
   → 日志暴涨、临时文件、备份文件
   → 用 fallocate 瞬间制造

③ 坏（少见但致命）
   → 坏道、控制器故障
   → 用 dmsetup 制造 error 目标（见第 5 章）

④ 不存在（磁盘掉了）
   → 云盘卸载、NFS 断开
   → 用 umount -f 制造
```

## 3.5 网络故障

```bash
# ═══ 前置：确认网卡名和 qdisc ═══
ip -br link
tc qdisc show dev eth0

# ═══ 场景一：延迟 ═══
# 固定 100ms 延迟
tc qdisc add dev eth0 root netem delay 100ms

# 带抖动的延迟（更真实）：100ms ± 20ms
tc qdisc add dev eth0 root netem delay 100ms 20ms

# 带相关性（相邻包的延迟相关）：100ms ± 20ms，25% 相关
tc qdisc add dev eth0 root netem delay 100ms 20ms 25%

# 只影响特定目标（更精确，不影响全机）
tc qdisc add dev eth0 root handle 1: prio
tc filter add dev eth0 parent 1: protocol ip prio 1 u32 \
  match ip dst 10.0.0.5/32 flowid 1:1
tc qdisc add dev eth0 parent 1:1 handle 10: netem delay 100ms

# 恢复
tc qdisc del dev eth0 root

# ═══ 场景二：丢包 ═══
# 丢 10%
tc qdisc add dev eth0 root netem loss 10%

# 丢 1%（更难察觉，更容易被忽略）
tc qdisc add dev eth0 root netem loss 1%

# 带相关性的丢包（连续丢，更接近真实拥塞）
tc qdisc add dev eth0 root netem loss 10% 25%

# ═══ 场景三：乱序 ═══
# 25% 的包乱序，延迟 50ms
tc qdisc add dev eth0 root netem delay 50ms reorder 25% 50%

# ═══ 场景四：重复包 ═══
tc qdisc add dev eth0 root netem duplicate 5%

# ═══ 场景五：带宽限制 ═══
# 限制到 1Mbit
tc qdisc add dev eth0 root tbf rate 1mbit burst 32kbit latency 400ms

# ═══ 场景六：网络分区（最关键的一种）═══
# 方法一：iptables 丢弃到某个 IP 的所有包（单方向）
iptables -A OUTPUT -d 10.0.0.5 -j DROP
# 恢复
iptables -D OUTPUT -d 10.0.0.5 -j DROP

# 方法二：双向分区（更真实的分区，像网线拔了）
iptables -A INPUT -s 10.0.0.5 -j DROP
iptables -A OUTPUT -d 10.0.0.5 -j DROP
# 恢复
iptables -D INPUT -s 10.0.0.5 -j DROP
iptables -D OUTPUT -d 10.0.0.5 -j DROP

# 方法三：拒绝而不是丢弃（让对端立刻知道，而不是等超时）
iptables -A OUTPUT -d 10.0.0.5 -j REJECT --reject-with icmp-port-unreachable

# ═══ 场景七：DNS 故障 ═══
# 让 DNS 超时（不删除配置，只改指向不可达的地址）
cp /etc/resolv.conf /tmp/resolv.conf.bak
echo "nameserver 192.0.2.1" > /etc/resolv.conf    # 不可达
# 恢复
cp /tmp/resolv.conf.bak /etc/resolv.conf

# 让 DNS 返回错误 IP（更隐蔽）
# 在 /etc/hosts 里加错误记录
echo "127.0.0.1 api.example.com" >> /etc/hosts

# ═══ 场景八：连接数耗尽（模拟端口/文件描述符用尽）═══
# 占满对其他服务的连接
for i in $(seq 1 1000); do
  exec 3<>/dev/tcp/10.0.0.5/6379 2>/dev/null || break
done
```

```text
网络故障的六个参数，每个都要理解：

delay   单向延迟。注意 tc 的 delay 是"出方向"，双向会翻倍
loss    丢包率。TCP 有重传，所以 1% 丢包的影响远大于 1% 的请求失败
reorder 乱序。会触发 TCP 的快速重传，影响比丢包更大
duplicate 重复包。TCP 会丢弃重复的，影响最小（但消耗带宽）
tbf     令牌桶，限制带宽。注意 burst 太小会导致丢包
corrupt 包损坏（较少用）
```

::: warn 小心踩坑
- **`tc qdisc del dev eth0 root` 会连带删掉其他规则**。如果 eth0 上本来有 k8s 的规则，会被一起删掉，可能导致网络不通。
- **在容器里，`tc` 通常只对容器的 veth 有效**，且需要 NET_ADMIN 权限。
- **`iptables DROP` 会造成"连接挂住"而不是"连接失败"**。两者的客户端行为完全不同（等超时 vs 立刻重连），要明确测的是哪种。
- **云环境的网卡可能是 `eth0` 也可能是 `ens5`**，先 `ip -br link` 确认。
- **注入延迟后，SSH 可能断连**（因为 SSH 也走这个网卡），最好留一个带外管理通道。
:::

## 3.6 进程故障

```bash
# ═══ 场景一：进程崩溃（最基础）═══
kill -9 <pid>

# 优雅停止（测试信号处理）
kill -TERM <pid>

# ═══ 场景二：进程挂起（不崩溃但停止响应）═══
# 这个比 kill -9 更阴险：连接还在，但不回包
kill -STOP <pid>
# 恢复
kill -CONT <pid>

# ═══ 场景三：进程僵死（子进程不回收）═══
# 需要专门写代码，或者用 gdb attach 后不 detach

# ═══ 场景四：文件描述符耗尽 ═══
# 看当前限制
ulimit -n
cat /proc/<pid>/limits | grep 'open files'

# 制造耗尽
ulimit -n 32
# 然后跑一个需要打开很多文件的程序

# ═══ 场景五：端口被抢占 ═══
# 你先占住服务要用但还没启动的端口
python3 -c "
import socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('0.0.0.0', 8080))
s.listen(1)
print('holding 8080')
time.sleep(3600)
"
# 现在服务起不来（Address already in use）
# 这是一个非常真实的故障：优雅重启失败
```

## 3.7 容器与 K8s 层

```bash
# ═══ 场景一：Pod 被杀 ═══
kubectl delete pod <pod> --grace-period=0 --force
# 或者模拟"不优雅"的删除（真实的节点故障）
# 直接删 etcd 里的记录（Pod 不会收到 SIGTERM）
kubectl delete pod <pod> --grace-period=0 --force

# ═══ 场景二：Pod 挂起（暂停容器进程）═══
# 找到容器的 PID
PID=$(crictl inspect $(crictl ps -q --name myapp) | jq -r .info.pid)
kill -STOP $PID
# 恢复
kill -CONT $PID

# ═══ 场景三：节点不可达（模拟节点失联）═══
# 方法一：在节点上停 kubelet
systemctl stop kubelet
# 方法二：阻断节点到 apiserver 的流量
iptables -A OUTPUT -d <apiserver-ip> -j DROP
# 方法三：直接关节点（最真实，也最危险）

# ═══ 场景四：节点 cordon + 模拟驱逐 ═══
kubectl cordon node-1
kubectl drain node-1 --ignore-daemonsets --delete-emptydir-data

# ═══ 场景五：镜像拉取失败 ═══
# 用一个不存在的镜像
kubectl set image deploy/myapp myapp=nginx:this-tag-does-not-exist
# 观察：Pod 会卡在 ImagePullBackOff
# 关键问题：旧 Pod 会不会被删？（滚动更新会保留，但 Recreate 策略会）
kubectl rollout status deploy/myapp

# ═══ 场景六：PVC 挂载失败 ═══
# 用一个不存在 StorageClass 的 PVC
# 或者删除一个正在使用的 PV 的 backing 存储（云上可以 detach 云盘）
```

## 3.8 应用层故障

```bash
# ═══ 场景一：HTTP 返回错误（用代理拦截）═══
# 起一个 toxiproxy 或者简单的 mitm 代理
# 更简单的：用 iptables + nginx 做返回 502

# ═══ 场景二：让接口变慢（不用改代码）═══
# 用 tc 对整个网卡加延迟（会影响所有流量）
# 或者用 BPF 只对特定端口加延迟（eBPF 更精确，但需要写程序）

# ═══ 场景三：让下游返回脏数据 ═══
# 起一个 mock 服务，改 DNS / hosts 指向它
cat >> /etc/hosts <<'EOF'
127.0.0.1 inventory-service
EOF
# 在本机 80 端口起一个返回错误数据的服务

# ═══ 场景四：让 JSON 返回非法格式 ═══
python3 -c "
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{\"stock\": \"not-a-number\"}')   # 类型错误
HTTPServer(('0.0.0.0', 8081), H).serve_forever()
"
```

```text
应用层故障最容易被忽略，也最容易造成"系统没挂但用户不能用"：

① 下游返回 null，上游没做空值检查 → NPE
② 下游返回错误类型（字符串当数字）→ 反序列化异常
③ 下游返回超大响应（100MB JSON）→ 内存爆
④ 下游返回慢但不是慢在很多（长轮询）→ 连接堆积
⑤ 下游返回 200 但 body 里是错误码 → 业务逻辑错乱
```

::: tip 一句话记住
故障注入的六类手段：**资源（CPU/内存/IO）、网络（tc/iptables）、进程（kill/STOP）、容器（K8s）、应用（代理/mock）、依赖（直接停那个服务）**。
其中能覆盖 80% 真实故障的是三样：**网络延迟、依赖不可用、实例减少**。
:::

::: note 补充说明
`tc netem` 的 `delay` 只影响**出方向**（egress）。这意味着"我给 A 加了 100ms 延迟"，实际效果是"A 发给我的包延迟 100ms"，我发给 A 的包不延迟。如果要双向延迟，要在两端都加，或者在中间网桥上用 `ifb`（Intermediate Functional Block）做 ingress shaping。这一点在测"网络往返延迟"时特别容易搞错。
:::

::: do 动手试试
```bash
# ⚠️ 全部在测试机/测试容器里做，不要在笔记本或生产做

# 1. 网络延迟（30 秒后自动恢复）
sudo tc qdisc add dev eth0 root netem delay 100ms
ping -c 5 <target>          # 应该看到 100ms 以上的 RTT
sleep 30
sudo tc qdisc del dev eth0 root
ping -c 5 <target>

# 2. 丢包
sudo tc qdisc add dev eth0 root netem loss 20%
ping -c 20 <target>         # 应该丢 20%
sudo tc qdisc del dev eth0 root

# 3. 磁盘满（谨慎，用完立刻清理）
dd if=/dev/zero of=/tmp/fill bs=1M count=100
df -h /tmp

# 4. 进程挂起（感受一下 STOP 和 KILL 的区别）
sleep 300 &
PID=$!
kill -STOP $PID
ps -o pid,stat,cmd -p $PID      # 状态是 T（stopped）
kill -CONT $PID
ps -o pid,stat,cmd -p $PID
kill -9 $PID

# 5. CPU 限制（cgroup v2）
mkdir -p /sys/fs/cgroup/chaos-test
echo "50000 100000" > /sys/fs/cgroup/chaos-test/cpu.max    # 0.5 核
# 注意 cgroup v2 的写法与 v1 不同
```
:::
