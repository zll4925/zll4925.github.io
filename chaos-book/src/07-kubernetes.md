<!-- part: 三、编排层故障 -->

# 第 7 章　K8s 层实验：Pod、节点、控制面

> K8s 提供了天然的故障注入点：删 Pod、驱逐节点、改 readiness、掐 webhook。这些操作都很容易执行——**太容易了**，以至于很多人在生产上随手 `kubectl delete pod` 却不认为自己在做混沌实验。这一章讲怎么把它们变成有假设、有观测、有边界的实验。

## 7.1 Pod 层：五种故障

```text
① 被杀（kill）
   模拟：崩溃、节点驱逐、资源回收
   观测：重建时间、重建期间的成功率

② 挂起（pause）
   SIGSTOP 容器主进程
   模拟：GC 长暂停、死锁、无响应
   观测：健康检查是否生效、请求是否超时

③ 就绪失败（readiness）
   让 readinessProbe 失败
   模拟：启动慢、依赖不可用
   观测：流量是否真的被摘除

④ 重启（restart）
   让容器不断重启（CrashLoopBackOff）
   模拟：配置错误、依赖缺失
   观测：是否会影响其他副本

⑤ 镜像拉取失败
   用不存在的 tag
   观测：滚动更新是否会被卡住、旧副本是否保留
```

```bash
# ═══ ① 被杀：区分"优雅"和"强杀" ═══
# 优雅删除（发 SIGTERM，等 grace period）
kubectl delete pod myapp-xxx

# 强杀（直接删 etcd 记录，Pod 收不到任何信号）
kubectl delete pod myapp-xxx --grace-period=0 --force
# 这是最真实的"节点突然断电"模拟

# 观察差异：
#   优雅删除 → 有 preStop hook、有 SIGTERM 处理 → 连接被正确关闭
#   强杀     → 连接被突然断开 → 客户端看到 RST
# 很多应用的优雅退出逻辑从来没被验证过，用强杀就能暴露
```

```bash
# ═══ ② 挂起：比杀更难处理 ═══
# 找到容器的 PID
POD=myapp-xxx
CONTAINER_ID=$(kubectl get pod $POD -o jsonpath='{.status.containerStatuses[0].containerID}' | sed 's|containerd://||')
PID=$(crictl inspect $CONTAINER_ID | jq -r '.info.pid')
echo "PID: $PID"

# 暂停主进程（整个容器冻结）
kill -STOP $PID

# 观察：
kubectl get pod $POD
# READY 变成 0/1（如果 readinessProbe 有 timeout）
# 但 STATUS 还是 Running

kubectl describe pod $POD | grep -A3 'Conditions'
# Ready: False

# 关键观测：流量有没有被摘除？
kubectl get endpointslice -l kubernetes.io/service-name=myapp -o yaml | grep -A5 conditions

# 恢复
kill -CONT $PID
```

```yaml
# ═══ ③ 就绪失败：验证流量摘除 ═══
apiVersion: v1
kind: Pod
metadata:
  name: myapp-chaos-ready
  labels:
    app: myapp
spec:
  containers:
  - name: app
    image: myapp:v1
    readinessProbe:
      httpGet:
        path: /readyz          # ← 这个路径会返回 503
        port: 8080
      periodSeconds: 2
      failureThreshold: 2
```

```yaml
# 实验假设：让 1/3 的实例 readiness 失败后，
#   ① 应该在 4 秒内被摘除出 Endpoints
#   ② 剩余实例的成功率应该保持 100%
#   ③ 但 P99 可能略微上升（因为负载集中）
```

```bash
# 验证：用 watch 看 Endpoints 的变化
kubectl get endpointslice -l kubernetes.io/service-name=myapp -w

# 同时用脚本测成功率
while true; do
  curl -s -o /dev/null -w "%{http_code}\n" http://myapp/api/ping
  sleep 0.1
done | sort | uniq -c
```

## 7.2 节点层：四种故障

```bash
# ═══ ① NotReady（kubelet 停止）═══
# 在目标节点上
sudo systemctl stop kubelet
# 观察：40 秒后节点变 NotReady
# 再 300 秒后 Pod 被驱逐（默认）
watch -n 5 'kubectl get nodes; kubectl get pods -A --field-selector spec.nodeName=<node>'

# 恢复
sudo systemctl start kubelet

# ═══ ② 不可达（网络隔离）═══
# 在节点上阻断到 apiserver 的流量（模拟网络分区）
APISERVER=$(kubectl config view -o jsonpath='{.clusters[0].cluster.server}' | sed 's|https://||;s|:.*||')
sudo iptables -A OUTPUT -d $APISERVER -j DROP
# 效果：kubelet 无法上报，节点变 NotReady，但 Pod 还在跑

# ═══ ③ 资源压力（触发驱逐）═══
# 制造磁盘压力
fallocate -l 20G /var/chaos-fill
# kubelet 检测到 DiskPressure → 开始驱逐 Pod

# 或者制造内存压力
stress-ng --vm 1 --vm-bytes 90% --timeout 300s

# ═══ ④ 直接关机（最真实，最危险）═══
# 云上：直接把 VM 关机
# 物理机：ipmitool power off
```

```text
节点故障的四种实验，按学习价值排序：

① 资源压力（最有价值）
   → 能验证驱逐策略、QoS 优先级、PodDisruptionBudget 是否生效
   → 危险度：中（会真的驱逐 Pod）

② NotReady（次有价值）
   → 能验证"节点失联后 Pod 多久被重新调度"
   → 危险度：中（5 分钟内不影响业务）

③ 网络隔离（最有价值，但最难做对）
   → 能验证"非对称故障"下的行为
   → 危险度：低（只要你还能 SSH 进去恢复）

④ 直接关机（价值最低）
   → 你能验证的，和 ② 差不多
   → 但恢复的代价高得多
```

::: warn 小心踩坑
- **节点 NotReady 后，Pod 要到 300 秒后才被驱逐**（默认 tolerationSeconds）。如果你以为"马上会迁移"，会等很久。
- **驱逐是"删除 Pod"，不是"迁移 Pod"**。StatefulSet 的 Pod 会按原名字重建，但如果 PV 是本地盘，新 Pod 可能调度不到同一个节点 → 卡住。
- **`fallocate` 制造磁盘压力很快，但清理也很快**。要记得清理，否则节点会一直处于驱逐状态。
- **别在只有少数节点的集群上关机**。可能会触发大规模的 Pod 重调度，打满剩余节点。
:::

## 7.3 控制面层：五组实验

```text
控制面实验的风险比其他实验高一个数量级，因为影响是全集群的。
必须先读第 2 章的爆炸半径，再做这里的实验。

① etcd 单节点故障  → 验证 quorum 与选举
② apiserver 单副本故障 → 验证 LB 与客户端重连
③ scheduler 故障    → 验证 Pending 的可观测性
④ webhook 故障      → 验证失败策略
⑤ 证书过期（模拟）  → 验证告警是否有效
```

```bash
# ═══ ① etcd 单节点故障 ═══
# 假设：杀掉 1 个 etcd 节点后，集群写入延迟上升 < 50%，无写入失败
# 前置：3 节点 etcd，当前 3/3 健康
etcdctl --endpoints=... endpoint status -w table

# 注入：停掉一个 etcd（找一个 follower，不要停 leader）
sudo mv /etc/kubernetes/manifests/etcd.yaml /tmp/

# 观察：
#   1. 写入是否仍然成功
kubectl create configmap chaos-test --from-literal=k=v
#   2. 延迟变化
time kubectl create configmap chaos-test2 --from-literal=k=v
#   3. etcd 的 quorum 状态
etcdctl --endpoints=<其他两个> endpoint status -w table
#   4. 是否触发 leader 切换
etcdctl --endpoints=... endpoint status | grep -i leader

# 恢复
sudo mv /tmp/etcd.yaml /etc/kubernetes/manifests/
# 等待追上日志
etcdctl --endpoints=... endpoint status -w table  # RAFT INDEX 应该追上
```

```bash
# ═══ ② apiserver 单副本故障 ═══
# 假设：杀掉 1 个 apiserver 后，kubectl 在 5 秒内自动切到其他副本

# 注入（在一个 master 上）
sudo mv /etc/kubernetes/manifests/kube-apiserver.yaml /tmp/

# 观察（在另一台机器上，持续跑）
while true; do
  START=$(date +%s%N)
  kubectl get --raw /version > /dev/null 2>&1
  RC=$?
  END=$(date +%s%N)
  echo "$(( (END-START)/1000000 ))ms rc=$RC"
  sleep 1
done
# 应该看到：大部分时间正常，偶尔 1-3 秒的失败或超时

# 恢复
sudo mv /tmp/kube-apiserver.yaml /etc/kubernetes/manifests/
```

```bash
# ═══ ③ scheduler 故障 ═══
# 假设：scheduler 停止后，新 Pod 应该 Pending 且有明确的 Event
sudo mv /etc/kubernetes/manifests/kube-scheduler.yaml /tmp/

kubectl create deployment chaos-sched --image=nginx --replicas=2
kubectl get pods -l app=chaos-sched
# NAME            READY   STATUS    RESTARTS   AGE
# chaos-sched-xx  0/1     Pending   0          10s

kubectl describe pod -l app=chaos-sched | grep -A5 Events
# Events:  <none>          ← 关键：没有任何 Event！
# 这是 Pending 最难查的情况（本章 7.5 节列的第 10 种）

# 恢复
sudo mv /tmp/kube-scheduler.yaml /etc/kubernetes/manifests/
kubectl get pods -l app=chaos-sched
kubectl delete deploy chaos-sched
```

```bash
# ═══ ④ webhook 故障 ═══
# 假设：注入类 webhook 不可用时，Pod 创建应该失败（failurePolicy: Fail）
# 但如果是 Ignore，应该成功但慢

# 注入：把 webhook 的 Service 指向不存在的 Pod
kubectl patch svc -n istio-system istiod -p '{"spec":{"selector":{"app":"nonexistent"}}}'

# 观察
time kubectl run chaos-test --image=nginx --restart=Never
# 情况 A（Fail）：Error creating: failed calling webhook
# 情况 B（Ignore）：成功，但耗时约等于 timeoutSeconds

# 恢复
kubectl patch svc -n istio-system istiod -p '{"spec":{"selector":{"app":"istiod"}}}'
```

```bash
# ═══ ⑤ 证书过期（模拟，不要真的让证书过期）═══
# 方法：换一个已经过期的证书（在测试集群）
# 或者：把系统时间调到证书过期之后（危险，会影响所有 TLS）

# 更安全的方式：只验证告警链路
# 人为把告警阈值改成"剩余 400 天"
# 看告警是否会触发、会不会发到对的人
```

## 7.4 一个完整的 K8s 实验编排

```yaml
# 用 chaos-mesh 的 Workflow 编排多步骤实验
apiVersion: chaos-mesh.org/v1alpha1
kind: Workflow
metadata:
  name: k8s-resilience-suite
  namespace: chaos-mesh
spec:
  entry: main
  templates:
  - name: main
    templateType: Serial
    deadline: "30m"
    children:
    - pod-kill-one
    - wait-30s
    - readiness-fail
    - wait-30s
    - node-pressure

  - name: pod-kill-one
    templateType: PodChaos
    deadline: "1m"
    podChaos:
      action: pod-kill
      mode: one
      selector:
        namespaces: [chaos-test]
        labelSelectors:
          app: order-service
      duration: "1m"

  - name: readiness-fail
    templateType: PodChaos
    deadline: "2m"
    podChaos:
      action: pod-failure      # 让 Pod 一直失败（readiness 也会失败）
      mode: fixed-percent
      value: "33"
      selector:
        namespaces: [chaos-test]
        labelSelectors:
          app: order-service
      duration: "2m"

  - name: node-pressure
    templateType: StressChaos
    deadline: "3m"
    stressChaos:
      mode: one
      selector:
        namespaces: [chaos-test]
        labelSelectors:
          app: order-service
      stressors:
        memory:
          workers: 2
          size: "256MB"
      duration: "2m"

  - name: wait-30s
    templateType: Suspend
    deadline: "1m"
    suspend:
      duration: "30s"
```

```text
⚠️ 这个编排有严重问题，作为一个反面教材：

① 三步连续执行，中间只等 30 秒
   → 前一步的影响还没恢复，后一步就开始了
   → 无法归因"是哪一步导致的失败"

② 没有稳态检查
   → 如果在 pod-kill 之后成功率已经掉到 90%，
     后面的 readiness-fail 会让它掉得更狠，但你不知道是谁的锅

③ 没有自动熔断
   → 任何一步出问题，后面的会继续执行

正确做法：
  ① 每一步之间等"恢复到稳态"，而不是等固定时间
  ② 每一步前后都记录稳态指标
  ③ 熔断条件贯穿整个 workflow
```

## 7.5 K8s 实验的观测清单

```text
Pod 层实验必看：
  □ kubectl get pod 的状态变化（时间戳）
  □ Pod 的 restartCount
  □ EndpointSlice 的变化（Endpoints 是否及时更新）
  □ 服务成功率的 1 分钟曲线
  □ 客户端的错误类型（连接拒绝 vs 超时 vs 5xx）

节点层实验必看：
  □ Node 的 Conditions（Ready / MemoryPressure / DiskPressure）
  □ 被驱逐的 Pod 列表（kubectl get events --field-selector reason=Evicted）
  □ 重新调度的耗时
  □ 剩余节点的负载变化（会不会被压垮）

控制面实验必看：
  □ apiserver 的 5xx 与 429
  □ etcd 的 leader 与 fsync
  □ scheduler 的 unschedulable 队列
  □ 所有节点的 NotReady 数量（同时变说明是控制面问题）
```

```bash
# 一键采集现场（实验前后各跑一次）
cat > /tmp/k8s-snapshot.sh <<'EOF'
#!/bin/bash
OUT=/tmp/k8s-snap-$(date +%s)
mkdir -p $OUT

kubectl get nodes -o wide > $OUT/nodes.txt
kubectl get pods -A -o wide > $OUT/pods.txt
kubectl get events -A --sort-by=.lastTimestamp > $OUT/events.txt
kubectl get deploy,sts,ds -A > $OUT/workloads.txt
kubectl get endpointslice -A > $OUT/endpointslices.txt
kubectl get --raw /metrics > $OUT/metrics.txt 2>/dev/null

echo "snapshot: $OUT"
EOF
chmod +x /tmp/k8s-snapshot.sh
```

## 7.6 用原生手段不依赖 chaos-mesh

```bash
# 如果你的集群不能装 chaos-mesh，这些原生手段够用 80%

# ═══ Pod 故障 ═══
# 杀：kubectl delete pod --force --grace-period=0
# 挂起：kill -STOP 容器主进程（需要能 crictl）
# 失败：改 deployment 的 image 为不存在的 tag

# ═══ 节点故障 ═══
# NotReady：systemctl stop kubelet
# 压力：stress-ng
# 隔离：iptables

# ═══ 网络故障 ═══
# 进目标 Pod 的网络命名空间
PID=$(crictl inspect <container-id> | jq -r '.info.pid')
nsenter -t $PID -n tc qdisc add dev eth0 root netem delay 100ms
# 恢复
nsenter -t $PID -n tc qdisc del dev eth0 root

# 注意：ephemeral 容器的网络命名空间和主容器共享
#      所以用 debug 容器也可以
kubectl debug -it <pod> --image=nicolaka/netshoot --target=<container>
# 在 debug 容器里
tc qdisc add dev eth0 root netem delay 100ms
```

::: tip 一句话记住
K8s 层实验的价值不在"删 Pod 看会不会重建"（这一定成立），
而在于验证**那些你从没验证过的细节**：
优雅退出到底做了吗？Endpoints 多久更新？健康检查真的生效吗？PodDisruptionBudget 真的挡住了吗？
:::

::: note 补充说明
`kubectl delete pod --force --grace-period=0` 的行为要注意：它会直接从 etcd 删除 Pod 对象，但不保证容器被停止。如果 kubelet 还活着，它会在下一次 sync 时发现"etcd 里没有这个 Pod 了"，然后停止容器。所以这个操作实际上是"先删记账，再杀容器"，和"节点突然断电"（容器还在但没人知道）不同，但和"kubelet 与 apiserver 断连"很像。这个区别在测"孤儿容器"场景时很重要。
:::

::: do 动手试试
```bash
# ⚠️ 全部在测试 namespace 做

# 准备
kubectl create ns chaos-test
kubectl create deploy web --image=nginx --replicas=3 -n chaos-test

# 1. 优雅删除 vs 强杀的区别
# 先看 Pod 的终止过程
kubectl delete pod -n chaos-test -l app=web --grace-period=30 &
sleep 2
kubectl get pods -n chaos-test
# 应该看到 Terminating
wait

# 强杀
POD=$(kubectl get pod -n chaos-test -l app=web -o name | head -1)
kubectl delete $POD -n chaos-test --grace-period=0 --force
kubectl get pods -n chaos-test

# 2. 验证 Endpoints 的更新延迟
kubectl get endpointslice -n chaos-test -w &
watch -n 1 'kubectl get pods -n chaos-test'
# 观察：Pod 变 Terminating 时，Endpoints 什么时候移除它？
# 关键：应该在 Pod 变 Terminating 的瞬间就移除（有 preStop 时）
# 如果没有移除，说明没有配了 publishNotReadyAddresses 或者有 bug

# 3. readiness 失败的影响
kubectl set image deploy/web -n chaos-test web=nginx:1.25
kubectl rollout status deploy/web -n chaos-test

# 把一个 Pod 的 readiness 弄坏（改 container 的端口）
kubectl patch deploy web -n chaos-test --type=json \
  -p='[{"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/port","value":9999}]'
kubectl get pods -n chaos-test
# 观察：新 Pod 应该一直 0/1，且滚动更新卡住

# 清理
kubectl delete ns chaos-test
```
:::
