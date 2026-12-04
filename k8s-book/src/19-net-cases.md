# 第 19 章　故障案例集（二）：网络、存储与控制面

网络和存储的故障比 Pod 故障难查，因为**"包丢了"和"IO 卡了"是看不见的**。这一章的八个案例，每个都会告诉你"看哪里才能看见"。

## 案例 1：Service 完全不通，但 Pod 都正常

**现象**

- 所有 Pod `Running 1/1`；
- 直接 `curl podIP:8080` 通；
- `curl service-name` 超时或 connection refused；
- 前端报 503。

**判断（三步）**

```bash
# ① Endpoints 有 IP 吗？
kubectl get endpoints web
# NAME   ENDPOINTS         AGE
# web    10.244.1.5:8080   5m     ← 有，正常
# web    <none>            5m     ← 空，问题在这

# ② 如果空，对比 selector 和 Pod label
kubectl get svc web -o jsonpath='{.spec.selector}'
kubectl get pod -l app=web --show-labels

# ③ 如果有 IP，测 targetPort
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=3 10.244.1.5:8080
```

**四种根因**

| 现象 | 根因 | 修法 |
|---|---|---|
| Endpoints 为空 | selector 不匹配 label | 改 selector 或 label |
| Endpoints 为空，selector 也对 | Pod 没 Ready | 查探针（第 18 章案例 7） |
| 有 IP 但连不上 | `targetPort` 错 | 改成容器实际端口 |
| 有 IP、端口对，仍不通 | NetworkPolicy 挡了 | 见案例 4 |

**一个真实案例**

某次发布后服务挂了，`kubectl get endpoints` 是空的，selector 是 `app=web-v2`，但 Pod 的 label 是 `app=web`。

原因：有人改了 Deployment 的 selector（这在 `apps/v1` 里是**不可变字段**，所以他是删了重建的），新 Pod 带了新 label，但 Service 的 selector 没跟着改。

**教训**：**selector 是 Deployment 和 Service 之间的隐式契约，改任何一边都要检查另一边。**

```bash
# 一条命令检查所有 Service 的 selector 是否有匹配的 Pod
kubectl get svc -A -o json | jq -r '
  .items[] | select(.spec.selector != null) |
  "\(.metadata.namespace)/\(.metadata.name): \(.spec.selector)"' 
# 然后逐个人工核对（或者写脚本用 label 查）
```

## 案例 2：偶发 5 秒超时（DNS）

**现象**

- 大部分请求正常（20ms）；
- **每隔几分钟有一次正好 5000ms 的请求**；
- 重试就好了；
- 应用日志里是 `dial tcp: lookup api.example.com: i/o timeout`。

**判断**

直接测：

```bash
kubectl exec web -- time nslookup api.example.com
# real 0m5.003s      ← 就是这个
```

再看 resolv.conf：

```bash
kubectl exec web -- cat /etc/resolv.conf
# options ndots:5     ← 元凶
```

**根因**

第 11 章讲过：`ndots:5` 让 `api.example.com`（2 个点）先走 search 列表，前两次查询被转发到上游 DNS，上游不通 → 每次等 5 秒。

**修复（三个层次）**

```bash
# ① 快修：给 Pod 加 dnsConfig
spec:
  dnsConfig:
    options:
    - {name: ndots, value: "2"}

# ② 中修：装 NodeLocal DNSCache（减少跨节点查询）
kubectl apply -f https://raw.githubusercontent.com/kubernetes/kubernetes/master/cluster/addons/dns/nodelocaldns/nodelocaldns.yaml

# ③ 根治：检查 CoreDNS 的上游 DNS 为什么不通
kubectl exec -n kube-system <coredns-pod> -- cat /etc/resolv.conf
# 如果上游是 8.8.8.8 但集群在纯内网，就会一直超时
# 改成内网 DNS：
kubectl edit cm coredns -n kube-system
# forward . 10.0.0.2
```

::: warn 排查 DNS 时不要只看 CoreDNS
如果 `nslookup kubernetes.default`（集群内域名）很快，但 `nslookup www.baidu.com`（外部域名）要 5 秒，那问题在**上游 DNS**，不在 CoreDNS 本身。

分界线：**集群内域名走的是 `kubernetes` 插件（本地回答），外部域名走 `forward`（要出网）**。
:::

## 案例 3：Ingress 返回 502 / 504

**现象**

- 通过域名访问报 502 或 504；
- 但集群内 `curl service` 正常。

**判断**

```bash
# ① 看 Ingress Controller 的日志（最有用）
kubectl logs -n ingress-nginx deploy/ingress-nginx-controller --tail=100 | grep -E "502|504|error"

# ② 看是哪个 upstream
# 日志里会有：upstream: "http://10.244.1.5:8080/api"
```

**502 的四种根因**

| 日志关键词 | 根因 | 修法 |
|---|---|---|
| `upstream prematurely closed connection` | 后端进程崩了/主动断开 | 看后端日志 |
| `connect() failed (111: Connection refused)` | 端口错，或 Pod 没监听 | 查 targetPort |
| `SSL_do_handshake() failed` | 后端是 HTTPS，但配置成了 HTTP | 加 `backend-protocol: HTTPS` |
| `upstream sent too big header` | 后端返回的 header 太大 | 调大 `proxy-buffer-size` |

**504 的三种根因**

| 情况 | 根因 | 修法 |
|---|---|---|
| 后端确实慢（> 60s） | 应用性能问题 | 优化应用，或调大超时 |
| 后端连接池耗尽 | 并发太高 | 扩容 / 调连接池 |
| `proxy-read-timeout` 太短 | 默认 60s，长任务超时 | 加注解调到 300s |

```yaml
annotations:
  nginx.ingress.kubernetes.io/proxy-connect-timeout: "10"
  nginx.ingress.kubernetes.io/proxy-read-timeout: "300"
  nginx.ingress.kubernetes.io/proxy-send-timeout: "300"
  nginx.ingress.kubernetes.io/proxy-body-size: "50m"
```

::: warn 502 也可能是"后端返回了非 HTTP 响应"
如果后端 Pod 上跑的不是 HTTP 服务（比如 gRPC、或者一个裸 TCP 服务），Ingress 按 HTTP 解析就会失败。

**判断方法**：`kubectl exec` 进后端，`curl -v localhost:8080` 看返回的是不是 HTTP。
:::

## 案例 4：跨节点不通，同节点正常

**现象**

- 同节点 Pod 互通；
- 跨节点 Ping 不通 / 只有小包通；
- `kubectl get pod` 全绿；
- 应用报"连接超时"。

**判断（按顺序）**

**① 先确认是不是 MTU**

```bash
# 在 Pod A 里测到 Pod B 的最大不分片包
kubectl exec a -- ping -M do -s 1472 -c2 <b-ip>
# ping: local error: message too long  → MTU 太小
# 100% packet loss                      → 可能是 MTU，也可能是路由
kubectl exec a -- ping -M do -s 1400 -c2 <b-ip>   # 减小再试
kubectl exec a -- ping -c2 -s 100 <b-ip>          # 小包通吗？
```

**小包通、大包不通 = MTU 问题**（第 9 章讲过 VXLAN 的 50 字节开销）。

**② 检查节点路由**

```bash
# 在 node1 上
ip route | grep 10.244
# 应该有到其他节点 Pod CIDR 的路由
```

**③ 检查 iptables FORWARD 链**

```bash
iptables -L FORWARD -n | head
# 如果是 DROP 策略且没有放行规则，跨节点包会被丢
```

**④ 检查 CNI Pod**

```bash
kubectl get pod -n kube-system -l k8s-app=calico-node -o wide
kubectl logs -n kube-system <calico-node-on-that-node> --tail=50
```

**四种根因与修法**

| 根因 | 判断依据 | 修法 |
|---|---|---|
| **MTU 不匹配** | 小包通大包不通 | 改 CNI 的 `mtu: 1450` |
| **`br_netfilter` 没开** | 同节点通、跨节点不通，iptables 看不到流量 | 加载模块 + 设 sysctl |
| **路由缺失** | `ip route` 没有对端 Pod CIDR | 重启 CNI，或检查 BGP 邻居 |
| **安全组/防火墙** | 物理网卡抓包看不到入包 | 放行 VXLAN(8472)/BGP(179)/IPIP |

## 案例 5：PVC 挂不上，Pod 卡在 ContainerCreating

**现象**

```
Events:
  Warning  FailedMount  2m  kubelet
  Unable to attach or mount volumes: unmounted volumes=[data],
  unattached volumes=[data]: timed out waiting for the condition
```

**判断**

先看是哪一类：

```bash
kubectl get pvc -n prod
# NAME   STATUS    VOLUME   CAPACITY   ACCESS MODES   STORAGECLASS
# data   Pending                                      ssd          ← 没绑定

kubectl describe pvc data -n prod | tail -10
```

**六种根因**

| Event / 状态 | 根因 | 修法 |
|---|---|---|
| PVC `Pending`，Event 无内容 | StorageClass 不存在 | `kubectl get sc` |
| PVC `Pending`，`no suitable node` | `WaitForFirstConsumer` 等 Pod 调度 | 正常，等 Pod 起来 |
| `Multi-Attach error` | RWO 卷被别的节点占用 | 删旧 Pod / 改 StatefulSet |
| `volume node affinity conflict` | PV 在别的可用区 | 用 `WaitForFirstConsumer` |
| `failed to provision: quota exceeded` | 云盘配额满 | 提配额 / 清理 |
| `Permission denied`（挂上了但写不了） | 容器 UID 与卷属主不匹配 | 设 `fsGroup` |

**Multi-Attach 的完整处理**

```bash
# ① 找到占用这个卷的 Pod 在哪个节点
kubectl get pod -A -o wide | grep <pvc-name>
# 或者从事件里看
kubectl describe pvc data | grep -i "used by"

# ② 如果那个 Pod 已经不在了，但卷还挂在节点上（残留）
# 去那个节点上手动卸载
ssh node1
mount | grep <volume-id>
umount /var/lib/kubelet/plugins/kubernetes.io/csi/.../mount

# ③ 如果那个 Pod 还活着，说明配置错了（Deployment + 共享 RWO）
# 改成 StatefulSet
```

::: tip 一句话记住
**`Multi-Attach` 只在 RWO 卷 + 跨节点时出现。看到它，先问"为什么同一个卷要挂到两个节点"，而不是查存储。**
:::

## 案例 6：整个集群变慢（etcd 惹的祸）

**现象**

- `kubectl` 命令响应很慢（10 秒以上）；
- Pod 创建卡住；
- 节点陆续变 `NotReady`；
- 但业务流量还正常（因为已运行的 Pod 不受影响）。

**判断**

```bash
# ① apiserver 的延迟
kubectl get --raw='/metrics' | grep apiserver_request_duration_seconds

# ② etcd 的 fsync 延迟（关键指标）
kubectl exec -n kube-system etcd-k8s-master -- \
  etcdctl endpoint status --write-out=table

# 或者从 Prometheus 查：
# histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))
# 正常 < 10ms，超过 100ms 就是问题，超过 500ms 就是灾难
```

**根因（按概率）**

| 根因 | 判断 | 修法 |
|---|---|---|
| **磁盘 IO 打满** | `iostat -x 1` 看 `%util` 接近 100 | 换 SSD / 独占磁盘 |
| **etcd 数据太大** | `etcdctl endpoint status` 看 DB SIZE > 8G | 做 defrag + 调历史版本 |
| **大量 LIST 请求** | apiserver 日志里 LIST 频繁 | 查是哪个客户端（通常是 Operator 写错了） |
| **网络延迟** | etcd 节点间 RTT 高 | 同可用区部署 |
| **CPU 不足** | etcd 的 CPU 被限流 | 给 etcd 更高优先级 |

**紧急处理**

```bash
# ① 找到请求最多的客户端（通常是某个 controller 在死循环）
kubectl get --raw='/metrics' | grep apiserver_request_total | sort -t' ' -k2 -rn | head

# ② 如果是某个 Operator 在刷 LIST，先停掉它
kubectl scale deploy <operator> -n <ns> --replicas=0

# ③ etcd 碎片整理（会短暂阻塞，谨慎）
kubectl exec -n kube-system etcd-x -- etcdctl defrag

# ④ 压缩历史版本（减少 DB 大小）
kubectl exec -n kube-system etcd-x -- etcdctl compact $(etcdctl endpoint status --write-out=json | jq -r '.[0].Header.revision')
```

::: warn etcd 是集群的单点，动它要小心
`etcdctl defrag` 会**阻塞该节点的 etcd**，如果只有一个 etcd 节点，整个集群会卡住几十秒。生产必须 3 节点，逐个 defrag。

更危险的是"磁盘满了"——etcd 在磁盘满时会**拒绝写入**，集群变成只读。所以 etcd 的磁盘要监控，且不要和容器镜像共用。
:::

## 案例 7：Service 的规则没更新（kube-proxy 问题）

**现象**

- 扩容了 Deployment，新 Pod 也 Ready 了；
- Endpoints 里也有新 IP；
- 但从某个节点访问 Service，流量只到旧 Pod；
- 其他节点正常。

**判断**

```bash
# ① 在有问题的节点上看 iptables 规则里的后端数量
iptables -t nat -L KUBE-SVC-XXXX -n | grep -c DNAT
# 正常应该等于 Pod 数量

# ② 看 kube-proxy 日志
kubectl logs -n kube-system <kube-proxy-on-that-node> --tail=50
# 常见：Failed to execute iptables-restore

# ③ 看 kube-proxy 的 sync 是否成功
kubectl logs -n kube-system <kube-proxy> | grep -i "sync"
```

**根因**

1. **kube-proxy 卡住**（iptables 锁被别的进程占用）；
2. **节点上的 iptables 规则被手工改坏**（有人手动加了规则）；
3. **IPVS 模式下，后端没有同步**（`ipvsadm -Ln` 看）；
4. **conntrack 表满**（`nf_conntrack: table full, dropping packet`）。

**修复**

```bash
# ① 重启该节点的 kube-proxy
kubectl delete pod -n kube-system <kube-proxy-pod>

# ② 检查 iptables 锁
fuser -v /run/xtables.lock

# ③ conntrack 满
sysctl net.netfilter.nf_conntrack_count
sysctl net.netfilter.nf_conntrack_max
# 调大
sysctl -w net.netfilter.nf_conntrack_max=1048576
```

## 案例 8：升级后大量 Pod 无法创建（Webhook 挂了）

**现象**

- 升级了某个组件（比如 cert-manager、Istio、某个 Operator）；
- 之后**所有** Namespace 创建 Pod 都失败；
- 报错：

```
Error from server (InternalError): error when creating "pod.yaml":
Internal error occurred: failed calling webhook "webhook.cert-manager.io":
failed to call webhook: Post "https://cert-manager-webhook.cert-manager.svc:443/..."
: context deadline exceeded
```

**判断**

```bash
kubectl get validatingwebhookconfigurations
kubectl get mutatingwebhookconfigurations

# 看哪个 webhook 的 service 不通
kubectl get svc -n cert-manager cert-manager-webhook
kubectl get endpoints -n cert-manager cert-manager-webhook
# 如果 ENDPOINTS 为空，就是后端 Pod 挂了
```

**根因**

准入 webhook 的 `failurePolicy` 默认是 `Fail`。**webhook 后端不可用时，所有相关请求都被拒绝。**

**修复**

```bash
# ① 先把 webhook 的后端恢复（扩容/重启）
kubectl rollout restart deploy cert-manager-webhook -n cert-manager

# ② 紧急情况下，临时把 failurePolicy 改成 Ignore
kubectl patch validatingwebhookconfiguration cert-manager-webhook \
  --type=json -p='[{"op":"replace","path":"/webhooks/0/failurePolicy","value":"Ignore"}]'

# ③ 如果连 Patch 都做不了（因为 patch 也要过 webhook）：
# 用 --dry-run=server 试试，或者直接从备份恢复 etcd
```

::: warn 最危险的情况：webhook 挡了 kube-system
如果 webhook 的 `namespaceSelector` 没有排除 `kube-system`，那么 webhook 挂了之后：
- CoreDNS 不能重建；
- kube-proxy 不能重建；
- 你连"修 webhook"的 Pod 都起不来。

**这是死锁。** 唯一的解法是去控制面节点上直接改 `/etc/kubernetes/manifests/kube-apiserver.yaml`，临时禁用 `MutatingAdmissionWebhook` 插件，重启 apiserver，修好后再加回来。

**预防**：所有 webhook 必须配 `namespaceSelector` 排除 `kube-system` 和 `kube-node-lease`。
:::

## 案例速查表

| 现象 | 第一件事 | 最可能的根因 |
|---|---|---|
| Service 不通，Pod 正常 | `kubectl get endpoints` | selector / targetPort |
| 偶发 5 秒超时 | `time nslookup` | ndots + 上游 DNS |
| Ingress 502 | 看 Ingress Controller 日志 | 后端崩了 / 协议不匹配 |
| Ingress 504 | 看后端耗时 | 后端慢 / 超时太短 |
| 跨节点不通 | `ping -M do -s 1472` | MTU / 路由 / br_netfilter |
| PVC 挂不上 | `kubectl describe pvc` | SC 不存在 / Multi-Attach |
| 集群变慢 | etcd fsync 延迟 | 磁盘 IO / DB 太大 |
| 全部 Pod 创建失败 | 看 webhook | webhook 后端挂了 |

::: do 动手试试
在 kind 上复现三个网络故障：

```bash
kind create cluster --name netdrill --config - <<EOF
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
- role: control-plane
- role: worker
- role: worker
EOF

# ① Service selector 不匹配
kubectl create deploy s1 --image=nginx:1.25
kubectl expose deploy s1 --port=80
kubectl patch svc s1 -p '{"spec":{"selector":{"app":"wrong"}}}'
kubectl get endpoints s1        # 空
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=3 s1   # 失败
kubectl patch svc s1 -p '{"spec":{"selector":{"app":"s1"}}}'

# ② targetPort 错
kubectl patch svc s1 -p '{"spec":{"ports":[{"port":80,"targetPort":9999}]}}'
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=3 s1
# connection refused，但 endpoints 有 IP
kubectl patch svc s1 -p '{"spec":{"ports":[{"port":80,"targetPort":80}]}}'

# ③ NetworkPolicy 挡 DNS
kubectl apply -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: deny-egress}
spec:
  podSelector: {matchLabels: {app: s1}}
  policyTypes: ["Egress"]
  egress: []            # 什么都不放行，包括 DNS
EOF
kubectl run t --rm -it --image=busybox --restart=Never -- wget -qO- --timeout=3 s1
# 报 "bad address 's1'" —— 因为 DNS 被挡了
```

第 ③ 个实验最值得做：**它会让你明白"网络策略会连 DNS 一起挡掉"**，而这个错误信息（`bad address`）看起来完全不像网络策略问题。
:::

第五部分结束。最后一部分讲"怎么让集群长期稳定运行"：高可用、升级、Operator、GitOps、成本和上线清单。
