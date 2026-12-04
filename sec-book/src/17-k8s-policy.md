# 第 17 章　K8s 策略：让「配错了」变成「创建不了」

前面两章讲的是「怎么配才是对的」。这一章讲一个更根本的思路：

> **不要依赖人记得配对，让错误的配置在创建时就被拒绝。**

这就是准入控制（Admission Control）的价值。

## 17.1 三道关

K8s 处理一个请求要经过三道关：

```text
① 认证（Authentication）   你是谁
② 授权（Authorization）    你能不能做这个操作
③ 准入（Admission）        这个对象本身合不合法
```

前两道是「谁能做什么」，第三道是「做出来的东西对不对」。

准入控制器的两类：

```text
Mutating      能修改对象（比如自动注入 sidecar、补默认值）
Validating    只能拒绝，不能修改
```

执行顺序：

```text
Mutating → 对象校验 → Validating
```

## 17.2 PSA：Pod 安全准入

PSA（Pod Security Admission）是 K8s 1.25 起内置的机制，替代了旧的 PSP（PodSecurityPolicy）。

三个级别：

| 级别 | 限制 | 适用 |
|---|---|---|
| **privileged** | 几乎不限制 | 系统组件 |
| **baseline** | 禁止已知的提权方式 | 大多数应用 |
| **restricted** | 最严，要求非 root、只读根等 | 安全敏感应用 |

### baseline 禁止什么

```text
✗ hostNetwork / hostPID / hostIPC
✗ privileged: true
✗ 添加危险 capabilities（SYS_ADMIN、NET_ADMIN 等）
✗ hostPath 挂载
✗ 使用 hostPort
✗ 允许特权升级（allowPrivilegeEscalation）
✗ 未限制的 seccomp / AppArmor
```

### restricted 额外要求

```text
✗ 必须以非 root 运行（runAsNonRoot: true）
✗ 必须设置 seccompProfile: RuntimeDefault
✗ 必须 drop ALL capabilities
✗ 不允许 allowPrivilegeEscalation
```

### 怎么开

命名空间级别打标签：

```bash
# 强制 baseline，违反就拒绝
kubectl label namespace prod \
  pod-security.kubernetes.io/enforce=baseline

# 同时用 restricted 做「只告警不拒绝」，观察影响
kubectl label namespace prod \
  pod-security.kubernetes.io/warn=restricted \
  pod-security.kubernetes.io/audit=restricted
```

三个标签的区别：

```text
enforce   违反就拒绝创建
audit     违反只记审计日志
warn      违反给客户端返回警告
```

**推荐做法：enforce 用当前能承受的级别，warn/audit 用更高一级。** 这样既能挡住明显危险的配置，又能看到「如果升到下一级会有多少问题」。

::: warn PSA 只管 Pod，不管别的
PSA 检查的是 Pod 的 spec。它不管：

```text
✗ 镜像来自哪里（没有签名验证）
✗ RBAC 配得对不对
✗ NetworkPolicy 有没有
✗ Secret 是不是明文
```

这些要靠别的机制（准入策略引擎、外部扫描）。
:::

## 17.3 准入策略引擎：OPA 与 Kyverno

PSA 只能覆盖「Pod 安全」这一块。要写自定义规则，需要策略引擎。

两个主流选择：

| | OPA Gatekeeper | Kyverno |
|---|---|---|
| 策略语言 | Rego | YAML |
| 学习曲线 | 陡 | 缓 |
| 表达力 | 强 | 够用 |
| 生态 | 成熟 | 活跃 |

### Kyverno 示例：禁止 latest 标签

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: disallow-latest-tag
spec:
  validationFailureAction: Enforce
  rules:
  - name: require-image-tag
    match:
      any:
      - resources:
          kinds: [Pod]
    validate:
      message: "镜像必须指定明确的 tag，不能用 latest"
      pattern:
        spec:
          containers:
          - image: "!*:latest"
```

### Kyverno 示例：只允许可信仓库

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: restrict-registry
spec:
  validationFailureAction: Enforce
  rules:
  - name: allowed-registries
    match:
      any:
      - resources:
          kinds: [Pod]
    validate:
      message: "只允许从 registry.internal 拉取镜像"
      pattern:
        spec:
          containers:
          - image: "registry.internal/*"
```

这一条能挡住「从 Docker Hub 随便拉一个镜像跑起来」的情况——也是供应链攻击最常见的入口。

### Kyverno 示例：自动补安全配置

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: add-default-securitycontext
spec:
  rules:
  - name: set-security-context
    match:
      any:
      - resources:
          kinds: [Pod]
    mutate:
      patchStrategicMerge:
        spec:
          securityContext:
            runAsNonRoot: true
            seccompProfile:
              type: RuntimeDefault
          containers:
          - (name): "*"
            securityContext:
              allowPrivilegeEscalation: false
              capabilities:
                drop: ["ALL"]
```

这是 Mutating 策略：**开发者不用记得写，创建时自动补上。**

比「校验并拒绝」更友好——不会打断开发流程，但保证了底线。

## 17.4 NetworkPolicy：默认拒绝

第 8 章提过，这里展开。

K8s 默认网络模型是「所有 Pod 互通」。NetworkPolicy 是唯一的例外机制，而且**必须由 CNI 支持**。

```bash
# 确认 CNI 支持
kubectl get pods -n kube-system | grep -E "calico|cilium|weave"
```

Flannel 默认不支持（需要额外组件）。

### 默认拒绝所有

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny-all
  namespace: prod
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
```

`podSelector: {}` 表示「选中所有 Pod」，`policyTypes` 两个都写表示入站出站都拒绝。

### 逐条放行

```yaml
# 允许 ingress 访问 api 的 8080
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: api-allow-ingress
  namespace: prod
spec:
  podSelector:
    matchLabels: { app: api }
  policyTypes: [Ingress]
  ingress:
  - from:
    - namespaceSelector:
        matchLabels: { name: ingress-nginx }
    ports:
    - protocol: TCP
      port: 8080
---
# 允许 api 访问 postgres
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: api-egress-db
  namespace: prod
spec:
  podSelector:
    matchLabels: { app: api }
  policyTypes: [Egress]
  egress:
  - to:
    - podSelector:
        matchLabels: { app: postgres }
    ports:
    - protocol: TCP
      port: 5432
  # DNS 必须放行，否则解析不了
  - to:
    - namespaceSelector:
        matchLabels: { name: kube-system }
    ports:
    - protocol: UDP
      port: 53
```

::: warn 最容易忘的一条：DNS
配了 Egress 默认拒绝之后，所有域名解析都失败。

现象：Pod 起来了，但连不上任何服务，日志里是 `no such host`。

必须显式放行 DNS：

```yaml
egress:
- to:
  - namespaceSelector: {}
  ports:
  - protocol: UDP
    port: 53
  - protocol: TCP
    port: 53
```

TCP 53 也要放——大响应会走 TCP。
:::

### 验证策略生效

```bash
# 从 api Pod 里测
kubectl exec -it deploy/api -- nc -zv postgres 5432   # 应该通

# 从别的 Pod 测
kubectl run test --rm -it --image=busybox --restart=Never -- \
  nc -zv -w 3 postgres 5432                            # 应该超时

# 测 DNS
kubectl exec -it deploy/api -- nslookup kubernetes.default   # 应该成功
```

第二条如果通了，说明策略没生效——先查 CNI。

## 17.5 Secret：不是加密，是编码

这是一个必须说清楚的点：**K8s 的 Secret 默认只是 Base64 编码，不是加密。**

```bash
kubectl get secret my-secret -o jsonpath='{.data.password}' | base64 -d
```

任何能 `get secrets` 的人都能读出来。

### 三个层次的保护

```text
第 1 层  加密存储（etcd 静态加密）
第 2 层  限制 RBAC（谁能读 secret）
第 3 层  外部密钥管理（Vault / External Secrets）
```

第 1 层配置：

```yaml
# /etc/kubernetes/encryption-config.yaml
apiVersion: apiserver.config.k8s.io/v1
kind: EncryptionConfiguration
resources:
- resources: ["secrets"]
  providers:
  - aescbc:
      keys:
      - name: key1
        secret: <base64 编码的 32 字节密钥>
  - identity: {}      # 兜底：不加密
```

**注意 `identity` 必须在最后**——它是「读旧数据」的兜底，放前面等于不加密。

第 2 层：

```yaml
# 只允许特定 SA 读特定 secret
rules:
- apiGroups: [""]
  resources: ["secrets"]
  resourceNames: ["my-app-secret"]
  verbs: ["get"]
```

第 3 层：用 External Secrets Operator 把 Vault 里的密钥同步成 Secret，或者直接用 CSI Driver 挂载。

### 一个常见的错误

```yaml
# 把 secret 写在 Deployment 的 env 里
env:
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: db-secret
      key: password
```

这看起来是对的。但问题在于：

```text
✗ 环境变量会被子进程继承（日志、崩溃转储可能带出来）
✗ 有些框架会把所有环境变量打到日志里
✗ kubectl describe pod 能看到（如果是明文 value）
```

更好的做法是挂载成文件：

```yaml
volumeMounts:
- name: db-secret
  mountPath: /etc/db
  readOnly: true
volumes:
- name: db-secret
  secret:
    secretName: db-secret
    defaultMode: 0400
```

应用从 `/etc/db/password` 读。文件权限 0400，只有属主能读。

## 17.6 镜像准入：签名验证

第 10 章讲过镜像签名。在 K8s 里强制验证：

```yaml
# Kyverno：只允许已签名的镜像
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: verify-image-signature
spec:
  validationFailureAction: Enforce
  rules:
  - name: check-signature
    match:
      any:
      - resources:
          kinds: [Pod]
    verifyImages:
    - imageReferences:
      - "registry.internal/*"
      attestors:
      - entries:
        - keys:
            publicKeys: |-
              -----BEGIN PUBLIC KEY-----
              ...
              -----END PUBLIC KEY-----
```

这样即使攻击者拿到了推送权限，没有签名密钥也推不进去能跑的镜像。

## 17.7 一套完整的基线

把上面的内容组合成一个「生产命名空间」的标准配置：

```yaml
# ① 命名空间标签：开启 PSA
apiVersion: v1
kind: Namespace
metadata:
  name: prod
  labels:
    pod-security.kubernetes.io/enforce: baseline
    pod-security.kubernetes.io/warn: restricted
---
# ② 默认拒绝网络
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: prod
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
---
# ③ 资源配额（防资源耗尽）
apiVersion: v1
kind: ResourceQuota
metadata:
  name: prod-quota
  namespace: prod
spec:
  hard:
    requests.cpu: "20"
    requests.memory: 40Gi
    limits.cpu: "40"
    limits.memory: 80Gi
    pods: "100"
---
# ④ 限制 Pod 数量（防 fork 炸弹）
apiVersion: v1
kind: LimitRange
metadata:
  name: prod-limits
  namespace: prod
spec:
  limits:
  - type: Container
    default:
      cpu: 500m
      memory: 512Mi
    defaultRequest:
      cpu: 100m
      memory: 128Mi
```

## 17.8 检查清单

| 检查项 | 命令 |
|---|---|
| 命名空间开了 PSA 吗 | `kubectl get ns -o jsonpath='{..labels}'` |
| 有默认拒绝的 NetworkPolicy 吗 | `kubectl get netpol -A` |
| 有 ResourceQuota 吗 | `kubectl get quota -A` |
| 有 Pod 用 latest 标签吗 | `kubectl get pods -A -o jsonpath='{..image}' \| tr ' ' '\n' \| grep ':latest'` |
| 有 Pod 是 privileged 吗 | `kubectl get pods -A -o json \| jq '..securityContext?.privileged'` |
| etcd 加密开了吗 | 看 apiserver 的 `--encryption-provider-config` |
| 有镜像签名验证吗 | 看 Kyverno/OPA 策略 |

## 小结

- 准入控制的价值：让错误配置在创建时就被拒绝
- PSA 三个级别：privileged / baseline / restricted
- enforce 用当前能承受的，warn/audit 用更高一级
- Kyverno 用 YAML 写策略，能做校验也能做自动修补
- NetworkPolicy 默认拒绝后必须放行 DNS（UDP + TCP 53）
- Secret 是 Base64 不是加密，要开 etcd 加密 + 限制 RBAC
- Secret 优先挂载成文件而不是环境变量
- 镜像签名验证能挡住「拿到推送权限」的攻击

第四部分结束。下一部分讲数据和供应链——攻击重心转移最快的地方。
