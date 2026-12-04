# 第 26 章　速查表：值班时随手翻

这一章不讲新东西，只把全书最高频的内容压缩成"一眼能查"的形式。

## 26.1 kubectl 高频命令（按场景）

```bash
# ═══ 看 ═══
kubectl get pod -A -o wide                      # 所有 Pod 和所在节点
kubectl get pod -A --field-selector=status.phase!=Running
kubectl get pod -A --sort-by=.status.containerStatuses[0].restartCount
kubectl get all -n <ns>                         # 该 ns 所有常用资源
kubectl get events -A --sort-by=.lastTimestamp | tail -40
kubectl get pod <pod> -o yaml                   # 实际生效的配置
kubectl get pod <pod> -o jsonpath='{.status.conditions}'
kubectl api-resources | grep <keyword>          # 查资源类型
kubectl explain <kind>.<path>                   # 查字段含义（跟集群版本一致）

# ═══ 查 ═══
kubectl describe pod <pod>                      # 最后是 Events，最重要
kubectl logs <pod> --tail=100 -f
kubectl logs <pod> --previous                   # 上一个实例（崩溃必用）
kubectl logs <pod> -c <container>               # 多容器必须指定
kubectl logs -l app=web --all-containers --tail=50

# ═══ 进 ═══
kubectl exec -it <pod> -- sh
kubectl exec -it <pod> -- sh -c 'ss -lntp; ps aux'
kubectl debug -it <pod> --image=nicolaka/netshoot --target=<container>
kubectl debug node/<node> -it --image=busybox

# ═══ 改 ═══
kubectl apply -f x.yaml
kubectl apply -f x.yaml --dry-run=server        # 只校验不提交
kubectl diff -f x.yaml                          # 看会改什么
kubectl set image deploy/web web=nginx:1.26
kubectl scale deploy/web --replicas=5
kubectl rollout restart deploy/web
kubectl rollout status deploy/web --timeout=300s
kubectl rollout undo deploy/web --to-revision=3
kubectl rollout pause/resume deploy/web
kubectl delete pod <pod> --grace-period=0 --force   # 最后手段

# ═══ 节点 ═══
kubectl cordon <node>                           # 标记不可调度（不影响已有）
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data
kubectl uncordon <node>                         # 记得回来！
kubectl taint node <node> key=value:NoSchedule
kubectl taint node <node> key=value:NoSchedule- # 去掉
kubectl top node && kubectl top pod -A --sort-by=memory

# ═══ 权限 ═══
kubectl auth can-i --list
kubectl auth can-i get secrets --as=system:serviceaccount:ns:sa -n ns
kubectl create token <sa> -n <ns> --duration=1h

# ═══ 进阶 ═══
kubectl get pod -w                              # watch
kubectl get pod -o custom-columns=NAME:.metadata.name,NODE:.spec.nodeName,IP:.status.podIP
kubectl get pod -o json | jq '.items[].metadata.name'
kubectl get --raw='/readyz?verbose'             # 控制面健康
kubectl api-versions
```

## 26.2 Pod 状态 → 根因速查

| 状态 | 一句话 | 第一命令 |
|---|---|---|
| `Pending` | 调度失败 | `describe` 读 Events |
| `ContainerCreating` | 网络/存储 | `describe` 看 `FailedCreatePodSandBox` / `FailedMount` |
| `ImagePullBackOff` | 拉不到镜像 | `describe` 读完整错误；节点上 `crictl pull` |
| `CrashLoopBackOff` | 容器反复退出 | `logs --previous` + 看退出码 |
| `Running 0/1` | 探针没过 | `describe` 看 Probe 段 |
| `Running 1/1` 但请求失败 | Service/DNS | `get endpoints` → targetPort → DNS |
| `Terminating` 卡住 | finalizer / grace | 看 `metadata.finalizers` |
| `Evicted` | 节点资源不足 | 读 Message 里的用量对比 |
| `Unknown` | kubelet 失联 | SSH 节点看 kubelet |
| `Completed` | 正常结束 | — |

## 26.3 退出码速查

| 码 | 含义 | 常见原因 |
|---|---|---|
| `0` | 正常退出 | 一次性命令（Job）或主进程跑完了 |
| `1` | 应用错误 | 配置错、依赖连不上、未捕获异常 |
| `2` | shell 语法错 | entrypoint 脚本有问题 |
| `126` | 无法执行 | 没有执行权限 |
| `127` | 命令不存在 | 路径错 / 基础镜像里没这个命令 |
| `137` | SIGKILL | **OOMKilled** 或强制删除 |
| `139` | 段错误 | 二进制不兼容（架构错） |
| `143` | SIGTERM | 优雅终止（正常） |

## 26.4 调度失败速查

| Event | 根因 | 修法 |
|---|---|---|
| `Insufficient cpu/memory` | requests 总和超了 | 降 requests / 加节点 |
| `had taint ... didn't tolerate` | 节点污点 | 加 toleration |
| `didn't match node affinity` | label 不匹配 | `get node --show-labels` |
| `didn't match pod anti-affinity` | 反亲和冲突 | 改软反亲和 |
| `volume node affinity conflict` | PV 在别的区 | `WaitForFirstConsumer` |
| `were unschedulable` | 节点 cordon | `uncordon` |
| `didn't have free ports` | hostPort 冲突 | 换端口 |
| `exceeded quota` | 配额满 | 提配额 / 清资源 |
| `unbound immediate PVC` | PVC 没绑定 | 查 SC / 容量 |

## 26.5 网络排查

```bash
# ═══ 顺序 ═══
# 1) Service 有后端吗
kubectl get endpoints <svc>

# 2) 端口对吗
kubectl exec <pod> -- ss -lntp
kubectl get svc <svc> -o jsonpath='{.spec.ports}'

# 3) Pod 直连通吗
kubectl exec <pod> -- wget -qO- --timeout=3 <podIP>:<port>

# 4) DNS 通吗
kubectl exec <pod> -- nslookup <svc>
kubectl exec <pod> -- cat /etc/resolv.conf

# 5) 策略挡了吗
kubectl get netpol -A

# 6) 抓包
kubectl debug -it <pod> --image=nicolaka/netshoot --target=app -- tcpdump -i eth0 -nn
```

| 现象 | 判断 |
|---|---|
| 小包通、大包不通 | **MTU**（改成 1450） |
| 正好 5 秒超时 | **DNS**（ndots + 上游） |
| Endpoints 有 IP 但连接被拒 | **targetPort 错** |
| Endpoints 为空 | selector / readiness |
| 只有部分节点不通 | `externalTrafficPolicy: Local` / kube-proxy 未同步 |
| 配了 egress 后域名解析失败 | **没放行 DNS 53** |

## 26.6 资源与 QoS

| QoS | 条件 | 驱逐顺序 |
|---|---|---|
| `Guaranteed` | 所有容器 requests == limits | 最后 |
| `Burstable` | 有 requests（不完整） | 中间 |
| `BestEffort` | 没有任何 requests/limits | 最先 |

```
requests = 调度依据（P50 用量）
limits   = 运行上限
  CPU 超限 → 节流（不死，但延迟毛刺）
  内存超限 → OOMKill（137）
单位：Mi/Gi = 1024 进制；M/G = 1000 进制（差 4.6%）
```

## 26.7 常用 YAML 片段

**探针三件套**

```yaml
startupProbe:
  httpGet: {path: /healthz, port: http}
  failureThreshold: 30
  periodSeconds: 2
readinessProbe:
  httpGet: {path: /ready, port: http}
  periodSeconds: 5
livenessProbe:
  httpGet: {path: /healthz, port: http}
  periodSeconds: 10
  timeoutSeconds: 3
  failureThreshold: 3
```

**优雅退出**

```yaml
terminationGracePeriodSeconds: 45
lifecycle:
  preStop:
    exec: {command: ["sh","-c","sleep 8"]}
```

**打散（跨节点）**

```yaml
topologySpreadConstraints:
- maxSkew: 1
  topologyKey: kubernetes.io/hostname
  whenUnsatisfiable: ScheduleAnyway
  labelSelector:
    matchLabels: {app: web}
```

**安全上下文（restricted 级）**

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  fsGroup: 10001
  seccompProfile: {type: RuntimeDefault}
containers:
- name: app
  securityContext:
    allowPrivilegeEscalation: false
    capabilities: {drop: ["ALL"]}
    readOnlyRootFilesystem: true
```

**专用节点**

```yaml
tolerations:
- {key: gpu, operator: Exists, effect: NoSchedule}
affinity:
  nodeAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      nodeSelectorTerms:
      - matchExpressions:
        - {key: gpu, operator: Exists}
```

**默认拒绝的网络策略（放行 DNS）**

```yaml
spec:
  podSelector: {}
  policyTypes: ["Ingress", "Egress"]
  egress:
  - ports:
    - {protocol: UDP, port: 53}
    - {protocol: TCP, port: 53}
```

## 26.8 关键 PromQL

```promql
# Pod 重启次数（15 分钟）
increase(kube_pod_container_status_restarts_total[15m]) > 3

# 内存接近 limit（>90%）
container_memory_working_set_bytes{container!=""}
/ on(namespace,pod,container) kube_pod_container_resource_limits{resource="memory"} > 0.9

# CPU 节流比例
rate(container_cpu_cfs_throttled_periods_total[5m])
/ rate(container_cpu_cfs_periods_total[5m]) > 0.25

# 副本不足
kube_deployment_spec_replicas != kube_deployment_status_replicas_available

# 节点磁盘剩余
node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"} < 0.15

# etcd fsync P99（>100ms 要关注）
histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))

# apiserver 5xx 比例
sum(rate(apiserver_request_total{code=~"5.."}[5m])) / sum(rate(apiserver_request_total[5m]))

# 集群资源浪费率（requests / 实际用量，>3 就该优化）
sum(kube_pod_container_resource_requests{resource="cpu"})
/ sum(rate(container_cpu_usage_seconds_total{container!=""}[1h]))
```

## 26.9 术语表

| 术语 | 一句话 |
|---|---|
| **Pod** | 最小调度单元，一个或多个共享网络的容器 |
| **ReplicaSet** | 保证 N 个 Pod 副本，由 Deployment 管理 |
| **Deployment** | 无状态工作负载，支持滚动更新和回滚 |
| **StatefulSet** | 有状态工作负载，稳定标识 + 独立存储 |
| **DaemonSet** | 每个节点一个 Pod |
| **Job / CronJob** | 一次性 / 定时任务 |
| **Service** | 稳定的虚拟 IP + DNS，转发到 Pod |
| **Endpoints / EndpointSlice** | Service 的后端 Pod 列表（只含 Ready 的） |
| **Ingress** | 七层入口规则（需要 Controller 才生效） |
| **PV / PVC / StorageClass** | 存储实体 / 申请单 / 类型模板 |
| **ConfigMap / Secret** | 非敏感配置 / 敏感配置（仅 base64） |
| **HPA / VPA** | 水平扩缩（副本数）/ 垂直扩缩（单 Pod 资源） |
| **PDB** | 自愿中断时的最小可用数 |
| **CRD / CR / Operator** | 类型定义 / 实例 / 管理它们的控制器 |
| **CNI / CSI / CRI** | 网络 / 存储 / 容器运行时接口 |
| **QoS** | Guaranteed / Burstable / BestEffort |
| **PSA** | Pod 安全准入（privileged/baseline/restricted） |
| **RBAC** | Role/ClusterRole + Binding |
| **Finalizer** | 删除前的"等一下"钩子 |
| **OwnerReference** | 父子关系，用于级联删除 |

## 26.10 出事时 30 秒清单

```bash
# ① 影响面
kubectl get node
kubectl get pod -A --field-selector=status.phase!=Running

# ② 控制面健康
kubectl get --raw='/readyz?verbose'

# ③ 最近的异常事件
kubectl get events -A --sort-by=.lastTimestamp | tail -20

# ④ 具体服务
kubectl -n <ns> describe pod <pod> | tail -20
kubectl -n <ns> logs <pod> --previous --tail=50

# ⑤ 保存现场（再做任何变更之前！）
kubectl -n <ns> get pod <pod> -o yaml > /tmp/pod.yaml
```

**决策顺序**：

```
能回滚吗？ → 先回滚（5 分钟内）
不能 → 能扩容/切流量吗？ → 先止血
都不能 → 定位根因（30 分钟时间盒）
超时 → 升级，找人一起看
```

::: tip 最后一句
**K8s 里没有"玄学"。所有"莫名其妙"的现象，背后都有一个具体的机制在起作用。**
**你只需要知道去哪个字段、哪个指标、哪条日志里看。**
:::
