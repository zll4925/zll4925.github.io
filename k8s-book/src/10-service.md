# 第 10 章　Service：一个不存在的 IP 怎么把流量送到 Pod

Service 有一个很诡异的特性：**它的 ClusterIP 是"虚拟"的，没有任何网卡持有这个 IP，ping 都不通，但 `curl` 就是能通。**

这一章把这件事讲透。理解之后，Service 排障就变成了"看三张表"。

## 10.1 为什么需要 Service

Pod 的 IP 有两个特点：**会变**（重建就换）和**不固定**（扩缩容数量会变）。

如果前端直接连后端 Pod IP，后端一重启就断。所以需要一层"稳定的虚拟地址"：

```
前端 → Service (10.96.0.10，永不变) → 后端 3 个 Pod（IP 随时变）
```

Service 干的事就一句话：**提供一个固定的虚拟 IP + DNS 名，把流量转发到当前健康的后端 Pod。**

## 10.2 四种类型

| 类型 | 谁能访问 | 实现 | 典型用途 |
|---|---|---|---|
| `ClusterIP`（默认） | 集群内 | iptables/IPVS 规则 | 服务间调用 |
| `NodePort` | 集群外（通过节点 IP:端口） | 每个节点监听 30000-32767 | 临时暴露、自建 LB 后端 |
| `LoadBalancer` | 集群外（通过云 SLB） | 云厂商创建 LB + NodePort | 生产对外服务 |
| `ExternalName` | — | 返回一个 CNAME | 把外部服务映射成集群内域名 |

外加一个特殊形态：

| 形态 | 说明 |
|---|---|
| **Headless**（`clusterIP: None`） | 不分配虚拟 IP，DNS 直接返回所有 Pod IP。StatefulSet 必备 |

```yaml
apiVersion: v1
kind: Service
metadata:
  name: web
spec:
  type: ClusterIP
  selector:
    app: web
  ports:
  - name: http
    port: 80            # Service 自己监听的端口
    targetPort: 8080    # 容器实际监听的端口
    protocol: TCP
```

## 10.3 三个 port，别再搞混

这是 K8s 新手第一大困惑来源。一个 Service 有三个"端口"：

```yaml
spec:
  ports:
  - port: 80              # ① Service 的端口（ClusterIP:80）
    targetPort: 8080      # ② 容器的端口（PodIP:8080）
    nodePort: 30080       # ③ 节点上的端口（NodeIP:30080）
```

| 字段 | 谁的端口 | 客户端连哪个 |
|---|---|---|
| `port` | Service 虚拟 IP 的端口 | 集群内：`http://web:80` 或 `http://web`（默认 80） |
| `targetPort` | 容器监听的端口 | 由 kube-proxy 转发，客户端**看不到** |
| `nodePort` | 每个节点主机的端口 | 集群外：`http://nodeIP:30080` |

::: warn 最经典的错误：targetPort 写成了 port
```yaml
  ports:
  - port: 8080
    targetPort: 8080      # 但容器实际监听的是 80
```

结果：Service 有 Endpoints，但 `curl` 超时或 connection refused。

**排查口诀：`kubectl get endpoints` 有 IP，但连不上 → 90% 是 targetPort 和容器实际端口不一致。**

验证方法：

```bash
# 看容器到底监听什么端口
kubectl exec web-xxx -- ss -lntp
# 直接连 Pod IP 的 targetPort 试试
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=3 <podIP>:<targetPort>
```
:::

## 10.4 Endpoints 与 EndpointSlice

Service 本身不记录"后端是谁"，它靠 **selector** 找 Pod，结果存在 Endpoints 对象里：

```bash
kubectl get endpoints web -o yaml
# subsets:
# - addresses:
#   - ip: 10.244.1.5
#     nodeName: node1
#     targetRef: {kind: Pod, name: web-xxx}
#   ports:
#   - port: 8080
```

**如果一个 Pod 不 Ready，它不会出现在 addresses 里**（会在 `notReadyAddresses` 里）。这是 readiness 探针的真正作用——**把 Pod 从 Endpoints 摘掉**。

从 1.21 起，Endpoints 被 **EndpointSlice** 替代（性能考虑：一个大 Service 有 1000 个 Pod 时，Endpoints 对象有 1000 条，任何变更都要重写整个对象；EndpointSlice 会分片，每个 100 条）。

```bash
kubectl get endpointslices -l kubernetes.io/service-name=web
```

::: note 手动管理后端
如果 Service 没有 selector，K8s 不会自动创建 Endpoints。你可以手动创建一个同名的 Endpoints 对象，把流量导到任意 IP（包括集群外的）：

```yaml
apiVersion: v1
kind: Service
metadata: {name: external-db}
spec:
  ports: [{port: 3306, targetPort: 3306}]
  # 没有 selector
---
apiVersion: v1
kind: Endpoints
metadata: {name: external-db}
subsets:
- addresses: [{ip: 10.0.5.20}]
  ports: [{port: 3306}]
```

这是"把外部数据库伪装成集群内服务"的标准做法，比写死 IP 好，因为可以随时改 Endpoints。
:::

## 10.5 kube-proxy 到底做了什么

ClusterIP 是个"假 IP"，它怎么工作？靠每个节点上的 iptables（或 IPVS）规则。

现在的 iptables 模式（简化版）：

```
① 客户端发往 10.96.0.10:80
② 包进入 OUTPUT 链（本机发出的包）
③ 匹配到 KUBE-SERVICES 链里的规则：
   -d 10.96.0.10/32 --dport 80 -j KUBE-SVC-XXXX
④ KUBE-SVC-XXXX 里做概率选择：
   -m statistic --mode random --probability 0.333 -j KUBE-SEP-AAA   # 1/3 概率
   -m statistic --mode random --probability 0.500 -j KUBE-SEP-BBB   # 剩下一半
   -j KUBE-SEP-CCC                                                  # 剩下的
⑤ KUBE-SEP-AAA 做 DNAT：
   -j DNAT --to-destination 10.244.1.5:8080
⑥ 包被改写目标地址，走正常路由送到 Pod
⑦ 回包时做 SNAT（conntrack 记录），源地址改回 ClusterIP
```

可以亲眼看到这些规则：

```bash
# iptables 模式
iptables -t nat -L KUBE-SERVICES -n | head
iptables -t nat -L KUBE-SVC-XXXX -n

# IPVS 模式
ipvsadm -Ln
```

**这就是为什么 ClusterIP 不能 ping**：ICMP 包不匹配 TCP 端口规则，没有 DNAT，直接走默认路由，找不到 10.96.0.10 这个地址。

### iptables vs IPVS

| | iptables | IPVS |
|---|---|---|
| 数据结构 | 线性链表，规则越多越慢 | 哈希表，O(1) |
| 1000 个 Service 时的延迟 | 明显增加（每个包要遍历） | 几乎不变 |
| 支持算法 | 只有随机（概率） | rr、lc、wrr、sh 等 8 种 |
| 会话保持 | 靠 conntrack | 原生支持 |
| 排查 | `iptables -t nat -L` | `ipvsadm -Ln`、`ipvsadm -Lnc` |

**Service 超过 1000 个，强烈建议切 IPVS。** 切换方式（kubeadm 集群）：

```bash
kubectl edit cm kube-proxy -n kube-system
# mode: "ipvs"
kubectl rollout restart ds kube-proxy -n kube-system
```

需要节点内核加载 `ip_vs` 模块。切之前确认：

```bash
lsmod | grep ip_vs
```

::: warn IPVS 模式的一个坑
IPVS 模式下，**ClusterIP 是可以 ping 通的**（因为 IPVS 会给虚拟 IP 绑一个 dummy 网卡 `kube-ipvs0`）。这会让人误以为"网络好了"，但其实只是表面现象。

另外，IPVS 模式仍然需要一部分 iptables 规则（做 SNAT、masquerade），所以 `iptables` 和 `ipvsadm` 都要看。
:::

## 10.6 会话保持与负载均衡

默认情况下，**每次 TCP 连接都会重新选择后端**。这对无状态服务没问题，但对"登录态存在本地内存"的应用就会出问题。

```yaml
spec:
  sessionAffinity: ClientIP
  sessionAffinityConfig:
    clientIP:
      timeoutSeconds: 10800      # 3 小时
```

**但要注意**：`ClientIP` 是基于**客户端 IP** 的。如果流量经过 NAT（比如经过 Ingress），所有请求的源 IP 都是 Ingress 的 IP，会话保持就变成了"全部打到同一个后端"。

这也是为什么生产上不应该依赖 Service 的会话保持，而应该：
- 把 session 放 Redis；
- 或者用 Ingress 的 cookie 亲和（第 11 章）。

### 拓扑感知路由

1.22+ 的特性：优先把流量转到**同节点/同可用区**的 Pod，减少跨区流量费用。

```yaml
spec:
  topologyKeys:
  - topology.kubernetes.io/zone
  - kubernetes.io/hostname
  - "*"
```

云上跨 AZ 流量是要钱的（通常 $0.01/GB），这个配置能省不少。

## 10.7 外部流量怎么进来：externalTrafficPolicy

NodePort 和 LoadBalancer 有个关键选择：

```yaml
spec:
  externalTrafficPolicy: Cluster    # 默认
  # externalTrafficPolicy: Local
```

| | Cluster | Local |
|---|---|---|
| 流量落点 | 任意节点，可能二次转发到别的节点 | **只转发到本节点的 Pod** |
| 源 IP | **丢失**（被 SNAT 成节点 IP） | **保留**（客户端真实 IP） |
| 节点上没有 Pod 时 | 正常（转发到别处） | **连接失败** |
| 额外网络跳数 | 1（可能跨节点） | 0 |

::: warn 选 Local 会导致"部分节点访问不通"
`externalTrafficPolicy: Local` 时，如果某个节点上没有这个服务的 Pod，访问这个节点的 NodePort 会**直接拒绝连接**（不是超时）。

在云 LB 场景下，健康检查会失败，LB 会把该节点摘掉；但如果用自建 LB 或直接访问节点 IP，就会出现"有的节点能通，有的不能"。

**判断方法**：`kubectl get pod -o wide` 看 Pod 分布，和"不通的节点"对比。

**什么时候必须用 Local**：需要客户端真实 IP（限流、审计、地理定位），且能保证每个节点都有 Pod（用 DaemonSet 或反亲和 + 副本数 ≥ 节点数）。
:::

## 10.8 Service 不通的五类原因

这是本章最实用的部分。按顺序查：

**① Endpoints 是空的**

```bash
kubectl get endpoints web
# NAME   ENDPOINTS   AGE
# web    <none>      5m       ← 问题在这
```

原因：selector 不匹配 Pod 的 label，或者 Pod 没 Ready。

```bash
kubectl get pod -l app=web --show-labels
kubectl get svc web -o jsonpath='{.spec.selector}'
```

**② Endpoints 有 IP，但连不上**
→ `targetPort` 和容器实际端口不一致（10.3 节）。或者 Pod 里的应用只监听 `127.0.0.1`（应该监听 `0.0.0.0`）。

**③ 能连上，但偶发超时**
→ 后端有 Pod 不健康但仍在 Endpoints 里（readiness 探针没配或配得太松）。或者 conntrack 表满了。

**④ 只有部分客户端不通**
→ NetworkPolicy 挡了、`externalTrafficPolicy: Local`、或者拓扑路由把流量导到了错误的区。

**⑤ 域名解析不了**
→ 这是第 11 章的内容。`curl: (6) Could not resolve host`。

::: tip 一句话记住
**Service 排查只看三个东西：Endpoints 有没有 IP、targetPort 对不对、DNS 通不通。这三个查完，95% 的问题就定了。**
:::

## 10.9 一个完整的对外暴露方案

生产上标准的流量路径：

```
用户
 │  DNS: www.example.com → SLB IP
 ▼
云 SLB（四层，监听 443）
 │  后端：所有节点的 NodePort 30080
 ▼
Ingress Controller（DaemonSet 或 Deployment + hostPort）
 │  按域名/路径路由
 ▼
Service (ClusterIP)
 │  iptables DNAT
 ▼
Pod
```

对应的配置：

```yaml
# ① Ingress Controller 用 NodePort 暴露（或者用 LoadBalancer 让云自动建 SLB）
apiVersion: v1
kind: Service
metadata:
  name: ingress-nginx-controller
  namespace: ingress-nginx
spec:
  type: NodePort
  externalTrafficPolicy: Local       # 保留真实 IP
  selector:
    app.kubernetes.io/name: ingress-nginx
  ports:
  - {name: http, port: 80, targetPort: 80, nodePort: 30080}
  - {name: https, port: 443, targetPort: 443, nodePort: 30443}
```

**注意 `externalTrafficPolicy: Local` 要求每个节点都有 Ingress Controller**，所以要用 DaemonSet 部署，或者用反亲和 + `replicas` ≥ 节点数。

## 10.10 无头 Service 的两个用途

`clusterIP: None` 时，DNS 查询返回所有 Pod IP（A 记录）。两个用途：

**① StatefulSet 的稳定标识**（第 5 章讲过）

**② 客户端自己做负载均衡**
比如 gRPC 客户端可以拿到所有后端 IP，自己做 round-robin，避免多一层转发。

```bash
# 看无头 Service 的 DNS 结果
kubectl run t --rm -it --image=busybox -- nslookup db-headless
# 会返回多个 IP
```

::: do 动手试试
完整验证一遍 Service 的转发链路：

```bash
kubectl create deploy svc-demo --image=nginx:1.25 --replicas=3
kubectl expose deploy svc-demo --port=80 --target-port=80
kubectl get endpoints svc-demo
kubectl get endpointslices -l kubernetes.io/service-name=svc-demo

# ① 看 iptables 规则（在节点上）
iptables -t nat -L KUBE-SERVICES -n | grep $(kubectl get svc svc-demo -o jsonpath='{.spec.clusterIP}')

# ② 验证 ClusterIP 不能 ping
kubectl run t --rm -it --image=busybox -- ping -c2 -W2 $(kubectl get svc svc-demo -o jsonpath='{.spec.clusterIP}')
# 会超时

# ③ 验证 HTTP 能通
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=3 svc-demo

# ④ 故意把 targetPort 改错，观察现象
kubectl patch svc svc-demo -p '{"spec":{"ports":[{"port":80,"targetPort":9999}]}}'
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=3 svc-demo
# 会 connection refused，但 Endpoints 仍有 IP

# ⑤ 改回
kubectl patch svc svc-demo -p '{"spec":{"ports":[{"port":80,"targetPort":80}]}}'
```

第 ④ 步是重点：**Endpoints 有 IP + 连接被拒 = targetPort 错**。这个组合以后一出现，你就能立刻定位。
:::

下一章讲 DNS 和 Ingress：为什么"偶发 5 秒超时"是 K8s 里最经典的 DNS 故障。
