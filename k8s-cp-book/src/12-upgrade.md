# 第 12 章　集群升级：1.28 → 1.29 要做的 17 件事

> 升级是控制面运维中唯一“必须做、但做错就是全站事故”的操作。K8s 的版本支持窗口只有 14 个月，一年不升级就意味着失去安全补丁。这一章给出一份可以直接照着执行的清单。

## 12.1 版本规则：必须先搞清楚的三件事

```text
① K8s 只支持跨一个 minor 版本升级
   1.27 → 1.29  ✗ 不允许
   1.27 → 1.28 → 1.29  ✓

② kubelet 版本不能高于 apiserver
   可以低于 apiserver 最多 3 个 minor
   apiserver 1.29 + kubelet 1.26  ✓
   apiserver 1.29 + kubelet 1.30  ✗

③ kubectl 版本可以在 ±1 个 minor 内浮动
```

```bash
# 查当前版本
kubectl version --short
kubectl get nodes -o wide

# 查有没有废弃的 API（升级前必做）
kubectl get --raw /metrics | grep apiserver_requested_deprecated_apis
# apiserver_requested_deprecated_apis{group="extensions",resource="ingresses",removed_release="1.22",version="v1beta1"} 0
```

```text
如果某个 deprecated API 的计数不为 0：
  → 说明还有客户端在用
  → 升级后这个 API 就被移除了，那些客户端会失败
  → 必须先改客户端
```

## 12.2 升级前：17 项检查清单

```text
═══ 一、信息收集（1-4）═══

□ 1. 当前版本与目标版本

  kubectl version --short
  确认：跨了几个 minor（只允许 1 个）

□ 2. 所有组件的版本差异

  kubectl get nodes -o json | jq -r '
    .items[] | "\(.metadata.name)\t\(.status.nodeInfo.kubeletVersion)\t\(.status.nodeInfo.containerRuntimeVersion)\t\(.status.nodeInfo.osImage)"'

  确认：所有节点都能升到目标版本（OS 版本要支持）

□ 3. 废弃 API 的使用情况

  kubectl get --raw /metrics | grep apiserver_requested_deprecated_apis
  # 也可以精确查
  kubectl get --raw /metrics | grep -E 'deprecated_apis.*[1-9]'

  以及静态扫描：
  kubectl get all -A -o yaml | grep -E 'apiVersion: (extensions|batch/v1beta1)' | sort | uniq -c

□ 4. 已装的全部扩展

  kubectl get crd | wc -l
  kubectl get apiservice | awk '$3!="True"'
  kubectl get mutatingwebhookconfiguration,validatingwebhookconfiguration

  确认：每个扩展都支持目标版本（查它们的 release notes）


═══ 二、兼容性确认（5-8）═══

□ 5. Cert-Manager / CNI / CSI 的兼容版本

  CNI（Calico/Cilium/Flannel）
  CSI（云盘、NFS、Ceph）
  Ingress Controller
  Metrics Server
  Prometheus Operator

  逐个查：是否支持目标 K8s 版本

□ 6. 镜像仓库能拉到新版本的组件镜像

  # kubeadm 升级会拉 registry.k8s.io 的镜像
  # 国内环境必须先配好镜像源，否则升级卡在拉镜像
  kubeadm config images list --kubernetes-version=1.29.0

□ 7. 备份已完成且验证过

  □ etcd 快照（第 3 章）
  □ 所有 YAML 导出
    kubectl get all,cm,secret,pvc,ingress -A -o yaml > /backup/all-$(date +%F).yaml
  □ 控制面证书已备份
    sudo cp -r /etc/kubernetes/pki /backup/pki-$(date +%F)
  □ 验证快照可恢复（在测试环境 restore 一次）

□ 8. 回滚方案已确认

  回滚到旧版本需要：
    □ 旧版本的 kubeadm 二进制
    □ 旧版本的组件镜像
    □ etcd 快照（跨 minor 回滚必须恢复 etcd！）
    □ 各节点的旧版本 kubelet 包（dpkg/apt 缓存或者下载好）


═══ 三、环境准备（9-12）═══

□ 9. 维护窗口已定

  时间估算：
    控制面升级   10-20 分钟（单 master）
    控制面升级   30-40 分钟（3 个 master 逐个）
    每个 worker  3-8 分钟（drain + 升级 + uncordon）
    100 个 worker 约 8 小时（并行度 10 的话约 1 小时）

□ 10. 所有节点时间同步

  for n in $(kubectl get nodes -o jsonpath='{.items[*].metadata.name}'); do
    ssh $n "timedatectl | grep 'System clock synchronized'"
  done

□ 11. 磁盘空间

  每个节点至少 10GB 可用（镜像 + 旧版本保留）
  控制面节点至少 20GB

□ 12. 通知相关方 + 暂停所有自动化

  □ 暂停 CI/CD 的部署
  □ 暂停 HPA / CronJob（避免升级期间扩缩容）
  □ 暂停 Operator 的自动升级


═══ 四、测试验证（13-17）═══

□ 13. 在测试集群先升一遍

  必须做。测试集群的配置要和生产一致（CNI、CRD、webhook 都要有）

□ 14. 记录升级前的基线

  kubectl get pods -A -o wide > /tmp/pods-before.txt
  kubectl get nodes > /tmp/nodes-before.txt
  kubectl top nodes > /tmp/top-before.txt
  kubectl get --raw /metrics > /tmp/metrics-before.txt

□ 15. 确认 drain 不会卡住

  kubectl get pdb -A
  确认所有 PDB 都能满足（不只 0/0）

□ 16. 确认关键业务有多副本

  kubectl get deploy -A -o json | jq -r '
    .items[] | select(.spec.replicas == 1) |
    "\(.metadata.namespace)/\(.metadata.name)"'

  单副本的业务，升级期间会中断。要提前告知。

□ 17. 准备好监控大屏

  升级期间盯：
    - kubectl get nodes -w
    - apiserver 的错误率
    - 业务的核心指标
```

## 12.3 升级执行：严格按顺序

```text
顺序（不可颠倒）：

  ① 升级第一个控制面节点（kubeadm upgrade apply）
      ↓
  ② 升级其余控制面节点（kubeadm upgrade node）
      ↓
  ③ 升级 kubelet 与 kubectl（在所有控制面节点上）
      ↓
  ④ 逐个升级 worker 节点
```

### 阶段一：第一个控制面节点

```bash
# 0. 备份
sudo cp -r /etc/kubernetes /backup/k8s-etc-$(date +%F-%H%M)
sudo ETCDCTL_API=3 etcdctl snapshot save /backup/etcd-$(date +%F-%H%M).db \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key

# 1. 升级 kubeadm 二进制（先升这个）
# Ubuntu/Debian
sudo apt-mark unhold kubeadm
sudo apt-get update && sudo apt-get install -y kubeadm=1.29.0-1.1
sudo apt-mark hold kubeadm
kubeadm version   # 确认

# RHEL/CentOS
sudo yum install -y kubeadm-1.29.0-0 --disableexcludes=kubernetes

# 2. 检查可升级的版本
sudo kubeadm upgrade plan
```

```text
输出示例：

[upgrade/config] Making sure the configuration is correct:
[preflight] Running pre-flight checks.
[upgrade] Running cluster health checks
[upgrade/versions] Cluster version:    v1.28.4
[upgrade/versions] kubeadm version:     v1.29.0
[upgrade/versions] Target version:     v1.29.0
[upgrade/versions] Latest version in the v1.28 series: v1.28.11

Components that must be upgraded manually after you have upgraded the control plane with 'kubeadm upgrade apply':
COMPONENT   NODE       CURRENT   TARGET
kubelet     master-1   v1.28.4   v1.29.0
kubelet     master-2   v1.28.4   v1.29.0
kubelet     master-3   v1.28.4   v1.29.0
kubelet     node-1..n  v1.28.4   v1.29.0

Upgrade to the latest stable version of kubeadm:
COMPONENT                 NODE      CURRENT   TARGET
kube-apiserver            master-1  v1.28.4   v1.29.0
kube-controller-manager   master-1  v1.28.4   v1.29.0
kube-scheduler            master-1  v1.28.4   v1.29.0
kube-proxy                master-1  v1.28.4   v1.29.0
etcd                      master-1  3.5.9-0   3.5.10-0

You can now apply the upgrade by executing the following command:
    kubeadm upgrade apply v1.29.0
```

```bash
# 3. 执行升级（只在一个控制面节点上执行 apply）
sudo kubeadm upgrade apply v1.29.0 --yes

# 如果要改 apiserver 的参数（比如弃用某个 flag），用 patch 文件
sudo kubeadm upgrade apply v1.29.0 --patches /etc/kubernetes/patches
```

```text
这一步做了什么：
  ① 检查集群健康
  ② 拉取新版本镜像
  ③ 升级 etcd（如果有新版本）
  ④ 生成新的 apiserver/scheduler/cm 的静态 Pod manifest
  ⑤ 逐个重启静态 Pod（apiserver 会短暂不可用约 10-30 秒）
  ⑥ 更新 kubeadm-config ConfigMap
  ⑦ 更新 kube-proxy DaemonSet
  ⑧ 更新 CoreDNS

耗时：5-15 分钟
```

::: warn 小心踩坑
- **`kubeadm upgrade apply` 期间 apiserver 会短暂不可用**（10-30 秒）。kubelet 会有短暂的 NotReady 上报失败，但不会真的变 NotReady（因为时间够短）。如果多 master，VIP 会自动切到其他副本，影响更小。
- **不要跳版本**。`kubeadm upgrade apply v1.30.0` 从 1.28 会直接报错。
- **国内环境拉不到 `registry.k8s.io` 的镜像会卡住**。提前配好 `--image-repository=registry.aliyuncs.com/google_containers`。
:::

### 阶段二：其余控制面节点

```bash
# 在 master-2、master-3 上
sudo apt-mark unhold kubeadm
sudo apt-get install -y kubeadm=1.29.0-1.1
sudo apt-mark hold kubeadm

# 注意：不用 apply，用 node
sudo kubeadm upgrade node
```

```text
kubeadm upgrade node 与 apply 的区别：
  apply  → 只在第一个节点用，负责升级集群级的资源（kubeadm-config、
           kube-proxy、CoreDNS、etcd）
  node   → 其他控制面节点用，只升级本机的静态 Pod manifest 和证书
```

### 阶段三：kubelet 与 kubectl（控制面节点）

```bash
# 逐台执行
sudo apt-mark unhold kubelet kubectl
sudo apt-get install -y kubelet=1.29.0-1.1 kubectl=1.29.0-1.1
sudo apt-mark hold kubelet kubectl
sudo systemctl daemon-reload
sudo systemctl restart kubelet

kubectl get nodes   # 确认这个节点的 VERSION 变了
```

### 阶段四：worker 节点

```bash
# ── 在控制面：先 cordon + drain ──
kubectl cordon node-1
kubectl drain node-1 --ignore-daemonsets --delete-emptydir-data --timeout=300s

# ── 在 node-1 上：升级 kubeadm ──
sudo apt-mark unhold kubeadm
sudo apt-get install -y kubeadm=1.29.0-1.1
sudo apt-mark hold kubeadm
sudo kubeadm upgrade node     # worker 也执行这个

# ── 在 node-1 上：升级 kubelet ──
sudo apt-mark unhold kubelet kubectl
sudo apt-get install -y kubelet=1.29.0-1.1 kubectl=1.29.0-1.1
sudo apt-mark hold kubelet kubectl
sudo systemctl daemon-reload
sudo systemctl restart kubelet

# ── 在控制面：恢复调度 ──
kubectl uncordon node-1
kubectl get node node-1   # VERSION 应该是新的
```

**并行度**：

```text
100 个节点，逐个升级 = 8 小时
并行 10 个 = 1 小时，但风险高

推荐：
  第一批：1 个节点（验证）
  观察 30 分钟，业务无异常
  第二批：10% 的节点（并行 3-5 个）
  观察 30 分钟
  第三批：剩余全部（并行 10-20 个，按节点的业务重要性排序）

关键：每批之间要观察，不能一口气全升。
```

## 12.4 升级后的必做验证

```bash
# ① 版本一致性
kubectl get nodes -o wide
kubectl version --short

# ② 所有系统组件正常
kubectl get pods -n kube-system
kubectl get apiservice | awk '$3!="True"'    # 应该为空

# ③ 没有新的错误日志
kubectl logs -n kube-system -l component=kube-apiserver --tail=50 | grep -i error
kubectl logs -n kube-system -l component=kube-controller-manager --tail=50 | grep -i error

# ④ CRD/Operator 正常
kubectl get crd | wc -l        # 与升级前对比
kubectl get pods -A | grep -vE 'Running|Completed'

# ⑤ 业务验证
kubectl run test-$(date +%s) --image=nginx --restart=Never
kubectl get pod test-xxx
kubectl delete pod test-xxx

# ⑥ 关键指标对比基线
kubectl top nodes              # 与 /tmp/top-before.txt 对比

# ⑦ 调度正常
kubectl create deployment canary --image=nginx --replicas=2
kubectl get pods -l app=canary -o wide    # 应该在 Running
kubectl delete deployment canary

# ⑧ 自愈正常
kubectl get pods -A -o name | head -1 | xargs kubectl delete
# 观察是否被重建
```

## 12.5 回滚：什么时候能回，怎么回

```text
关键事实：
  K8s 不支持"降级"。kubeadm 没有 downgrade 命令。

唯一的回滚方式：
  ① 恢复 etcd 快照（回到升级前的状态）
  ② 用旧版本的 kubeadm 重新部署控制面

这意味着：回滚 = 丢失升级后的一切变更 + 一段时间的停机
```

```text
什么时候能回滚：
  □ 升级刚开始（控制面还没升级完），且 etcd 刚备份
  → 可以快速回滚（恢复快照 + 重装旧版 kubeadm）

什么时候不能回滚：
  □ 已升级完所有节点，业务跑了几个小时
  → 回滚代价巨大（丢数据）
  → 更应该"往前修"（修兼容性问题）

所以：升级前在测试环境验证，比回滚方案重要得多。
```

```bash
# 如果真的需要回滚（示例）
# ① 停掉所有控制面
sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.bak

# ② 恢复 etcd 快照
sudo ETCDCTL_API=3 etcdctl snapshot restore /backup/etcd-xxx.db \
  --data-dir=/var/lib/etcd-restore \
  --initial-cluster=master-1=https://10.0.0.1:2380,master-2=https://10.0.0.2:2380,master-3=https://10.0.0.3:2380 \
  --initial-advertise-peer-urls=https://10.0.0.1:2380 \
  --name=master-1

# ③ 替换数据目录
sudo mv /var/lib/etcd /var/lib/etcd.bak
sudo mv /var/lib/etcd-restore /var/lib/etcd
sudo chown -R etcd:etcd /var/lib/etcd

# ④ 重装旧版 kubeadm 并恢复 manifest
sudo apt-get install -y kubeadm=1.28.4-1.1
sudo kubeadm init --config /backup/kubeadm-config.yaml --ignore-preflight-errors=all

# ⑤ 恢复 manifest 目录
sudo rm -rf /etc/kubernetes/manifests
sudo mv /etc/kubernetes/manifests.bak /etc/kubernetes/manifests

# ⑥ 重启 kubelet
sudo systemctl restart kubelet
```

## 12.6 五个升级事故的真实原因

```text
① 废弃 API 没清理（占 40%）
   升级后某个 Ingress / CronJob / HPA 突然不工作了
   原因：v1beta1 被移除，但存量的对象还在 etcd 里
   → 表现：kubectl get ingress 返回空，但 Pod 还在
   → 修复：升级前必须清（用 kubectl convert 或者手动改）

② 镜像拉不到（占 20%）
   卡在 "PullImageError registry.k8s.io/..."
   原因：国内网络
   → 修复：--image-repository 指向国内源

③ CNI 不兼容（占 15%）
   节点升级后 Pod 网络不通
   原因：老版本 Calico/Cilium 不兼容新的 K8s API
   → 修复：升级前查 CNI 的兼容矩阵

④ kubelet 配置变更（占 15%）
   某些 kubelet flag 在新版本被移除
   原因：kubelet 从 flag 迁移到 config.yaml 的过程还没做完
   → 表现：kubelet 起不来，节点 NotReady
   → 修复：用 kubeadm config migrate 迁移配置

⑤ 证书过期叠加（占 10%）
   升级时发现证书已过期，upgrade 失败
   → 修复：升级前先 kubeadm certs check-expiration
```

## 12.7 升级节奏建议

```text
不要等到被迫升级。推荐节奏：

  每季度小版本跟进（1.28.4 → 1.28.11）
    → 风险极低，只修 bug 和安全问题
    → 可以自动化（只升级 kubelet 和 patch 版本）

  每 6-9 个月升一个 minor（1.28 → 1.29）
    → 需要完整流程
    → 一定要在测试环境先跑

  永远保持在支持窗口内（最近 3 个 minor）
    → 1.29 发布时，1.26 已经 EOL
    → 用 1.26 就没有安全补丁了
```

```bash
# 查当前版本的支持状态
# https://kubernetes.io/releases/
# 或者用 kubent 检查废弃 API
kubent    # https://github.com/doitintl/kube-no-trouble
```

::: tip 一句话记住
升级的成败不取决于“执行那几条命令”，而取决于**升级前的 17 项检查**。
其中最重要的是三件：**废弃 API 清干净、镜像能拉到、etcd 快照能恢复**。
:::

::: note 补充说明
kubeadm 之外还有几种升级方式：kubespray（Ansible，适合大批量）、Cluster API（声明式，适合多集群管理）、云厂商的托管升级（一键但不可控）。它们的底层逻辑完全一样：先升控制面、再升 kubelet、最后升 worker。理解了这个顺序，用哪个工具都一样。
:::

::: do 动手试试
```bash
# 1. 现在做一次"升级前检查"，不改任何东西
echo "=== 当前版本"
kubectl version --short 2>/dev/null || kubectl version

echo "=== 节点版本分布"
kubectl get nodes -o json | jq -r '
  .items[] | "\(.metadata.name)\t\(.status.nodeInfo.kubeletVersion)"' | sort -k2

echo "=== 废弃 API 使用"
kubectl get --raw /metrics 2>/dev/null | grep apiserver_requested_deprecated_apis | grep -v ' 0$'

echo "=== 证书到期"
sudo kubeadm certs check-expiration 2>/dev/null | head -20

echo "=== 单副本的工作负载"
kubectl get deploy -A -o json | jq -r '
  .items[] | select(.spec.replicas == 1) |
  "\(.metadata.namespace)/\(.metadata.name)"' | head -20

echo "=== 不可用的 APIService"
kubectl get apiservice --no-headers | awk '$3!="True"'

# 2. 看有哪些 API 版本会在下个版本被移除
kubectl api-resources --verbs=list -o wide 2>/dev/null | head -5
# 或者用 kubent
# kubent --context my-cluster
```
:::
