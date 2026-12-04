# 第 17 章　K8s 与云上的存储形态

存储的形态在容器时代发生了很大变化：**从"给机器配盘"变成"给 Pod 声明卷"**。

这一章讲清 K8s 的三类卷、PV 的生命周期，以及云上存储的选型与计费陷阱。

## 17.1 K8s 存储的三个层次

```text
Pod 声明 volume
     ↓
PVC（PersistentVolumeClaim）：我要 100Gi，ReadWriteOnce
     ↓ 绑定
PV（PersistentVolume）：实际的一块存储
     ↓ 由谁创建
StorageClass（+ CSI 驱动）：动态供给，自动创建云盘/NFS/对象
```

| 概念 | 谁写 | 说明 |
|---|---|---|
| volume | 开发者 | Pod 里声明"我要挂载一个卷" |
| PVC | 开发者 | 声明"需求"（大小、访问模式） |
| PV | 集群/StorageClass | 实际的存储资源 |
| StorageClass | 运维 | 定义"用哪种存储、什么参数" |

## 17.2 三种卷，三种语义

| 类型 | 生命周期 | 共享 | 适合 |
|---|---|---|---|
| **emptyDir** | 跟随 Pod | 同 Pod 内容器 | 临时缓存、多容器共享 |
| **hostPath** | 跟随节点 | 不跨节点 | 日志、监控数据（慎用） |
| **PVC** | 独立于 Pod | 视访问模式 | 数据库、持久化数据 |

**访问模式（accessModes）：**

| 模式 | 缩写 | 含义 | 典型支持 |
|---|---|---|---|
| ReadWriteOnce | RWO | 单节点读写 | 云盘、块存储 |
| ReadOnlyMany | ROX | 多节点只读 | NFS、CephFS |
| ReadWriteMany | RWX | 多节点读写 | NFS、CephFS、EFS |
| ReadWriteOncePod | RWOP | 单 Pod 读写 | 新版本支持 |

**最常见的误解："RWO 只能一个 Pod 挂"。**

准确说法是：**RWO 是"单节点"级别，同一节点上的多个 Pod 可以同时挂同一个 RWO 卷。** 这在 StatefulSet + 同一节点的场景下会造成数据冲突。

## 17.3 一份可以直接用的 StorageClass

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: fast-ssd
provisioner: disk.csi.cloud-provider.com
parameters:
  type: cloud_essd
  performanceLevel: PL1
reclaimPolicy: Retain          # 删除 PVC 后保留云盘（防止误删）
allowVolumeExpansion: true     # 允许扩容
volumeBindingMode: WaitForFirstConsumer   # 延迟绑定到有 Pod 的 AZ
mountOptions:
  - noatime
```

**三个参数特别重要：**

| 参数 | 值 | 理由 |
|---|---|---|
| `reclaimPolicy` | `Retain` | 删 PVC 时云盘保留，可手工恢复；`Delete` 会连盘一起删 |
| `allowVolumeExpansion` | `true` | 允许在线扩容 |
| `volumeBindingMode` | `WaitForFirstConsumer` | 避免"卷在 A 区、Pod 在 B 区"导致无法挂载 |

`WaitForFirstConsumer` 是最容易被忽略的一个：**默认的 `Immediate` 会在 PVC 创建时就绑定卷到某个 AZ，如果 Pod 调度到别的 AZ，就挂不上（跨 AZ 挂载云盘是不允许的）。**

## 17.4 PV 的生命周期与"卡住"

```text
Pending → Bound → (Pod 删除后) Released → (回收策略) Available / Deleted / Failed
```

| 状态 | 含义 | 处理 |
|---|---|---|
| `Pending` | 没有可用的 PV / 无法创建 | 看 StorageClass 是否存在、CSI 是否正常 |
| `Terminating` | 删除卡住 | 有 finalizer 未处理 |
| `Released` | PVC 已删，PV 还在 | `Retain` 策略下正常 |
| `Failed` | 回收失败 | 手工处理 |

**最经典的"卡住"：PVC 一直 `Terminating`。**

```bash
kubectl get pvc -n prod
# NAME      STATUS        VOLUME
# mysql-0   Terminating   pvc-xxxx

# 原因：Pod 还挂载着这个卷（或被 finalizer 保护）
kubectl get pod -n prod -o wide | grep mysql
# 或
kubectl patch pvc mysql-0 -n prod -p '{"metadata":{"finalizers":null}}'
```

**注意：强行删 finalizer 可能导致云盘泄漏（云上还有一块盘在用，K8s 里已经没有记录了）。**

## 17.5 挂载失败排查表

| 现象 | 原因 | 检查 |
|---|---|---|
| Pod `Pending`，事件报 `no volume plugin` | CSI 驱动未装 | `kubectl get csidriver` |
| `Multi-Attach error` | RWO 卷被别的节点挂着 | `kubectl get volumeattachment` |
| `Mount failed: exit status 32` | NFS 挂不上 | 在节点上手工 `mount -t nfs` |
| `Permission denied` | 容器用户与卷的 UID 不匹配 | 用 `fsGroup` 或 `securityContext` |
| 挂载成功但读写失败 | SELinux / 只读挂载 | `mount -o rw`、`securityContext` |
| 扩容后 `df` 不变 | 文件系统未扩 | 看 CSI 是否支持 `NodeExpand` |

一个常见的 UID 问题：

```yaml
spec:
  securityContext:
    fsGroup: 999             # 卷的组会变成 999
  containers:
    - name: mysql
      securityContext:
        runAsUser: 999
        runAsGroup: 999
```

**`fsGroup` 会被 CSI 用来 chown 卷，所以必须在 Pod spec 里声明，而不是在镜像里。**

## 17.6 云上存储的选型

| 云盘类型 | IOPS（标称） | 延迟 | 价格（相对） | 适合 |
|---|---|---|---|---|
| 普通云盘 | 2000 | 5ms | 1× | 日志、测试 |
| 高效云盘 | 5000 | 2ms | 2× | 一般业务 |
| SSD 云盘 | 25000 | 0.5ms | 6× | 数据库 |
| ESSD PL0 | 10000 | 0.2ms | 5× | 业务库 |
| ESSD PL1 | 50000 | 0.2ms | 10× | 核心库 |
| ESSD PL3 | 1000000 | 0.1ms | 40× | 高并发核心 |

**关键：云盘的 IOPS/带宽是"性能等级"决定的，不是靠"买更大容量"自动获得**（部分云厂商有"容量越大 IOPS 越高"的阶梯，但上限受性能等级限制）。

## 17.7 云存储的三个计费陷阱

| 陷阱 | 说明 | 规模 |
|---|---|---|
| **快照存储费** | 增量快照长期不删 | 常常超过云盘本身费用 |
| **跨 AZ 流量费** | 读副本、备份跨区 | 大流量业务可达数万/月 |
| **闲置云盘** | Pod 删了但 PVC 保留（Retain） | 大量"孤儿盘" |

检查闲置云盘的脚本思路：

```bash
# 找出所有 PV 及其状态
kubectl get pv -o custom-columns=NAME:.metadata.name,STATUS:.status.phase,SIZE:.spec.capacity.storage

# Released 的 PV 对应的云盘就是"没人用但在计费"的
```

## 17.8 一个真实的 K8s 存储事故

**现象**：某 MySQL StatefulSet 在节点迁移后无法启动，Pod 一直 `ContainerCreating`。

**排查**：

```bash
kubectl describe pod mysql-0 -n prod
# Multi-Attach error for volume "pvc-xxxx"
# Volume is already used by pod(s) mysql-0 on node-2
```

**原因**：旧节点已经不可达（网络分区），kubelet 无法正常解挂云盘，`volumeattachment` 一直存在。新节点挂不上。

**解决**：

```bash
# 确认旧节点真的没了
kubectl get node node-2
# 强制删除 volumeattachment
kubectl delete volumeattachment <name>
# 再删 Pod，让它重新调度
```

**预防**：给 Pod 加 `terminationGracePeriodSeconds` 与 `forceDelete` 策略；或者在 StatefulSet 上用支持多挂载的存储（如 Ceph RBD 的 `RWX` 模式）。

::: tip 一句话记住
**K8s 存储的三个坑：`reclaimPolicy`、`volumeBindingMode`、`Multi-Attach`。** 记住这三个，80% 的卷问题都能定位。
:::

## 17.9 这一章要记住的四件事

1. RWO 是"单节点"级别，不是"单 Pod"。
2. `WaitForFirstConsumer` 避免跨 AZ 挂载失败。
3. `reclaimPolicy: Retain` 防止删 PVC 连带删盘。
4. 云存储的账单大头常常是快照和流量，不是云盘本身。
