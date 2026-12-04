<!-- part: 开篇 · 控制面为什么特殊 -->

# 第 0 章　控制面挂了，整个集群就僵住了

> 业务 Pod 出问题，影响的是一个服务。控制面出问题，影响的是**所有服务的所有变更**——不能创建、不能删除、不能扩缩容、不能滚动发布。而错误日志往往只有一句 `etcdserver: request timed out`。

## 0.1 一个 200 毫秒的连锁反应

```text
14:20:03  etcd 所在节点的磁盘开始做 RAID 重建，写延迟从 1ms 涨到 280ms
14:20:15  etcd 的 WAL fsync 跟不上，leader 开始出现心跳延迟
14:20:31  follower 认为 leader 失联，触发选举
14:20:33  选举期间（约 2 秒）etcd 集群不可写
14:20:34  apiserver 的所有写请求返回 504
14:20:36  controller-manager 的 list/watch 断连，开始重新 list
14:20:38  kubelet 上报节点状态失败，节点变为 NotReady
14:20:45  大量 Pod 被判定为异常，开始重建
14:20:50  Pod 重建又要写 apiserver，apiserver 又打到 etcd
14:21:10  etcd 的请求队列堆积到 5000+，延迟涨到 5 秒
14:21:30  apiserver 的 inflight limit 打满，开始拒绝新请求
14:22:00  全站业务开始受影响：健康检查失败、服务发现失效
```

**起点是“磁盘慢了 280ms”，终点是“全站故障”。中间没有任何一步是“错误的”，全是系统在按设计响应。**

## 0.2 控制面的四个组件与它们的依赖

```text
┌──────────────────────────────────────────────────┐
│  kubectl / CI / 各种 controller                    │
└───────────────────┬──────────────────────────────┘
                    │
         ┌──────────▼──────────┐
         │     kube-apiserver   │  ← 无状态，可水平扩展
         │  认证 → 授权 → 准入    │
         └──────────┬──────────┘
                    │
         ┌──────────▼──────────┐
         │        etcd          │  ← 有状态，Raft，奇数节点
         │  唯一的数据源          │
         └──────────┬──────────┘
                    │ watch
    ┌───────────────┼───────────────┐
    │               │               │
┌───▼────────┐ ┌────▼─────────┐ ┌──▼──────────┐
│ scheduler  │ │ controller-  │ │  kubelet    │
│  选节点     │ │  manager     │ │  (每节点)    │
└────────────┘ └──────────────┘ └─────────────┘
```

| 组件 | 有状态 | 挂了会怎样 | 恢复难度 |
|---|---|---|---|
| **etcd** | **是** | 全集群不可写，只读都可能失败 | **高**（要恢复数据） |
| apiserver | 否 | 无法访问集群；多副本时影响小 | 低 |
| scheduler | 否 | 新 Pod 一直 Pending，已有 Pod 不受影响 | 低 |
| controller-manager | 否 | 自愈失效（Pod 挂了不重建），已有 Pod 不受影响 | 低 |
| kubelet | 是（节点级） | 该节点上的容器失去管理 | 中 |

**关键认知：只有 etcd 是有状态且不可替代的。** 其他组件都可以“重启就恢复”。所以控制面运维的重心，八成在 etcd。

## 0.3 控制面故障的五个典型症状

### 症状一：所有变更操作超时

```bash
kubectl get pods
# Error from server (Timeout): the server was unable to return a response in the time allotted

kubectl create -f deploy.yaml
# Error from server (InternalError): an error on the server ("...") has prevented the request from succeeding
```

```text
原因排序：
① etcd 慢或不可用（最常见）
② apiserver 的 inflight 请求打满
③ apiserver 到 etcd 的网络问题
④ etcd 的 db 太大（> 8GB），查询变慢
```

### 症状二：读也不通

```bash
kubectl get nodes
# Unable to connect to the server: net/http: TLS handshake timeout
```

```text
读也不通说明：
① apiserver 全挂（所有副本）
② 或者负载均衡/LB 出问题
③ 或者网络分区
```

### 症状三：Pod 卡在 Terminating / Pending

```bash
kubectl get pods | grep -E 'Terminating|Pending'
```

```text
Terminating 卡住：
  → finalizer 阻塞，或者 apiserver 写不进去（删除要写 etcd）
  → 大量出现说明 etcd 有问题

Pending：
  → scheduler 挂了，或者资源真的不足
  → 看 kubectl describe pod 的 Events
```

### 症状四：节点变 NotReady，但不恢复

```bash
kubectl get nodes
# NAME     STATUS     ROLES    AGE   VERSION
# node-1   NotReady   worker   30d   v1.28.3
```

```text
kubelet 上报状态要经过 apiserver → etcd
如果是 etcd 卡住，所有节点会**同时**变 NotReady
→ 这就是"全集群僵住"的标志性现象
```

### 症状五：controller 不干活

```text
Deployment 更新了镜像，但 Pod 不滚动
删除的 Pod 又被重建
Service 的 Endpoints 不更新

→ controller-manager 的 watch 断了或者卡住
```

## 0.4 这本书怎么读

| 部分 | 讲什么 | 什么时候看 |
|---|---|---|
| 一、etcd | Raft、quorum、性能、快照、碎片、备份恢复 | **控制面出问题先看这里** |
| 二、apiserver | 请求链路、认证授权准入、限流、审计、扩展 | 权限问题、429、变更慢 |
| 三、调度与控制器 | scheduler 打分、抢占、亲和、controller 工作原理 | Pod Pending、自愈失效 |
| 四、节点与控制面运维 | kubelet、证书、升级、多控制面、节点故障 | 日常运维 |
| 五、规模与稳定性 | 大规模集群调优、监控、SLO、容量 | 从“能跑”到“敢扩” |
| 六、收尾 | 速查表 + 一次完整的控制面事故复盘 | 随时翻 |

**如果你只有一个小时**：读第 1 章（etcd 的 quorum）、第 2 章（etcd 性能三要素）、第 14 章（证书）、第 20 章（速查表）。

::: tip 一句话记住
控制面的所有问题最终都归结为三个数字：**etcd 的 fsync 延迟、apiserver 的 inflight 请求数、controller 的 workqueue 深度**。
三个数字都在正常范围，控制面就是健康的；任何一个异常，先查它，不要先查业务。
:::

::: warn 小心踩坑
- **etcd 节点的磁盘不能用网络存储**（NFS/Ceph RBD），fsync 延迟会毁掉整个集群。
- **etcd 节点数必须是奇数**，2 个节点比 1 个更脆弱（quorum 要求 2 个都在）。
- **证书过期是“定时炸弹”**，kubeadm 默认 1 年，很多人不知道。
- **`kubectl get` 慢不等于集群慢**，可能是 apiserver 的 LIST 请求太大（比如 `get pods -A` 在大集群上）。
- **etcd 的 db 超过 8GB 后性能明显下降**，需要 compact + defrag。
:::

::: note 补充说明
这本书以 Kubernetes 1.28+ 为准，控制面组件都以静态 Pod 形式部署（kubeadm 默认）。如果你用的是托管 K8s（EKS/ACK/TKE），etcd 和 apiserver 你看不到，但**症状和排查思路完全一样**——只是能从云厂商控制台看到部分指标。第 16 章末尾会讲托管场景下还能做什么。
:::

::: do 动手试试
在动手之前，先测一下你手上集群的三个数字：

```bash
# ① etcd 的 fsync 延迟（最重要的一个指标）
kubectl -n kube-system exec etcd-<node> -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status --write-out=table
# 关注 RAFT TERM / RAFT INDEX / DB SIZE / IS LEADER

# ② 更直接：看 etcd 的 WAL fsync 直方图
kubectl -n kube-system exec etcd-<node> -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status

# ③ apiserver 的 inflight
kubectl get --raw /metrics | grep apiserver_current_inflight_requests

# ④ controller 的队列
kubectl get --raw /metrics | grep workqueue_depth
```

如果 ① 的 DB SIZE 超过 2GB，或者 ③ 的 inflight 经常接近 400/600 的上限，这本书后面的章节你需要重点看。
:::
