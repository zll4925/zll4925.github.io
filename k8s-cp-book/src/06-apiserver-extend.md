# 第 6 章　apiserver 的扩展：CRD 与聚合层

> 每装一个 Operator，apiserver 就多一份负担。CRD 会把 etcd 撑大、把 LIST 变慢；聚合层会让 apiserver 多一跳网络。这一章讲清楚扩展的代价，以及什么时候该拒绝一个 CRD。

## 6.1 两条扩展路径

```text
路径一：CRD（CustomResourceDefinition）
  → 把自定义类型存进 etcd，由 apiserver 统一管理
  → 优点：简单、复用 apiserver 的全部能力（RBAC/审计/watch/准入）
  → 缺点：吃 etcd 空间、吃 apiserver 内存、没有自定义的存储语义

路径二：Aggregation Layer（聚合层）
  → 自己实现一个 apiserver，注册到 /apis/<group> 下
  → 优点：可以有自己的存储后端、自己的语义
  → 缺点：要靠自己实现认证/授权/审计的对接，容易出安全问题

还有一条"伪路径"：
  路径三：Webhook（准入 + 转换）
  → 不改存储，只改流程
  → 最常见的扩展方式，也是事故最多的方式
```

| 维度 | CRD | 聚合层 |
|---|---|---|
| 存储 | etcd（共享） | 自己定 |
| RBAC | 自动生成 | 要自己实现 |
| 审计 | 自动 | 要自己实现 |
| watch | 免费 | 要自己实现 |
| 准入 | 免费 | 要自己实现 |
| 性能影响 | 吃 etcd 和 apiserver | 不占 apiserver 资源 |
| 适用 | 95% 的场景 | metric-server、KEDA 这种 |

## 6.2 CRD 的真实代价

### 代价一：etcd 空间

```bash
# 看每个 CRD 在 etcd 里占多少键
ETCDCTL_API=3 etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  get /registry --prefix --keys-only | \
  awk -F/ '{print $3"/"$4}' | sort | uniq -c | sort -rn | head -20
```

```text
   8432 /registry/pods/prod
   3105 /registry/events/default
   1240 /registry/leases/kube-node-lease
    880 /registry/certificatesigningrequests
    612 /registry/prometheusrules/monitoring
    402 /registry/servicemonitors/monitoring      ← CRD
    388 /registry/configmaps/kube-system
    ...
```

**注意 `leases`**：1.14 之后 kubelet 的心跳存在 Lease 对象里，每个节点一个，10 秒更新一次。200 个节点就是每秒 20 次写 etcd。这是**正常情况下 etcd 最大的写入来源**。

```text
etcd 写入排序（200 节点集群）：
① Lease 更新       ~20 次/秒
② Event            ~10 次/秒（好的话；坏的话几百次）
③ Pod status       ~5 次/秒
④ CRD 状态更新     ~1-3 次/秒（Operator 越多越高）
```

::: warn 小心踩坑
- **`status` 子资源的更新也写 etcd**。一个 Operator 每 10 秒 reconcile 一次、每次都改 status，就是 0.1 次/秒 × CRD 数量。装 50 个 Operator，光 status 就能把 etcd 写满。
- **`events` 是 etcd 空间的第一大杀手**。默认 TTL 1 小时，但如果 `--event-ttl` 被调大，或者有大量失败重试，events 能占到 db 的 50%。
- **`--etcd-events-servers-overrides` 把 events 分到独立的 etcd**，这是大集群的标配。
:::

### 代价二：apiserver 内存

```text
每个 CRD 都会注册进 apiserver 的 discovery 和 scheme
每个 watch 都占 apiserver 内存（每个 watch 约 20-50 KB 基础开销 + 对象缓存）

1000 个 CRD × 每个 3 个 controller watch
→ 3000 个 watch
→ 光 watch 的基础开销就有 200 MB+

再加上 informer 缓存（每个 controller 缓存一份全量对象）
→ 一个装了很多 Operator 的集群，apiserver 内存 16 GB 起步
```

```bash
# 看当前的 watch 数量
kubectl get --raw /metrics | grep apiserver_longrunning_requests
# apiserver_longrunning_requests{verb="WATCH",...} 1234

# 看 apiserver 内存
kubectl top pod -n kube-system -l component=kube-apiserver
```

### 代价三：openapi 文档膨胀

```bash
# 看 openapi 的大小（这个是很多人忽略的）
kubectl get --raw /openapi/v2 | wc -c
# 12000000  ← 12 MB

# 每装一个 CRD，这个数字就涨一次
# 而 kubectl 每次执行都要拉一次（有缓存但会过期）
```

```text
openapi 太大导致的问题：
① kubectl 首次执行慢（要下载 12 MB）
② 客户端缓存频繁失效（CRD 一更新就失效）
③ apiserver 序列化 openapi 消耗 CPU
```

**缓解**：

```bash
--openapi-max-request-in-flight=5     # 限制并发序列化
```

## 6.3 CRD 设计时必须做对的五件事

### 第一件：一定要有 status 子资源

```yaml
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: databases.example.com
spec:
  group: example.com
  names:
    kind: Database
    plural: databases
    singular: database
    shortNames: [db]
  scope: Namespaced
  versions:
  - name: v1
    served: true
    storage: true
    subresources:
      status: {}          # ← 必须有
    schema:
      openAPIV3Schema:
        type: object
        properties:
          spec:
            type: object
            required: [size, version]
            properties:
              size:
                type: integer
                minimum: 1
                maximum: 100
              version:
                type: string
                enum: ["14", "15", "16"]
          status:
            type: object
            properties:
              phase:
                type: string
              observedGeneration:
                type: integer
              conditions:
                type: array
                items:
                  type: object
                  properties:
                    type: { type: string }
                    status: { type: string }
                    reason: { type: string }
                    lastTransitionTime: { type: string, format: date-time }
```

**为什么必须有 status**：有了 `status` 子资源，更新 status 走 `/status` 端点，`metadata.generation` 不会变，controller 不会因为"自己改了 status"而触发新的 reconcile，避免死循环。

### 第二件：一定要有字段校验

```yaml
schema:
  openAPIV3Schema:
    type: object
    properties:
      spec:
        type: object
        required: [size]        # ← required
        properties:
          size:
            type: integer
            minimum: 1          # ← 范围
            maximum: 100
          version:
            type: string
            enum: ["14", "15", "16"]   # ← 枚举
          replicas:
            type: integer
            minimum: 1
            maximum: 9
```

```text
没有校验的 CRD 是"etcd 的垃圾桶"：
  用户传了一个 size: -5
  → 存进 etcd
  → controller 崩了
  → 没有人知道为什么

有校验的 CRD：
  用户传 size: -5
  → apiserver 直接返回 422
  → 问题在创建时暴露
```

### 第三件：控制对象大小

```text
单个对象超过 1.5 MB 会有问题：
  etcd 默认 request 限制 1.5 MB（--max-request-bytes）
  → 超过就返回 413

而 CRD 很容易变大：
  一个 PrometheusRule 写 500 条告警规则 = 800 KB
  一个 ConfigMap 塞配置文件 = 1 MB
```

```bash
# 找最大的对象
kubectl get --raw /metrics | grep apiserver_request_body_sizes
# 或者直接查 etcd
etcdctl get /registry --prefix --keys-only | wc -l
```

### 第四件：谨慎使用 finalizer

```text
finalizer 的作用：让"删除"变成"先清理，后删除"
问题：controller 挂了 → 对象永远 Terminating → 无法删除

实战中最常见的事故：
一个 Operator 被卸载了（或者 namespace 被删了）
→ 它的 finalizer 还在
→ 所有相关 CR 永远卡在 Terminating
→ 无法删除、无法重建、无法升级
```

**救急手段**：

```bash
# 强制移除 finalizer（危险，会导致资源泄漏）
kubectl patch database mydb -n prod \
  --type=merge -p '{"metadata":{"finalizers":null}}'

# 或者直接改 etcd（最后手段）
etcdctl del /registry/example.com/databases/prod/mydb
```

```text
正确做法：
① finalizer 的清理逻辑必须有超时（比如 5 分钟后就放弃）
② Operator 必须有"清理遗留 finalizer"的兜底逻辑
③ namespace 删除前先确认里面的 CR 都能正常删
```

### 第五件：版本升级路径想清楚

```yaml
versions:
- name: v1
  served: true
  storage: false        # 不再存储
- name: v2
  served: true
  storage: true         # 存储新版本
```

```text
从 v1 升到 v2 必须提供 conversion：
  方案 A：None（只改 apiVersion，字段不同但结构兼容）
  方案 B：Webhook conversion（字段结构变了，要转换）

方案 B 的坑：
  ① conversion webhook 挂了 → 所有读写都失败（整个 CRD 不可用）
  ② conversion webhook 的性能直接影响 apiserver
  ③ 必须配置 failurePolicy: Fail（不能 Ignore，否则数据会错乱）
```

## 6.4 聚合层：metric-server 为什么总挂

**聚合层的工作原理**：

```text
kubectl top pods
    │
    ▼
apiserver 发现 /apis/metrics.k8s.io 是聚合的
    │
    ▼
反向代理到 metric-server 的 Service（APIService 对象）
    │
    ▼
metric-server 再查每个节点的 kubelet /stats/summary
```

```yaml
apiVersion: apiserver.k8s.io/v1
kind: APIService
metadata:
  name: v1beta1.metrics.k8s.io
spec:
  service:
    name: metrics-server
    namespace: kube-system
    port: 443
  group: metrics.k8s.io
  version: v1beta1
  insecureSkipTLSVerify: false
  groupPriorityMinimum: 100
  versionPriority: 100
```

**典型的故障链**：

```text
1. metric-server Pod 挂了
2. apiserver 的反向代理连不上
3. kubectl top 报 "service unavailable"
4. 同时：HPA 也无法获取指标 → 所有 HPA 停止扩缩容
5. 如果 HPA 用了 behavior.scaleDown，可能误缩容
```

```bash
# 检查聚合层的健康状况（这个命令很多人不知道）
kubectl get apiservice
# NAME                                   SERVICE                AVAILABLE   AGE
# v1.                                     Local                  True        120d
# v1.apps                                Local                  True        120d
# v1beta1.metrics.k8s.io                 kube-system/metrics-server   True   120d
#                                        ↑ 如果是 False，就是它的问题

# 看具体原因
kubectl get apiservice v1beta1.metrics.k8s.io -o yaml
# status:
#   conditions:
#   - message: 'service/metrics-server in "kube-system" is not working'
#     reason: ServiceUnavailable
```

::: warn 小心踩坑
- **`apiservice` 的 `AVAILABLE=False` 会让 `kubectl api-resources` 变慢**（每个不可用的都会超时重试）。
- **聚合层的证书轮换很麻烦**：`--proxy-client-cert-file` 过期后所有聚合 API 失效，但错误的 401 看起来像权限问题。
- **聚合层请求会占 apiserver 的 inflight**，一个慢的聚合 API 会拖慢整个 apiserver。
:::

## 6.5 该不该装这个 CRD：一个检查清单

在批准任何 Operator 之前，问这七个问题：

```text
① 这个 CRD 会在 etcd 里存多少对象？
   估算方式：对象数 × 平均大小
   超过 1 万个对象或 500 MB → 必须评估

② 它的 controller 有没有限速？
   没限速的 controller 在大规模下会打爆 apiserver
   看 workqueue 的 rate limiter 配置

③ 它的 status 更新频率是多少？
   每个对象每秒更新一次 status = 灾难
   应该只在真正变化时更新

④ 它有没有 webhook？webhook 的 failurePolicy 是什么？
   failurePolicy: Fail + 单副本 = 单点故障

⑤ 它的 CRD 有没有 openapi schema？
   没有 schema 的 CRD（x-kubernetes-preserve-unknown-fields）是黑洞

⑥ 它有没有 finalizer？清理逻辑有超时吗？

⑦ 卸载路径清楚吗？卸载后残留的 CR 怎么办？
```

**这七个问题里任何一个答不上来，就先别装。**

## 6.6 实际的 CRD 数量控制

```bash
# 当前集群有多少 CRD
kubectl get crd | wc -l

# 每个 CRD 有多少对象（这个更关键）
for crd in $(kubectl get crd -o jsonpath='{.items[*].metadata.name}'); do
  n=$(kubectl get "$crd" -A --no-headers 2>/dev/null | wc -l)
  echo "$n $crd"
done | sort -rn | head -20
```

```text
参考阈值（200 节点集群）：
  CRD 数量 < 100       无感
  CRD 数量 100-300     注意 openapi 大小和 apiserver 内存
  CRD 数量 > 300       必须做优化，否则 kubectl 会明显变慢

单个 CRD 的对象数 > 10000   要考虑换存储（用外部数据库，不用 etcd）
```

::: tip 一句话记住
CRD 不是“免费的扩展点”。每装一个 Operator，你就在 etcd 里多了一份负担、在 apiserver 里多了一个 watch、在 kubectl 启动时多了一秒等待。
**装之前先问：它有多少对象、多久写一次 status、webhook 是不是单副本。**
:::

::: note 补充说明
1.16 之后，apiserver 默认开启 `--enable-aggregator-routing`，聚合层会直接连 Pod IP 而不是走 Service，能绕过 kube-proxy。如果 metric-server 只有部分副本可用，可以查这个参数是不是开着。
:::

::: do 动手试试
```bash
# 1. 清点集群的扩展负担
echo "CRD 数量: $(kubectl get crd --no-headers | wc -l)"
echo "APIService 中有不可用的:"
kubectl get apiservice --no-headers | awk '$3!="True"'

# 2. 找对象最多的 CRD
for crd in $(kubectl get crd -o jsonpath='{.items[*].metadata.name}'); do
  n=$(kubectl get "$crd" -A --no-headers 2>/dev/null | wc -l)
  [ "$n" -gt 100 ] && echo "$n $crd"
done | sort -rn

# 3. openapi 有多大
kubectl get --raw /openapi/v2 | wc -c

# 4. 看 events 占了 etcd 多少
etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  get /registry/events --prefix --keys-only | wc -l
```
:::
