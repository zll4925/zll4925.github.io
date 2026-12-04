<!-- part: 六、收尾 -->

# 第 20 章　控制面速查表

> 出问题的时候没时间翻书。这一章把所有会用到的命令、参数、阈值压成表格，一页一个主题。

## 20.1 一分钟健康检查（最常用的十条命令）

```bash
# ① 集群整体
kubectl get nodes -o wide

# ② 控制面组件
kubectl get pods -n kube-system -o wide | grep -E 'apiserver|etcd|scheduler|controller'

# ③ 不可用的 APIService
kubectl get apiservice --no-headers | awk '$3!="True"'

# ④ etcd 集群状态
kubectl -n kube-system exec etcd-<master> -- etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status -w table

# ⑤ apiserver 的就绪状态
kubectl get --raw '/readyz?verbose'

# ⑥ inflight 请求
kubectl get --raw /metrics | grep apiserver_current_inflight_requests

# ⑦ 5xx 错误
kubectl get --raw /metrics | grep 'apiserver_request_total{code=~"5'

# ⑧ 队列积压
kubectl get --raw /metrics | grep '^scheduler_pending_pods'

# ⑨ 证书
sudo kubeadm certs check-expiration

# ⑩ 异常 Pod
kubectl get pods -A | grep -vE 'Running|Completed'
```

## 20.2 etcd 速查

```bash
# ═══ 所有命令的前缀 ═══
alias ectl='etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key'
```

| 我要做什么 | 命令 |
|---|---|
| 集群状态 | `ectl endpoint status -w table` |
| 健康检查 | `ectl endpoint health -w table` |
| 成员列表 | `ectl member list -w table` |
| 键总数 | `ectl get / --prefix --keys-only \| wc -l` |
| 谁占了多少键 | `ectl get /registry --prefix --keys-only \| awk -F/ '{print $3"/"$4}' \| sort \| uniq -c \| sort -rn` |
| 看某个对象 | `ectl get /registry/pods/prod/mypod` |
| 强制删除卡住的对象 | `ectl del /registry/pods/prod/mypod` |
| 快照 | `etcdctl snapshot save /backup/x.db` |
| 验快照 | `etcdutl snapshot status /backup/x.db -w table` |
| 恢复快照 | `etcdutl snapshot restore /backup/x.db --data-dir=... --name=... --initial-cluster=...` |
| compact | `ectl compact $(ectl endpoint status -w json \| jq '.[0].Status.header.revision')` |
| defrag | `ectl defrag --cluster` |
| 告警状态 | `ectl alarm list` |
| 清除告警 | `ectl alarm disarm` |
| 加成员 | `ectl member add name --peer-urls=https://ip:2380` |
| 删成员 | `ectl member remove <id>` |

**关键阈值**：

```text
fsync P99          < 10ms  健康   10-25ms  注意   > 25ms  告警   > 100ms 紧急
db / quota         < 50%   健康   50-70%   注意   > 70%   告警   > 85%  紧急
leader changes     0-1/h   健康   > 3/h    查网络
proposals_pending  < 10    健康   > 10     处理不过来
```

## 20.3 apiserver 速查

| 我要做什么 | 命令 |
|---|---|
| 看所有指标 | `kubectl get --raw /metrics` |
| 就绪检查详情 | `kubectl get --raw '/readyz?verbose'` |
| 存活检查 | `curl -k https://<ip>:6443/livez` |
| 当前 inflight | `kubectl get --raw /metrics \| grep current_inflight` |
| 各 verb 的延迟 | `kubectl get --raw /metrics \| grep apiserver_request_duration` |
| 429 次数 | `kubectl get --raw /metrics \| grep 'code="429"'` |
| LIST 请求量 | `kubectl get --raw /metrics \| grep 'verb="LIST"'` |
| watch 数量 | `kubectl get --raw /metrics \| grep longrunning` |
| webhook 耗时 | `kubectl get --raw /metrics \| grep admission_webhook_admission_duration` |
| 废弃 API 使用 | `kubectl get --raw /metrics \| grep requested_deprecated` |
| 审计事件 | `kubectl get --raw /metrics \| grep audit_event_total` |
| APF 排队 | `kubectl get --raw /metrics \| grep flowcontrol_current_inqueue` |

**错误码 → 卡在哪道关**：

```text
401 Unauthorized     → 认证（证书/token 问题）
403 Forbidden        → 授权（RBAC）
400 Bad Request      → 请求体格式
422 Unprocessable    → 字段校验（CRD schema、必填）
409 Conflict         → 版本冲突（乐观锁，重试）
413 Request Entity   → 对象太大（max-request-bytes）
429 Too Many         → 限流（APF / max-in-flight）
500 InternalError    → webhook 失败 / etcd 错误
503 ServiceUnavail   → apiserver 未就绪 / 聚合层失败
504 GatewayTimeout   → etcd 超时
```

## 20.4 参数速查表

### etcd

| 参数 | 默认 | 推荐（500+ 节点） |
|---|---|---|
| `--quota-backend-bytes` | 2 GB | **8 GB** |
| `--auto-compaction-mode` | periodic | periodic |
| `--auto-compaction-retention` | 5m | **1h** |
| `--max-request-bytes` | 1.5 MB | 10 MB |
| `--max-txn-ops` | 128 | 1024 |
| `--heartbeat-interval` | 100ms | 200ms（跨 AZ） |
| `--election-timeout` | 1000ms | 5000ms（跨 AZ） |
| `--log-level` | info | **warn** |
| `--listen-metrics-urls` | 无 | `http://0.0.0.0:2381` |

### apiserver

| 参数 | 默认 | 推荐（500+ 节点） |
|---|---|---|
| `--max-requests-inflight` | 400 | 800 |
| `--max-mutating-requests-inflight` | 200 | 400 |
| `--watch-cache-sizes` | 无 | `pods#N,replicasets#N` |
| `--default-watch-cache-size` | 100 | 2000 |
| `--min-request-timeout` | 1800 | 1800 |
| `--event-ttl` | 1h | 30m |
| `--audit-log-maxsize` | 100 | 100 |
| `--audit-log-maxbackup` | 0 | 10 |
| `--chunk-size` | 500 | 500 |
| `--enable-priority-and-fairness` | true | true |

### controller-manager

| 参数 | 默认 | 推荐 |
|---|---|---|
| `--kube-api-qps` | **20** | 100-300 |
| `--kube-api-burst` | 30 | 200-500 |
| `--concurrent-deployment-syncs` | 5 | 20-30 |
| `--concurrent-replicaset-syncs` | 5 | 20-30 |
| `--concurrent-endpoint-syncs` | 5 | 15-30 |
| `--concurrent-gc-syncs` | 20 | 50 |
| `--terminated-pod-gc-threshold` | 12500 | 5000 |

### kubelet

| 参数 | 默认 | 推荐（大节点） |
|---|---|---|
| `maxPods` | 110 | 150-250 |
| `nodeStatusUpdateFrequency` | 10s | **30s** |
| `nodeStatusReportFrequency` | 5m | 5m |
| `serializeImagePulls` | true | **false** |
| `imageGCHighThresholdPercent` | 85 | 85 |
| `evictionHard.memory.available` | 100Mi | 500Mi |
| `containerLogMaxSize` | 10Mi | 50Mi |
| `--housekeeping-interval` | 10s | 30s（大节点） |
| `--node-monitor-grace-period` | 40s | 40s（**不要改**） |

## 20.5 症状 → 排查路径

| 症状 | 第一步查什么 | 章节 |
|---|---|---|
| **所有变更超时** | etcd 的 fsync 延迟 | 1、16 |
| **读也不通** | apiserver 副本 + LB 健康检查 | 4、11 |
| **所有节点同时 NotReady** | 控制面（不是节点） | 0、11 |
| **Pod 一直 Pending** | `describe pod` 的 Event | 7 |
| **Pod 卡 Terminating** | finalizer + apiserver 可写 | 0、8 |
| **滚动发布卡住** | RS 的 desired/ready 数字 | 8 |
| **该重建的 Pod 没重建** | controller 的 workqueue_depth | 8 |
| **创建 Pod 特别慢** | webhook 的耗时 | 9 |
| **集群突然创建不出资源** | webhook failurePolicy | 9 |
| **kubectl 报 x509** | 证书到期 | 14 |
| **`kubectl logs` 失败** | apiserver-kubelet-client 证书 | 14 |
| **metrics-server 不可用** | `kubectl get apiservice` | 6 |
| **某个 CRD 的对象删不掉** | finalizer | 6 |
| **etcd 报 space exceeded** | db 到 quota 了 | 2、15 |
| **apiserver OOM** | LIST 请求量 | 4 |
| **429 太多** | APF 的 FlowSchema | 15 |
| **`kubectl get -A` 很慢** | chunk-size + watch cache | 4、15 |

## 20.6 文件与路径速查

```text
/etc/kubernetes/
├── manifests/                      # 静态 Pod（apiserver/etcd/scheduler/cm）
│   ├── kube-apiserver.yaml
│   ├── etcd.yaml
│   ├── kube-scheduler.yaml
│   └── kube-controller-manager.yaml
├── pki/                            # 所有证书
│   ├── ca.crt, ca.key              # 集群 CA（10 年，最关键）
│   ├── apiserver.crt, .key         # 1 年
│   ├── apiserver-kubelet-client.crt
│   ├── front-proxy-ca.crt
│   ├── front-proxy-client.crt
│   ├── sa.key, sa.pub              # ServiceAccount 签名密钥
│   └── etcd/
│       ├── ca.crt, ca.key
│       ├── server.crt, .key
│       ├── peer.crt, .key
│       ├── healthcheck-client.crt
│       └── apiserver-etcd-client.crt
├── admin.conf                      # kubectl 用的
├── kubelet.conf                    # kubelet 用的
├── controller-manager.conf
└── scheduler.conf

/var/lib/etcd/                      # etcd 数据（member/wal, member/snap）
/var/lib/kubelet/
├── pki/                            # kubelet 的证书（自动轮换）
├── pods/                           # 每个 Pod 的卷与日志
└── config.yaml                     # kubelet 配置

/var/log/kubernetes/audit/          # 审计日志
/var/log/pods/                      # 容器日志
```

## 20.7 数字速查

```text
etcd quorum：      ⌊N/2⌋ + 1
  N=1→1  N=3→2  N=5→3  N=7→4

节点故障发现时间：
  心跳超时 40s + 驱逐容忍 300s = 约 5.7 分钟
  （改 tolerationSeconds 可以缩短）

证书期限：
  CA            10 年
  控制面证书     1 年（不自动续）
  kubelet 证书   1 年（自动续）

etcd 写入上限：
  单集群约 800 writes/s（NVMe SSD）
  超过要做 events 分离或分片

对象大小上限：
  etcd max-request-bytes  1.5 MB（可调）
  Secret 1 MB
  ConfigMap 1 MB
  CRD 对象 1.5 MB

apiserver 的 LIST 分页：
  chunk-size 默认 500
  大集群建议 500，不要更小（会更多请求）

调度：
  单次调度 0.3ms（简单）到 15ms（复杂亲和）
  吞吐上限约 100-300 Pod/s（受 bind 写入限制）
```

## 20.8 五个必装工具

| 工具 | 用途 | 安装 |
|---|---|---|
| `kubectl-who-can` | 查谁能做什么 | `krew install who-can` |
| `kubent` | 查废弃 API | `brew install kubent` |
| `k9s` | TUI 管理 | `brew install k9s` |
| `etcdhelper` / `etcd-dump-db` | 分析 etcd db | etcd 发布包 |
| `kubectl-tree` | 看对象归属链 | `krew install tree` |

```bash
# kubent 的用法（升级前必跑）
kubent
# 输出：
# >>> 1.22 and 1.25 API removals detected in cluster
# KIND          NAMESPACE  NAME       API_VERSION     REPLACE_WITH
# IngressClass  (cluster)  nginx      extensions/v1beta1 networking.k8s.io/v1
# CronJob       batch      backup     batch/v1beta1  batch/v1
```

## 20.9 三条最容易被忽略的配置

```bash
# ═══ ① etcd quota 从 2GB 调到 8GB ═══
# 这是最危险的默认值：到 2GB 就完全不可写
sudo sed -i 's|--quota-backend-bytes=.*|--quota-backend-bytes=8589934592|' \
  /etc/kubernetes/manifests/etcd.yaml
# 如果没有这行，就加上（注意格式对齐）

# ═══ ② controller-manager 的 kube-api-qps 从 20 调到 100 ═══
sudo sed -i 's|--kube-api-qps=20|--kube-api-qps=100|' \
  /etc/kubernetes/manifests/kube-controller-manager.yaml

# ═══ ③ 所有 webhook 的 timeoutSeconds 从 10 调到 3 ═══
for w in $(kubectl get mutatingwebhookconfiguration -o name); do
  echo "检查 $w"
done
# 逐个 patch，或者用脚本
```

```yaml
# 三条改完后的验证清单
# □ kubectl get --raw /metrics | grep etcd_server_quota_backend_bytes
#   确认是 8589934592
# □ kubectl -n kube-system get pod kube-controller-manager -o yaml | grep kube-api-qps
#   确认是 100
# □ 所有 webhook 的 timeoutSeconds 都是 3
```

::: tip 一句话记住
速查表的价值不在“有”，在“能在 30 秒内找到”。
把这一页存成 `~/k8s-cheatsheet.md`，或者做成一个 shell 函数包，出问题时不用翻书。
:::

::: note 补充说明
如果你用的是托管 K8s，20.2、20.3 里的 etcd 和 apiserver 指标大部分看不到。这时候能用的是：`kubectl get apiservice`、`kubectl get --raw /readyz`、`kubectl get --raw /metrics`（部分指标仍可访问，比如 `apiserver_request_total`），以及云厂商控制台里的控制面监控。第 16 章末尾讲过托管场景的三件套。
:::

::: do 动手试试
```bash
# 把速查表变成可执行的脚本
cat > /usr/local/bin/kcheck <<'SCRIPT'
#!/bin/bash
# K8s 控制面快速检查
echo "═══ 节点 ═══"
kubectl get nodes --no-headers | awk '{printf "%-20s %-12s\n", $1, $2}'

echo ""
echo "═══ 控制面 ═══"
kubectl get pods -n kube-system -o wide --no-headers | \
  grep -E 'apiserver|etcd|scheduler|controller' | \
  awk '{printf "%-50s %-10s %-10s\n", $1, $2, $3}'

echo ""
echo "═══ 不可用 APIService ═══"
kubectl get apiservice --no-headers 2>/dev/null | awk '$3!="True"' || echo "全部可用"

echo ""
echo "═══ 异常 Pod 数 ═══"
kubectl get pods -A --no-headers 2>/dev/null | grep -vcE 'Running|Completed'

echo ""
echo "═══ inflight ═══"
kubectl get --raw /metrics 2>/dev/null | grep apiserver_current_inflight_requests

echo ""
echo "═══ Pending Pod ═══"
kubectl get pods -A --field-selector status.phase=Pending --no-headers 2>/dev/null | wc -l
SCRIPT
chmod +x /usr/local/bin/kcheck
kcheck
```
:::
