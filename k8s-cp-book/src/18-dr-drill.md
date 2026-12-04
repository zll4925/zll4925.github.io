# 第 18 章　控制面灾难恢复演练

> 备份没做过恢复验证，等于没有备份。这一章不讲“怎么备份”（第 3 章讲过了），而是讲**怎么把恢复变成一件做过 10 次、有肌肉记忆的事**。

## 18.1 灾难的五个等级

| 等级 | 场景 | RTO 目标 | 恢复方式 |
|---|---|---|---|
| L1 | 单个 Pod/Deployment 出错 | 分钟 | `kubectl delete` 让它重建 |
| L2 | 单个 master 宕机 | 10 分钟 | 修复节点 / 重建 master |
| L3 | etcd 集群失去 quorum（挂 2/3） | 30-60 分钟 | 单节点恢复（`--force-new-cluster`）或快照恢复 |
| L4 | etcd 数据损坏 / 全丢 | 1-2 小时 | 快照恢复（第 3 章） |
| L5 | 整个控制面被毁（机房故障、误删 VPC） | 2-4 小时 | 重建控制面 + 快照恢复 |

```text
大部分团队只准备了 L4 的方案（快照恢复），
但实际最常发生的是 L1-L3。

L3 的关键：知道 --force-new-cluster 怎么用、什么时候能用。
L5 的关键：有一套"从零重建"的脚本，不依赖任何现存的东西。
```

## 18.2 快照恢复的完整流程（L4）

```bash
# ══════════ 准备：确认快照可用 ══════════
etcdutl snapshot status /backup/etcd-20241120.db -w table
```

```text
+----------+----------+------------+------------+
|   HASH   | REVISION | TOTAL KEYS | TOTAL SIZE |
+----------+----------+------------+------------+
| 8f3c1a2e |  1234567 |      28451 |     680 MB |
+----------+----------+------------+------------+
```

```bash
# ══════════ 步骤 1：停止所有控制面 ══════════
# 在所有 master 上
sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.stopped
# 等 30 秒，确认容器都停了
sudo crictl ps | grep -E 'etcd|kube-apiserver'

# ══════════ 步骤 2：在【每个】master 上恢复 ══════════
# 注意：每个 master 都要用一个独立的 data-dir，且 name/initial-cluster 不同

# master-1
sudo rm -rf /var/lib/etcd-restore
sudo ETCDCTL_API=3 etcdutl snapshot restore /backup/etcd-20241120.db \
  --data-dir=/var/lib/etcd-restore \
  --name=master-1 \
  --initial-cluster=master-1=https://10.0.0.1:2380,master-2=https://10.0.0.2:2380,master-3=https://10.0.0.3:2380 \
  --initial-cluster-token=etcd-cluster-restore \
  --initial-advertise-peer-urls=https://10.0.0.1:2380

# master-2
sudo rm -rf /var/lib/etcd-restore
sudo ETCDCTL_API=3 etcdutl snapshot restore /backup/etcd-20241120.db \
  --data-dir=/var/lib/etcd-restore \
  --name=master-2 \
  --initial-cluster=master-1=https://10.0.0.1:2380,master-2=https://10.0.0.2:2380,master-3=https://10.0.0.3:2380 \
  --initial-cluster-token=etcd-cluster-restore \
  --initial-advertise-peer-urls=https://10.0.0.2:2380

# master-3 同理

# ══════════ 步骤 3：替换数据目录 ══════════
sudo systemctl stop kubelet           # 防止 kubelet 重启 etcd
sudo mv /var/lib/etcd /var/lib/etcd.broken
sudo mv /var/lib/etcd-restore /var/lib/etcd
sudo chown -R etcd:etcd /var/lib/etcd
sudo chmod 700 /var/lib/etcd

# ══════════ 步骤 4：恢复 manifest ══════════
sudo mv /etc/kubernetes/manifests.stopped /etc/kubernetes/manifests
sudo systemctl start kubelet

# ══════════ 步骤 5：验证 ══════════
sleep 30
sudo crictl ps | grep etcd            # 应该 3 个（每个 master）
kubectl get nodes                     # 应该能看到所有节点
kubectl get pods -A | head -20
kubectl get --raw /readyz?verbose
```

::: warn 小心踩坑
- **`etcdctl snapshot restore` 在 3.5 之后被 `etcdutl snapshot restore` 取代**。3.5 里两者都在，但 `etcdctl` 的版本会警告。3.6 之后 `etcdctl` 的 restore 被移除。
- **`--initial-cluster-token` 必须所有节点一致**，且要和原来的不同（用来建立"新的集群身份"）。如果相同，恢复的节点会试图加入旧集群，导致混乱。
- **恢复后 `data-dir` 里的 `member/snap` 和 `member/wal` 是新的**，旧的 `/var/lib/etcd` 一定要改名保留（可能还有用）。
- **恢复后所有节点的 kubelet 证书、kubeconfig 都没变**，所以不需要改证书。但如果快照很旧，certificate 对象可能不匹配（kubelet 的证书是签发的，不是 etcd 里的）。
:::

## 18.3 单节点恢复（L3：只挂剩一个）

```text
场景：3 节点的 etcd，2 个节点永久损坏（磁盘坏了、机器报废）
      剩下 1 个节点，无法形成 quorum
      所有写请求失败，但读还可能成功
```

```bash
# 在【唯一幸存的节点】上执行

# ══════════ 方案 A：用 --force-new-cluster（推荐，快）══════════
# 停掉 etcd
sudo mv /etc/kubernetes/manifests/etcd.yaml /tmp/etcd.yaml.bak
sleep 5

# 修改 etcd 的启动参数，加 --force-new-cluster
sudo cp /tmp/etcd.yaml.bak /etc/kubernetes/manifests/etcd.yaml
# 编辑，在 command 里加：
#   - --force-new-cluster

# 重启 etcd（kubelet 会拉起）
sleep 20

# 验证
etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status -w table
# 应该是 1 个节点，IS LEADER=true

# 移除旧的成员记录（已经不存在的那两个）
etcdctl member list
etcdctl member remove <旧member-id-1>
etcdctl member remove <旧member-id-2>

# 移除 --force-new-cluster 参数（重要！）
# 编辑 /etc/kubernetes/manifests/etcd.yaml，删掉那一行
# 等 kubelet 自动重启

# 然后加回其他 master（第 11 章）
```

```text
--force-new-cluster 做了什么：
  ① 用当前节点的数据作为唯一数据源
  ② 建立一个新的单节点集群
  ③ 忽略所有旧成员配置

风险：
  如果幸存的那个节点数据落后（follower 没跟上 leader），
  会丢掉落后部分的写入。

怎么判断：
  etcdctl endpoint status 的 RAFT INDEX
  和快照对比，或者和你记得的最后操作对比
```

```bash
# ══════════ 方案 B：快照恢复（更安全）══════════
# 如果有一个"最近的、可用的"快照，用快照恢复更可靠
# 但要注意：快照可能是几小时前的，会丢数据

# 流程与 18.2 类似，只是只在一个节点上做
```

## 18.4 从零重建控制面（L5）

```text
场景：整个控制面节点全部损坏（机房事故、误删）
      但 worker 节点还在，上面的业务 Pod 还在跑
```

```text
关键认知：
  worker 上的 Pod 还在正常运行！
  kubelet 不依赖 apiserver 就能保持容器运行
  → 业务可能还在服务
  → 但无法调度、无法自愈、无法变更

所以这是"半瘫痪"状态，不是"全挂"，有时间从容重建。
```

```bash
# ══════════ 准备：找到最新的 etcd 快照 ══════════
# 快照应该存在集群外部（对象存储、独立备份服务器）
ls -lh /backup/etcd/ | tail -5

# ══════════ 步骤 1：准备新节点 ══════════
# 3 台新机器，装上 OS、containerd、kubeadm、kubelet（对应版本）
# 注意：kubeadm 的版本要和快照对应的 K8s 版本一致

# ══════════ 步骤 2：恢复 CA 与证书 ══════════
# 这些必须从备份恢复，否则所有节点的 kubelet 证书都失效
sudo mkdir -p /etc/kubernetes/pki
sudo tar xzf /backup/k8s-pki-20241120.tar.gz -C /etc/kubernetes/pki/
# 包含：ca.crt, ca.key, sa.key, sa.pub, front-proxy-*, etcd/
# 也要恢复：/etc/kubernetes/*.conf（admin.conf 等）

# ══════════ 步骤 3：用 kubeadm 恢复控制面 ══════════
cat > /tmp/kubeadm-restore.yaml <<EOF
apiVersion: kubeadm.k8s.io/v1beta3
kind: InitConfiguration
localAPIEndpoint:
  advertiseAddress: 10.0.0.1
  bindPort: 6443
nodeRegistration:
  name: master-1
  criSocket: unix:///run/containerd/containerd.sock
---
apiVersion: kubeadm.k8s.io/v1beta3
kind: ClusterConfiguration
kubernetesVersion: v1.28.4
controlPlaneEndpoint: "10.0.0.100:6443"
networking:
  podSubnet: "10.244.0.0/16"
  serviceSubnet: "10.96.0.0/12"
etcd:
  local:
    dataDir: /var/lib/etcd
EOF

# 关键：--ignore-preflight-errors=DirAvailable--var-lib-etcd
# 因为数据目录已经存在（快照恢复的）
sudo kubeadm init --config /tmp/kubeadm-restore.yaml \
  --ignore-preflight-errors=DirAvailable--var-lib-etcd,Port-6443,Port-10259,Port-10257

# ══════════ 步骤 4：恢复 etcd 数据 ══════════
# 注意：kubeadm init 会创建一个空 etcd
# 要停掉它，恢复快照，再启动

sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.tmp
sleep 10
sudo rm -rf /var/lib/etcd
sudo etcdutl snapshot restore /backup/etcd-20241120.db \
  --data-dir=/var/lib/etcd \
  --name=master-1 \
  --initial-cluster=master-1=https://10.0.0.1:2380 \
  --initial-cluster-token=etcd-cluster-restore \
  --initial-advertise-peer-urls=https://10.0.0.1:2380
sudo chown -R etcd:etcd /var/lib/etcd
sudo mv /etc/kubernetes/manifests.tmp /etc/kubernetes/manifests

sleep 30
kubectl get nodes      # 应该能看到所有 worker（它们在 etcd 里）
kubectl get pods -A    # 应该能看到所有 Pod
```

```text
这一步的关键：
  etcd 里存的是"集群的期望状态"，包括所有 Node 对象、Pod 对象、Service 等。
  恢复了 etcd 就恢复了"集群的记账"。
  worker 上的 kubelet 会重新连上新 apiserver，认领自己的 Pod。
```

```bash
# ══════════ 步骤 5：加回其他 master ══════════
kubeadm token create --print-join-command
# 在新 master 上执行 join（带 --control-plane）

# ══════════ 步骤 6：处理"孤儿"Pod ══════════
# 有些 Pod 在 etcd 里但已经被删除，或者状态不对
# kubelet 会按 etcd 的状态重建容器
kubectl get pods -A | grep -vE 'Running|Completed'
# 对于异常的，直接删除让它重建
```

## 18.5 演练：每季度做一次

```text
演练的四级深度：

Level 1：验证备份可读（5 分钟）
  etcdutl snapshot status 快照 → 有输出就通过
  每月做

Level 2：恢复到临时目录（15 分钟）
  在测试机上 etcdutl snapshot restore 到一个新目录
  etcd 起来后能 read 到数据
  每月做

Level 3：恢复整个控制面（1-2 小时）
  在完全隔离的环境（独立的网络、独立的机器）
  从零重建：装 OS → 恢复 pki → kubeadm init → 恢复快照 → 验证
  每季度做

Level 4：真实故障切换（计划内）
  在生产环境，主动关掉 2 个 master，验证 L3 流程
  每半年做（要维护窗口）
```

**Level 3 的演练脚本**：

```bash
#!/bin/bash
# /opt/dr-drill/control-plane-restore.sh
# 在隔离环境演练控制面恢复

set -e
SNAPSHOT=${1:-/backup/etcd/latest.db}
LOGFILE=/var/log/dr-drill-$(date +%F-%H%M).log

log() { echo "[$(date +%T)] $*" | tee -a $LOGFILE; }

log "=== 控制面恢复演练开始 ==="

# ── 阶段 1：验证快照 ──
log "1. 验证快照"
etcdutl snapshot status $SNAPSHOT -w table | tee -a $LOGFILE
KEYS=$(etcdutl snapshot status $SNAPSHOT -w json | jq -r '.totalKey')
log "   快照包含 $KEYS 个键"
[ "$KEYS" -lt 100 ] && { log "   ERROR: 键太少，快照可能有问题"; exit 1; }

# ── 阶段 2：恢复 etcd ──
log "2. 恢复 etcd 到临时目录"
rm -rf /var/lib/etcd-drill
etcdutl snapshot restore $SNAPSHOT \
  --data-dir=/var/lib/etcd-drill \
  --name=drill \
  --initial-cluster=drill=https://127.0.0.1:2380 \
  --initial-cluster-token=drill \
  --initial-advertise-peer-urls=https://127.0.0.1:2380 2>&1 | tee -a $LOGFILE

# ── 阶段 3：启动临时 etcd 并读取 ──
log "3. 启动临时 etcd（端口 12379）"
etcd \
  --data-dir=/var/lib/etcd-drill \
  --name=drill \
  --listen-client-urls=http://127.0.0.1:12379 \
  --advertise-client-urls=http://127.0.0.1:12379 \
  --listen-peer-urls=http://127.0.0.1:12380 \
  --initial-advertise-peer-urls=http://127.0.0.1:12380 \
  --initial-cluster=drill=http://127.0.0.1:12380 \
  --initial-cluster-token=drill \
  >/tmp/drill-etcd.log 2>&1 &
ETCD_PID=$!
sleep 5

# ── 阶段 4：验证数据完整性 ──
log "4. 验证数据"
NODES=$(etcdctl --endpoints=http://127.0.0.1:12379 get /registry/minions --prefix --keys-only | wc -l)
PODS=$(etcdctl --endpoints=http://127.0.0.1:12379 get /registry/pods --prefix --keys-only | wc -l)
SVCS=$(etcdctl --endpoints=http://127.0.0.1:12379 get /registry/services --prefix --keys-only | wc -l)

log "   Nodes: $NODES"
log "   Pods:  $PODS"
log "   Services: $SVCS"

[ "$NODES" -eq 0 ] && log "   WARNING: 快照里没有节点数据"

# ── 阶段 5：清理 ──
log "5. 清理"
kill $ETCD_PID 2>/dev/null || true
sleep 2
rm -rf /var/lib/etcd-drill

log "=== 演练完成 ==="
log "结果：$LOGFILE"
```

```bash
# 用 cron 每月跑一次，结果发到群里
# 0 3 1 * * /opt/dr-drill/control-plane-restore.sh && \
#   curl -s -X POST "webhook..." -d '{"msgtype":"text","text":{"content":"控制面恢复演练通过"}}'
```

## 18.6 演练记录模板

```markdown
# 控制面恢复演练记录

**日期**：2024-11-20
**演练类型**：Level 3（完整控制面恢复，隔离环境）
**参与人**：张三、李四
**快照**：/backup/etcd/etcd-20241120-030000.db（680 MB，28451 keys）

## 时间线

| 时间 | 步骤 | 耗时 | 问题 |
|---|---|---|---|
| 14:00 | 开始，验证快照 | 2 min | — |
| 14:02 | 恢复 etcd 到临时目录 | 45 s | — |
| 14:03 | 启动临时 etcd | 5 s | 一次启动失败：data-dir 权限 |
| 14:05 | 验证数据 | 3 min | nodes 数量比预期少 2 个 |
| 14:15 | 恢复 pki | 5 min | 备份的 tar 里少了 etcd 目录 |
| 14:20 | kubeadm init | 8 min | 端口冲突，要 --ignore-preflight-errors |
| 14:30 | 恢复快照到生产路径 | 3 min | — |
| 14:35 | 验证集群 | 10 min | 一切正常 |
| 14:45 | 加回 master-2/3 | 20 min | — |
| 15:05 | 完成 | — | — |

## 发现的问题

1. **快照备份脚本漏了 etcd/pki 目录**
   → 修复：更新备份脚本，加 tar -C /etc/kubernetes pki

2. **kubeadm init 的端口检查会阻止恢复**
   → 修复：文档里补充 --ignore-preflight-errors 的参数

3. **nodes 数量比预期少 2 个**（原因：那 2 个节点在快照之后才加入）
   → 结论：快照的 RPO 是 1 小时，这是可接受的

## 实际 RTO

从开始到"集群可正常 kubectl"，45 分钟。
目标 RTO 是 60 分钟，达标。

## 改进项

- [ ] 更新备份脚本（加 pki）
- [ ] 把恢复步骤写成脚本，不用手敲命令
- [ ] 补充文档：kubeadm init 的全部 ignore 参数
- [ ] 下次演练加 Level 4（真实故障切换）
```

## 18.7 备份策略的最终版

```text
三层备份：

第一层：etcd 快照（每小时）
  → 存本地 + 对象存储
  → 保留 7 天（每小时）+ 30 天（每天）
  → 这是"恢复数据"用的

第二层：控制面配置（每天）
  → /etc/kubernetes 全部（pki、manifest、conf）
  → 集群内的所有 YAML（kubectl get all -A -o yaml）
  → 这是"恢复配置"用的

第三层：基础设施即代码（实时）
  → Terraform / Ansible / GitOps 仓库
  → 这是"从零重建"用的

关键：三层必须存放在集群之外
  → 对象存储（S3/OSS）、独立备份服务器
  → 不能放在集群自己的 PV 上（集群挂了就拿不到）
```

```bash
# 一小时一次的快照脚本（完整版）
#!/bin/bash
set -euo pipefail

BACKUP_DIR=/backup/etcd
S3_BUCKET=s3://my-k8s-backup/etcd
RETENTION_LOCAL=72        # 本地保留 72 小时
RETENTION_S3=720          # S3 保留 720 小时（30 天）

ENDPOINTS="https://10.0.0.1:2379"
CACERT=/etc/kubernetes/pki/etcd/ca.crt
CERT=/etc/kubernetes/pki/etcd/server.crt
KEY=/etc/kubernetes/pki/etcd/server.key

TS=$(date +%F-%H%M%S)
FILE=$BACKUP_DIR/etcd-$TS.db

mkdir -p $BACKUP_DIR

# 快照
ETCDCTL_API=3 etcdctl snapshot save $FILE \
  --endpoints=$ENDPOINTS --cacert=$CACERT --cert=$CERT --key=$KEY

# 验证
if ! etcdutl snapshot status $FILE -w json | jq -e '.totalKey > 100' >/dev/null; then
  echo "ERROR: snapshot validation failed"
  exit 1
fi

# 压缩
gzip -9 $FILE
FILE=$FILE.gz

# 上传
aws s3 cp $FILE $S3_BUCKET/ --storage-class STANDARD_IA

# 清理本地
find $BACKUP_DIR -name 'etcd-*.db.gz' -mmin +$((RETENTION_LOCAL * 60)) -delete

# 清理 S3
aws s3 ls $S3_BUCKET/ | awk '{print $4}' | \
  grep -oP 'etcd-\K[0-9-]+' | \
  while read d; do
    age=$(( ( $(date +%s) - $(date -d "${d:0:10} ${d:11:2}:${d:13:2}:${d:15:2}" +%s) ) / 3600 ))
    [ $age -gt $RETENTION_S3 ] && aws s3 rm $S3_BUCKET/etcd-$d.db.gz
  done

echo "OK: $FILE"
```

## 18.8 恢复的三条铁律

```text
铁律一：CA 证书比数据更重要
  etcd 数据丢了可以重建（业务重新部署）
  CA 丢了，所有节点的 kubelet 证书、所有 ServiceAccount token 全部失效
  → 必须恢复 CA，否则要重新加入所有节点
  → CA 的备份要和 etcd 快照分开存，且保留更久

铁律二：快照必须验证
  没有 etcdutl snapshot status 验证过的快照，不算快照
  每个月至少跑一次完整恢复演练（Level 3）

铁律三：恢复脚本必须有人执行过
  文档写得再详细，第一次执行也会踩坑
  必须有人在演练中真的敲过一遍命令
```

::: tip 一句话记住
灾难恢复的顺序是：**先恢复 CA → 再恢复 etcd 数据 → 最后重建控制面组件**。
CA 丢了就是"重建整个集群"，etcd 数据丢了只是"回到几小时前"。
所以：**CA 的备份优先级高于 etcd 快照，且必须有两份不同位置的副本。**
:::

::: note 补充说明
K8s 1.29 引入了 `etcdutl snapshot status` 的新输出格式（带 hash 校验）。如果你用的是 3.5.x 的 `etcdctl snapshot status`，输出里没有 hash。升级 etcd 工具后，可以在恢复前验证快照的完整性（`etcdutl snapshot status --write-out=json` 里有 `hash` 字段，可以和备份时的记录对比）。
:::

::: do 动手试试
```bash
# 1. 验证你现有的快照（如果没有任何快照，现在就开始做）
ls -lh /backup/etcd/ 2>/dev/null || echo "没有本地快照目录"

# 2. 立刻做一份快照并验证
sudo mkdir -p /backup/etcd
sudo ETCDCTL_API=3 etcdctl snapshot save /backup/etcd/manual-$(date +%F-%H%M).db \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key

sudo etcdutl snapshot status /backup/etcd/manual-*.db -w table

# 3. 检查 CA 备份
ls -lh /backup/k8s-pki* 2>/dev/null || echo "警告：CA 没有备份！"

# 4. 立刻备份 CA（最重要的操作）
sudo tar czf /backup/k8s-pki-$(date +%F).tar.gz \
  -C /etc/kubernetes pki admin.conf controller-manager.conf scheduler.conf kubelet.conf
ls -lh /backup/k8s-pki-*.tar.gz

# 5. 把备份传到集群外
# aws s3 cp /backup/k8s-pki-*.tar.gz s3://your-bucket/k8s-pki/
# 或者 scp 到备份服务器

# 6. 演练：恢复到临时目录（不影响生产）
sudo etcdutl snapshot restore /backup/etcd/manual-*.db \
  --data-dir=/tmp/etcd-drill \
  --name=drill \
  --initial-cluster=drill=https://127.0.0.1:2380 \
  --initial-cluster-token=drill \
  --initial-advertise-peer-urls=https://127.0.0.1:2380
ls /tmp/etcd-drill/member/snap/
sudo rm -rf /tmp/etcd-drill
```
:::
