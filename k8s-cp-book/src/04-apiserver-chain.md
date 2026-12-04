<!-- part: 二、apiserver -->

# 第 4 章　apiserver 的请求链路

> 一个 `kubectl apply` 请求要穿过 8 道关卡才能落到 etcd。任何一道慢，你看到的就是“超时”。这一章把这条链路拆开，让每个 403、401、429、504 都能定位到具体的一道。

## 4.1 八道关卡

```text
kubectl apply -f deploy.yaml
        │
        ▼
①  TCP + TLS 握手（含证书校验）
        │
        ▼
②  认证（Authentication）——你是谁？
    - 客户端证书
    - Bearer Token（ServiceAccount JWT / OIDC）
    - Webhook 认证
        │
        ▼
③  审计日志（Audit）——记录这个请求（在授权前就记）
        │
        ▼
④  授权（Authorization）——你能做这个吗？
    - RBAC
    - Node 授权
    - Webhook 授权
        │
        ▼
⑤  准入控制（Admission）——这个请求内容合法吗？
    - Mutating Webhook（可以改内容）
    - Validating Webhook（只能拒）
    - 内置准入插件
        │
        ▼
⑥  限流（Rate Limiting）
    - max-in-flight（执行中）
    - client-side rate limit（每个客户端）
        │
        ▼
⑦  编解码 + 默认值 + 校验
    - 反序列化
    - 填默认值
    - 字段校验
        │
        ▼
⑧  写入 etcd
```

## 4.2 认证：三种身份

### 客户端证书（kubeconfig 里的 user）

```yaml
apiVersion: v1
kind: Config
clusters:
- name: cluster
  cluster:
    server: https://10.0.0.1:6443
    certificate-authority-data: ...
users:
- name: admin
  user:
    client-certificate-data: ...   # 证书
    client-key-data: ...           # 私钥
```

```text
认证结果：用户名 = 证书的 CN，组 = 证书的 O
例：CN=kubernetes-admin, O=system:masters
→ 用户名 kubernetes-admin，属于 system:masters 组
→ system:masters 组绑定 cluster-admin 角色（RBAC）
```

**证书方式的三个坑**：

```text
① 证书过期 → 所有 kubectl 报 unauthorized
   kubeadm 默认 1 年（CA 是 10 年，其他是 1 年）
   → 见第 14 章

② CN 和 O 写错 → 权限不对
   用 openssl 看：
   openssl x509 -in client.crt -noout -subject
   # subject=O = system:masters, CN = kubernetes-admin

③ 证书里没有 group → 只有默认的 system:authenticated
```

### ServiceAccount Token（Pod 里用的）

```text
Pod 里的 token（1.24+ 是投射卷，有有效期）
认证结果：用户名 = system:serviceaccount:<namespace>:<name>
         组 = system:serviceaccounts, system:serviceaccounts:<namespace>
```

```bash
# 在 Pod 里
cat /var/run/secrets/kubernetes.io/serviceaccount/token | cut -d. -f2 | base64 -d 2>/dev/null | jq .
# {
#   "aud": ["https://kubernetes.default.svc"],
#   "exp": 1735689600,
#   "iat": 1704067200,
#   "iss": "https://kubernetes.default.svc",
#   "kubernetes.io": {
#     "namespace": "default",
#     "node": { "name": "node-1", "uid": "..." },
#     "pod": { "name": "app-xxx", "uid": "..." },
#     "serviceaccount": { "name": "app", "uid": "..." }
#   },
#   "sub": "system:serviceaccount:default:app"
# }
```

**1.24+ 的变化**：

```text
1.24 之前：SA 的 token 是一个永久 Secret
1.24 之后：默认不再创建永久 Secret，用 projected volume 挂载短期 token（1 小时自动续期）

影响：
① 老代码"读 Secret 拿 token"的方式失效
   要改成读 /var/run/secrets/kubernetes.io/serviceaccount/token
② 需要长期 token 的场景（比如外部系统调用）
   要手工创建 Secret，并加 annotation：
   kubernetes.io/service-account.name: <sa-name>
```

### Webhook 认证（OIDC / 企业 SSO）

```yaml
# kube-apiserver 参数
--oidc-issuer-url=https://sso.example.com
--oidc-client-id=kubernetes
--oidc-username-claim=email
--oidc-groups-claim=groups
```

```text
流程：
① 用户在浏览器登录 SSO，拿到 id_token
② kubectl 配置里用 auth-provider（或 exec plugin）注入 token
③ apiserver 拿 id_token 去 SSO 的公钥验证签名
④ 提取 username / groups
⑤ 交给 RBAC 授权

常见问题：
① apiserver 访问不到 SSO 的 JWKS 端点 → 所有 token 验证失败
   → 检查 apiserver 所在节点的出网
② id_token 过期 → kubectl 报 "The provided credentials are invalid"
   → 需要重新登录
③ groups claim 不存在 → 用户没有任何组权限
```

## 4.3 授权：RBAC 的核心

```text
Subject（谁） ←→ RoleBinding ←→ Role（能做什么）
                    │
                    ├─ apiGroups: ["apps"]
                    ├─ resources: ["deployments"]
                    └─ verbs: ["get", "list", "create", "update"]
```

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  namespace: dev
  name: deploy-manager
rules:
- apiGroups: ["apps"]
  resources: ["deployments"]
  verbs: ["get", "list", "watch", "create", "update", "patch"]
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list"]       # 只能看，不能改
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  namespace: dev
  name: deploy-manager-binding
subjects:
- kind: User
  name: alice@example.com
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: Role
  name: deploy-manager
  apiGroup: rbac.authorization.k8s.io
```

### 权限排查：`kubectl auth can-i`

```bash
# 我能创建 Pod 吗
kubectl auth can-i create pods
# yes

# 我能删除 node 吗
kubectl auth can-i delete nodes
# no

# 别人能做什么（需要 impersonate 权限）
kubectl auth can-i list pods --as=system:serviceaccount:default:app
kubectl auth can-i list pods --as=alice@example.com -n dev

# 列出某个用户的所有权限
kubectl auth can-i --list --as=alice@example.com -n dev
# Resources  Non-Resource URLs  Resource Names  Verbs
# pods       []                 []              [get list]
# deployments.apps []           []              [get list watch create update patch]
```

**`--list` 的输出就是“这个用户能做的一切”**，排查权限问题先跑这个。

### 一个常见的 RBAC 误区

```text
GET /api/v1/namespaces/default/pods

需要什么权限？
→ get pods 还是 list pods？

答案：get pods（单条）
但如果用 kubectl get pods（不带名字），是 list pods

kubectl get pod my-pod   → get
kubectl get pods         → list
kubectl get pods -w      → list + watch
kubectl describe pod     → get（pods）+ get（pods/status）
```

**`describe` 需要 `pods/status` 子资源权限**，很多人漏了这个：

```yaml
- apiGroups: [""]
  resources: ["pods", "pods/status", "pods/log"]
  verbs: ["get", "list", "watch"]
```

## 4.4 准入控制：Webhook 拖慢一切

### 两个阶段

```text
Mutating Webhook（变更）
  可以修改对象（比如注入 sidecar、加 label）
  按名称顺序执行（通过 webhook 配置里的顺序）
  每个 webhook 都要等 HTTP 响应

Validating Webhook（校验）
  不能修改，只能拒绝
  在 mutating 之后执行
  也是逐个等待
```

### 一个真实的事故

```text
现象：创建 Pod 的延迟从 200ms 涨到 8 秒
      kubectl apply 要等很久
      但已有 Pod 运行完全正常

排查：
① apiserver 的 metrics
   apiserver_admission_webhook_admission_duration_seconds
   → p99 = 7.5 秒

② 看是哪个 webhook
   kubectl get validatingwebhookconfigurations
   kubectl get mutatingwebhookconfigurations

③ 逐个测
   有一个 istio-sidecar-injector 的 webhook
   它的 service 后端只有 1 个副本，且这个副本在另一个不可用的节点上
   → 每次调用都要等超时（默认 timeoutSeconds=10）
```

```yaml
# 修复前
webhooks:
- name: sidecar-injector.istio.io
  timeoutSeconds: 10           # 太长了
  failurePolicy: Fail          # 失败就拒绝（Pod 创建失败）
  clientConfig:
    service:
      name: istio-sidecar-injector
      namespace: istio-system

# 修复后
webhooks:
- name: sidecar-injector.istio.io
  timeoutSeconds: 3            # 缩短
  failurePolicy: Ignore        # 或者改成 Ignore（宁可没注入，不要创建失败）
```

**关键配置**：

```text
timeoutSeconds: 1–30
  默认 10，太大
  建议 3–5（正常 webhook 应该 < 100ms）

failurePolicy: Fail | Ignore
  Fail：webhook 不可用时拒绝请求（安全，但会阻塞）
  Ignore：webhook 不可用时跳过（可用，但可能漏掉注入/校验）

  选择：
  - 安全校验类的 webhook → Fail（宁可拒绝，不要放过）
  - 注入/增强类的 webhook → Ignore（宁可少注入，不要创建失败）
```

```bash
# 检查所有 webhook 的响应时间
kubectl get --raw '/metrics' | grep apiserver_admission_webhook_admission_duration_seconds
# apiserver_admission_webhook_admission_duration_seconds_bucket{name="...",operation="CREATE",rejected="false",type="validating",le="0.1"} 1234
```

## 4.5 限流：429 是怎么回事

### 三种限流

```text
① max-in-flight（执行中请求数）
   --max-requests-inflight=400        读请求
   --max-mutating-requests-inflight=200   写请求
   超过 → 排队（默认队列 3000 个），队列满 → 429

② 客户端限流（每客户端）
   --client-qps / --client-burst（旧）
   现在用 APF（API Priority and Fairness）

③ APF（1.20+ GA）
   按 PriorityLevel 分配并发，保证重要请求不被挤出
```

### max-in-flight 溢出的表现

```bash
kubectl get --raw /metrics | grep apiserver_current_inflight_requests
# apiserver_current_inflight_requests{request_kind="mutating"} 187
# apiserver_current_inflight_requests{request_kind="readOnly"} 392
#                                                              ↑ 接近 400 上限
```

```text
读 392/400 → 快满了
超出的请求进队列（默认 3000）
队列也满 → 返回 429 Too Many Requests

典型原因：
① 有 controller 在疯狂 list（比如 watch 断了在重试）
② 有用户跑了 kubectl get pods -A --show-labels（大响应）
③ 大量 Pod 同时创建（HPA 扩容、滚动发布）
```

### APF 的配置

```yaml
apiVersion: flowcontrol.apiserver.k8s.io/v1
kind: FlowSchema
metadata:
  name: my-critical-app
spec:
  priorityLevelConfiguration:
    name: workload-high
  matchingPrecedence: 100
  rules:
  - subjects:
    - kind: ServiceAccount
      serviceAccount:
        name: critical-controller
        namespace: kube-system
    resourceRules:
    - verbs: ["*"]
      apiGroups: ["*"]
      resources: ["*"]
      clusterScope: true
```

```yaml
apiVersion: flowcontrol.apiserver.k8s.io/v1
kind: PriorityLevelConfiguration
metadata:
  name: workload-high
spec:
  type: Limited
  limited:
    assuredConcurrencyShares: 80
    limitResponse:
      type: Queue
      queuing:
        queues: 16
        handSize: 4
        queueLengthLimit: 100
```

```text
assuredConcurrencyShares：这个优先级能分到多少并发
  总并发 600 时，各 priority level 按 shares 比例分配

内置的 priority level：
  system（最高）：kube-system 的关键组件
  workload-high：kube-system 的普通组件
  workload-low：普通业务
  global-default：其他
  exempt：etcd、healthz 等（无限流）

排查 429 时先看是哪个 priority level 被限了：
kubectl get --raw /metrics | grep apiserver_flowcontrol_rejected_requests_total
```

## 4.6 LIST 请求：大集群的隐形杀手

```text
一次 kubectl get pods -A 会发生什么？

① apiserver 从 etcd 读取 6000 个 Pod 的完整对象
② 反序列化成 Go 结构
③ 序列化回 JSON
④ 通过网络发送给客户端（可能几百 MB）

这个过程的代价：
- etcd 读取：几秒
- 内存峰值：几百 MB 到几 GB
- 网络：几百 MB
- 如果同时有几个人在跑 → 内存爆
```

### 缓解手段

```bash
# ① 用 field selector 缩小范围
kubectl get pods --field-selector status.phase=Running

# ② 用 label selector
kubectl get pods -l app=nginx

# ③ 分页（apiserver 支持，但 kubectl 不一定用）
kubectl get pods --chunk-size=500

# ④ 只取需要的字段（减少传输）
kubectl get pods -o custom-columns=NAME:.metadata.name,STATUS:.status.phase

# ⑤ 用 watch 而不是反复 list
kubectl get pods -w
```

**第 ③ 点 `--chunk-size` 很重要**：

```text
默认 kubectl 一次请求全部对象
--chunk-size=500 会让 apiserver 分页返回
→ 每次只处理 500 个对象
→ 内存峰值降低，响应更快
→ 对大集群（> 5000 个对象）效果显著
```

### apiserver 的内存问题

```yaml
# 一个 6000 Pod 的集群，单个 apiserver 的内存
resources:
  requests:
    memory: 4Gi
  limits:
    memory: 8Gi
```

```text
apiserver 的内存与"同时进行的 LIST 数量 × 单个 LIST 的大小"相关

如果一个 Deployment 的 controller 在重试 list（比如 watch 一直失败）
→ 每秒几十次 LIST
→ apiserver 内存迅速上涨
→ OOMKilled

这就是"某个 controller 出问题导致 apiserver 挂"的机制
```

```promql
# 找出 LIST 最多的客户端
apiserver_request_total{verb="LIST"} by (user_agent)
```

## 4.7 apiserver 的多副本与负载均衡

```text
三副本 apiserver 的部署：
  每个 master 上一个（静态 Pod）
  前面挂一个 VIP（keepalived）或者外部 LB
```

```text
需要注意的：
① 所有副本的证书和参数必须一致
② 副本之间的时钟差异要小（JWT 验证、审计时间）
③ LB 要做健康检查（/livez 或 /readyz）
④ LB 的超时要大于最慢的请求（否则会重复请求）
```

```bash
# 健康检查端点
curl -k https://10.0.0.1:6443/livez
# ok

curl -k https://10.0.0.1:6443/readyz
# ok

# 详细
curl -k 'https://10.0.0.1:6443/readyz?verbose'
# [+]etcd ok
# [+]poststarthook/start-kube-apiserver-admission-initializer ok
# [+]poststarthook/generic-apiserver-start-informers ok
# ...
```

**`livez` vs `readyz`**：

```text
livez：进程活着吗（用于决定要不要重启）
readyz：能服务请求吗（用于决定要不要从 LB 摘除）

如果 LB 用 livez 做健康检查：
  → apiserver 连不上 etcd 时 livez 仍然返回 ok
  → 流量继续打过来，全部 500
  → 应该用 readyz
```

::: warn 小心踩坑
- **webhook 的 `timeoutSeconds=10` 会让所有 Pod 创建慢 10 秒**，改小到 3。
- **`failurePolicy: Fail` 的 webhook 挂了会阻塞所有创建**，注入类应该用 Ignore。
- **`kubectl get pods -A` 在大集群上会打爆 apiserver**，用 `--chunk-size`。
- **LB 健康检查用 `livez` 会把坏副本留在后端**，应该用 `readyz`。
- **RBAC 里 `describe` 需要 `pods/status` 权限**，只给 `pods` 不够。
:::

::: tip 一句话记住
apiserver 的排查顺序是**从外到内**：认证（401）→ 授权（403）→ 准入（超时/拒绝）→ 限流（429）→ etcd（504）。
错误码直接告诉你卡在第几道关，不要瞎猜。
:::

::: note 补充说明
1.26 之后 `flowcontrol.apiserver.k8s.io/v1beta3` 取代了 `v1beta2`，`v1beta1` 被移除。升级集群时如果有自定义的 FlowSchema/PriorityLevelConfiguration，要先迁移到新 API 版本，否则升级后这些配置会丢失（存储在 etcd 里的旧版本对象无法读取）。
:::

::: do 动手试试
测一下你集群的 apiserver 在各个环节的耗时：

```bash
# 1. 认证 + 授权 + 准入 的总耗时（按 verb 分）
kubectl get --raw '/metrics' | grep 'apiserver_request_duration_seconds_bucket' | \
  grep -E 'verb="(GET|POST)"' | grep 'le="0.1"'

# 2. 各 webhook 的耗时
kubectl get --raw '/metrics' | grep 'apiserver_admission_webhook_admission_duration_seconds' | head -20

# 3. etcd 请求耗时（从 apiserver 视角）
kubectl get --raw '/metrics' | grep 'etcd_request_duration_seconds_bucket' | grep 'le="0.1"'

# 4. 当前的 inflight
kubectl get --raw '/metrics' | grep apiserver_current_inflight_requests

# 5. 429 的次数
kubectl get --raw '/metrics' | grep 'apiserver_flowcontrol_rejected_requests_total'

# 6. 实测一次创建 Pod 的耗时
time kubectl run test-$(date +%s) --image=nginx --restart=Never
time kubectl delete pod test-xxx
```
:::
