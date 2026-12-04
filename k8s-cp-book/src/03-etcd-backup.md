<!-- part: 一、etcd -->

# 第 3 章　etcd 的备份、恢复与成员变更

> 这一章是控制面运维里唯一“做不到就完蛋”的部分。etcd 快照没做好，一次磁盘故障就能让整个集群的配置（包括所有 Secret、PVC 绑定关系）永久消失。

## 3.1 快照：一个命令，三点注意

```bash
ETCDCTL_API=3 etcdctl snapshot save /backup/etcd-$(date +%Y%m%d-%H%M%S).db \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key
```

**三点注意：**

```text
① 从一个健康的、非 leader 的节点上做（减少 leader 压力）
② 快照是**某一时刻的一致性快照**，可以在任意节点做（数据一样）
③ 做完必须验证（第 3.2 节），未验证的备份等于没有备份
```

### 快照对性能的影响

```text
snapshot save 会：
① 对 boltdb 做一次完整读取（db 8GB 要读 8GB）
② 压缩后写入文件（默认 gzip，CPU 密集）

影响：
- 一个 8GB 的 db，快照约需 30–90 秒
- 期间该节点的 IO 和 CPU 会明显上升
- 但**不影响写入**（boltdb 支持并发读）

所以：在低峰做，或者从 follower 做
```

```bash
# 加上 --skip-hash-check 可以跳过完整性校验（更快，但更不安全）
# 不推荐

# 看快照大小和 db 大小的关系
ls -lh /backup/etcd-*.db
# -rw-r--r-- 1 root root 320M ... etcd-20240101-020000.db
# db 是 1.2GB，快照 320MB（压缩率约 3.7x）
```

## 3.2 验证快照：这一步不能省

```bash
etcdutl snapshot status /backup/etcd-20240101-020000.db --write-out=table
```

```text
+----------+----------+------------+------------+
|   HASH   | REVISION | TOTAL KEYS | TOTAL SIZE |
+----------+----------+------------+------------+
| 8e9e05c5 |  1234567 |      28473 |     1.2 GB |
+----------+----------+------------+------------+
```

**要核对的三件事**：

```text
① TOTAL KEYS 是否和预期接近
   etcdctl get /registry/ --prefix --keys-only | wc -l
   对比两者（快照的会略多，包含 revisions 等内部 key）

② TOTAL SIZE 是否合理
   如果远小于 db size，可能快照不完整

③ 定期做**真实恢复演练**（第 3.4 节）
   只在恢复演练中成功过，才算"有备份"
```

### 自动备份脚本

```bash
#!/bin/bash
# /usr/local/bin/etcd-backup.sh
set -euo pipefail

BACKUP_DIR=/backup/etcd
RETAIN_DAYS=14
ENDPOINT=${1:-https://127.0.0.1:2379}
CACERT=/etc/kubernetes/pki/etcd/ca.crt
CERT=/etc/kubernetes/pki/etcd/server.crt
KEY=/etc/kubernetes/pki/etcd/server.key

mkdir -p "$BACKUP_DIR"
TS=$(date +%Y%m%d-%H%M%S)
FILE="$BACKUP_DIR/etcd-$TS.db"

export ETCDCTL_API=3

echo "[$(date -Iseconds)] 开始备份 $ENDPOINT"

# 1. 保存快照
if ! etcdctl snapshot save "$FILE" \
    --endpoints="$ENDPOINT" \
    --cacert="$CACERT" --cert="$CERT" --key="$KEY"; then
  echo "ERROR: snapshot save failed" >&2
  exit 1
fi

# 2. 验证
if ! etcdutl snapshot status "$FILE" --write-out=table; then
  echo "ERROR: snapshot 校验失败" >&2
  rm -f "$FILE"
  exit 1
fi

# 3. 记录元信息
{
  echo "timestamp=$(date -Iseconds)"
  echo "endpoint=$ENDPOINT"
  echo "size=$(stat -c%s "$FILE")"
  etcdutl snapshot status "$FILE" --write-out=json
} > "$FILE.meta.json"

# 4. 压缩
gzip -9 "$FILE"

# 5. 清理旧备份
find "$BACKUP_DIR" -name 'etcd-*.db.gz' -mtime +$RETAIN_DAYS -delete

echo "[$(date -Iseconds)] 完成: $FILE.gz"

# 6. 上报到对象存储（可选但强烈建议）
# aws s3 cp "$FILE.gz" "s3://my-backup/etcd/$(basename "$FILE").gz"
```

**关键点：备份文件必须异地存一份。**

```text
本地磁盘上的备份，和 etcd 数据在同一批机器上
→ 机器坏、机房坏、误删 → 备份和源数据一起没了

至少要做到：
① 传一份到对象存储（S3/OSS/COS）
② 或者 rsync 到另一台独立机器
```

## 3.3 恢复：三种场景，三种做法

### 场景一：全集群灾难恢复（所有 etcd 都挂了）

```bash
# 1. 在每台 master 上停掉静态 Pod
sudo mv /etc/kubernetes/manifests/etcd.yaml /tmp/
# 等 kubelet 删掉 Pod
sudo crictl pods | grep etcd    # 确认没了

# 2. 清空数据目录（注意：这是一次性操作，数据会丢）
sudo rm -rf /var/lib/etcd/member

# 3. 在第一个节点上恢复
sudo ETCDCTL_API=3 etcdutl snapshot restore /backup/etcd-20240101-020000.db \
  --data-dir=/var/lib/etcd-restore \
  --name=etcd-0 \
  --initial-cluster=etcd-0=https://10.0.0.1:2380,etcd-1=https://10.0.0.2:2380,etcd-2=https://10.0.0.3:2380 \
  --initial-advertise-peer-urls=https://10.0.0.1:2380 \
  --initial-cluster-token=etcd-cluster

# 4. 把恢复的数据移动到 etcd 的数据目录
sudo mv /var/lib/etcd-restore/* /var/lib/etcd/

# 5. 把 etcd.yaml 放回去，等它启动
sudo mv /tmp/etcd.yaml /etc/kubernetes/manifests/

# 6. 确认这个节点是单节点集群（其他节点还没起来）
ETCDCTL="etcdctl --endpoints=https://10.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key"
$ETCDCTL member list
$ETCDCTL endpoint health
```

```text
⚠️ 关键：先只恢复一个节点，确认健康后再加其他节点

如果三个节点同时用同一份快照恢复：
  每个节点都会认为自己是"唯一成员"
  → 三个独立的单节点集群
  → member ID 冲突，无法组成集群
  → 必须先恢复一个，再让其他两个加入
```

```bash
# 7. 其他两个节点加入（不是用它自己的快照恢复，而是加入现有集群）
#    在节点 2 上：
sudo rm -rf /var/lib/etcd/member
# 修改 etcd.yaml，加：
#   --initial-cluster-state=existing

# 启动后它应该自动加入
$ETCDCTL member list
# 应该显示 3 个成员，且状态都是 started

# 8. 检查 apiserver
kubectl get nodes
kubectl get pods -A | grep -v Running
```

### 场景二：单节点数据损坏

```bash
# 1. 确认哪个节点坏了
$ETCDCTL endpoint status --write-out=table
# 有一个 ERRORS 不是空，或者 endpoint health 显示 unhealthy

# 2. 从集群中移除这个成员
$ETCDCTL member remove <bad-member-id>

# 3. 在该节点清空数据，重新加入
sudo rm -rf /var/lib/etcd/member
# 修改 etcd.yaml：
#   --initial-cluster-state=existing
sudo systemctl restart kubelet    # 会重建静态 pod

# 4. 它会从 leader 同步全量数据（不需要用快照）
```

**这一步不需要快照**——因为集群还有 2 个健康节点，新节点会全量同步。

### 场景三：误删了某个资源（部分数据恢复）

```bash
# etcd 没有"只恢复某几个 key"的功能
# 只能：
# ① 把快照恢复到一个临时目录
# ② 从临时目录里导出需要的 key
# ③ 手工 apply 回去

# 1. 恢复快照到一个临时目录（不覆盖生产）
etcdutl snapshot restore /backup/etcd-20240101-020000.db \
  --data-dir=/tmp/etcd-restore \
  --name=temp \
  --initial-cluster=temp=http://127.0.0.1:2380 \
  --initial-advertise-peer-urls=http://127.0.0.1:2380

# 2. 用一个临时 etcd 加载它（不加入集群，用不同端口）
etcd --data-dir=/tmp/etcd-restore \
  --name=temp \
  --listen-client-urls=http://127.0.0.1:12379 \
  --advertise-client-urls=http://127.0.0.1:12379 \
  --listen-peer-urls=http://127.0.0.1:12380 \
  --initial-cluster=temp=http://127.0.0.1:12380 \
  --initial-advertise-peer-urls=http://127.0.0.1:12380 &

# 3. 从临时 etcd 导出
ETCDCTL_API=3 etcdctl --endpoints=http://127.0.0.1:12379 \
  get /registry/deployments/default/my-deploy --print-value-only | \
  jq -r '.metadata.annotations' # 内容需要手工整理
  # 更实用：导出成 yaml 需要额外工具（kubectl 连临时 etcd 不好做）

# 4. 更简单的做法：
#    在另一个端口起一个 apiserver 连临时 etcd，用 kubectl 导出 yaml
#    （复杂，但能得到干净的 yaml）

# 5. apply 回去
kubectl apply -f recovered.yaml

# 6. 清理临时 etcd
kill %1
rm -rf /tmp/etcd-restore
```

**这个场景说明：etcd 快照不是"某些资源的备份"，是"整个集群的时间机器"。**

## 3.4 恢复演练：每季度必须做一次

```text
为什么要演练：
  ① 验证快照真的能用（很多团队的快照从来恢复不了）
  ② 验证恢复流程的每一步都可执行（证书、路径、参数）
  ③ 训练人员的熟练度（真出事时不能查文档）

演练环境：
  用一套独立的测试集群（3 个 master），或者用 kind/minikube
  不要把演练做在生产集群上
```

### 演练清单

```text
准备（30 分钟）
□ 从生产拉一份最近的快照到测试环境
□ 准备一套干净的测试 master（相同版本）
□ 记录测试集群的原始状态（节点数、Pod 数、关键资源）

执行（60 分钟）
□ 停掉测试集群的 etcd
□ 清空数据目录
□ 用生产快照恢复
□ 启动，确认 member list 正确
□ 确认 apiserver 起来
□ kubectl get nodes / pods -A 检查数据完整性
□ 随机挑 10 个 Secret，解密后对比（用生产的值对比）
□ 随机挑 5 个 Deployment，确认 spec 一致
□ 确认 PVC/PV 的绑定关系还在
□ 记录整个流程的耗时

验证（20 分钟）
□ 创建一个新 Pod，确认集群可写
□ 删除一个 Pod，确认自愈正常
□ 记录遇到的问题（路径、权限、参数）

复盘（30 分钟）
□ 更新恢复文档
□ 修正脚本
□ 把耗时报给管理层（RTO 实测值）
```

**实测 RTO（恢复时间目标）通常比估算的差很多**：

```text
估算：恢复 8GB 快照 + 启动 + 验证 ≈ 15 分钟
实测：45 分钟（其中 20 分钟在等 apiserver 的 discovery 缓存重建）

差距来源：
- apiserver 启动后，所有 controller 都要重新 list/watch
- 6000 个 Pod 的 list 要几十秒
- 有些 controller 启动时要做全量对账（比如 endpoint controller）
```

## 3.5 成员变更：加节点、删节点、换节点

### 加 master（3 → 5）

```bash
# kubeadm 方式
# 1. 在新节点上生成 token
kubeadm token create --print-join-command

# 2. 在新节点上执行
kubeadm join 10.0.0.1:6443 --token xxx --discovery-token-ca-cert-hash sha256:xxx \
  --control-plane --certificate-key xxx

# 3. certificate-key 的获取
kubeadm init phase upload-certs --upload-certs
```

**加 master 的注意点**：

```text
① 新节点的 etcd 会从现有集群全量同步（db 多大就同步多少）
   → 8GB db 需要几分钟到十几分钟
② 期间集群正常（只增加一个 follower，不影响 quorum）
③ 加完之后要确认 member list 是 5 个，且都是 started
```

### 删 master（5 → 3）

```bash
# 1. 确认要删的节点不是 leader
$ETCDCTL endpoint status --write-out=table

# 2. 如果是 leader，先让它转移
$ETCDCTL move-leader <target-member-id>

# 3. 移除成员
$ETCDCTL member remove <member-id>

# 4. 在该节点上清理
kubeadm reset
# 清理 /var/lib/etcd、/etc/kubernetes
```

**为什么不直接从 5 停掉 2 台？**

```text
如果直接停掉 2 台（不 remove member）：
  etcd 的 member list 里还有 5 个
  quorum = 3
  只剩 3 个活着 → 刚好够 quorum，但任何一个再挂就失去 quorum
  而且那 2 个"已死"的成员会让 leader 一直尝试连它们（超时、日志噪音）

正确做法：先 member remove，再停机
```

### 替换一个 master（硬件故障）

```text
场景：master-2 的硬盘坏了，机器不能用了

① 用新机器起来，kubeadm join --control-plane
   → 它会作为 etcd 的第 4 个成员加入
   → 但 member list 里有旧的 master-2（死掉的）
   → quorum = 2（4 个成员，quorum=3？不对）

⚠️ 危险：4 个成员时 quorum = 3
   旧 master-2 已经死了，只剩 3 个活的（含新节点）
   刚好够 quorum，但没有冗余

正确顺序：
① 先 member remove 旧的 master-2（此时集群只剩 2 个活节点，quorum=2，仍然可用）
   ⚠️ 如果原来就是 3 节点，remove 后剩 2 个，quorum 从 2 变成 2（不变）
   → 可以继续工作
② 再用新机器 join
③ 确认 member list 是 3 个
```

**这是最容易搞错的顺序**——先加后删，会短暂进入“4 个成员但只有 3 个活着”的危险状态。

## 3.6 一个真实的恢复案例

### 事故

```text
某天早上，运维发现所有 kubectl 命令都超时
kubectl get nodes
# Unable to connect to the server: net/http: TLS handshake timeout

三个 master 的 kubelet 都在重启 apiserver 和 etcd
```

### 排查

```bash
# 1. 看 etcd 的日志
sudo crictl logs $(sudo crictl ps -a | grep etcd | head -1 | awk '{print $1}')
```

```text
{"level":"warn","ts":"2024-03-15T08:12:33","msg":"failed to find [SNAPSHOT-INDEX].snap"}
{"level":"fatal","ts":"2024-03-15T08:12:34","msg":"cannot load WAL"}
```

```text
WAL 加载失败 → 数据目录损坏
原因：凌晨 3 点的磁盘故障导致部分 WAL 文件写入不完整
```

### 处理过程

```text
08:15  确认三个节点的 etcd 都起不来
08:20  确认最近的快照：凌晨 2:00 的自动备份（6 小时前）
08:25  决定：用快照恢复（接受丢 6 小时的数据）
08:30  在 master-1 上恢复快照
08:45  master-1 的 etcd 起来，apiserver 起来
08:50  发现 apiserver 报错：所有 Pod 的 status 都是"未知"
08:55  原因：controller-manager 和 scheduler 还没起（静态 Pod）
09:00  master-2、master-3 加入
09:20  三个 etcd 健康
09:25  controller-manager、scheduler 起来
09:30  kubelet 开始上报节点状态
09:40  Pod 状态陆续恢复正常
10:00  业务完全恢复
```

### 复盘的关键发现

```text
① 丢了什么？
   6 小时内的变更：
   - 3 个新部署的 Deployment（重新 apply 就好了）
   - 一些 ConfigMap 的修改（有 Git 记录，重新 apply）
   - 一些 Secret（这个最麻烦，部分没有在 Git 里）

② 什么没丢？
   - 所有 Pod 的实际运行状态（容器还在跑，只是 k8s 不知道）
   - PVC 的数据（在存储上，不在 etcd）
   - 节点上的静态配置

③ 最大的问题：Secret 没有版本管理
   → 有几个手动创建的服务账号 token 丢了
   → 需要重新生成并更新所有引用它的系统

④ 第二个问题：快照只有 6 小时前
   → 如果改成每小时快照 + 保留 7 天，损失会小得多
```

### 改进

```text
① 快照频率：每 2 小时一次，保留 7 天（存储成本几乎为零）
② 快照异地：上传到对象存储
③ Secret 全部纳入 Git（用 sealed-secrets 或 SOPS）
④ 加监控：etcd WAL 加载失败告警（实际上很难监控，但可以做定期恢复演练）
⑤ 磁盘：给 master 换上带掉电保护的 SSD
⑥ 恢复演练：每季度一次
```

::: warn 小心踩坑
- **三个节点同时用同一快照恢复 → 三个独立单节点集群**，必须先恢复一个再加其他。
- **`initial-cluster-state=existing`** 是加入现有集群的关键，填 `new` 会另起一个集群。
- **恢复会丢失快照之后的所有数据**，包括 Secret，包括 PVC 绑定关系（PV 本身不丢，但绑定关系要重建）。
- **更换 master 要先 remove 再 join**，先 join 会进入 4 成员的脆弱状态。
- **不验证的快照等于没有快照**，`etcdutl snapshot status` 必做。
:::

::: tip 一句话记住
etcd 的备份只有一条检验标准：**你能不能在没有这个集群的情况下，用一份快照把它恢复出来。**
做不到，就等于没有备份。
:::

::: note 补充说明
etcd 3.5 之后快照命令从 `etcdctl snapshot save/restore` 迁移到了 `etcdutl snapshot`，`etcdctl` 里保留为兼容别名。3.6 之后 `etcdctl snapshot restore` 彻底移除。如果你的脚本用的是 `etcdctl`，升级到 3.6 会失效，要提前改成 `etcdutl`。
:::

::: do 动手试试
做一次完整的“快照 → 恢复 → 验证”闭环：

```bash
# 1. 备份
ETCDCTL="etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key"

$ETCDCTL snapshot save /tmp/test-backup.db
etcdutl snapshot status /tmp/test-backup.db --write-out=table

# 2. 恢复到一个临时目录（不覆盖生产）
etcdutl snapshot restore /tmp/test-backup.db \
  --data-dir=/tmp/etcd-drill \
  --name=drill \
  --initial-cluster=drill=http://127.0.0.1:2380 \
  --initial-advertise-peer-urls=http://127.0.0.1:2380

# 3. 用临时端口启动
etcd --data-dir=/tmp/etcd-drill --name=drill \
  --listen-client-urls=http://127.0.0.1:12379 \
  --advertise-client-urls=http://127.0.0.1:12379 \
  --listen-peer-urls=http://127.0.0.1:12380 \
  --initial-cluster=drill=http://127.0.0.1:12380 \
  --initial-advertise-peer-urls=http://127.0.0.1:12380 &

# 4. 验证数据
ETCDCTL_API=3 etcdctl --endpoints=http://127.0.0.1:12379 get /registry/ --prefix --keys-only | wc -l

# 5. 和生产的 key 数对比
$ETCDCTL get /registry/ --prefix --keys-only | wc -l

# 6. 清理
kill %1
rm -rf /tmp/etcd-drill /tmp/test-backup.db
```

两个数字应该相同（或非常接近，差几百个是正常的，因为期间有新的写入）。
:::
