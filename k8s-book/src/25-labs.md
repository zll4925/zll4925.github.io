# 第 25 章　八个实验：从装集群到写 Operator

读到这里，你已经知道"应该怎么做"。这一章是"亲手做一遍"。

每个实验都有：**目标 → 步骤 → 验收标准 → 思考题**。验收标准不达标就别往下走，后面的实验会依赖前面的环境。

## 实验环境准备

```bash
# 需要：Docker、kubectl、kind、helm
docker --version && kubectl version --client && kind --version && helm version

# 建一个三节点集群（后续所有实验都用它）
kind create cluster --name lab --config - <<EOF
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
- role: control-plane
  extraPortMappings:
  - {containerPort: 80, hostPort: 80, protocol: TCP}
  - {containerPort: 443, hostPort: 443, protocol: TCP}
- role: worker
- role: worker
EOF

kubectl get nodes
```

::: note 资源要求
至少 8GB 内存、4 核。如果不够，用 `--nodes=2`（1 控制面 + 1 工作节点），部分实验（跨节点调度、Multi-Attach）会做不了，但不影响主流程。
:::

## 实验 1：把一个服务部署成"生产级"

**目标**：不用现成模板，从零写一份能上生产的 Deployment + Service + PDB。

**步骤**

```bash
kubectl create ns shop

cat > /tmp/web.yaml <<'EOF'
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: shop
spec:
  replicas: 4
  strategy:
    rollingUpdate: {maxSurge: 1, maxUnavailable: 0}
  selector:
    matchLabels: {app: web}
  template:
    metadata:
      labels: {app: web}
    spec:
      terminationGracePeriodSeconds: 45
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
        seccompProfile: {type: RuntimeDefault}
      topologySpreadConstraints:
      - maxSkew: 1
        topologyKey: kubernetes.io/hostname
        whenUnsatisfiable: ScheduleAnyway
        labelSelector:
          matchLabels: {app: web}
      containers:
      - name: web
        image: nginxinc/nginx-unprivileged:1.25
        ports: [{name: http, containerPort: 8080}]
        resources:
          requests: {cpu: 50m, memory: 64Mi}
          limits: {memory: 128Mi}
        startupProbe:
          httpGet: {path: /, port: http}
          failureThreshold: 30
          periodSeconds: 2
        readinessProbe:
          httpGet: {path: /, port: http}
          periodSeconds: 3
        livenessProbe:
          httpGet: {path: /, port: http}
          periodSeconds: 10
          timeoutSeconds: 3
        lifecycle:
          preStop:
            exec: {command: ["sleep","8"]}
        securityContext:
          allowPrivilegeEscalation: false
          capabilities: {drop: ["ALL"]}
---
apiVersion: v1
kind: Service
metadata:
  name: web
  namespace: shop
spec:
  selector: {app: web}
  ports: [{name: http, port: 80, targetPort: http}]
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: web
  namespace: shop
spec:
  minAvailable: 3
  selector:
    matchLabels: {app: web}
EOF

kubectl apply -f /tmp/web.yaml
kubectl -n shop get pod -o wide
```

**验收标准**

```bash
# ① 4 个 Pod 全部 Ready，且分布在多个节点
kubectl -n shop get pod -o wide | grep -c "1/1 *Running"
# → 4

kubectl -n shop get pod -o wide --no-headers | awk '{print $7}' | sort -u | wc -l
# → 至少 2（说明打散了）

# ② QoS 是 Burstable（有 requests，limits 只有内存）
kubectl -n shop get pod -l app=web -o jsonpath='{.items[0].status.qosClass}'
# → Burstable

# ③ 服务能通
kubectl -n shop run t --rm -it --image=busybox -- wget -qO- --timeout=3 http://web
# → 返回 nginx 欢迎页 HTML

# ④ PDB 生效
kubectl -n shop get pdb
# → ALLOWED DISRUPTIONS 应为 1
```

**思考题**

1. 如果把 `maxUnavailable` 改成 1，滚动更新速度会变快还是变慢？为什么？
2. `minAvailable: 3` 时，如果要把 4 个 Pod 全部驱逐（drain 节点），会发生什么？

## 实验 2：验证"零中断发布"

**目标**：用真实压测验证 `preStop` + 优雅退出的效果。

**步骤**

```bash
# ① 起一个持续压测的 Pod（每 50ms 一个请求，记录失败）
kubectl -n shop run load --restart=Never --image=busybox -- sh -c '
  ok=0; fail=0
  for i in $(seq 1 1200); do
    if wget -q -O /dev/null -T 2 http://web 2>/dev/null; then
      ok=$((ok+1))
    else
      fail=$((fail+1))
      echo "FAIL at $i"
    fi
    sleep 0.05
  done
  echo "OK=$ok FAIL=$fail"
'

# ② 等 10 秒，然后在另一个终端触发滚动更新
sleep 10
kubectl -n shop set image deploy/web web=nginxinc/nginx-unprivileged:1.26
kubectl -n shop rollout status deploy/web

# ③ 看压测结果
kubectl -n shop logs load -f
```

**验收标准**

- `FAIL=0`（或极小，比如 1，可能是压测脚本自身的边界）；
- 4 个 Pod 全部换成新版本（`kubectl -n shop get pod` 的 AGE 都很短）。

**对照实验**：把 `preStop` 删掉，重跑一次。你会看到 FAIL 变成 5～20 个。

```bash
kubectl -n shop patch deploy web --type=json \
  -p='[{"op":"remove","path":"/spec/template/spec/containers/0/lifecycle"}]'
# 再跑一次压测 + 发布，对比 FAIL 数量
```

**思考题**

1. 为什么 `preStop` 里要 `sleep 8`？这 8 秒在等什么？
2. 如果应用的优雅退出需要 20 秒，`terminationGracePeriodSeconds` 该设多少？

## 实验 3：调度实验（污点、亲和、PDB、drain）

**目标**：理解 Pod 到底被放到哪，以及 drain 时会发生什么。

**步骤**

```bash
# ① 给一个节点打污点，模拟"专用节点"
NODE=$(kubectl get node -o name | grep worker | head -1 | cut -d/ -f2)
kubectl taint node $NODE dedicated=special:NoSchedule

# ② 部署一个"必须去专用节点"的服务
kubectl create ns sched
kubectl apply -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: {name: special, namespace: sched}
spec:
  replicas: 2
  selector: {matchLabels: {app: special}}
  template:
    metadata: {labels: {app: special}}
    spec:
      tolerations:
      - {key: dedicated, operator: Equal, value: special, effect: NoSchedule}
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
            - matchExpressions:
              - {key: dedicated, operator: In, values: [special]}
      containers:
      - name: c
        image: nginx:1.25
        resources: {requests: {cpu: 50m, memory: 64Mi}}
EOF

kubectl -n sched get pod -o wide
```

**验收标准**

```bash
# ① 所有 Pod 都在打了污点的节点上
kubectl -n sched get pod -o wide --no-headers | awk '{print $7}' | sort -u
# → 只有 $NODE 一个

# ② 故意去掉 nodeAffinity，只留 toleration，观察 Pod 跑到了哪
# （答案：可能跑到任意节点——这就是"容忍不等于绑定"）
```

**接着做 drain 实验**：

```bash
# ③ 给 special 加 PDB
kubectl apply -f - <<'EOF'
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata: {name: special, namespace: sched}
spec:
  minAvailable: 2
  selector: {matchLabels: {app: special}}
EOF

# ④ 尝试 drain 那个节点（会卡住，因为 PDB 保护）
timeout 30 kubectl drain $NODE --ignore-daemonsets --delete-emptydir-data
# → 会报 "Cannot evict pod as it would violate the pod's disruption budget"
```

**验收标准**

- drain 被 PDB 挡住，输出里明确写了 "disruption budget"；
- `kubectl -n sched get pdb` 的 `ALLOWED DISRUPTIONS` 是 0。

**清理**

```bash
kubectl uncordon $NODE
kubectl taint node $NODE dedicated=special:NoSchedule-
```

**思考题**

1. 为什么 drain 会卡住？如果这时候节点真的要下线，你该怎么处理？
2. `minAvailable: 2` 和 `maxUnavailable: 0` 在 2 副本时等价吗？

## 实验 4：网络全链路

**目标**：从 Pod 到 Ingress，把整条链路打通，并验证 NetworkPolicy。

**步骤**

```bash
# ① 装 Ingress Controller（kind 需要 hostPort 映射，前面已配 80/443）
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
helm install ing ingress-nginx/ingress-nginx -n ingress-nginx --create-namespace \
  --set controller.hostPort.enabled=true \
  --set controller.service.type=NodePort
kubectl -n ingress-nginx rollout status deploy/ingress-nginx-controller

# ② 部署两个服务
kubectl create ns net
kubectl -n net create deploy api --image=hashicorp/http-echo --replicas=2 -- \
  -listen=:5678 -text="hello from api"
kubectl -n net expose deploy api --port=80 --target-port=5678

kubectl -n net create deploy web --image=nginx:1.25 --replicas=2
kubectl -n net expose deploy web --port=80

# ③ 建 Ingress
kubectl apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: demo
  namespace: net
spec:
  ingressClassName: nginx
  rules:
  - host: demo.local
    http:
      paths:
      - {path: /api, pathType: Prefix, backend: {service: {name: api, port: {number: 80}}}}
      - {path: /, pathType: Prefix, backend: {service: {name: web, port: {number: 80}}}}
EOF

# ④ 测试
curl -s -H "Host: demo.local" http://localhost/api
curl -s -H "Host: demo.local" http://localhost/ | head -3
```

**验收标准**

```bash
# ① 两条路径都返回正确内容
curl -s -H "Host: demo.local" http://localhost/api
# → hello from api

# ② 加 NetworkPolicy 挡住 api 的入站，观察 503
kubectl apply -n net -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: deny-api}
spec:
  podSelector: {matchLabels: {app: api}}
  policyTypes: ["Ingress"]
EOF

curl -s -o /dev/null -w "%{http_code}\n" -H "Host: demo.local" http://localhost/api
# → 503（Ingress 找不到可用后端，因为 Prometheus 探针也进不去？）
# 注意：kind 的默认 CNI 不支持 NetworkPolicy！
```

::: warn kind 默认不支持 NetworkPolicy
kind 用的是 `kindnet`，**不实现 NetworkPolicy**。你 apply 了策略，apiserver 接受了，但完全不生效。

要验证 NetworkPolicy，需要换成 Calico：

```bash
kubectl apply -f https://raw.githubusercontent.com/projectcalico/calico/v3.28.0/manifests/calico.yaml
# 等 calico-node 全部 Ready
kubectl -n kube-system get pod -l k8s-app=calico-node
```

这也是一个重要的知识点：**NetworkPolicy 需要 CNI 支持**（第 9 章讲过）。
:::

**思考题**

1. Ingress 的 `/api` 和 `/` 两条规则，为什么 `/api` 要写在前面？
2. 如果 api 服务的 `targetPort` 写错了，Ingress 会返回什么？和 NetworkPolicy 挡住时的表现有什么区别？

## 实验 5：有状态服务与存储

**目标**：跑一个 StatefulSet，验证存储的生命周期。

**步骤**

```bash
kubectl create ns state

# ① 部署一个三副本 StatefulSet（用 redis 做例子，不用真配主从）
kubectl apply -n state -f - <<'EOF'
apiVersion: v1
kind: Service
metadata: {name: redis-headless}
spec:
  clusterIP: None
  selector: {app: redis}
  ports: [{port: 6379, name: redis}]
---
apiVersion: apps/v1
kind: StatefulSet
metadata: {name: redis}
spec:
  serviceName: redis-headless
  replicas: 3
  selector: {matchLabels: {app: redis}}
  template:
    metadata: {labels: {app: redis}}
    spec:
      containers:
      - name: redis
        image: redis:7-alpine
        ports: [{containerPort: 6379, name: redis}]
        resources: {requests: {cpu: 50m, memory: 64Mi}}
        volumeMounts:
        - {name: data, mountPath: /data}
  volumeClaimTemplates:
  - metadata: {name: data}
    spec:
      accessModes: ["ReadWriteOnce"]
      resources: {requests: {storage: 1Gi}}
EOF

kubectl -n state get pod,pvc
```

**验收标准**

```bash
# ① 三个 Pod 依次启动（不是并行）
kubectl -n state get pod -w
# 观察：redis-0 Running 且 Ready 后，redis-1 才创建

# ② 每个 Pod 有独立 PVC
kubectl -n state get pvc
# → data-redis-0, data-redis-1, data-redis-2，都是 Bound

# ③ 稳定 DNS
kubectl -n state run t --rm -it --image=busybox -- \
  nslookup redis-0.redis-headless
# → 解析到 redis-0 的 Pod IP

# ④ 写数据，删 Pod，验证数据还在
kubectl -n state exec redis-0 -- redis-cli set mykey hello
kubectl -n state delete pod redis-0
kubectl -n state wait --for=condition=Ready pod/redis-0 --timeout=90s
kubectl -n state exec redis-0 -- redis-cli get mykey
# → "hello"（数据还在，因为 PVC 没删）

# ⑤ 删 StatefulSet，PVC 仍在
kubectl -n state delete sts redis
kubectl -n state get pvc
# → 三个 PVC 都还在（这是刻意设计）
```

**思考题**

1. 第 ④ 步为什么数据还在？如果删的是 Namespace 呢？
2. `volumeClaimTemplates` 分配的 PVC 名字规则是什么？能自己指定吗？

## 实验 6：监控与五个故障演练

**目标**：装 Prometheus，然后制造五种故障，学会看指标定位。

**步骤**

```bash
# ① 装监控
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace
kubectl -n monitoring rollout status deploy/kps-kube-prometheus-stack-operator

# ② 端口转发
kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 9090:9090 &
kubectl -n monitoring port-forward svc/kps-grafana 3000:80 &
```

**五个故障**（每个都做：制造 → 看指标 → 定位）

| # | 故障 | 制造方式 | 关键指标 |
|---|---|---|---|
| 1 | OOM | `--limits=memory=32Mi` + stress | `kube_pod_container_status_terminated_reason{reason="OOMKilled"}` |
| 2 | CPU 节流 | `--limits=cpu=100m` + 压测 | `container_cpu_cfs_throttled_periods_total` |
| 3 | 镜像拉不到 | `image: nginx:not-exist` | `kube_pod_container_status_waiting_reason` |
| 4 | 探针失败 | 错误的 readiness 路径 | `kube_pod_status_ready{condition="false"}` |
| 5 | 节点压力 | 起很多 Pod 占满内存 | `node_memory_MemAvailable_bytes` |

**验收标准**

```bash
# ① 五个故障都能在 Prometheus 里查到
# 在 Prometheus 查询框依次输入：
kube_pod_container_status_terminated_reason{reason="OOMKilled"}
rate(container_cpu_cfs_throttled_periods_total[5m]) / rate(container_cpu_cfs_periods_total[5m])
kube_pod_container_status_waiting_reason{reason="ImagePullBackOff"}
kube_pod_status_ready{condition="false"}
node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes

# ② 在 Grafana 里找到对应的看板
# 左侧菜单 → Dashboards → 搜索 "Kubernetes / Compute Resources"
```

**思考题**

1. 故障 2（CPU 节流）时，`kubectl top` 显示的 CPU 使用率是多少？为什么它看起来"不高"但服务很慢？
2. 故障 3 和故障 4 都会让 Pod 不可用，怎么区分是哪一个？

## 实验 7：Helm + GitOps

**目标**：用 Helm 打包一个应用，用 ArgoCD 自动同步。

**步骤**

```bash
# ① 创建 chart
helm create myapp
# 改 values.yaml：image.repository=nginx, replicaCount=2
# 删掉不需要的模板（ingress、hpa、serviceaccount 可以先留着）

helm lint ./myapp
helm template myapp ./myapp | head -40        # 检查渲染结果
helm install myapp ./myapp -n default

# ② 升级
helm upgrade myapp ./myapp --set replicaCount=4
kubectl get pod -l app.kubernetes.io/name=myapp

# ③ 装 ArgoCD
kubectl create ns argocd
kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml
kubectl -n argocd rollout status deploy/argocd-server

# ④ 用公开示例仓库体验自动同步
kubectl apply -f - <<'EOF'
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata: {name: guestbook, namespace: argocd}
spec:
  project: default
  source:
    repoURL: https://github.com/argoproj/argocd-example-apps.git
    targetRevision: HEAD
    path: guestbook
  destination:
    server: https://kubernetes.default.svc
    namespace: default
  syncPolicy:
    automated: {prune: true, selfHeal: true}
EOF
```

**验收标准**

```bash
# ① helm template 的输出是合法 YAML
helm template myapp ./myapp | kubectl apply --dry-run=server -f -

# ② ArgoCD 同步成功
kubectl -n argocd get application guestbook
# → SYNC STATUS: Synced, HEALTH STATUS: Healthy

# ③ selfHeal 生效
kubectl scale deploy guestbook-ui --replicas=5
sleep 60
kubectl get deploy guestbook-ui
# → 副本数被改回 1（Git 里的值）
```

**思考题**

1. `helm upgrade` 之后，旧的 ReplicaSet 会被删除吗？
2. ArgoCD 的 `prune: true` 在什么情况下会误删资源？

## 实验 8：写一个最小 Operator（可选，需要 Go）

**目标**：理解控制器模式，写出能真正创建资源的 Operator。

**步骤**

```bash
# ① 装 kubebuilder
curl -L -o kubebuilder https://go.kubebuilder.io/dl/latest/$(go env GOOS)/$(go env GOARCH)
chmod +x kubebuilder && sudo mv kubebuilder /usr/local/bin/

# ② 初始化项目
mkdir -p ~/website-operator && cd ~/website-operator
go mod init example.com/website-operator
kubebuilder init --domain example.com --repo example.com/website-operator
kubebuilder create api --group demo --version v1 --kind Website --resource --controller

# ③ 编辑 api/v1/website_types.go，加字段
#    Spec: Image string, Replicas int32
#    Status: ReadyReplicas int32
make generate && make manifests

# ④ 编辑 controllers/website_controller.go 的 Reconcile
#    逻辑：确保一个 Deployment 存在，副本数 = Spec.Replicas

# ⑤ 安装 CRD 并运行
make install
make run        # 前台运行控制器
```

**Reconcile 的核心逻辑**（简化版）：

```go
func (r *WebsiteReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
    var site demoV1.Website
    if err := r.Get(ctx, req.NamespacedName, &site); err != nil {
        return ctrl.Result{}, client.IgnoreNotFound(err)
    }

    // 期望的 Deployment
    desired := &appsv1.Deployment{
        ObjectMeta: metav1.ObjectMeta{Name: site.Name, Namespace: site.Namespace},
        Spec: appsv1.DeploymentSpec{
            Replicas: &site.Spec.Replicas,
            Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": site.Name}},
            Template: corev1.PodTemplateSpec{
                ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"app": site.Name}},
                Spec: corev1.PodSpec{Containers: []corev1.Container{{
                    Name: "web", Image: site.Spec.Image,
                    Ports: []corev1.ContainerPort{{ContainerPort: 80}},
                }}},
            },
        },
    }
    controllerutil.SetControllerReference(&site, desired, r.Scheme)
    // 创建或更新（CreateOrUpdate 是 controller-runtime 提供的幂等操作）
    _, err := controllerutil.CreateOrUpdate(ctx, r.Client, desired, func() error { return nil })
    return ctrl.Result{}, err
}
```

**验收标准**

```bash
# ① 创建 CR，Deployment 自动出现
kubectl apply -f - <<'EOF'
apiVersion: demo.example.com/v1
kind: Website
metadata: {name: blog}
spec: {image: nginx:1.25, replicas: 2}
EOF

kubectl get website blog
kubectl get deploy blog          # 自动创建的
kubectl get pod -l app=blog

# ② 改副本数，Deployment 跟着变
kubectl patch website blog --type=merge -p '{"spec":{"replicas":4}}'
kubectl get deploy blog

# ③ 删 CR，Deployment 也被删（ownerReference 生效）
kubectl delete website blog
kubectl get deploy blog          # NotFound
```

**思考题**

1. 如果不用 `SetControllerReference`，删 CR 后 Deployment 会怎样？
2. `CreateOrUpdate` 和自己写 `Get` + `Create`/`Update` 有什么区别？为什么前者更安全？

## 实验清单回顾

| # | 实验 | 核心能力 | 难度 |
|---|---|---|---|
| 1 | 生产级部署 | 探针、资源、PDB、反亲和 | ⭐⭐ |
| 2 | 零中断发布 | preStop、优雅退出 | ⭐⭐ |
| 3 | 调度实验 | 污点、亲和、drain、PDB | ⭐⭐⭐ |
| 4 | 网络全链路 | Service、Ingress、NetworkPolicy | ⭐⭐⭐ |
| 5 | 有状态存储 | StatefulSet、PVC 生命周期 | ⭐⭐⭐ |
| 6 | 监控排障 | Prometheus、五种故障 | ⭐⭐⭐⭐ |
| 7 | GitOps | Helm、ArgoCD、漂移检测 | ⭐⭐⭐ |
| 8 | Operator | CRD、控制器、ownerReference | ⭐⭐⭐⭐⭐ |

**做完这八个，你已经覆盖了生产环境 80% 的日常操作。** 剩下的 20%（多集群、服务网格、GPU 调度、Windows 节点）属于特定场景，需要时再学。

::: do 清理环境
```bash
kind delete cluster --name lab
# 如果做了实验 4，先删 Ingress 的 LoadBalancer（kind 里没有，但养成习惯）
```
:::

最后一章是速查表，值班时可以当手册翻。
