# 第 21 章　一次 47 分钟的控制面事故复盘

> 这是全书唯一一次完整的事故复盘。从 20:14 的第一个告警，到 21:01 完全恢复，中间有 6 个错误判断、3 个错过的时间窗口。这篇复盘的目的不是展示"正确的排查"，而是展示**真实排查中的犹豫、误判和代价**。

## 21.1 事故概览

```text
集群：3 master（堆叠 etcd）+ 240 worker
业务：核心交易系统，日均订单 80 万
时间：2024-09-12 20:14 — 21:01（47 分钟）
影响：全站不可用 38 分钟，订单损失约 2.1 万单
根因：etcd 所在磁盘的 RAID 卡缓存电池失效
```

```text
时间线总览：

20:14  Grafana 告警：apiserver 5xx 错误率 3.2%
20:16  用户反馈：下单页面报错
20:19  值班登录，kubectl get nodes 超时
20:22  ⚠️ 错误判断 1：以为是网络问题
20:28  ⚠️ 错误判断 2：重启了 apiserver
20:33  ⚠️ 错误判断 3：试图重启 etcd（失败）
20:37  ✅ 找到根因：etcd fsync 延迟 820ms
20:41  ✅ 决定：切到备用磁盘（但 RAID 卡不支持在线换盘）
20:48  ✅ 决定：单节点恢复（--force-new-cluster）
20:56  集群可写
21:01  业务恢复
```

## 21.2 详细时间线

### 20:14 — 第一个告警

```text
告警内容：
  [P2] apiserver 5xx 错误率 3.2%（阈值 0.1%）

同时期有另外 4 个告警被触发：
  - 节点 NotReady 数 12
  - Pod Pending 数 47
  - kubelet 上报失败
  - 业务接口错误率上升

值班的判断：
  5 个告警同时来 → 大概率是控制面问题（正确）
  但值班的第一反应是"先看是不是网络"（错误）
```

```text
✅ 正确的第一反应应该是：
   立刻跑一分钟健康检查（第 20.1 节）
   而不是先猜

❌ 实际做的：
   ping、telnet、看交换机端口
   → 花了 8 分钟，什么都没发现
```

### 20:19 — 登录集群

```bash
$ kubectl get nodes
Unable to connect to the server: net/http: TLS handshake timeout
```

```text
❌ 关键误判：
   "TLS handshake timeout" 看起来像网络问题
   实际是 apiserver 在等 etcd，握手阶段就卡住了
   （apiserver 的 TLS 握手要查 etcd 的认证信息？不是，
    是 apiserver 已经满负荷，新连接排不上）
```

```bash
# 值班接下来做的（部分正确，但没深入）
$ kubectl -n kube-system get pods
# 超时

$ ssh master-1
$ sudo crictl ps | grep apiserver
# 容器在 Running

$ sudo journalctl -u kubelet --since '10 min ago' | tail -20
# 大量 "PLEG is not healthy"
# 误判：以为是 PLEG 问题（这是症状不是原因）
```

### 20:22 — 第一次错误判断：网络

```text
值班判断：master 之间的网络有问题
动作：
  ① 在 master-1 上 ping master-2、master-3  → 通
  ② telnet 2379 → 通（TCP 层通，所以看起来正常）
  ③ 改了一个 iptables 规则（无意义，但"做了点什么"）

代价：8 分钟
```

```text
✅ 正确的做法：
   telnet 通不代表服务正常
   应该用：
   curl -k https://127.0.0.1:2379/health        # -k 跳过证书
   curl --cacert ... https://127.0.0.1:2379/health   # 带证书
   etcdctl endpoint health                       # 最直接

   如果当时跑了 etcdctl endpoint health，会立刻看到：
   https://127.0.0.1:2379 is unhealthy: failed to commit proposal:
   Etcdserver: request timed out, possibly due to previous leader failure
   → 一步定位
```

### 20:28 — 第二次错误判断：重启 apiserver

```text
值班动作：
  sudo mv /etc/kubernetes/manifests/kube-apiserver.yaml /tmp/
  sleep 30
  sudo mv /tmp/kube-apiserver.yaml /etc/kubernetes/manifests/

结果：
  apiserver 重启后仍然 5xx
  而且现在 3 个 apiserver 都重启过了（如果都做了）

代价：5 分钟 + 把"仅存的可用副本"也搞掉了
```

```text
❌ 为什么错：
   apiserver 是无状态的，重启它不会解决它依赖的问题
   重启的唯一效果是：让所有 watch 断连 → 所有 controller 重新 list
   → 进一步加大 etcd 压力

   这是"重启治百病"思维在控制面上的典型失败。
```

### 20:33 — 第三次错误判断：重启 etcd

```text
值班动作：
  sudo mv /etc/kubernetes/manifests/etcd.yaml /tmp/
  # 结果 etcd 起不来了（因为 quorum）
  sudo mv /tmp/etcd.yaml /etc/kubernetes/manifests/

代价：4 分钟（幸好没造成永久损伤）
```

```text
❌ 为什么错：
   3 节点的 etcd，重启一个节点不会导致 quorum 丢失（还有 2 个）
   所以这次重启本身是安全的
   
   但：重启后那个节点要追日志（catch up），会进一步加大磁盘压力
   → 让本来就很慢的磁盘更慢

✅ 正确做法：
   在不知道根因的情况下，不要动任何组件
   先只做"只读"的排查
```

### 20:37 — 找到根因

```bash
# 终于有人想起了 etcd 的指标
$ sudo etcdctl --endpoints=https://127.0.0.1:2379 \
    --cacert=/etc/kubernetes/pki/etcd/ca.crt \
    --cert=/etc/kubernetes/pki/etcd/server.crt \
    --key=/etc/kubernetes/pki/etcd/server.key \
    endpoint status -w table
```

```text
+------------------------+------------------+---------+---------+-----------+------------+
|        ENDPOINT        |        ID        | VERSION | DB SIZE | IS LEADER | RAFT TERM  |
+------------------------+------------------+---------+---------+-----------+------------+
| https://10.20.1.11:2379| 8211f1d0f64f3269 |  3.5.9  | 1.2 GB  |    true   |    187     |
| https://10.20.1.12:2379| 91bc3c398fb3c146 |  3.5.9  | 1.2 GB  |   false   |    187     |
| https://10.20.1.13:2379| fd422379fda50e48 |  3.5.9  | 1.1 GB  |   false   |    183     |
+------------------------+------------------+---------+---------+-----------+------------+
```

```text
注意三个信号：
① RAFT TERM = 187，但 master-3 是 183
   → 说明发生过多次 leader 切换（正常集群 term 应该很小）
② DB SIZE 1.2 GB / quota 2 GB = 60%
   → 不在紧急区
③ IS LEADER 只有一个 true
   → quorum 还在
```

```bash
# 看具体的 fsync 延迟
$ curl -sk https://127.0.0.1:2379/metrics \
    --cert /etc/kubernetes/pki/etcd/server.crt \
    --key /etc/kubernetes/pki/etcd/server.key | \
    grep -E 'etcd_disk_wal_fsync_duration_seconds_(bucket|sum|count)'
```

```text
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.001"} 1204
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.002"} 1890
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.004"} 2103
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.008"} 2244
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.016"} 2451
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.032"} 2588
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.064"} 2701
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.128"} 2790
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.256"} 2845
etcd_disk_wal_fsync_duration_seconds_bucket{le="0.512"} 2891
etcd_disk_wal_fsync_duration_seconds_bucket{le="1.024"} 2912
etcd_disk_wal_fsync_duration_seconds_bucket{le="+Inf"} 2912
```

```text
解读：
  count = 2912（采样窗口内 2912 次 fsync）
  le=0.001（1ms） 只有 1204 次 → 41% 在 1ms 内
  le=0.512（512ms）有 2891 次 → 99.3%
  le=1.024（1s）有 2912 次 → 100%
  
  P50 ≈ 1.5ms（看起来正常！）
  P99 ≈ 500ms ← 这就是问题
  最慢的一次接近 1 秒

这就是"平均看起来还好，但 P99 灾难"的典型表现。
```

```text
立刻检查磁盘（在 master-1 上）：
$ iostat -x 2 3
```

```text
Device   r/s   w/s   rkB/s   wkB/s  await  %util
sda      2.1   180   32     1440   420    100
                                                            ↑     ↑
                                                       420ms   饱和
```

```text
await = 420ms（正常应该在 1-5ms）
%util = 100%（完全饱和）

根因确认：磁盘写延迟灾难性升高
```

```bash
$ dmesg | tail -30
```

```text
[12345.678] megaraid_sas 0000:3b:00.0: Battery charge below threshold
[12345.679] megaraid_sas 0000:3b:00.0: BBU disabled; using write-through
```

```text
真实根因：
  RAID 卡的缓存电池（BBU）电量低于阈值
  → RAID 控制器自动从 write-back 切到 write-through
  → 所有写入都不经过缓存，直接落盘
  → fsync 延迟从 1ms 涨到 400ms
  → etcd 的 Raft 心跳超时
  → 反复 leader 选举
  → 整个集群不可写
```

```text
这是一个"硬件渐进失效"的经典案例：
  电池老化 → 电量下降到阈值 → 控制器策略自动切换
  没有硬件报错，只有 dmesg 里一行 warning
```

### 20:41 — 第三个决策点：能不能在线换盘

```text
值班的想法：
  换掉那个磁盘就好了

现实：
  ⚠️ 这是 RAID 卡，不是单盘
  ⚠️ RAID 卡不支持在线更换（要先进入离线模式）
  ⚠️ 而且这不是盘坏，是电池没电
  ⚠️ 换盘不能解决"电池没电"

可能的方案：
  ① 手动把 RAID 卡的策略强制改回 write-back（忽略电池警告）
     → 风险：断电会丢缓存数据 → 可能损坏 etcd
     → 但当下是唯一能立刻恢复的办法
  
  ② 把 etcd 数据迁到另一块正常的磁盘
     → 需要 etcd 停机，但不影响 quorum（逐个做）
     → 时间：30-60 分钟
  
  ③ 临时把 etcd 降到单节点运行（--force-new-cluster）
     → 最快，但有数据丢失风险
```

```text
值班打电话给了 SRE leader。leader 的决定：

先做 ①（改 RAID 策略），如果不行再做 ③。
理由：① 是分钟级的，③ 是有损的，先试无损的。

于是执行：
$ storcli /c0 set cache=WB
# 重新启用 write-back

$ iostat -x 2
Device   r/s   w/s   await  %util
sda      2.1   180   1.2    12
                                    ↑
                              立刻恢复正常
```

```text
从执行到 etcd 恢复，用了大约 3 分钟（等 Raft 追上）。
20:48 etcd 可写，apiserver 恢复。
```

```text
⚠️ 但注意：这个操作是有风险的。
   如果此时断电，RAID 缓存里的数据会丢失，etcd 的 WAL 可能损坏。
   这是一个"用风险换时间"的决策，必须由有权限的人明确承担。
```

### 20:56 — 业务恢复

```text
etcd 恢复后，剩下的问题：
① 有 12 个节点 NotReady（在故障期间被 kubelet 标记）
   → 实际上节点是好的，只是上报失败了
   → 等 40 秒自动恢复

② 有 47 个 Pod Pending
   → scheduler 在追赶
   → 逐步调度完成

③ 有大量失败的 Deployment 滚动更新
   → controller 在重试（backoff 队列）
   → 需要手动触发一次

④ 部分业务有状态不一致（订单创建失败但库存已扣）
   → 需要业务侧对账
```

```bash
# 手动触发重试
kubectl rollout restart deployment -n prod

# 检查节点
kubectl get nodes -w
```

### 21:01 — 完全恢复

```text
最终数据：
  全站不可用：20:23 — 21:01（38 分钟）
  控制面不可写：20:19 — 20:48（29 分钟）
  订单损失：约 2.1 万单
  SLO 消耗：38 分钟 / 43 分钟（月度预算）= 88%
  → 当月剩下的 18 天不能再有任何故障
```

## 21.3 六个错误判断的复盘

| # | 判断 | 代价 | 应该怎么做 |
|---|---|---|---|
| 1 | 先查网络（ping/telnet） | 8 分钟 | 先跑一分钟健康检查 |
| 2 | telnet 通就认为 etcd 正常 | 0（但误导） | 用 `etcdctl endpoint health` |
| 3 | 重启 apiserver | 5 分钟 + 加大 etcd 压力 | 不动组件，只读排查 |
| 4 | 重启 etcd | 4 分钟 + 磁盘压力 | 同上 |
| 5 | 不知道 fsync 指标 | 14 分钟 | 这是必须记住的第一个指标 |
| 6 | 不知道 RAID 电池的问题 | 4 分钟 | 定期检查 RAID 的 BBU 状态 |

```text
六个错误里，有五个的共同点是：

  "在一个不确定的状态下，选择了一个会改变状态的动�作。"

  重启、改 iptables、改配置 —— 这些都是"动手"，而不是"观察"。

  在控制面故障中，动手的代价极高（因为每一步都会影响全集群），
  而观察的代价极低（只读命令不会造成任何影响）。

  所以正确的顺序永远是：
    先观察到位（3-5 分钟）→ 形成假设 → 验证假设 → 才动手
```

## 21.4 五个错过的窗口

```text
① 20:14-20:19（5 分钟）
   如果第一分钟就跑 etcd endpoint health
   → 20:16 就能定位
   → 恢复时间可以提前 30 分钟

② 监控缺失（事故前）
   为什么没有 fsync 延迟的告警？
   为什么没有 RAID BBU 的告警？
   → 这两个告警加上，事故根本不会发生（会提前几小时发现）

③ 20:22（RAID 电池的 warning 在 dmesg 里）
   为什么没人看 dmesg？
   → 应该用 node-exporter 的 textfile collector 或者
     smartctl_exporter 采集 RAID 状态

④ 20:33（重启 etcd 后没有确认它是否成功追上）
   重启后那个节点的 RAFT INDEX 落后了多少？没人看

⑤ 事故后（没有立刻做根因分析）
   如果在 21:01 之后立刻检查所有 master 的 RAID 状态，
   会发现另外两台也是同样的电池（同批次的）
   → 实际上，第二天 master-2 也出现了同样的问题
```

## 21.5 改进项（全部落地）

```text
═══ 一周内完成 ═══

□ 1. 加 fsync 延迟告警
     histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m])) > 0.025
     → 已上线，触发过一次（提前 4 小时发现了另一台的磁盘问题）

□ 2. 加 RAID 状态采集
     smartctl_exporter + megaraid 的 storcli 状态
     → 已上线

□ 3. 加 BBU 电池状态告警
     storcli /c0 show all | grep 'Battery State'
     → 已上线

□ 4. 所有 master 的 RAID 电池全部更换（预防性）
     → 3 台全换，成本约 2000 元

□ 5. 写一份"控制面故障的第一分钟"检查清单
     → 打印出来贴在值班位

═══ 一个月内完成 ═══

□ 6. 把 etcd 数据盘从 RAID 卡的后端切到直连 NVMe
     → 彻底消除 RAID 缓存策略的影响
     → 已完成，fsync P99 从 3ms 降到 0.8ms

□ 7. etcd quota 从 2GB 调到 8GB
     → 这个跟本次事故无关，但是同类的"默认值坑"

□ 8. 做一次控制面故障演练（Level 4）
     → 主动关掉 2 个 master，验证恢复流程
     → 发现：文档里缺了 --force-new-cluster 的具体步骤

□ 9. 更新 runbook，把六个错误判断写成"不要做的事"
     → 已加入值班手册

═══ 一季度内完成 ═══

□ 10. 建立"控制面变更窗口"制度
     → L3 变更只能在周日凌晨做

□ 11. 加一个"控制面健康度"总览大屏
     → 六个数字：fsync、inflight、workqueue、db、证书、Pending

□ 12. 把 etcd 从堆叠拓扑改成外部 etcd
     → 消除"apiserver 和 etcd 抢磁盘"的隐患
```

## 21.6 三条留给读者的话

```text
第一条：默认值是给"演示环境"准备的，不是给生产准备的。

  这次事故的直接触发是 RAID 电池，
  但放大器是三个默认值：
    etcd 的 quota 2GB（不是 8GB）
    fsync 没有告警
    没有人知道 fsync 是什么

  这三个都是"默认"状态。默认状态就是"没人管"的状态。


第二条：控制面故障时，"不动"比"动"更难，也更有价值。

  值班的本能是"做点什么"。
  但在控制面上，每做一件事都是向全集群广播。
  六个错误判断里有五个是"动了不该动的"。

  正确的姿态是：用 5 分钟只读排查，形成一个明确的假设，
  然后做一件"针对这个假设"的事。


第三条：事故的价值 100% 取决于复盘是否落地。

  这份复盘里 12 个改进项，全部有负责人和截止日期。
  其中第 1、3 项在一个月内就发现了新问题（提前预警）。
  
  没有落地的复盘，只是写给人看的作文。
  有落地的复盘，才是把一次事故变成一次免疫力提升。
```

::: tip 一句话记住
控制面事故的排查顺序：
**先只读观察（5 分钟）→ 形成假设 → 只改一件 → 观察效果**。
在控制面上，"做一件事"的成本是全集群级别的，所以每一次动手前都应该能说出"我预期它会怎么变"。
:::

::: note 补充说明
这次事故里最值得记住的一个技术细节：**平均延迟正常，P99 灾难**。`iostat` 的 await 是平均值（420ms），但 fsync 的直方图显示 P50 只有 1.5ms、P99 是 500ms。这意味着"大部分写很快，少数写极慢"，Raft 的 quorum 确认被那几个极慢的写拖住，导致心跳超时。所以：**永远看 P99，不要看平均值**。
:::

::: do 动手试试
```bash
# 1. 检查你的 etcd 磁盘：P99 是多少
curl -sk https://127.0.0.1:2379/metrics \
  --cert /etc/kubernetes/pki/etcd/server.crt \
  --key /etc/kubernetes/pki/etcd/server.key 2>/dev/null | \
  grep etcd_disk_wal_fsync_duration_seconds_bucket | tail -5

# 2. 检查 RAID 的电池状态（如果你用 RAID）
storcli /c0 show all 2>/dev/null | grep -iE 'battery|cache' || \
  megacli -AdpBbuCmd -GetBbuStatus -aAll 2>/dev/null | grep -iE 'state|voltage'

# 3. 检查 dmesg 里有没有 RAID/磁盘的警告
dmesg | grep -iE 'battery|BBU|write-through|medium error|I/O error' | tail -20

# 4. 检查磁盘延迟（P99 要看 iostat 的 await 和 %util）
iostat -x 2 3

# 5. 检查是否有这一切的告警
# 在 Prometheus 里搜：etcd_disk_wal_fsync
# 如果没有告警规则 → 现在就加
```
:::
