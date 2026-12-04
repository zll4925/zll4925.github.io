<!-- part: 一、etcd -->

# 第 2 章　etcd 的性能：三个数字决定一切

> etcd 的性能问题从来不是“CPU 不够”，而是 **fsync 慢、db 大、quorum 等待**。这一章给出三个可直接测量的数字，以及每个数字超标后的处理路径。

## 2.1 三个关键指标

```text
① WAL fsync 延迟（backend_commit_duration_seconds）
   每次写都要 fsync WAL，这个延迟直接等于写延迟的下限
   正常：p99 < 25ms
   危险：p99 > 100ms

② db 大小（DB SIZE）
   etcd 把整个 boltdb 映射到内存
   db 越大，启动越慢、快照越慢、defrag 越慢
   正常：< 2GB
   危险：> 8GB（默认 quota）

③ quorum 等待（backend_commit 的慢请求占比）
   leader 要等多数派 ACK
   任何一个 follower 慢，都会拖慢提交
```

```bash
# 一次性看全三个
ETCDCTL_API=3 etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status --write-out=table
```

```text
+------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
|     ENDPOINT     |        ID        | VERSION | DB SIZE | IS LEADER | IS LEARNER | RAFT TERM | RAFT INDEX | RAFT APPLIED INDEX | ERRORS |
+------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
| https://10.0.0.1 | 8e9e05c52164694d |  3.5.10 |  1.2 GB |      true |      false |        15 |    1234567 |            1234567 |        |
+------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
```

**这四个字段的含义**：

```text
DB SIZE        ← 第 ② 个数字
IS LEADER      ← 哪个是主
RAFT TERM      ← 选举代数（变化说明发生过选举）
RAFT INDEX vs APPLIED INDEX  ← 差值 > 0 说明 follower 落后
ERRORS         ← 非空说明这个节点有问题
```

## 2.2 指标一：fsync 延迟

### 从 Prometheus 看

```promql
# WAL fsync 的 p99（etcd 自带 histogram）
histogram_quantile(0.99,
  sum by (le) (rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))
)

# backend commit 的 p99（包含 apply 到 boltdb）
histogram_quantile(0.99,
  sum by (le) (rate(etcd_disk_backend_commit_duration_seconds_bucket[5m]))
)
```

```text
判断标准（etcd 官方）：
  WAL fsync p99 < 10ms    健康
  10–25ms                 可接受
  25–100ms                有问题，要查磁盘
  > 100ms                 严重，集群会不稳定
```

### 从 iostat 看底层

```bash
iostat -xz 1 /dev/nvme0n1
```

```text
Device            r/s     w/s     rkB/s   wkB/s  await  r_await  w_await  aqu-sz  %util
nvme0n1          12.0   180.0    480.0  1440.0   0.35    0.20     0.38    0.07    8.2
```

```text
关键指标：
  await（w_await）：平均写延迟，单位毫秒
    正常 < 1ms（NVMe）或 < 5ms（SATA SSD）
    > 20ms 说明磁盘有问题

  aqu-sz（队列深度）：
    正常 < 2
    > 10 说明 IO 排队严重（可能是磁盘慢，或者有别的进程在抢）

  %util：
    SSD 的 %util 接近 100% 不代表饱和（因为 SSD 可以并行）
    要看 await 和 aqu-sz
```

### fsync 慢的五个原因

```text
① 磁盘本身慢
   - 云盘的 IOPS 配额（gp3 基线 3000 IOPS，突发后降回基线）
   - 共享存储的其他租户在抢
   - 磁盘老化/故障

② 有其他进程在抢 IO
   - kubelet 在拉镜像（很大一笔 IO）
   - 容器日志写入（默认 json-file，写同盘）
   - 系统日志

③ etcd 的 WAL 和数据在同一块盘
   → WAL 的 fsync 和 boltdb 的写入互相干扰
   → 有条件的话分开（--wal-dir）

④ 文件系统问题
   - ext4 的 barrier 设置
   - 没开 noatime

⑤ 快照/defrag 在跑
   - defrag 期间 IO 会显著上升
   - 要在低峰做
```

### 处理路径

```bash
# ① 确认是不是 etcd 独家在写
iotop -oPa -d 1
# 看是不是只有 etcd 在写

# ② 确认 kubelet 没在拉镜像
crictl images | wc -l
journalctl -u kubelet --since '1 hour ago' | grep -i pull

# ③ 把 WAL 分到独立盘（需要停机改配置）
# --data-dir=/var/lib/etcd
# --wal-dir=/var/lib/etcd-wal     ← 独立挂载点

# ④ 容器日志换到 tmpfs 或者限制大小
# /var/lib/docker 或 /var/lib/containerd 单独挂盘
```

## 2.3 指标二：db 大小

### db 为什么会长大

```text
etcd 的 boltdb 存的是 MVCC 的多版本数据：

key = /registry/pods/default/nginx-abc
每次更新，都写入一个新版本：
  rev=1000: {spec..., status...}
  rev=1050: {spec..., status...}   ← Pod status 每分钟更新一次
  rev=1100: {spec..., status...}
  ...

一个 Pod 运行 30 天，status 更新 43200 次（每分钟一次）
→ 43200 个历史版本
→ 每个版本 6KB
→ 259MB！一个 Pod！

Kubernetes 默认的 kubelet 上报周期是 10 秒（node status）
Pod status 由 kubelet 更新，通常也是 10 秒左右
实际一个 Pod 一天可能产生 8000+ 个版本
```

**这就是为什么 etcd 的 db 会长得比“数据量”快得多。**

### compact 和 defrag 的区别

```text
compact（逻辑回收）
  删除 revision < N 的历史版本
  回收的是"逻辑空间"——db 里的 key 少了，但文件大小不变
  由 --auto-compaction-retention 自动执行

defrag（物理回收）
  重写整个 boltdb 文件，把空洞去掉
  回收的是"物理空间"——db 文件真的变小
  会阻塞读写（通常几秒到几十秒）
  必须手工或定时执行
```

```bash
# compact（通常自动做了，这里是手工补）
REV=$(etcdctl endpoint status --write-out=json | jq -r '.[0].Status.header.revision')
etcdctl compact $REV

# defrag（每个节点都要做，一个一个来）
etcdctl defrag --endpoints=https://10.0.0.1:2379
# Finished defragmenting etcd member[https://10.0.0.1:2379]
```

**defrag 期间会发生什么**：

```text
① 该节点暂时不响应（几秒到几十秒）
② 该节点的 follower 会落后
③ 如果 defrag 的是 leader，会触发选举！

所以：
  → 不要 defrag leader
  → 一个一个做，做完等集群恢复再做下一个
  → 在低峰做
```

```bash
# 找出 leader
LEADER=$(etcdctl endpoint status --write-out=json | jq -r '.[] | select(.Status.leader == .Status.header.member_id) | .Endpoint')
echo "leader: $LEADER"

# defrag 非 leader 节点
for ep in https://10.0.0.1:2379 https://10.0.0.2:2379 https://10.0.0.3:2379; do
  [ "$ep" = "$LEADER" ] && continue
  echo "defrag $ep"
  etcdctl defrag --endpoints=$ep
  # 等集群恢复
  sleep 30
done

# 最后做 leader（会触发选举，但此时其他节点都是健康的）
etcdctl defrag --endpoints=$LEADER
```

### 一个真实的 db 膨胀案例

```text
现象：一个 200 节点、6000 Pod 的集群
     etcd db 从 2GB 涨到 7.8GB（接近 8GB quota）
     apiserver 的 LIST 请求越来越慢
     kubectl get pods -A 要 30 秒

排查：
  ① --auto-compaction-retention 设的是 5 分钟（太小了？不，是太频繁）
     每 5 分钟 compact 一次，但 defrag 从来没做
     → compact 回收了逻辑空间，但物理文件不缩小
     → db 文件里全是空洞

  ② 更严重的问题：Events
     /registry/events/ 下的数据占了 4GB
     Kubernetes 默认事件保留 1 小时，但：
     - 每个节点每秒产生 1-2 个事件（镜像拉取、探针失败、调度）
     - 200 节点 × 1.5 事件/秒 × 3600 秒 = 108 万个事件
     - 每个事件 2KB → 2.1GB
     → 事件是 db 膨胀的首要元凶

处理：
  ① 立刻：defrag 三个节点（db 从 7.8GB 降到 2.1GB）
  ② 事件分离：让 apiserver 把事件写到独立的 etcd 集群
     --etcd-servers-overrides=/events#https://event-etcd:2379
  ③ 减少事件产生：提高探针阈值、减少无意义的重试
  ④ 加监控：db > 4GB 告警
```

**事件分离的配置**：

```yaml
# /etc/kubernetes/manifests/kube-apiserver.yaml
spec:
  containers:
  - command:
    - kube-apiserver
    - --etcd-servers=https://10.0.0.1:2379,https://10.0.0.2:2379,https://10.0.0.3:2379
    - --etcd-servers-overrides=/events#https://10.0.1.1:2379;https://10.0.1.2:2379;https://10.0.1.3:2379
    - --event-ttl=1h
```

**只需要给 events 单独一套 etcd（可以小得多，1 核 2GB 就够）。**

## 2.4 指标三：quorum 等待

### 从指标看

```promql
# 慢请求（超过 100ms 的写请求）占比
sum(rate(etcd_server_slow_apply_total[5m]))

# 一次提交里 apply 花了多久
histogram_quantile(0.99,
  rate(etcd_server_apply_duration_seconds_bucket[5m])
)

# follower 落后的情况（raft 的 applied index 差值）
etcd_server_leader_changes_seen_total
```

**`etcd_server_leader_changes_seen_total` 是最重要的一个**：

```promql
increase(etcd_server_leader_changes_seen_total[1h]) > 0
```

```text
> 0 说明过去 1 小时发生过选举
正常：一天 0 次
偶尔 1 次（变更/重启）正常
频繁发生 = 集群不稳定

选举的原因：
① 网络抖动（心跳包丢失）
② follower 磁盘慢（fsync 慢导致 ACK 慢）
③ CPU 饱和（etcd 处理心跳的线程被抢占）
④ heartbeat-interval / election-timeout 配置不当
```

### 配置的相互作用

```text
heartbeat-interval = 100ms     leader 每隔这么久发一次心跳
election-timeout = 1000ms      follower 这么久没收到心跳就开始选举

关系要求：election-timeout >= 10 × heartbeat-interval
（否则网络抖一下就会误判）

跨机房部署时：
  同城跨机房 RTT 1–3ms → 默认值可以
  异地跨机房 RTT 20–50ms → 要调大
    --heartbeat-interval=200
    --election-timeout=2000
  但调大意味着真实故障时切换更慢
```

**跨机房部署的取舍**：

```text
etcd 官方明确不建议跨地域部署 etcd 集群：
  一次写要等多数派 fsync，异地 RTT 30ms
  → 每次写至少 30ms
  → apiserver 的写延迟从 5ms 涨到 35ms
  → 大集群的创建 Pod 速度严重下降

正确做法（多集群/多地）：
  每个地域一个独立的 K8s 集群，各自有 etcd
  跨地域的一致性问题交给应用层解决
```

## 2.5 性能调优清单

```text
□ WAL 和数据分盘（--wal-dir）
□ 磁盘是本地 NVMe 或高性能云盘
□ 关闭透明大页（THP）
□ CPU 频率锁定（performance governor，可选）
□ 单节点内存 ≥ 8GB（db 全量加载）
□ --quota-backend-bytes=8GB
□ --auto-compaction-retention=1h（或更长）
□ 定时 defrag（每周，低峰，逐个节点）
□ Events 分离到独立 etcd（大规模集群）
□ 监控三个核心指标

系统层面：
□ /etc/sysctl.conf:
   vm.swappiness=0
□ ulimit -n 65536
□ 关闭 THP：echo never > /sys/kernel/mm/transparent_hugepage/enabled
□ 关闭 CPU 节能：cpupower frequency-set -g performance
```

### THP 为什么要关

```bash
cat /sys/kernel/mm/transparent_hugepage/enabled
# [always] madvise never     ← 需要改成 never

echo never > /sys/kernel/mm/transparent_hugepage/enabled
echo never > /sys/kernel/mm/transparent_hugepage/defrag
```

```text
原因：THP 会让内存分配以 2MB 为单位
etcd 的 boltdb 是 mmap 的，THP 会导致：
① 内存占用暴涨（实际用量几倍）
② 分配延迟抖动（分配 2MB 要清零）
③ Go 的 GC 压力增加

etcd 启动时会检测并警告：
  WARNING: 0.000 MB of memory is used by transparent hugepages
```

### CPU 节能模式

```bash
# 检查当前 governor
cpupower frequency-set -g performance 2>/dev/null || \
  for f in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    echo performance > $f
  done

cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor
# performance
```

```text
原理：节能模式下 CPU 会降频，唤醒时有延迟（几十微秒）
etcd 的 fsync 是 CPU 密集的（Go runtime + 加密）
降频会导致 fsync 延迟抖动

在延迟敏感场景下，performance 模式能减少 p99 抖动
```

## 2.6 一个完整的性能排查流程

```text
① 确认现象
   kubectl create 慢？apiserver 报 504？
   → 记录具体的时间和操作

② 看 etcd 的三个指标
   endpoint status（db size、leader、term）
   WAL fsync p99
   leader changes

③ 看 apiserver
   apiserver_request_duration_seconds by verb
   apiserver_current_inflight_requests
   etcd_request_duration_seconds

④ 看底层
   iostat（await、aqu-sz）
   top（CPU、内存）
   vmstat 1（上下文切换）

⑤ 定位
   如果是 fsync 慢 → 磁盘问题
   如果是 db 大 → compact + defrag
   如果是 leader 频繁切换 → 网络或 CPU
   如果是 db 小、fsync 快、还慢 → apiserver 或 LIST 请求太大
```

::: warn 小心踩坑
- **`--auto-compaction-retention` 只做逻辑回收**，不做 defrag，物理文件不会变小。
- **defrag leader 会触发选举**，一定要最后做，且其他节点健康。
- **db 膨胀的主要来源是 Events**，不是 Pod，先分离 events。
- **THP 不关，内存会暴涨**，etcd 的 mmap 对 THP 特别敏感。
- **跨地域部署 etcd 会让每次写多等 30ms+**，不要这么做。
- **`RAFT INDEX` 和 `RAFT APPLIED INDEX` 差值大**说明该 follower 落后，不是全集群问题。
:::

::: tip 一句话记住
etcd 性能只有三个数字：**fsync 延迟、db 大小、leader 切换次数**。
fsync 慢查磁盘，db 大做 compact + defrag，leader 老切换查网络和 CPU。
:::

::: note 补充说明
etcd 3.5 之后引入了 `--experimental-warning-apply-duration`，可以对 apply 慢的请求打警告日志。3.6 优化了 backend 的批量写入，同等负载下 db 增长更慢。升级到 3.5+ 不只是版本新，对大规模集群的稳定性有实际提升。
:::

::: do 动手试试
给你的 etcd 做一次完整体检：

```bash
# 1. 基本信息
ETCDCTL="etcdctl --endpoints=https://10.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key"

$ETCDCTL endpoint status --write-out=table
$ETCDCTL endpoint health --write-out=table

# 2. 找出 key 最多的前缀（谁占了 db）
$ETCDCTL get /registry/ --prefix --keys-only --limit=100000 | \
  awk -F/ '{print "/"$2"/"$3"/"$4}' | sort | uniq -c | sort -rn | head -10

# 3. 测 fsync
fio --name=fsync --filename=/var/lib/etcd/fiotest --rw=write --bs=4k \
  --size=64M --fsync=1 --runtime=10 --time_based --direct=1 --output-format=json | \
  jq '.jobs[0].sync.lat_ns.percentile'
# 看 "99.000000" 的值，应该 < 10000000（10ms）

# 4. 检查 THP
cat /sys/kernel/mm/transparent_hugepage/enabled

# 5. 检查 defrag 上次做的时间（凭记忆，或者看日志）
journalctl -u kubelet | grep -i 'defrag' | tail
```
:::
