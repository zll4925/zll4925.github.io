# 第 17 章　控制面的 SLO 与容量规划

> 控制面没有 SLO 的时候，容量规划就是猜。有了 SLO，才能回答“我们还能加多少节点”“要不要提前扩容”“这个变更会不会突破预算”这三个问题。

## 17.1 先定义“控制面可用”是什么

```text
控制面不可用的三种定义：

① 严格定义（业务视角）
   kubectl apply 成功 + 调度完成 + Pod 起来
   → 这个包含了 kubelet 和业务本身的失败，噪声大

② 中等定义（推荐）
   apiserver 的写请求成功率 > 99.9%，且 P99 延迟 < 1s
   → 这是控制面的核心能力

③ 宽松定义
   apiserver 进程活着（/livez 返回 200）
   → 太宽松，etcd 挂了它也是 200
```

**推荐用中等定义**，配三个 SLI：

```yaml
SLI-1 可用性（可用性 SLI）
  定义：（总写请求数 - 5xx - 超时）/ 总写请求数
  口径：verb in (POST, PUT, PATCH, DELETE)
  排除：events 资源（量太大且不影响业务）
  目标：99.9% / 30 天

SLI-2 延迟（性能 SLI）
  定义：写请求的 P99 延迟
  目标：< 1000ms（99% 的时间）
  
SLI-3 调度（功能 SLI）
  定义：Pod 从创建到调度成功的时间 P99
  目标：< 5s
```

```promql
# SLI-1 的 PromQL
sum(rate(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE",code!~"5.."}[5m]))
/
sum(rate(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE"}[5m]))

# 或者更精确（排除 events）
sum(rate(apiserver_request_total{
  verb=~"POST|PUT|PATCH|DELETE", resource!="events", code!~"5.."}[5m]))
/
sum(rate(apiserver_request_total{
  verb=~"POST|PUT|PATCH|DELETE", resource!="events"}[5m]))

# SLI-2
histogram_quantile(0.99,
  sum by (le) (rate(apiserver_request_duration_seconds_bucket{
    verb=~"POST|PUT|PATCH|DELETE"}[5m])))

# SLI-3
histogram_quantile(0.99,
  rate(scheduler_pod_scheduling_attempt_duration_seconds_bucket[5m]))
```

## 17.2 错误预算：把“运维自由”量化

```text
SLO 99.9% / 30 天
→ 错误预算 = 0.1% × 30 天 = 43 分 12 秒

也可以用"请求数"算：
  总写请求数 × 0.1% = 允许失败的请求数

这个预算怎么用：
  ① 每次变更（升级、加组件、改配置）都消耗预算
  ② 预算用完 → 冻结变更，全力做稳定性
  ③ 预算剩余很多 → 可以激进一些（做实验、升级）

这是把"要不要冒险"从感觉变成数字的唯一方法。
```

```promql
# 剩余预算（以 30 天为窗口）
1 - (
  sum(increase(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE",code=~"5.."}[30d]))
  /
  sum(increase(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE"}[30d]))
) / (1 - 0.999)

# 燃烧率（burn rate）：当前消耗速度是预算的几倍
# 1 倍 = 刚好用完；14.4 倍 = 2 天用完（快速告警）
```

**燃烧率告警**（业界标准）：

```yaml
- name: slo-burn
  rules:
  # 快速燃烧：1 小时窗口，燃烧率 > 14.4 → 2 天内耗尽预算
  - alert: ControlPlaneFastBurn
    expr: |
      (
        sum(rate(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE",code=~"5.."}[1h]))
        / sum(rate(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE"}[1h]))
      ) > (14.4 * 0.001)
    for: 2m
    labels: { severity: critical, page: "true" }
    annotations:
      summary: "控制面 1 小时内错误率 {{ $value | humanizePercentage }}（燃烧率 > 14.4x）"

  # 慢速燃烧：6 小时窗口，燃烧率 > 6 → 5 天内耗尽
  - alert: ControlPlaneSlowBurn
    expr: |
      (
        sum(rate(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE",code=~"5.."}[6h]))
        / sum(rate(apiserver_request_total{verb=~"POST|PUT|PATCH|DELETE"}[6h]))
      ) > (6 * 0.001)
    for: 30m
    labels: { severity: warning }
```

```text
为什么用燃烧率而不是"错误率 > 阈值"：
  直接设"错误率 > 1% 告警"：
    → 一次 5 分钟的 2% 错误率会告警，但它只消耗了 2% × 43分钟 ≈ 52 秒预算
    → 这是虚警
  用燃烧率：
    → 只看"这个速度持续下去会耗尽预算吗"
    → 噪声少得多
```

## 17.3 容量模型

```text
控制面容量的核心约束是 etcd 的写入能力。

etcd 单节点在 NVMe SSD 上的写入能力上限：
  ~ 500-1000 writes/s（小对象，batch 后）
  ~ 300-500 writes/s（真实混合负载）

集群的 etcd 写入来源（按节点数 N）：

  Lease 更新：N / 10s         （每个节点 10 秒一次）
  Node status：N / 30s        （如果调了 nodeStatusUpdateFrequency=30s）
  Pod status：P / 60s         （P 是 Pod 数，默认 1 分钟一次）
  Event：~ P / 100            （波动极大）
  controller 的 status 更新：CRD 数 × operator 频率
```

**算例：1000 节点 / 20000 Pod**

```text
Lease 更新：  1000 / 10      = 100/s
Node status： 1000 / 30      =  33/s
Pod status：  20000 / 60     = 333/s   ← 最大项
Event：       20000 / 100    = 200/s
其他：                        ≈ 50/s
────────────────────────────────────
总计：                        ≈ 716/s

etcd 单集群上限约 800 writes/s（留 20% 余量）
→ 已经到瓶颈了
```

**这就是为什么 Pod status 上报频率很重要**：

```bash
# kubelet 的 Pod status 上报频率
# 默认是"有变化就上报"，但还有个兜底周期
# 在 kubelet 里没法直接配，但可以通过以下方式降低：
#   ① 减少 Pod 数量（提高单节点密度没有用，总数不变）
#   ② 减少 status 的变化频率（比如 readinessProbe 的周期调大）
#   ③ 把 Pod status 拆到独立 etcd（不支持）
```

**结论性的容量表**：

| 节点 | Pod | etcd 写入/s | etcd 节点数 | etcd 规格 |
|---|---|---|---|---|
| 100 | 2000 | ~80 | 3 | 4C/8G/100G SSD |
| 500 | 10000 | ~350 | 3 | 8C/16G/200G NVMe |
| 1000 | 20000 | ~700 | 3 | 16C/32G/400G NVMe |
| 2000 | 40000 | ~1400 | 5 | 16C/64G/500G NVMe |
| 5000 | 150000 | ~4000 | 5-7 | 32C/128G/1T NVMe + events 分离 |

## 17.4 三个必须监控的容量水位

```promql
# ① etcd db 水位（决定多久后爆）
etcd_mvcc_db_total_size_in_bytes / etcd_server_quota_backend_bytes

# ② apiserver 的 inflight 水位
max(apiserver_current_inflight_requests) / 800

# ③ etcd 的写入水位（最关键的容量指标）
sum(rate(etcd_server_proposals_applied_total[5m]))
# 除以 800（上限）就是水位
```

```text
三者的关系：
  etcd db 水位 → 长期（几个月）→ 决定要不要扩容或清理
  inflight 水位 → 中期（几天）  → 决定要不要加 apiserver 副本
  写入水位 → 短期（小时级）     → 决定要不要加 etcd 节点（很难）

因为 etcd 加节点是"重"操作（要扩集群），所以要在写入水位 60% 时就开始规划。
到了 85% 就非常紧张了。
```

## 17.5 扩容决策树

```text
控制面变慢了
  │
  ├─ etcd 的 fsync 慢？
  │    ├─ 是 → 换 SSD / 减少磁盘竞争（这不是扩容能解决的）
  │    └─ 否 ↓
  │
  ├─ etcd 的 db 接近 quota？
  │    ├─ 是 → compact + defrag（第 2 章），还不够就调大 quota
  │    └─ 否 ↓
  │
  ├─ etcd 的写入 QPS 接近上限？
  │    ├─ 是 →
  │    │   ① 先把 events 拆出去（最容易，收益 30-40%）
  │    │   ② 再调大 nodeStatusUpdateFrequency（收益 5-10%）
  │    │   ③ 再考虑 etcd 加节点 3→5（收益 0，只是提高容错）
  │    │   ④ 最后才考虑分片
  │    └─ 否 ↓
  │
  ├─ apiserver 的 inflight 满了？
  │    ├─ 是 → 加 apiserver 副本（最便宜）
  │    └─ 否 ↓
  │
  └─ 某个组件的队列积压？
       ├─ 是 → 调那个组件的并发（第 8 章）
       └─ 否 → 查 webhook / 网络 / 客户端
```

```text
重要认知：
  etcd 加节点（3 → 5）不会提高写入吞吐！
  Raft 每次写还是要多数派确认，节点越多越慢（抽到慢节点的概率更高）
  5 节点是为了"能挂 2 个"，不是为了性能

  提高 etcd 写入吞吐的唯一方法：
  ① 减少写入量（分离 events、调大上报周期、减少 CRD status 更新）
  ② 更快的磁盘
  ③ 分片（多集群）
```

## 17.6 一个容量规划的实例

```text
场景：
  当前 300 节点 / 8000 Pod
  未来 12 个月计划扩展到 800 节点 / 25000 Pod
  当前 etcd：3 节点，8C/16G/200G NVMe，db 1.2GB
  当前写入：约 260 writes/s

问题：现有控制面能撑住吗？

分析：
  按 25000 Pod 估算写入：
    Lease：      800/10    = 80
    Node status：800/30    = 27
    Pod status： 25000/60  = 417
    Event：      25000/100 = 250
    其他：                  = 60
    ─────────────────────────────
    总计：                  = 834 writes/s

  → 超过 800 的单集群上限
  → 必须做优化

优化方案（按性价比排序）：
  ① events 分离到独立 etcd
     834 - 250 = 584/s  ✓ 解决问题
     成本：3 台小规格 etcd（4C/8G/100G）
     工作量：1-2 天（要重新部署 etcd 集群）

  ② nodeStatusUpdateFrequency 30s → 60s
     584 - 13 = 571/s（收益小）

  ③ 提高单节点 Pod 密度（250 → 300）
     减少节点数到 700，Lease/Node status 进一步下降
     但故障半径变大

  ④ db 大小估算：
     1.2GB × (25000/8000) ≈ 3.75GB
     → 8GB quota 够，但要设 compaction + 定期 defrag

结论：
  做 ① 就够，② 可选。
  不需要扩 etcd 节点数（3 节点够用），但要把 quota 从 2GB 调到 8GB。
```

## 17.7 变更的风险预算

```text
把变更按"消耗多少错误预算"分类：

低风险（预算消耗 < 5%）
  → 调整 kubelet 参数
  → 加监控
  → 更新 ConfigMap

中风险（5-20%）
  → 加/改 webhook
  → 改 controller 并发
  → 加 CRD

高风险（> 20%）
  → 升级 K8s 版本
  → etcd 扩容或迁移
  → 换 CNI
  → 改 apiserver 参数

规则：
  错误预算剩余 < 30% 时，禁止高风险变更
  错误预算剩余 < 10% 时，只允许"修复性"变更
```

## 17.8 控制面的“容量测试”

```bash
# 用 kubemark 或者 clusterloader2 压测（官方工具）
# 简单版：用 kubectl 批量创建资源测吞吐

cat > /tmp/loadtest.sh <<'EOF'
#!/bin/bash
# 测 apiserver 的创建吞吐
N=${1:-100}
START=$(date +%s)

for i in $(seq 1 $N); do
  kubectl create configmap loadtest-$i --from-literal=k=v > /dev/null 2>&1 &
  if [ $((i % 20)) -eq 0 ]; then wait; fi
done
wait

END=$(date +%s)
DURATION=$((END - START))
echo "创建 $N 个 ConfigMap 耗时 ${DURATION}s，吞吐 $((N / (DURATION == 0 ? 1 : DURATION))) /s"

# 清理
kubectl delete configmap -l '!k8s-app' --field-selector metadata.name!=kube-root-ca.crt 2>/dev/null
for i in $(seq 1 $N); do kubectl delete configmap loadtest-$i --wait=false > /dev/null 2>&1; done
EOF
chmod +x /tmp/loadtest.sh
/tmp/loadtest.sh 100
```

```text
如何解读：
  100 个 ConfigMap 在 5 秒内创建完 → 20/s，健康
  100 个 ConfigMap 在 50 秒内创建完 → 2/s，有问题
  
用这个测出来的数字，对比你的 etcd 写入上限：
  如果创建速度明显低于预期，说明有瓶颈（webhook、限流、etcd）
```

::: tip 一句话记住
控制面容量规划的**唯一硬约束是 etcd 的写入 QPS**（约 800/s 单集群）。
所有扩容讨论最后都归结为一句话：**能不能减少 etcd 的写入量**。
减少写入量的三个杠杆：events 分离、调大上报周期、减少 CRD status 更新。
:::

::: note 补充说明
Pod status 上报是 etcd 写入的最大单一来源，但它是"必要"的（否则 Endpoints 不更新）。有一个优化方向是"减少 status 的变化频率"：把 readinessProbe 的 `periodSeconds` 从 5 调到 10，能减少约一半的 status 变化。代价是故障检测变慢。这个取舍要在业务侧决定。
:::

::: do 动手试试
```bash
# 1. 算你当前的 etcd 写入 QPS
PODS=$(kubectl get pods -A --no-headers | wc -l)
NODES=$(kubectl get nodes --no-headers | wc -l)
echo "节点: $NODES  Pod: $PODS"
echo "估算写入 QPS: $((NODES/10 + NODES/30 + PODS/60 + PODS/100))"

# 2. 看实际值（对比估算）
kubectl -n kube-system exec etcd-<master> -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status -w json | jq '.[0].Status'

# 3. 计算 etcd 的 db 水位
# 从 endpoint status 的 dbSize 和启动参数的 quota 算

# 4. 计算当前 SLO
kubectl get --raw /metrics | grep 'apiserver_request_total{verb="POST"' | head -3

# 5. 跑一次轻量负载测试（在测试集群！）
# /tmp/loadtest.sh 50
```
:::
