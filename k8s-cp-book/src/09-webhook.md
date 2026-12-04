# 第 9 章　准入 webhook：集群里最容易埋雷的地方

> webhook 是**同步阻塞**在请求链路上的。它慢一秒，整个集群的每一次创建就慢一秒。它挂掉，如果 `failurePolicy: Fail`，整个集群就再也创建不出任何资源。而它的部署方式往往是一个单副本 Deployment。
>
> **一半以上的"集群莫名其妙变慢"，最后都归因到某个准入 webhook。**

## 9.1 两种 webhook 的区别

```text
MutatingWebhookConfiguration
  → 可以修改请求（注入 sidecar、加 label、改 resource）
  → 可以被调用多次（每次改动后会重新走一遍）
  → 顺序由 reinvocationPolicy 控制

ValidatingWebhookConfiguration
  → 只能拒绝（返回 allowed: false）
  → 在所有 mutating 之后执行
  → 多个 validating 并行执行（1.27+ 之后有并行）
```

```text
请求链路中的位置：

认证 → 授权 → **Mutating** → 内置校验 → **Validating** → 限流 → 写 etcd
                              ↑
                          对象 schema 校验
                          字段默认值填充
```

## 9.2 一个 admission webhook 的完整定义

```yaml
apiVersion: admissionregistration.k8s.io/v1
kind: MutatingWebhookConfiguration
metadata:
  name: sidecar-injector
webhooks:
- name: inject.example.com
  admissionReviewVersions: ["v1"]
  sideEffects: NoneOnDryRun
  clientConfig:
    service:
      name: sidecar-injector
      namespace: istio-system
      path: /inject
      port: 443
    caBundle: LS0tLS1CRUdJTi...     # ← 这个最容易过期
  rules:
  - operations: ["CREATE"]
    apiGroups: [""]
    apiVersions: ["v1"]
    resources: ["pods"]
    scope: Namespaced
  namespaceSelector:
    matchLabels:
      istio-injection: enabled
  objectSelector:
    matchExpressions:
    - key: sidecar.istio.io/inject
      operator: NotIn
      values: ["false"]
  failurePolicy: Ignore              # ← Fail 还是 Ignore，决定事故半径
  matchPolicy: Equivalent
  reinvocationPolicy: Never
  timeoutSeconds: 3                  # ← 默认 10，太大了
```

**六个必须检查的参数**：

| 参数 | 默认 | 生产建议 | 为什么 |
|---|---|---|---|
| `failurePolicy` | Fail | **Ignore**（注入类）/ Fail（校验类） | Fail 挂了阻塞全局 |
| `timeoutSeconds` | 10 | **3** | 10 秒 × 每次创建 = 灾难 |
| `sideEffects` | Unknown | None / NoneOnDryRun | 影响 dry-run |
| `matchPolicy` | Equivalent | Equivalent | 保持 |
| `reinvocationPolicy` | Never | Never | IfNeeded 会多调一轮 |
| `namespaceSelector` | 无 | **必须有** | 没选择器会拦所有 namespace |

::: warn 小心踩坑
- **`failurePolicy` 默认是 `Fail`**。这意味着 webhook 服务不可用时，所有匹配的创建请求都失败。很多人在测试环境用 Fail，上了生产忘了改。
- **`timeoutSeconds` 默认 10 秒**，且**不可被 webhook 自己缩短**。一个 Pod 创建最多可能被 5 个 mutating + 10 个 validating 各阻塞 10 秒。
- **没有 `namespaceSelector` 的 webhook 会拦 `kube-system`**。如果它拦住了 `kube-system` 里的 Pod 创建，连 webhook 自己都起不来——死锁。
:::

## 9.3 死锁：webhook 把自己的 Pod 拦住了

这是最经典的事故：

```text
场景：
  istio sidecar injector 的 webhook 没有 namespaceSelector
  → 匹配所有 namespace 的所有 Pod
  → istio-system 里的 injector Pod 也要被注入
  → injector 不可用时，注入失败
  → failurePolicy: Fail
  → injector 的新 Pod 创建失败
  → injector 永远起不来
  → 死锁

表现：
  整个集群无法创建任何 Pod
  kubectl create pod 报：
    Error creating: Internal error occurred: failed calling webhook
    "inject.example.com": failed to call webhook:
    Post "https://sidecar-injector.istio-system.svc:443/inject?timeout=10s":
    dial tcp 10.96.12.34:443: connect: connection refused
```

**救援步骤**：

```bash
# ① 立刻保存现场（重要，别急着删）
kubectl get mutatingwebhookconfiguration -o yaml > /tmp/mwc-backup.yaml
kubectl get validatingwebhookconfiguration -o yaml > /tmp/vwc-backup.yaml

# ② 找到罪魁祸首
kubectl get mutatingwebhookconfiguration -o json | jq -r '
  .items[] | "\(.metadata.name): \(.webhooks[] | .name + " failurePolicy=" + .failurePolicy + " ns=" + (.namespaceSelector|tostring))"'

# ③ 临时改成 Ignore（最快，不断业务）
kubectl patch mutatingwebhookconfiguration sidecar-injector --type=json \
  -p='[{"op":"replace","path":"/webhooks/0/failurePolicy","value":"Ignore"}]'

# ④ 或者直接删（如果确定要卸载）
kubectl delete mutatingwebhookconfiguration sidecar-injector

# ⑤ webhook 恢复后，再把 failurePolicy 改回 Fail（如果确实需要）
```

```text
正确的做法（避免死锁）：
① 必须配 namespaceSelector，排除自己的 namespace
   namespaceSelector:
     matchExpressions:
     - key: kubernetes.io/metadata.name
       operator: NotIn
       values: ["kube-system", "istio-system"]
② 或者用 objectSelector 排除自己的 Pod
③ failurePolicy 用 Ignore
④ webhook 服务至少 2 副本 + PDB
```

## 9.4 证书轮换：最隐蔽的定时炸弹

```text
webhook 的通信是 TLS，apiserver 要验证 webhook 服务的证书。
验证依据是 configuration 里的 caBundle。

问题：caBundle 是静态写进 configuration 的。
  证书轮换后，caBundle 不会自动更新 → 所有 webhook 调用失败
  → 错误看起来像网络问题：x509: certificate signed by unknown authority
```

```bash
# 检查当前 caBundle 与证书是否匹配
kubectl get mutatingwebhookconfiguration sidecar-injector -o jsonpath='{.webhooks[0].clientConfig.caBundle}' | base64 -d | openssl x509 -noout -subject -dates

# 对比 webhook 服务自己的证书
kubectl get secret -n istio-system sidecar-injector-certs -o jsonpath='{.data.cert\.pem}' | base64 -d | openssl x509 -noout -subject -dates
```

```text
两个日期不一致 / 证书已过期 → 这就是问题
```

**三种自动轮换方案**：

```text
方案 A：cert-manager（最主流）
  apiVersion: cert-manager.io/v1
  kind: Certificate
  metadata:
    name: sidecar-injector
    namespace: istio-system
  spec:
    secretName: sidecar-injector-certs
    dnsNames:
    - sidecar-injector.istio-system.svc
    issuerRef:
      name: selfsigned
      kind: ClusterIssuer

  + cert-manager 的 ca-injector 会自动把 caBundle 写进 webhook configuration

方案 B：手动脚本 + CronJob
  openssl 生成 → 更新 Secret → patch webhook caBundle
  （简单但容易忘）

方案 C：用 Operator 自带的管理（istio 的 istioctl、cert-manager 之外）
```

**检查清单**：

```bash
# 遍历所有 webhook，检查 caBundle 是否为空或过期
for w in $(kubectl get validatingwebhookconfiguration -o jsonpath='{.items[*].metadata.name}'); do
  echo "=== $w"
  kubectl get validatingwebhookconfiguration $w -o json | jq -r '
    .webhooks[] | "\(.name) fail=\(.failurePolicy) timeout=\(.timeoutSeconds)s caBundle_len=\((.clientConfig.caBundle // "")|length)"'
done
```

```text
caBundle_len = 0  → 用的是系统 CA（基本都错，会失败）
caBundle_len 很小 → 可能是错的
```

## 9.5 webhook 慢导致的全局变慢

```promql
# 每个 webhook 的调用耗时 P99
histogram_quantile(0.99,
  sum by (webhook, le) (
    rate(apiserver_admission_webhook_admission_duration_seconds_bucket[5m])
  ))

# 每个 webhook 的调用次数
sum by (webhook) (rate(apiserver_admission_webhook_admission_duration_seconds_count[5m]))

# 被拒绝的次数
sum by (webhook) (rate(apiserver_admission_webhook_rejection_count[5m]))
```

**一次真实事故**：

```text
现象：
  所有 Pod 创建延迟从 0.2 秒涨到 8 秒
  apiserver 的 CPU 不高，etcd 正常
  业务无报错，只是"部署变慢了"

排查：
① apiserver_request_duration_seconds P99 涨到 8s
② 拆解：
   apiserver_admission_webhook_admission_duration_seconds
     webhook="validate.kyverno.svc-fail"  P99 = 7.8s  ← 找到
③ 看 kyverno 的 Pod：
   READY 1/1（看起来正常）
   但日志里有大量 "context deadline exceeded"
④ 根因：
   kyverno 的 validatingwebhook 配的是 failurePolicy: Ignore
   → 所以请求最终成功了（没报错）
   → 但每次都等满 timeoutSeconds=10 才放弃（实际 7.8s 是被上游超时打断）
⑤ 进一步：kyverno 的 policy 里引用了一个外部 API（镜像仓库白名单校验）
   那个 API 响应 8 秒

修复：
  ① 立刻：把那个 policy 改成 Audit 模式（不阻塞）
  ② 短期：timeoutSeconds 10 → 3
  ③ 长期：镜像白名单改成同步的本地缓存，不查外部 API
```

::: warn 小心踩坑
- **`failurePolicy: Ignore` 不代表没有代价**。它会等满 `timeoutSeconds` 才放弃，这期间请求一直被阻塞。
- **webhook 数量会叠加**。5 个 webhook × 3 秒 = 15 秒最坏情况。数字一大就是分钟级延迟。
- **`reinvocationPolicy: IfNeeded` 会让 mutating webhook 被调用两轮**，耗时翻倍。
- **webhook 的 `sideEffects` 配错会让 `kubectl apply --dry-run=server` 失败**，很多人卡在这里。
:::

## 9.6 webhook 的容量规划

```text
webhook 服务的 QPS 需求 = 集群的资源创建速率

一个 200 节点集群在滚动发布时的创建速率：
  Deployment 更新 → 每秒 5-20 个 Pod 创建
  加上 ReplicaSet/ConfigMap 等 → 每秒 30-50 个 webhook 调用

webhook 单副本的性能：
  简单的 label 注入：~500 QPS
  复杂的策略校验（要有缓存）：~50-100 QPS
  调用外部 API：~10 QPS（受外部限制）

结论：
  注入类 webhook        2 副本足够
  策略引擎（OPA/Kyverno） 3 副本 + 本地缓存
  调外部 API 的          必须加异步 + 缓存，不要同步阻塞
```

```yaml
# webhook 服务的标准部署
apiVersion: apps/v1
kind: Deployment
metadata:
  name: webhook
spec:
  replicas: 2
  strategy:
    rollingUpdate:
      maxUnavailable: 1
  template:
    spec:
      # 关键：webhook 自己要被优先调度
      priorityClassName: system-cluster-critical
      # 关键：不能自己拦自己（用 namespaceSelector 更靠谱，但这个也保险）
      topologySpreadConstraints:
      - maxSkew: 1
        topologyKey: kubernetes.io/hostname
        whenUnsatisfiable: ScheduleAnyway
        labelSelector:
          matchLabels: { app: webhook }
      containers:
      - name: webhook
        resources:
          requests: { cpu: 200m, memory: 256Mi }
          limits:   { cpu: 2,    memory: 1Gi }
        # 关键：慢的时候能扩
        # 用 HPA 按 CPU 或者自定义指标
---
# PDB 保证滚动时至少有 1 个可用
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: webhook
spec:
  minAvailable: 1
  selector:
    matchLabels: { app: webhook }
```

```text
为什么 webhook 要用 system-cluster-critical：
  它是"关键路径上的组件"，节点资源紧张时不能被驱逐
  否则：节点资源紧张 → 驱逐 webhook → webhook 不可用 → 无法创建 Pod → 无法扩容
```

## 9.7 内置准入插件：不需要部署但要注意

```bash
# 看启用了哪些内置插件
kubectl -n kube-system get pod kube-apiserver-<node> -o yaml | grep enable-admission-plugins
```

**默认启用且容易出问题的**：

| 插件 | 作用 | 坑 |
|---|---|---|
| `NamespaceLifecycle` | 阻止在 Terminating ns 里创建 | 卡在 Terminating 的 ns 无法创建资源 |
| `LimitRanger` | 应用 LimitRange | 没有配 LimitRange 时不生效 |
| `ServiceAccount` | 自动挂载 SA token | 1.24 后不再自动创建 Secret |
| `ResourceQuota` | 强制配额 | 配额满了报 `exceeded quota` |
| `NodeRestriction` | 限制 kubelet 权限 | 必须启用（安全） |
| `PodSecurity` | 1.25 GA，替代 PSP | 命名空间要打 label，否则不生效 |

```yaml
# PodSecurity：1.25 之后的标准做法
apiVersion: v1
kind: Namespace
metadata:
  name: prod
  labels:
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
```

```text
三个级别：
  privileged  无限制
  baseline    禁止明显的危险配置（hostNetwork、privileged、hostPath）
  restricted  最严（必须非 root、必须 drop capabilities、必须 seccomp）

建议：
  生产 namespace  → enforce: restricted（或 baseline）
  先上 warn + audit 观察一周，再上 enforce
```

## 9.8 webhook 排查清单

```bash
# 一键检查所有 webhook 的健康状况
cat > /tmp/webhook-check.sh <<'EOF'
#!/bin/bash
echo "=== MutatingWebhookConfiguration ==="
kubectl get mutatingwebhookconfiguration -o json | jq -r '
  .items[] | .metadata.name as $n | .webhooks[] |
  "\($n)\t\(.name)\tfail=\(.failurePolicy)\ttimeout=\(.timeoutSeconds)\tcaLen=\((.clientConfig.caBundle // "")|length)"' | column -t

echo ""
echo "=== ValidatingWebhookConfiguration ==="
kubectl get validatingwebhookconfiguration -o json | jq -r '
  .items[] | .metadata.name as $n | .webhooks[] |
  "\($n)\t\(.name)\tfail=\(.failurePolicy)\ttimeout=\(.timeoutSeconds)\tcaLen=\((.clientConfig.caBundle // "")|length)"' | column -t

echo ""
echo "=== webhook 服务端点 ==="
kubectl get endpoints -A | grep -iE 'webhook|inject|kyverno|gatekeeper|opa'
EOF
chmod +x /tmp/webhook-check.sh && /tmp/webhook-check.sh
```

```text
检查要点：
① timeout 是 10 的 → 改小
② caLen 是 0 或很小 → 证书有问题
③ failurePolicy=Fail 且服务是单副本 → 高危
④ endpoints 是空的 → 服务挂了
```

::: tip 一句话记住
准入 webhook 是**唯一能把"创建资源"这件事彻底打死**的组件。
所有的 webhook 都必须满足四条：**timeout ≤ 3 秒、failurePolicy 想清楚、至少 2 副本、有自己的 namespaceSelector**。
:::

::: note 补充说明
1.30 引入了 `MutatingAdmissionPolicy` / `ValidatingAdmissionPolicy`（CEL 表达式，不需要 webhook 服务），这是 webhook 的长期替代方案。它直接在 apiserver 里执行，没有网络调用，没有证书问题，延迟从毫秒级降到微秒级。如果只是简单的校验（比如"必须打 label"、"image 必须来自某仓库"），优先用 AdmissionPolicy 而不是 webhook。
:::

::: do 动手试试
```bash
# 1. 跑上面的检查脚本，看你的集群有几个 webhook
# 2. 测一下 webhook 对创建的影响
time kubectl create deployment t1 --image=nginx
time kubectl delete deployment t1
# 如果超过 2 秒，就有 webhook 在拖慢

# 3. 看 webhook 的调用耗时分布
kubectl get --raw /metrics | grep apiserver_admission_webhook_admission_duration_seconds | \
  grep -E 'le="(0.1|0.5|1|5)"' | head -20

# 4. 看 webhook 的失败次数
kubectl get --raw /metrics | grep apiserver_admission_webhook_fail_open_count
kubectl get --raw /metrics | grep apiserver_admission_webhook_rejection_count

# 5. 模拟 webhook 不可用（在测试集群！）
# 把 webhook 的 Service 改成不存在的 selector
kubectl patch svc -n istio-system sidecar-injector -p '{"spec":{"selector":{"app":"nonexistent"}}}'
kubectl create deployment test --image=nginx    # 看会不会失败
# 恢复
kubectl patch svc -n istio-system sidecar-injector -p '{"spec":{"selector":{"app":"sidecar-injector"}}}'
```
:::
