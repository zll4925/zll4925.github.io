# 第 16 章　控制面监控：21 个指标就够了

> 控制面的监控有个悖论：指标太多（apiserver 自己暴露 2000+ 个），但真正能预警故障的不超过 25 个。这一章把这 21 个指标按“层次”排好，配上阈值和告警规则，可以直接抄。

## 16.1 分层原则

```text
四层，从上到下：

  第一层：用户感知（最先告警）
    → 请求成功率、请求延迟
    → 这一层报警说明问题已经发生了

  第二层：组件健康（能预警）
    → apiserver / etcd / scheduler / controller 的关键指标
    → 这一层报警说明马上要出问题

  第三层：资源与容量（能规划）
    → CPU / 内存 / 磁盘 / db 大小
    → 这一层是趋势判断

  第四层：业务影响（用来定优先级）
    → Pending 的 Pod 数、失败的调度、自愈延迟
```

```text
告警原则：
  第一层 → 必告警，P1
  第二层 → 必告警，P2
  第三层 → 只做看板 + 趋势告警（不要设瞬时告警，会天天响）
  第四层 → 告警但不紧急，P3
```

## 16.2 etcd：7 个必需的

```promql
# ① fsync 延迟（最重要，没有之一）
histogram_quantile(0.99,
  rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))
# 正常 < 10ms，告警 > 25ms，紧急 > 100ms

# ② backend commit 延迟
histogram_quantile(0.99,
  rate(etcd_disk_backend_commit_duration_seconds_bucket[5m]))
# 正常 < 25ms，告警 > 50ms

# ③ db 大小（占 quota 的比例）
etcd_mvcc_db_total_size_in_bytes / etcd_server_quota_backend_bytes
# 正常 < 50%，告警 > 70%，紧急 > 85%
# 到 100% 就完全不可写

# ④ 有没有 leader
max(etcd_server_has_leader)
# = 0 就是集群失去 quorum

# ⑤ leader 变更次数（抖动指标）
increase(etcd_server_leader_changes_seen_total[1h])
# > 3 次/小时说明不稳定

# ⑥ 提案失败（写入失败）
rate(etcd_server_proposals_failed_total[5m])
# > 0 就是问题

# ⑦ 慢请求（apply 慢）
histogram_quantile(0.99,
  rate(etcd_server_slow_apply_total[5m]))
# 或者直接看 etcd_server_slow_apply_total 的增长
rate(etcd_server_slow_apply_total[5m]) > 0
```

```promql
# 补充：raft 相关的两个
# ⑧ proposal pending（堆积的写请求）
etcd_server_proposals_pending
# > 10 说明 etcd 处理不过来了

# ⑨ grpc 请求延迟（从客户端看）
histogram_quantile(0.99,
  rate(grpc_server_handling_seconds_bucket{grpc_method=~"Range|Put|Txn"}[5m]))
```

**etcd 的告警规则**：

```yaml
groups:
- name: etcd
  rules:
  - alert: EtcdFsyncSlow
    expr: |
      histogram_quantile(0.99,
        rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m])) > 0.025
    for: 5m
    labels: { severity: warning }
    annotations:
      summary: "etcd {{ $labels.instance }} WAL fsync P99 {{ $value | humanizeDuration }}"
      description: "超过 25ms，检查磁盘 I/O"

  - alert: EtcdFsyncCritical
    expr: |
      histogram_quantile(0.99,
        rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m])) > 0.1
    for: 2m
    labels: { severity: critical }

  - alert: EtcdDbFull
    expr: etcd_mvcc_db_total_size_in_bytes / etcd_server_quota_backend_bytes > 0.8
    for: 10m
    labels: { severity: critical }
    annotations:
      summary: "etcd db 使用率 {{ $value | humanizePercentage }}"
      description: "达到 100% 后完全不可写，立刻 compact + defrag"

  - alert: EtcdNoLeader
    expr: max(etcd_server_has_leader) == 0
    for: 1m
    labels: { severity: critical }
    annotations:
      summary: "etcd 集群失去 leader"

  - alert: EtcdLeaderChanges
    expr: increase(etcd_server_leader_changes_seen_total[1h]) > 3
    for: 5m
    labels: { severity: warning }
    annotations:
      summary: "etcd leader 1 小时内变更 {{ $value }} 次"

  - alert: EtcdProposalPending
    expr: etcd_server_proposals_pending > 10
    for: 5m
    labels: { severity: warning }

  - alert: EtcdBackendCommitSlow
    expr: |
      histogram_quantile(0.99,
        rate(etcd_disk_backend_commit_duration_seconds_bucket[5m])) > 0.05
    for: 5m
    labels: { severity: warning }
```

## 16.3 apiserver：8 个必需的

```promql
# ① 请求延迟（按 verb）
histogram_quantile(0.99,
  sum by (verb, le) (rate(apiserver_request_duration_seconds_bucket{
    verb!~"WATCH|CONNECT", resource!~"events"
  }[5m])))
# 正常 GET < 500ms，POST < 1s

# ② 5xx 错误率
sum(rate(apiserver_request_total{code=~"5.."}[5m]))
  / sum(rate(apiserver_request_total[5m]))
# > 0.1% 就告警

# ③ 429（被限流）
sum(rate(apiserver_request_total{code="429"}[5m]))
# > 0 就是有客户端被限流了

# ④ inflight 请求（当前正在处理的）
max(apiserver_current_inflight_requests{request_kind="mutating"})
max(apiserver_current_inflight_requests{request_kind="readOnly"})
# 接近 max-requests-inflight 就要注意

# ⑤ LIST 请求量（打爆 etcd 的元凶）
sum(rate(apiserver_request_total{verb="LIST"}[5m]))
# 突然暴涨说明有 controller 在重试

# ⑥ watch 数量
sum(apiserver_longrunning_requests{verb="WATCH"})
# 突然下降 → watch 断了；突然上升 → 有东西在重建 watch

# ⑦ webhook 延迟
histogram_quantile(0.99,
  sum by (webhook, le) (
    rate(apiserver_admission_webhook_admission_duration_seconds_bucket[5m])))
# > 1s 就要查（这直接影响所有创建）

# ⑧ etcd 请求延迟（从 apiserver 视角）
histogram_quantile(0.99,
  sum by (le) (rate(etcd_request_duration_seconds_bucket[5m])))
```

```promql
# 补充：审计事件量（判断是否有异常操作）
sum(rate(apiserver_audit_event_total[5m]))

# 补充：APF 的排队与拒绝
sum(apiserver_flowcontrol_current_inqueue_requests)
sum(rate(apiserver_flowcontrol_rejected_requests_total[5m])) by (priority_level)
```

**apiserver 的告警规则**：

```yaml
- name: apiserver
  rules:
  - alert: ApiserverErrorRateHigh
    expr: |
      sum(rate(apiserver_request_total{code=~"5.."}[5m]))
      / sum(rate(apiserver_request_total[5m])) > 0.001
    for: 5m
    labels: { severity: critical }

  - alert: ApiserverLatencyHigh
    expr: |
      histogram_quantile(0.99,
        sum by (le) (rate(apiserver_request_duration_seconds_bucket{
          verb=~"POST|PUT|PATCH|DELETE"}[5m]))) > 1
    for: 5m
    labels: { severity: warning }

  - alert: ApiserverThrottling
    expr: sum(rate(apiserver_request_total{code="429"}[5m])) > 1
    for: 5m
    labels: { severity: warning }
    annotations:
      summary: "apiserver 在限流（{{ $value }}/s）"

  - alert: ApiserverInflightHigh
    expr: |
      max(apiserver_current_inflight_requests{request_kind="mutating"})
      / on() group_left() 400 > 0.8
    for: 2m
    labels: { severity: warning }

  - alert: AdmissionWebhookSlow
    expr: |
      histogram_quantile(0.99,
        sum by (webhook, le) (
          rate(apiserver_admission_webhook_admission_duration_seconds_bucket[5m]))) > 1
    for: 5m
    labels: { severity: warning }
    annotations:
      summary: "webhook {{ $labels.webhook }} P99 {{ $value }}s"

  - alert: EtcdRequestSlowFromApiserver
    expr: |
      histogram_quantile(0.99,
        sum by (le) (rate(etcd_request_duration_seconds_bucket[5m]))) > 1
    for: 5m
    labels: { severity: warning }
```

## 16.4 scheduler：3 个

```promql
# ① 不可调度的 Pod 数（真正的 Pending）
scheduler_pending_pods{queue="unschedulable"}
# > 0 持续 10 分钟就要查

# ② 调度延迟
histogram_quantile(0.99,
  rate(scheduler_pod_scheduling_attempt_duration_seconds_bucket[5m]))
# > 1s 说明调度慢（插件太多或有异常）

# ③ 调度吞吐（用于容量判断）
sum(rate(scheduler_schedule_attempts_total{result="scheduled"}[5m]))
```

```yaml
- name: scheduler
  rules:
  - alert: PodsUnschedulable
    expr: scheduler_pending_pods{queue="unschedulable"} > 5
    for: 10m
    labels: { severity: warning }
    annotations:
      summary: "{{ $value }} 个 Pod 无法调度"

  - alert: SchedulingLatencyHigh
    expr: |
      histogram_quantile(0.99,
        rate(scheduler_pod_scheduling_attempt_duration_seconds_bucket[5m])) > 1
    for: 10m
    labels: { severity: warning }
```

## 16.5 controller-manager：3 个

```promql
# ① workqueue 深度（最重要，第 8 章讲过）
sum by (name) (workqueue_depth)
# 单个 controller > 100 就要看，> 1000 是问题

# ② workqueue 处理延迟
histogram_quantile(0.99,
  sum by (name, le) (rate(workqueue_work_duration_seconds_bucket[5m])))
# > 1s 说明单个 reconcile 太慢

# ③ 重试次数（失败率）
sum by (name) (rate(workqueue_retries_total[5m]))
# > 0 持续说明在失败重试
```

```yaml
- name: controller
  rules:
  - alert: ControllerQueueBacklog
    expr: sum by (name) (workqueue_depth) > 100
    for: 15m
    labels: { severity: warning }
    annotations:
      summary: "controller {{ $labels.name }} 队列积压 {{ $value }}"

  - alert: ControllerReconcileSlow
    expr: |
      histogram_quantile(0.99,
        sum by (name, le) (rate(workqueue_work_duration_seconds_bucket[5m]))) > 1
    for: 15m
    labels: { severity: warning }

  - alert: ControllerRetries
    expr: sum by (name) (rate(workqueue_retries_total[5m])) > 0.1
    for: 15m
    labels: { severity: warning }
```

## 16.6 证书与节点：3 个

```promql
# ① 证书剩余天数（第 14 章）
(probe_ssl_earliest_cert_expiry - time()) / 86400

# ② NotReady 节点数
sum(kube_node_status_condition{condition="Ready",status="true"} == 0)
# 或者说
count(kube_node_status_condition{condition="Ready",status="false"} == 1)

# ③ 节点压力（磁盘是重点）
sum by (condition) (
  kube_node_status_condition{condition=~"DiskPressure|MemoryPressure|PIDPressure",status="true"} == 1
)
```

```yaml
- name: node
  rules:
  - alert: CertExpiringSoon
    expr: (probe_ssl_earliest_cert_expiry - time()) / 86400 < 30
    for: 1h
    labels: { severity: warning }

  - alert: NodeNotReady
    expr: kube_node_status_condition{condition="Ready",status="true"} == 0
    for: 5m
    labels: { severity: critical }

  - alert: ManyNodesNotReady
    expr: |
      count(kube_node_status_condition{condition="Ready",status="true"} == 0)
      / count(kube_node_info) > 0.3
    for: 2m
    labels: { severity: critical }
    annotations:
      summary: "超过 30% 节点 NotReady，检查控制面"

  - alert: NodeDiskPressure
    expr: kube_node_status_condition{condition="DiskPressure",status="true"} == 1
    for: 5m
    labels: { severity: warning }
```

## 16.7 etcd 监控的部署方式

```yaml
# etcd 的 metrics 在 127.0.0.1:2381（kubeadm 默认）
# Prometheus 要能访问到，两种方式：

# 方式一：用 kube-etcd 的 Service + Endpoints（推荐）
apiVersion: v1
kind: Service
metadata:
  name: etcd-metrics
  namespace: kube-system
  labels: { k8s-app: etcd }
spec:
  clusterIP: None
  ports:
  - name: metrics
    port: 2381
    targetPort: 2381
  selector:
    component: etcd
    tier: control-plane
---
# 需要改 etcd 的启动参数，把 metrics 监听在 0.0.0.0
# --listen-metrics-urls=http://0.0.0.0:2381
# 然后配 NetworkPolicy 只允许 Prometheus 访问

# 方式二：用 node-exporter 的 textfile collector（不推荐，指标不全）
```

```yaml
# Prometheus 抓取配置
- job_name: kubernetes-etcd
  scheme: http
  kubernetes_sd_configs:
  - role: endpoints
    namespaces: { names: [kube-system] }
  relabel_configs:
  - source_labels: [__meta_kubernetes_service_name]
    action: keep
    regex: etcd-metrics
  - source_labels: [__meta_kubernetes_endpoint_address_target_name]
    target_label: instance
```

::: warn 小心踩坑
- **kubeadm 默认的 etcd metrics 只在 127.0.0.1:2381**，Prometheus 抓不到。必须改 `--listen-metrics-urls`。
- **不要用 `https://:2379/metrics`**，那需要客户端证书，配置麻烦；2381 是专门给 metrics 的 http 端口。
- **`--listen-metrics-urls` 暴露在 0.0.0.0 要配 NetworkPolicy**，否则任何人都能看 etcd 指标（有轻微信息泄露风险）。
- **Prometheus 抓 etcd 的间隔不要小于 15 秒**，etcd 的 metrics 端点本身有开销。
:::

## 16.8 一个完整的看板结构

```text
控制面总览（第一屏）
┌─────────────────────────────────────────────────────────────┐
│ API 成功率  99.98%   延迟 P99  120ms   429/s  0             │
│ etcd fsync P99  4.2ms   db  680MB/8GB   leader  master-2     │
│ 节点  200/200 Ready    Pod 4820  Pending 3                   │
│ 证书剩余  342 天                                             │
└─────────────────────────────────────────────────────────────┘

第二屏：etcd 详情
  fsync 延迟时序图（P50/P90/P99）
  db 大小趋势（7 天）
  leader 变更历史
  慢请求计数

第三屏：apiserver 详情
  请求 QPS（按 verb）
  延迟 P99（按 verb）
  错误码分布（4xx/5xx/429）
  inflight 时序
  webhook 耗时排名

第四屏：调度与控制器
  scheduler 队列（三个队列）
  不可调度 Pod 的趋势
  controller workqueue 深度（按 controller）
  重试率

第五屏：节点
  Ready 数量趋势
  DiskPressure / MemoryPressure 分布
  各节点 Disk / inode 使用率
```

## 16.9 用 kubectl 快速检查（不依赖 Prometheus）

```bash
#!/bin/bash
# /usr/local/bin/k8s-health.sh
# 一条命令看清控制面健康

echo "════════ K8s 控制面健康检查 $(date) ════════"
echo ""
echo "── 节点 ──"
kubectl get nodes -o wide --no-headers | awk '{print $1, $2}' | column -t
echo ""
echo "── 控制面组件 ──"
kubectl get pods -n kube-system -l 'tier=control-plane' -o wide --no-headers
echo ""
echo "── 不可用的 APIService ──"
UNAVAIL=$(kubectl get apiservice --no-headers | awk '$3!="True"')
[ -z "$UNAVAIL" ] && echo "全部可用" || echo "$UNAVAIL"
echo ""
echo "── etcd ──"
kubectl -n kube-system exec etcd-$(kubectl get nodes -l node-role.kubernetes.io/control-plane -o name | head -1 | cut -d/ -f2) -- \
  etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status -w table 2>/dev/null
echo ""
echo "── apiserver 关键指标 ──"
kubectl get --raw /metrics 2>/dev/null | grep -E \
  '^(apiserver_current_inflight_requests|apiserver_longrunning_requests|etcd_request_duration_seconds_count)' | head -5
echo ""
echo "── 证书 ──"
kubeadm certs check-expiration 2>/dev/null | head -12 || echo "需要在控制面节点执行"
echo ""
echo "── Pending 的 Pod ──"
kubectl get pods -A --field-selector status.phase=Pending --no-headers | wc -l
echo ""
echo "── 最近 20 条 Warning 事件 ──"
kubectl get events -A --field-selector type=Warning --sort-by=.lastTimestamp 2>/dev/null | tail -20
```

## 16.10 告警分级与响应对应

| 级别 | 指标 | 响应时间 | 动作 |
|---|---|---|---|
| **P1** | etcd 无 leader | 立即 | 按第 3 章灾难恢复 |
| **P1** | etcd db > 90% | 15 分钟 | 立刻 compact + defrag |
| **P1** | apiserver 5xx > 1% | 立即 | 查 etcd + webhook |
| **P1** | 证书已过期 | 立即 | 按第 14 章续期 |
| **P2** | etcd fsync > 100ms | 1 小时 | 查磁盘 I/O |
| **P2** | webhook P99 > 3s | 1 小时 | 查那个 webhook |
| **P2** | 节点 NotReady > 10% | 30 分钟 | 查是不是控制面 |
| **P3** | controller 队列积压 | 1 天 | 调并发 |
| **P3** | 证书 < 30 天 | 1 周 | 排期续期 |
| **P3** | db > 70% | 1 周 | 计划 defrag |

::: tip 一句话记住
控制面监控只需要记住**三个数字 + 三个趋势**：
fsync 延迟（etcd 是否健康）、inflight（apiserver 是否饱和）、workqueue 深度（自愈是否还在）；
证书剩余天数、db 大小、Pending Pod 数。
六个指标覆盖 90% 的控制面故障。
:::

::: note 补充说明
托管 K8s（EKS/ACK/TKE）不暴露 etcd 和 apiserver 的内部指标，但仍能做三件事：① 用自己的 blackbox 探针打 apiserver 的 `/readyz`（能测出可用性和证书）；② 监控 kube-state-metrics（节点、Pod、Deployment 的状态）；③ 监控 Kubernetes API 的延迟（在集群内跑一个探针 Pod 定期 `kubectl get --raw /version`）。这三样加起来能覆盖大部分外部感知的问题。
:::

::: do 动手试试
```bash
# 1. 把上面的 k8s-health.sh 存下来并运行
# 2. 逐项看这些数字
echo "=== 1. inflight（判断 apiserver 是否饱和）"
kubectl get --raw /metrics | grep apiserver_current_inflight_requests

echo "=== 2. 请求延迟 P99"
kubectl get --raw /metrics | grep 'apiserver_request_duration_seconds_bucket{verb="POST"' | tail -3

echo "=== 3. LIST 请求量"
kubectl get --raw /metrics | grep 'apiserver_request_total{verb="LIST"'

echo "=== 4. 429 次数"
kubectl get --raw /metrics | grep 'apiserver_request_total{code="429"'

echo "=== 5. watch 数量"
kubectl get --raw /metrics | grep 'apiserver_longrunning_requests{verb="WATCH"'

# 3. 检查 etcd 的 metrics 端口是否可访问
ss -lntp | grep 2381
# 如果只有 127.0.0.1:2381 → Prometheus 抓不到，要改 --listen-metrics-urls
```
:::
