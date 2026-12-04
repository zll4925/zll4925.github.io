# 第 12 章　存储：数据比 Pod 活得久

K8s 的所有设计都假设"Pod 会死"，但数据不能跟着死。存储这一层要解决的问题是：**让数据的生命周期独立于 Pod。**

这一章从"临时存储"讲到"生产数据库跑在 K8s 上"，最后给一份挂载失败的完整排查表。

## 12.1 先分清三类存储

| 类型 | 生命周期 | 例子 | 用途 |
|---|---|---|---|
| **临时（Ephemeral）** | 跟 Pod 同生共死 | `emptyDir`、`configMap`、`secret` | 缓存、临时文件、配置 |
| **半持久（节点本地）** | 跟节点同生共死 | `hostPath`、`local` PV | 高性能场景（需自己做副本） |
| **持久（网络）** | 独立于 Pod 和节点 | 云盘、NFS、Ceph、Cinder | 数据库、需要持久化的业务 |

**选错类型的后果**：把数据库数据放 `emptyDir`，Pod 一重建数据就没了——而且没有任何报错，因为 K8s 认为这就是"临时"的正确行为。

## 12.2 emptyDir：最常用也最容易误用

```yaml
volumes:
- name: cache
  emptyDir:
    sizeLimit: 1Gi        # 强烈建议加，否则可能写满节点磁盘
```

三种 `medium`：

| medium | 存哪 | 速度 | 注意 |
|---|---|---|---|
| 默认（不写） | 节点磁盘（通常在 `/var/lib/kubelet/pods/`） | 中 | 写满会导致节点 DiskPressure |
| `Memory` | tmpfs（内存） | 极快 | **算在容器内存 limit 里**，超了 OOM |
| `HugePages-2Mi` | 大页内存 | 极快 | 特殊场景 |

`medium: Memory` 的陷阱：它占用的是**内存**，而且计入容器的 memory limit。一个 512Mi limit 的容器用 256Mi 的 tmpfs，业务只能用剩下的 256Mi，很容易 OOM。**用 tmpfs 时务必调大 memory limit。**

典型用途：多容器共享文件（主容器写日志，sidecar 读）、临时计算空间、initContainer 准备数据给主容器用。

## 12.3 PV / PVC / StorageClass 的关系

这三个对象的关系，用"申请办公室"类比最清楚：

```
StorageClass  = 装修标准清单（SSD / HDD / NFS，谁来提供）
PV            = 一间具体的办公室（已经建好，有地址和面积）
PVC           = 员工的申请单（我要 100G，SSD 标准）
Pod           = 员工本人（拿着申请单入住）
```

流程：

```
① 管理员创建 StorageClass（或用云厂商默认的）
② 用户创建 PVC，声明"我要 100Gi，storageClassName: ssd"
③ 动态供给：CSI 驱动自动创建一个 100Gi 的云盘（PV），并绑定到 PVC
④ 用户创建 Pod，挂载这个 PVC
⑤ kubelet 调用 CSI，把云盘挂到节点，再 bind mount 进容器
```

**静态供给**（管理员手动建 PV）现在很少用了，除非是 NFS 或特殊存储。

```yaml
# StorageClass 示例（AWS EBS）
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: ssd
  annotations:
    storageclass.kubernetes.io/is-default-class: "true"
provisioner: ebs.csi.aws.com
parameters:
  type: gp3
  iops: "3000"
  throughput: "125"
reclaimPolicy: Delete
allowVolumeExpansion: true
volumeBindingMode: WaitForFirstConsumer
```

四个关键字段：

**`reclaimPolicy`**：
- `Delete`（动态供给默认）：PVC 删了，云盘也删。**数据一起没**。
- `Retain`：PVC 删了，PV 保留（`Released` 状态），需要手动清理。

**`allowVolumeExpansion`**：能否在线扩容。云盘基本都支持，但**只能扩不能缩**。

**`volumeBindingMode`**：
- `Immediate`：PVC 一创建就分配 PV（可能在错误的可用区）；
- `WaitForFirstConsumer`：**等 Pod 调度后再分配**，保证 PV 和 Pod 在同一个可用区。**跨 AZ 集群必须用这个**，否则会出现"Pod 调度到 A 区，云盘在 B 区，挂不上"。

**`mountOptions`**：文件系统挂载参数，比如 NFS 的 `nfsvers=4.1`、`hard`、`timeo=600`。

## 12.4 访问模式：很多人误解的 RWO

```yaml
spec:
  accessModes:
  - ReadWriteOnce
```

| 模式 | 缩写 | 真实含义 |
|---|---|---|
| `ReadWriteOnce` | RWO | **单个节点**可读写（不是单个 Pod！） |
| `ReadOnlyMany` | ROX | 多个节点只读 |
| `ReadWriteMany` | RWX | 多个节点读写 |
| `ReadWriteOncePod` | RWOP | **单个 Pod** 可读写（1.22+，仅部分 CSI 支持） |

**最大的误解：RWO 不是"只能一个 Pod 用"。**

RWO 限制的是**节点**。同一个节点上的多个 Pod 可以同时挂载同一个 RWO 卷。所以：

- 同一个 Deployment 的 3 个副本如果在同一节点 → 都能挂上（但会互相写坏数据）；
- 分散到 3 个节点 → **后两个挂不上**，报 `Multi-Attach error`。

::: warn 最常见的存储事故：Deployment + RWO
```yaml
kind: Deployment
spec:
  replicas: 3            # ← 3 个副本
  template:
    spec:
      volumes:
      - name: data
        persistentVolumeClaim:
          claimName: my-data    # ← 同一个 PVC
```

滚动更新时，新 Pod 被调度到另一个节点，要挂同一个云盘 → `Multi-Attach error for volume ... Volume is already used by pod(s) on node X` → 新 Pod 卡在 `ContainerCreating`，发布卡死。

**这个错误有两个正确解法：**
1. 用 `StatefulSet` + `volumeClaimTemplates`，每个副本一个独立 PVC；
2. 或者用 `ReadWriteMany` 的存储（NFS/CephFS/EFS）。

绝对不要用 Deployment + 共享 RWO 卷跑多副本。
:::

## 12.5 PV 的生命周期

```
Available ──绑定──> Bound ──PVC 删除──> Released ──手动清理──> Available
```

`Released` 状态的 PV **不能直接被新 PVC 使用**，因为里面还有旧数据。要复用必须：

```bash
# 方式一：删掉 PV 让 CSI 重建（数据没了）
kubectl delete pv pvc-xxxx

# 方式二：保留数据，手动清除 claimRef
kubectl patch pv pvc-xxxx -p '{"spec":{"claimRef":null}}'
# 然后 PV 变回 Available，可以被新 PVC 绑定（数据还在）
```

方式二常用于"误删 PVC 但数据要保住"的救援场景。

::: tip 一句话记住
**`Retain` + 手动清 claimRef 是数据救援的标准姿势。生产上的数据库 PVC，StorageClass 一律用 `Retain`。**
:::

## 12.6 扩容、快照、迁移

**扩容**（只能扩，不能缩）：

```bash
kubectl patch pvc data-db-0 -p '{"spec":{"resources":{"requests":{"storage":"200Gi"}}}}'
kubectl get pvc data-db-0 -w     # 状态会经过 Resizing
```

前提：StorageClass 有 `allowVolumeExpansion: true`，且 CSI 支持。有些云盘需要重启 Pod 才生效（文件系统扩容时机不同）。

**快照**（需要 CSI 支持 VolumeSnapshot）：

```yaml
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata:
  name: db-snapshot-20241203
spec:
  volumeSnapshotClassName: csi-snapclass
  source:
    persistentVolumeClaimName: data-db-0
---
# 从快照恢复
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: data-db-0-restored
spec:
  dataSource:
    name: db-snapshot-20241203
    kind: VolumeSnapshot
    apiGroup: snapshot.storage.k8s.io
  accessModes: ["ReadWriteOnce"]
  resources:
    requests: {storage: 100Gi}
```

**这是 K8s 上做数据库备份的正确方式**（比 `mysqldump` 快得多，且一致）。但要注意：**快照是块设备级别的，必须保证文件系统一致**——要么停写，要么用数据库的 `FLUSH TABLES WITH READ LOCK`。

**迁移**：跨集群迁移 PVC 没有原生方案，通常靠：
1. 快照 + 跨区复制（云厂商能力）；
2. `velero` 备份恢复；
3. 应用层导出导入（最可靠）。

## 12.7 StatefulSet 的存储到底安不安全

回到第 5 章的问题：`kubectl delete sts db` 之后，数据还在吗？

**在。** 因为 PVC 不会被自动删除（这是 StatefulSet 的刻意设计）。但：

- 如果你删了 **Namespace**，PVC 会跟着删（Namespace 删除会删所有对象），云盘也会被删（如果 `reclaimPolicy: Delete`）；
- 如果你用了 Helm，`helm uninstall` 默认也不删 PVC（除非加 hook）。

::: warn 三个"数据没了"的真实场景
1. **删 Namespace**：`kubectl delete ns prod` → 所有 PVC 删除 → `Delete` 策略的云盘全部销毁。**这是最常见的生产数据丢失原因。**
2. **Helm 的 `--force` 重装**：某些 chart 会用 `helm.sh/hook: pre-install` 清理 PVC。
3. **StatefulSet 缩容再扩容**：缩到 0 时 PVC 保留（数据在），但如果中间有人删了 PVC，再扩回来就是空盘，数据库会以"全新实例"启动——**如果是主从架构，可能导致主从数据不一致且无人发现**。

防护措施：
- 生产 Namespace 加 `ResourceQuota` 和删除保护（RBAC 限制 delete）；
- 数据库的 StorageClass 用 `Retain`；
- 定期做**恢复演练**（备份不验证等于没有备份）。
:::

## 12.8 挂载失败排查表

Pod 卡在 `ContainerCreating`，`kubectl describe pod` 的 Events 里会出现下面这些。**每一种的修法完全不同**：

| Event 关键词 | 根因 | 修法 |
|---|---|---|
| `FailedMount: timeout expired waiting for volumes to attach or mount` | 云盘挂载超时 | 查 CSI 驱动、查云厂商 API 限额 |
| `Multi-Attach error for volume` | RWO 卷被别的节点占用 | 删掉旧 Pod / 用 StatefulSet |
| `Unable to attach or mount volumes: unmounted volumes=[data]` | 笼统错误，看下面的详细行 | 继续往下读 Events |
| `persistentvolumeclaim "xxx" not found` | PVC 不存在或名字错 | `kubectl get pvc -n <ns>` |
| `pod has unbound immediate PersistentVolumeClaims` | PVC 没绑定 | 查 SC 是否存在、容量是否够 |
| `no matches for kind "StorageClass"` | SC 名字拼错 | `kubectl get sc` |
| `Volume is already exclusively attached` | 同上，独占卷冲突 | 同上 |
| `MountVolume.SetUp failed: mount failed: exit status 32` | 文件系统损坏 / 权限问题 | 看节点 `dmesg`，可能需要 `fsck` |
| `failed to provision volume: rpc error: ... quota exceeded` | 云盘配额满 | 提配额 / 清理无用 PV |
| `Permission denied` 写文件失败 | 容器 UID 和卷属主不匹配 | 设 `fsGroup` 或 initContainer 改权限 |

**权限问题的标准解法**：

```yaml
spec:
  securityContext:
    fsGroup: 10001              # 卷会被 chown 到 10001:10001
    fsGroupChangePolicy: "OnRootMismatch"    # 只在根目录属主不对时才改（大卷加速）
  containers:
  - name: app
    securityContext:
      runAsUser: 10001
      runAsGroup: 10001
```

`fsGroup` 的作用：kubelet 挂载卷后，递归把卷的组改成 `fsGroup`，并给组加读写权限。**没有它，非 root 容器写 PVC 会 Permission denied。**

`fsGroupChangePolicy: OnRootMismatch` 很重要：默认 `Always` 会**递归 chown 整个卷**，一个 1TB 的卷可能要几十分钟，Pod 一直卡在 `ContainerCreating`。这个坑在大数据卷上极其常见。

## 12.9 hostPath 与 local PV：能用但要小心

```yaml
volumes:
- name: data
  hostPath:
    path: /data/app
    type: DirectoryOrCreate
```

`hostPath` 的问题：

1. **Pod 换节点，数据就没了**（因为路径是本地的）；
2. **没有隔离**，Pod 可以读写节点上的任意路径（安全风险）；
3. **多副本会写冲突**（如果调度到同一节点）；
4. **PSA 的 `baseline` 政策会限制某些 hostPath**。

**local PV** 是更规范的版本：

```yaml
apiVersion: v1
kind: PersistentVolume
metadata:
  name: local-pv-1
spec:
  capacity: {storage: 500Gi}
  accessModes: ["ReadWriteOnce"]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: local-storage
  local:
    path: /mnt/disks/ssd1
  nodeAffinity:                  # 必须绑定节点
    required:
      nodeSelectorTerms:
      - matchExpressions:
        - {key: kubernetes.io/hostname, operator: In, values: ["node1"]}
```

local PV 的性能最好（本地 SSD），但**没有冗余**——节点坏了数据就没了。所以只适合：
- 有上层副本的分布式存储（Ceph、MinIO、Kafka）；
- 能接受数据丢失的缓存。

## 12.10 数据库跑在 K8s 上：能做，但有前提

这是争议话题。结论：**可以，但要满足四个条件**。

| 条件 | 说明 |
|---|---|
| **本地 SSD 或高性能云盘** | 网络存储的 IOPS 和延迟撑不住 OLTP |
| **StatefulSet + 独立 PVC** | 每个实例独立卷，不能共享 |
| **反亲和 + PDB** | 主从不能在同一节点，维护时不能同时挂 |
| **有专业的 DBA** | K8s 不会替你处理主从切换、备份验证、参数调优 |

**不适合放 K8s 的情况**：
- IOPS 要求极高（> 100k）；
- 单实例数据量巨大（TB 级，恢复时间不可接受）；
- 团队没有 K8s 排障能力。

**适合的情况**：
- 中小规模（< 1TB）、IOPS 要求中等；
- 用 Operator 管理（如 CloudNativePG、Vitess、Percona Operator），把主从切换、备份、扩缩容都自动化；
- 云上的托管数据库更省心——**能用 RDS 就用 RDS，别自己搭**。

::: tip 一句话记住
**K8s 擅长管"无状态"，"有状态"要靠 Operator 补。数据库上 K8s 的门槛不在 K8s，而在你对数据库本身的理解。**
:::

## 12.11 一份存储选型表

| 场景 | 推荐 | 理由 |
|---|---|---|
| 日志/缓存临时文件 | `emptyDir` + `sizeLimit` | 简单，随 Pod 销毁 |
| 配置文件 | `ConfigMap` 挂载 | 可热更新（不用 subPath） |
| Web 静态资源 | 对象存储 + CDN，或 NFS RWX | 多副本共享 |
| 应用上传文件 | 对象存储（S3/OSS） | 别用 PVC，扩容和迁移都麻烦 |
| 数据库 | 云盘 + StatefulSet + Retain | 性能 + 数据安全 |
| 大数据/ML 训练数据 | 对象存储 + CSI 挂载，或 JuiceFS | 容量大、多节点共享 |
| 高性能缓存 | local PV / hostPath + 应用层副本 | 延迟最低 |

::: do 动手试试
观察一次完整的 PV 生命周期，并制造一次 Multi-Attach 错误：

```bash
# 前提：集群有默认 StorageClass（kind 自带 standard）
kubectl get sc

# ① 创建 PVC，看它从 Pending 变 Bound
kubectl apply -f - <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: demo}
spec:
  accessModes: ["ReadWriteOnce"]
  resources: {requests: {storage: 1Gi}}
EOF
kubectl get pvc demo -w

# ② 删 PVC，看 PV 变成什么状态
kubectl get pv
kubectl delete pvc demo
kubectl get pv          # 如果是 Delete 策略，PV 会消失

# ③ 制造 Multi-Attach（需要至少两个节点）
kubectl create deploy ma --image=nginx --replicas=2
kubectl set volume deploy/ma --add --name=data --type=pvc --claim-name=demo2 --mount-path=/data
# 观察两个 Pod 是否都 Running，若有跨节点会 Multi-Attach
kubectl describe pod -l app=ma | grep -A3 "Multi-Attach"
```

如果集群只有一个节点，Multi-Attach 不会出现（因为 RWO 允许同节点多 Pod）。**这正好证明了 RWO 限制的是节点，不是 Pod。**
:::

第三部分结束。下一部分进入安全：为什么"给了 Pod 创建权限就等于给了 root"，以及多租户到底能不能隔离。
