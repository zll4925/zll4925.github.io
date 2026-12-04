# 第 21 章　CRD 与 Operator：把运维知识写成代码

前面二十章讲的都是"怎么用 K8s 已有的能力"。但有一类需求它原生不支持：

> "我要一个 MySQL 集群：1 主 2 从，主库挂了自动切换，每天备份，磁盘满了自动扩容。"

用 Deployment 做不到（它不懂主从）。用 StatefulSet 只解决了一半（它不懂切换）。

**Operator 就是"把人的运维经验编码成控制器"。** 这一章讲它的原理、边界和落地的坑。

## 21.1 从 CRD 说起：给 K8s 加一个新物种

K8s 的 API 是可扩展的。你可以注册一个新的资源类型：

```yaml
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: mysqlclusters.db.example.com
spec:
  group: db.example.com
  names:
    kind: MySQLCluster
    plural: mysqlclusters
    singular: mysqlcluster
    shortNames: ["myc"]
  scope: Namespaced
  versions:
  - name: v1
    served: true
    storage: true
    schema:
      openAPIV3Schema:
        type: object
        properties:
          spec:
            type: object
            required: ["replicas", "version"]
            properties:
              replicas:
                type: integer
                minimum: 1
                maximum: 5
              version:
                type: string
                enum: ["8.0.35", "8.0.36"]
              storage:
                type: string
                default: "100Gi"
              backup:
                type: object
                properties:
                  schedule: {type: string}
                  retention: {type: integer, default: 7}
          status:
            type: object
            properties:
              phase: {type: string}
              readyReplicas: {type: integer}
              primary: {type: string}
    additionalPrinterColumns:          # kubectl get 时显示哪些列
    - {name: Version, type: string, jsonPath: .spec.version}
    - {name: Ready, type: string, jsonPath: .status.readyReplicas}
    - {name: Primary, type: string, jsonPath: .status.primary}
    - {name: Age, type: date, jsonPath: .metadata.creationTimestamp}
```

注册之后，你就可以：

```bash
kubectl apply -f my-cluster.yaml    # kind: MySQLCluster
kubectl get myc                      # 短名
kubectl get myc -o yaml
```

**但此时它只是个"数据容器"——你写进去什么，它就存什么，不会创建任何 MySQL。** 让它真正干活的，是控制器。

::: warn CRD 的 schema 一定要写
不写 `openAPIV3Schema`（或用 `x-kubernetes-preserve-unknown-fields: true`）的 CRD，等于放弃了所有校验。用户写错字段名（`replica` vs `replicas`），apiserver 照收，控制器读不到，然后"什么都没发生"——这是最难查的一类问题。

**schema 是你的第一道防线**，`required`、`enum`、`minimum`、`pattern` 都用上。
:::

## 21.2 控制器模式：K8s 的核心思想

所有控制器（包括 K8s 自己的）都是同一个循环：

```go
for {
    // ① 观察：当前状态是什么？
    actual := getActualState()

    // ② 比较：和期望状态差在哪？
    desired := getDesiredState()
    if equal(actual, desired) {
        continue          // 已经一致，什么都不做
    }

    // ③ 调谐：让现实靠近期望
    reconcile(actual, desired)
}
```

三个关键性质：

**① Level-triggered，不是 edge-triggered**

控制器不关心"发生了什么事件"，只关心"现在是什么状态"。收到 10 个事件和收到 1 个，结果一样——因为每次都重新读全量状态。

这个设计的好处：**控制器重启后不需要"重放事件"**，直接读当前状态就能继续。

**② 幂等（Idempotent）**

`reconcile()` 执行一次和执行十次，结果必须一样。因为控制器可能因为任何原因被重复触发（重试、resync、多副本选主切换）。

**③ 最终一致**

不保证"立刻生效"，只保证"最终会一致"。所以你的应用要能容忍短暂的不一致。

## 21.3 一个 Reconcile 函数长什么样

用 kubebuilder 生成的骨架（Go + controller-runtime）：

```go
func (r *MySQLClusterReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
    log := log.FromContext(ctx)

    // ① 读 CR
    var cluster dbv1.MySQLCluster
    if err := r.Get(ctx, req.NamespacedName, &cluster); err != nil {
        if apierrors.IsNotFound(err) {
            return ctrl.Result{}, nil      // 已删除，不用管
        }
        return ctrl.Result{}, err
    }

    // ② 处理删除（finalizer）
    if !cluster.DeletionTimestamp.IsZero() {
        if controllerutil.ContainsFinalizer(&cluster, "db.example.com/finalizer") {
            if err := r.cleanupExternalResources(ctx, &cluster); err != nil {
                return ctrl.Result{}, err
            }
            controllerutil.RemoveFinalizer(&cluster, "db.example.com/finalizer")
            if err := r.Update(ctx, &cluster); err != nil {
                return ctrl.Result{}, err
            }
        }
        return ctrl.Result{}, nil
    }

    // ③ 确保 finalizer 存在
    if !controllerutil.ContainsFinalizer(&cluster, "db.example.com/finalizer") {
        controllerutil.AddFinalizer(&cluster, "db.example.com/finalizer")
        if err := r.Update(ctx, &cluster); err != nil {
            return ctrl.Result{}, err
        }
    }

    // ④ 调谐：确保 StatefulSet 存在且符合期望
    sts := &appsv1.StatefulSet{}
    err := r.Get(ctx, types.NamespacedName{
        Name: cluster.Name + "-mysql", Namespace: cluster.Namespace,
    }, sts)

    if apierrors.IsNotFound(err) {
        // 不存在 → 创建
        sts = r.buildStatefulSet(&cluster)
        if err := controllerutil.SetControllerReference(&cluster, sts, r.Scheme); err != nil {
            return ctrl.Result{}, err
        }
        log.Info("creating StatefulSet", "name", sts.Name)
        if err := r.Create(ctx, sts); err != nil {
            return ctrl.Result{}, err
        }
        return ctrl.Result{Requeue: true}, nil
    } else if err != nil {
        return ctrl.Result{}, err
    }

    // ⑤ 存在 → 检查是否需要更新（副本数、镜像版本）
    if *sts.Spec.Replicas != cluster.Spec.Replicas {
        sts.Spec.Replicas = &cluster.Spec.Replicas
        if err := r.Update(ctx, sts); err != nil {
            return ctrl.Result{}, err
        }
    }

    // ⑥ 更新 status（这就是 kubectl get 看到的内容）
    cluster.Status.ReadyReplicas = sts.Status.ReadyReplicas
    cluster.Status.Phase = r.calculatePhase(&cluster, sts)
    if err := r.Status().Update(ctx, &cluster); err != nil {
        return ctrl.Result{}, err
    }

    // ⑦ 定期重新检查（比如 5 分钟一次，防止漏事件）
    return ctrl.Result{RequeueAfter: 5 * time.Minute}, nil
}
```

**这段代码里有七个必须理解的模式**，写 Operator 就是把这七个填对：

| 步骤 | 作用 | 常见错误 |
|---|---|---|
| ① 读 CR | 拿期望状态 | 忘了处理 NotFound |
| ② 处理删除 | 清理外部资源 | 忘了 finalizer，资源泄漏 |
| ③ 加 finalizer | 保证能清理 | 加了但不摘，对象永远删不掉 |
| ④ 创建资源 | 实现期望 | 忘了 `SetControllerReference`，删 CR 后子资源不回收 |
| ⑤ 更新资源 | 跟上变化 | 无条件 Update，导致无限循环 |
| ⑥ 更新 status | 让用户看到状态 | 用 `Update` 而不是 `Status().Update`，报错 |
| ⑦ Requeue | 兜底 | 不设，漏事件后永不修复 |

## 21.4 status 的写法：Conditions 是标准

K8s 里所有对象的 status 都用 **conditions** 表达"当前处于什么状态"：

```go
meta.SetStatusCondition(&cluster.Status.Conditions, metav1.Condition{
    Type:               "Ready",
    Status:             metav1.ConditionTrue,
    Reason:             "ClusterHealthy",
    Message:            "All 3 replicas are ready, primary is mysql-0",
    ObservedGeneration: cluster.Generation,
})
```

四条约定：

1. **`Type`** 是一个简短的标签（`Ready`、`Progressing`、`Degraded`）；
2. **`Status`** 只有 `True`/`False`/`Unknown`；
3. **`Reason`** 是机器可读的驼峰词（`ClusterHealthy`、`BackupFailed`）；
4. **`ObservedGeneration`** 记录"这个状态对应第几代 spec"。

**第 4 条最容易漏，但最有用**：用户改了 spec 之后，如果 `observedGeneration < generation`，说明控制器还没处理，此时看到的 status 是**旧的**。这就是第 2 章讲的那个判断方法。

## 21.5 什么时候该写 Operator

不是所有东西都值得写 Operator。判断标准：

| 条件 | 说明 |
|---|---|
| **有"运维知识"要编码** | 主从切换、分片扩容、备份恢复——这些步骤人做得来但容易出错 |
| **需要跨资源协调** | 一个 CR 要创建 StatefulSet + Service + Secret + CronJob + PDB |
| **需要持续对账** | 外部状态会漂移（云资源被手工改了），需要不断修正 |
| **使用频率高** | 团队每周都要部署一次，自动化收益明显 |

**不该写 Operator 的情况**：

- 只是想"用 YAML 部署一组固定资源" → 用 **Helm** 就够了；
- 只是一次性迁移 → 写个脚本；
- 逻辑简单到"创建三个 Deployment" → 用 **Kustomize**；
- 团队没有 Go 能力，也没有维护长期项目的计划 → **用现成的 Operator**。

::: tip 一句话记住
**Helm 管"部署一次"，Operator 管"一直正确"。判断标准是：有没有需要持续对账的运行时行为。**
:::

## 21.6 六个 Operator 反模式

**① 在 Reconcile 里做阻塞操作**

```go
// 错误：等 5 分钟，把整个控制器卡住
time.Sleep(5 * time.Minute)
```

控制器是**单线程处理队列**的（默认 1 个 worker）。一个 CR 卡住，所有 CR 都排队。

正确做法：`return ctrl.Result{RequeueAfter: 5 * time.Minute}, nil`。

**② 无条件 Update，导致无限循环**

```go
// 错误：每次都 Update，触发 watch，又进 Reconcile，再 Update……
cluster.Status.Phase = "Running"
r.Update(ctx, &cluster)
```

`Update` 会改变 `resourceVersion`，触发自己的 watch。必须**先比较，只有真变了才 Update**：

```go
if cluster.Status.Phase != "Running" {
    cluster.Status.Phase = "Running"
    r.Status().Update(ctx, &cluster)
}
```

**③ 用 `Update` 改 status**

```go
r.Update(ctx, &cluster)          // 会尝试改 spec，可能冲突
r.Status().Update(ctx, &cluster) // 正确
```

status 是子资源，必须用专门的接口。

**④ 忘了 `SetControllerReference`**

```go
// 错误：创建了 StatefulSet 但没设 owner
r.Create(ctx, sts)
```

后果：删了 CR，StatefulSet 还在（孤儿资源）。或者更糟——同名 CR 重建时，控制器发现"资源已存在"，但不知道是不是自己的。

**⑤ 在控制器里存状态**

```go
// 错误：把状态存在内存里
var lastReconcileTime = map[string]time.Time{}
```

控制器重启后状态丢失；多副本时各存各的。**所有状态必须存在 etcd（CR 的 status 里）或外部系统里。**

**⑥ 不做限流/退避**

外部 API（云厂商）失败时，立刻重试会打爆对方。用 `controller-runtime` 的 `workqueue` 默认指数退避，或者显式设：

```go
return ctrl.Result{}, err   // 会自动退避重试
```

## 21.7 现成的 Operator：优先用，别自己写

大部分场景已经有成熟的 Operator：

| 领域 | Operator | 成熟度 |
|---|---|---|
| 数据库 | CloudNativePG（Postgres）、Vitess（MySQL 分片）、Percona | 生产可用 |
| 消息队列 | Strimzi（Kafka）、RabbitMQ Cluster Operator | 生产可用 |
| 监控 | Prometheus Operator | 事实标准 |
| 证书 | cert-manager | 事实标准 |
| 备份 | Velero | 事实标准 |
| 网关 | Istio Operator、Kong Ingress | 生产可用 |
| 缓存 | Redis Operator（OT-container-kit） | 可用 |

**用现成 Operator 的三个注意点**：

1. **看它的 CRD 版本**：`v1alpha1` 的别用在生产（API 会变）；
2. **看它的权限**：很多 Operator 要 `cluster-admin`，这在多租户环境是风险；
3. **看它的升级路径**：CRD 升级经常出问题（schema 变更、数据迁移）。

::: warn Operator 的权限问题
Operator 通常需要 watch 所有 Namespace 的资源。这意味着它的 ServiceAccount 权限很大。

如果 Operator 有漏洞，攻击者可以通过它拿到集群权限。所以：
- Operator 单独部署在 `operators` Namespace；
- 用 `NetworkPolicy` 限制它的出站；
- 定期升级（Operator 本身也是软件，也有 CVE）；
- 非必要的 Operator 不要装（每多一个就多一个攻击面）。
:::

## 21.8 一个最小可用的 CRD + 控制器（不写 Go 的方案）

如果你的需求简单，可以用 **Kyverno 的 generate 规则** 或 **Crossplane** 实现"类 Operator"的效果，不用写代码。

**例：用 Kyverno 实现"创建 Namespace 自动建一整套资源"**

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: tenant-bootstrap
spec:
  rules:
  - name: create-quota
    match:
      any:
      - resources: {kinds: ["Namespace"]}
    generate:
      apiVersion: v1
      kind: ResourceQuota
      name: quota
      namespace: "{{request.object.metadata.name}}"
      data:
        spec:
          hard:
            requests.cpu: "10"
            requests.memory: 20Gi
            pods: "50"
  - name: create-netpol
    match:
      any:
      - resources: {kinds: ["Namespace"]}
    generate:
      apiVersion: networking.k8s.io/v1
      kind: NetworkPolicy
      name: default-deny
      namespace: "{{request.object.metadata.name}}"
      data:
        spec:
          podSelector: {}
          policyTypes: ["Ingress", "Egress"]
          egress:
          - ports: [{protocol: UDP, port: 53}, {protocol: TCP, port: 53}]
```

这个不需要写代码、不需要部署控制器、不需要维护。**对于"资源模板化"这类需求，Kyverno 是更轻的选择。**

**Crossplane** 则更进一步：可以用 K8s 的 API 管理云资源（RDS、S3、VPC），把"多云管理"统一成 K8s 对象。

## 21.9 Operator 的成熟度模型

社区有一个五级模型，用来判断一个 Operator 能不能上生产：

| 级别 | 能力 |
|---|---|
| **1. Basic Install** | 能部署 |
| **2. Seamless Upgrades** | 能升级（含 CRD 升级） |
| **3. Full Lifecycle** | 备份、恢复、扩容 |
| **4. Deep Insights** | 指标、日志、告警、事件 |
| **5. Auto Pilot** | 自动扩缩容、自动调优、故障自愈 |

**上生产的底线是 Level 3**。低于这个级别的 Operator，出问题时你还得手工救，那自动化就没意义了。

::: do 动手试试
写一个最简单的 CRD，观察"没有控制器时会发生什么"：

```bash
# ① 注册一个 CRD
kubectl apply -f - <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: websites.demo.example.com
spec:
  group: demo.example.com
  names: {kind: Website, plural: websites, singular: website, shortNames: [ws]}
  scope: Namespaced
  versions:
  - name: v1
    served: true
    storage: true
    schema:
      openAPIV3Schema:
        type: object
        properties:
          spec:
            type: object
            required: ["image"]
            properties:
              image: {type: string}
              replicas: {type: integer, minimum: 1, maximum: 5, default: 1}
          status:
            type: object
            properties:
              ready: {type: boolean}
EOF

# ② 创建一个 CR
kubectl apply -f - <<'EOF'
apiVersion: demo.example.com/v1
kind: Website
metadata: {name: my-site}
spec:
  image: nginx:1.25
  replicas: 2
EOF

# ③ 观察：CR 存在，但什么 Pod 都没创建
kubectl get ws
kubectl get pods          # 空的

# ④ 验证 schema 校验生效
kubectl patch ws my-site -p '{"spec":{"replicas":10}}' --type=merge
# 报错：must be less than or equal to 5

kubectl patch ws my-site -p '{"spec":{"image2":"x"}}' --type=merge
# 报错：unknown field "spec.image2"
```

第 ③ 步是关键认知：**CRD 只提供"存储和校验"，不提供"行为"。行为来自控制器。**
:::

下一章讲 Helm 和 GitOps：怎么把"一堆 YAML"变成"可管理、可审计、可回滚的交付流程"。
