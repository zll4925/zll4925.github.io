<!-- part: 第三部分 · 网络与存储 -->

# 第 9 章　网络模型：一个包从 Pod A 到 Pod B

K8s 网络是新手觉得最玄的部分，因为它是"分散在四五个组件里的一个整体行为"。这一章我们只做一件事：**把一个 ICMP 包从 A 走到 B 的完整路径画出来**。

看懂这条路径，`ping 不通`就不再是玄学。

## 9.1 K8s 网络的四条铁律

K8s 对网络只有四条要求，剩下全交给 CNI 实现：

1. **所有 Pod 可以不经过 NAT 直接访问所有其他 Pod**（同节点、跨节点都一样）；
2. **所有节点可以不经过 NAT 直接访问所有 Pod**；
3. **所有 Pod 看到的自己的 IP，就是别人看到的 IP**（没有"内网 IP / 公网 IP"之分）；
4. **Pod 的 IP 在整个集群内唯一**。

这就是所谓的 **扁平网络模型**。它带来一个巨大的好处：**Pod 之间通信不需要做端口映射**。你的应用监听 8080，别人就直接连 `podIP:8080`，不用关心它在哪台机器上。

对比 Docker 的默认桥接网络：容器之间要做端口映射，跨主机要靠 overlay 或手动路由。K8s 把这层复杂度全部推给了 CNI。

## 9.2 一个 Pod 的网络是怎么搭起来的

当 kubelet 要启动一个 Pod，它调用 CNI 插件，插件做四件事：

```
① 创建 veth pair（一对虚拟网卡，像一根网线的两头）
   - 一头放进 Pod 的 netns，叫 eth0
   - 一头留在宿主机，叫 vethXXXXXX

② 给 Pod 的 eth0 分配 IP（从节点分配到的 Pod CIDR 里拿）

③ 在宿主机配路由：去往这个 Pod IP 的包，走 vethXXXXXX

④ 配 Pod 内的路由：默认网关指向宿主机的网桥/网关地址
```

用命令看这个过程的结果：

```bash
# 在节点上：看所有 veth
ip link show type veth

# 看某个 Pod 的网络命名空间
crictl pods                                  # 找到 Pod 的 sandbox id
crictl inspectp <pod-id> | grep -i netns     # 拿到 netns 路径
nsenter -t <pid> -n ip addr                  # 进到 Pod 的网络栈里看

# 看宿主机的路由表（每个 Pod 一条 /32 路由）
ip route | grep 10.244
```

::: note 为什么 Pod 里只有一个 eth0
因为 CNI 只保证"一个网络接口 + 一个 IP"，这是最小约定。多网卡（Multus CNI）是扩展，不是标配。

这也解释了为什么 Pod 里 `ip addr` 看不到宿主机的网卡——它在独立的网络命名空间里。
:::

## 9.3 同节点 Pod → Pod

最简单的情况，假设 `Pod A (10.244.1.5)` 和 `Pod B (10.244.1.7)` 在同一节点：

```
Pod A 的 eth0 (10.244.1.5)
   │  查路由：10.244.1.0/24 是本地网段，直接 ARP
   ▼
veth pair（A 侧）── 宿主机 veth（A 侧）
   │
   ▼
宿主机的网桥 cni0（或 cilium_host 等）
   │  查路由：10.244.1.7 在 cni0 上
   ▼
veth pair（B 侧）── Pod B 的 eth0 (10.244.1.7)
```

关键点：**宿主机上有一条路由 `10.244.1.0/24 dev cni0`**，所以它知道"这个网段的包直接发到网桥上"，网桥再根据 MAC 地址转发到对应的 veth。

如果这段不通，通常是：
- 网桥没起来（`ip link show cni0`）；
- iptables 的 FORWARD 链默认 DROP（`iptables -L FORWARD -n`）；
- `br_netfilter` 没开（第 3 章讲的那个坑）。

## 9.4 跨节点 Pod → Pod

这里是 CNI 分出流派的地方。同样是 `Pod A (10.244.1.5 @ node1)` 到 `Pod C (10.244.2.9 @ node2)`：

**流派一：路由方案（Calico BGP）**

```
Pod A → node1 网桥 → node1 路由表：
  "10.244.2.0/24 via 192.168.0.12"    ← BGP 学来的
  → 直接从 eth0 发出去（源 IP 仍是 10.244.1.5）
  → 交换机/路由器转发到 node2
  → node2 收到，查路由 "10.244.2.0/24 dev cni0"
  → 送到 Pod C
```

特点：**不需要封装，性能最好**，但要求底层网络能路由 Pod CIDR（同网段 L2 或支持 BGP 的路由器）。源 IP 保持不变，抓包最清晰。

**流派二：Overlay 封装（Flannel VXLAN、Calico IPIP）**

```
Pod A → node1 → 发现目标在别的节点
  → 把整个原始包塞进一个 UDP 包（VXLAN），外层源/目的 IP 是 node1/node2
  → 通过物理网络送到 node2
  → node2 解封装，取出原始包，送到 Pod C
```

特点：**对底层网络无要求**（只要能通 UDP 8472），但每次跨节点都多 50 字节开销，MTU 要相应减小。

::: warn MTU 是 overlay 网络的头号杀手
VXLAN 封装要加 50 字节（IPv4 外层 20 + UDP 8 + VXLAN 8 + 内层以太网 14）。

物理网络 MTU 1500 → Pod 网络的 MTU 必须是 **1450**。如果 CNI 没配好，会表现为：

- `ping` 小包正常（比如 `ping -s 100`）
- **大包全部丢失**（比如 `curl` 一个网页、`ping -s 1400`）
- TLS 握手卡住（证书包超过 MTU）
- `kubectl exec` 能用，但应用传文件失败

这个现象叫 **MTU 黑洞**，极其难查，因为"网络是通的"。

排查方法：

```bash
# 从 Pod 里测最大不分片包
kubectl exec -it pod-a -- ping -M do -s 1472 <pod-b-ip>
# 1472 + 8(ICMP) + 20(IP) = 1500
# 如果不通，逐次减小，找到实际 MTU

# 看 Pod 网卡的 MTU
kubectl exec -it pod-a -- ip link show eth0
```

修法：CNI 配置里设 `mtu: 1450`（或物理 MTU - 50）。
:::

**流派三：eBPF（Cilium）**

Cilium 用 eBPF 程序在网卡驱动层直接做转发决策，可以完全绕过 iptables 和 kube-proxy：

```
Pod A → veth → eBPF 程序（在 tc ingress 挂载）
  → 查 eBPF map（服务表、端点表、策略表）
  → 直接改写包头 / 封装 / 丢弃
```

特点：性能好（尤其 Service 转发）、策略粒度细（支持 L7）、可观测性强（Hubble）。代价是内核版本要求高（4.19+，推荐 5.10+），排障时需要懂 `bpftool`。

## 9.5 三种 CNI 怎么选

| | Calico | Cilium | Flannel |
|---|---|---|---|
| 数据面 | iptables/eBPF + BGP | 纯 eBPF | iptables + VXLAN |
| NetworkPolicy | ✅ 完整 | ✅ 完整 + L7 | ❌ 不支持 |
| 性能 | 好 | **最好** | 一般 |
| 部署复杂度 | 中 | 中高 | 低 |
| 排障难度 | 中（有 `calicoctl`） | 高（要懂 eBPF） | 低 |
| 适合 | 通用生产 | 大规模、要可观测性 | 小集群、学习 |
| kube-proxy 替代 | 部分支持 | ✅ 完全替代 | ❌ |

::: tip 一句话记住
**要 NetworkPolicy 就别用 Flannel；规模小于 100 节点 Calico 足够；追求极致性能和 L7 策略选 Cilium，但要接受学习成本。**
:::

## 9.6 节点访问 Pod：那些"看起来应该通"的场景

**场景一：在节点上 `curl podIP`**
能通。因为节点上有到 Pod CIDR 的路由（Calico/Flannel 都会配）。如果不同，检查 `ip route`。

**场景二：在另一个网段的机器上 `curl podIP`**
**不通**，除非你：
- 在路由器上加到 Pod CIDR 的静态路由；
- 或者用 `kubectl port-forward`；
- 或者暴露成 NodePort/LoadBalancer。

这是设计如此——Pod IP 是集群内部地址，不对外路由。

**场景三：Pod 里访问节点 IP**
能通（默认不隔离）。但节点 IP 可能变，而且跨云环境不一定稳定。**不要依赖这个**。

## 9.7 抓包：定位网络问题的终极手段

网络问题到最后一定要抓包。三个位置：

```bash
# ① 在 Pod 里抓（需要镜像里有 tcpdump，或用临时容器）
kubectl debug -it pod-a --image=nicolaka/netshoot --target=app -- tcpdump -i eth0 -nn

# ② 在节点上抓 veth（能看到封包前的样子）
# 先找到 Pod 的 veth
ip link | grep -A1 veth
tcpdump -i vethXXXXXX -nn

# ③ 在节点物理网卡上抓（能看到封装后的样子）
tcpdump -i eth0 -nn host 10.244.2.9
```

判断逻辑：

| 现象 | 结论 |
|---|---|
| Pod 里能抓到请求，节点 veth 抓不到 | Pod 内部（应用/iptables）问题 |
| 节点 veth 能抓到，物理网卡抓不到 | 路由/网桥问题 |
| 物理网卡能抓到出包，对端抓不到入包 | 底层网络/安全组/防火墙 |
| 对端抓到入包，但没回包 | 对端应用没监听 / 对端 iptables 挡了 |
| 只有小包通，大包不通 | **MTU 问题** |

这张表能把"网络不通"缩小到具体一层。第 19 章会用这套方法解三个真实案例。

## 9.8 NetworkPolicy：默认全通，开了才隔离

K8s 的默认行为是**所有 Pod 可以访问所有 Pod**。NetworkPolicy 是白名单机制。

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: db-allow-app-only
  namespace: prod
spec:
  podSelector:
    matchLabels: {app: mysql}        # 作用于这些 Pod
  policyTypes: ["Ingress", "Egress"]
  ingress:
  - from:
    - podSelector:
        matchLabels: {app: api}      # 只允许同 ns 的 api 访问
    ports:
    - protocol: TCP
      port: 3306
  egress:
  - to:
    - podSelector:
        matchLabels: {app: backup}
    ports:
    - protocol: TCP
      port: 3306
```

**两个反直觉的行为**：

**① 一旦某个 Pod 被任何 NetworkPolicy 的 `policyTypes` 包含，它就进入"默认拒绝"状态。**
比如上面的策略只写了 Ingress，那这个 Pod 的所有**入站**默认拒绝（除了 from 里列的）；出站不受影响。

**② 空的 podSelector `{}` 表示"这个 Namespace 里所有 Pod"。**
这是最容易出错的地方——写"默认拒绝所有入站"，策略是：

```yaml
spec:
  podSelector: {}          # 所有 Pod
  policyTypes: ["Ingress"]
  # ingress 为空 → 拒绝所有入站
```

**③ 跨 Namespace 访问要显式写 namespaceSelector。**

```yaml
  ingress:
  - from:
    - namespaceSelector:
        matchLabels: {kubernetes.io/metadata.name: monitoring}
      podSelector:
        matchLabels: {app: prometheus}
```

注意 `namespaceSelector` 和 `podSelector` 在**同一个** `from` 元素里是"与"关系（这个 ns 里的这个 Pod），分成两个元素是"或"关系。这个 YAML 语义差异坑过无数人。

::: warn NetworkPolicy 需要 CNI 支持
Flannel **不支持** NetworkPolicy。你 apply 了策略，apiserver 接受了，但**完全不生效**——因为没人实现它。

验证方法：`kubectl get pods -n kube-system | grep -E 'calico|cilium'`。如果没有，你的 NetworkPolicy 就是装饰品。

这个坑的危险之处在于"看起来配置了安全策略，实际全裸"。
:::

## 9.9 调试 NetworkPolicy

没有专门的命令，只能靠"二分法"：

```bash
# ① 从源 Pod 测试目标端口
kubectl exec -it api-pod -- nc -zv mysql-pod 3306
# 或者
kubectl exec -it api-pod -- curl -m 3 telnet://mysql-pod:3306

# ② 如果通，说明策略没问题；如果不通：
#    临时删掉目标 Pod 的所有策略，再测
kubectl get netpol -n prod
kubectl delete netpol db-allow-app-only -n prod
# 再测，通了就说明是策略问题

# ③ 确认策略确实生效了（Calico）
calicoctl get networkpolicy -n prod -o yaml
```

一个常见的误判：**策略写对了，但 DNS 被挡了**。因为 egress 只放行了 3306，没放行 53 端口，导致应用解析不了 `mysql` 这个域名。

**凡是配了 egress 策略的 Namespace，必须放行 DNS：**

```yaml
  egress:
  - to:
    - namespaceSelector:
        matchLabels: {kubernetes.io/metadata.name: kube-system}
      podSelector:
        matchLabels: {k8s-app: kube-dns}
    ports:
    - {protocol: UDP, port: 53}
    - {protocol: TCP, port: 53}
```

## 9.10 一张网络排查决策树

```
Pod 之间不通？
├─ 同节点也不通？
│  ├─ 是 → CNI 没装好 / 网桥没起 / FORWARD 链 DROP
│  └─ 否 → 跨节点问题，继续
├─ 跨节点：小包通、大包不通？
│  └─ 是 → MTU（改成 1450）
├─ 有 NetworkPolicy 吗？
│  ├─ 有 → 临时删掉再测；检查 DNS 是否放行
│  └─ 无 → 继续
├─ 节点上能通 Pod IP 吗？
│  ├─ 不能 → 路由表缺 Pod CIDR
│  └─ 能 → 继续
├─ 对端 Pod 有监听吗？
│  └─ kubectl exec 进去 ss -lntp
└─ 抓包看包到哪一层丢了（9.7 的表）
```

::: do 动手试试
用 kind 搭一个双节点集群，完整验证跨节点通信并制造一次 MTU 故障：

```bash
kind create cluster --name net-lab --config - <<EOF
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
- role: control-plane
- role: worker
- role: worker
EOF

# 起两个 Pod，确认在不同节点
kubectl run a --image=nicolaka/netshoot --restart=Never -- sleep 3600
kubectl run b --image=nicolaka/netshoot --restart=Never -- sleep 3600
kubectl get pod -o wide

# ① 正常通信
kubectl exec a -- ping -c2 <b-ip>

# ② 测 MTU
kubectl exec a -- ping -M do -s 1472 -c2 <b-ip>    # 应该失败
kubectl exec a -- ping -M do -s 1400 -c2 <b-ip>    # 应该成功
# 找到临界值，就是实际 MTU

# ③ 看 Pod 内部网络
kubectl exec a -- ip addr
kubectl exec a -- ip route

# ④ 在节点上找 veth
docker exec net-lab-worker ip link | grep veth
```

第 ② 步是本实验的核心——**亲手找到那个"刚好不通"的包大小**，你就永远记住 MTU 了。
:::

下一章讲 Service：为什么 `curl service-ip` 有时候通、有时候超时，以及 kube-proxy 到底在背后做了什么。
