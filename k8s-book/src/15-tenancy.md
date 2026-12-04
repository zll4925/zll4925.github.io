# 第 15 章　多租户：Namespace 不是安全边界

很多团队的做法是：一个集群，每个团队一个 Namespace，用 RBAC 隔开。然后认为"这样就隔离了"。

**这是错的。** 一个只有 `edit` 权限的租户，可以在 3 分钟内拿到节点 root，然后读别的租户的 Secret、抓别的租户的流量。

这一章讲清楚隔离的真实边界在哪，以及不同安全要求下该怎么选。

## 15.1 为什么"能创建 Pod"约等于"节点 root"

三个真实可行的路径：

**路径一：hostPath 挂载**

```yaml
volumes:
- name: host
  hostPath: {path: /}
```

Pod 跑起来后：`chroot /host` → 你就是节点 root。可以读 `/var/lib/kubelet/` 下所有 Pod 的配置、读 `/etc/kubernetes/` 的证书、改 kubelet 配置。

**路径二：hostPID + nsenter**

```yaml
spec:
  hostPID: true
  containers:
  - name: pwn
    image: alpine
    command: ["nsenter","-t","1","-m","-u","-i","-n","--","sh"]
    securityContext: {privileged: true}
```

直接进入宿主机的 PID 1（systemd 或 kubelet）的命名空间。

**路径三：ServiceAccount 提权**

如果租户的 SA 有 `create pods` 权限，而且这个 SA 的文件被挂载进了 Pod，那攻击者可以用这个 token 创建**一个带 hostPath 的 Pod**——因为"创建 Pod"这个权限本身没有限制"创建什么样的 Pod"。

**这就是为什么第 14 章的 PSA 如此重要**：它限制的不是"能不能创建 Pod"，而是"能创建什么样的 Pod"。

## 15.2 三种租户模型

选模型之前先问一句：**租户之间是"同事"还是"客户"？**

| 模型 | 隔离强度 | 成本 | 适合 |
|---|---|---|---|
| **Namespace 级** | 弱（需要 PSA + NetworkPolicy + Quota 补齐） | 最低 | 同一公司的不同团队 |
| **集群级** | 强 | 高（每个集群一套控制面） | 不同公司、强合规要求 |
| **虚拟集群（vCluster）** | 中（每个租户有自己的 apiserver，共享节点） | 中 | 想要"看起来是独立集群"的体验 |

### Namespace 级：必须配齐四件套

单靠 Namespace + RBAC 是不够的。要真正可用，至少需要：

```yaml
# ① 安全策略：禁止逃逸
apiVersion: v1
kind: Namespace
metadata:
  name: tenant-a
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
# ② 资源配额：防止饿死别人
apiVersion: v1
kind: ResourceQuota
metadata: {name: quota, namespace: tenant-a}
spec:
  hard:
    requests.cpu: "20"
    requests.memory: 40Gi
    limits.cpu: "40"
    limits.memory: 80Gi
    pods: "100"
    services.loadbalancers: "2"
    persistentvolumeclaims: "20"
---
# ③ 默认限制：防止单个 Pod 吃满
apiVersion: v1
kind: LimitRange
metadata: {name: limits, namespace: tenant-a}
spec:
  limits:
  - type: Container
    default: {cpu: "500m", memory: "512Mi"}
    defaultRequest: {cpu: "100m", memory: "128Mi"}
    max: {cpu: "4", memory: "8Gi"}
---
# ④ 网络隔离：默认拒绝
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: default-deny, namespace: tenant-a}
spec:
  podSelector: {}
  policyTypes: ["Ingress", "Egress"]
  egress:
  - ports:
    - {protocol: UDP, port: 53}
    - {protocol: TCP, port: 53}
```

### 还缺什么：Namespace 隔离的六个漏洞

即使配齐四件套，仍有这些漏洞：

| 漏洞 | 说明 | 补法 |
|---|---|---|
| **共享节点** | 同节点上的 Pod 可以通过内核侧信道、资源争抢影响彼此 | 节点池隔离 + 污点 |
| **共享 kubelet** | 节点上的 Pod 都能读 kubelet 的 API（如果 SA 有权限） | 限制 kubelet 权限，关只读端口 |
| **共享 DNS** | 可以枚举其他 Namespace 的服务名 | NetworkPolicy + 不要用可预测的名字 |
| **共享 Ingress** | 多个租户共用一个 Ingress Controller，可以互相干扰（限流、大包） | 独立 Ingress 或按租户限流 |
| **共享 CSI/CNI** | 插件的漏洞影响所有租户 | 及时升级 |
| **集群级资源** | CRD、StorageClass、IngressClass、PriorityClass 是全局的 | 限制创建权限 |

### 关键补充：节点隔离

真正需要强隔离的租户，必须**独占节点**：

```yaml
# ① 给节点打标签
kubectl label node node-a1 node-a2 tenant=tenant-a

# ② 打污点，只有 tenant-a 的 Pod 能上来
kubectl taint node node-a1 node-a2 tenant=tenant-a:NoSchedule

# ③ 租户的 Pod 加容忍 + 亲和
spec:
  tolerations:
  - {key: tenant, operator: Equal, value: tenant-a, effect: NoSchedule}
  affinity:
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
        - matchExpressions:
          - {key: tenant, operator: In, values: ["tenant-a"]}
```

**注意：必须同时容忍和亲和**（第 6 章讲过）。只写容忍会导致 Pod 跑到别的节点；只写亲和会导致有污点时调度不上。

### 用 Kyverno 强制"租户只能用自己节点"

上面靠"用户自觉写 toleration"，不可靠。可以用 Kyverno 自动注入：

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: inject-tenant-nodeaffinity
spec:
  rules:
  - name: add-affinity
    match:
      any:
      - resources: {kinds: ["Pod"]}
        namespaces: ["tenant-a"]
    mutate:
      patchStrategicMerge:
        spec:
          tolerations:
          - {key: tenant, operator: Equal, value: tenant-a, effect: NoSchedule}
          affinity:
            nodeAffinity:
              requiredDuringSchedulingIgnoredDuringExecution:
                nodeSelectorTerms:
                - matchExpressions:
                  - {key: tenant, operator: In, values: ["tenant-a"]}
```

这样租户完全不用知道自己被隔离了，平台侧统一管控。

## 15.3 存储隔离

默认情况下，一个租户的 PVC 只能挂到自己 Namespace 的 PV，这是 K8s 保证的。但有两个坑：

**坑一：共享的 NFS 目录**
如果用 NFS 做存储，且所有租户的 PV 都在同一个 NFS 导出目录下（`/nfs/*`），那么一个租户的 Pod 如果挂了 `hostPath: /nfs`（在 NFS 服务端），就能读所有数据。**这需要在存储层做隔离（不同租户不同 export）。**

**坑二：`StorageClass` 是集群级的**
租户可以创建一个"指向任意 NFS 路径"的 StorageClass，然后挂载任意目录。所以**限制租户创建 StorageClass 的权限**：

```yaml
# 只允许平台团队创建 StorageClass
kubectl auth can-i create storageclasses --as=system:serviceaccount:tenant-a:default
# 应该是 no
```

## 15.4 配额设计的三个层次

```yaml
# ① Namespace 级：总量
ResourceQuota:
  requests.cpu: 20
  requests.memory: 40Gi
  pods: 100

# ② Pod 级：单实例上限
LimitRange:
  max: {cpu: "4", memory: "8Gi"}
  default: {cpu: "500m", memory: "512Mi"}

# ③ 集群级：防止租户加起来超卖太多
# （K8s 没有原生对象，用监控告警实现）
```

**配额最容易犯的错**：只设 `limits` 不设 `requests`。因为调度看 requests，如果配额只管 limits，租户可以创建 100 个 `requests: 0` 的 Pod，把节点上的"可分配量"瞬间占满（虽然实际不用）。

正确的 ResourceQuota 要同时限制两者：

```yaml
spec:
  hard:
    requests.cpu: "20"
    limits.cpu: "40"        # limits 通常是 requests 的 2 倍
    requests.memory: 40Gi
    limits.memory: 80Gi
```

## 15.5 成本分摊

多租户之后，老板一定会问："每个团队花了多少钱？"

K8s 没有原生的计费能力，要靠监控数据算：

```promql
# 每个 Namespace 的 CPU 请求量（按节点单价折算成本）
sum by (namespace) (
  kube_pod_container_resource_requests{resource="cpu"}
) * 0.02    # 假设每核每小时 0.02 元
```

更精确的做法是用 **Kubecost** 或 **OpenCost**，它们会考虑：
- 节点实际成本（不同机型不同价）；
- 闲置资源的分摊；
- 存储和网络流量；
- 共享组件（Ingress、DNS）的分摊。

```bash
helm install kubecost kubecost/cost-analyzer -n kubecost --create-namespace
```

落地建议：**先算"请求量占比"，别追求绝对精确**。因为精确分摊的复杂度极高（要考虑超卖、共享组件、spot 实例的价格波动），而"请求量占比"已经能驱动团队优化 requests 了。

## 15.6 多租户检查清单

给一个"多团队共享集群"的落地清单：

**隔离**
- [ ] 每个租户独立 Namespace，且有统一的命名规范
- [ ] 所有 Namespace 配 PSA（生产用 `restricted`）
- [ ] 默认拒绝的 NetworkPolicy（含 DNS 放行）
- [ ] 高安全要求的租户独占节点池（污点 + 亲和）
- [ ] 禁止租户创建 `StorageClass`、`PriorityClass`、`ClusterRole`
- [ ] 禁止租户使用 `hostPath`、`hostNetwork`、`privileged`（PSA 或 Kyverno）

**配额**
- [ ] 每个 Namespace 有 `ResourceQuota`（requests + limits）
- [ ] 每个 Namespace 有 `LimitRange`（default + max）
- [ ] 监控配额使用率，超 80% 告警

**可观测**
- [ ] 监控按 Namespace 聚合（Grafana 变量）
- [ ] 日志带 Namespace 标签，租户只能看自己的
- [ ] 成本按 Namespace 分摊

**运维**
- [ ] 租户不能 `kubectl drain` 节点（RBAC 限制 `nodes` 的写权限）
- [ ] 租户不能删除别人的 Namespace
- [ ] 有"租户下线"的标准流程（删 Namespace 前先备份 PVC）

::: warn 删 Namespace 是不可逆的
租户下线时 `kubectl delete ns tenant-a` 会删掉：
- 所有 Pod、Service、ConfigMap、Secret；
- **所有 PVC**（进而删掉 `Delete` 策略的云盘）。

**在删之前必须确认：数据备份了吗？有 `Retain` 的 PV 吗？**

建议的做法：
1. 先把 StorageClass 改成 `Retain`（或提前把 PVC 的 `reclaimPolicy` 改掉）；
2. 备份所有 ConfigMap/Secret（`kubectl get -n tenant-a -o yaml > backup.yaml`）；
3. 删 Namespace；
4. 手动清理残留的 PV。
:::

## 15.7 什么时候该拆分集群

共享集群不是万能的。出现下面任一情况，就该考虑拆：

| 信号 | 说明 |
|---|---|
| 一个租户的资源需求波动影响全局 | 大促时把整个集群的 etcd 打满 |
| 版本要求冲突 | 租户 A 要 1.28，租户 B 要 1.31 |
| 合规要求物理隔离 | 金融、医疗行业的等保要求 |
| 故障域要求 | 一个租户的 CRD/Operator 出问题不能影响别人 |
| 租户数量 > 50 | 单集群的 Namespace 数量、RBAC 规则数、webhook 延迟都会成为瓶颈 |

**拆分的代价**：每个集群一套控制面（3 个 master + etcd），成本约 3 台机器；运维复杂度上升（升级、监控、证书都要做 N 遍）。

所以业界的实践是**分层**：

```
共享集群（多数团队、普通业务）
    +
专属集群（核心业务、强合规租户）
    +
开发/测试集群（可以随便折腾）
```

用 **Cluster API** 或 **vCluster** 管理多集群，把"建一个集群"变成一次 `kubectl apply`。

::: do 动手试试
搭一个双租户环境，验证隔离是否有效：

```bash
# ① 建两个租户
for t in tenant-a tenant-b; do
  kubectl create ns $t
  kubectl label ns $t pod-security.kubernetes.io/enforce=baseline
  kubectl apply -n $t -f - <<EOF
apiVersion: v1
kind: ResourceQuota
metadata: {name: q}
spec:
  hard: {requests.cpu: "2", requests.memory: 2Gi, pods: "5"}
EOF
done

# ② 各起一个服务
kubectl create deploy web -n tenant-a --image=nginx:1.25
kubectl create deploy web -n tenant-b --image=nginx:1.25

# ③ 验证跨租户可以访问（默认全通！）
kubectl exec -n tenant-a deploy/web -- curl -m3 -s http://web.tenant-b.svc.cluster.local
# 能通——这就是"Namespace 不是网络边界"

# ④ 加默认拒绝策略
kubectl apply -n tenant-b -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: deny-all}
spec:
  podSelector: {}
  policyTypes: ["Ingress","Egress"]
  egress:
  - ports: [{protocol: UDP, port: 53}, {protocol: TCP, port: 53}]
EOF

# ⑤ 再试一次（被挡）
kubectl exec -n tenant-a deploy/web -- curl -m3 -s http://web.tenant-b.svc.cluster.local
# 超时

# ⑥ 验证配额生效
kubectl create deploy big -n tenant-a --image=nginx:1.25 --replicas=10
kubectl get rs -n tenant-a
kubectl describe rs -n tenant-a | grep -i quota
```

第 ③ 步和第 ⑤ 步的对比，是多租户隔离最直观的演示。**默认全通这件事，一定要亲手验证一次。**
:::

第四部分结束。下一部分进入运维的核心场景：可观测性与排障。前面讲的所有原理，都会在这一部分变成"怎么快速定位"。
