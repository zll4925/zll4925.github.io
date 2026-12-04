<!-- part: 第二部分 · 工作负载与调度 -->

# 第 4 章　Pod 深挖：唯一真正"跑起来"的东西

Deployment、StatefulSet、Job 都是"管 Pod 的"，真正跑在节点上的只有 Pod。所以 Pod 的每个字段都值得搞懂——**生产上 70% 的"服务不稳定"，根因都能落到 Pod 的某个配置上**。

## 4.1 Pod 不是一个容器

一个 Pod = 一个 `pause` 沙箱 + N 个业务容器。它们共享：

- **网络命名空间**：同一个 IP、同一套端口，容器之间用 `localhost`；
- **IPC 命名空间**：可以用共享内存；
- **存储卷**：同一个 volume 可以挂到多个容器。

不共享：

- **PID 命名空间**（默认）：各容器看不到对方进程，除非设 `shareProcessNamespace: true`；
- **文件系统**：各自独立的 rootfs；
- **cgroup**：各自独立的资源限制。

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: multi
spec:
  shareProcessNamespace: true      # 让容器间能看见彼此进程（调试/sidecar 常用）
  containers:
  - name: app
    image: nginx:1.25
  - name: sidecar
    image: busybox
    command: ["sh","-c","while true; do echo sidecar; sleep 30; done"]
```

::: note 什么时候该放一个 Pod 里
判断标准只有一条：**它们是否必须一起调度、一起生死、共享网络**。

- ✅ 主容器 + 日志收集 sidecar（必须看同一个日志文件）
- ✅ 主容器 + 服务网格 proxy（必须劫持同一个网络栈）
- ✅ 主容器 + 配置同步 initContainer（必须写同一个 volume）
- ❌ 前端 + 后端（应该独立扩缩容，放一起会互相拖累）
- ❌ 应用 + 数据库（生命周期完全不同，放一起是灾难）
:::

## 4.2 Pod 的生命周期

`kubectl get pod` 的 STATUS 列只显示一个词，但它背后是几个不同维度的状态叠加。

**phase（阶段）**只有五个值，由 kubelet 汇报：

| phase | 含义 |
|---|---|
| `Pending` | 已被调度，但还有容器没起来（拉镜像、挂盘、配网中） |
| `Running` | 至少一个容器在跑，但**不代表能接流量** |
| `Succeeded` | 所有容器正常退出（exit 0），且不会再重启 |
| `Failed` | 至少一个容器非 0 退出，且不再重启 |
| `Unknown` | 拿不到 kubelet 的汇报（节点失联） |

**container state（容器状态）**更细：

- `Waiting`：没在跑，reason 有 `ContainerCreating`、`ImagePullBackOff`、`CrashLoopBackOff`；
- `Running`：在跑；
- `Terminated`：退出了，带 `exitCode`、`reason`（`Completed` / `OOMKilled` / `Error`）。

**Pod conditions** 是最容易被忽略但最有用的：

```bash
kubectl get pod web -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}{"\n"}{end}'
# Initialized=True
# Ready=True
# ContainersReady=True
# PodScheduled=True
```

`Ready=False` 但 phase 是 `Running`，说明容器活着但探针没过——**这是"服务在跑但没流量"的典型**。

::: tip 一句话记住
**Pending 是"没起来"，Running 是"起来了"，Ready 是"能接流量"。三者不是一回事，排障时必须分开看。**
:::

## 4.3 探针：K8s 判断"活着"和"能干活"的方式

三种探针，作用完全不同，**配错了会造成大规模故障**：

| 探针 | 问的问题 | 失败后果 |
|---|---|---|
| `startupProbe` | 启动完了吗？ | 一直失败就重启容器（在成功前，liveness/readiness 都不生效） |
| `readinessProbe` | 能接流量吗？ | 从 Service Endpoints 里摘掉（**不重启**） |
| `livenessProbe` | 还活着吗？ | **重启容器** |

三种检查方式：

```yaml
spec:
  containers:
  - name: app
    image: myapp:1.0
    ports: [{containerPort: 8080}]
    startupProbe:            # 给慢启动应用留时间
      httpGet: {path: /healthz, port: 8080}
      failureThreshold: 30   # 30 次 × 2s = 最多 60s 启动时间
      periodSeconds: 2
    readinessProbe:
      httpGet: {path: /ready, port: 8080}
      initialDelaySeconds: 5
      periodSeconds: 5
      failureThreshold: 3
    livenessProbe:
      httpGet: {path: /healthz, port: 8080}
      initialDelaySeconds: 15
      periodSeconds: 10
      failureThreshold: 3
      timeoutSeconds: 3
```

### 三种探针该怎么设计

**`/healthz`（liveness）只检查"我自己卡死了没有"**。不要在里面查数据库、查 Redis、查下游服务。

原因：如果数据库抖动 30 秒，所有 Pod 的 liveness 同时失败 → 所有 Pod 同时重启 → 重启期间请求全挂 → 雪崩。**liveness 失败应该意味着"这个进程自己没救了，重启能恢复"**，比如死锁、线程池耗尽。

**`/ready`（readiness）可以查依赖，但要谨慎**。查得太严会导致"下游抖一下，全站摘流量"；查得太松会导致"明明连不上数据库还在接请求"。

实践中的折中：

- readiness 检查**本地状态**（比如"配置加载完了吗""连接池初始化了吗"）；
- 依赖故障用**熔断/降级**在应用层处理，而不是靠摘流量；
- 真要查依赖，加超时和失败阈值，别一次失败就摘。

::: warn 三个血案级别的探针错误
**① liveness 的 `initialDelaySeconds` 小于应用启动时间。**
Java 应用启动 45 秒，liveness 15 秒开始查，连续 3 次失败 → 容器被杀 → 重启 → 又 45 秒 → 又杀。表现为 `CrashLoopBackOff`，日志里啥错都没有，因为进程是**被杀的**。1.18 之后用 `startupProbe` 解决。

**② liveness 和 readiness 用同一个 endpoint。**
下游一抖，readiness 失败摘流量（正常），但 liveness 也失败 → 全量重启。**两个探针必须有不同的判断逻辑**。

**③ 探针的 `timeoutSeconds` 太短。**
默认 1 秒。GC 停顿或高负载时，`/healthz` 超过 1 秒很常见，于是被判定失败。生产建议 `timeoutSeconds: 3`，`failureThreshold: 3`，给足容错。
:::

## 4.4 容器生命周期钩子

两个钩子，都在容器的生命周期里执行：

```yaml
lifecycle:
  postStart:                     # 容器启动后立刻执行（不保证在 ENTRYPOINT 之前）
    exec:
      command: ["sh","-c","echo started >> /tmp/life.log"]
  preStop:                       # 收到终止信号后、发 SIGTERM 之前执行
    exec:
      command: ["sh","-c","sleep 5 && nginx -s quit"]
```

`preStop` 是解决"发布时 502"的关键。完整的终止流程：

```
① Pod 被标记 deletionTimestamp
② 从 Service Endpoints 摘除（异步，kube-proxy 更新 iptables 有延迟）
③ 执行 preStop（同步等待）
④ 发 SIGTERM 给容器主进程
⑤ 等 terminationGracePeriodSeconds（默认 30s）
⑥ 还没退就 SIGKILL
```

**问题出在 ②③ 的竞态**：Endpoints 摘除是异步的，kube-proxy 可能有 1～3 秒延迟。如果应用收到 SIGTERM 立刻退出，这 1～3 秒内还会有请求打进来，直接 502。

标准解法：

```yaml
lifecycle:
  preStop:
    exec:
      command: ["sh","-c","sleep 8"]     # 等 Endpoints 生效
terminationGracePeriodSeconds: 40         # 必须 > preStop + 应用优雅退出时间
```

应用侧也要配合：收到 SIGTERM 后**先停止接受新连接，再处理完存量请求，最后退出**。Spring Boot 的 `server.shutdown=graceful`、Go 的 `http.Server.Shutdown()` 都是干这个的。

::: tip 一句话记住
**发布时出现少量 502，先查两件事：preStop 有没有 sleep、应用的优雅退出时间是不是小于 grace period。**
:::

## 4.5 资源：requests 与 limits 的真实含义

这是 K8s 里最容易被误解的一对概念。

```yaml
resources:
  requests:            # 调度依据 + 保障下限
    cpu: "500m"        # 0.5 核
    memory: "512Mi"
  limits:              # 上限
    cpu: "1000m"
    memory: "1Gi"
```

**CPU**（可压缩资源）：

- `requests` 决定调度：节点上所有 Pod 的 requests 之和不能超过节点可分配量；
- `limits` 是**节流（throttling）**上限，超过就被 cgroup 限速，**不会杀进程**；
- CPU 单位 `m` = 千分之一核。`500m` = 0.5 核。

**内存**（不可压缩资源）：

- `requests` 同样是调度依据；
- `limits` 是**硬上限，超过就被 OOMKill**，`exitCode 137`；
- 单位 `Mi`/`Gi` 是二进制（1024），`M`/`G` 是十进制（1000）。**`512M` 比 `512Mi` 小 4.6%**，这个差异在高负载时可能致命。

::: warn 最危险的配置：只写 limits 不写 requests
K8s 会把 `requests` 默认设成等于 `limits`（如果没被 LimitRange 改）。于是调度器认为这个 Pod 要占满这么多资源，节点很快"看起来"没空间了，实际利用率只有 20%。

**正确做法：`requests` 按 P50 用量设，`limits` 按 P99 峰值设（或内存按峰值设、CPU 可以不设 limit）。**
:::

### 该不该给 CPU 设 limit？

这是个有争议的话题，但生产经验比较一致：

| 场景 | 建议 |
|---|---|
| 延迟敏感的服务（API、网关） | **不设 CPU limit**，或设一个很高的值。避免节流导致 P99 飙升 |
| 批处理、离线任务 | 设 limit，防止影响别人 |
| 多租户共享节点 | 必须设，否则一个 Pod 能吃满整机 |

不设 limit 的风险是"一个 Pod 打满节点 CPU，把同节点的其他 Pod 拖慢"。所以折中方案是：**不设 limit，但用 ResourceQuota 限制 Namespace 总量，并用拓扑分布/污点把关键服务隔离到专属节点**。

### 内存 limit 设多少

内存超了就是死，没有商量余地。所以内存 limit 要**略高于应用的真实峰值**。

怎么知道峰值？看监控：

```promql
# 过去 7 天每个 Pod 的内存峰值（相对 limit 的百分比）
max_over_time(
  container_memory_working_set_bytes{namespace="prod",container!=""}[7d]
) / on(pod,container) kube_pod_container_resource_limits{resource="memory"} * 100
```

如果这个值长期在 95% 以上，随时会 OOM；如果在 50% 以下，浪费了一半。

::: note 为什么看 working_set 而不是 usage
`container_memory_usage_bytes` 包含 page cache（文件缓存），这部分**可以被回收**，不代表真实压力。`container_memory_working_set_bytes` 才是 OOM 判定的依据（cgroup v2 里接近 `memory.current - inactive_file`）。

**排 OOM 问题时，看 working_set；看"用了多少内存"时，看 usage。** 两个都看，差异大说明缓存在起作用。
:::

## 4.6 QoS 等级：OOM 时的生死顺序

K8s 根据 resources 配置自动给 Pod 分三个等级，**节点内存不足时，按等级从低到高驱逐**：

| QoS | 条件 | 被驱逐优先级 |
|---|---|---|
| `BestEffort` | 所有容器都没写 requests/limits | **最先被杀** |
| `Burstable` | 有 requests 但 requests < limits（或不完整） | 中间 |
| `Guaranteed` | 所有容器 requests == limits，且都写了 | **最后被杀** |

```bash
kubectl get pod web -o jsonpath='{.status.qosClass}'
```

这个机制解释了一个常见现象：**"为什么我的测试 Pod 老是被杀，而生产 Pod 没事？"** 因为测试 Pod 没写 resources，是 BestEffort，节点一紧张就先杀它。

::: tip 一句话记住
**核心服务要 `Guaranteed`（requests == limits），边缘服务可以是 `Burstable`，`BestEffort` 只配给临时调试用。**
:::

## 4.7 initContainer 与 sidecar

**initContainer** 在主容器之前**串行**执行，必须全部成功才会继续：

```yaml
spec:
  initContainers:
  - name: wait-db
    image: busybox:1.36
    command: ['sh','-c','until nc -z db 3306; do echo waiting; sleep 2; done']
  - name: migrate
    image: myapp:1.0
    command: ['sh','-c','/app/migrate.sh']
  containers:
  - name: app
    image: myapp:1.0
```

典型用途：等依赖就绪、初始化数据库、下载配置、改文件权限（`fsGroup` 的替代方案）、生成 TLS 证书。

**initContainer 失败会怎样？** Pod 卡在 `Init:0/2` 或 `Init:Error`，并且**按 `restartPolicy` 重试**。如果一直失败，状态是 `Init:CrashLoopBackOff`。这时 `kubectl logs` 必须加 `-c` 指定 init 容器名：

```bash
kubectl logs web -c wait-db
```

**sidecar** 有两种形态：

1. **传统 sidecar**：放在 `containers` 里，和主容器平级。问题是**它不会在 Job 完成时自动退出**，导致 Job 永远不结束。
2. **原生 sidecar**（1.29 GA）：放在 `initContainers` 里，但设 `restartPolicy: Always`。它会在主容器之前启动，在主容器结束后**自动退出**，完美解决 Job 卡住的问题。

```yaml
  initContainers:
  - name: log-shipper
    image: fluent-bit:2.2
    restartPolicy: Always        # 这就是原生 sidecar
```

::: warn Job + 传统 sidecar = 永远不完成
如果你有一个 CronJob，里面带了个 sidecar（比如日志采集），你会发现 Job 的 `COMPLETIONS` 一直不达标，Pod 一直 Running。因为 sidecar 进程不会退出，K8s 认为"还有容器在跑"。

解法：1.29+ 用原生 sidecar；老版本让 sidecar 监听主进程退出（`while kill -0 $PID`），或者干脆别在 Job 里用 sidecar。
:::

## 4.8 临时容器：给运行中的 Pod 做手术

镜像里没有 `curl`、没有 `bash`、甚至没有 shell（distroless），怎么排查？

**Ephemeral Container**（1.25 GA）可以往运行中的 Pod 里塞一个临时容器，共享网络和进程空间：

```bash
kubectl debug -it web --image=nicolaka/netshoot --target=app
```

进去之后你就有全套网络工具（`tcpdump`、`curl`、`dig`、`ss`），而且能看到 app 容器的进程（在 `--target` 指定的容器的 PID namespace 里）。

**它不能重启、不能改资源、Pod 删了它也消失**——这是设计上的：临时容器是为了排查，不是为了运行。

另外两个 debug 用法：

```bash
# 复制一个 Pod 并改配置（不碰原 Pod）
kubectl debug web -it --copy-to=web-debug --container=app -- sh

# 直接调试节点
kubectl debug node/k8s-node1 -it --image=busybox
```

## 4.9 常用但少见的字段

| 字段 | 作用 | 什么时候用 |
|---|---|---|
| `hostNetwork: true` | 用节点网络栈 | 网络插件、监控 agent、需要固定端口的场景 |
| `hostPID: true` | 看到节点所有进程 | 节点级排障工具 |
| `dnsPolicy: ClusterFirstWithHostNet` | hostNetwork 时仍用集群 DNS | 配合 hostNetwork |
| `priorityClassName` | 优先级，影响调度和驱逐 | 核心服务用 `system-cluster-critical` |
| `terminationGracePeriodSeconds` | 优雅退出时间 | 长连接服务要调大 |
| `activeDeadlineSeconds` | Pod 最长运行时间 | 防止卡死的 Job |
| `nodeName` | 跳过调度器直接绑定 | 调试、静态场景（慎用） |
| `tolerations` | 容忍节点污点 | 专用节点池 |
| `topologySpreadConstraints` | 打散到不同可用区 | 高可用 |
| `securityContext.runAsNonRoot` | 禁止 root 运行 | 安全基线必需 |

## 4.10 静态 Pod

有一类 Pod 不由 apiserver 管理，而是 **kubelet 直接读本地目录**创建的：

```
/etc/kubernetes/manifests/
├── etcd.yaml
├── kube-apiserver.yaml
├── kube-controller-manager.yaml
└── kube-scheduler.yaml
```

这就是 kubeadm 部署的控制面。特点：

- 文件改了，kubelet 自动重建 Pod（**改 apiserver 配置就是改这个文件**）；
- 在 apiserver 里能看到（mirror pod），但**不能 `kubectl delete`**（删了会被重建）；
- 不经过调度器，直接绑定本节点。

```bash
# 看静态 Pod 的镜像和命令（排障时很有用）
kubectl get pod -n kube-system kube-apiserver-k8s-master -o yaml | grep -A3 image:
# 或者直接看文件，更准
sudo cat /etc/kubernetes/manifests/kube-apiserver.yaml
```

::: warn 改静态 Pod 的坑
改完文件 kubelet 会自动重建，但如果**新配置有语法错误，apiserver 就起不来了**。此时 `kubectl` 也连不上，你只能：
1. `crictl ps -a | grep apiserver` 看容器状态；
2. `crictl logs <id>` 看错误；
3. 改回文件；
4. 如果 kubelet 也不动了，`systemctl restart kubelet`。

**改控制面配置前，先备份 `/etc/kubernetes/manifests/` 整个目录。**
:::

## 4.11 一个"生产级"的 Pod 模板

把上面所有要点合成一份可以直接抄的模板：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  labels:
    app.kubernetes.io/name: web
spec:
  replicas: 3
  selector:
    matchLabels: {app.kubernetes.io/name: web}
  strategy:
    rollingUpdate: {maxSurge: 1, maxUnavailable: 0}
  template:
    metadata:
      labels: {app.kubernetes.io/name: web}
    spec:
      terminationGracePeriodSeconds: 45
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
        fsGroup: 10001
        seccompProfile: {type: RuntimeDefault}
      topologySpreadConstraints:
      - maxSkew: 1
        topologyKey: topology.kubernetes.io/zone
        whenUnsatisfiable: ScheduleAnyway
        labelSelector:
          matchLabels: {app.kubernetes.io/name: web}
      containers:
      - name: app
        image: registry.example.com/web:1.2.3
        imagePullPolicy: IfNotPresent
        ports: [{name: http, containerPort: 8080}]
        resources:
          requests: {cpu: 200m, memory: 256Mi}
          limits:   {memory: 512Mi}          # CPU 不设 limit
        env:
        - name: TZ
          value: Asia/Shanghai
        - name: DB_PASSWORD
          valueFrom:
            secretKeyRef: {name: db-secret, key: password}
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
        lifecycle:
          preStop:
            exec: {command: ["sh","-c","sleep 8"]}
        securityContext:
          allowPrivilegeEscalation: false
          readOnlyRootFilesystem: true
          capabilities:
            drop: ["ALL"]
        volumeMounts:
        - {name: tmp, mountPath: /tmp}
      volumes:
      - name: tmp
        emptyDir: {}
```

这份模板里有 12 个决策，每个都能对应上面某一节。**建议把它存成团队的脚手架**，新服务直接复制，比每次从零写靠谱得多。

::: do 动手试试
亲手观察一次 OOMKill 和一次优雅终止：

```bash
# ① 制造 OOM：限制 64Mi，然后申请 100Mi
kubectl run oom --image=polinux/stress --restart=Never \
  --limits=memory=64Mi -- stress --vm 1 --vm-bytes 100M --vm-hang 5
kubectl get pod oom -w
# 观察 STATUS 变化，然后：
kubectl describe pod oom | grep -A5 "Last State"
# 会看到 Reason: OOMKilled, Exit Code: 137

# ② 观察优雅终止的时间线
kubectl run grace --image=nginx:1.25 --restart=Never
kubectl delete pod grace --grace-period=30 &
# 立刻看 Pod 状态
kubectl get pod grace -o jsonpath='{.metadata.deletionTimestamp}{"\n"}'
```

第 ① 个实验请务必做一次——**亲眼看到 `OOMKilled` 和 `137`，以后在监控上看到这两个词就不会慌**。
:::

Pod 是最小单元，但生产上没人直接管 Pod。下一章讲控制器：谁在替你管这些 Pod，以及"滚动更新"到底是怎么滚的。
