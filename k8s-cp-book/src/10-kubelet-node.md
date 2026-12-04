<!-- part: 四、节点与控制面运维 -->

# 第 10 章　kubelet 与节点生命周期

> 节点从加进集群到被驱逐，是一条有七个阶段的生命周期。每个阶段都有对应的超时参数，这些参数默认值是一套整体设计，**改一个就要改一串**。这一章把所有相关参数排成一张表，讲清楚为什么不能只改一个。

## 10.1 节点状态机的完整参数链

```text
kubelet 正常运行
  │ 每 --node-status-update-frequency=10s 上报一次 Node.status
  │ 每 --node-lease-duration-seconds=40s 续约一次 Lease（1.17+ 用 Lease 心跳）
  ▼
网络断了 / kubelet 卡住
  │ 心跳停止
  │ 40 秒内没有续约 → Lease 过期
  ▼
node-lifecycle-controller 发现
  │ 等 --node-monitor-grace-period=40s（这个开始计时是从最后一次心跳算）
  ▼
Node 被标记 Ready=Unknown，打上 taint:
  node.kubernetes.io/unreachable:NoExecute
  │ 再等 --node-monitor-period=5s 的扫描周期
  ▼
Pod 被标记为要驱逐（eviction）
  │ 等 --pod-eviction-timeout（默认 5 分钟，但 1.13+ 由 taint 的
  │   tolerationSeconds 控制，默认 300s）
  ▼
Pod 被删除，重新调度到其他节点
```

**总时间**：`40s（心跳超时）+ 300s（驱逐容忍）= 约 340 秒 ≈ 5.7 分钟`

```text
这个 5.7 分钟是 K8s 的"节点故障发现到业务恢复"的默认时间。
很多人抱怨"节点挂了，Pod 5 分钟才重建"——这是设计，不是 bug。
```

**为什么不能简单调小**：

```text
假设你把 --node-monitor-grace-period 从 40s 调到 10s：

  网络抖动 11 秒 → 节点被标记 NotReady → 所有 Pod 被驱逐
  → Pod 在其他节点重建 → 网络恢复 → 原节点上的 Pod 又活了
  → 出现"双活"：同一个 StatefulSet 的两个相同序号的 Pod
  → 数据损坏

这个风险在没有"节点真的挂了"的时候是纯损失。
```

**正确的调法**：

```text
如果要缩短故障恢复时间：
  不要调 --node-monitor-grace-period
  而是调 taint 的 tolerationSeconds（用自定义 taint，或者改 Deployment 的 tolerations）

示例：给延迟敏感的服务配短的驱逐时间
  tolerations:
  - key: node.kubernetes.io/unreachable
    operator: Exists
    effect: NoExecute
    tolerationSeconds: 30        # ← 只改这个

  这样这个 Pod 在节点失联 30 秒后就被驱逐
  其他 Pod 仍然用默认 300 秒
```

## 10.2 节点生命周期七阶段

| 阶段 | 触发 | Node Condition | 相关参数 |
|---|---|---|---|
| 1. 注册 | kubelet 启动，带 `--register-node` | 无 | `--register-with-taints` |
| 2. 就绪 | CNI 就绪、运行时就绪 | `Ready=True` | `--node-status-update-frequency` |
| 3. 打污点 | 初始化未完成 | `NodeNotReady` | 云厂商的 `node.cloudprovider.kubernetes.io/uninitialized` |
| 4. 可调度 | 去除 taint | `Ready=True` | — |
| 5. 不可调度 | 维护 | `Ready=True` + `spec.unschedulable` | `kubectl cordon` |
| 6. 失联 | 心跳超时 | `Ready=Unknown` | `--node-monitor-grace-period` |
| 7. 移除 | 删除 Node 对象 | — | `kubectl delete node` |

```bash
# cordon 与 drain 的区别（很多人搞混）
kubectl cordon node-1      # 只标记 unschedulable，不驱逐现有 Pod
kubectl drain node-1       # cordon + 驱逐现有 Pod（除了 DaemonSet、mirror pod）
kubectl drain node-1 --ignore-daemonsets --delete-emptydir-data --force
```

```text
drain 会阻塞的情况（必须加参数）：
  DaemonSet 的 Pod              → --ignore-daemonsets
  有 emptyDir 的 Pod            → --delete-emptydir-data
  没有 controller 管理的 Pod     → --force
  有 local-storage 的 PVC        → 无法绕过，只能手动处理
  PDB 阻止驱逐                  → 等 PDB 满足，或者 --disable-eviction（危险）
```

::: warn 小心踩坑
- **`drain` 卡住 90% 是因为 PDB**。`kubectl drain` 会一直重试直到 PDB 满足，或者超时。
- **`--force` 会删除裸 Pod**（没有 controller 的），这些 Pod 永远回不来。删之前先 `kubectl get pods --field-selector spec.nodeName=node-1 -o json | jq '[.items[] | select(.metadata.ownerReferences==null)]'`。
- **`drain` 之后再 `uncordon`，被驱逐的 Pod 不会自动回来**（DaemonSet 的会）。Deployment 的 Pod 会散布在不断扩缩容中重新平衡。
:::

## 10.3 kubelet 的关键参数

```bash
# 查看当前的 kubelet 配置
kubectl get --raw "/api/v1/nodes/<node>/proxy/configz" | jq .
# 或者直接在节点上看
cat /var/lib/kubelet/config.yaml
```

```yaml
apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration

# ── 心跳与状态 ──
nodeStatusUpdateFrequency: 10s
nodeStatusReportFrequency: 5m         # NotReady 之后才用这个
nodeLeaseDurationSeconds: 40

# ── 驱逐 ──
evictionHard:
  memory.available: "100Mi"           # 绝对阈值
  nodefs.available: "10%"
  imagefs.available: "15%"
  pid.available: "10%"
evictionSoft:
  memory.available: "500Mi"
  nodefs.available: "15%"
evictionSoftGracePeriod:
  memory.available: "1m30s"
  nodefs.available: "1m30s"
evictionPressureTransitionPeriod: 5m
evictionMaxPodGracePeriod: 90

# ── 镜像 ──
imageGCHighThresholdPercent: 85
imageGCLowThresholdPercent: 80
imageMinimumGCAge: 2m

# ── 运行时 ──
containerRuntimeEndpoint: unix:///run/containerd/containerd.sock
serializeImagePulls: false             # 允许并行拉镜像
maxPods: 110
podPidsLimit: 4096

# ── 日志 ──
containerLogMaxSize: 50Mi
containerLogMaxFiles: 5

# ── PLEG ──
# housekeeping-interval 在 kubelet 启动参数里
```

```bash
# PLEG 相关参数（在启动参数里，不在 config.yaml）
--housekeeping-interval=10s
--pod-max-pids=4096
```

## 10.4 节点磁盘压力：最常被忽略的驱逐原因

```bash
kubectl describe node node-1 | grep -A5 Conditions
# Conditions:
#   Type                 Status  LastHeartbeatTime    Reason
#   ----                 ------  -----------------    ------
#   MemoryPressure       False   2024-11-20T06:12:33Z  KubeletHasSufficientMemory
#   DiskPressure         True    2024-11-20T06:12:33Z  KubeletHasDiskPressure  ←
#   PIDPressure          False   2024-11-20T06:12:33Z  KubeletHasSufficientPID
#   Ready                True    2024-11-20T06:12:33Z  KubeletReady
```

```text
DiskPressure=True 的三种成因：

① nodefs（/var/lib/kubelet 所在分区）不足
   → emptyDir、日志、Pod 卷
② imagefs（容器运行时存储分区）不足
   → 镜像、可写层
③ inode 耗尽
   → 大量小文件（日志、node_modules、缓存）
   → df -h 显示有空间，但 df -i 满了

驱逐顺序（kubelet 按 QoS 和用量排序）：
  BestEffort → Burstable（超 limit 多的） → Guaranteed（最后）
```

```bash
# 排查
df -h                                  # 空间
df -i                                  # inode ← 关键！
du -sh /var/lib/kubelet/pods/* | sort -rh | head    # 哪个 Pod 吃盘
du -sh /var/log/pods/* | sort -rh | head
crictl images | wc -l                  # 镜像数量
crictl rmi --prune                     # 清理未使用镜像
```

**预防**：

```yaml
# ① 每个 Pod 的 emptyDir 必须限制大小
volumes:
- name: cache
  emptyDir:
    sizeLimit: 1Gi        # ← 没这个，一个 Pod 能写满整个节点

# ② 容器日志必须限制
# kubelet config: containerLogMaxSize + containerLogMaxFiles
# 或者用 logrotate

# ③ 镜像 GC 阈值要留足余量
imageGCHighThresholdPercent: 85
imageGCLowThresholdPercent: 80

# ④ 给节点留 reserved 资源
systemReserved:
  cpu: 500m
  memory: 1Gi
  ephemeral-storage: 10Gi
kubeReserved:
  cpu: 500m
  memory: 1Gi
  ephemeral-storage: 10Gi
```

::: warn 小心踩坑
- **`systemReserved` / `kubeReserved` 不配，kubelet 和系统进程会和业务抢资源**，节点在压力下变得极不稳定。
- **`ephemeral-storage` 的 requests/limits 要配**，否则 K8s 无法感知哪个 Pod 在吃盘，驱逐是"按用量排序"而不是"按 request"。
- **`df -h` 有空间但 `DiskPressure=True`——查 inode**。这是最反直觉的一种。
:::

## 10.5 节点维护的标准流程

```bash
# ── 维护前 ──
# ① 确认这个节点上没有不能动的 Pod
kubectl get pods -A --field-selector spec.nodeName=node-1 \
  -o json | jq -r '.items[] | select(.metadata.ownerReferences==null) | "\(.metadata.namespace)/\(.metadata.name)"'

# ② 检查 PDB 会不会阻止
kubectl get pdb -A -o wide | grep -v '0/0'

# ③ 标记不可调度（先 cordon，观察，再 drain）
kubectl cordon node-1

# ④ 观察 5 分钟，确认没有新 Pod 被调度上来
kubectl get pods -A -o wide --field-selector spec.nodeName=node-1 | wc -l

# ── 驱逐 ──
kubectl drain node-1 \
  --ignore-daemonsets \
  --delete-emptydir-data \
  --timeout=300s

# 如果卡住：看是哪个 Pod
kubectl get pods -A -o wide --field-selector spec.nodeName=node-1

# ── 做维护 ──
systemctl stop kubelet
# ... 换硬件、升级内核、扩磁盘 ...
systemctl start kubelet

# ── 恢复 ──
kubectl uncordon node-1
kubectl get nodes -w
```

```text
DaemonSet 的 Pod 在 drain 之后不会消失（--ignore-daemonsets）
它们仍然在节点上运行，节点维护期间会受影响。
如果要完全停掉，需要先改 DaemonSet 的 nodeSelector 排除这个节点。
```

## 10.6 节点故障后的处理决策树

```text
节点 NotReady
  │
  ├─ 能 SSH 上去吗？
  │    ├─ 能 → 看 kubelet 状态
  │    │        ├─ kubelet 挂了 → systemctl start kubelet
  │    │        ├─ kubelet 在跑 → 看 journalctl -u kubelet
  │    │        │      ├─ "PLEG is not healthy" → 重启 containerd
  │    │        │      ├─ "failed to update node status" → apiserver 问题
  │    │        │      └─ "x509: certificate expired" → 轮换 kubelet 证书
  │    │        └─ 磁盘满 → 清理（见 10.4）
  │    │
  │    └─ 不能 → 节点真的挂了
  │             ├─ 云上：直接删 Node 对象，让 ASG 拉起新节点
  │             └─ 物理机：等 5 分钟 Pod 被驱逐，然后维修
  │
  └─ 多个节点同时 NotReady？
       ├─ 是 → 大概率是 apiserver 或网络问题，不是节点问题
       │        → 先查控制面（第 1-5 章）
       └─ 否 → 单节点问题
```

```bash
# 多节点同时 NotReady 的快速判断
kubectl get nodes -o wide
# 如果 80% 的节点同时 NotReady，且时间戳相同 → 控制面问题

# 快速验证是不是 apiserver 的问题
kubectl get --raw /readyz?verbose

# 快速验证是不是网络（在各节点上）
for n in node-1 node-2 node-3; do
  ssh $n "curl -sk --max-time 3 https://apiserver-vip:6443/healthz && echo $n OK || echo $n FAIL"
done
```

## 10.7 节点证书：另一个定时炸弹

```bash
# kubelet 客户端证书（kubelet 访问 apiserver 用）
sudo openssl x509 -in /var/lib/kubelet/pki/kubelet-client-current.pem -noout -dates -subject

# kubelet 服务端证书（apiserver 访问 kubelet 用，比如 logs/exec）
sudo openssl x509 -in /var/lib/kubelet/pki/kubelet-server-current.pem -noout -dates -subject
```

```text
kubeadm 部署的节点：
  kubelet 客户端证书默认 1 年，但开启了自动轮换（RotateKubeletClientCertificate）
  → 会在 70%-90% 时自动续
  → 前提是 kubelet 能连上 apiserver

  kubelet 服务端证书 1 年，同样自动轮换
  → 但如果 kubelet 长期离线，证书过期后就再也起不来
  → 错误："x509: certificate has expired or is not yet valid"

控制面证书（apiserver/etcd/scheduler）：
  默认 1 年，不会自动轮换！
  → kubectl -n kube-system get pod 正常
  → 但一年后的某天，所有 kubectl 都失败
  → 这就是"证书过期"事故
```

```bash
# 检查所有证书的到期时间
sudo kubeadm certs check-expiration
```

```text
CERTIFICATE                EXPIRES                  RESIDUAL TIME   ...
admin.conf                 Nov 20, 2025 06:12 UTC   364d            ...
apiserver                  Nov 20, 2025 06:12 UTC   364d            ...
apiserver-etcd-client      Nov 20, 2025 06:12 UTC   364d            ...
etcd-healthcheck-client    Nov 20, 2025 06:12 UTC   364d            ...
etcd-peer                  Nov 20, 2025 06:12 UTC   364d            ...
etcd-server                Nov 20, 2025 06:12 UTC   364d            ...
front-proxy-client         Nov 20, 2025 06:12 UTC   364d            ...
```

```bash
# 续期（在到期前做）
sudo kubeadm certs renew all

# 然后重启控制面组件（静态 Pod 会自动重启）
# 或者手动：
sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.bak
sleep 20
sudo mv /etc/kubernetes/manifests.bak /etc/kubernetes/manifests

# kubeconfig 也要更新（renew all 会更新）
sudo cp /etc/kubernetes/admin.conf ~/.kube/config
```

**自动化**：

```yaml
# 用一个 CronJob 每天检查，剩余 30 天时告警
apiVersion: batch/v1
kind: CronJob
metadata:
  name: cert-check
  namespace: kube-system
spec:
  schedule: "0 8 * * *"
  jobTemplate:
    spec:
      template:
        spec:
          hostNetwork: true
          nodeSelector:
            node-role.kubernetes.io/control-plane: ""
          tolerations:
          - key: node-role.kubernetes.io/control-plane
            effect: NoSchedule
          containers:
          - name: check
            image: alpine:3.19
            command:
            - sh
            - -c
            - |
              apk add --no-cache openssl >/dev/null
              for f in /etc/kubernetes/pki/*.crt; do
                exp=$(openssl x509 -in "$f" -noout -enddate | cut -d= -f2)
                days=$(( ( $(date -d "$exp" +%s) - $(date +%s) ) / 86400 ))
                echo "$f expires in $days days"
                [ $days -lt 30 ] && echo "CRITICAL: $f expires in $days days"
              done
            volumeMounts:
            - name: pki
              mountPath: /etc/kubernetes/pki
              readOnly: true
          volumes:
          - name: pki
            hostPath:
              path: /etc/kubernetes/pki
          restartPolicy: OnFailure
```

::: tip 一句话记住
节点的三个"定时炸弹"：**磁盘（inode 比空间更容易满）、证书（1 年就过期）、心跳超时链（改一个要改一串）**。
节点运维做得好不好，就看这三个有没有被监控。
:::

::: note 补充说明
1.24 之后 kubelet 不再自动为 ServiceAccount 创建 Secret，改用 TokenRequest API 投射短期 token（ProjectedVolume）。如果应用里硬编码读 `/var/run/secrets/kubernetes.io/serviceaccount/token` 并且缓存很久，token 过期（默认 1 小时，可配）后会失效。正确做法是用 client-go 的自动刷新，或者手动重新读文件。
:::

::: do 动手试试
```bash
# 1. 检查全集群节点的三个炸弹
for n in $(kubectl get nodes -o jsonpath='{.items[*].metadata.name}'); do
  echo "=== $n"
  kubectl describe node $n | grep -E 'DiskPressure|MemoryPressure|PIDPressure' | head -3
done

# 2. 证书到期检查
sudo kubeadm certs check-expiration 2>/dev/null || \
  for f in /etc/kubernetes/pki/*.crt; do
    echo -n "$f  "; openssl x509 -in "$f" -noout -enddate
  done

# 3. 节点磁盘与 inode
for n in $(kubectl get nodes -o jsonpath='{.items[*].metadata.name}'); do
  echo "=== $n"
  ssh $n "df -h / | tail -1; df -i / | tail -1"
done

# 4. 看 kubelet 的驱逐记录
kubectl get events -A --field-selector reason=Evicted | tail -20
```
:::
