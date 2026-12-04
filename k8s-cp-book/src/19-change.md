# 第 19 章　控制面变更管理

> 控制面的每一次变更都可能影响全集群。这一章把变更分成“可以随便做”“要走流程”“绝对不能在高峰期做”三类，并给出每类的具体操作规范。

## 19.1 变更的分类

```text
按影响面 × 可逆性 分成四象限：

          │ 可逆 ──────────────── 不可逆
──────────┼────────────────────────────────────
影响 全集群│ ② 走流程            │ ④ 双人复核 + 窗口
          │   apiserver 参数     │   etcd 数据操作
          │   webhook 配置       │   集群升级
          │   证书续期           │   证书重建
──────────┼────────────────────────────────────
影响 单节点│ ① 直接做            │ ③ 走流程
          │   kubelet 调参       │   节点下线
          │   镜像更新           │   drain
          │   cordon            │
```

```text
①②③ 可以做，但要对时间窗口有要求。
④ 必须：双人复核 + 维护窗口 + 回滚方案 + 演练过。
```

## 19.2 日常变更规范

### 变更窗口

```text
按变更等级：

L0（随时可做）
  → 加监控、加告警
  → 看日志、查指标
  → cordon 单个节点

L1（业务低峰期，提前 1 小时通知）
  → 改单个 webhook 的 timeout
  → 调整单个 controller 的并发
  → kubelet 参数微调

L2（固定维护窗口，提前 3 天通知）
  → 加/改/删 webhook
  → 改 apiserver 参数
  → 证书续期（单 master）
  → 加 CRD

L3（周末窗口，提前 1 周通知 + 双人）
  → 集群升级
  → etcd 扩缩容
  → 证书重建
  → 控制面重建

绝对禁止的时间：
  ✗ 大促前 2 周
  ✗ 年终结算期
  ✗ 团队只有 1 人值班时
  ✗ 已经有其他 P1/P2 未解决时
```

### 变更前的三件事

```text
① 记录当前状态（用于对比和回滚）

# 最基本的基线
kubectl get nodes -o wide > /tmp/baseline-nodes.txt
kubectl get pods -A -o wide > /tmp/baseline-pods.txt
kubectl version > /tmp/baseline-version.txt
kubectl get --raw /metrics > /tmp/baseline-metrics.txt
kubectl get cm -n kube-system kubeadm-config -o yaml > /tmp/baseline-kubeadm-config.yaml

# 决策类对象的完整导出（回滚时的依仗）
kubectl get mutatingwebhookconfiguration,validatingwebhookconfiguration \
  -o yaml > /tmp/baseline-webhooks.yaml
kubectl get clusterrole,clusterrolebinding,role,rolebinding -A \
  -o yaml > /tmp/baseline-rbac.yaml
kubectl get flowschema,prioritylevelconfiguration -o yaml > /tmp/baseline-apf.yaml

② 明确"成功"的定义

# 不是"命令执行完了"，而是：
   - 所有节点 Ready
   - 所有 apiserver 副本 ready
   - 无 5xx 错误
   - 能成功创建 Pod 并调度
   - 关键业务指标正常

③ 明确"回滚"的触发条件和步骤

回滚条件（任一触发就回滚）：
   - 5xx 错误率 > 0.1% 持续 5 分钟
   - 节点 NotReady > 10%
   - 关键业务受影响
   - 15 分钟内没达到"成功"定义

回滚步骤（必须写下来，不能临场想）：
   ...

← 这三件事不写下来，等于没做。
```

## 19.3 五类高频变更的具体操作

### 变更一：改 webhook 的 timeout

```bash
# 现状
kubectl get validatingwebhookconfiguration my-webhook \
  -o jsonpath='{.webhooks[0].timeoutSeconds}'
# 10

# 改前：备份
kubectl get validatingwebhookconfiguration my-webhook -o yaml > /tmp/vwc-backup.yaml

# 改
kubectl patch validatingwebhookconfiguration my-webhook --type=json \
  -p='[{"op":"replace","path":"/webhooks/0/timeoutSeconds","value":3}]'

# 验证（关键：不是看 patch 成功，而是看实际效果）
kubectl get validatingwebhookconfiguration my-webhook \
  -o jsonpath='{.webhooks[0].timeoutSeconds}'
# 3

# 效果验证
time kubectl create deployment test-$(date +%s) --image=nginx
# 应该比之前快

kubectl delete deployment -l app=test-xxx

# 回滚（如需）
kubectl replace -f /tmp/vwc-backup.yaml
```

```text
注意：
  webhook 的变更立即生效（不需要重启 apiserver）
  但已建立的 watch 不受影响
  改完要立刻验证创建延迟
```

### 变更二：改 apiserver 参数

```bash
# ⚠️ 这个操作会重启 apiserver，有 10-30 秒不可用

# 1. 先确认是多副本（单 master 要谨慎）
kubectl get pods -n kube-system -l component=kube-apiserver -o wide

# 2. 改 kubeadm-config（持久化，升级时不会丢）
kubectl -n kube-system edit cm kubeadm-config
# 在 data.ClusterConfiguration 的 apiServer.extraArgs 下加：
#   apiServer:
#     extraArgs:
#       max-requests-inflight: "800"

# 3. 逐个 master 修改静态 Pod manifest
# 方法：用 kubeadm 重新生成（推荐）
sudo kubeadm init phase control-plane apiserver --config /tmp/kubeadm-config.yaml

# 或者手动改（更快但容易出错）
sudo vi /etc/kubernetes/manifests/kube-apiserver.yaml
# 等 kubelet 自动重启（约 20 秒）
kubectl get pods -n kube-system -l component=kube-apiserver -w

# 4. 验证
kubectl get --raw /metrics | grep apiserver_current_inflight_requests
# 确认参数生效（max 值变了）

# 5. 每台 master 都做一遍（一次只做一台）
```

```text
关键细节：
  ⚠️ 不能同时改所有 master（会全集群不可用）
  ✓ 一台一台改，每台之间等 1 分钟确认健康
  ⚠️ kubeadm-config ConfigMap 必须同步改，否则下次升级会回退
```

### 变更三：加 webhook

```bash
# ⚠️ 新加 webhook 是最危险的操作，因为它可能阻塞所有创建

# 1. 先在测试集群验证（必须）
# 2. 部署 webhook 服务（至少 2 副本）
# 3. 先用 failurePolicy: Ignore + 只匹配测试 namespace

kubectl apply -f - <<'EOF'
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingWebhookConfiguration
metadata:
  name: my-policy
webhooks:
- name: policy.example.com
  admissionReviewVersions: ["v1"]
  sideEffects: None
  clientConfig:
    service:
      name: my-policy
      namespace: policy-system
      path: /validate
      port: 443
  rules:
  - operations: ["CREATE", "UPDATE"]
    apiGroups: [""]
    apiVersions: ["v1"]
    resources: ["pods"]
  namespaceSelector:
    matchLabels:
      policy-test: "true"      # ← 只匹配测试 namespace
  failurePolicy: Ignore         # ← 先 Ignore
  timeoutSeconds: 3
EOF

# 4. 观察 24 小时，看 metrics
kubectl get --raw /metrics | grep apiserver_admission_webhook_admission_duration_seconds

# 5. 逐步扩大范围
kubectl patch validatingwebhookconfiguration my-policy --type=json \
  -p='[{"op":"replace","path":"/webhooks/0/namespaceSelector","value":{}}]'
# ↑ 空 selector = 匹配所有 namespace（但仍要排除自己的）

# 6. 改 failurePolicy: Fail（如果确实需要）
kubectl patch validatingwebhookconfiguration my-policy --type=json \
  -p='[{"op":"replace","path":"/webhooks/0/failurePolicy","value":"Fail"}]'
```

```text
渐进式上线的四个阶段：
  ① 测试 ns + Ignore + 只 log 不拒
  ② 测试 ns + Fail
  ③ 全量 + Ignore
  ④ 全量 + Fail

每个阶段观察 1-7 天。
跳过任何一个阶段都是赌博。
```

### 变更四：证书续期

```bash
# 多 master（推荐做法，逐台）
# master-1 上：
sudo kubeadm certs renew all
sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.tmp
sleep 20
sudo mv /etc/kubernetes/manifests.tmp /etc/kubernetes/manifests
sleep 30

# 验证这一台健康，然后再做下一台
kubectl get --raw /readyz

# 全部做完后
sudo cp /etc/kubernetes/admin.conf ~/.kube/config
```

```text
注意：
  kubeadm certs renew 在续期时，如果证书还没过期，会直接覆盖
  如果证书已过期，也能续（它只是签新的）
  
  但：如果 CA 已过期，就无法续任何证书
  → 必须重建 CA（要重新加入所有节点）→ 这是"重建集群"级别
```

### 变更五：调整 controller 并发

```bash
# 备份
sudo cp /etc/kubernetes/manifests/kube-controller-manager.yaml /tmp/kcm-backup.yaml

# 改
sudo vi /etc/kubernetes/manifests/kube-controller-manager.yaml
# 找 --concurrent-replicaset-syncs=5，改成 20
# 同时加 --kube-api-qps=100 --kube-api-burst=200

sleep 30
kubectl get pods -n kube-system -l component=kube-controller-manager

# 验证效果
# 造 10 个 Pod，看创建速度有没有变快
for i in $(seq 1 10); do
  kubectl create deployment bench-$i --image=nginx --replicas=1
done
kubectl get pods -l 'app in (bench-1,bench-2,bench-3)' 
kubectl delete deployment bench-1 bench-2 bench-3 bench-4 bench-5 \
                        bench-6 bench-7 bench-8 bench-9 bench-10
```

::: warn 小心踩坑
- **提高 `--concurrent-xxx-syncs` 必须同时提高 `--kube-api-qps`**，否则并发 worker 都在等 QPS 配额，反而更慢。
- **`--kube-api-qps` 太高会打爆 apiserver**。要和 apiserver 的 `--max-requests-inflight` 配合。
- **改完 controller-manager 的 manifest 后，`kubeadm` 升级时会覆盖**。所以必须同时改 `kubeadm-config` 里的 `controllerManager.extraArgs`。
:::

## 19.4 变更审计：让每一次变更都有记录

```yaml
# 框架：所有控制面变更都进一个专门的 log 或者 Git
# 推荐的格式（可以用 Git commit message 模板）
```

```markdown
# 变更记录

**变更编号**：CP-2024-1120-01
**日期**：2024-11-20 14:30
**变更人**：zhangsan
**复核人**：lisi
**等级**：L2
**影响范围**：全集群的 Pod 创建延迟

## 变更内容
把 istio sidecar injector 的 webhook timeoutSeconds 从 10 改为 3。

## 原因
监控显示 Pod 创建延迟 P99 从 0.3s 涨到 8.5s。
定位到 apiserver_admission_webhook_admission_duration_seconds
webhook="istio-sidecar-injector" P99 = 8.2s。

## 变更前状态
- webhook timeoutSeconds: 10
- Pod 创建延迟 P99: 8.5s
- 5xx 错误率: 0.02%

## 执行记录
14:30 备份配置（/tmp/vwc-backup-1120.yaml）
14:32 执行 patch
14:32 验证 timeoutSeconds = 3
14:35 测试创建 3 个 Deployment，延迟分别为 0.4s / 0.3s / 0.5s
14:40 观察 5 分钟，5xx 错误率 0.00%

## 结果
Pod 创建延迟 P99 从 8.5s 降到 0.6s。

## 回滚方案（未触发）
kubectl replace -f /tmp/vwc-backup-1120.yaml

## 后续项
- [ ] 排查 injector 为何要 8 秒（外部 API 调用）
- [ ] 把 8 秒的根因修掉（可去掉外部依赖）
```

## 19.5 变更出问题时的决策树

```text
变更后发现问题
  │
  ├─ 是 P1（全集群不可用）？
  │    ├─ 是 → 立刻回滚，不要试图"修"
  │    │        回滚后有时间慢慢分析
  │    └─ 否 ↓
  │
  ├─ 能在 5 分钟内修复？
  │    ├─ 能 → 修
  │    └─ 不能 → 回滚
  │
  ├─ 影响面在扩大？
  │    ├─ 是 → 立刻回滚
  │    └─ 否 ↓
  │
  └─ 保持观察，设定"如果 X 分钟没好转就回滚"的硬线
```

```text
最重要的一条：
  回滚的决定要在变更开始前就定好（触发条件），
  不能在问题发生时临场判断。
  
  因为发生问题时，人会倾向于"再等等、再试一下"，
  这时候需要的是一份写好的触发条件来约束自己。
```

## 19.6 变更的"不可逆点"

```text
任何变更都有一个"过了这个点就回不去了"的位置。要明确标出来。

示例：K8s 集群升级
  不可逆点：第一个 master 执行完 kubeadm upgrade apply
  → 过了这一点，回滚要恢复 etcd 快照（丢数据）
  → 所以：这一点之前必须做完所有验证

示例：etcd 扩容（3 → 5）
  不可逆点：加入新的第 4、5 个节点
  → 节点加入后很难移除（要逐个 member remove）
  → 所以：加入前确认网络和磁盘

示例：证书重建
  不可逆点：CA 被替换
  → 替换后所有节点必须重新加入
  → 所以：CA 替换要有完整计划

在实际操作中，把不可逆点标在步骤清单上：
  ✅ 1. 备份
  ✅ 2. 验证备份
  ⚠️ 3. 执行 XXX  ← 不可逆点，之后只能靠备份回滚
  ... 4. 验证
```

## 19.7 一个反例：那次没人审核的 webhook 变更

```text
背景：
  一个开发同学为了让自己的服务能注入配置，加了一个 mutating webhook。

他做了什么：
  ① 在 dev namespace 的 Service 上部署了 webhook 服务（单副本）
  ② 创建了 MutatingWebhookConfiguration
     - 没有 namespaceSelector（匹配所有）
     - failurePolicy: Fail（默认）
     - timeoutSeconds: 10（默认）
  ③ 测试了一个 Pod 创建，成功
  ④ 下班

结果：
  第二天凌晨，那个单副本的 webhook 服务因为 OOM 挂掉。
  → 所有 Pod 创建失败
  → 但已有的 Pod 正常（所以业务没立刻挂）
  → 直到早上有一次发布，Pod 起不来
  → 同时 HPA 扩容也失败
  → 早上 9 点才开始排查

更糟的是：
  ① 没人知道有这个 webhook（创建它的人已经休假）
  ② webhook 服务的镜像在私有仓库，仓库也快到期
  ③ 修复花了 40 分钟定位 + 10 分钟修复

教训（四条，都是可执行的规则）：
  ① 所有 AdmissionWebhookConfiguration 必须配 namespaceSelector
  ② 所有 webhook 必须 2 副本 + PDB
  ③ 所有 webhook 必须有人负责（在 annotation 里写 owner）
  ④ 所有 webhook 的 failurePolicy 必须在创建时明确决策
     （不是用默认值）
```

```yaml
# 把这些要求做成"模板"，强制填写
apiVersion: admissionregistration.k8s.io/v1
kind: MutatingWebhookConfiguration
metadata:
  name: my-webhook
  annotations:
    owner: "team-payment@example.com"       # ← 必填
    purpose: "inject payment sidecar"        # ← 必填
    created-by: "CP-2024-1120-02"           # ← 变更单号
spec:
  webhooks:
  - name: inject.example.com
    namespaceSelector:                       # ← 必须有
      matchExpressions:
      - key: kubernetes.io/metadata.name
        operator: NotIn
        values: ["kube-system", "policy-system"]
    failurePolicy: Ignore                    # ← 注入类用 Ignore
    timeoutSeconds: 3                        # ← 不用默认值
```

::: tip 一句话记住
变更管理的核心不是"审批流程"，而是**在变更开始前就把"什么是成功"和"什么时候回滚"写下来**。
写下来的那一刻，你就从"临场反应"变成了"按剧本执行"。
:::

::: note 补充说明
控制面的变更如果想彻底规范化，可以用 GitOps 的思路：把 webhook、RBAC、CRD、APF 这些"集群级配置"放进 Git 仓库，用 ArgoCD/Flux 同步。这样：
① 每次变更都是 PR，有 review 记录
② 手动误改会被自动纠正（self-heal）
③ 集群的当前状态永远可以从 Git 重建
这是从"管理集群"到"管理配置"的思维转变。
:::

::: do 动手试试
```bash
# 1. 对控制面做一次"变更前基线"
mkdir -p /tmp/baseline-$(date +%F)
B=/tmp/baseline-$(date +%F)
kubectl get nodes -o wide > $B/nodes.txt
kubectl get pods -A -o wide > $B/pods.txt
kubectl get mutatingwebhookconfiguration,validatingwebhookconfiguration -o yaml > $B/webhooks.yaml
kubectl get clusterrole,clusterrolebinding -o yaml > $B/rbac.yaml
kubectl get cm -n kube-system kubeadm-config -o yaml > $B/kubeadm-config.yaml
ls -la $B

# 2. 检查所有 webhook 是否符合规范（第 9 章的脚本）
# 重点看：有没有 namespaceSelector，有没有 owner annotation
kubectl get mutatingwebhookconfiguration -o json | jq -r '
  .items[] | "\(.metadata.name)\towner=\(.metadata.annotations.owner // "缺失")\tnsSel=\(if .webhooks[0].namespaceSelector then "有" else "无" end)"'

kubectl get validatingwebhookconfiguration -o json | jq -r '
  .items[] | "\(.metadata.name)\towner=\(.metadata.annotations.owner // "缺失")\tnsSel=\(if .webhooks[0].namespaceSelector then "有" else "无" end)"'

# 3. 写出你的 L1/L2/L3 变更清单（按你自己的集群情况）
```
:::
