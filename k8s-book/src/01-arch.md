# 第 1 章　一个 Pod 的 300 毫秒：控制面全链路

这一章是全书的地基。如果你能把这 300 毫秒里发生的事完整讲出来，K8s 的排障就变成了"在这条链路上找断点"，而不是碰运气。

## 1.1 起点：`kubectl apply -f deploy.yaml`

`kubectl` 本身不做任何事。它是个**翻译官 + 快递员**：

1. 读你的 YAML，转成 JSON；
2. 读 `~/.kube/config`，找到集群地址、证书、当前 context；
3. 发一个 HTTP 请求给 apiserver：`POST /apis/apps/v1/namespaces/default/deployments`（新建）或 `PATCH`（更新）。

想亲眼看见这个过程？加 `-v=8`：

```bash
kubectl apply -f deploy.yaml -v=8 2>&1 | head -20
```

你会看到完整的 URL、请求体、响应码。**排障卡住时，这一招能立刻区分"是我的 YAML 有问题"还是"集群不认"**。

::: note 为什么 apply 是 PATCH 而不是 POST
`kubectl apply` 走的是 **Server-Side Apply**（1.22+ 默认）或客户端的三方合并。它会带一个 `fieldManager`，告诉 apiserver"这个字段是我管的"。多个工具（Helm、ArgoCD、kubectl）改同一个对象时，谁管哪些字段会被记录下来，冲突时报 `conflict with "helm"`。这就是"字段所有权"机制，第 2 章细讲。
:::

## 1.2 第一道门：认证（Authentication）

请求到达 apiserver，第一件事是搞清楚**你是谁**。K8s 不存用户，只认凭据。常见几种：

| 方式 | 谁在用 | 特点 |
|---|---|---|
| 客户端证书（x509） | kubeadm 生成的 admin.conf、kubelet | 证书里的 CN 是用户名，O 是组 |
| ServiceAccount Token | Pod 里的程序 | 由 apiserver 签发，绑定 Namespace |
| Bearer Token / Webhook | 自建平台、云厂商 | 可以把认证外包给 LDAP/OIDC |
| OIDC | 企业 SSO（如 Dex、Keycloak） | 支持组声明，适合人多的大公司 |

匿名请求默认被拒（`--anonymous-auth=false`）。如果 apiserver 日志里出现大量 `Unauthorized`，通常是某个组件的证书过期了——**K8s 的证书默认一年，忘了轮换就是全站雪崩**，第 20 章有专门一节。

## 1.3 第二道门：鉴权（Authorization）

知道你是谁之后，要判断"你能不能干这件事"。K8s 默认用 **RBAC**：

```
谁（Subject） + 能做什么（Verb） + 对什么（Resource） + 在哪个范围（Namespace）
```

对应到 YAML 就是 Role/ClusterRole + RoleBinding/ClusterRoleBinding。有个细节常被忽略：**鉴权是"或"关系**——只要有一条规则允许，就放行；没有"拒绝"规则（除了显式的 deny 扩展）。

所以 RBAC 排查的口诀是：**先看能不能，再看是不是 Namespace 搞错了**。`kubectl auth can-i` 是你的朋友：

```bash
# 我现在能不能删 Pod？
kubectl auth can-i delete pods
# 某个 ServiceAccount 能不能在 prod 里读 Secret？
kubectl auth can-i get secrets -n prod --as=system:serviceaccount:prod:app-sa
```

第 13 章会把 RBAC 的四种经典错误配置全列出来。

## 1.4 第三道门：准入控制（Admission）

鉴权通过只说明"你有权限"，不代表"这个请求合理"。准入控制是一串插件，在**写入 etcd 之前**做最后检查或修改。

分成两类：

- **Mutating（改写）**：给 Pod 自动加 sidecar、自动填 `resources` 默认值、自动加 nodeSelector。会改你的对象。
- **Validating（校验）**：资源配额够不够、镜像是不是来自可信仓库、有没有设 limit。只做判断，不改。

顺序是：**先所有 Mutating，再所有 Validating**。这个顺序很重要——如果 validating 看到的是"被改过之后"的对象，那你在 YAML 里写的和最后存进去的可能不是一回事。

内置的关键插件：

| 插件 | 作用 | 生产必开？ |
|---|---|---|
| `NamespaceLifecycle` | 阻止往正在删除的 Namespace 里创建对象 | 是（默认开） |
| `LimitRanger` | 给没写 resources 的 Pod 填默认值 | 强烈建议 |
| `ResourceQuota` | 限制 Namespace 总量 | 多租户必须 |
| `ServiceAccount` | 自动挂载 SA token | 默认开 |
| `PodSecurity` | 替代 PSP，做安全基线校验 | 必须 |
| `MutatingAdmissionWebhook` | 自定义改写（Istio 注入就走这里） | 按需 |

::: warn 踩坑现场
"我 YAML 里明明没写 `resources`，为什么 `kubectl get pod -o yaml` 里有？"

因为 LimitRanger 的 `LimitRange` 对象给它填了默认值。同理，"我明明写了 `image: nginx:1.25`，为什么变成私有仓库地址了？"——某个 mutating webhook 改的。**排查"配置和我写的不一样"时，第一个动作是 `kubectl get pod -o yaml` 看实际值，第二个是 `kubectl get mutatingwebhookconfigurations`。**
:::

## 1.5 落盘：写进 etcd

所有检查通过后，apiserver 把对象序列化，写进 etcd。这里有个关键设计：**etcd 只存"当前版本"，不存历史**。

写入时会发生几件事：

1. 分配 `metadata.uid`（全局唯一，永不变）；
2. 递增 `metadata.generation`（只有 spec 变化才递增，status 变化不算）；
3. 设置 `resourceVersion`（etcd 的全局递增版本号，用于乐观锁）；
4. 生成一个 **Watch 事件**：`ADDED`。

`resourceVersion` 是 K8s 并发控制的核心。你更新一个对象时要带上它，如果这期间别人改过，版本对不上，apiserver 返回 `409 Conflict`。这就是为什么两个 ArgoCD 应用同时同步一个 Deployment 会互相打架。

::: tip 一句话记住
**etcd 里存的不是"命令日志"，而是"当前世界的快照"。K8s 没有 undo，只有"改成另一个期望状态"。**
:::

## 1.6 扩散：Watch 机制

写完之后，apiserver 不会去"通知"谁。它只是把事件挂在一条长连接上，谁在听谁自己拿。这叫 **Watch**，是 K8s 里最重要的机制，没有之一。

```bash
# 亲手看事件流
kubectl get pods -w
# 或者看原始事件
kubectl get --raw "/api/v1/namespaces/default/pods?watch=true"
```

谁在听？

- `kube-scheduler`：监听"还没有 nodeName 的 Pod"；
- `kube-controller-manager` 里的 Deployment controller：监听 Deployment 和 ReplicaSet 变化；
- `kubelet`：监听"`spec.nodeName` 是我"的 Pod；
- CNI 插件、Ingress controller、各种 Operator：各听各的。

这种"发布-订阅"而非"点对点调用"的设计，带来两个好处：

1. **组件之间不直接依赖**。scheduler 挂了，apiserver 照常收请求，只是 Pod 一直 Pending。kubelet 挂了，别的节点照常工作。
2. **可以随时重启任何组件**。它重启后重新 list + watch，状态自动补齐。这就是为什么 K8s 的组件几乎都是无状态 Deployment/Static Pod。

代价是**最终一致**：你 `apply` 完立刻 `get`，可能还没生效。所有"我改了但没反应"的问题，本质都是"事件还没走完链路"。

## 1.7 调度：Pod 该放哪

Deployment controller 收到 Deployment 的 ADDED 事件后，干的第一件事是**创建 ReplicaSet**，ReplicaSet controller 再创建 Pod。注意：**Pod 是 controller 创建的，不是 Deployment 直接创建的**。这条链路是：

```
Deployment ──(创建)──> ReplicaSet ──(创建)──> Pod
```

为什么要多一层 ReplicaSet？因为**滚动更新需要保留旧版本**。每次改镜像，Deployment 会新建一个 RS（新模板），旧 RS 缩到 0 但不删。这样回滚只要把旧 RS 扩回去，秒级完成。`kubectl rollout history` 看的就是这些 RS。

Pod 被创建出来时，`spec.nodeName` 是空的。scheduler 看到一个"没有归属"的 Pod，开始工作，分两个阶段：

**Filter（过滤）**——排除不能放的节点：

| 过滤器 | 排除什么 |
|---|---|
| `NodeResourcesFit` | CPU/内存/Pod 数量不够 |
| `NodeAffinity` | 不满足 nodeSelector / 亲和性 |
| `TaintToleration` | 节点有污点但 Pod 不容忍 |
| `VolumeBinding` | PVC 要求的存储在这个节点上没有 |
| `PodTopologySpread` | 违反拓扑分布约束 |
| `InterPodAffinity` | 反亲和冲突（同节点已有同类 Pod） |

**Score（打分）**——在剩下的节点里选最优：

- `LeastAllocated`（默认）：资源用得越少的节点分越高 → 打散
- `BalancedAllocation`：CPU 和内存用得更均衡的优先
- `ImageLocality`：本地已经有这个镜像的节点加分 → 启动快
- `InterPodAffinity`：满足亲和性的加分

如果没有节点通过 Filter，Pod 就 **Pending**，并且 apiserver 会在 Pod 的 Event 里写原因：`0/3 nodes are available: 3 Insufficient cpu`。**这句话就是答案，别急着搜，先读它。**

::: note 调度是"一次性决策"
Pod 一旦绑定了节点，就**再也不会被调度到别处**。节点资源变紧张、节点挂了，K8s 不会"搬走"它，只会：
- 节点 NotReady 超过 `pod-eviction-timeout`（默认 5 分钟）后，把 Pod 标记为 `Terminating`/`Unknown`，然后在别的节点**新建**一个；
- 或者你用 `descheduler` 主动驱逐。

所以 K8s 的世界里没有"迁移"，只有"重建"。这也是为什么**有状态服务必须自己处理数据**——第 12 章讲 StatefulSet 时会反复强调。
:::

## 1.8 落地：kubelet 的 syncLoop

scheduler 把 `nodeName` 写回 Pod（一次 PATCH），这个节点的 kubelet 通过 watch 看到了"有个 Pod 归我管"，开始干活。

kubelet 的主循环叫 `syncLoop`，每 1 秒（或收到事件时）做一次"对答案"：

```
对每个属于我的 Pod：
  1. 这个 Pod 该不该在这跑？（我是不是被删了/被驱逐了）
  2. 沙箱（pause 容器）在不在？不在就建
  3. 容器在不在？配置变没变？该建就建，该重启就重启
  4. 探针结果如何？要不要标记 NotReady / 重启
  5. 把最新状态写回 apiserver（status 子资源）
```

第 2 步的"沙箱"很关键。每个 Pod 里都有一个你看不见的 `pause` 容器，它什么事都不干，只是**占住 network namespace 和 IPC namespace**。业务容器共享它的网络栈，所以同一个 Pod 里的容器能用 `localhost` 互访。

这也解释了一个常见现象：`kubectl exec` 进的容器，`ps` 里看不到别的容器进程（PID namespace 是各自独立的），但 `netstat` 能看到同一个 Pod 里所有容器的端口。

**创建容器**这一步不是 kubelet 自己干的，它通过 **CRI**（Container Runtime Interface）调用容器运行时：

```bash
# 看 CRI 是谁
kubectl get nodes -o wide    # CONTAINER-RUNTIME 列
# 在节点上直接问 containerd
crictl ps
crictl pods
crictl logs <container-id>
```

`crictl` 是排障时的重要工具：**当 `kubectl logs` 拿不到日志（比如容器还没起来、或者 Pod 已经被删）时，去节点上用 `crictl` 直接问运行时。** 第 18 章有个案例就是靠 `crictl logs` 找到真正的原因。

**配网络**通过 **CNI**：kubelet 调用 CNI 插件给 pause 容器分配 IP、接网线（veth pair）、配路由。IP 分配失败，Pod 会卡在 `ContainerCreating`，Event 里写 `failed to setup network for sandbox`。

**挂存储**通过 **CSI**：把 PV 挂到节点上，再 bind mount 进容器。挂不上就卡在 `ContainerCreating`，Event 里写 `FailedMount`。

记住这个顺序：**沙箱 → 网络 → 存储 → 容器**。卡在 `ContainerCreating` 时，按这个顺序看 Event，一定能在某一步找到断点。

## 1.9 汇报：status 是怎么回去的

kubelet 不直接改 Pod 的 spec（它没这个权限），只能改 `status` 子资源：

```bash
# 只能改 status，改 spec 会报错
kubectl patch pod mypod --subresource=status --type=merge -p '{"status":{"phase":"Running"}}'
```

所以你在 `kubectl get pod` 里看到的 `Running`、`Ready 1/1`、`Restarts 3`，全是 kubelet 汇报上来的。**如果 kubelet 和 apiserver 断了，Pod 实际还在跑，但状态会显示 `Unknown`**——这是"假故障"，第 18 章会讲怎么区分。

## 1.10 全链路一图流

把上面所有步骤压成一张图：

```
kubectl apply
    │  POST /apis/apps/v1/.../deployments
    ▼
┌─────────────┐   ① 认证：你是谁
│  apiserver  │   ② 鉴权：RBAC 允许吗
│             │   ③ 准入：webhook 改/查
└──────┬──────┘
       │ ④ 写 etcd，生成 ADDED 事件
       ▼
   ┌───────┐
   │ etcd  │
   └───┬───┘
       │ ⑤ watch 广播
       ├──────────────► Deployment controller：创建 ReplicaSet
       │                       │
       │                       └──► ReplicaSet controller：创建 Pod
       ├──────────────► Scheduler：Filter + Score，写 nodeName
       │
       └──────────────► kubelet（目标节点）：syncLoop
                              │ ⑥ CRI 建沙箱
                              │ ⑦ CNI 配网络
                              │ ⑧ CSI 挂存储
                              │ ⑨ CRI 起容器
                              ▼
                          容器跑起来
                              │ ⑩ 探针通过 → Ready
                              └─► ⑪ PATCH status 回 apiserver
```

## 1.11 用这条链路做排障

这张图最大的价值，是把"玄学"变成"分段定位"。举三个例子：

**例 1：`kubectl apply` 报 `forbidden`**
断在第 ② 步。`kubectl auth can-i create deployments` 一查就知道。

**例 2：Pod 一直 Pending，没有 Node**
断在第 ⑤～⑥ 之间，scheduler 没找到节点。看 `kubectl describe pod` 最后的 Events：`0/3 nodes are available: 3 node(s) had taint {node-role.kubernetes.io/control-plane: }, that the pod didn't tolerate`。答案就在这句话里。

**例 3：Pod 卡在 `ContainerCreating`**
断在第 ⑦ 或 ⑧ 步。看 Events 是 `FailedCreatePodSandBox`（网络）还是 `FailedMount`（存储）。这两个的修法完全不同。

::: do 动手试试
在你的集群上完整观察一次这个过程：

```bash
# 开三个终端
# 终端 1：看 Pod 事件流
kubectl get pods -w

# 终端 2：看 apiserver 收到的请求（需要能看日志）
kubectl logs -n kube-system -l component=kube-apiserver -f --tail=5

# 终端 3：创建一个 Pod 并观察
kubectl run trace-demo --image=nginx:1.25 --restart=Never
kubectl get pod trace-demo -o wide --watch
```

然后把它删掉重建，同时用 `kubectl get events --sort-by=.lastTimestamp -w` 看事件的时间顺序。**注意 `Scheduled`、`Pulling`、`Pulled`、`Created`、`Started` 这五个事件的间隔**——如果 `Pulling` 到 `Pulled` 花了 30 秒，你的镜像仓库就慢了。
:::

## 1.12 组件的故障域

最后一个必须建立的心智模型：**哪个组件挂了，会怎样？**

| 挂掉的组件 | 后果 | 影响面 |
|---|---|---|
| apiserver | 无法读写任何对象，`kubectl` 全挂；**已运行的 Pod 不受影响** | 全局，但业务流量还在跑 |
| etcd | 同上（apiserver 依赖它）；**数据可能丢** | 全局，最致命 |
| scheduler | 新 Pod 一直 Pending，已有的照常跑 | 新部署受影响 |
| controller-manager | 自愈失效：Pod 挂了不会补，滚动更新卡住 | 渐进恶化 |
| kubelet（单节点） | 该节点 Pod 变 `Unknown`，5 分钟后被驱逐重建 | 局部 |
| kube-proxy | 该节点上的 Service 访问异常，Pod IP 直连正常 | 局部，隐蔽 |
| CNI | 新 Pod 分配不到 IP，卡 `ContainerCreating` | 局部 |
| CoreDNS | 服务间域名解析失败，报 `no such host` / 超时 | 全局，极易误判为"网络抖动" |

注意第一行那个反直觉的事实：**apiserver 挂了，你的业务其实还在跑**。因为所有 Pod 都已经在节点上跑着，kubelet 本地有配置。真正会立刻出问题的是"需要改变状态"的操作：扩容、发布、故障自愈。

这也是为什么"控制面高可用"和"数据面高可用"是两件不同的事——第 20 章会分开设计。

::: tip 一句话记住
**控制面决定"能不能改"，数据面决定"能不能跑"。K8s 把这两件事拆开了，所以它才能做到"控制面全挂，业务不倒"。**
:::

下一章我们往下钻一层：这些对象到底长什么样，`spec` 和 `status` 为什么必须分开，`ownerReference` 和 `finalizer` 又是干什么的。
