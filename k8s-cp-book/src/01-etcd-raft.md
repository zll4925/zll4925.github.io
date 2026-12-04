<!-- part: 一、etcd -->

# 第 1 章　Raft 与 quorum：etcd 为什么必须奇数

> 很多人知道“etcd 要部署 3 个节点”，但不知道 3 个节点能扛几个故障、为什么 2 个节点比 1 个更糟、以及为什么网络分区时可能整个集群都不可写。

## 1.1 etcd 存什么

```text
etcd 是 Kubernetes 唯一的持久化数据源，存的是：

/registry/pods/<namespace>/<pod>          每个 Pod 的完整 spec + status
/registry/deployments/...                 每个 Deployment
/registry/services/...                    每个 Service
/registry/configmaps/...                  ConfigMap
/registry/secrets/...                     Secret（base64，不是加密！）
/registry/leases/kube-node-lease/<node>   节点心跳（每个节点一个）
/registry/events/...                      事件（默认保留 1 小时）
/registry/serviceaccounts/...             
/registry/csinodes/...                    
```

**一个 100 节点、3000 Pod 的集群，etcd 的数据量大约：**

```text
3000 Pod × 6KB（含 status）= 18MB
500 Deployment × 2KB = 1MB
2000 Service/Endpoints × 3KB = 6MB
100 节点 Lease × 1KB = 100KB
Events（保留 1 小时，高频写入）≈ 几百 MB 的累积写入（但会被 compact 掉）

稳态数据：约 30–60MB
但在 db 文件里，因为 MVCC 的版本历史，实际可能是 200–500MB
```

**关键：etcd 的 db 大小不等于数据大小，因为保留了历史版本。**

## 1.2 Raft 的三个状态

```text
每个 etcd 节点在任意时刻处于三种状态之一：

Leader（主）
  处理所有写请求，把日志复制给 follower
  定期发心跳（默认 100ms）

Follower（从）
  接收 leader 的日志，投票
  把写请求转发给 leader

Candidate（候选）
  follower 在 election timeout（默认 1000ms）内没收到心跳
  → 转为 candidate，向所有人拉票
  → 拿到多数票就成为 leader
```

```text
一次写请求的完整流程：

客户端 → leader
  leader 把命令追加到本地 WAL（fsync）
  leader 并行发给所有 follower
  follower 写入 WAL（fsync）并 ACK
  当 leader 收到多数派 ACK（含自己）
  → 提交（commit），应用到状态机（boltdb）
  → 返回客户端成功
```

**这里有三个关键点：**

```text
① 多数派 ACK 就返回，不等所有 follower
   → 3 节点：leader + 1 个 follower 确认就返回
   → 5 节点：leader + 2 个 follower 确认就返回

② 每次写都要 fsync
   → 磁盘延迟直接变成写入延迟
   → 这是 etcd 性能的核心约束（第 6 章展开）

③ 只有 leader 能处理写
   → follower 收到写请求会转发给 leader，多一跳
```

## 1.3 quorum：奇数节点的数学

```text
quorum = floor(n/2) + 1

节点数  可容忍故障数  说明
──────────────────────────────────────
1       0             单点，挂了就没了
2       0             ⚠️ 挂任何一个就失去 quorum
3       1             标准配置
4       1             ⚠️ 和 3 节点容错能力一样，多浪费一台
5       2             大规模集群推荐
6       2             ⚠️ 和 5 一样
7       3             极少用（写延迟会变大）
```

**为什么 2 节点比 1 节点更糟：**

```text
1 节点：
  挂了 → 不可用（但你知道它挂了）

2 节点：
  quorum = 2，必须两台都在才能写
  任意一台挂 → 集群不可写（和 1 节点一样不可用）
  而且：两台之间的网络抖一下，就可能导致两个都当不上 leader（互相拉票失败）
  → 增加了复杂度，没有增加可用性
```

**为什么 4 节点和 3 节点一样：**

```text
3 节点：quorum = 2，容 1 个故障
4 节点：quorum = 3，容 1 个故障（挂 2 个就只剩 2 < 3）
→ 多一台机器的钱，换不来任何容错提升
→ 而且每次写要多等一个 follower 的 ACK（虽然 majority 只要 3 个）
```

**所以：3 或 5，不要 2、4、6。**

## 1.4 网络分区：最危险的情况

### 场景一：3 节点，一个节点被隔离

```text
   ┌───┐  ┌───┐  ┌───┐
   │ A │  │ B │  │ C │
   └─┬─┘  └─┬─┘  └─┬─┘
     └──────┴──────┘
            │
        ╔═══▼═══╗
        ║ 网络分区 ║
        ╚═══════╝
   A 和 B 通，C 被隔离

结果：
  A、B 看到 2 个节点 → quorum=2 → 继续工作（A 或 B 当 leader）
  C 看到 1 个节点 → 不够 quorum → 变成 candidate，一直拉票失败
  → 集群可用，C 处于"孤立"状态
```

**这是正常情况：3 节点能扛 1 个节点故障。**

### 场景二：3 节点，网络分成 2+1 但 leader 在少数派

```text
   A（leader） ║  B     C
   ────────────╫──────────
   1 个节点     ║  2 个节点

结果：
  A 看到自己 1 个 → 不够 quorum → 降级为 follower
  B、C 看到 2 个 → 选新 leader → 继续工作
  → 集群可用，但有一个短暂的"无 leader"窗口（election timeout，约 1-2 秒）
  → 这 2 秒内所有写请求失败
```

**这就是第 0 章那个案例的机制：** 网络抖一下，leader 切换，2 秒不可用。

### 场景三：5 节点，网络分成 3+2

```text
   3 个节点 ║ 2 个节点
   
3 个那边：quorum=3 → 继续工作
2 个那边：不够 quorum → 停止服务

→ 集群可用（多数派那边），少数派那边不可用
→ 这是正确的行为：宁可少数派停，不可脑裂
```

### 场景四：网络完全对等分区（双向都不通，但都是“幻觉”）

```text
这是最糟糕的情况：三个节点两两之间都不通
→ 每个节点都看不到别人 → 都拉不到票 → 都当不上 leader
→ 整个集群不可写

原因通常是：
① 交换机故障
② iptables/安全组误改
③ MTU 不匹配导致大包丢失（心跳包能过，日志复制包过不去）
```

**MTU 问题的排查**：

```bash
# 从 etcd 节点 ping 另一个节点，指定大小
ping -M do -s 1472 10.0.0.2      # 1472 + 28 = 1500，标准 MTU
# 如果 1472 不通但 1400 通 → MTU 有问题

# 检查网卡 MTU
ip link show | grep mtu
```

## 1.5 etcd 的关键配置

```yaml
# /etc/kubernetes/manifests/etcd.yaml（kubeadm 部署）
spec:
  containers:
  - command:
    - etcd
    - --advertise-client-urls=https://10.0.0.1:2379
    - --listen-client-urls=https://127.0.0.1:2379,https://10.0.0.1:2379
    - --listen-peer-urls=https://10.0.0.1:2380
    - --initial-advertise-peer-urls=https://10.0.0.1:2380
    - --initial-cluster=etcd-0=https://10.0.0.1:2380,etcd-1=https://10.0.0.2:2380,etcd-2=https://10.0.0.3:2380
    - --initial-cluster-token=etcd-cluster
    - --initial-cluster-state=new
    - --data-dir=/var/lib/etcd
    - --cert-file=/etc/kubernetes/pki/etcd/server.crt
    - --key-file=/etc/kubernetes/pki/etcd/server.key
    - --peer-cert-file=/etc/kubernetes/pki/etcd/peer.crt
    - --peer-key-file=/etc/kubernetes/pki/etcd/peer.key
    - --trusted-ca-file=/etc/kubernetes/pki/etcd/ca.crt
    - --peer-trusted-ca-file=/etc/kubernetes/pki/etcd/ca.crt
    - --peer-client-cert-auth=true
    - --client-cert-auth=true
    # 下面这些是性能关键
    - --quota-backend-bytes=8589934592        # 8GB
    - --auto-compaction-retention=1h
    - --snapshot-count=10000
    - --heartbeat-interval=100
    - --election-timeout=1000
```

### 三个最容易配错的参数

**`--quota-backend-bytes`**

```text
默认 2GB（老版本 1.5GB）
超过后 etcd 变成只读（alarm: NOSPACE），所有写失败

大集群要设到 8GB，但要注意：
  → 8GB 的 db 在启动时要几分钟加载
  → 所以更大的集群应该用"事件分离"减少写入量
```

```bash
# 检查当前大小和配额
etcdctl --endpoints=... endpoint status --write-out=table
# DB SIZE 一列

etcdctl --endpoints=... alarm list
# memberID:xxx alarm:NOSPACE    ← 已经触发
```

**`--auto-compaction-retention`**

```text
etcd 的 MVCC 会保留历史版本
如果不 compact，db 会无限增长

1h 的含义：保留 1 小时内的历史版本，1 小时前的被压缩
```

```bash
# 手工 compact（如果自动没生效）
etcdctl compact $(etcdctl endpoint status --write-out=json | jq -r '.[0].Status.header.revision')
# 注意：compact 只回收逻辑空间，物理空间要 defrag（第 4 章）
```

**`--snapshot-count`**

```text
每处理 N 条写请求，就做一次内部快照（写入 .snap 文件）
默认 10000

太小：快照文件多，IO 压力大
太大：WAL 文件大，恢复慢
```

## 1.6 etcd 的部署检查清单

```text
□ 节点数是 3 或 5
□ 每个节点在不同物理机/可用区
□ 磁盘是本地 SSD（延迟 < 10ms，绝对不能是 NFS）
□ 磁盘容量 ≥ 50GB（db 8GB + WAL + 快照 + 余量）
□ CPU ≥ 4 核（etcd 的 WAL fsync 是 CPU 密集型）
□ 内存 ≥ 8GB（db 全量加载到内存）
□ 节点之间延迟 < 10ms（同城跨机房可以，异地不行）
□ --quota-backend-bytes 设为 8GB
□ --auto-compaction-retention 设为 1h 或更长
□ 监控已接入（第 19 章）
□ 快照备份每天一次，且验证过能恢复（第 5 章）
```

### 磁盘的实际要求

```bash
# 测 fsync 延迟（最重要的一个测试）
fio --name=fsync-test --filename=/var/lib/etcd/fsync-test \
  --rw=write --bs=4k --size=100M --fsync=1 --numjobs=1 \
  --runtime=30 --time_based --direct=1

# 关注 fsync/fdatasync 的延迟分布
#   clat percentiles (usec):
#     50.00th=[  200]       ← 中位数 200 微秒
#     99.00th=[ 1200]       ← p99 1.2 毫秒
#     99.99th=[ 8000]       ← p99.99 8 毫秒

# etcd 官方要求：p99 fsync < 10ms（10000 微秒）
# 超过就要换盘
```

```text
不同磁盘的典型 fsync 延迟：
  本地 NVMe SSD：50–200 微秒
  本地 SATA SSD：200–800 微秒
  硬件 RAID（带缓存）：500 微秒–2 毫秒
  云盘（SSD，如 AWS gp3）：1–3 毫秒
  云盘（普通，如 AWS st1）：5–15 毫秒  ⚠️ 不适合 etcd
  网络存储（NFS/Ceph RBD）：5–50 毫秒   ⚠️ 绝对不行
```

::: warn 小心踩坑
**etcd 跑在 Ceph RBD / NFS 上是灾难。** 因为每次写都要 fsync，而网络存储的 fsync 延迟是本地的 10–50 倍。etcd 的写延迟会从 1ms 涨到 50ms，集群的“创建 Pod”延迟从 200ms 涨到几秒，然后 apiserver 开始超时，然后全站崩。

如果你在用 Longhorn / Rook-Ceph 给控制面提供存储，立刻改成 local PV 或直接本地盘。
:::

::: tip 一句话记住
etcd 的可用性只有一条公式：**quorum = floor(n/2) + 1**。
奇数节点、少数服从多数、多数派才能写——这三条决定了 etcd 能扛什么、不能扛什么。
:::

::: note 补充说明
etcd 3.5 引入了 `--experimental-initial-corrupt-check` 和 `--experimental-compact-hash-check-enabled`，可以在启动时检测数据损坏。生产环境建议开启前者，配合定期快照验证，能在“发现数据坏了”和“真的丢了”之间争取时间。
:::

::: do 动手试试
在你的实验集群里做一次选举演练：

```bash
# 1. 确认当前 leader
ETCDCTL="etcdctl --endpoints=https://10.0.0.1:2379,https://10.0.0.2:2379,https://10.0.0.3:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key"

$ETCDCTL endpoint status --write-out=table

# 2. 记录当前的 raft term
$ETCDCTL endpoint status --write-out=json | jq '.[].Status.header.raftTerm'

# 3. 停掉 leader 所在的 etcd（在 leader 节点上）
sudo mv /etc/kubernetes/manifests/etcd.yaml /tmp/etcd.yaml.bak
# kubelet 会删掉该 Pod

# 4. 观察：多久后新 leader 选出来？期间写请求失败多久？
watch -n 0.5 "$ETCDCTL endpoint status --write-out=table"

# 5. 同时用另一个终端持续尝试写
while true; do
  $ETCDCTL put /test/$(date +%s%N) v 2>&1 | head -1
  sleep 0.2
done

# 6. 恢复
sudo mv /tmp/etcd.yaml.bak /etc/kubernetes/manifests/etcd.yaml
```

预期：写失败窗口约 1–3 秒（election timeout + 选举 + 应用日志）。
:::
