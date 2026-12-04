# 第 16 章　K8s RBAC：一条权限是怎么算出来的

K8s 的权限系统叫 RBAC（Role-Based Access Control），但它的求值规则和大多数人想的不一样。

最常见的误解是「拒绝优先」。**K8s RBAC 没有拒绝，只有允许。**

```text
没有 deny 规则
默认全部拒绝
只要有一条规则允许，就允许
```

理解了这一点，很多「为什么他能访问」的疑惑就解开了。

## 16.1 四个对象

```text
Role            命名空间内的一组权限
ClusterRole     集群范围的一组权限（也能被命名空间内的 RoleBinding 引用）
RoleBinding     把 Role 绑到主体上（命名空间内）
ClusterRoleBinding  把 ClusterRole 绑到主体上（全集群）
```

关系：

```text
主体（User / Group / ServiceAccount）
   ↓ 通过 RoleBinding
角色（Role / ClusterRole）
   ↓ 包含
规则（apiGroups + resources + verbs）
```

一条规则的例子：

```yaml
rules:
- apiGroups: [""]              # 核心 API 组
  resources: ["pods"]          # 资源类型
  verbs: ["get", "list", "watch"]
```

含义：可以读所有 Pod。

## 16.2 求值：三个维度都匹配才通过

判断「能不能做某个操作」，看三件事：

```text
① 动词（verb）      get / list / watch / create / update / patch / delete
② 资源（resource）   pods / deployments / secrets / nodes
③ 范围（scope）      哪个命名空间 / 哪个资源名
```

三者都匹配，才允许。

```yaml
# 只允许读 prod 命名空间的 pods
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  namespace: prod
  name: pod-reader
rules:
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: read-pods
  namespace: prod
subjects:
- kind: ServiceAccount
  name: monitor
  namespace: prod
roleRef:
  kind: Role
  name: pod-reader
  apiGroup: rbac.authorization.k8s.io
```

这个 ServiceAccount 在 `prod` 里能读 Pod，在 `default` 里什么都不能做。

## 16.3 通配符：最容易被滥用的东西

```yaml
rules:
- apiGroups: ["*"]
  resources: ["*"]
  verbs: ["*"]
```

这三个星号等于 **cluster-admin**。

它出现在哪里最多？Helm chart 的默认值、Operator 的模板、教程里的「先跑起来再说」。

查一下：

```bash
# 找所有带 * 的 ClusterRole
kubectl get clusterroles -o json | jq -r '
  .items[] |
  select(.rules[]? | (.verbs // []) | index("*")) |
  .metadata.name'
```

常见的「看起来无害」的宽权限：

| 资源 | 危险在哪 |
|---|---|
| `secrets` 的 `get` | 能读所有密钥，包括 ServiceAccount token |
| `pods/exec` 的 `create` | 能在任意 Pod 里执行命令 |
| `pods` 的 `create` | 能起一个挂载 hostPath 的 Pod，等于逃逸 |
| `serviceaccounts/token` 的 `create` | 能给任意 SA 签发 token |
| `clusterroles` 的 `bind` | 能给自己绑更高权限 |
| `nodes` 的 `patch` | 能改节点标签，影响调度 |

**`pods/exec` 和 `pods create` 是最常被低估的两个。** 有其中任何一个，基本等于集群管理员。

## 16.4 权限提升链

单独看每条规则都合理，组合起来可能形成提权路径。

经典的一条：

```text
① 有个 SA 能 create pods
② 它能创建挂载 hostPath: / 的 Pod
③ 进到这个 Pod 里，就是节点的 root
④ 节点的 kubelet 有集群凭证
⑤ 拿到集群管理员
```

或者：

```text
① SA 能 get secrets
② 某个 namespace 里存着 cluster-admin 的 token
③ 直接拿来用
```

检测方法：**画图找路径。**

```python
# 简化版：从低权限主体出发，找能到达 cluster-admin 的路径
GRAPH = {
    "sa:dev":        ["verb:create-pod"],
    "verb:create-pod": ["cap:node-root"],
    "cap:node-root": ["cap:kubelet-creds"],
    "cap:kubelet-creds": ["role:cluster-admin"],
}

def reachable(start, target, graph):
    seen, stack = {start}, [start]
    while stack:
        n = stack.pop()
        if n == target:
            return True
        for m in graph.get(n, []):
            if m not in seen:
                seen.add(m)
                stack.append(m)
    return False

print(reachable("sa:dev", "role:cluster-admin", GRAPH))   # True
```

实验四会把这个求值过程完整实现，包括 RoleBinding 的合并规则。

## 16.5 合并：多条规则是「或」的关系

如果一个主体有多个 RoleBinding，权限是**并集**。

```yaml
# RoleBinding 1：能读 pods
# RoleBinding 2：能读 secrets
# 结果：既能读 pods 又能读 secrets
```

这一点和「拒绝优先」的模型（比如 AWS IAM 的 explicit deny）不同。

**所以在 K8s 里，你没法用「加一条拒绝规则」来限制某个主体。** 要限制只能：

```text
✓ 不给他那个 RoleBinding
✓ 用准入控制（OPA/Kyverno）在创建资源时拦截
✓ 用 Namespace 隔离
```

这是很多人踩过的坑：想给某个 SA「除了 secrets 之外都能读」，结果发现做不到——只能列出允许的资源，不能用排除。

## 16.6 ServiceAccount：Pod 的身份

每个 Pod 都关联一个 ServiceAccount（默认是 `default`）。这个 SA 的 token 会被挂载到 Pod 里：

```bash
# Pod 内
cat /var/run/secrets/kubernetes.io/serviceaccount/token
cat /var/run/secrets/kubernetes.io/serviceaccount/namespace
```

应用用这个 token 访问 API Server。

问题在于：**`default` SA 在大多数集群里是有权限的。**

```bash
kubectl auth can-i --list --as=system:serviceaccount:default:default
```

很多集群会返回一长串——因为早期版本的默认配置给了 `default` SA 一些读权限。

### 正确做法

```yaml
# ① 不自动挂载 token
apiVersion: v1
kind: Pod
spec:
  automountServiceAccountToken: false    # 不需要访问 API 的 Pod 都该关

# ② 用专用 SA，最小权限
serviceAccountName: my-app
```

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: my-app
  namespace: prod
automountServiceAccountToken: false
```

如果应用确实需要访问 API（比如 Operator），给它一个精确的 Role：

```yaml
rules:
- apiGroups: [""]
  resources: ["configmaps"]
  resourceNames: ["my-app-config"]     # 限定到具体资源名
  verbs: ["get", "watch"]
```

`resourceNames` 是一个常被忽略的字段——它能把权限精确到单个对象。

## 16.7 审计：怎么知道谁做了什么

K8s 的审计日志记录所有 API 请求。

```yaml
# audit-policy.yaml
apiVersion: audit.k8s.io/v1
kind: Policy
rules:
# 不记录只读的普通请求
- level: None
  verbs: ["get", "list", "watch"]
  resources:
  - group: ""
    resources: ["pods", "services", "configmaps"]

# 记录 secrets 的读（重要）
- level: RequestResponse
  resources:
  - group: ""
    resources: ["secrets"]

# 记录所有写操作
- level: Request
  verbs: ["create", "update", "patch", "delete"]

# 记录认证失败
- level: Metadata
  userGroups: ["system:unauthenticated"]
```

三个级别：

```text
None             不记录
Metadata         记录谁、什么时候、对什么
Request          加记录请求体
RequestResponse  加记录响应体（量大，只对关键资源开）
```

`secrets` 一定要开 `RequestResponse`——这是「谁读了密钥」的唯一证据。

## 16.8 一份可执行的检查清单

```bash
# ① 谁有 cluster-admin
kubectl get clusterrolebindings -o json | jq -r '
  .items[] | select(.roleRef.name=="cluster-admin") |
  "\(.metadata.name): \([.subjects[]? | "\(.kind)/\(.namespace // "-")/\(.name)"] | join(", "))"'

# ② 哪些 SA 能读 secrets
kubectl auth can-i get secrets --as=system:serviceaccount:prod:my-app -n prod

# ③ 哪些 SA 能 exec
kubectl get roles,clusterroles -A -o json | jq -r '
  .items[] | select(.rules[]? | (.resources // []) | index("pods/exec")) |
  "\(.kind)/\(.metadata.namespace // "-")/\(.metadata.name)"'

# ④ default SA 有多少权限
kubectl auth can-i --list --as=system:serviceaccount:default:default

# ⑤ 有多少 Pod 自动挂载了 token
kubectl get pods -A -o json | jq '[.items[] | select(.spec.automountServiceAccountToken != false)] | length'
```

第 ① 条的数字应该很小（个位数）。如果是几十个，说明权限已经失控了。

## 16.9 一个常见误区：Namespace 不是安全边界

很多人以为「不同 namespace 就是隔离了」。

实际上：

```text
✗ namespace 不隔离网络（默认所有 Pod 互通）
✗ namespace 不隔离节点（Pod 可以调度到同一节点）
✗ namespace 不限制资源（除非配了 ResourceQuota）
✓ namespace 隔离 RBAC 的作用范围
✓ namespace 隔离大部分资源的命名
```

**namespace 是「逻辑分组 + 权限边界」，不是「安全边界」。**

真正的隔离需要：

```text
NetworkPolicy    网络隔离
ResourceQuota    资源限制
PSA              安全策略
独立节点/集群      强隔离
```

## 小结

- K8s RBAC 没有 deny，只有 allow，默认全拒
- 三个维度：动词、资源、范围，都匹配才通过
- 三个星号 = cluster-admin
- `pods/exec` 和 `pods create` 等于集群管理员
- 多条绑定是并集，不能用「拒绝规则」限制
- `default` SA 经常有权限，该关 `automountServiceAccountToken`
- `resourceNames` 能精确到单个对象
- 审计日志里 secrets 要开 `RequestResponse`
- namespace 不是安全边界

下一章讲 K8s 的运行时策略：**PSA、NetworkPolicy、准入控制。**
