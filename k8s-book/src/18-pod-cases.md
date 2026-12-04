# 第 18 章　故障案例集（一）：Pod 与节点

这一章的每一个案例都来自真实场景。格式统一：**现象 → 判断 → 根因 → 修复 → 预防**。

建议读法：先看"现象"，自己猜一下根因，再看答案。这比顺着读有效得多。

## 案例 1：Pod 一直 Pending

**现象**

```
NAME   READY   STATUS    RESTARTS   AGE
web    0/1     Pending   0          8m
```

**判断**

```bash
kubectl describe pod web | tail -6
```

```
Events:
  Warning  FailedScheduling  2m  default-scheduler
  0/5 nodes are available: 2 Insufficient memory, 3 node(s) had taint
  {node-role.kubernetes.io/control-plane: }, that the pod didn't tolerate.
```

**根因**

三种可能，Events 会直接告诉你：

1. `Insufficient memory/cpu` → 节点资源不够（按 requests 算）；
2. `had taint ... didn't tolerate` → 节点有污点；
3. `didn't match Pod's node affinity` → 亲和性不满足。

上面这条是"2 个节点内存不够 + 3 个是控制面节点"。

**修复**

```bash
# 查节点可分配资源
kubectl describe node | grep -A6 "Allocated resources"

# 如果确实是内存不够：降 requests，或加节点
kubectl set resources deploy web --requests=memory=256Mi

# 如果是污点：加 toleration 或换节点池
kubectl get node -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints
```

**预防**

- 部署前用 `kubectl describe node` 看剩余可分配量；
- 给 Namespace 设 ResourceQuota，避免"一个团队把集群占满"；
- 用 `topologySpreadConstraints` 而不是硬反亲和（第 6 章）。

## 案例 2：ImagePullBackOff

**现象**

```
NAME   READY   STATUS             RESTARTS   AGE
web    0/1     ImagePullBackOff   0          3m
```

**判断**

```bash
kubectl describe pod web | grep -A3 "Failed"
```

四种完全不同的错误，**必须读完整的那句话**：

| 错误信息 | 根因 |
|---|---|
| `manifest unknown` / `not found` | 镜像 tag 写错，或仓库里没这个镜像 |
| `unauthorized` / `authentication required` | 没配 imagePullSecret，或 secret 过期 |
| `dial tcp ... i/o timeout` | 节点到镜像仓库网络不通 |
| `toomanyrequests` | Docker Hub 限流（匿名 100 次/6h） |

**修复**

```bash
# ① tag 错
kubectl set image deploy/web app=nginx:1.25.3

# ② 认证问题
kubectl create secret docker-registry regcred \
  --docker-server=registry.example.com \
  --docker-username=robot --docker-password='xxx' -n prod
# 挂到 SA 上（比每个 Deployment 写一遍好）
kubectl patch sa default -n prod -p '{"imagePullSecrets":[{"name":"regcred"}]}'

# ③ 网络问题：在节点上直接拉
crictl pull registry.example.com/web:1.2.3
# 如果节点上也拉不下来，就是网络/DNS/代理问题

# ④ 限流：用私有仓库，或配镜像加速
```

::: warn 排查 ImagePull 必须去节点上试
`kubectl describe` 的错误是 kubelet 转述的，可能被截断。**最可靠的方法是在节点上用 `crictl pull` 手动拉一次**，完整错误立刻出来。

另外注意：**不同节点可能结果不同**（某个节点的 Docker 配置坏了、磁盘满了）。所以要确认是"所有节点都拉不到"还是"只有某个节点"。
:::

**预防**

- 禁止 `latest` 标签（Kyverno 策略，第 14 章）；
- 镜像推到私有仓库，配镜像加速；
- 给 SA 挂 imagePullSecrets，而不是每个 Deployment 写；
- 节点预留磁盘空间（镜像拉不下来有时是磁盘满）。

## 案例 3：CrashLoopBackOff

**现象**

```
NAME   READY   STATUS             RESTARTS      AGE
web    0/1     CrashLoopBackOff   5 (30s ago)   4m
```

**判断**

**这是最容易误判的一个**，因为"容器启动失败"有五种完全不同的原因：

```bash
# ① 先看上一次为什么退出
kubectl logs web --previous --tail=50

# ② 看退出码
kubectl describe pod web | grep -A5 "Last State"
```

| 退出码 | 含义 | 典型原因 |
|---|---|---|
| `0` | 正常退出 | 容器主进程跑完就退了（不是常驻服务） |
| `1` | 应用错误 | 配置错、依赖连不上、启动异常 |
| `2` | shell 语法错 | entrypoint 脚本有语法错误 |
| `126` | 无法执行 | 命令没有执行权限 |
| `127` | 命令不存在 | entrypoint 路径错、基础镜像里没这个命令 |
| `137` | **被 SIGKILL** | **OOMKilled**，或 `kubectl delete` 的强制终止 |
| `139` | 段错误 | 二进制不兼容（比如在 arm 镜像里跑了 amd64 二进制） |
| `143` | 被 SIGTERM | 优雅终止（正常） |

**五种根因与对应修法**

**① 应用启动就报错（exit 1）**
日志里有明确的异常。最常见的是"连不上数据库"、"配置文件不存在"、"环境变量没设"。

```bash
kubectl logs web --previous | tail -30
# 常见：Connection refused / No such file / KeyError: 'DB_HOST'
```

**② 命令写错（exit 127）**

```yaml
command: ["/app/start.sh"]      # 但镜像里是 /app/entrypoint.sh
```

用 `kubectl exec` 进不去（容器起不来），只能看镜像：

```bash
docker run --rm --entrypoint sh registry.example.com/web:1.2.3 -c 'ls -la /app'
# 或者
crictl inspecti registry.example.com/web:1.2.3 | jq '.status.config'
```

**③ 容器跑完就退出（exit 0）**
比如 `command: ["nginx", "-t"]`（只测试配置），或者镜像的默认 CMD 是个一次性命令。

**修法**：确保主进程是前台常驻的。如果必须后台启动，用 `tail -f /dev/null` 兜底。

**④ 权限问题（exit 126 / Permission denied）**
脚本没有执行权限，或者 `runAsUser` 指向的用户读不了文件。

```bash
# 临时去掉 securityContext 验证
kubectl patch deploy web -p '{"spec":{"template":{"spec":{"securityContext":null}}}}'
```

**⑤ 探针把自己打死了**
这个最隐蔽：容器其实启动成功了，但 `livenessProbe` 太激进，连续失败 → 被杀 → 重启 → 循环。**日志里看不到任何错误**，因为进程是被 SIGKILL 的。

判断方法：看 `Last State` 的 `Reason` 是不是 `Error`，`Exit Code` 是不是 `137`，同时 `describe` 里有 `Liveness probe failed`。

**修法**：加 `startupProbe`，或调大 `initialDelaySeconds`。

::: tip 一句话记住
**CrashLoopBackOff 先看退出码：137 是内存/被杀，1 是应用错，127 是命令错，0 是跑完就退。四个方向完全不同。**
:::

## 案例 4：OOMKilled

**现象**

```
Last State:  Terminated
  Reason:    OOMKilled
  Exit Code: 137
```

**判断**

```bash
# 确认是容器被 OOM 还是节点被 OOM
kubectl describe pod web | grep -i oom
# 容器级：Reason: OOMKilled
# 节点级：节点上的 dmesg 会有 oom-killer 记录
```

**注意区分两种情况！**

| 类型 | 触发者 | 表现 | 修法 |
|---|---|---|---|
| **容器 OOM** | cgroup memory limit | Pod 重启，节点其他 Pod 不受影响 | 调大 limit 或修内存泄漏 |
| **节点 OOM** | 内核 oom-killer | 节点上多个进程被杀，可能整个节点失联 | 给 Pod 设 limit，给系统留预留 |

**根因（容器级）**

1. **limit 设太小**：应用正常需要 800Mi，limit 设了 512Mi；
2. **内存泄漏**：缓慢上涨，几小时后 OOM；
3. **JVM 堆设置超过 limit**：容器 2G，`-Xmx4g`；
4. **tmpfs 计入内存**：`emptyDir: {medium: Memory}` 用了 1G，但 limit 只有 512Mi；
5. **page cache 压力**：读写大量文件，cache 涨到 limit（少见但会发生）。

**修复**

```bash
# ① 看历史峰值（决定调到多少）
# PromQL:
# max_over_time(container_memory_working_set_bytes{pod="web-xxx"}[24h]) / 1024 / 1024

# ② 调大 limit
kubectl set resources deploy web --limits=memory=1Gi

# ③ JVM 场景：按比例设堆
env:
- name: JAVA_TOOL_OPTIONS
  value: "-XX:MaxRAMPercentage=70 -XX:InitialRAMPercentage=40"
```

**预防**

- 内存 limit = P99 峰值 × 1.2（第 7 章）；
- 监控 `working_set / limit > 0.9` 告警（第 16 章第 5 条）；
- Java 应用统一用 `MaxRAMPercentage`，不要写死 `-Xmx`。

## 案例 5：Evicted（被驱逐）

**现象**

```
NAME   READY   STATUS    RESTARTS   AGE
web    0/1     Evicted   0          2h
```

`kubectl describe` 里：

```
Status:  Failed
Reason:  Evicted
Message: The node was low on resource: memory. Threshold quantity: 100Mi,
         available: 0. Container web was using 800Mi, request is 200Mi.
```

**判断**

驱逐是 **kubelet 在节点资源不足时的自保行为**。四种触发：

| 条件 | 阈值（默认） |
|---|---|
| `memory.available` | < 100Mi |
| `nodefs.available` | < 10% |
| `imagefs.available` | < 15% |
| `pid.available` | < 10% |

**驱逐顺序**：按 QoS 等级（BestEffort → Burstable → Guaranteed），同等级按"用量超出 requests 的倍数"排序。

所以上面那条 Message 说明：这个 Pod 的 request 是 200Mi，实际用了 800Mi，超了 4 倍，被优先选中。

**根因**

1. 节点上的 Pod 没有设 limit，某个 Pod 吃光了内存；
2. 节点本身太小，requests 之和逼近容量；
3. 有 DaemonSet 或系统进程占用过多。

**修复**

```bash
# ① 立刻：把被驱逐的 Pod 调度到别的节点（通常会自愈）
kubectl get pod -o wide | grep Evicted
kubectl delete pod --field-selector=status.phase=Failed -A

# ② 中期：给所有 Pod 设 limit，防止单个 Pod 吃满
kubectl apply -f limitrange.yaml

# ③ 长期：加节点，或调小 requests
```

**预防**

- 所有 Pod 必须有 `limits.memory`（用 LimitRange 强制）；
- 核心服务设成 `Guaranteed`（requests == limits），最后才被驱逐；
- 监控节点 `memory.available`，低于 20% 告警；
- 给系统预留资源：`--system-reserved=memory=1Gi --kube-reserved=memory=1Gi`。

## 案例 6：一直 ContainerCreating

**现象**

```
NAME   READY   STATUS              RESTARTS   AGE
web    0/1     ContainerCreating   0          5m
```

**判断**

这个状态说明"调度成功了，但容器起不来"。按第 1 章的链路，卡在**网络**或**存储**：

```bash
kubectl describe pod web | grep -A5 Events
```

| Event 关键词 | 卡在哪 | 去哪一章 |
|---|---|---|
| `FailedCreatePodSandBox` | CNI 网络 | 第 9 章 |
| `failed to setup network for sandbox` | CNI 网络 | 第 9 章 |
| `FailedMount` | 存储 | 第 12 章 |
| `Multi-Attach error` | RWO 卷冲突 | 第 12 章 |
| `unable to attach or mount volumes` | 存储 | 第 12 章 |
| `failed to pull image` | 镜像 | 案例 2 |
| 什么都没有，且超过 5 分钟 | kubelet 卡住 / 节点问题 | 案例 8 |

**网络类的典型根因**

```bash
# ① CNI Pod 挂了
kubectl get pod -n kube-system -l k8s-app=calico-node
kubectl logs -n kube-system -l k8s-app=calico-node --tail=50

# ② IP 池耗尽（Calico）
calicoctl ipam show
# 如果显示 0 free，就是 IP 用完了

# ③ 节点上的 CNI 配置丢失
ls /etc/cni/net.d/
```

**存储类的典型根因**

```bash
kubectl get pvc -n prod          # Pending?
kubectl get pv                   # Available?
kubectl describe pvc data-web    # 看 Events
```

## 案例 7：探针失败导致服务不可用

**现象**

- Pod `Running` 但 `READY 0/1`；
- Service 的 Endpoints 为空；
- 请求全部 503；
- 但进容器 `curl localhost` 是通的。

**判断**

```bash
kubectl describe pod web | grep -A3 "Probe"
```

```
Warning  Unhealthy  10s  kubelet  Readiness probe failed:
  Get "http://10.244.1.5:8080/ready": dial tcp 10.244.1.5:8080: connect: connection refused
```

**根因（按错误类型）**

| 错误 | 根因 |
|---|---|
| `connection refused` | 端口写错，或应用还没监听 |
| `context deadline exceeded` | 探针超时太短（默认 1s），应用响应慢 |
| `HTTP status 404` | 探针路径写错 |
| `HTTP status 500` | 探针端点内部的检查失败了（比如查数据库失败） |
| `no route to host` | 网络问题 |

**修复**

```bash
# ① 确认应用监听什么端口（在容器内）
kubectl exec web -- ss -lntp
# 如果只有 127.0.0.1:8080，就是监听地址错了

# ② 手动测探针端点
kubectl exec web -- curl -v localhost:8080/ready

# ③ 改探针配置
kubectl patch deploy web --type=json -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/timeoutSeconds","value":5}
]'
```

::: warn 最常见的根因：应用只监听 127.0.0.1
很多框架默认监听 `localhost`（比如 Flask 的 `app.run()`、Node 的 `app.listen(3000, 'localhost')`）。

这时候容器内 `curl localhost:8080` 通，但 kubelet 从 Pod IP 探测就 `connection refused`，而且 Service 也转发不进来。

**修法**：应用监听 `0.0.0.0`。
- Flask: `app.run(host='0.0.0.0')`
- Node: `app.listen(3000, '0.0.0.0')`
- Spring Boot: `server.address=0.0.0.0`

这个坑每年都要坑一批人，因为"本地开发正常，上 K8s 就不行"。
:::

## 案例 8：节点 NotReady

**现象**

```
NAME         STATUS     ROLES    AGE   VERSION
k8s-node3    NotReady   <none>   90d   v1.30.0
```

同时这个节点上的 Pod 变成 `Unknown`，5 分钟后开始被驱逐。

**判断**

```bash
kubectl describe node k8s-node3 | grep -A10 Conditions
```

四种 Condition：

| Condition | 含义 | 常见原因 |
|---|---|---|
| `MemoryPressure=True` | 内存不足 | 有 Pod 没设 limit |
| `DiskPressure=True` | 磁盘不足 | 镜像堆积、日志写满 |
| `PIDPressure=True` | PID 耗尽 | 进程泄漏、fork 炸弹 |
| `Ready=False` | kubelet 失联或未就绪 | kubelet 挂了、网络断、证书过期 |

**去节点上查（这一步必须 SSH）**

```bash
# ① kubelet 状态
systemctl status kubelet
journalctl -u kubelet -n 200 --no-pager | tail -50

# ② 容器运行时
systemctl status containerd
crictl ps | head

# ③ 磁盘
df -h
du -sh /var/lib/containerd /var/log

# ④ 证书（kubelet 客户端证书过期是最隐蔽的原因）
openssl x509 -in /var/lib/kubelet/pki/kubelet-client-current.pem -noout -dates

# ⑤ 网络
ping <apiserver-ip>
curl -k https://<apiserver-ip>:6443/healthz
```

**四种典型根因**

**① 磁盘满**

```bash
# 清理无用镜像
crictl rmi --prune
# 清理已退出的容器
crictl rm $(crictl ps -q --state exited)

# 长期：给 kubelet 配镜像回收阈值
# --image-gc-high-threshold=85 --image-gc-low-threshold=80
```

**② kubelet 证书过期**

```bash
# 症状：journalctl 里有 "x509: certificate has expired"
# 修法（1.19+ 支持自动轮换，但要确认开启）
# /var/lib/kubelet/config.yaml:
#   rotateCertificates: true
# 手动：
kubeadm certs renew all      # 仅控制面
# 节点上的 kubelet 证书需要重新 join 或手动签发
```

**③ PID 耗尽**

```bash
ps -eLf | wc -l
# 看哪个进程在疯狂 fork
```

**④ kubelet 无法连接 apiserver**

```bash
# 网络不通？防火墙？
telnet <apiserver-ip> 6443
# 或者 apiserver 本身挂了（看别的节点是否也 NotReady）
```

**修复后的恢复**

```bash
# 节点恢复后，Pod 不会自动回来（因为已经被驱逐重建到别的节点了）
kubectl uncordon k8s-node3
# 如果之前 cordon 过，记得 uncordon
```

## 案例 9：Pod 一直 Terminating

**现象**

```
NAME   READY   STATUS        RESTARTS   AGE
web    1/1     Terminating   0          3d
```

删了几十分钟还在。

**判断**

```bash
kubectl get pod web -o json | jq '.metadata.finalizers, .metadata.deletionTimestamp'
```

**三种原因**

**① finalizer 没被清理**
某个控制器（比如云厂商的 CSI、负载均衡清理器）应该摘掉 finalizer，但它挂了或不存在了。

```bash
# 看是什么 finalizer
kubectl get pod web -o jsonpath='{.metadata.finalizers}'
# 强删（确认资源已清理后）
kubectl patch pod web -p '{"metadata":{"finalizers":null}}' --type=merge
```

**② 容器不响应 SIGTERM，且 grace period 很长**

```bash
kubectl get pod web -o jsonpath='{.spec.terminationGracePeriodSeconds}'
# 如果有 3600，就要等一小时
# 强删
kubectl delete pod web --grace-period=0 --force
```

**③ 节点失联**
kubelet 无法确认容器已停止，apiserver 一直在等。

```bash
# 节点恢复后会自动完成
# 或者强制删除（容器可能在节点上还活着，需要手动清理）
kubectl delete pod web --grace-period=0 --force
```

::: warn 强删的风险
`--force --grace-period=0` 只是从 etcd 里删掉记录，**不保证容器真的停了**。如果节点还在运行，容器可能继续跑并占用资源（甚至继续写数据）。

**只在确认节点已失联、或容器确实无法停止时使用**，并且事后去节点上 `crictl ps` 确认。
:::

## 案例 10：Job 永远不完成

**现象**

```
NAME      COMPLETIONS   DURATION   AGE
backup    2/3           2h         2h
```

一直 2/3，Pod 都 Running。

**四种原因**

**① 带 sidecar，sidecar 不退出**
第 4 章讲过。Job 认为"还有容器在跑"，所以不完成。

**修法**：用原生 sidecar（1.29+），或让 sidecar 监听主进程。

**② `completions` 设得比实际能完成的多**

```yaml
completions: 10
parallelism: 3
# 但工作队列里只有 5 个任务
```

**③ `backoffLimit` 用完，但 Pod 还在重试**

```bash
kubectl describe job backup | grep -A3 Conditions
# 看是不是 Failed
```

**④ Pod 卡在 Pending**
资源不够，一直排队。`kubectl get pod` 看状态。

**诊断命令**

```bash
kubectl get job backup -o yaml | grep -A5 status
kubectl get pod -l job-name=backup
kubectl logs -l job-name=backup --tail=50
```

## 案例速查表

把这十个案例浓缩成一张表，贴在工位上：

| 状态 | 第一件事 | 最可能的根因 |
|---|---|---|
| `Pending` | `describe` 读 Events | 资源不足 / 污点 / 亲和性 |
| `ImagePullBackOff` | 读完整错误 + 节点上 `crictl pull` | tag 错 / 认证 / 网络 |
| `CrashLoopBackOff` | `logs --previous` + 看退出码 | 应用错(1) / 被杀(137) / 命令错(127) |
| `OOMKilled` (137) | 看历史峰值 | limit 太小 / 泄漏 / JVM 超限 |
| `Evicted` | 读 Message 里的用量 | 没设 limit，吃超了 |
| `ContainerCreating` | Events 是网络还是存储 | CNI / PVC |
| `Running 0/1` | `describe` 看 Probe | 探针配置 / 监听 127.0.0.1 |
| 节点 `NotReady` | SSH 上去看 kubelet | 磁盘满 / 证书过期 / 网络 |
| `Terminating` 卡住 | 看 finalizers | 控制器挂了 / 不响应 SIGTERM |
| Job 不完成 | 看有没有 sidecar | sidecar 不退出 |

::: do 动手试试
把十个案例里最容易搞混的三个做一遍（CrashLoop / OOM / 探针）：

```bash
# ① exit 1：应用启动失败
kubectl run c1 --image=busybox --restart=Never -- sh -c 'echo "fatal: no config"; exit 1'
sleep 5; kubectl logs c1; kubectl get pod c1

# ② exit 127：命令不存在
kubectl run c2 --image=busybox --restart=Never -- /app/start.sh
sleep 5; kubectl describe pod c2 | grep -A4 "Last State"

# ③ OOM
kubectl run c3 --image=polinux/stress --restart=Never \
  --limits=memory=32Mi -- stress --vm 1 --vm-bytes 64M --vm-hang 1
sleep 15; kubectl describe pod c3 | grep -A4 "Last State"

# ④ 探针指向错误路径
kubectl run c4 --image=nginx:1.25 --restart=Never \
  --overrides='{"spec":{"containers":[{"name":"c4","image":"nginx:1.25",
  "readinessProbe":{"httpGet":{"path":"/nope","port":80},"periodSeconds":2}}]}}'
sleep 10; kubectl get pod c4; kubectl describe pod c4 | tail -5
```

**重点在 ② 和 ④**：这两个的日志都是空的（一个进程没起来，一个进程正常但探针失败），只能靠 `describe` 和退出码判断。这就是"为什么排障不能只看日志"。
:::

下一章进入网络与存储的案例。那一类问题更难，因为"包丢了"是看不见的。
