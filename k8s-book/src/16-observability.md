<!-- part: 第五部分 · 可观测与排障 -->

# 第 16 章　可观测性：K8s 里的四类信号

传统运维看一台机器：CPU、内存、磁盘、网络。K8s 里对象是"流动"的——Pod 今天叫 `web-7d4b9-x2k1p`，明天重建就叫 `web-7d4b9-p9m3z`。**用传统的监控方式，你的图表全是断点。**

这一章讲清楚：在 K8s 里该采集什么、从哪采、以及哪些指标真正值得告警。

## 16.1 四类信号，各有各的用途

| 信号 | 回答什么问题 | 保留时间 | 成本 |
|---|---|---|---|
| **Metrics（指标）** | 系统现在健康吗？趋势如何？ | 长（月/年） | 低（聚合后很小） |
| **Logs（日志）** | 具体发生了什么？ | 中（天/周） | 高（量大） |
| **Traces（链路）** | 这个请求慢在哪一段？ | 短（小时/天） | 中 |
| **Events（事件）** | K8s 对这个对象做了什么？ | **极短（默认 1 小时）** | 极低 |

**Events 是最容易被忽略但排障最有用的一类**。`kubectl describe pod` 里那段 Events 就是它。但它默认只保留 1 小时（`--event-ttl`），所以生产上必须外置（第 16.6 节）。

## 16.2 指标：三个来源，缺一不可

K8s 的监控指标来自三个完全不同的地方：

```
① cAdvisor（kubelet 内置）
   → 容器级 CPU/内存/网络/文件系统
   → 指标前缀：container_*

② kube-state-metrics（独立 Deployment）
   → K8s 对象的状态（副本数、重启次数、Pod 阶段）
   → 指标前缀：kube_*

③ node-exporter（DaemonSet）
   → 节点级（CPU、内存、磁盘、网络、文件系统）
   → 指标前缀：node_*
```

**三者不能互相替代**：

- 只有 cAdvisor → 你知道容器用了多少 CPU，但不知道"这个 Deployment 期望几个副本、现在几个 Ready"
- 只有 kube-state-metrics → 你知道"有 3 个 Pod 不 Ready"，但不知道为什么（CPU 打满？OOM？）
- 只有 node-exporter → 你知道节点负载高，但不知道是哪个 Pod 造成的

::: tip 一句话记住
**cAdvisor 看"用了多少"，kube-state-metrics 看"该不该这样"，node-exporter 看"底座撑不撑得住"。**
:::

### 必须装的三个组件

```bash
# ① kube-state-metrics
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm install ksm prometheus-community/kube-state-metrics -n monitoring --create-namespace

# ② node-exporter
helm install ne prometheus-community/prometheus-node-exporter -n monitoring

# ③ metrics-server（给 kubectl top 和 HPA 用，不是给 Prometheus 用）
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
```

::: warn metrics-server 和 Prometheus 是两套东西
`metrics-server` 只提供**当前时刻**的 CPU/内存（给 HPA 和 `kubectl top`），**不存历史**。

Prometheus 存历史，能做趋势和告警。

所以"装了 metrics-server 为什么 Grafana 没数据"——因为它们是两个独立系统。**两个都要装。**
:::

## 16.3 Prometheus 怎么发现 K8s 里的目标

传统监控是"配置一堆 IP"，K8s 里 Pod IP 天天变，必须用**服务发现**。

Prometheus 支持五种 K8s 服务发现：

| 角色 | 发现什么 | 典型用途 |
|---|---|---|
| `pod` | 所有 Pod | 应用自己暴露 `/metrics` |
| `service` | 所有 Service | 通过 Service 抓（有负载均衡） |
| `endpoints` | Service 的后端 Pod | 抓所有后端（推荐） |
| `node` | 所有节点 | node-exporter |
| `ingress` | Ingress 对象 | 黑盒探测 |

最常用的方式是**注解驱动**：Pod 上打注解，Prometheus 自动抓。

```yaml
# 应用的 Pod 模板
metadata:
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "8080"
    prometheus.io/path: "/metrics"
```

对应的 Prometheus 配置：

```yaml
scrape_configs:
- job_name: 'kubernetes-pods'
  kubernetes_sd_configs:
  - role: pod
  relabel_configs:
  # 只抓有注解的
  - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]
    action: keep
    regex: true
  # 用注解里的端口和路径
  - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_port,
                    __address__, __meta_kubernetes_pod_annotation_prometheus_io_port]
    action: replace
    regex: ([^:]+)(?::\d+)?;(\d+)
    replacement: $1:$2
    target_label: __address__
  - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_path]
    action: replace
    target_label: __metrics_path__
    regex: (.+)
  # 把 K8s 元数据变成标签（很重要，否则图表没法按 ns 聚合）
  - source_labels: [__meta_kubernetes_namespace]
    target_label: namespace
  - source_labels: [__meta_kubernetes_pod_name]
    target_label: pod
  - source_labels: [__meta_kubernetes_pod_label_app_kubernetes_io_name]
    target_label: app
```

**最后三行是关键**。不加这些 relabel，你的指标里只有 `instance="10.244.1.5:8080"`，出问题时根本不知道是哪个服务。

### Prometheus Operator：更省事的方式

手写上面那堆配置太痛苦。**Prometheus Operator** 用 CRD 简化：

```yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: web
  namespace: monitoring
spec:
  selector:
    matchLabels: {app: web}
  endpoints:
  - port: metrics
    interval: 30s
    path: /metrics
  namespaceSelector:
    matchNames: ["prod"]
```

Operator 会自动生成 Prometheus 配置并 reload。生产环境建议直接上 `kube-prometheus-stack`：

```bash
helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace \
  --set grafana.adminPassword=admin123
```

它一次性装好 Prometheus + Alertmanager + Grafana + node-exporter + kube-state-metrics + 一套预置的告警规则和看板。

## 16.4 十条真正值得配的告警

告警不是越多越好。**一个团队能承受的告警量大约是每天 3～5 条**。超过就会开始忽略，然后就漏掉真的。

这十条是按"出了会疼"排序的：

```yaml
groups:
- name: k8s-critical
  rules:

  # ① Pod 频繁重启（应用在崩）
  - alert: PodCrashLooping
    expr: increase(kube_pod_container_status_restarts_total[15m]) > 3
    for: 5m
    labels: {severity: warning}
    annotations:
      summary: "Pod {{ $labels.namespace }}/{{ $labels.pod }} 15 分钟内重启了 {{ $value }} 次"

  # ② Pod 一直不 Ready（发布卡住或探针失败）
  - alert: PodNotReady
    expr: |
      sum by (namespace, pod) (kube_pod_status_ready{condition="false"}) > 0
      and on(namespace, pod)
      kube_pod_status_phase{phase="Running"} == 1
    for: 15m
    labels: {severity: warning}

  # ③ 节点 NotReady
  - alert: NodeNotReady
    expr: kube_node_status_condition{condition="Ready",status="true"} == 0
    for: 5m
    labels: {severity: critical}

  # ④ 节点磁盘快满（会导致镜像拉不下来、Pod 被驱逐）
  - alert: NodeDiskPressure
    expr: |
      (node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}) < 0.15
    for: 10m
    labels: {severity: critical}

  # ⑤ 容器内存接近 limit（即将 OOM）
  - alert: ContainerMemoryNearLimit
    expr: |
      (container_memory_working_set_bytes{container!=""} 
       / on(namespace, pod, container) 
       kube_pod_container_resource_limits{resource="memory"}) > 0.9
    for: 10m
    labels: {severity: warning}

  # ⑥ CPU 被节流（延迟毛刺的元凶）
  - alert: ContainerCPUThrottling
    expr: |
      rate(container_cpu_cfs_throttled_periods_total[5m])
      / rate(container_cpu_cfs_periods_total[5m]) > 0.25
    for: 15m
    labels: {severity: warning}

  # ⑦ Deployment 副本不足（发布失败或容量不够）
  - alert: DeploymentReplicasMismatch
    expr: |
      kube_deployment_spec_replicas != kube_deployment_status_replicas_available
    for: 15m
    labels: {severity: warning}

  # ⑧ PVC 快满（写满后应用会挂）
  - alert: PersistentVolumeFillingUp
    expr: |
      kubelet_volume_stats_available_bytes / kubelet_volume_stats_capacity_bytes < 0.1
    for: 15m
    labels: {severity: critical}

  # ⑨ apiserver 错误率高（集群不健康）
  - alert: APIServerErrors
    expr: |
      sum(rate(apiserver_request_total{code=~"5.."}[5m]))
      / sum(rate(apiserver_request_total[5m])) > 0.05
    for: 10m
    labels: {severity: critical}

  # ⑩ etcd 慢（一切问题的根源）
  - alert: EtcdSlowFsync
    expr: histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m])) > 0.5
    for: 10m
    labels: {severity: critical}
    annotations:
      summary: "etcd fsync P99 > 500ms，集群所有写操作都会变慢"
```

::: note 第 ⑩ 条为什么重要
etcd 的 fsync 延迟直接决定了 **apiserver 的写入延迟**。fsync 一旦超过 500ms：
- 所有创建/更新操作变慢；
- kubelet 汇报超时 → 节点变 NotReady；
- 控制器队列积压 → 自愈失效；
- 最终表现为"整个集群卡住"。

**etcd 慢的原因 90% 是磁盘 IO 不够**（用了机械盘、或云盘 IOPS 被打满）。这也是为什么生产环境 etcd 必须用 SSD，且独占磁盘。
:::

## 16.5 日志：K8s 里最难做好的部分

容器的日志有两种：

| 方式 | 实现 | 优点 | 缺点 |
|---|---|---|---|
| **stdout/stderr** | 应用直接打到标准输出 | 简单，`kubectl logs` 直接能看 | 只能按行，无结构 |
| **文件** | 应用写文件 | 灵活 | 要用 sidecar 或 hostPath 采集 |

**推荐一律用 stdout**。理由：

1. `kubectl logs` 开箱可用；
2. 容器日志由 kubelet 写到 `/var/log/pods/<ns>_<pod>_<uid>/<container>/0.log`，可以被节点级 agent 采集；
3. 应用不需要管日志轮转（kubelet 会按 `containerLogMaxSize` 轮转）。

### 三个必须解决的问题

**① 日志丢失（Pod 删了就没了）**
必须外置。方案有三种：

| 方案 | 实现 | 适合 |
|---|---|---|
| 节点级 DaemonSet | fluent-bit / promtail 采集 `/var/log/pods` | **推荐**，成本最低 |
| Sidecar | 每个 Pod 加一个采集容器 | 日志格式特殊、需要隔离 |
| 应用直推 | 应用直接写 Loki/ES | 有改造能力时最好 |

**② 多行日志（Java 堆栈）**
一行异常被拆成 20 行，检索时完全没法看。采集端要配多行合并：

```yaml
# promtail 配置
scrape_configs:
- job_name: kubernetes-pods
  pipeline_stages:
  - multiline:
      firstline: '^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}'   # 以时间开头的才是新行
      max_wait_time: 3s
```

**③ 结构化日志**
让应用输出 JSON：

```json
{"time":"2024-12-03T10:00:00Z","level":"error","msg":"db timeout","trace_id":"abc123","user_id":42}
```

这样 Loki/ES 可以直接按 `level=error`、`trace_id=abc123` 查，比全文检索快一个量级。**这条改造的 ROI 极高**，建议所有新服务强制执行。

### 一个够用的日志栈

```yaml
# Loki + Promtail + Grafana（轻量，和 Prometheus 一套标签体系）
helm install loki grafana/loki-stack -n monitoring \
  --set promtail.enabled=true \
  --set loki.persistence.enabled=true \
  --set loki.persistence.size=100Gi
```

查询示例（LogQL）：

```logql
# 某个服务的错误日志
{namespace="prod", app="web"} |= "ERROR"

# 某个 trace_id 的完整链路
{namespace="prod"} |= "abc123"

# 统计错误率
sum(rate({namespace="prod"} |= "ERROR" [5m])) by (app)
```

**Loki 的优势是不索引日志内容**（只索引标签），所以存储成本比 ES 低一个量级。代价是全文检索慢一些。

## 16.6 Events：最容易被丢掉的金矿

```bash
kubectl get events --sort-by=.lastTimestamp
kubectl get events --field-selector type=Warning
kubectl get events -A --field-selector involvedObject.name=web-xxx
```

**Events 默认只保留 1 小时**，而且存在 etcd 里（会挤占空间）。所以：

```yaml
# 改 apiserver 的参数（不推荐改太大，会压 etcd）
--event-ttl=6h
```

更好的做法是**外置**：

```bash
# 方案一：kubernetes-event-exporter（推荐）
helm install event-exporter bitnami/kubernetes-event-exporter -n monitoring \
  --set config.logLevel=info \
  --set config.receivers[0].elasticsearch.hosts[0]=http://es:9200

# 方案二：events 也进 Loki（用 promtail 的 kubernetes-events 抓取）
```

这样"三天前那个 Pod 为什么被驱逐"就能查到了。

## 16.7 链路追踪：什么时候值得做

分布式追踪解决的是"一个请求跨了 8 个服务，慢在哪一段"。

K8s 里做 tracing 的额外成本：

1. 应用要埋点（OpenTelemetry SDK）；
2. 要传 trace context（HTTP header: `traceparent`）；
3. 要有 Collector（otel-collector）和存储（Jaeger/Tempo）。

**建议的落地顺序**：

```
① 先把 metrics 和日志做好（80% 的问题靠这两个能定位）
② 再给核心链路加 tracing（下单、支付这种跨多服务的）
③ 最后做全链路（成本很高，收益递减）
```

OpenTelemetry Operator 可以**自动注入**（Java/Node/Python 不用改代码）：

```yaml
apiVersion: opentelemetry.io/v1alpha1
kind: Instrumentation
metadata:
  name: auto-instrumentation
  namespace: prod
spec:
  exporter:
    endpoint: http://otel-collector:4317
  propagators: [tracecontext, baggage]
  sampler:
    type: parentbased_traceidratio
    argument: "0.1"          # 采样 10%，降低成本
```

然后在 Pod 上加注解：

```yaml
metadata:
  annotations:
    instrumentation.opentelemetry.io/inject-java: "true"
```

## 16.8 一套能直接用的看板

Grafana 上四块看板按层次分：

**① 集群总览**（给管理者看）
- 节点数、Ready 节点数
- 总 CPU/内存 requests 与实际的比值
- Pod 总数、非 Running 数
- 集群事件里的 Warning 数

**② 节点维度**（给运维看）
- 每个节点的 CPU/内存/磁盘使用率
- 节点上的 Pod 数
- 网络流量
- 磁盘 IOPS 和延迟

**③ 工作负载维度**（给开发者看）
- 每个 Deployment 的副本数、Ready 数
- 重启次数趋势
- CPU/内存使用 vs requests/limits
- P99 延迟（需要应用暴露）

**④ 应用维度**（给 SRE 看）
- RED 指标：Rate、Errors、Duration
- 依赖的下游服务健康度
- 慢请求的 trace

**关键设计原则：所有看板都支持 `namespace` 变量筛选**。这样每个团队能看自己的，不用维护多套。

## 16.9 一个"最小可用"的可观测性栈

如果只能装三样东西，装这三个：

```bash
# ① kube-prometheus-stack（指标 + 告警 + 看板）
helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace

# ② Loki + Promtail（日志）
helm install loki grafana/loki-stack -n monitoring --set promtail.enabled=true

# ③ event-exporter（事件外置）
helm install ee bitnami/kubernetes-event-exporter -n monitoring
```

三个加起来的资源占用约 4 核 8G，能覆盖 90% 的排障需求。

::: do 动手试试
装一套最小监控，并亲手制造一个告警：

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace
kubectl get pod -n monitoring -w    # 等全部 Running

# ① 看 Prometheus 抓到了哪些目标
kubectl port-forward -n monitoring svc/kps-kube-prometheus-stack-prometheus 9090:9090
# 浏览器打开 http://localhost:9090/targets

# ② 查一个关键指标：当前所有 Pod 的 CPU 使用
# 在 Prometheus 的查询框输入：
# sum(rate(container_cpu_usage_seconds_total{container!=""}[5m])) by (namespace)

# ③ 制造 OOM，看告警
kubectl run oom-test --image=polinux/stress --restart=Never \
  --limits=memory=64Mi -- stress --vm 1 --vm-bytes 100M --vm-hang 5
kubectl get pod oom-test -w
# 在 Prometheus 查：kube_pod_container_status_terminated_reason{reason="OOMKilled"}

# ④ 打开 Grafana
kubectl port-forward -n monitoring svc/kps-grafana 3000:80
# admin / prom-operator
# 看 "Kubernetes / Compute Resources / Namespace (Pods)" 这块看板
```

第 ③ 步是最有价值的——**你会看到 `OOMKilled` 在指标里长什么样**，以后告警响了就知道对应什么。
:::

下一章讲排障方法论：拿到一个"服务挂了"的模糊描述，怎么在 10 分钟内定位到根因。
