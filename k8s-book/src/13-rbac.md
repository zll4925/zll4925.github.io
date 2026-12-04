<!-- part: 第四部分 · 安全与多租户 -->

# 第 13 章　认证与授权：谁能对什么做什么

K8s 的安全模型有三层：**认证（你是谁）→ 授权（你能干什么）→ 准入（这件事合理吗）**。这一章讲前两层。

先记住一个反直觉的事实：**在 K8s 里，能创建 Pod 基本等于能拿到节点 root。** 所以 RBAC 不是"权限管理"，而是"信任边界"。第 15 章会详细解释为什么。

## 13.1 三种主体（Subject）

| 类型 | 谁 | 存在哪 |
|---|---|---|
| **User** | 人（管理员、开发者） | **不存在于 K8s 里**，由外部认证方式决定 |
| **Group** | 用户组 | 同上，来自证书的 O 字段或 OIDC 的 claims |
| **ServiceAccount** | 程序（Pod 里的进程） | 是 K8s 对象，存在 etcd 里 |

**K8s 没有 User 对象。** 你 `kubectl create user` 会报错，因为这个命令不存在。用户完全由认证层产生：

- 客户端证书：`CN=alice, O=devops` → 用户 `alice`，组 `devops`
- OIDC token：`sub=alice@example.com`, `groups=["dev"]` → 用户 `alice@example.com`，组 `dev`
- SA token：`system:serviceaccount:prod:app-sa`

## 13.2 认证方式与生产选择

| 方式 | 优点 | 缺点 | 适合 |
|---|---|---|---|
| 客户端证书 | 简单、无依赖 | **无法吊销**（只能等过期）、要手工签发 | kubeadm 的管理员、kubelet |
| ServiceAccount Token | 自动、可绑定 Pod | 只适合程序 | 集群内工作负载 |
| 静态 Token 文件 | 极简 | 明文、不能热更新 | **已废弃，别用** |
| OIDC | 接企业 SSO、可吊销、有组 | 需要 IdP | **生产推荐** |
| Webhook | 完全自定义 | 要自己写服务 | 特殊集成 |

::: warn 客户端证书不能吊销
这是很多人不知道的坑：签发一个有效期 1 年的管理员证书给离职员工，**你无法让他立即失效**。只能：
1. 换 CA（重建集群，代价极大）；
2. 用 `--authorization-mode=RBAC,Webhook` 加一层外部校验；
3. 或者在 apiserver 前面加一层代理做吊销。

**所以生产环境的人工资格应该走 OIDC，证书只给机器用。**
:::

## 13.3 ServiceAccount：1.24 之后的重大变化

**老版本（1.23 及以前）**：每个 Namespace 自动创建一个 `default` SA，并且有一个**永不过期的 Secret** 存 token。任何能读 Secret 的人都能拿到这个 token，永久有效。

**新版本（1.24+）**：不再自动创建 Secret。改用 **TokenRequest API** 签发**短期、绑定受众、绑定对象**的 token：

```yaml
volumes:
- name: token
  projected:
    sources:
    - serviceAccountToken:
        path: token
        expirationSeconds: 3600      # 1 小时
        audience: "https://api.example.com"
```

这个变化带来两个影响：

1. **不能再从 Secret 里捞 token 了**。老脚本 `kubectl get secret xxx -o jsonpath='{.data.token}'` 会失败。要改用：
   ```bash
   kubectl create token app-sa -n prod --duration=1h
   ```
2. **token 会过期自动续期**（kubelet 负责刷新）。如果应用把 token 缓存到内存里长期使用，1 小时后就会 401。

::: note 关掉自动挂载
Pod 默认会挂载 SA token，即使应用根本不用 K8s API。这是不必要的风险（token 泄露等于身份泄露）。

```yaml
spec:
  automountServiceAccountToken: false
```

**每一个不需要访问 apiserver 的 Pod 都应该加这一行。** 这个配置在安全审计里是必查项。
:::

## 13.4 RBAC 的四块积木

```
Role / ClusterRole        ← 定义"能做什么"（权限集）
      ↑ 绑定
RoleBinding / ClusterRoleBinding   ← 定义"谁拥有这个权限集"
```

| | 作用范围 | 能授予的权限 |
|---|---|---|
| `Role` | 单个 Namespace | 该 Namespace 内的资源 |
| `ClusterRole` | 全集群 | 集群级资源（Node、PV）+ 所有 Namespace 的资源 |
| `RoleBinding` | 单个 Namespace | 把 Role **或 ClusterRole** 绑到该 Namespace |
| `ClusterRoleBinding` | 全集群 | 把 ClusterRole 绑到全集群 |

**最容易混淆的一点**：`RoleBinding` 可以引用 `ClusterRole`。效果是"把这个 ClusterRole 的权限，**只在这个 Namespace 内**授予"。这是最常用的模式——定义一个通用的 ClusterRole（比如"只读"），然后在每个 Namespace 里 RoleBinding 一次。

```yaml
# 通用的只读 ClusterRole（K8s 自带）
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: view
rules:
- apiGroups: [""]
  resources: ["pods", "services", "configmaps"]
  verbs: ["get", "list", "watch"]
---
# 在 prod 里授予 alice 只读
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: alice-view
  namespace: prod
subjects:
- kind: User
  name: alice
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: ClusterRole
  name: view
  apiGroup: rbac.authorization.k8s.io
```

## 13.5 权限规则怎么写

```yaml
rules:
- apiGroups: [""]                    # 核心组（Pod/Service/ConfigMap...）
  resources: ["pods"]
  verbs: ["get", "list", "watch"]
- apiGroups: ["apps"]                # Deployment/StatefulSet
  resources: ["deployments"]
  verbs: ["get", "list", "create", "update", "patch", "delete"]
- apiGroups: [""]
  resources: ["pods/log"]            # 子资源
  verbs: ["get"]
- apiGroups: [""]
  resources: ["pods/exec"]           # 子资源
  verbs: ["create"]                  # exec 是 POST，所以是 create
- apiGroups: [""]
  resources: ["secrets"]
  resourceNames: ["app-secret"]      # 只能操作这一个
  verbs: ["get"]
```

几个必知细节：

**`apiGroups`**：核心资源是空字符串 `""`，其他看 `kubectl api-resources` 的 APIGROUP 列。

**子资源**用 `/` 分隔：`pods/log`、`pods/exec`、`pods/portforward`、`deployments/scale`。

**`resourceNames`** 只能限制 `get`/`update`/`patch`/`delete`，**不能限制 `list`/`watch`/`create`**。因为 list 是"列表操作"，没有具体名字。这是个常见误区——你以为限制了，其实 `list` 还是能看到所有。

**`verbs`** 对应 HTTP 方法：

| verb | HTTP |
|---|---|
| `get` | GET（单个） |
| `list` | GET（列表） |
| `watch` | GET + watch 参数 |
| `create` | POST |
| `update` | PUT |
| `patch` | PATCH |
| `delete` | DELETE |
| `deletecollection` | DELETE（批量） |

::: warn `pods/exec` 的权限等于"能在容器里执行任意命令"
给了 `create pods/exec` 就等于给了容器内的 shell 权限。如果这个容器是 root、挂了 hostPath、或者有 SA token，那基本等于节点权限。

**审计时必查的五个高危权限：**
```bash
# 谁能 exec 进容器
kubectl get clusterrolebinding -o json | jq -r '.items[] | select(.roleRef.name=="cluster-admin") | .subjects[]?.name'
# 谁能创建 Pod（约等于节点权限）
kubectl auth can-i create pods --all-namespaces --as=<user>
# 谁能读 Secret（约等于拿到所有密码）
kubectl auth can-i get secrets --all-namespaces --as=<user>
# 谁能改 RBAC（约等于无限权限）
kubectl auth can-i create clusterrolebindings --as=<user>
# 谁能批准 CSR（可以签发任意证书）
kubectl auth can-i create certificatesigningrequests/certificatesigningrequest --as=<user>
```
:::

## 13.6 六个必知的内置 ClusterRole

| ClusterRole | 权限 | 给谁 |
|---|---|---|
| `cluster-admin` | **一切**（包括 RBAC） | 极少数人，且要审计 |
| `admin` | Namespace 内一切（除配额和 RBAC 的写） | 团队负责人 |
| `edit` | 读写工作负载，**不能看 Secret** | 开发者 |
| `view` | 只读，**不能看 Secret** | 观察者、CI 的只读步骤 |
| `system:node` | kubelet 专用 | 别手工绑 |
| `system:aggregate-to-edit` | 聚合角色，供扩展用 | CRD 作者 |

注意 `edit` 和 `view` **默认看不到 Secret**，这是有意的安全设计。如果要给，得单独加。

## 13.7 用 `auth can-i` 做日常检查

```bash
# 我现在有什么权限
kubectl auth can-i --list

# 某个用户能不能做某事
kubectl auth can-i delete pods -n prod --as=alice

# 某个 SA 能不能
kubectl auth can-i get secrets --as=system:serviceaccount:prod:app-sa -n prod

# 列出某个用户在所有 Namespace 的权限
kubectl auth can-i --list --as=alice -n prod

# 检查一个"服务账号"是否只能读自己 ns
kubectl auth can-i get pods -n kube-system --as=system:serviceaccount:prod:app-sa
# 应该返回 no
```

`--as` 是**模拟（impersonation）**，需要你有 `impersonate` 权限。管理员用它来验证"我给这个人的权限到底对不对"，比让人试靠谱。

## 13.8 六个常见的 RBAC 错误配置

**① 给 `system:authenticated` 绑了过大的权限**

```yaml
# 灾难：所有登录用户都成了管理员
subjects:
- kind: Group
  name: system:authenticated
roleRef: {kind: ClusterRole, name: cluster-admin}
```

`system:authenticated` 包含**所有通过认证的人**，包括所有 SA。这等于没有权限控制。

**② 给 `default` SA 绑了权限**

```yaml
subjects:
- kind: ServiceAccount
  name: default
  namespace: prod
```

`default` SA 是"没指定 SA 的 Pod 自动用的"。给它权限等于给这个 ns 里所有 Pod 权限，包括攻击者临时起的 Pod。

**③ 用 `*` 通配**

```yaml
rules:
- apiGroups: ["*"]
  resources: ["*"]
  verbs: ["*"]
```

这比 `cluster-admin` 还危险（因为它还覆盖未来新增的 API）。审计工具会直接标红。

**④ RoleBinding 引用了不存在的 Role**

不报错，只是**不生效**。`kubectl get rolebinding -o yaml` 看起来一切正常，但权限没有。这是最难查的一类——因为没有任何错误信息。

**⑤ 忘记 `apiGroups`**

```yaml
rules:
- resources: ["deployments"]      # 缺 apiGroups
  verbs: ["get"]
```

`deployments` 在 `apps` 组里，不在核心组。所以这条规则**永远不生效**。

**⑥ Namespace 写错**

RoleBinding 在 `staging`，但用户操作的是 `prod`。`kubectl auth can-i` 一查就露馅，但很多人不知道这个命令。

## 13.9 审计日志：出事后唯一能查的东西

默认不开启。开启方式（kubeadm）：

```yaml
# /etc/kubernetes/audit-policy.yaml
apiVersion: audit.k8s.io/v1
kind: Policy
rules:
# 不记录只读的系统组件请求（减少噪音）
- level: None
  users: ["system:kube-proxy"]
  verbs: ["watch"]
  resources:
  - group: ""
    resources: ["endpoints", "services"]
# Secret 只记录元数据，不记录内容
- level: Metadata
  resources:
  - group: ""
    resources: ["secrets", "configmaps"]
# exec/attach 记录完整请求（谁进了哪个容器）
- level: Request
  resources:
  - group: ""
    resources: ["pods/exec", "pods/attach"]
# RBAC 变更记录完整
- level: RequestResponse
  resources:
  - group: "rbac.authorization.k8s.io"
    resources: ["roles", "rolebindings", "clusterroles", "clusterrolebindings"]
# 其他都记元数据
- level: Metadata
  omitStages: ["RequestReceived"]
```

在 apiserver 的 manifest 里加：

```yaml
    - --audit-policy-file=/etc/kubernetes/audit-policy.yaml
    - --audit-log-path=/var/log/kubernetes/audit.log
    - --audit-log-maxage=30
    - --audit-log-maxbackup=10
    - --audit-log-maxsize=100
```

**`level` 的四个值**（从少到多）：

| level | 记录什么 |
|---|---|
| `None` | 不记 |
| `Metadata` | 谁、什么时候、对什么、做了什么（不含请求体） |
| `Request` | 加请求体 |
| `RequestResponse` | 加响应体（**Secret 千万别用这个**） |

::: warn 审计日志会很大
一个中等规模集群，全量 `Metadata` 每天可能几十 GB。所以：
1. 一定要用 `-` 排除高频只读请求；
2. 日志要轮转（`maxage`/`maxbackup`/`maxsize`）；
3. 生产建议输出到 webhook，写到专门的日志系统（Loki/ES），而不是本地文件。
:::

## 13.10 一份 RBAC 设计模板

给一个典型的三层团队结构：

```yaml
# ① 平台管理员：集群级，但排除 RBAC 和 Secret 的读
kind: ClusterRole
metadata: {name: platform-admin}
rules:
- apiGroups: ["*"]
  resources: ["*"]
  verbs: ["*"]
- apiGroups: [""]
  resources: ["secrets"]
  verbs: []                        # 用 deny 不生效，实际要拆开写
```

注意：**RBAC 没有 deny**。想"给所有权限但排除 Secret"，只能**逐条列出允许的资源**，不能写"全部减去 Secret"。这是个设计限制，很多人第一次遇到会困惑。

正确的做法是列白名单：

```yaml
kind: ClusterRole
metadata: {name: platform-admin}
rules:
- apiGroups: [""]
  resources: ["pods", "services", "configmaps", "endpoints", "persistentvolumeclaims", "nodes"]
  verbs: ["*"]
- apiGroups: ["apps", "batch", "autoscaling", "networking.k8s.io", "policy"]
  resources: ["*"]
  verbs: ["*"]
- apiGroups: ["rbac.authorization.k8s.io"]
  resources: ["roles", "rolebindings"]
  verbs: ["*"]
# 不包含 secrets、clusterroles、clusterrolebindings、certificatesigningrequests
```

**② 团队负责人**：`admin`（Namespace 内全权，但不能改配额、不能看 Secret）。可以直接用内置的。

**③ 开发者**：`edit` + 一个自定义 Role 允许读自己应用的 Secret（用 `resourceNames` 限定）。

## 13.11 从外部访问集群：kubeconfig 的最小化

给开发者发 kubeconfig 时，不要给 `admin.conf`。生成一个受限的：

```bash
# ① 生成私钥和 CSR
openssl genrsa -out dev.key 2048
openssl req -new -key dev.key -subj "/CN=dev-user/O=developers" -out dev.csr

# ② 用集群 CA 签发（有效期 90 天）
openssl x509 -req -in dev.csr -CA /etc/kubernetes/pki/ca.crt \
  -CAkey /etc/kubernetes/pki/ca.key -CAcreateserial \
  -out dev.crt -days 90

# ③ 组装 kubeconfig
kubectl config set-cluster prod --server=https://10.0.0.11:6443 \
  --certificate-authority=/etc/kubernetes/pki/ca.crt --embed-certs=true \
  --kubeconfig=dev.kubeconfig
kubectl config set-credentials dev-user --client-certificate=dev.crt \
  --client-key=dev.key --embed-certs=true --kubeconfig=dev.kubeconfig
kubectl config set-context dev --cluster=prod --user=dev-user \
  --namespace=dev --kubeconfig=dev.kubeconfig
kubectl config use-context dev --kubeconfig=dev.kubeconfig
```

然后在集群里给 `developers` 组绑权限：

```yaml
kind: RoleBinding
metadata: {name: developers-edit, namespace: dev}
subjects:
- {kind: Group, name: developers, apiGroup: rbac.authorization.k8s.io}
roleRef: {kind: ClusterRole, name: edit, apiGroup: rbac.authorization.k8s.io}
```

**关键点：`O=developers` 这个组才是权限的载体，不是用户名。** 这样加人只要签新证书，不用改 RBAC。

::: do 动手试试
亲手撞一次 RBAC 的墙，并学会用 can-i 定位：

```bash
# ① 创建一个只能读 Pod 的 SA
kubectl create ns rbac-lab
kubectl create sa reader -n rbac-lab
kubectl create role pod-reader -n rbac-lab \
  --verb=get,list,watch --resource=pods
kubectl create rolebinding reader-binding -n rbac-lab \
  --role=pod-reader --serviceaccount=rbac-lab:reader

# ② 用这个 SA 去读 Pod（能）
kubectl auth can-i list pods -n rbac-lab --as=system:serviceaccount:rbac-lab:reader
# yes

# ③ 读 Secret（不能）
kubectl auth can-i get secrets -n rbac-lab --as=system:serviceaccount:rbac-lab:reader
# no

# ④ 去别的 Namespace 读 Pod（不能）
kubectl auth can-i list pods -n default --as=system:serviceaccount:rbac-lab:reader
# no

# ⑤ 真正用这个 SA 发请求
TOKEN=$(kubectl create token reader -n rbac-lab --duration=10m)
kubectl --token=$TOKEN get pods -n rbac-lab      # 能
kubectl --token=$TOKEN get secrets -n rbac-lab   # 报 forbidden，看清错误信息
```

第 ⑤ 步的报错信息很重要：

```
Error from server (Forbidden): secrets is forbidden: User "system:serviceaccount:rbac-lab:reader"
cannot list resource "secrets" in API group "" in the namespace "rbac-lab"
```

**这句话把"谁、不能做什么、在哪个范围"三件事全说了。** 以后看到 `Forbidden`，直接读这句话，不用猜。
:::

下一章讲准入控制与运行时安全：即使权限给对了，也要防止"合法的操作造成不安全的后果"。
