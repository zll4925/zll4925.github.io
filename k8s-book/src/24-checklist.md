# 第 24 章　上线检查清单与面试题库

这一章把全书浓缩成两份可以直接用的东西：**上生产前必须过的检查表**，和**四十道高频问题**。

## 24.1 上线检查清单

按"出问题的概率 × 后果"排序。打勾之前不要上生产。

### A. 工作负载（最容易出事）

- [ ] 所有容器都写了 `resources.requests`（没有的话调度器无法工作）
- [ ] 内存 `limits` 已设，且是 P99 峰值 × 1.2
- [ ] CPU 没有设过小的 limit（避免节流毛刺），或设成 requests 的 3 倍以上
- [ ] `replicas >= 2`（单副本等于没有高可用）
- [ ] 有 `startupProbe`（慢启动应用必须）
- [ ] `readinessProbe` 检查的是"能否接流量"，不是"进程是否活着"
- [ ] `livenessProbe` 只检查自身，**不查数据库**
- [ ] `terminationGracePeriodSeconds` > `preStop` 的 sleep + 应用优雅退出时间
- [ ] 配了 `preStop`（解决发布时 502）
- [ ] 有 `topologySpreadConstraints`（跨节点/跨区打散）
- [ ] `strategy.rollingUpdate.maxUnavailable` 不是 100%
- [ ] 有 PDB，且 `minAvailable < replicas`
- [ ] 镜像 tag 是明确的版本号，不是 `latest`
- [ ] `imagePullPolicy` 是 `IfNotPresent`（配合明确 tag）

### B. 配置与密钥

- [ ] 配置在 ConfigMap/Secret 里，不在镜像里
- [ ] 没有用 `subPath` 挂载需要热更新的配置
- [ ] 配置变更能触发滚动更新（checksum 注解 / Reloader）
- [ ] 密码不在 Git 里（SealedSecret / ExternalSecret）
- [ ] `imagePullSecrets` 挂在 ServiceAccount 上
- [ ] 不需要访问 apiserver 的 Pod 设了 `automountServiceAccountToken: false`

### C. 网络

- [ ] Service 的 `targetPort` 和容器端口一致
- [ ] Ingress 配了 `proxy-body-size`（默认 1m 会挡上传）
- [ ] Ingress 配了合理的超时（默认 60s）
- [ ] TLS 证书自动续期（cert-manager）
- [ ] 有 NetworkPolicy（至少数据库层默认拒绝）
- [ ] 配了 egress 策略的，放行了 DNS（53 端口）
- [ ] `externalTrafficPolicy` 选择正确（要真实 IP 就用 Local，且每节点都有 Pod）

### D. 存储

- [ ] 有状态服务用 StatefulSet，不是 Deployment + 共享 PVC
- [ ] 数据库的 StorageClass 用 `Retain`
- [ ] StorageClass 有 `allowVolumeExpansion: true`
- [ ] 跨 AZ 集群的 StorageClass 用 `WaitForFirstConsumer`
- [ ] 非 root 容器配了 `fsGroup`
- [ ] 大卷配了 `fsGroupChangePolicy: OnRootMismatch`
- [ ] 有备份，且**验证过恢复**

### E. 安全

- [ ] Namespace 有 PSA label（生产 `restricted`）
- [ ] 没有 `privileged: true` 的业务 Pod
- [ ] 没有挂 `docker.sock`
- [ ] 容器 `runAsNonRoot: true`
- [ ] `capabilities.drop: ["ALL"]`
- [ ] `seccompProfile: RuntimeDefault`
- [ ] RBAC 没有 `*` 通配
- [ ] `cluster-admin` 绑定数 < 5
- [ ] etcd 开了加密 at rest
- [ ] 镜像扫描无高危漏洞

### F. 可观测

- [ ] 有 metrics（应用暴露 `/metrics`，或至少有 cAdvisor + KSM）
- [ ] 日志是结构化 JSON，输出到 stdout
- [ ] 日志已外置（Loki/ES），不会随 Pod 删除而丢失
- [ ] Events 已外置
- [ ] 有告警规则（至少：Pod 重启、节点 NotReady、磁盘、内存接近 limit）
- [ ] 告警有接收人，且演练过
- [ ] 有 Grafana 看板，且支持按 Namespace 筛选

### G. 集群

- [ ] 3 个 master，etcd 是奇数个
- [ ] etcd 有定时备份，备份在异地
- [ ] 证书有效期有监控，有自动续期
- [ ] 控制面节点有 taint，不跑业务
- [ ] 有 system 节点池（CoreDNS/CNI 独立）
- [ ] kubelet `readOnlyPort=0`、`anonymous-auth=false`
- [ ] 节点有磁盘预留（`--system-reserved`）
- [ ] 有 Cluster Autoscaler 或容量预警

### H. 流程

- [ ] 部署走 GitOps 或 CI，不手工 `kubectl apply`
- [ ] 有回滚方案，且演练过
- [ ] 有变更记录（Git 历史 + 发布单）
- [ ] 有 on-call 和升级路径
- [ ] 有故障演练记录（至少做过一次"杀掉一个节点"）

::: warn 这份清单最容易被跳过的三项
1. **"验证过恢复"**——90% 的团队有备份，但只有 10% 验证过能恢复。备份不验证等于没有。
2. **"配了 preStop"**——不做这个，每次发布都会有一批 502，但因为是"偶发"，经常被忽略。
3. **"egress 放行 DNS"**——配了 NetworkPolicy 之后服务突然解析不了域名，报错信息看起来完全不像网络问题。
:::

## 24.2 四十道高频问题

按主题分组。每题给"一句话答案 + 展开要点"，用来快速自检。

### 架构与原理（1～8）

**1. K8s 的核心设计思想是什么？**
声明式 API + 控制器模式（调谐循环）。你声明期望状态，控制器持续对比实际状态并修正。所有组件都是这个模式的实例。

**2. 一个 Pod 从 `kubectl apply` 到运行，经过哪些步骤？**
apiserver（认证→鉴权→准入→写 etcd）→ 控制器创建 RS/Pod → scheduler 绑定节点 → kubelet 建沙箱→配网→挂盘→起容器 → 探针通过 → 汇报 status。

**3. apiserver 挂了，正在运行的 Pod 会怎样？**
继续运行。因为容器已经在节点上跑着，kubelet 本地有配置。受影响的是"变更类操作"：扩容、发布、自愈都会停。

**4. etcd 为什么必须用奇数个节点？**
Raft 需要多数派（quorum）。3 节点容忍 1 台故障，4 节点也只能容忍 1 台（需要 3 票），所以偶数没有收益。

**5. `spec` 和 `status` 为什么要分开？**
spec 是用户意图，status 是系统汇报。分开后控制器改状态不会覆盖用户意图，"对答案"才有明确的两端。

**6. `resourceVersion` 和 `generation` 的区别？**
`resourceVersion` 每次写入都变（乐观锁、watch 断点）；`generation` 只有 spec 变才递增（判断控制器是否处理完最新配置）。

**7. 为什么要有 ReplicaSet 这一层？**
为了同时保留多个版本的 Pod 模板，支撑滚动更新和秒级回滚。`rollout undo` 就是把旧 RS 扩回去。

**8. CRD 和 CR 的区别？**
CRD 是"类型定义"（注册一个新的 kind），CR 是这个类型的"实例"。CRD 只提供存储和校验，行为要靠控制器。

### 工作负载（9～16）

**9. Deployment 和 StatefulSet 的核心区别？**
Pod 是否有稳定标识。StatefulSet 有有序名字（`db-0`）、稳定 DNS、独立 PVC、串行启停。Deployment 的 Pod 是随机名、可互换的。

**10. 滚动更新的 `maxSurge` 和 `maxUnavailable` 怎么设？**
核心服务用 `maxSurge: 1, maxUnavailable: 0`（不掉容量）；资源紧张用 `0/1`（省资源但会降容量）。默认 25%/25% 太激进。

**11. `requests` 和 `limits` 的本质区别？**
requests 是调度依据 + 保障下限；limits 是运行上限。CPU 超 limit 被节流（不死），内存超 limit 被 OOMKill（137）。

**12. 为什么不建议给延迟敏感服务设 CPU limit？**
会导致节流，产生 P99 毛刺，而且节点有空闲 CPU 也用不上。用 ResourceQuota 和节点隔离来控制总量更合理。

**13. QoS 三个等级和驱逐顺序？**
Guaranteed（requests==limits，最后被杀）> Burstable（有 requests，中间）> BestEffort（什么都没设，最先被杀）。

**14. 三种探针的区别？**
startup 通过前其他探针不生效（给慢启动留时间）；readiness 失败只摘流量不重启；liveness 失败会重启容器。

**15. initContainer 和 sidecar 的区别？**
init 在主容器前串行执行，必须全部成功；sidecar 和主容器并行，生命周期相同。1.29+ 支持"原生 sidecar"（init 容器 + `restartPolicy: Always`），解决 Job 不完成的问题。

**16. PDB 保护什么？**
只保护**自愿中断**（drain、升级、CA 缩容）。节点宕机、OOM 驱逐这些非自愿中断不受 PDB 约束。

### 调度（17～21）

**17. 调度器的两个阶段？**
Filter（排除不满足硬约束的节点）+ Score（给剩下的打分选最优）。全部被过滤就 Pending，原因写在 Event 里。

**18. `nodeSelector` 和 `nodeAffinity` 的区别？**
nodeSelector 是简单的等值匹配；nodeAffinity 支持 In/NotIn/Exists 等操作符，且分硬性（required）和软性（preferred）。

**19. 污点和容忍的方向？**
污点是节点"拒绝"Pod（NoSchedule/PreferNoSchedule/NoExecute），容忍是 Pod"接受"污点。**容忍不等于绑定**，要专用节点还得加 nodeAffinity。

**20. `podAntiAffinity` 和 `topologySpreadConstraints` 怎么选？**
优先用 topologySpread：表达能力更强（控制 maxSkew）、性能更好、滚动更新更平滑。硬反亲和容易导致 Pending 和发布卡死。

**21. "有资源却 Pending"的四个原因？**
资源碎片、requests 账面占满但实际不用、hostPort 冲突、PVC 的节点亲和冲突。

### 网络（22～28）

**22. K8s 网络模型的四条要求？**
Pod 之间可直连（不 NAT）、节点可直连 Pod、Pod 看到的 IP 就是别人看到的 IP、Pod IP 全局唯一。

**23. ClusterIP 为什么 ping 不通？**
它是虚拟 IP，没有网卡持有。iptables 规则只匹配了 TCP/UDP 端口，ICMP 没有 DNAT，所以找不到目的地。

**24. kube-proxy 的 iptables 和 IPVS 模式区别？**
iptables 是线性链表，规则多则慢，只有随机负载均衡；IPVS 是哈希表，O(1)，支持多种算法和会话保持。Service 超过 1000 个建议切 IPVS。

**25. `port`、`targetPort`、`nodePort` 分别是什么？**
port 是 Service 的端口；targetPort 是容器端口；nodePort 是节点上暴露的端口（30000-32767）。

**26. 为什么 Service 的 Endpoints 会为空？**
selector 和 Pod 的 label 不匹配，或者 Pod 没 Ready（readiness 失败）。注意手动改 label 会导致流量瞬间中断。

**27. "偶发 5 秒超时"最可能是什么？**
DNS。`ndots:5` 让外部域名先走 search 列表，前几次查询被转发到不通的上游，glibc 默认 5 秒超时。

**28. Ingress 502 和 504 的区别？**
502 是后端响应非法（崩了、协议不匹配、连接被重置）；504 是后端超时（慢、超时设置太短、连接池耗尽）。

### 存储（29～32）

**29. PV、PVC、StorageClass 的关系？**
StorageClass 是"存储类型模板"，PVC 是"申请单"，PV 是"实际分配的存储"。动态供给时由 CSI 根据 SC 自动创建 PV。

**30. RWO 到底限制什么？**
限制**节点**，不是 Pod。同节点的多个 Pod 可以同时挂载同一个 RWO 卷；跨节点会 `Multi-Attach error`。

**31. StatefulSet 的 PVC 在删 Pod 时会删吗？**
不会。这是刻意设计——数据不能因为一次重启就丢。但删 **Namespace** 会连 PVC 一起删（这是生产数据丢失的头号原因）。

**32. `WaitForFirstConsumer` 解决什么问题？**
跨可用区集群里，PVC 在 Pod 调度之前创建可能落在错误的 AZ，导致 Pod 挂不上盘。这个模式让 PV 在 Pod 调度后才分配。

### 安全（33～36）

**33. RBAC 的四个对象？**
Role（ns 内权限）、ClusterRole（集群级/可复用权限集）、RoleBinding（ns 内绑定）、ClusterRoleBinding（全局绑定）。RoleBinding 可以引用 ClusterRole，效果是"只在这个 ns 内授予"。

**34. 为什么"能创建 Pod"约等于"节点 root"？**
因为可以创建带 `hostPath: /`、`privileged: true`、`hostPID: true` 的 Pod，进去就 `chroot` 到宿主机。这就是 PSA 存在的意义。

**35. PSA 的三个级别？**
privileged（几乎全放开）、baseline（禁止明显的危险配置）、restricted（必须非 root、drop ALL caps、seccomp、只读根文件系统）。

**36. Secret 是加密的吗？**
不是，只是 base64。要真正保护需要：etcd 加密 at rest + 收紧 RBAC + 外部密钥管理（Vault/ESO）+ 不提交到 Git。

### 排障（37～40）

**37. Pod 一直 Pending 怎么查？**
`kubectl describe pod` 看 Events 最后一句。常见：资源不足、污点、亲和性、PVC 节点冲突。

**38. CrashLoopBackOff 怎么定位？**
看退出码：137 是 OOM/被杀、1 是应用错、127 是命令不存在、0 是跑完就退。配合 `logs --previous` 看上一次的日志。

**39. 集群整体变慢，第一个看什么？**
etcd 的 fsync 延迟（`etcd_disk_wal_fsync_duration_seconds`）。它决定了所有写操作的延迟，慢了会导致 apiserver 慢 → 节点 NotReady → 控制器失效。

**40. 线上服务挂了，第一件事做什么？**
先止血（回滚/扩容/切流量），**不要先查根因**。同时采集现场（describe、logs、events）以便事后分析。30 分钟定位不到就升级。

## 24.3 三个"反问式"问题

面试官常问"你遇到过最难的问题是什么"。用这三个角度答，比罗列故障更有说服力：

**① 讲"排查过程"，不要只讲"结论"**
> "服务偶发 502，我们一开始以为是 Ingress 的问题，查了半小时没有结论。后来我注意到 502 的间隔正好是 5 分钟一次，怀疑是 DNS 缓存过期，`tcpdump` 抓包确认了两次 DNS 查询超时。根因是 `ndots:5` + 上游 DNS 不通。"

**② 讲"如何防止再发生"**
> "修完之后我们做了三件事：所有 Pod 加 `ndots:2`、装 NodeLocal DNSCache、加了一条'DNS 查询 P99 > 1s'的告警。"

**③ 讲"当时的取舍"**
> "我们本来想直接改 CoreDNS 的全局配置，但那会影响所有服务，风险太大。最后选择在 Pod 级别覆盖 `dnsConfig`，先在新服务上线，老服务逐步迁移。"

::: do 动手试试
用这份清单审视你自己的项目（如果没有，就用第 25 章的实验环境）：

```bash
# ① 检查有没有 Pod 缺 resources
kubectl get pod -A -o json | jq -r '
  .items[] | select(.status.phase=="Running") |
  . as $p | .spec.containers[] |
  select(.resources.requests == null) |
  "\($p.metadata.namespace)/\($p.metadata.name) / \(.name)"'

# ② 检查有没有用 latest 的
kubectl get pod -A -o json | jq -r '
  .items[] | . as $p | .spec.containers[] |
  select(.image | endswith(":latest") or (contains(":") | not)) |
  "\($p.metadata.namespace)/\($p.metadata.name): \(.image)"'

# ③ 检查 PDB 覆盖情况
kubectl get pdb -A
kubectl get deploy -A | wc -l

# ④ 检查证书到期
kubeadm certs check-expiration 2>/dev/null || echo "非 kubeadm 集群"

# ⑤ 检查没有 PSA 标签的 Namespace
kubectl get ns -o json | jq -r '
  .items[] | select(.metadata.labels["pod-security.kubernetes.io/enforce"] == null) |
  .metadata.name'
```

这五条命令能在 1 分钟内给你一份"技术债清单"。**建议每个月跑一次。**
:::

下一章是八个可以动手做的实验，从"装一个集群"到"写一个 Operator"。
