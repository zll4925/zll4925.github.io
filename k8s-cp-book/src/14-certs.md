# 第 14 章　证书体系：一年后的那颗定时炸弹

> kubeadm 生成的控制面证书默认有效期 **1 年**，而且**不会自动续期**。这意味着你用 kubeadm 建的集群，会在建成后的第 365 天左右突然全站不可用——`kubectl` 报 `x509: certificate has expired`，所有节点 NotReady，而且你会以为是网络问题。
>
> 这一章把 K8s 的全部证书画成一张图，讲清楚哪些会自动续、哪些不会、以及怎么提前一个月发现。

## 14.1 K8s 的证书全景

```text
┌─────────────────────────────────────────────────────────────────────┐
│                          集群 CA（10 年）                             │
│  /etc/kubernetes/pki/ca.crt + ca.key                                │
│  → 签发：apiserver、kubelet 客户端、front-proxy 之外的几乎所有证书      │
└─────────────────────────────────────────────────────────────────────┘
       │
       ├── apiserver.crt (1 年)            apiserver 服务端证书
       │     用途：kubectl 等客户端验证 apiserver 的身份
       │     续期：kubeadm certs renew apiserver（手动）
       │
       ├── apiserver-kubelet-client.crt (1 年)   apiserver → kubelet 的客户端证书
       │     用途：kubectl logs/exec 时，apiserver 用它访问 kubelet
       │     CN: kube-apiserver-kubelet-client, O: system:masters
       │
       ├── front-proxy-ca.crt (10 年)      聚合层的 CA
       │      └── front-proxy-client.crt (1 年)   apiserver → 聚合 API 的客户端
       │
       ├── etcd/ca.crt (10 年)             etcd 独立的 CA
       │      ├── etcd/server.crt (1 年)    etcd 服务端
       │      ├── etcd/peer.crt (1 年)     etcd 节点间通信
       │      ├── etcd/healthcheck-client.crt (1 年)
       │      └── etcd/apiserver-etcd-client.crt (1 年)
       │
       └── 各节点的 /var/lib/kubelet/pki/kubelet-client-current.pem (1 年，自动轮换)
```

| 证书 | 默认期限 | 自动续期 | 过期后果 |
|---|---|---|---|
| `ca.crt` | 10 年 | ❌ | **全集群崩溃**（要重建所有证书） |
| `ca.key` | 10 年 | ❌ | 同上 |
| `apiserver.crt` | 1 年 | ❌ | kubectl 全部失败，节点 NotReady |
| `apiserver-kubelet-client.crt` | 1 年 | ❌ | `kubectl logs/exec` 失败 |
| `front-proxy-client.crt` | 1 年 | ❌ | metrics-server 等聚合 API 失败 |
| `etcd/server.crt` | 1 年 | ❌ | apiserver 连不上 etcd，**全集群不可用** |
| `etcd/peer.crt` | 1 年 | ❌ | etcd 集群通信失败 |
| `etcd/healthcheck-client.crt` | 1 年 | ❌ | 健康检查失败（影响较小） |
| `etcd/apiserver-etcd-client.crt` | 1 年 | ❌ | apiserver 连不上 etcd |
| `admin.conf` 里的证书 | 1 年 | ❌ | kubectl 失败 |
| `kubelet-client-current.pem` | 1 年 | ✅ **自动** | kubelet 无法上报状态 |
| `kubelet-server-current.pem` | 1 年 | ✅ **自动** | apiserver 无法访问 kubelet |

::: warn 小心踩坑
- **`etcd/server.crt` 过期 = 全集群瘫痪**，因为 apiserver 连不上 etcd 就什么都不能做，连 `kubectl get nodes` 都失败。而这个证书是"隐藏"的，`kubeadm certs check-expiration` 会列出来，但很多人不看。
- **`ca.crt` 过期是灾难性的**。所有证书都要重签，等于重建 PKI。10 年听起来久，但你接手的集群可能已经跑了 9 年。
- **`admin.conf` 里的证书也过期**。它是客户端证书，`kubeadm certs renew all` 会更新，但要记得把 `/etc/kubernetes/admin.conf` 拷到 `~/.kube/config`。
:::

## 14.2 检查：一条命令看清全部

```bash
sudo kubeadm certs check-expiration
```

```text
CERTIFICATE                EXPIRES                  RESIDUAL TIME   CERTIFICATE AUTHORITY   EXTERNALLY MANAGED
admin.conf                 Nov 20, 2025 06:12 UTC   364d            ca                      no
apiserver                  Nov 20, 2025 06:12 UTC   364d            ca                      no
apiserver-etcd-client      Nov 20, 2025 06:12 UTC   364d            etcd-ca                 no
apiserver-kubelet-client   Nov 20, 2025 06:12 UTC   364d            ca                      no
controller-manager.conf    Nov 20, 2025 06:12 UTC   364d            ca                      no
etcd-healthcheck-client    Nov 20, 2025 06:12 UTC   364d            etcd-ca                 no
etcd-peer                  Nov 20, 2025 06:12 UTC   364d            etcd-ca                 no
etcd-server                Nov 20, 2025 06:12 UTC   364d            etcd-ca                 no
front-proxy-client         Nov 20, 2025 06:12 UTC   364d            front-proxy-ca          no
scheduler.conf             Nov 20, 2025 06:12 UTC   364d            ca                      no

CERTIFICATE AUTHORITY   EXPIRES                  RESIDUAL TIME   EXTERNALLY MANAGED
ca                      Nov 18, 2033 06:12 UTC   8y              no
etcd-ca                 Nov 18, 2033 06:12 UTC   8y              no
front-proxy-ca          Nov 18, 2033 06:12 UTC   8y              no
```

**注意 `EXTERNALLY MANAGED` 这一列**：

```text
如果是 yes，说明这个证书是外部管理（比如 kubeadm 的 --external-ca），
kubeadm certs renew 不会处理它，要靠你自己的 PKI 系统续期。
```

## 14.3 续期：三条命令

```bash
# ── 方式一：续所有（推荐，最简单）──
sudo kubeadm certs renew all

# ── 方式二：单独续某一个 ──
sudo kubeadm certs renew apiserver
sudo kubeadm certs renew etcd-server
sudo kubeadm certs renew admin.conf

# ── 方式三：一次性续并设置更长的期限（需要重新生成）──
# kubeadm 不支持改期限，只能重新 init
# 但可以用 openssl 手动签（见 14.5）
```

**续期之后必须做的事**：

```bash
# ① 确认续期成功
sudo kubeadm certs check-expiration | grep -E 'apiserver|etcd-server'

# ② 重启所有控制面组件（静态 Pod 不会自动 reload 证书）
# 方法 A：移动 manifest 目录（kubelet 会删掉 Pod，移回来重建）
sudo mv /etc/kubernetes/manifests /etc/kubernetes/manifests.tmp
sleep 20
sudo mv /etc/kubernetes/manifests.tmp /etc/kubernetes/manifests

# 方法 B：直接重启 kubelet（更粗暴，会重启所有静态 Pod）
# sudo systemctl restart kubelet

# ③ 更新 kubeconfig 到用户目录
sudo cp /etc/kubernetes/admin.conf ~/.kube/config
sudo chown $(id -u):$(id -g) ~/.kube/config

# ④ 验证
kubectl get nodes
kubectl get pods -n kube-system
```

```text
为什么必须重启：
  静态 Pod 的 manifest 是在启动时加载证书的
  证书文件变了，但进程还在用旧的
  → 不重启就等于没续
```

::: warn 小心踩坑
- **`kubeadm certs renew all` 之后不重启组件，证书还是旧的**。这是最常见的"续了但还是报过期"。
- **`apiserver.crt` 的 SAN 里必须有 VIP**。如果集群建好后改了 VIP 或者换了域名，续期时要用 `--apiserver-cert-extra-sans`。否则续期后的证书不含新地址，kubectl 会报 `certificate is valid for ..., not for 新地址`。
- **整个续期过程 apiserver 会短暂不可用**（每个组件重启约 10-20 秒）。3 个 master 逐个做影响很小；单 master 会有 1-2 分钟中断。
:::

## 14.4 自动化：让证书永不过期

### 方案 A：CronJob 定期续期（最实用）

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: cert-renew
  namespace: kube-system
spec:
  # 每月 1 日 03:00
  schedule: "0 3 1 * *"
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      template:
        spec:
          hostNetwork: true
          nodeSelector:
            node-role.kubernetes.io/control-plane: ""
          tolerations:
          - key: node-role.kubernetes.io/control-plane
            effect: NoSchedule
          containers:
          - name: renew
            image: registry.k8s.io/kubeadm:1.29.0     # 用对应版本
            command: ["/bin/sh", "-c"]
            args:
            - |
              set -e
              echo "=== before ==="
              kubeadm certs check-expiration
              # 剩余时间少于 60 天才续
              kubeadm certs renew all
              echo "=== after ==="
              kubeadm certs check-expiration
            securityContext:
              privileged: true
            volumeMounts:
            - name: pki
              mountPath: /etc/kubernetes/pki
            - name: kubeconfig
              mountPath: /etc/kubernetes
            - name: kubelet
              mountPath: /var/lib/kubelet
          volumes:
          - name: pki
            hostPath:
              path: /etc/kubernetes/pki
          - name: kubeconfig
            hostPath:
              path: /etc/kubernetes
          - name: kubelet
            hostPath:
              path: /var/lib/kubelet
          restartPolicy: OnFailure
```

```text
注意：这个 CronJob 只能跑在一个控制面节点上（nodeSelector）
     多 master 集群需要在每个 master 上都跑一次续期
     → 更简单的方式：在每个 master 上配 systemd timer
```

### 方案 B：systemd timer（更可靠）

```ini
# /etc/systemd/system/kubeadm-cert-renew.service
[Unit]
Description=Renew Kubernetes certificates
After=kubelet.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/renew-certs.sh
```

```bash
# /usr/local/bin/renew-certs.sh
#!/bin/bash
set -euo pipefail

LOG=/var/log/cert-renew.log
DAYS_THRESHOLD=60

log() { echo "[$(date -Is)] $*" >> $LOG; }

# 找最近的到期时间
MIN_DAYS=$(kubeadm certs check-expiration 2>/dev/null | \
  awk '/^(apiserver|apiserver-etcd-client|etcd-server|admin\.conf)/ {
    if (match($0, /[0-9]+d/)) {
      d = substr($0, RSTART, RLENGTH-1) + 0
      if (min == "" || d < min) min = d
    }
  } END { print (min == "" ? 365 : min) }')

log "minimum residual: ${MIN_DAYS}d"

if [ "$MIN_DAYS" -lt "$DAYS_THRESHOLD" ]; then
  log "renewing certificates..."
  kubeadm certs renew all >> $LOG 2>&1
  log "restarting control plane components..."
  mv /etc/kubernetes/manifests /etc/kubernetes/manifests.renew
  sleep 20
  mv /etc/kubernetes/manifests.renew /etc/kubernetes/manifests
  log "done"
else
  log "no renew needed"
fi
```

```ini
# /etc/systemd/system/kubeadm-cert-renew.timer
[Unit]
Description=Daily cert renewal check

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now kubeadm-cert-renew.timer
sudo systemctl list-timers | grep cert
```

### 方案 C：kubeadm 的 `--certificate-validity`（重新 init 时用）

```bash
# 如果一开始就建，可以先改 kubeadm-config 把期限拉长到 10 年
# 但：这需要重建集群，不适用于存量集群
# 而且不建议——1 年续一次是好的安全实践
```

```yaml
# kubeadm-config.yaml（首次 init 用）
apiVersion: kubeadm.k8s.io/v1beta3
kind: ClusterConfiguration
certificatesDir: /etc/kubernetes/pki
# 注意：kubeadm 不支持直接配期限，需要改源码或手动签
```

```text
实际做法：
  kubeadm 没有直接配置证书期限的参数（1.28 之后有 --certificate-validity，
  但仅对 kubelet 证书有效）。
  控制面证书要改期限只能手动 openssl 签（见 14.5），
  或者直接接受"1 年 + 自动续期"。
```

## 14.5 手动签发与自定义 SAN

```bash
# ── 场景：apiserver 证书要加新的 SAN（换了 VIP 或加了域名）──
# 最简做法：续期时加参数
sudo kubeadm certs renew apiserver --apiserver-cert-extra-sans=10.0.0.100,k8s.example.com

# 但注意：这个参数需要写进 kubeadm-config 才能持久化
kubectl -n kube-system edit configmap kubeadm-config
# data.ClusterConfiguration 下加：
#   apiServer:
#     certSANs:
#     - 10.0.0.100
#     - k8s.example.com
#     - 10.0.0.1
#     - 10.0.0.2
#     - 10.0.0.3
```

```bash
# 更彻底：用 openssl 手动签一个 10 年的证书
# ① 准备 CSR
cat > /tmp/apiserver-csr.json <<EOF
{
  "CN": "kube-apiserver",
  "hosts": [
    "10.96.0.1",
    "127.0.0.1",
    "10.0.0.1", "10.0.0.2", "10.0.0.3",
    "10.0.0.100",
    "kubernetes", "kubernetes.default",
    "kubernetes.default.svc", "kubernetes.default.svc.cluster.local",
    "k8s.example.com"
  ],
  "key": { "algo": "rsa", "size": 2048 },
  "names": [{ "O": "system:masters" }]
}
EOF

# ② 用 CA 签（3650 天）
sudo cfssl gencert \
  -ca=/etc/kubernetes/pki/ca.crt \
  -ca-key=/etc/kubernetes/pki/ca.key \
  -config=<(echo '{"signing":{"default":{"expiry":"87600h","usages":["signing","key encipherment","server auth","client auth"]}}}') \
  -profile=server \
  /tmp/apiserver-csr.json | cfssljson -bare /tmp/apiserver

# ③ 替换
sudo cp /etc/kubernetes/pki/apiserver.crt /etc/kubernetes/pki/apiserver.crt.bak
sudo cp /etc/kubernetes/pki/apiserver.key /etc/kubernetes/pki/apiserver.key.bak
sudo cp /tmp/apiserver.pem /etc/kubernetes/pki/apiserver.crt
sudo cp /tmp/apiserver-key.pem /etc/kubernetes/pki/apiserver.key
sudo chmod 600 /etc/kubernetes/pki/apiserver.key
```

```bash
# ── 验证 SAN 是否包含全部需要地址 ──
sudo openssl x509 -in /etc/kubernetes/pki/apiserver.crt -noout -text | \
  grep -A3 'Subject Alternative Name'
```

```text
必须包含的：
  ① kubernetes 的内部 Service IP（默认 10.96.0.1）
  ② 每个 master 的 IP
  ③ VIP
  ④ kubernetes / kubernetes.default / kubernetes.default.svc /
     kubernetes.default.svc.cluster.local
  ⑤ 如果有域名访问，加域名

少任何一个，对应的客户端就会报：
  x509: certificate is valid for A, B, C, not for D
```

## 14.6 一个真实的证书事故复盘

```text
时间：集群建成后的第 367 天，凌晨 02:14
现象：
  值班收到告警：多个业务 Pod 被重调度、部分服务 5xx
  登录后发现：所有节点 NotReady

排查过程（踩的坑）：

02:20  以为网络问题
      → ping 通、telnet 6443 通（TCP 层正常，所以更迷惑）
      → 实际上 TLS 握手失败，telnet 看不出

02:28  以为是 etcd 挂了
      → ssh 到 master 上 systemctl status kubelet → running
      → docker ps / crictl ps → 容器都活着
      → 但 kubectl get nodes → "Unable to connect to the server:
         x509: certificate has expired or is not yet valid"

02:32  确认是证书过期
      → kubeadm certs check-expiration
      → 所有 1 年期的证书都过期了（367 天）

02:35  执行续期
      → kubeadm certs renew all 成功
      → 但 kubectl 还是失败！

02:42  发现两个问题：
      ① 组件没重启（静态 Pod 还用旧证书）
      ② ~/.kube/config 里的客户端证书没更新
      （renew all 只更新 /etc/kubernetes/admin.conf，
       不会自动同步到 ~/.kube/config）

02:50  重启静态 Pod + 复制 kubeconfig
      → apiserver 恢复

02:55  但节点还是 NotReady
      → kubelet 的客户端证书（kubelet-client-current.pem）也过期了
      → 而且因为长期连不上 apiserver，自动续期一直失败
      → 必须手动 rotate

03:10  在每个节点上手动轮换 kubelet 证书
      → kubeadm kubelet 的证书轮换需要删掉旧的 pki 文件让 kubelet 重新申请
      → 但 kubelet 起不来就申请不了 → 死循环

03:25  最终方案：删掉 kubelet 的 pki 目录，让它用 bootstrap token 重新加入
      → 每个节点手工执行，100 个节点

05:40  完全恢复

总停机：3 小时 26 分钟
根因：没有人监控证书到期时间
直接损失：一次大规模故障 + 5 小时人力
```

```text
这个案例里最关键的三个教训：

① 证书过期时，TCP 端口是通的，telnet/ping 都正常
   → 不要用 telnet 判断 apiserver 是否可用
   → 用 curl -k https://.../readyz（-k 跳过验证，能测出 TCP+TLS 通不通）
   → 用 curl https://.../readyz（不带 -k，能测出证书是否有效）

② kubelet 的自动轮换依赖它自己能连上 apiserver
   一旦 apiserver 的证书过期超过轮换窗口，kubelet 也续不了
   → 形成死锁
   → 所以 apiserver 证书的续期必须提前，不能等到过期

③ 续期后必须：
   - 重启静态 Pod（或 kubelet）
   - 更新所有 kubeconfig
   - 检查每个 worker 的 kubelet 证书
```

## 14.7 监控：提前 60 天发现

```yaml
# Prometheus 的 blackbox probe（最简单的方案）
- job_name: kubernetes-apiserver-cert
  metrics_path: /probe
  params:
    module: [http_2xx]
  static_configs:
  - targets:
    - https://10.0.0.100:6443/readyz
  relabel_configs:
  - source_labels: [__address__]
    target_label: __param_target
  - target_label: __address__
    replacement: blackbox-exporter:9115
```

```promql
# 证书剩余天数（blackbox 的 ssl 指标）
(probe_ssl_earliest_cert_expiry - time()) / 86400

# 告警规则
- alert: K8sCertExpiringSoon
  expr: (probe_ssl_earliest_cert_expiry - time()) / 86400 < 60
  for: 1h
  labels:
    severity: warning
  annotations:
    summary: "证书 {{ $labels.instance }} 将在 {{ $value }} 天后过期"

- alert: K8sCertExpiringCritical
  expr: (probe_ssl_earliest_cert_expiry - time()) / 86400 < 14
  for: 10m
  labels:
    severity: critical
```

```bash
# 不用 Prometheus 的最简方案：每天 cron + 微信/钉钉告警
#!/bin/bash
# /usr/local/bin/cert-alert.sh
DAYS=$(kubeadm certs check-expiration 2>/dev/null | \
  awk '/^(apiserver|etcd-server|admin\.conf)/ {
    if (match($0, /[0-9]+d/)) {
      d = substr($0, RSTART, RLENGTH-1) + 0
      if (min == "" || d < min) min = d
    }
  } END { print min+0 }')

if [ "$DAYS" -lt 30 ]; then
  curl -s -X POST "https://oapi.dingtalk.com/robot/send?access_token=xxx" \
    -H 'Content-Type: application/json' \
    -d "{\"msgtype\":\"text\",\"text\":{\"content\":\"K8s 证书剩余 ${DAYS} 天，请续期\"}}"
fi
```

## 14.8 一次性解决：从"管理证书"到"不管证书"

```text
根本方案：用外部 PKI + 自动轮换

① 用 cert-manager 管理控制面证书（可行但复杂）
   → 需要把 kubeadm 的证书目录交给 cert-manager
   → 不推荐（耦合太深）

② 用 kubeadm 的 external CA 模式
   → 自己在外部 CA 签，kubeadm 只引用
   → 续期由外部 PKI 系统负责
   → 适合有成熟 PKI 的企业

③ 用托管的控制面
   → 云厂商负责（最省心）
   → 但 kubelet 的证书还是要自己管

④ 最简单也最有效：定期自动续 + 监控
   → 就是 14.4 的方案
   → 投入产出比最高
```

::: tip 一句话记住
证书问题是**唯一一种“只要你不做任何事，就一定会发生”** 的故障。
解决它不需要高深技术，只需要：**一个每天跑的检查脚本 + 一个提前 60 天的告警 + 一个自动续期**。
三样加起来不超过 50 行代码，能省掉一次 3 小时的全站故障。
:::

::: note 补充说明
`kubeadm certs renew all` 之后，`/etc/kubernetes/*.conf` 会被更新，但 `~/.kube/config`、CI 系统里的 kubeconfig、各 Operator 挂载的 kubeconfig 都不会自动更新。它们里面嵌的是**客户端证书**（或者指向文件），所以续期后一定要检查所有使用 kubeconfig 的地方。推荐把 kubeconfig 改成"引用文件"而不是"内嵌证书"，这样一个地方更新就全生效。
:::

::: do 动手试试
```bash
# 1. 立刻检查（最重要的一条命令）
sudo kubeadm certs check-expiration

# 2. 看 apiserver 证书的 SAN
sudo openssl x509 -in /etc/kubernetes/pki/apiserver.crt -noout -text | \
  grep -A2 'Subject Alternative Name'

# 3. 测证书是否有效（不带 -k）
curl https://10.0.0.100:6443/readyz
# 如果报证书错误 → 证书有问题
curl -k https://10.0.0.100:6443/readyz
# 如果 -k 能通不带 -k 不通 → 纯粹是证书问题

# 4. 检查 kubelet 证书
for n in $(kubectl get nodes -o jsonpath='{.items[*].metadata.name}'); do
  echo -n "$n: "
  ssh $n "sudo openssl x509 -in /var/lib/kubelet/pki/kubelet-client-current.pem -noout -enddate" 2>/dev/null || echo "无法访问"
done

# 5. 看看集群建了多久（估算证书年龄）
kubectl get ns kube-system -o jsonpath='{.metadata.creationTimestamp}'
# 加上 365 天就是这个集群的"死亡日期"

# 6. 装一个每天检查的 cron
sudo tee /etc/cron.daily/k8s-cert-check <<'EOF'
#!/bin/bash
kubeadm certs check-expiration 2>/dev/null | \
  awk 'NR>1 && /\// {print}' | \
  logger -t k8s-cert
EOF
sudo chmod +x /etc/cron.daily/k8s-cert-check
```
:::
