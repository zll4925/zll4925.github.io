<!-- part: 第六部分 · 生产化 -->

# 第 20 章　高可用、备份与升级

前面十九章讲的都是"怎么用"。这一章讲"怎么让它活三年"。

三个话题：**控制面挂了怎么办、数据丢了怎么救、版本怎么升。**

## 20.1 高可用的三个层次

很多人把"高可用"理解成"多起几个副本"，这是不完整的。K8s 的高可用分三层，每层的失效模式不同：

| 层 | 目标 | 手段 | 失效后果 |
|---|---|---|---|
| **控制面 HA** | apiserver/etcd 不中断 | 多 master + LB + etcd 集群 | 不能改，业务还在跑 |
| **数据面 HA** | 业务 Pod 不中断 | 多副本 + 反亲和 + PDB | 业务真的挂了 |
| **数据 HA** | 数据不丢 | 备份 + 多副本存储 + 跨区 | 数据丢了，最严重 |

**优先级：数据 HA > 数据面 HA > 控制面 HA。** 因为控制面挂了业务还能跑，数据丢了就真没了。

## 20.2 控制面高可用：kubeadm 的两种模式

**模式一：Stacked etcd（默认，推荐）**

etcd 和 apiserver 跑在同一批节点上：

```
        ┌──────────┐
        │   VIP    │  (keepalived / 云 LB)
        └────┬─────┘
     ┌───────┼───────┐
   ┌─▼─┐   ┌─▼─┐   ┌─▼─┐
   │m1 │   │m2 │   │m3 │
   │api│   │api│   │api│
   │etcd│  │etcd│  │etcd│
   └───┘   └───┘   └───┘
```

优点：节点少（3 台就够），部署简单。
缺点：etcd 和 apiserver 抢资源，一台挂了两个角色都受影响。

**模式二：External etcd**

etcd 独立部署在另外 3 台机器上：

```
   ┌─m1─┐ ┌─m2─┐ ┌─m3─┐      ← 只跑 apiserver
   └────┘ └────┘ └────┘
   ┌─e1─┐ ┌─e2─┐ ┌─e3─┐      ← 只跑 etcd
   └────┘ └────┘ └────┘
```

优点：资源隔离，etcd 可以用最好的磁盘。
缺点：6 台机器，成本高。

**选择标准**：集群规模 < 200 节点用 stacked；> 500 节点或对稳定性要求极高用 external。

### 初始化第一个 master

```bash
sudo kubeadm init \
  --control-plane-endpoint="k8s-api.example.com:6443" \    # VIP 或 LB 域名
  --upload-certs \                                          # 上传证书供其他 master 用
  --pod-network-cidr=10.244.0.0/16
```

`--control-plane-endpoint` 是关键：**所有节点和 kubeconfig 都连这个地址，而不是某台 master 的 IP**。这样 master 扩容/替换时不用改任何配置。

`--upload-certs` 会把证书加密后存到 etcd 的 Secret 里，其他 master join 时自动下载。

### 加入更多 master

```bash
sudo kubeadm join k8s-api.example.com:6443 \
  --token <token> \
  --discovery-token-ca-cert-hash sha256:<hash> \
  --control-plane \
  --certificate-key <key>
```

三台 master 之后，`kubectl get nodes` 应该看到三个 `control-plane`。

### VIP 怎么做

**云上**：用云厂商的 LB（SLB/CLB）做 TCP 6443 的负载均衡，健康检查用 `https://<ip>:6443/healthz`。

**物理机**：用 keepalived + haproxy：

```
# keepalived 配置（每台 master）
vrrp_instance VI_1 {
    state BACKUP
    interface eth0
    virtual_router_id 51
    priority 100          # 主节点 101，备节点 100/99
    advert_int 1
    authentication { auth_type PASS; auth_pass secret }
    virtual_ipaddress { 10.0.0.100/24 }
}
```

**注意**：VIP 只解决"apiserver 入口"，不解决"etcd 集群"。etcd 需要自己组成 3 节点集群（kubeadm 会自动配）。

::: warn 双 master 是伪高可用
2 个 master 的 etcd 集群，**任何一个挂掉就失去 quorum**（需要多数派 = 2），整个集群变只读。

**etcd 必须是奇数：3、5、7。** 推荐 3（能容忍 1 台故障）。
:::

## 20.3 etcd 备份：唯一不能省的事

**没有 etcd 备份的集群，等于没有备份。** 因为所有 K8s 对象（Deployment、Service、Secret、PVC 定义）都在 etcd 里。

### 备份

```bash
# 在 etcd 节点上（stacked 模式就是 master）
ETCDCTL_API=3 etcdctl snapshot save /backup/etcd-$(date +%F-%H%M).db \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key

# 验证备份（很重要，备份文件可能损坏）
etcdctl snapshot status /backup/etcd-xxx.db --write-out=table
```

写成定时任务：

```bash
# /etc/cron.d/etcd-backup
0 */6 * * * root /usr/local/bin/etcd-backup.sh
```

**备份要满足三个条件才算有效**：

1. **异地**：备份文件和集群在同一块盘上，盘坏了就一起没了；
2. **定期验证**：每月至少恢复一次到测试环境；
3. **包含证书**：`/etc/kubernetes/pki/` 也要备份（否则恢复后 apiserver 起不来）。

### 恢复（灾难场景）

假设集群完全挂了，要恢复到一个新集群：

```bash
# ① 停掉所有控制面组件
sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.bak

# ② 恢复数据到新目录
ETCDCTL_API=3 etcdctl snapshot restore /backup/etcd-xxx.db \
  --data-dir=/var/lib/etcd-restore \
  --initial-cluster-token=etcd-cluster \
  --initial-advertise-peer-urls=https://10.0.0.11:2380 \
  --initial-cluster=master1=https://10.0.0.11:2380

# ③ 改 etcd 的配置指向新目录
sudo mv /var/lib/etcd /var/lib/etcd.bak
sudo mv /var/lib/etcd-restore /var/lib/etcd

# ④ 恢复控制面
sudo mv /etc/kubernetes/manifests.bak /etc/kubernetes/manifests

# ⑤ 等待 etcd 和 apiserver 起来
kubectl get nodes
```

::: warn 恢复后常见问题
1. **Pod 全部消失**：因为 Pod 是"运行时对象"，etcd 里只有定义。恢复后 Deployment 会重新创建 Pod，但**有状态服务的数据在 PVC 里**，如果 PVC 绑的是云盘且云盘还在，数据就在。
2. **证书过期**：如果备份是三个月前的，证书可能已过期。恢复后立刻 `kubeadm certs renew all`。
3. **节点 NotReady**：节点的 kubelet 证书可能和恢复的 CA 不匹配，需要重新 join。
4. **PV/PVC 状态不一致**：云盘可能已经被删了（如果用了 `Delete` 策略）。这是最麻烦的，只能从存储侧恢复。
:::

## 20.4 用 Velero 做应用级备份

etcd 备份是"整个集群的快照"，但有时候你只想恢复"某个 Namespace 的某几个资源"。

**Velero** 做的是"按对象备份 + 按需恢复"，还能备份 PV 数据（通过 CSI 快照）：

```bash
# 安装
velero install \
  --provider aws \
  --plugins velero/velero-plugin-for-aws:v1.9.0 \
  --bucket k8s-backup \
  --secret-file ./credentials-velero \
  --use-volume-snapshots=true \
  --backup-location-config region=cn-north-1

# 备份整个 Namespace（含 PV）
velero backup create prod-daily --include-namespaces prod --wait

# 定时备份
velero schedule create daily --schedule="0 2 * * *" --include-namespaces prod --ttl 720h

# 恢复
velero restore create --from-backup prod-daily
velero restore create --from-backup prod-daily --include-resources pods,services
```

**Velero 的价值**：可以跨集群迁移（备份到对象存储，在新集群恢复）。这是"迁移上云"或"换集群"的标准方案。

## 20.5 证书管理：一年后必然遇到的坑

kubeadm 部署的集群，证书默认 **1 年**有效期。到期后：

```
Unable to connect to the server: x509: certificate has expired or is not yet valid
```

**所有 `kubectl` 命令失效，kubelet 也无法连接 apiserver，节点陆续 NotReady。**

### 检查

```bash
# 一条命令看所有证书的到期时间
kubeadm certs check-expiration

# 输出示例：
# CERTIFICATE                EXPIRES                  RESIDUAL TIME
# admin.conf                 Dec 03, 2027 10:00 UTC   364d
# apiserver                  Dec 03, 2027 10:00 UTC   364d
# etcd-server                Dec 03, 2027 10:00 UTC   364d
```

### 续期

```bash
# 续所有证书
sudo kubeadm certs renew all

# 然后重启控制面（静态 Pod 不会自动读新证书）
sudo systemctl restart kubelet
# 或者移动 manifest 让 kubelet 重建
sudo mv /etc/kubernetes/manifests /tmp/manifests && sleep 20 && sudo mv /tmp/manifests /etc/kubernetes/manifests

# 更新 kubeconfig（admin.conf 里的证书也换了）
sudo cp /etc/kubernetes/admin.conf $HOME/.kube/config
```

### 自动化续期

```bash
# /etc/cron.d/k8s-cert-renew
0 3 1 * * root kubeadm certs renew all && systemctl restart kubelet
```

**但要注意**：kubelet 的客户端证书（`/var/lib/kubelet/pki/kubelet-client-current.pem`）不归 `kubeadm certs` 管，它靠 `rotateCertificates: true` 自动轮换。确认这个配置：

```bash
grep rotateCertificates /var/lib/kubelet/config.yaml
# 应该输出 rotateCertificates: true
```

::: warn 证书过期是"定时炸弹"
它不会提前报错，只会在某一天突然全站不可用。而且**恢复过程很紧张**（所有工具都连不上）。

预防：
1. 监控证书到期时间，提前 30 天告警；
2. 用 cron 自动续期；
3. 或者建集群时就把证书有效期改成 10 年（`kubeadm init --certificate-validity`，但**不推荐**——长期不换证书，泄露了就永久有效）。
:::

## 20.6 集群升级

K8s 的版本策略：**每 4 个月一个 minor 版本**，每个版本支持 12 个月。所以每年至少升一次。

### 版本偏差规则（必须遵守）

| 组件 | 允许偏差 |
|---|---|
| kubelet | 不能比 apiserver 新，最多旧 3 个 minor |
| kube-proxy | 同 kubelet |
| kubectl | 比 apiserver 新或旧 1 个 minor |
| controller-manager / scheduler | 必须和 apiserver 同版本 |

**所以升级必须"从小到大"**：

```
1.28 → 1.29 → 1.30    ✅ 逐个小版本升
1.28 → 1.30           ❌ 跳版本，不支持
```

### kubeadm 升级流程

```bash
# ═══ 第一步：升级控制面 ═══
# ① 换软件源到新版本
sudo sed -i 's/v1.29/v1.30/g' /etc/apt/sources.list.d/kubernetes.list
sudo apt update

# ② 升级 kubeadm（只升 kubeadm！）
sudo apt install -y kubeadm=1.30.0-1.1
kubeadm version

# ③ 检查能不能升
sudo kubeadm upgrade plan
# 会列出当前版本、目标版本、以及组件兼容性

# ④ 驱逐控制面节点（如果有业务 Pod）
kubectl drain k8s-master --ignore-daemonsets

# ⑤ 执行升级
sudo kubeadm upgrade apply v1.30.0

# ⑥ 升级 kubelet 和 kubectl
sudo apt install -y kubelet=1.30.0-1.1 kubectl=1.30.0-1.1
sudo systemctl restart kubelet

# ⑦ 解除封锁
kubectl uncordon k8s-master

# ═══ 第二步：升级其他 master（逐个）═══
sudo kubeadm upgrade node      # 注意：不是 apply

# ═══ 第三步：升级工作节点（逐个，滚动）═══
kubectl drain k8s-node1 --ignore-daemonsets --delete-emptydir-data
sudo apt install -y kubeadm=1.30.0-1.1
sudo kubeadm upgrade node
sudo apt install -y kubelet=1.30.0-1.1
sudo systemctl restart kubelet
kubectl uncordon k8s-node1
```

### 升级的风险点

| 风险 | 说明 | 预防 |
|---|---|---|
| **API 弃用** | 1.22 删了 `extensions/v1beta1` Ingress，1.25 删了 PSP，1.26 删了 `autoscaling/v2beta2` | 升级前跑 `kubectl-convert` 或 `pluto` 检查 |
| **CNI 不兼容** | 老版本 Calico 可能不支持新内核 | 先升 CNI |
| **kubelet 配置变更** | 某些字段被移除，kubelet 起不来 | 升级前对比 `kubeadm config` |
| **存储 CSI 不兼容** | 挂载失败 | 先升 CSI 驱动 |
| **业务中断** | drain 时 Pod 被驱逐 | PDB + 多副本 |

**升级前必做的检查**：

```bash
# ① 检查弃用的 API
kubectl get --raw /metrics | grep apiserver_requested_deprecated_apis
# 或者用 pluto
pluto detect-all-in-cluster

# ② 备份 etcd（必须！）
etcdctl snapshot save /backup/pre-upgrade.db ...

# ③ 在测试集群先升一遍
```

## 20.7 节点池与蓝绿升级

大集群的升级策略：**按节点池滚动**。

```
节点池 A（20 台）：升级 → 验证 → 
节点池 B（20 台）：升级 → 验证 →
节点池 C（20 台）：升级
```

配合"新节点池 + 旧节点池"的蓝绿：

```bash
# ① 创建新版本节点池（云厂商能力或 Cluster API）
# ② 把工作负载的 nodeSelector 指向新池
kubectl patch deploy web -p '{"spec":{"template":{"spec":{"nodeSelector":{"pool":"v130"}}}}}'
# ③ 滚动更新完成后，缩容旧池
```

好处：**随时可以回退**（旧池还在，改回 nodeSelector 就行）。

代价：升级期间资源翻倍。

## 20.8 一份高可用检查清单

**控制面**
- [ ] 至少 3 个 master，分布在不同的可用区/机架
- [ ] apiserver 前面有 LB/VIP，`--control-plane-endpoint` 指向它
- [ ] etcd 是 3 或 5 节点，独立 SSD
- [ ] etcd 有定时备份，且验证过恢复
- [ ] 证书有监控告警，有自动续期
- [ ] 控制面节点有 taint，不跑业务 Pod

**数据面**
- [ ] 所有服务至少 3 副本
- [ ] 有 `topologySpreadConstraints` 跨节点/跨区打散
- [ ] 有 PDB，且 `minAvailable < replicas`
- [ ] 关键服务 `Guaranteed` QoS
- [ ] 探针配置正确（startup + readiness + liveness）

**数据**
- [ ] 数据库 PVC 用 `Retain` 策略
- [ ] 有 VolumeSnapshot 或应用级备份
- [ ] 备份异地存放
- [ ] **每季度做一次恢复演练**

**流程**
- [ ] 有升级 SOP，且在测试环境演练过
- [ ] 有回滚方案（不只是 `rollout undo`）
- [ ] 有变更窗口和通知机制

::: do 动手试试
用 kind 模拟一次 etcd 备份与恢复：

```bash
kind create cluster --name ha-lab

# ① 制造一些数据
kubectl create deploy important --image=nginx:1.25 --replicas=3
kubectl create cm critical-config --from-literal=key=value

# ② 备份 etcd（kind 的 etcd 在控制面容器里）
docker exec ha-lab-control-plane etcdctl snapshot save /tmp/backup.db \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key

docker cp ha-lab-control-plane:/tmp/backup.db ./etcd-backup.db
ls -lh etcd-backup.db

# ③ 破坏数据
kubectl delete deploy important
kubectl delete cm critical-config

# ④ 恢复（kind 里的恢复流程简化版：直接把数据目录换掉重启）
# 真实环境按 20.3 的步骤做，kind 里可以：
docker cp etcd-backup.db ha-lab-control-plane:/tmp/restore.db
docker exec ha-lab-control-plane etcdctl snapshot restore /tmp/restore.db --data-dir=/var/lib/etcd-restore
# 然后停 etcd、替换数据目录、重启（略，因为 kind 的 etcd 是静态 Pod）
```

**这个实验的真正价值是让你亲手 `snapshot save` 一次**，知道参数长什么样、备份文件多大。真出事的时候不会手忙脚乱。
:::

下一章讲 Operator：什么时候该写、怎么写、以及大部分 Operator 写错在哪。
