# 第 13 章　RBAC 与权限治理

> RBAC 的问题从来不是“不会配”，而是**配得太多**。三年后你会发现有一个 `ClusterRoleBinding` 把 `cluster-admin` 给了一个没人知道是谁的 ServiceAccount。这一章讲如何建立一套能被审计、能被回收的权限体系。

## 13.1 RBAC 的四个对象

```text
Role / ClusterRole          定义"能做哪些动作"
  rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "watch"]

RoleBinding / ClusterRoleBinding   定义"谁获得这些动作"
  subjects:
  - kind: ServiceAccount
    name: deployer
    namespace: ci
  roleRef:
    kind: ClusterRole
    name: edit
```

```text
作用范围：
  Role + RoleBinding                      → 单个 namespace
  ClusterRole + ClusterRoleBinding        → 全集群（包括所有 namespace + 集群级资源）
  ClusterRole + RoleBinding               → 全集群的 Role 定义，但只在一个 namespace 生效
                                            （常用于复用权限定义）

这个组合矩阵是理解 RBAC 的关键：
  ClusterRole 只是"权限的模板"，真正的范围由 Binding 决定
```

## 13.2 四个内置 ClusterRole 的边界

| ClusterRole | 权限 | 什么时候用 |
|---|---|---|
| `view` | 只读大部分资源，不含 Secret | 排障、审计人员 |
| `edit` | 读写大部分资源，**含 Secret** | 应用开发（要谨慎） |
| `admin` | edit + 可以改 RoleBinding | namespace 管理员 |
| `cluster-admin` | 一切 | **只给人，不给 ServiceAccount** |

```text
关键细节，很多人不知道：

① view 不能读 Secret
   kubectl get secret 会 403
   但：view 可以读 Pod，而 Pod 可以挂 Secret
   → 能创建 Pod 的人可以通过挂载 Secret 读到内容
   → 所以 view + 能创建 Pod = 能读所有 Secret

② edit 可以改 ServiceAccount
   → 可以给任意 SA 绑权限
   → 所以 edit ≈ namespace 内几乎全部权限

③ admin 可以创建 RoleBinding
   → 可以给自己绑 cluster-admin 吗？不能（不能提权超过自己）
   → 但可以绑 edit 给任何人

④ cluster-admin 不能给 ServiceAccount
   → 一旦给了，任何能创建 Pod 用这个 SA 的人就有了集群管理员权限
   → 这是最常见的提权路径
```

::: warn 小心踩坑
- **`view` + `pods/create` = 能读所有 Secret**。因为可以创建一个挂载 Secret 的 Pod，然后 `kubectl logs`。
- **`edit` 允许创建 Pod，而 Pod 可以用 `hostPath` 挂宿主机的 `/var/lib/kubelet`**，进而读到所有 Pod 的 SA token。所以 `edit` 加上允许 `hostPath` 就等于节点权限。必须配 PodSecurity。
- **给 ServiceAccount 绑 `cluster-admin` 是自杀**。CI 系统里如果有人能创建一个用那个 SA 的 Pod，就拿到整个集群。
:::

## 13.3 最小权限：一份可用的模板

```yaml
# ── 部署工程师：只能改 Deployment/Service/ConfigMap，不能碰 Secret 和 RBAC ──
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: deployer
  namespace: prod
rules:
- apiGroups: ["apps"]
  resources: ["deployments", "replicasets", "statefulsets", "daemonsets"]
  verbs: ["get", "list", "watch", "create", "update", "patch"]
- apiGroups: [""]
  resources: ["services", "configmaps"]
  verbs: ["get", "list", "watch", "create", "update", "patch"]
- apiGroups: [""]
  resources: ["pods", "pods/log"]
  verbs: ["get", "list", "watch"]        # 只能看日志，不能 exec
- apiGroups: [""]
  resources: ["pods/exec"]
  verbs: []                              # 显式不给
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: deployer-binding
  namespace: prod
subjects:
- kind: Group
  name: dev-team
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: Role
  name: deployer
  apiGroup: rbac.authorization.k8s.io
```

```yaml
# ── 排障工程师：只读 + 能 exec + 能看 events ──
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: sre-debug
rules:
- apiGroups: [""]
  resources: ["pods", "pods/log", "pods/status", "services", "endpoints",
              "nodes", "nodes/status", "events", "namespaces", "configmaps"]
  verbs: ["get", "list", "watch"]
- apiGroups: ["apps", "batch", "autoscaling", "networking.k8s.io", "policy"]
  resources: ["*"]
  verbs: ["get", "list", "watch"]
- apiGroups: [""]
  resources: ["pods/exec", "pods/portforward"]
  verbs: ["create"]
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["delete"]                       # 排障时需要重启 Pod
# 注意：没有 secrets 的权限
```

```yaml
# ── CI 的 SA：只能在一个 namespace 里更新镜像 ──
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ci-deployer
  namespace: prod
rules:
- apiGroups: ["apps"]
  resources: ["deployments"]
  resourceNames: ["web", "api", "worker"]    # ← 只允许改指定的几个
  verbs: ["get", "patch"]
---
# 需要读 Pod 状态来等待 rollout
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ci-reader
  namespace: prod
rules:
- apiGroups: ["apps"]
  resources: ["deployments", "replicasets"]
  verbs: ["get", "list", "watch"]
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list", "watch"]
```

**`resourceNames` 是最被低估的字段**：

```text
没有 resourceNames → 能改这个 namespace 里所有 Deployment
有 resourceNames   → 只能改列表里的那几个

注意限制：
  resourceNames 只对 get/update/patch/delete 有效
  对 create/list/watch 无效（因为不知道名字）
  → 所以 list/watch 会退化成"能看所有"
```

## 13.4 权限审计：找到危险配置

```bash
# ① 谁能做 cluster-admin（最危险）
kubectl get clusterrolebinding -o json | jq -r '
  .items[] | select(.roleRef.name=="cluster-admin") |
  "\(.metadata.name)\t" + ([.subjects[]? | "\(.kind)/\(.namespace // "-")/\(.name)"] | join(", "))'
```

```text
输出示例：
cluster-admin                          User//admin
kubeadm:cluster-admins                 Group//kubeadm:cluster-admins
system:masters-binding                 Group//system:masters
ci-cluster-admin                       ServiceAccount/ci/deployer     ← 危险
```

```bash
# ② 谁能读 Secret
kubectl get clusterrole -o json | jq -r '
  .items[] | select(
    .rules[]? | select(
      (.resources // [] | index("secrets")) and
      (.verbs // [] | index("get") or index("*") or index("list"))
    )
  ) | .metadata.name' | sort -u > /tmp/secret-readers.txt

# 然后找谁绑了这些 role
while read r; do
  kubectl get clusterrolebinding,rolebinding -A -o json | jq -r --arg r "$r" '
    .items[] | select(.roleRef.name==$r) |
    "[\(.kind)] \(.metadata.namespace // "cluster")/\(.metadata.name)\t" +
    ([.subjects[]? | "\(.kind)/\(.namespace // "-")/\(.name)"] | join(", "))'
done < /tmp/secret-readers.txt
```

```bash
# ③ 谁能 exec 进容器（等于能绕过一切）
kubectl get role,clusterrole -A -o json | jq -r '
  .items[] | select(
    .rules[]? | select(
      (.resources // [] | index("pods/exec")) and
      (.verbs // [] | index("create") or index("*"))
    )
  ) | "\(.kind)/\(.metadata.namespace // "cluster")/\(.metadata.name)"'
```

```bash
# ④ 能不能创建 Pod（加上能读 Secret 就等于能提权）
# 检查是否有 SA 可以同时"创建 Pod"和"读 Secret"
```

```bash
# ⑤ 用一个工具自动化：rbac-police / kubectl-who-can
kubectl who-can create pods -n prod
kubectl who-can get secrets -n prod
kubectl who-can create pods/exec

# 或者 access-matrix
kubectl access-matrix --namespace prod
```

## 13.5 危险权限组合

```text
以下任意一条组合，都等于"从一个受限的 ServiceAccount 提权到集群管理员"：

① 创建 Pod + 能读 Secret
   → 创建一个挂载目标 Secret 的 Pod → 读日志或者 exec

② 创建 Pod + 可以用 hostPath
   → 挂 /var/lib/kubelet/pods → 读到其他 Pod 的 SA token
   → 用那个 token 冒充其他身份
   → 防护：PodSecurity 的 restricted/baseline 禁止 hostPath

③ 创建 Pod + 可以用 hostNetwork
   → 直接访问节点上的 127.0.0.1:10255（kubelet 只读端口，旧版本）
   → 或者访问 etcd 的 localhost

④ 创建 Pod + 可以指定 ServiceAccount
   → 直接创建一个用 cluster-admin SA 的 Pod
   → 防护：不要给任何 SA 绑 cluster-admin

⑤ 创建 Pod + 可以指定任意镜像
   → 用恶意镜像，或者从公网拉一个
   → 防护：imagePolicy + 私有仓库 + 镜像签名

⑥ 创建 RoleBinding + 有 admin
   → 给自己绑 admin（不能超过自己已有的权限，但如果已经是 admin 就能绑 edit 给任何人）
   
⑦ 修改 Deployment 的 spec.template.spec.serviceAccountName
   → 把一个有高权限 SA 挂到自己的 Pod 上
   → 这个非常隐蔽：不改 RBAC，只改 Deployment
```

```yaml
# 防护：PodSecurity 的 baseline/restricted 能挡住 ②③④⑤
apiVersion: v1
kind: Namespace
metadata:
  name: prod
  labels:
    pod-security.kubernetes.io/enforce: baseline
    pod-security.kubernetes.io/warn: restricted
```

## 13.6 ServiceAccount token 的安全

```text
1.24 之后：
  → 不再自动创建长期 token Secret
  → 改用 TokenRequest API 投射的短期 token（默认 1 小时）
  → 投影到 /var/run/secrets/kubernetes.io/serviceaccount/token
  → 自动刷新（kubelet 负责）

问题：
  → 有些应用把这个 token 读进内存缓存，之后再也不刷新
  → 1 小时后开始 401
  → 表现："应用跑了一个小时突然连不上 apiserver"

正确做法：
  ① 用 client-go 的 rest.InClusterConfig()，它会自动读文件并刷新
  ② 或者用 projected volume 指定需要的 audience 和过期时间
```

```yaml
# 精细控制 token
spec:
  serviceAccountName: myapp
  containers:
  - name: app
    volumeMounts:
    - name: token
      mountPath: /var/run/secrets/tokens
  volumes:
  - name: token
    projected:
      sources:
      - serviceAccountToken:
          path: token
          expirationSeconds: 3600     # 1 小时
          audience: my-api            # 限定接收方
```

```bash
# 检查有多少长期 token Secret 还在（1.24 之前创建的）
kubectl get secret -A -o json | jq -r '
  .items[] | select(.type=="kubernetes.io/service-account-token") |
  "\(.metadata.namespace)/\(.metadata.name)"' | wc -l
```

```text
如果有，这些是永不过期的 token：
  → 一旦泄露就永久有效
  → 应该逐步迁移到 TokenRequest

迁移检查：
  kubectl get pod -A -o json | jq -r '
    .items[] | select(.spec.volumes[]?.secret?.secretName) |
    "\(.metadata.namespace)/\(.metadata.name)"' | head
  # 这些 Pod 如果挂的是 SA token secret，就要改
```

## 13.7 权限治理的组织实践

```text
权限问题在技术层面无解，必须靠流程。

① 三个权限层级，对应三种人

  平台层（cluster-admin）    2-3 人，只在应急时用
    → 强制 MFA + 审批
    → 审计日志全程录

  团队层（namespace admin）  每个团队 2 人
    → 可以管自己 namespace 的所有资源
    → 不能改 RBAC 到 namespace 之外

  个人层（view/edit）        所有人
    → 日常排障用
    → edit 只在开发 namespace

② 所有 RBAC 变更走 Git

  rbac/
  ├── clusterroles/
  ├── namespaces/
  │   ├── prod/
  │   │   ├── rolebindings.yaml
  │   │   └── serviceaccounts.yaml
  │   └── dev/
  └── README.md

  → ArgoCD / Flux 同步
  → 任何变更都是 PR，有人 review
  → 不会出现"某天某人手动绑了个 cluster-admin"

③ 每季度权限回收

  # 找出 90 天没修改过的 RoleBinding（可能是过期的临时权限）
  # 找出 90 天没用过的 ServiceAccount（看审计日志）
```

```bash
# 找出没被使用的 ServiceAccount（基于审计日志）
jq -r 'select(.user.username | startswith("system:serviceaccount:")) |
  .user.username' /var/log/kubernetes/audit/audit.log | sort | uniq -c | sort -n | head -30
```

## 13.8 RBAC 的性能问题

```text
RBAC 的授权是纯内存的，但要注意两点：

① Role/RoleBinding 太多会拖慢授权
   每个请求都要遍历所有匹配的 rule
   实测：1000 个 RoleBinding 时授权耗时约 0.5ms
        10000 个时约 5ms
   大集群要避免"每个 namespace 都写一堆 RBAC"

② Aggregated ClusterRole 的聚合开销
   aggregationRule 会在 controller-manager 里计算
   如果聚合规则复杂，更新会变慢
```

```promql
# 看授权耗时
histogram_quantile(0.99,
  rate(apiserver_authorization_duration_seconds_bucket{type="RBAC"}[5m]))

# 看 RBAC 规则总数（用 informer 指标近似）
sum(apiserver_authorization_decisions_total)
```

::: tip 一句话记住
RBAC 的核心不是“配最小权限”，而是**“能审计出谁有什么权限”**。
配不出这个视图，最小权限就只是一种美好的愿望。
:::

::: note 补充说明
`system:masters` 组是**绕过 RBAC 的**——属于这个组的用户跳过所有授权检查。kubeadm 生成的 `admin.conf` 就是这个组的。所以：
① 不要把这个 kubeconfig 分发给任何人
② 审计时 `system:masters` 的操作在审计日志里能看到，但 RBAC 决策是 "allow by system:masters"
③ 这个组无法通过 RBAC 修改，只能通过证书的 OU 字段
:::

::: do 动手试试
```bash
# 1. 谁有 cluster-admin
kubectl get clusterrolebinding -o json | jq -r '
  .items[] | select(.roleRef.name=="cluster-admin") |
  "\(.metadata.name): " + ([.subjects[]? | "\(.kind)/\(.namespace // "-")/\(.name)"] | join(", "))'

# 2. 谁能读 Secret
kubectl who-can get secrets 2>/dev/null || \
  kubectl auth can-i get secrets --as=system:serviceaccount:ci:deployer -n prod

# 3. 谁能 exec
kubectl who-can create pods/exec 2>/dev/null

# 4. 自查权限
kubectl auth can-i --list

# 5. 检查有没有 SA 绑了 cluster-admin
kubectl get clusterrolebinding -o json | jq -r '
  .items[] | select(.roleRef.name=="cluster-admin") |
  .subjects[]? | select(.kind=="ServiceAccount") |
  "\(.namespace)/\(.name)"'

# 6. 找长期 token
kubectl get secret -A --field-selector type=kubernetes.io/service-account-token -o name | head

# 7. 统计 RBAC 对象数量
echo "ClusterRole: $(kubectl get clusterrole --no-headers | wc -l)"
echo "Role: $(kubectl get role -A --no-headers | wc -l)"
echo "ClusterRoleBinding: $(kubectl get clusterrolebinding --no-headers | wc -l)"
echo "RoleBinding: $(kubectl get rolebinding -A --no-headers | wc -l)"
```
:::
