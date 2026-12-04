# 第 2 章　对象模型：K8s 的"法律体系"

K8s 里的所有东西都是对象：一个 Pod 是对象，一个 Service 是对象，一条 RBAC 规则是对象，连"这个 Namespace 该有多少配额"也是对象。

这一章讲清楚对象的**结构规律**。掌握规律之后，任何新对象（包括你从没见过的 CRD）你都能在 5 分钟内看懂它怎么用。

## 2.1 每个对象都长这样

不管什么类型，骨架永远一样：

```yaml
apiVersion: apps/v1        # ① 属于哪个 API 组、哪个版本
kind: Deployment           # ② 是什么类型
metadata:                  # ③ 身份信息
  name: web
  namespace: default
  labels:
    app: web
  annotations:
    deploy/owner: team-a
spec:                      # ④ 你要的期望状态（你写）
  replicas: 3
  ...
status:                    # ⑤ 当前实际状态（系统写）
  readyReplicas: 3
```

**① `apiVersion` + `kind` 唯一确定"这是什么"**。这对组合叫 GVK（Group/Version/Kind）。装 CRD 时如果写错组名，就会报 `no matches for kind`。

**④ `spec` 和 ⑤ `status` 必须分开**，这是 K8s 最重要的设计之一：

- `spec` 是你的意图，**只有你能改**（或者说，只有被授权的客户端能改）；
- `status` 是系统的汇报，**只有控制器能改**。

分开之后，"我想要什么"和"现在是什么"就有了两个独立的存储位置。**对答案的本质，就是比较 spec 和 status**。如果混在一起，控制器改状态时会覆盖你的意图，整个模型就崩了。

::: warn 踩坑现场
有人手动 `kubectl edit` 改 `status`，发现改完立刻变回去了。因为控制器下一次 reconcile 就把它覆盖了。**status 是只读的观测结果，不是配置项。**
:::

## 2.2 三个版本号，别搞混

对象里有三个容易混的"版本"：

| 字段 | 谁在变 | 用途 |
|---|---|---|
| `metadata.resourceVersion` | 每次写入都变（etcd 全局递增） | 乐观锁、watch 断点续传 |
| `metadata.generation` | **只有 spec 变才递增** | 判断"控制器有没有处理完最新配置" |
| `metadata.creationTimestamp` | 创建时固定 | 创建时间 |

`generation` 的用法很实用。你可以这样判断一次发布有没有生效：

```bash
kubectl get deploy web -o jsonpath='{.metadata.generation} {.status.observedGeneration}'
# 输出 "5 5" 表示控制器已经处理到第 5 代
# 输出 "5 4" 表示控制器还没跟上，你看到的 status 是旧的
```

同理，`kubectl rollout status` 卡住时，先比这两个数。如果不相等，说明 controller 根本没在处理，问题在控制面（可能 controller-manager 挂了或 webhook 卡住了），而不是你的应用起不来。

## 2.3 labels 和 annotations：长得像，用途完全不同

两个都是 key-value，但命运不同：

| | labels | annotations |
|---|---|---|
| 能被查询/筛选吗 | **能**（`-l app=web`） | 不能 |
| 能用来选对象吗 | **能**（Service 选 Pod、RS 选 Pod） | 不能 |
| 大小限制 | key 63 字符，value 63 字符 | 总共 256KB |
| 典型用途 | 分组、选择、拓扑 | 备注、配置、工具元数据 |

label 的 key 有格式要求：`前缀/名字`，前缀是 DNS 域名，名字最长 63 字符。**这解释了一个常见报错**：`metadata.labels: Invalid value: "...": must be no more than 63 characters`。把长内容放 annotation。

实践中有一套**推荐标签**（照着写，监控和成本分摊会舒服很多）：

```yaml
labels:
  app.kubernetes.io/name: web           # 应用名
  app.kubernetes.io/instance: web-prod  # 实例名
  app.kubernetes.io/version: "1.25"     # 版本
  app.kubernetes.io/component: frontend # 组件角色
  app.kubernetes.io/part-of: shop       # 属于哪个系统
  app.kubernetes.io/managed-by: helm    # 谁在管
```

::: warn 最致命的一个坑：label 一旦被改，Service 就可能瞬间失去所有后端
Service 是靠 label selector 找 Pod 的。如果你给 Pod 改了 label，而新 label 不匹配 Service 的选择器，Service 的 Endpoints 会立刻变空——**表现为"所有请求 503"，但 Pod 全是 Running**。

排查口诀：**Pod 都 Running 但服务不通，第一件事是对比 Service 的 selector 和 Pod 的 labels。**
:::

另一个隐蔽的坑：**两个工作负载的 selector 重叠**。如果 Deployment A 的 selector 是 `app=web`，Deployment B 的 Pod 也带了 `app=web`，那么 A 的 ReplicaSet 会认为自己"多创建了"B 的 Pod，然后删掉它们。K8s 不会阻止你，只会互相残杀。表现为"Pod 莫名被删，重启计数一直涨，日志里没有任何错误"。

## 2.4 ownerReference 与级联删除

你删一个 Deployment，它的 Pod 会自动消失。为什么？因为**所有权链**：

```
Deployment ──owns──> ReplicaSet ──owns──> Pod
```

每个子对象的 `metadata.ownerReferences` 里记着父对象的 uid。GC 控制器（kube-controller-manager 里的 garbage collector）定期扫描：**如果一个对象的 owner 不存在了，就删掉它**。

删除时有三种级联策略：

| 策略 | 行为 | 什么时候用 |
|---|---|---|
| `Background`（默认） | 立刻删除父对象，GC 在后台删子对象 | 绝大多数情况 |
| `Foreground` | 父对象进入 `deletionTimestamp`，等子对象全删完才真删 | 需要确保顺序 |
| `Orphan` | 只删父对象，子对象保留（去掉 ownerReference） | 迁移、保留 Pod 排查 |

```bash
kubectl delete deploy web --cascade=orphan   # 留下 Pod
```

有个必知的细节：**跨 Namespace 不能设 ownerReference**。所以"我在 A 命名空间建个东西，它自动管 B 命名空间的对象"是做不到的，得靠 Operator 自己实现。

## 2.5 finalizer：删除时的"等一下"

有些清理工作不能靠 GC 完成，比如"删 LoadBalancer Service 之前，得先去云厂商把 SLB 删掉"。这就需要 finalizer。

机制很巧妙：

1. 对象上带 `metadata.finalizers: ["service.kubernetes.io/load-balancer-cleanup"]`；
2. 你 `kubectl delete` 时，**对象不会被真删**，只会被打上 `deletionTimestamp`；
3. 控制器看到 `deletionTimestamp` 非空，去做清理；
4. 清理完，控制器把这个 finalizer 从数组里移除；
5. 数组空了，apiserver 才真正删除对象。

**这就是"删不掉"的元凶**。你 `kubectl delete ns test`，然后 `kubectl get ns` 一直显示 `Terminating`，卡几小时——因为某个 finalizer 对应的控制器已经不在了（或被删了），没人来摘掉它。

```bash
# 看谁卡住了
kubectl get ns test -o jsonpath='{.status.conditions}'
kubectl get ns test -o json | jq '.spec.finalizers'

# 强行摘掉（危险，只在确认资源已清理后做）
kubectl patch ns test -p '{"metadata":{"finalizers":null}}' --type=merge
```

::: warn 关于强删 Namespace
`kubectl delete ns --force --grace-period=0` 并不能真的删掉卡住的 Namespace，只是让它进入更奇怪的状态。正确做法是：
1. 找到 `spec.finalizers` 里卡住的那个；
2. 确认它对应的资源（比如某个 APIService、某个 CRD）已经不存在；
3. 用 `kubectl proxy` + `curl -X PUT` 直接改 `/api/v1/namespaces/test/finalize`。

如果集群里有 `metrics.k8s.io` 的 APIService 但 metrics-server 被删了，几乎必然导致所有 Namespace 删不掉。这是新手最常撞的一个坑。
:::

## 2.6 命名空间：不是"文件夹"

Namespace 常被当成目录，但它只是个**字符串字段**，作用是：

1. 名字作用域（不同 ns 里可以有同名 Deployment）；
2. RBAC 的作用范围；
3. 配额的边界；
4. 网络策略的默认范围。

它**不是**：
- ❌ 网络隔离（默认所有 ns 之间 Pod 可以互通，要靠 NetworkPolicy）
- ❌ 资源隔离（一个 ns 的 Pod 可以吃满整台机器，除非设 LimitRange/Quota）
- ❌ 安全边界（能创建 Pod 基本等于能拿到节点权限，见第 15 章）

系统自带的几个：

| Namespace | 放什么 |
|---|---|
| `default` | 你不指定就放这 |
| `kube-system` | 控制面组件、CoreDNS、kube-proxy |
| `kube-public` | 所有人可读，通常放集群信息 ConfigMap |
| `kube-node-lease` | 每个节点的 Lease 对象（心跳），1.14+ 用来减轻 apiserver 压力 |

## 2.7 常用资源一张表

新手最痛苦的是"我想干 X，该用哪个 kind"。这张表按用途归类：

| 想干什么 | 用什么 kind | 备注 |
|---|---|---|
| 跑一个无状态服务 | `Deployment` | 99% 的场景 |
| 跑一个有状态服务 | `StatefulSet` | 需要稳定网络标识/独立存储 |
| 每个节点跑一个 | `DaemonSet` | 日志采集、网络插件、监控 agent |
| 跑一次就结束 | `Job` | 迁移、批处理 |
| 定时跑 | `CronJob` | 备份、报表 |
| 暴露服务（集群内） | `Service` (ClusterIP) | |
| 暴露服务（集群外） | `Service` (NodePort/LoadBalancer) 或 `Ingress` | 七层用 Ingress |
| 存配置 | `ConfigMap` | 非敏感 |
| 存密码 | `Secret` | 只是 base64，不是加密 |
| 存数据 | `PersistentVolumeClaim` | 申请存储 |
| 定时扩缩容 | `HorizontalPodAutoscaler` | |
| 中断保护 | `PodDisruptionBudget` | 驱逐时保底 |
| 权限 | `Role` / `ClusterRole` + `Binding` | |
| 配额 | `ResourceQuota` / `LimitRange` | |
| 网络隔离 | `NetworkPolicy` | 需要 CNI 支持 |
| 自定义资源 | `CustomResourceDefinition` | 扩展 K8s |

## 2.8 探索 API 的三个命令

不需要背 API，需要会查：

```bash
# ① 这个集群支持哪些资源？短名是什么？是否 namespaced？
kubectl api-resources
kubectl api-resources | grep -i ingress

# ② 这个字段什么意思？有哪些可选值？
kubectl explain deployment.spec.strategy
kubectl explain pod.spec.containers.resources --recursive

# ③ 这个对象现在长什么样（包含默认值）？
kubectl get deploy web -o yaml
kubectl create deploy test --image=nginx --dry-run=client -o yaml
```

`kubectl explain` 是被严重低估的命令。它直接从 apiserver 的 OpenAPI schema 读文档，**永远和你当前集群的版本一致**，比搜博客可靠得多。

`--dry-run=client` 则是"只生成 YAML 不提交"，配合 `kubectl create` 系列可以快速生成模板：

```bash
kubectl create deploy web --image=nginx:1.25 --replicas=3 --dry-run=client -o yaml > web.yaml
kubectl create secret generic db --from-literal=password=xxx --dry-run=client -o yaml
kubectl create job backup --from=cronjob/nightly --dry-run=client -o yaml
```

## 2.9 声明式 vs 命令式：生产上只该用一种

| | 命令式 | 声明式 |
|---|---|---|
| 例子 | `kubectl run`、`kubectl scale`、`kubectl edit` | `kubectl apply -f` |
| 可追溯 | 否（谁在什么时候改的？） | 是（文件在 Git 里） |
| 可重复 | 否（跑两次结果不同） | 是（幂等） |
| 适合 | 临时调试、学习 | 一切生产环境 |

生产环境的标准做法是 **GitOps**：YAML 存 Git，CI 做校验，CD 工具（ArgoCD/Flux）把 Git 状态同步到集群。人手不碰集群，只改 Git。第 22 章会完整搭一套。

不过要提醒一句：`kubectl edit` 在排障时是必要的。但**改完必须回写到 Git**，否则下次同步就被覆盖了——这个"漂移"是 GitOps 落地后最常见的困惑（"我明明改了，怎么又变回去了"）。

## 2.10 Server-Side Apply 与字段所有权

从 1.22 起，`kubectl apply` 默认走 SSA。它的核心概念是**字段所有权（field management）**：

- 每个字段记录"是哪个管理器写的"（`kubectl`、`helm`、`argocd`、`kube-controller-manager`）；
- 两个管理器改同一个字段，后写的赢，但会记一条冲突；
- 你用 `--force-conflicts` 可以强行抢过来。

什么时候会遇到？典型场景：Helm 装的 Deployment，有人用 `kubectl edit` 改了 `replicas`，然后 `helm upgrade` 报：

```
Error: UPGRADE FAILED: cannot patch "web" with kind Deployment:
Apply failed with 1 conflict: conflict with "kubectl-edit" using apps/v1: .spec.replicas
```

修法有两个方向：把 `replicas` 从 chart 里去掉（让 HPA 管），或者用 `--force` 让 Helm 抢回所有权。**根本解法是不让两个工具管同一个字段**。

::: tip 一句话记住
**spec 是你的，status 是它的，labels 是给选择器用的，annotations 是给人看的。ownerReference 定生死，finalizer 决定死得干不干净。**
:::

## 2.11 一个对象的完整生命周期

最后用一个 Deployment 串起所有概念：

```
① kubectl apply         → apiserver 校验、准入、写 etcd（generation=1）
② Deployment controller → 创建 RS（带 ownerReference）
③ RS controller         → 创建 3 个 Pod（带 ownerReference → RS）
④ scheduler             → 写 nodeName
⑤ kubelet               → 建沙箱、配网、挂盘、起容器
⑥ kubelet               → 汇报 status（Pod phase=Running, Ready=True）
⑦ Deployment controller → 汇总 RS 的 status 到 Deployment.status
⑧ 你改镜像               → generation=2，新建 RS，滚动更新
⑨ 你 delete deploy      → deletionTimestamp，级联删 RS → 删 Pod
⑩ 每个 Pod 收到 SIGTERM  → preStop → gracePeriod（默认 30s）→ SIGKILL
```

第 ⑩ 步有个生产上极常见的坑：**应用不处理 SIGTERM，或者不理会 grace period**，导致每次发布都有一批请求 502。第 4 章会讲怎么配 `preStop` 和 `terminationGracePeriodSeconds` 来治它。

::: do 动手试试
用三个命令把这一章的概念全验证一遍：

```bash
# 1) 看 generation 和 observedGeneration 的关系
kubectl create deploy demo --image=nginx:1.25 --replicas=2
kubectl get deploy demo -o jsonpath='{.metadata.generation}/{.status.observedGeneration}{"\n"}'

# 2) 看 ownerReference 链
kubectl get rs -l app=demo -o jsonpath='{range .items[*]}{.metadata.name} owner={.metadata.ownerReferences[0].kind}/{.metadata.ownerReferences[0].name}{"\n"}{end}'

# 3) 制造一次 finalizer 卡住，再解开
kubectl create ns stuck-demo
kubectl patch ns stuck-demo -p '{"metadata":{"finalizers":["example.com/block"]}}' --type=merge
kubectl delete ns stuck-demo --wait=false
kubectl get ns stuck-demo          # 会一直 Terminating
kubectl patch ns stuck-demo -p '{"metadata":{"finalizers":null}}' --type=merge
kubectl get ns stuck-demo          # 消失了
```

第 3 个实验非常重要——**你在生产上遇到的"删不掉的 Namespace"，原理就是这个**。
:::

下一章我们动手：从零搭一个能用的集群，并且把 kubectl 配成"多集群顺手切换"的状态。
