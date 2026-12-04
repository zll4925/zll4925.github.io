<!-- part: 三、编排层故障 -->
# 第 8 章　chaos-mesh 实战

> chaos-mesh 是 K8s 上最主流的混沌工程平台。它的价值不是“能注入故障”（原生手段也能），而是：**声明式、可编排、自动恢复、带观测**。这一章讲清楚它的 CRD 模型，以及那些文档里没写清楚的行为。

## 8.1 安装与架构

```bash
# ═══ 安装（Helm）═══
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update

helm install chaos-mesh chaos-mesh/chaos-mesh \
  -n chaos-mesh --create-namespace \
  --set chaosDaemon.runtime=containerd \
  --set chaosDaemon.socketPath=/run/containerd/containerd.sock \
  --set dashboard.create=true \
  --set controllerManager.replicaCount=1

# ═══ 验证 ═══
kubectl get pods -n chaos-mesh
# chaos-controller-manager-xxx   1/1  Running
# chaos-daemon-xxxxx             1/1  Running   ← DaemonSet，每节点一个
# chaos-dashboard-xxx            1/1  Running
```

```text
架构（理解这个才能理解它为什么能工作）：

  chaos-controller-manager
    → 监听 Chaos CRD，协调状态，管理生命周期
    
  chaos-daemon (DaemonSet)
    → 真正执行网络/IO/进程故障的组件
    → 需要 privileged + hostPID + hostNetwork
    → 通过 nsenter 进入目标 Pod 的网络/pid 命名空间
    
  chaos-dashboard
    → Web UI，可选
```

```bash
# ═══ 关键权限检查 ═══
kubectl get ds chaos-daemon -n chaos-mesh -o yaml | \
  grep -A20 'securityContext\|hostPID\|hostNetwork'
```

```text
必须的权限（如果装不上或者注入失败，先查这个）：
  securityContext.privileged: true
  hostPID: true
  hostNetwork: true
  volumeMounts: /run/containerd/containerd.sock, /sys, /dev
  
原因：注入 tc 规则需要 NET_ADMIN；
      进入 Pod 的命名空间需要 hostPID + nsenter；
      读写 cgroup 需要 /sys 挂载。
```

## 8.2 六种 Chaos 类型

| CRD | 作用 | 底层手段 |
|---|---|---|
| `PodChaos` | 杀 Pod、挂起 Pod、让 Pod 一直失败 | `kill` / `SIGSTOP` / 改 readiness |
| `NetworkChaos` | 延迟、丢包、分区、带宽限制 | `tc netem` / `iptables` |
| `StressChaos` | CPU / 内存压力 | `stress-ng` |
| `IOChaos` | IO 延迟、错误 | `fuse` / `dmsetup` |
| `TimeChaos` | 时钟偏移 | `libfaketime` |
| `DNSChaos` | DNS 错误、DNS 返回错误 IP | 拦截 DNS 请求 |
| `HTTPChaos` | HTTP 请求延迟、错误、替换 | `tproxy` |
| `JVMChaos` | JVM 层故障（异常、延迟、改返回值） | `byteman` |
| `KernelChaos` | 内核故障（较少用） | BPF / 特殊模块 |

## 8.3 PodChaos：三种动作

```yaml
# ═══ 动作一：pod-kill（杀 Pod）═══
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: kill-one
  namespace: chaos-mesh
spec:
  action: pod-kill
  mode: one                    # 选 1 个
  selector:
    namespaces: [chaos-test]
    labelSelectors:
      app: order-service
  duration: "60s"
  # 注意：pod-kill 是一次性动作，duration 只控制"多久后清理 CR"
  # Pod 被杀后会被重建（因为这由 Deployment 控制）
  gracePeriod: 0               # 0 = 强杀
```

```yaml
# ═══ 动作二：pod-failure（让 Pod 一直失败）═══
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: fail-third
  namespace: chaos-mesh
spec:
  action: pod-failure          # 持续让 Pod 不可用
  mode: fixed-percent
  value: "33"                  # 33% 的 Pod
  selector:
    namespaces: [chaos-test]
    labelSelectors:
      app: order-service
  duration: "120s"
  # 实现方式：把 Pod 的容器镜像改成 pause 镜像（实际是改 sandbox）
  # 效果：Pod 还在，但容器不工作 → readiness 失败 → 被摘除
```

```yaml
# ═══ 动作三：container-kill（只杀某个容器）═══
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: kill-sidecar
  namespace: chaos-mesh
spec:
  action: container-kill
  mode: one
  containerNames: ["istio-proxy"]    # ← 只杀 sidecar
  selector:
    namespaces: [chaos-test]
  duration: "30s"
```

::: warn 小心踩坑
- **`mode: one` 是“每个匹配的 selector 选一个”，不是全局选一个**。如果你写了 `namespaces: [a, b, c]`，会每个 ns 选一个。要限制总数用 `mode: fixed` + `value: "1"`。
- **`pod-kill` 是一次性动作**。`duration` 只是"多久后删除 CR"，不会"持续杀"。要持续杀要用 `scheduler` 字段。
- **`pod-failure` 的实现是替换容器镜像**，如果你的 Pod 用了 `imagePullPolicy: IfNotPresent` 且本地有缓存，可能不会真的失败。要先验证。
- **`container-kill` 杀 sidecar 后，Pod 不会重启**（除非有 liveness probe），但服务网格会失去流量管理能力。这是一个非常真实的故障场景。
:::

## 8.4 NetworkChaos：最常用的类型

```yaml
# ═══ 延迟 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: delay-100ms
  namespace: chaos-mesh
spec:
  action: delay
  mode: all
  selector:
    namespaces: [chaos-test]
    labelSelectors:
      app: order-service
  delay:
    latency: "100ms"
    correlation: "25"          # 25% 的相关性
    jitter: "10ms"
  direction: to                # to / from / both
  target:
    selector:
      namespaces: [chaos-test]
      labelSelectors:
        app: inventory-service
    mode: all
  duration: "120s"
```

```text
direction 的语义（这个最容易搞错）：

  direction: to
    → 从 selector 指到的 Pod，到 target 指到的 Pod 的方向
    → 影响的是 selector Pod 发出去的包
    
  direction: from
    → 从 target 到 selector 的方向
    → 影响的是 selector Pod 收到的包
    
  direction: both
    → 双向都影响

关键：
  如果只想影响"order 调用 inventory"，用 direction: to + target: inventory
  如果想影响"所有进出 order 的流量"，就不写 target，用 direction: both
```

```yaml
# ═══ 丢包 ═══
spec:
  action: loss
  loss:
    loss: "10"                 # 10%
    correlation: "25"
  direction: to
  target: {...}

# ═══ 网络分区 ═══
spec:
  action: partition            # ← 完全隔离
  direction: both
  target:
    selector:
      namespaces: [chaos-test]
      labelSelectors:
        app: payment-service
    mode: all

# ═══ 带宽限制 ═══
spec:
  action: bandwidth
  bandwidth:
    rate: "1mbps"
    limit: 100                 # 队列长度
    buffer: 100

# ═══ 包重复 / 损坏 / 乱序 ═══
spec:
  action: duplicate
  duplicate:
    duplicate: "10"
    correlation: "25"

# ═══ 只影响特定端口（非常重要）═══
spec:
  action: delay
  delay:
    latency: "100ms"
  # 加 externalTargets 会影响外部地址
  externalTargets:
  - "10.0.0.0/24"
  # 或者用 target + mode
```

```bash
# ═══ 一个真实的坑：direction 和 target 组合导致"没效果" ═══
# 症状：配了延迟，但目标服务的响应时间没变
# 原因：direction: to + target 是"selector 到 target 的单向"
#       如果测的是"目标服务响应慢"，应该看 response 的方向
# 排查方法：
kubectl exec <selector-pod> -- tc qdisc show dev eth0
# 能看到 netem 规则就说明注入了
# 然后从 target 侧看
kubectl exec <target-pod> -- tc qdisc show dev eth0
```

## 8.5 StressChaos

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: StressChaos
metadata:
  name: cpu-stress
  namespace: chaos-mesh
spec:
  mode: one
  selector:
    namespaces: [chaos-test]
    labelSelectors:
      app: order-service
  stressors:
    cpu:
      workers: 4               # 4 个 worker
      load: 100                # 每个 worker 100% 负载
    memory:
      workers: 2
      size: "256MB"            # 每个 worker 256MB
  duration: "120s"
```

```text
与原生 stress-ng 的区别：
  chaos-mesh 的 StressChaos 会在**容器的 cgroup 内**启动 stress 进程
  → 受容器的 cpu/memory limit 约束
  → 这样注入的"打满"更真实（等于容器的负载打满了自己的配额）
  
而直接在节点上跑 stress-ng：
  → 不受容器限制
  → 会真的抢走节点的 CPU
```

```yaml
# 只打 CPU 不打内存
spec:
  stressors:
    cpu:
      workers: 8
      load: 100

# 只打内存
spec:
  stressors:
    memory:
      workers: 1
      size: "1GB"
```

## 8.6 IOChaos：需要 fuse

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: IOChaos
metadata:
  name: io-delay
  namespace: chaos-mesh
spec:
  action: latency
  mode: one
  selector:
    namespaces: [chaos-test]
    labelSelectors:
      app: mysql
  volumePath: /var/lib/mysql        # ← 必须是 volume
  path: /var/lib/mysql/**/*         # 影响哪些文件
  delay: "100ms"
  percent: 100                      # 100% 的 IO 请求
  duration: "120s"
```

```text
IOChaos 的限制（很重要）：
  ① 只能作用于**挂载的 volume**，不能作用于容器可写层
  ② 底层用 fuse，需要节点上有 /dev/fuse
  ③ 性能开销较大（所有 IO 都过 fuse）
  ④ 不适用于已经打开的文件（比如 MySQL 的 datafile）
  
所以 IOChaos 的适用范围比 dmsetup 窄得多。
如果要对数据库做 IO 故障，用 dmsetup 或者直接压榨磁盘更可靠。
```

```yaml
# action 的其他取值
action: fault           # 返回错误（EIO）
action: attrOverride    # 改文件属性（权限、时间戳）
action: mistake         # 返回错误数据
```

## 8.7 TimeChaos 与 JVMChaos

```yaml
# ═══ TimeChaos：让容器内的时钟偏移 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: TimeChaos
metadata:
  name: clock-skew
  namespace: chaos-mesh
spec:
  mode: one
  selector:
    namespaces: [chaos-test]
  timeOffset: "-10m"          # 时钟倒退 10 分钟
  clockIds: ["CLOCK_REALTIME"]
  duration: "60s"
```

```text
TimeChaos 能验证什么：
  ① 证书校验是否会因时间偏移失败
  ② JWT 的过期判断是否依赖本地时钟
  ③ 分布式 ID 生成是否会出现重复
  ④ 定时任务是否会重复执行

底层：libfaketime（LD_PRELOAD），所以只对动态链接的程序有效。
      静态链接的 Go 程序无效（Go 直接调系统调用）。
```

```yaml
# ═══ JVMChaos：JVM 层的故障 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: JVMChaos
metadata:
  name: jvm-exception
  namespace: chaos-mesh
spec:
  action: exception
  mode: one
  selector:
    namespaces: [chaos-test]
    labelSelectors:
      app: order-service
  class: "com.example.OrderService"
  method: "createOrder"
  exception: "java.io.IOException"
  duration: "60s"
```

```text
JVMChaos 的价值（其他工具做不到）：
  ① 在特定方法抛异常（不需要改代码）
  ② 在特定方法加延迟
  ③ 修改方法的返回值
  ④ 触发 GC

底层：byteman（字节码注入）
前提：JVM 启动时带了 -javaagent 或者允许 attach
```

## 8.8 Workflow：编排多步实验

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: Workflow
metadata:
  name: resilience-suite
  namespace: chaos-mesh
spec:
  entry: entry
  templates:
  # ── 入口：串行执行 ──
  - name: entry
    templateType: Serial
    deadline: "20m"
    children:
    - check-baseline
    - kill-one-pod
    - verify-recovery
    - inject-delay
    - verify-recovery-2

  # ── 步骤 1：检查基线（用 HTTP 请求判断服务是否健康）──
  - name: check-baseline
    templateType: HTTPChaos       # 用 HTTPChaos 做健康检查有点怪
    deadline: "1m"
    # 实际应该用 Task 或者外部脚本来做
    # chaos-mesh 的 Workflow 里有 Task 类型（需要装 chaosd）

  # ── 步骤 2：杀一个 Pod ──
  - name: kill-one-pod
    templateType: PodChaos
    deadline: "2m"
    podChaos:
      action: pod-kill
      mode: fixed
      value: "1"
      selector:
        namespaces: [chaos-test]
        labelSelectors:
          app: order-service
      gracePeriod: 0

  # ── 步骤 3：等待恢复 ──
  - name: verify-recovery
    templateType: Suspend
    deadline: "5m"
    suspend:
      duration: "60s"

  # ── 步骤 4：注入延迟 ──
  - name: inject-delay
    templateType: NetworkChaos
    deadline: "3m"
    networkChaos:
      action: delay
      mode: all
      selector:
        namespaces: [chaos-test]
        labelSelectors:
          app: order-service
      delay:
        latency: "200ms"
      duration: "120s"

  - name: verify-recovery-2
    templateType: Suspend
    deadline: "5m"
    suspend:
      duration: "60s"
```

```bash
# ═══ 观察 Workflow 的执行 ═══
kubectl get workflow -n chaos-mesh
kubectl describe workflow resilience-suite -n chaos-mesh
kubectl get pods -n chaos-mesh -l chaos-mesh.org/workflow=resilience-suite

# 每个步骤的执行状态在 workflow 的 status 里
kubectl get workflow resilience-suite -n chaos-mesh -o jsonpath='{.status}' | jq
```

::: warn 小心踩坑
- **Workflow 的 `Suspend` 只是"等固定时间"，不是"等恢复到稳态"**。要用真正的稳态检查，需要用 `Task` 类型 + 外部脚本（chaosd）。
- **Workflow 的 deadline 是硬超时**。超过会强制终止所有子任务——但**不一定能正确清理已经注入的故障**。生产上用要注意。
- **`Task` 类型需要单独部署 chaosd**，不在 chaos-mesh 主 chart 里。
- **Workflow 执行失败后，CR 不会自动删除**，残留的 Chaos 对象可能还在生效。要手动清理。
:::

## 8.9 chaos-mesh 的监控

```promql
# 当前活跃的实验数
count(chaos_mesh_experiments{namespace="chaos-mesh"})

# 每个实验的状态
chaos_mesh_experiments{status!="Finished"}

# 注入的持续时间
time() - chaos_mesh_experiments_created_timestamp
```

```bash
# 看所有活跃的实验
kubectl get podchaos,networkchaos,stresschaos,iochaos,timechaos,dnschaos -n chaos-mesh

# 强制清理所有
kubectl delete podchaos,networkchaos,stresschaos,iochaos,timechaos,dnschaos \
  -n chaos-mesh --all

# 更彻底：重启 daemon（会清掉所有 tc/iptables 规则）
kubectl rollout restart ds chaos-daemon -n chaos-mesh
```

```yaml
# 安全措施：给 chaos-mesh 加一条"总开关"
# 用 NetworkPolicy 阻断 chaos-daemon 的访问
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: chaos-freeze
  namespace: chaos-mesh
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/component: chaos-daemon
  policyTypes: [Ingress, Egress]
  ingress: []                  # 拒绝所有入站
  egress: []                   # 拒绝所有出站
# 应用后，chaos-daemon 无法执行任何注入
# 删除这个 NetworkPolicy 即可恢复
```

## 8.10 chaos-mesh vs 原生 vs chaosblade

| 维度 | 原生命令 | chaosblade | chaos-mesh |
|---|---|---|---|
| 学习成本 | 中（要懂内核） | 低 | 中（要懂 K8s） |
| 声明式 | ✗ | 半 | ✓ |
| 自动恢复 | ✗ | ✓ | ✓ |
| 多步编排 | ✗ | 弱 | ✓（Workflow） |
| 观测集成 | ✗ | 弱 | ✓（Dashboard） |
| 权限要求 | 低 | 中 | 高（privileged） |
| 适用场景 | 一次性排查 | 单机/VM | K8s |

```text
选择建议：

  K8s 集群 + 有 SRE 团队     → chaos-mesh
  混合云 + 大量 VM           → chaosblade
  只有一两个场景要验         → 原生命令（别为了一个实验装平台）
  安全的强制要求不能 privileged → 原生命令 + 独立的测试环境
```

::: tip 一句话记住
chaos-mesh 的价值不是"能注入"（原生也能），而是**声明式 + 自动清理 + 可编排 + 有审计**。
但这些价值都建立在"chaos-daemon 有 privileged 权限"之上——这个权限本身就是集群里最大的安全风险之一。
装之前先想清楚：谁能创建 Chaos 对象，就等于谁能操作所有节点。
:::

::: note 补充说明
chaos-mesh 2.x 之后提供了 `chaosd`（Chaos Daemon，可独立部署）来管理物理机/VM，让 chaos-mesh 也能操作 K8s 之外的机器。如果你的场景是"K8s 集群 + 旁边一堆数据库 VM"，可以用 chaosd 统一管理，避免维护两套工具。但 chaosd 需要在目标机上手动装 agent，扩展性不如 SSH 方案。
:::

::: do 动手试试
```bash
# 1. 检查 chaos-mesh 是否已安装
kubectl get ns chaos-mesh 2>/dev/null && \
  kubectl get pods -n chaos-mesh

# 2. 看 chaos-daemon 的权限（决定它能做什么）
kubectl get ds chaos-daemon -n chaos-mesh -o yaml | grep -E 'privileged|hostPID|hostNetwork'

# 3. 如果一个实验卡住了（一直 Active 不结束），强制清理
kubectl get networkchaos -n chaos-mesh
# kubectl delete networkchaos <name> -n chaos-mesh

# 4. 检查节点上有没有残留的 tc 规则（最常见的"故障没清干净"）
# 在节点上
tc qdisc show | grep netem
# 如果有残留，手动删
# tc qdisc del dev eth0 root

# 5. 检查有没有残留的 iptables 规则
iptables -L -n | grep -i chaos
```
:::
