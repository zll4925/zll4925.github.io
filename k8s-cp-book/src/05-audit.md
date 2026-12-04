# 第 5 章　审计日志：谁在什么时候改了什么

> “这个 Service 的 selector 是谁改的？”——如果没有审计日志，这个问题永远没有答案。审计日志是控制面唯一能回答“过去发生了什么”的证据链，也是出事时唯一能自证清白的东西。

## 5.1 审计的四个级别

```text
None      不记录
Metadata  记录请求的元信息（谁、什么时候、什么资源、返回码），不记录请求体
Request   记录元信息 + 请求体（但不记录响应体）
RequestResponse  记录元信息 + 请求体 + 响应体
```

**选级策略**（默认的 `policy.yaml` 就是这套）：

```yaml
apiVersion: audit.k8s.io/v1
kind: Policy
rules:
  # 1. 所有对 Secret 的操作只记元数据（防止密钥泄露到日志）
  - level: Metadata
    resources:
    - group: ""
      resources: ["secrets", "configmaps"]

  # 2. 涉及权限变更的全部记录请求体（谁给谁提权了）
  - level: Request
    resources:
    - group: "rbac.authorization.k8s.io"
      resources: ["roles", "rolebindings", "clusterroles", "clusterrolebindings"]

  # 3. 系统组件的只读请求不记（量太大，没有价值）
  - level: None
    users: ["system:kube-proxy"]
    verbs: ["watch"]
    resources:
    - group: ""
      resources: ["endpoints", "services"]

  # 4. 高频只读请求降级
  - level: None
    userGroups: ["system:authenticated"]
    nonResourceURLs:
    - "/api*"
    - "/version"
    - "/healthz"
    - "/livez"
    - "/readyz"

  # 5. 存储后端相关的操作记请求体
  - level: Request
    resources:
    - group: ""
      resources: ["pods", "deployments", "statefulsets", "daemonsets"]
    verbs: ["create", "update", "patch", "delete", "deletecollection"]

  # 6. 兜底
  - level: Metadata
    omitStages:
    - RequestReceived
```

::: warn 小心踩坑
- **`level: RequestResponse` 打在 Secret 上，等于把密码写进日志文件**。Secret 永远只记 Metadata。
- **`omitStages: [RequestReceived]` 能省一半磁盘**，因为同一个请求会记两条（收到时和响应时）。
- **审计日志轮转不配置，一天能写满磁盘**。默认单文件无限增长，必须配 `--audit-log-maxsize`。
- **审计日志写磁盘慢会阻塞请求**。审计后端是同步写的，`--audit-log-batch-mode` 没开的时候，磁盘一慢 apiserver 就慢。
:::

## 5.2 关键启动参数

```bash
kube-apiserver \
  --audit-policy-file=/etc/kubernetes/audit/policy.yaml \
  --audit-log-path=/var/log/kubernetes/audit/audit.log \
  --audit-log-maxage=30 \
  --audit-log-maxbackup=10 \
  --audit-log-maxsize=100 \
  --audit-log-format=json \
  --audit-log-batch-buffer-size=10000 \
  --audit-log-batch-max-size=400 \
  --audit-log-batch-max-wait=1s \
  --audit-log-batch-throttle-enable=true \
  --audit-log-batch-throttle-qps=10 \
  --audit-log-batch-throttle-burst=15
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `maxage` | 0（不删） | 保留天数 |
| `maxbackup` | 0（不删） | 保留文件数 |
| `maxsize` | 100 | 单个文件 MB |
| `format` | json | 也可以 `legacy`（纯文本） |
| `batch-buffer-size` | 10000 | 缓冲队列长度 |
| `batch-throttle-qps` | 10 | 盘慢时降速的上限 |

**`batch-throttle` 是救命参数**：磁盘写不过来时，审计会丢弃日志而不是阻塞请求。宁可丢审计，不能阻塞业务。

## 5.3 一条审计记录长什么样

```json
{
  "kind": "Event",
  "apiVersion": "audit.k8s.io/v1",
  "level": "Request",
  "auditID": "8f3c1a2e-4b5d-4f6a-9c1e-2d3b4a5c6d7e",
  "stage": "ResponseComplete",
  "requestURI": "/apis/apps/v1/namespaces/prod/deployments/nginx",
  "verb": "patch",
  "user": {
    "username": "ops-zhang",
    "groups": ["system:authenticated", "dev-team"]
  },
  "sourceIPs": ["10.20.3.45"],
  "userAgent": "kubectl/v1.28.3 (linux/amd64) kubernetes/a8d6ad0",
  "objectRef": {
    "resource": "deployments",
    "namespace": "prod",
    "name": "nginx",
    "apiGroup": "apps",
    "apiVersion": "v1"
  },
  "responseStatus": { "metadata": {}, "code": 200 },
  "requestObject": {
    "spec": {
      "template": {
        "spec": {
          "containers": [{ "name": "nginx", "image": "nginx:1.25.3" }]
        }
      }
    }
  },
  "requestReceivedTimestamp": "2024-11-20T06:12:33.421831Z",
  "stageTimestamp": "2024-11-20T06:12:33.489120Z",
  "annotations": {
    "authorization.k8s.io/decision": "allow",
    "authorization.k8s.io/reason": "RBAC: allowed by ClusterRoleBinding \"dev-edit\""
  }
}
```

**最有用的四个字段**：

```text
user.username          → 谁
sourceIPs              → 从哪来（真实的客户端 IP，能看到 NAT 前的地址）
objectRef              → 改了什么对象
requestObject          → 改成了什么（需要 level=Request 及以上）
annotations            → 为什么允许（RBAC 决策链直接给出来了）
```

## 5.4 五个必查的场景

### 场景一：谁改了 Deployment 镜像

```bash
# 查某天某个 Deployment 的所有 patch 操作
jq -c 'select(
  .objectRef.name=="nginx" and
  .objectRef.resource=="deployments" and
  .verb=="patch"
) | {time: .requestReceivedTimestamp, user: .user.username, image: .requestObject.spec.template.spec.containers[0].image}' \
  audit.log
```

```text
{"time":"2024-11-20T06:12:33Z","user":"ops-zhang","image":"nginx:1.25.3"}
{"time":"2024-11-20T07:44:02Z","user":"system:serviceaccount:ci:deployer","image":"nginx:1.25.4"}
```

### 场景二：谁删了生产 namespace

```bash
jq -c 'select(.verb=="delete" and .objectRef.resource=="namespaces") |
  {t: .requestReceivedTimestamp, u: .user.username, ip: .sourceIPs[0], n: .objectRef.name}' \
  audit.log | grep prod
```

**这个查询是“事后追责”和“发现误操作”的唯一手段。** 建议把它做成日常巡检的一部分。

### 场景三：谁给谁提了权

```bash
# 所有 RoleBinding/ClusterRoleBinding 的创建
jq -c 'select(
  .objectRef.resource=="rolebindings" or .objectRef.resource=="clusterrolebindings"
) | select(.verb=="create") |
{t: .requestReceivedTimestamp, u: .user.username, name: .objectRef.name,
 subject: .requestObject.subjects, role: .requestObject.roleRef.name}' audit.log
```

### 场景四：谁读了 Secret

```text
即使是 Metadata 级别，也能看到"谁在什么时候读了哪个 Secret"。

jq -c 'select(.objectRef.resource=="secrets" and .verb=="get") |
  {t: .requestReceivedTimestamp, u: .user.username, n: .objectRef.name}' audit.log
```

**如果某个 SA 在半夜大量 get Secret，这就是入侵信号。**

### 场景五：401/403 的来源

```bash
jq -c 'select(.responseStatus.code >= 401) |
  {t: .requestReceivedTimestamp, u: .user.username, c: .responseStatus.code,
   uri: .requestURI, ip: .sourceIPs[0]}' audit.log | head -50
```

```text
大量 403 从同一 IP 同一个 user 打过来
→ 要么是权限没配好（正常业务失败）
→ 要么是在探测（攻击者枚举权限）
区分方法：看 objectRef 是否在变化。只打同一个 URI 是配置问题；到处试是探测。
```

## 5.5 审计日志的量有多大

```text
实测数据（一个 200 节点、5000 Pod、30 个 controller 的集群）：

Metadata 级别        约 1.5 万条/分钟    约 300 MB/小时    7 GB/天
Request 级别         约 1.8 万条/分钟    约 1.2 GB/小时    29 GB/天
RequestResponse      约 1.8 万条/分钟    约 3 GB/小时      72 GB/天
```

**所以默认策略是混合的**：大部分 Metadata，关键资源 Request，Secret 只有 Metadata。

```text
一个集群 30 天保留 = 200 GB 左右（混合策略）
如果用 RequestResponse，30 天 = 2 TB
```

::: warn 小心踩坑
- **审计日志不能和生产数据放同一个盘**，写满会拖垮 apiserver，最坏情况是节点磁盘满导致 kubelet 驱逐。
- **`audit.log` 里可能有完整的 Secret 值**（如果策略配错），所以日志本身要当敏感数据管：单独加密、单独访问控制。
- **不要把审计日志直接 `kubectl cp` 出来**，大文件会卡住。
:::

## 5.6 审计后的处理：接入日志系统

```text
audit.log (json lines)
    │
    ├─→ Fluent Bit / Filebeat（每个 master 上一个 DaemonSet）
    │       │
    │       └─→ Kafka → Elasticsearch / ClickHouse / Loki
    │                │
    │                └─→ Grafana / Kibana 查询面板
    │
    └─→ 本地保留 7 天（应急，日志系统挂了还能查）
```

**关键设计**：

```yaml
# 每个 master 节点跑一个采集器，直接读本地文件
# 不用 stdout（审计日志不走容器 stdout）
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: audit-shipper
  namespace: logging
spec:
  selector:
    matchLabels: { app: audit-shipper }
  template:
    metadata:
      labels: { app: audit-shipper }
    spec:
      nodeSelector:
        node-role.kubernetes.io/control-plane: ""
      tolerations:
      - key: node-role.kubernetes.io/control-plane
        effect: NoSchedule
      containers:
      - name: fb
        image: fluent/fluent-bit:2.2
        volumeMounts:
        - name: audit
          mountPath: /var/log/kubernetes/audit
          readOnly: true
        - name: cfg
          mountPath: /fluent-bit/etc
      volumes:
      - name: audit
        hostPath:
          path: /var/log/kubernetes/audit
      - name: cfg
        configMap:
          name: audit-fb-config
```

**重要的采集细节**：

```text
① 轮转的文件要能接上（不要漏掉 audit.log.1）
   fluent-bit 的 tail 插件 default 会从头读新文件，配置时要带通配 audit.log*
② 时间戳用 requestReceivedTimestamp，不要用采集时间
   否则日志系统延迟 30 秒，时序会乱
③ 每条记录打上 cluster 标签（多集群汇聚时必需）
```

## 5.7 三个实用的审计告警

### 告警一：非预期主体操作了敏感资源

```promql
# 过去 5 分钟，非系统账户读取 Secret 的次数
sum by (user) (
  increase(apiserver_audit_event_total{
    objectRef_resource="secrets",
    verb="get",
    user!~"system:.*"
  }[5m])
) > 20
```

### 告警二：exec/attach 进入容器

```text
kubectl exec 是"绕过所有镜像和审计的入口"。
生产环境应该：要么禁止，要么全部告警。

audit 里对应 verb=create，subresource=exec。
```

```promql
sum(increase(apiserver_audit_event_total{
  objectRef_subresource="exec"
}[10m])) by (user, objectRef_namespace)
```

### 告警三：删除操作突增

```promql
sum(increase(apiserver_audit_event_total{verb="delete"}[5m]))
  > 3 * avg_over_time(sum(increase(apiserver_audit_event_total{verb="delete"}[5m]))[1d:5m])
```

```text
删除量是平时的 3 倍，可能就是有人在批量误删。
这个告警救过很多次生产环境。
```

## 5.8 没有审计日志怎么办

很多托管 K8s 的审计日志是收费项或者延迟很久，很多自建集群压根没配。补救方案：

```text
短期（当天能做）：
① 立刻开 Metadata 级审计，成本最低，能回答"谁改了什么"
② 保留 7 天，够查大部分问题

中期：
③ 接入日志平台，做三个告警（exec / Secret / delete 突增）
④ 把 kubectl 的操作也纳入（kubectl 有 --v=6 能看到请求）

长期：
⑤ 所有变更走 GitOps，审计日志退化为"兜底证据"
   —— 真正该查的是 Git 的 commit，不是审计日志
⑥ 生产环境的 Secret 读取走 Vault/外部注入，减少 Secret 在 K8s 里的痕迹
```

::: tip 一句话记住
审计日志的价值不在于“记录”，而在于**让你在事后 3 分钟内回答三个问题**：谁、什么时候、改成了什么。
回答不了这三个问题，等于没有审计。
:::

::: note 补充说明
审计日志有两个后端：`--audit-log-path`（文件）和 `--audit-webhook-config-file`（webhook）。webhook 后端是**同步**的，webhook 挂了会阻塞请求；文件后端是**异步批处理**的，更安全。生产上推荐文件后端 + 采集器，不要直接用 webhook。
:::

::: do 动手试试
```bash
# 1. 看你的集群现在有没有开审计
kubectl -n kube-system get pod kube-apiserver-<node> -o yaml | grep -i audit
# 如果什么都没有 → 没开

# 2. 如果开了，看日志的量
sudo du -sh /var/log/kubernetes/audit/
sudo ls -lh /var/log/kubernetes/audit/

# 3. 找最近 10 条删除操作
sudo jq -c 'select(.verb=="delete") |
  {t: .requestReceivedTimestamp, u: .user.username, r: .objectRef.resource, n: .objectRef.name}' \
  /var/log/kubernetes/audit/audit.log | tail -10

# 4. 找最近谁 exec 进了容器（最需要关注的一类操作）
sudo jq -c 'select(.objectRef.subresource=="exec") |
  {t: .requestReceivedTimestamp, u: .user.username, pod: .objectRef.name}' \
  /var/log/kubernetes/audit/audit.log | tail -20
```
:::
