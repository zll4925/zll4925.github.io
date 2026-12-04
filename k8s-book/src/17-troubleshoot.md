# 第 17 章　排障总纲：从"服务挂了"到根因

前面的章节讲的是"K8s 应该怎么工作"。这一章讲"它不工作的时候怎么找"。

排障能力不是"知道更多命令"，而是**一套能收敛搜索空间的顺序**。这一章给你这套顺序。

## 17.1 第一条原则：不要先重启

新人排障的第一个动作通常是 `kubectl delete pod` 或 `rollout restart`。

**这会毁掉所有证据。**

- Pod 删了，`kubectl describe` 的 Events 没了；
- 容器重建了，`kubectl logs --previous` 还能看一次，但如果新 Pod 起不来，还是没了；
- 如果是 OOM，重启后内存从零开始，你再也看不到它涨到 limit 的过程。

正确的顺序是：**先采集，再动手**。

```bash
# 出事的第一个 30 秒，先保存现场
kubectl get pod <pod> -o yaml > /tmp/pod.yaml
kubectl describe pod <pod> > /tmp/desc.txt
kubectl logs <pod> --previous > /tmp/prev.log 2>&1
kubectl logs <pod> > /tmp/cur.log
kubectl get events --sort-by=.lastTimestamp > /tmp/events.txt
```

三条命令，10 秒钟，保住了后面两小时要用的所有信息。

::: tip 一句话记住
**重启能解决 80% 的问题，但会让你永远不知道为什么。而"不知道为什么"的问题，会以更高的频率再回来。**
:::

## 17.2 第二条原则：先分层，再下钻

K8s 的故障可以按"离用户多远"分五层。**从外往里查，不要从里往外。**

```
① 用户/入口层    DNS、SLB、Ingress、证书
② 服务层         Service、Endpoints、NetworkPolicy
③ 工作负载层     Pod 状态、探针、资源、配置
④ 节点层         kubelet、容器运行时、磁盘、网络
⑤ 控制面层       apiserver、etcd、scheduler、controller
```

为什么从外往里？因为**外层出问题的概率远高于内层**，而且外层的检查成本低（一条 `curl` vs 一次抓包）。

一个真实的比例（来自大量生产事故统计）：

| 层 | 占比 |
|---|---|
| 应用自身（代码、配置、依赖） | ~60% |
| 工作负载配置（探针、资源、挂载） | ~15% |
| 网络（Service、DNS、策略） | ~15% |
| 节点（磁盘、运行时、内核） | ~7% |
| 控制面（etcd、apiserver） | ~3% |

**所以第一步永远是：确认是不是应用自己的问题。** 方法：绕过 K8s，直接进容器测。

```bash
kubectl exec -it <pod> -- curl -v localhost:8080/healthz
kubectl exec -it <pod> -- ps aux
kubectl exec -it <pod> -- ss -lntp
```

如果容器内自己都不通，那 K8s 完全是无辜的。

## 17.3 五步排障法

### 第一步：定义"故障"

"服务挂了"不是一个可执行的描述。要拆成可观测的现象：

| 模糊描述 | 可观测的表述 |
|---|---|
| "服务挂了" | 所有请求 502 / 只有部分用户 502 / 慢但能返回 |
| "Pod 起不来" | Pending / ImagePullBackOff / CrashLoopBackOff / ContainerCreating |
| "数据库连不上" | 连接超时 / 认证失败 / 连接被拒 |
| "网络有问题" | 同节点不通 / 跨节点不通 / 只有大包不通 / 只有 DNS 不通 |

**能写出这句话，问题就解决一半了。** 因为每个现象对应的排查路径完全不同。

### 第二步：确定影响面

```bash
# 是全局还是局部？
kubectl get pods -A --field-selector=status.phase!=Running
kubectl get nodes
kubectl get --raw='/readyz?verbose'      # 控制面各组件健康
```

三个问题：

1. **只有这个服务，还是所有服务？**（全局 → 控制面/网络；局部 → 这个服务）
2. **只有一个副本，还是全部副本？**（一个 → 那个 Pod/节点；全部 → 配置/依赖）
3. **只有这个 Namespace，还是所有？**（一个 → 配额/策略；所有 → 集群级）

### 第三步：按状态定位断点

Pod 的每个状态都对应第 1 章那条链路的一个断点：

| 状态 | 断在哪 | 下一步 |
|---|---|---|
| `Pending` | 调度 | `describe` 看 Events 最后一句 |
| `ContainerCreating` | 网络/存储 | 看 Events 是 `FailedCreatePodSandBox` 还是 `FailedMount` |
| `ImagePullBackOff` | 镜像 | 看 Events 的完整错误（认证？不存在？网络？） |
| `CrashLoopBackOff` | 容器进程 | `logs --previous` 看它为什么退出 |
| `Running` 但 `0/1` | 探针 | `describe` 看探针失败信息 |
| `Running` 但请求失败 | 服务/网络 | Endpoints、targetPort、NetworkPolicy |
| `Terminating` 卡住 | finalizer | 看 `metadata.finalizers` |
| `Unknown` | kubelet 失联 | 查节点 |

### 第四步：二分法缩小范围

当你不确定是哪一环时，用二分：

**网络不通**：

```
Pod A → Pod B 不通
├─ 同节点另一个 Pod C 能通吗？  （排除 Pod A 自身问题）
├─ 直连 Pod IP 通吗？          （排除 Service 问题）
├─ 节点上访问 Pod IP 通吗？    （排除 CNI 问题）
└─ 抓包看包到哪一层没了
```

**配置不生效**：

```
改了 Deployment
├─ generation 变了吗？      （没变 → apply 没生效/被 webhook 拒了）
├─ 新 RS 创建了吗？         （没有 → controller 问题）
├─ 新 Pod 起来了吗？        （没有 → 调度/配额）
└─ 新 Pod 里的配置对吗？    （不对 → ConfigMap 引用/挂载问题）
```

### 第五步：验证修复

修完之后，不只是"服务恢复"，要确认**根因消失了**：

```bash
# 不是"能访问了"，而是"那个指标回到正常了"
kubectl get pod -w              # 稳定 5 分钟不重启
kubectl top pod                 # 资源在合理范围
# 查监控：错误率、延迟、重启次数
```

**并且写下来**：现象、根因、修复、如何预防。第 23 章讲复盘模板。

## 17.4 一套顺手的命令工具箱

```bash
# ═══ 全景 ═══
kubectl get all -n prod                     # 该 ns 所有常用资源
kubectl get pod -A -o wide --sort-by=.spec.nodeName   # 按节点看分布
kubectl get pod -A --field-selector=status.phase!=Running
kubectl get events -A --sort-by=.lastTimestamp | tail -40

# ═══ 单个 Pod ═══
kubectl describe pod <pod>                  # 最重要，Events 在最后
kubectl logs <pod> --tail=100 -f
kubectl logs <pod> --previous               # 上一个容器实例（崩溃后排障必用）
kubectl logs <pod> -c <container>           # 多容器必须指定
kubectl get pod <pod> -o yaml               # 看实际生效的配置（含默认值）
kubectl get pod <pod> -o jsonpath='{.status.conditions}' | jq

# ═══ 进入容器 ═══
kubectl exec -it <pod> -- sh
kubectl exec -it <pod> -- sh -c 'ss -lntp; ps aux'
kubectl debug -it <pod> --image=nicolaka/netshoot --target=<container>

# ═══ 服务与网络 ═══
kubectl get endpoints <svc>                 # 空的就是问题
kubectl get endpointslices -l kubernetes.io/service-name=<svc>
kubectl get svc <svc> -o yaml
kubectl get netpol -A
kubectl run tmp --rm -it --image=nicolaka/netshoot -- bash

# ═══ 节点 ═══
kubectl describe node <node>                # 看 Allocated resources 和 Conditions
kubectl top node
kubectl get node <node> -o jsonpath='{.status.conditions}'

# ═══ 控制面 ═══
kubectl get componentstatuses               # 老命令，新版本用下面的
kubectl get --raw='/readyz?verbose'
kubectl get --raw='/livez?verbose'
kubectl -n kube-system logs <apiserver-pod> --tail=50
```

### 三个提效工具

```bash
# ① stern：多 Pod 日志聚合（比 kubectl logs 好用十倍）
stern -n prod web                 # 所有 app=web 的 Pod 日志，带颜色
stern -n prod -l app=web --since 10m
stern -n prod . --exclude-container istio-proxy

# ② kubectl-neat：去掉 YAML 里的噪音（status、managedFields、默认值）
kubectl get pod <pod> -o yaml | kubectl neat

# ③ k9s：终端 UI
k9s -n prod
# 常用键位：
#   :pod / :svc / :deploy   切资源
#   l 日志  d describe  y YAML  s shell  e edit
#   Ctrl-D 删除  Shift-C 复制
#   :xray deploy            看资源依赖关系
```

## 17.5 三个"看起来是 K8s 问题"的假象

**假象一：节点 `Unknown`，但 Pod 还在跑**
kubelet 与 apiserver 失联，但容器仍在节点上运行。此时 `kubectl exec` 失败、日志拿不到，但**业务可能完全正常**。

```bash
# 去节点上直接看
crictl ps | grep <container>
crictl logs <container-id>
systemctl status kubelet
journalctl -u kubelet -n 100 --no-pager
```

**不要急着删 Pod**——它可能还在正常服务。

**假象二：`kubectl get pod` 显示 `Running`，但服务 502**
`Running` 只代表"容器进程在跑"，不代表"能接流量"。三种可能：
- readiness 探针配错，Pod 没进 Endpoints；
- 应用在跑但端口没监听（启动失败的僵尸进程）；
- 应用监听了 `127.0.0.1` 而不是 `0.0.0.0`。

**假象三：`kubectl top` 显示 CPU 很低，但应用很慢**
可能是：
- CPU 被 limit 节流（`container_cpu_cfs_throttled_seconds_total`）；
- 内存压力导致 swap（K8s 默认禁用 swap，但节点可能开了）；
- IO 等待（`iowait` 高）；
- 上游依赖慢（看 trace）。

**这就是为什么第 16 章强调要看 `throttled` 指标**——平均值会骗人，节流不会。

## 17.6 一张总决策树

```
服务异常
│
├─ kubectl get pod：Pod 存在吗？
│  ├─ 不存在
│  │  ├─ Deployment 的 replicas 是 0？ → 改回来
│  │  ├─ 被 HPA 缩到 0？ → 查 HPA
│  │  └─ 被驱逐/删除？ → 查 events、查节点资源
│  │
│  └─ 存在，看 STATUS
│     ├─ Pending → describe 看 Events（第 6 章的表）
│     ├─ ContainerCreating → 看是网络还是存储（第 9/12 章）
│     ├─ ImagePullBackOff → 看完整错误（第 18 章）
│     ├─ CrashLoopBackOff → logs --previous（第 18 章）
│     └─ Running
│        ├─ Ready 0/1 → describe 看探针
│        └─ Ready 1/1
│           ├─ 直接访问 Pod IP 通吗？
│           │  ├─ 通 → 问题在 Service/Ingress（第 10/11 章）
│           │  └─ 不通 → 问题在应用或网络（第 9 章）
│           └─ 慢？→ 看 throttle、看依赖、看 trace
```

## 17.7 时间盒与升级

排障最忌讳"一个人死磕两小时"。给自己设时间盒：

| 阶段 | 时间 | 目标 |
|---|---|---|
| **止血** | 5 分钟 | 先恢复服务（回滚、扩容、切流量），**不追根因** |
| **定位** | 30 分钟 | 找到断点在哪一层 |
| **修复** | 视情况 | 改配置/发版/换节点 |
| **复盘** | 事后 | 找根因、加监控、改流程 |

**止血优先于根因**。线上服务挂着的时候，先回滚，再慢慢查。回滚不影响你后面查（日志和事件都还在）。

升级的判断标准：

- 30 分钟内没定位到层 → 找人一起看（两个人视角不同）
- 涉及控制面/etcd → 立刻升级（别自己动）
- 涉及数据损坏 → 立刻升级（先备份）

## 17.8 一个可复用的排障脚本

把常用采集写成一个脚本，出事时一条命令跑完：

```bash
#!/usr/bin/env bash
# k8s-sos.sh <namespace> [pod]
set -uo pipefail
NS=${1:-default}
POD=${2:-}
OUT="/tmp/k8s-sos-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"

echo "==> 采集到 $OUT"
kubectl get nodes -o wide > "$OUT/nodes.txt" 2>&1
kubectl get pods -n "$NS" -o wide > "$OUT/pods.txt" 2>&1
kubectl get events -n "$NS" --sort-by=.lastTimestamp > "$OUT/events.txt" 2>&1
kubectl get all -n "$NS" -o wide > "$OUT/all.txt" 2>&1

if [[ -n "$POD" ]]; then
  kubectl describe pod "$POD" -n "$NS" > "$OUT/desc-$POD.txt" 2>&1
  kubectl get pod "$POD" -n "$NS" -o yaml > "$OUT/pod-$POD.yaml" 2>&1
  kubectl logs "$POD" -n "$NS" --all-containers --tail=500 > "$OUT/log-$POD.txt" 2>&1
  kubectl logs "$POD" -n "$NS" --all-containers --previous --tail=500 \
    > "$OUT/log-$POD-prev.txt" 2>&1
else
  for p in $(kubectl get pods -n "$NS" -o name | cut -d/ -f2); do
    kubectl describe pod "$p" -n "$NS" > "$OUT/desc-$p.txt" 2>&1
    kubectl logs "$p" -n "$NS" --all-containers --tail=200 > "$OUT/log-$p.txt" 2>&1
  done
fi

tar czf "$OUT.tar.gz" -C "$(dirname "$OUT")" "$(basename "$OUT")"
echo "==> 打包完成：$OUT.tar.gz"
```

**这个东西的价值在于"标准化"**：所有人采集的信息一样，交接和求助时不用来回问"你把 describe 发我看看"。

::: do 动手试试
用 kind 制造三个故障，练习"先采集再动手"：

```bash
kind create cluster --name drill

# 故障 1：镜像不存在
kubectl create deploy f1 --image=nginx:not-a-version
sleep 10
kubectl describe pod -l app=f1 | tail -8       # 读那句 Failed to pull image

# 故障 2：OOM
kubectl run f2 --image=polinux/stress --restart=Never \
  --limits=memory=32Mi -- stress --vm 1 --vm-bytes 64M --vm-hang 1
sleep 15
kubectl describe pod f2 | grep -A4 "Last State"   # 看 OOMKilled / 137

# 故障 3：探针失败
kubectl run f3 --image=nginx:1.25 --restart=Never --port=80 \
  --overrides='{"spec":{"containers":[{"name":"f3","image":"nginx:1.25",
  "readinessProbe":{"httpGet":{"path":"/nope","port":80},"periodSeconds":2}}]}}'
sleep 10
kubectl get pod f3            # READY 0/1
kubectl describe pod f3 | tail -8
```

每个故障都做三件事：**读 Events、看 STATUS、猜根因**。练十次，你就会形成条件反射。
:::

下一章开始上案例。第 18 章是最常见的八种 Pod 故障，每一种都给"现象 → 判断 → 根因 → 修复"的完整路径。
