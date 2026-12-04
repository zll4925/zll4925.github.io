# 实验 4 · 部署到 Kubernetes，并故意搞坏 5 次

对应《Kubernetes 深度手册》第 4、5、17、18 章。

**目标**：不看答案，5 分钟内定位一个 Pod 起不来的原因。

---

## 0. 准备集群

```bash
cd 04-k8s

# 创建 3 节点集群（1 控制面 + 2 工作节点）
kind create cluster --config kind-config.yaml --name lab

# 把实验 2 的镜像塞进集群（kind 不会从宿主机拉本地镜像）
docker pull demo-api:1.0 2>/dev/null || (cd ../02-docker && docker build -t demo-api:1.0 .)
kind load docker-image demo-api:1.0 --name lab
docker tag demo-api:1.0 demo-api:1.0-dev
kind load docker-image demo-api:1.0-dev --name lab

# 装 ingress-nginx（可选，做 Ingress 才需要）
kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/main/deploy/static/provider/kind/deploy.yaml
kubectl wait --namespace ingress-nginx --for=condition=ready pod \
  --selector=app.kubernetes.io/component=controller --timeout=120s
```

## 1. 部署

```bash
kubectl apply -k overlays/dev
kubectl get all -n demo
kubectl get pods -n demo -w      # 等两个 Pod 都 Running 且 READY 1/1
```

**先验证它能用：**

```bash
kubectl port-forward -n demo svc/demo-api 8000:80
# 另开终端
curl localhost:8000/healthz
curl localhost:8000/api/items
```

---

## 2. 五个故障实验

每个都按 **制造 → 观察 → 判断 → 修复** 走一遍。**先自己想，再看答案。**

---

### 故障 A：ImagePullBackOff

```bash
kubectl set image deploy/demo-api -n demo api=demo-api:9.9.9
kubectl get pods -n demo -w
```

<details><summary>看到什么、怎么判断</summary>

```
NAME                        READY   STATUS             RESTARTS
demo-api-xxx-yyy            0/1     ImagePullBackOff   0
```

```bash
kubectl describe pod -n demo -l app.kubernetes.io/name=demo-api | tail -20
# Events 里会有：Failed to pull image "demo-api:9.9.9": ... not found
```

**判断依据**：`ImagePullBackOff` / `ErrImagePull` 只可能是三种原因 ——
① tag 不存在 ② 仓库需要认证（`ImagePullSecrets`）③ 网络到仓库不通。

**修复**：
```bash
kubectl set image deploy/demo-api -n demo api=demo-api:1.0
```
</details>

---

### 故障 B：CrashLoopBackOff

```bash
kubectl exec -n demo deploy/demo-api -- wget -qO- http://127.0.0.1:8000/crash
# 或者直接：
kubectl exec -n demo deploy/demo-api -- python -c "import os; os._exit(1)"
kubectl get pods -n demo -w
```

<details><summary>看到什么、怎么判断</summary>

```
demo-api-xxx-yyy   0/1   CrashLoopBackOff   3 (20s ago)
```

```bash
kubectl logs -n demo -l app.kubernetes.io/name=demo-api --previous --tail=30
# --previous 看的是"上一次崩溃前"的日志，这是关键
```

**判断依据**：`CrashLoopBackOff` 说明容器启动了但退出了。
重启间隔按 10s→20s→40s→…→300s 指数退避，这个间隔本身说明"重启了很多次"。

**最容易被忽略的一点**：`kubectl logs` 默认看当前实例，
容器反复重启时当前实例可能还没输出就被杀了，**一定要加 `--previous`**。

**修复**：这只是演示，`/crash` 会让进程退出。真实场景通常是配置错误或依赖不可用。
```bash
kubectl rollout restart deploy/demo-api -n demo
```
</details>

---

### 故障 C：Pending（调度不上去）

```bash
kubectl patch deploy demo-api -n demo --type=json -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/resources/requests/cpu","value":"32"}
]'
kubectl get pods -n demo
```

<details><summary>看到什么、怎么判断</summary>

```
demo-api-xxx-zzz   0/1   Pending   0   30s
```

```bash
kubectl describe pod -n demo -l app.kubernetes.io/name=demo-api | grep -A5 Events
# 0/3 nodes are available: 3 Insufficient cpu.
```

**判断依据**：`Pending` 只有一个含义 —— **调度器找不到合适的节点**。
`describe` 最后那行 `0/N nodes are available: ...` 就是原因，直接读它：

| 提示 | 原因 |
|---|---|
| `Insufficient cpu/memory` | requests 太大，没有节点装得下 |
| `node(s) had untolerated taint` | 节点有污点，Pod 没有对应容忍 |
| `node(s) didn't match Pod's node affinity` | nodeSelector/affinity 写错 |
| `pod has unbound immediate PersistentVolumeClaims` | PVC 没绑上（StorageClass 不存在） |
| `node(s) were unschedulable` | 节点被 cordon 了 |

**修复**：
```bash
kubectl patch deploy demo-api -n demo --type=json -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/resources/requests/cpu","value":"100m"}
]'
```
</details>

---

### 故障 D：Running 但 0/1（就绪探针失败）

```bash
kubectl patch deploy demo-api -n demo --type=json -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/path","value":"/readyz?fail=1"}
]'
kubectl get pods -n demo -w
```

<details><summary>看到什么、怎么判断</summary>

```
demo-api-xxx-aaa   0/1   Running   0   40s
```

Pod 是 Running 的，但 READY 是 `0/1`，而且 `kubectl get endpoints demo-api -n demo` 里**没有这个 Pod 的 IP**。

**判断依据**：`Running 0/1` = 进程活着，但**没通过就绪探针，所以不接流量**。
这是"服务明明在跑但用户 502"的典型原因。

```bash
kubectl describe pod -n demo -l app.kubernetes.io/name=demo-api | grep -i readiness -A3
# Readiness probe failed: HTTP probe failed with statuscode: 503
```

**三种常见根因**：
1. 探针路径写错（本例）
2. 应用启动慢，`initialDelaySeconds` 不够
3. 应用依赖的下游（数据库）没就绪，就绪检查诚实地返回了 503

**修复**：
```bash
kubectl patch deploy demo-api -n demo --type=json -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/path","value":"/readyz"}
]'
```
</details>

---

### 故障 E：OOMKilled

```bash
kubectl exec -n demo deploy/demo-api -- wget -qO- "http://127.0.0.1:8000/burn?mb=300"
kubectl get pods -n demo -w
```

<details><summary>看到什么、怎么判断</summary>

```
demo-api-xxx-bbb   0/1   OOMKilled   0   15s
```

```bash
kubectl describe pod -n demo -l app.kubernetes.io/name=demo-api | grep -E "Last State|Reason|Exit Code"
# Last State: Terminated
#   Reason: OOMKilled
#   Exit Code: 137
```

**判断依据**：**Exit Code 137 = 128 + 9 = 被 SIGKILL 杀掉**。
如果 `Reason: OOMKilled`，就是超过了 `limits.memory`（本例 256Mi，我们申请了 300MB）。

⚠️ **容易搞混的一点**：
- 超过 `limits.memory` → **容器被 OOMKilled**（cgroup 层面）
- 节点整体内存不足 → **节点 OOM Killer 随机杀进程**（`dmesg | grep -i oom` 能看到）

**修复**：调大 limit，或者修掉内存泄漏。**不要**直接去掉 limit —— 那会让这个 Pod 拖垮整个节点。
```bash
kubectl rollout restart deploy/demo-api -n demo
```
</details>

---

## 3. 验收

| 检查项 | 命令 | 期望 |
|---|---|---|
| 两个 Pod 就绪 | `kubectl get pods -n demo` | `2/2 Running`，READY `1/1` |
| 滚动更新不中断 | `kubectl rollout restart deploy/demo-api -n demo` 后持续 `curl` | 无失败请求 |
| 能回滚 | `kubectl rollout undo deploy/demo-api -n demo` | 回到上一版本 |
| 扩缩容生效 | `kubectl scale deploy/demo-api -n demo --replicas=4` | 4 个 Pod |
| 五个故障都能定位 | 不看答案重做一遍 | 每个 5 分钟内 |

---

## 4. 排障五步法（背下来）

```bash
# 1. 看状态（一眼定位到"卡在哪个阶段"）
kubectl get pods -n demo -o wide

# 2. 看事件（90% 的答案在这里）
kubectl describe pod <pod> -n demo | tail -25

# 3. 看日志（崩溃过的加 --previous）
kubectl logs <pod> -n demo --tail=50
kubectl logs <pod> -n demo --previous --tail=50

# 4. 看依赖（Service 有没有端点、DNS 通不通、下游能不能连）
kubectl get endpoints -n demo
kubectl exec -it <pod> -n demo -- nslookup demo-api

# 5. 看节点（是不是节点本身有问题）
kubectl describe node <node> | grep -A5 Conditions
kubectl get events -n demo --sort-by=.lastTimestamp | tail -20
```

**状态与阶段的对应关系**（记住这张表，排障就变成了查表）：

| 状态 | 卡在哪 | 先看什么 |
|---|---|---|
| `Pending` | 调度器 | `describe` 的 `0/N nodes are available` |
| `ContainerCreating` | kubelet 准备沙箱 | 镜像拉取、CNI、CSI 挂载 |
| `ImagePullBackOff` | 拉镜像 | 镜像名、tag、仓库认证 |
| `CrashLoopBackOff` | 容器启动后退出 | `logs --previous` |
| `Running 0/1` | 就绪探针 | `describe` 的 Readiness 事件 |
| `Running 1/1` 但访问不通 | Service/Ingress | `endpoints`、`targetPort`、NetworkPolicy |
| `Terminating` 卡住 | finalizer | `kubectl get pod -o yaml` 里的 `finalizers` |

---

## 清理

```bash
kubectl delete -k overlays/dev
kind delete cluster --name lab
```
