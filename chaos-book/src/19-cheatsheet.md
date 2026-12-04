<!-- part: 七、收尾 -->
# 第 19 章　速查表

> 这一章把全书最常用的东西压缩成可以直接抄的表格和命令。建议打印出来贴在工位上，或者存成一个 markdown 文件放在值班手册的第一页。

## 19.1 实验设计速查

### 19.1.1 一个实验必须回答的六个问题

```
1. 假设是什么？        → 可证伪的一句话
2. 怎么算正常？        → 基线数据（至少 3 个指标）
3. 注入什么？          → 具体手段 + 参数
4. 爆炸半径多大？      → 空间/时间/数据/用户 四个维度
5. 怎么判读？          → 显式断言（有阈值，不是"看着还行"）
6. 怎么停？            → 一键停止 + 自动熔断
```

**缺任何一个，这个实验就不该做。**

### 19.1.2 假设的四种写法

```
❌ 坏假设："测试 Redis 挂了会怎样"
   （没有可证伪的断言）

✅ 好假设（冗余型）："Redis 主节点被杀后，哨兵在 30 秒内完成切换，
   订单接口成功率保持 ≥ 95%"

✅ 好假设（降级型）："库存服务 100% 不可用时，支付接口应继续成功
   （库存校验收敛到发货环节），成功率 ≥ 99%"

✅ 好假设（恢复型）："Redis 主从切换完成后 60 秒内，
   连接池应重建完成，无残留的超时连接"

✅ 好假设（一致性型）："MySQL 主库切换后，不应出现重复订单
   （唯一索引覆盖业务键），对账差异 = 0"
```

### 19.1.3 爆炸半径的四个维度

| 维度 | 问题 | 控制手段 |
|---|---|---|
| **空间** | 影响几个实例/可用区？ | 按比例（`mode: one` / `fixed-percent`） |
| **时间** | 持续多久？ | `duration` + 自动熔断 |
| **数据** | 会不会影响真实数据？ | 用测试租户 / 影子表 / 幂等 |
| **用户** | 影响哪部分用户？ | 按 header / 按 UID 灰度 |

## 19.2 故障注入速查

### 19.2.1 按目标选手段

| 想注入什么 | 手段 | 命令示例 |
|---|---|---|
| 进程消失 | kill / PodChaos | `kill -9 $(pgrep -f app)` |
| 进程冻住 | SIGSTOP | `kill -STOP <pid>` |
| 网络延迟 | tc netem | `tc qdisc add dev eth0 root netem delay 500ms` |
| 网络丢包 | tc netem | `tc qdisc ... loss 10%` |
| 网络分区 | iptables | `iptables -A INPUT -s <ip> -j DROP` |
| 端口不通 | iptables | `iptables -A OUTPUT -p tcp --dport 9092 -j REJECT` |
| DNS 失败 | 改 hosts / DNSChaos | `echo "127.0.0.1 svc" >> /etc/hosts` |
| 磁盘延迟 | dmsetup | `dmsetup load X --table "0 <size> delay /dev/sdb 0 20"` |
| 磁盘 IO 错误 | dmsetup | `dmsetup load X --table "0 <size> error"` |
| 磁盘满 | fallocate | `fallocate -l 50G /data/fill.img` |
| CPU 打满 | stress-ng | `stress-ng --cpu 4 --timeout 60s` |
| 内存耗尽 | stress-ng | `stress-ng --vm 2 --vm-bytes 2G --timeout 60s` |
| 应用延迟 | HTTPChaos | `spec.delay: "9s"` |
| 应用错误 | HTTPChaos | `spec.replace.code: 503` |
| JVM 异常 | JVMChaos / byteman | 见 8.6 节 |
| 时间偏移 | TimeChaos / libfaketime | `spec.offset: {sec: 3600}` |

### 19.2.2 tc netem 常用组合

```bash
# ═══ 单向延迟（在目标端做，因为 netem 是 egress）═══
tc qdisc add dev eth0 root netem delay 500ms

# ═══ 延迟 + 抖动 + 相关性 ═══
tc qdisc add dev eth0 root netem delay 500ms 100ms 25%

# ═══ 丢包 ═══
tc qdisc add dev eth0 root netem loss 5%

# ═══ 丢包 + 相关性（连续丢包，更像真实网络）═══
tc qdisc add dev eth0 root netem loss 5% 25%

# ═══ 包乱序 ═══
tc qdisc add dev eth0 root netem delay 10ms reorder 25% 50%

# ═══ 包损坏 ═══
tc qdisc add dev eth0 root netem corrupt 1%

# ═══ 限带宽 ═══
tc qdisc add dev eth0 root tbf rate 1mbit burst 32kbit latency 400ms

# ═══ 只影响特定 IP（需要 prio + filter）═══
tc qdisc add dev eth0 root handle 1: prio
tc qdisc add dev eth0 parent 1:3 handle 30: netem delay 500ms
tc filter add dev eth0 protocol ip parent 1:0 prio 3 u32 \
  match ip dst 10.0.2.10/32 flowid 1:3

# ═══ 查看 / 清除 ═══
tc qdisc show dev eth0
tc qdisc del dev eth0 root
```

::: warn netem 只影响 **egress**（出向）
在 Pod A 上加延迟，只影响 A 发出去的包。要模拟"双向延迟"，需要在两端都加，或者只在一端加双倍延迟。

经典错误："在客户端加了 500ms 延迟，但测到的延迟只有 500ms 不是 1000ms"——因为响应回来的路上没有延迟。
:::

### 19.2.3 iptables 的三种"不通"

```bash
# ═══ REJECT（快速失败）：连接立刻被拒 ═══
iptables -A INPUT -p tcp --dport 9092 -j REJECT --reject-with tcp-reset
# 客户端：Connection reset by peer（毫秒级）

# ═══ DROP（静默丢弃）：连接超时 ═══
iptables -A INPUT -p tcp --dport 9092 -j DROP
# 客户端：Connection timed out（秒级，取决于超时设置）
# 这是模拟"网络中断"的正确方式

# ═══ DROP SYN only（连不上但端口看起来是开的）═══
iptables -A INPUT -p tcp --dport 9092 --syn -j DROP
# 客户端：connect timeout

# ═══ 只 DROP 回程（请求到了，响应丢了）═══
iptables -A OUTPUT -p tcp --sport 9092 -j DROP
# 关键：服务端处理了，但客户端超时
# 这是测试"重试幂等性"的唯一正确方式
```

## 19.3 chaos-mesh 速查

### 19.3.1 五种最常用的 CRD

```yaml
# ═══ 1. 杀 Pod ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata: { name: kill, namespace: chaos-testing }
spec:
  action: pod-kill          # pod-kill | pod-failure | container-kill
  mode: one                 # one | all | fixed: 2 | fixed-percent: 50% | random-max-percent: 30
  gracePeriod: 0            # 0 = 硬杀
  duration: "30s"
  selector:
    namespaces: [app]
    labelSelectors: { app: redis, role: master }

---
# ═══ 2. 网络延迟 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata: { name: delay, namespace: chaos-testing }
spec:
  action: delay
  mode: all
  selector:
    namespaces: [app]
    labelSelectors: { app: order }
  delay:
    latency: "500ms"
    jitter: "100ms"
    correlation: "25"
  direction: to              # to | from | both
  target:                    # 只对到这个目标的流量生效
    selector: { namespaces: [app], labelSelectors: { app: inventory } }
    mode: all
  duration: "5m"

---
# ═══ 3. CPU/内存压力 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: StressChaos
metadata: { name: stress, namespace: chaos-testing }
spec:
  mode: one
  selector: { namespaces: [app], labelSelectors: { app: order } }
  stressors:
    cpu:
      workers: 2
      load: 80
    memory:
      workers: 1
      size: "512Mi"
  duration: "3m"

---
# ═══ 4. HTTP 层故障 ═══
apiVersion: chaos-mesh.org/v1alpha1
kind: HTTPChaos
metadata: { name: http, namespace: chaos-testing }
spec:
  mode: all
  selector: { namespaces: [app], labelSelectors: { app: inventory } }
  target: Request            # Request | Response
  port: 8080
  path: "/api/v1/*"
  method: GET
  delay: "2s"
  # 或者：
  # abort: true              # 断开连接
  # replace: { code: 503, body: '{"error":"x"}' }
  # patch: { headers: [...] }
  duration: "5m"
```

### 19.3.2 常用运维命令

```bash
# ═══ 查看所有实验 ═══
kubectl get podchaos,networkchaos,stresschaos,iochaos,timechaos,dnsmoas,httpchaos \
  -n chaos-testing

# ═══ 一键清理（最常用）═══
kubectl delete podchaos,networkchaos,stresschaos,iochaos,timechaos,dnsmoas,httpchaos \
  --all -n chaos-testing

# ═══ 暂停（保留定义但不生效）═══
kubectl annotate networkchaos <name> chaos-mesh.org/pause=true

# ═══ 检查 chaos-daemon 健康 ═══
kubectl get pods -n chaos-mesh -l app.kubernetes.io/component=chaos-daemon
kubectl logs -n chaos-mesh -l app.kubernetes.io/component=chaos-daemon --tail=50

# ═══ 查看某个 Pod 上的 tc 规则（验证注入是否生效）═══
kubectl exec -n app <pod> -- tc qdisc show dev eth0
```

## 19.4 观测指标速查

### 19.4.1 四个黄金信号

| 信号 | 指标 | 告警阈值（示例） |
|---|---|---|
| **延迟** | P99 请求耗时 | > 1s 持续 5min |
| **流量** | QPS | 相比基线下降 > 50% |
| **错误** | 5xx 比例 | > 1% 持续 2min |
| **饱和度** | CPU / 内存 / 连接数 | > 80% |

### 19.4.2 各层的必看指标

```promql
# ═══ 应用层 ═══
sum(rate(http_requests_total{code=~"5.."}[5m])) by (service)
  / sum(rate(http_requests_total[5m])) by (service)

histogram_quantile(0.99,
  sum(rate(http_request_duration_seconds_bucket[5m])) by (service, le))

# P99/P50 比值（检测"部分请求慢"）
histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket[5m])) by (le))
 / histogram_quantile(0.50, sum(rate(http_request_duration_seconds_bucket[5m])) by (le))

# ═══ 线程池 ═══
tomcat_threads_busy_threads / tomcat_threads_config_max_threads
hikaricp_connections_pending          # > 0 就是有问题

# ═══ JVM ═══
rate(jvm_gc_pause_seconds_sum[5m]) / rate(jvm_gc_pause_seconds_count[5m])
jvm_memory_used_bytes{area="heap"} / jvm_memory_max_bytes{area="heap"}

# ═══ Redis ═══
redis_connected_clients
redis_evicted_keys_total             # 增长 = 在丢数据
redis_mem_fragmentation_ratio        # > 1.5 要注意
redis_replication_lag_seconds        # 从库延迟

# ═══ MySQL ═══
mysql_global_status_threads_connected
mysql_global_status_threads_running  # > 20 要关注
mysql_slave_status_seconds_behind_master
mysql_global_status_innodb_row_lock_current_waits

# ═══ Kafka ═══
kafka_consumergroup_lag              # 积压
kafka_server_replicamanager_underreplicatedpartitions  # > 0 要关注
kafka_controller_kafkacontroller_activecontrollercount # 必须 = 1

# ═══ K8s ═══
kube_pod_container_status_restarts_total
kube_deployment_status_replicas_unavailable
etcd_server_leader_changes_seen_total  # 增长 = 不稳定
apiserver_request_duration_seconds{verb="POST"}

# ═══ 网络 ═══
node_network_receive_drop_total
container_network_transmit_packets_dropped_total
```

### 19.4.3 "看不见的故障"的检测信号

```promql
# ═══ 1. 部分请求慢（P99 高但错误率正常）═══
histogram_quantile(0.99, ...) > 1
  AND
sum(rate(http_requests_total{code=~"5.."}[5m])) / sum(rate(http_requests_total[5m])) < 0.001

# ═══ 2. 监控自己坏了（指标停止更新）═══
time() - timestamp(up{job="prometheus"} offset 0s) > 300
# 或者更直接：up == 0
absent(up{job="payment"})

# ═══ 3. 消费停止（lag 但消费者活着）═══
kafka_consumergroup_lag > 10000
  AND
kafka_consumergroup_members > 0

# ═══ 4. 连接缓慢泄漏 ═══
deriv(hikaricp_connections_active[1h]) > 0
# 持续上升，一天后必然枯竭

# ═══ 5. 静默的数据丢失（对账差异）═══
# 需要业务侧指标，比如：
order_created_total - payment_success_total - payment_pending_total
# 长期不为 0 说明有"幽灵订单"
```

## 19.5 演练组织速查

### 19.5.1 五种演练形式对照

| 形式 | 时长 | 人数 | 成本 | 最适合 |
|---|---|---|---|---|
| 冒烟实验 | 15min | 1 | 极低 | 日常验证 |
| 标准实验 | 1h | 2 | 低 | 验证单个假设 |
| 桌面推演 | 1h | 5–8 | 极低 | 新团队、不能真做的场景 |
| GameDay | 4h | 8–15 | 中 | 练团队协作 |
| 红蓝对抗 | 3–4h | 12+ | 高 | 练未知应对 |

### 19.5.2 GameDay 的角色表

| 角色 | 人数 | 关键职责 | 一句话原则 |
|---|---|---|---|
| 主持人 | 1 | 控场、提问、推进 | 只提问，不动手 |
| 注入者 | 1 | 唯一执行注入的人 | 不参与排查 |
| 观察者 | 2 | 记录时间线和对话 | 不说话 |
| 参与者 | 4–8 | 排查、决策 | 说出思考过程 |
| 安全员 | 1 | 可随时叫停 | 有一票否决权 |

### 19.5.3 复盘的四个禁忌

```
1. 从"谁的责任"开始问
2. 主持人先说自己的判断
3. 只讨论技术，不讨论决策
4. 没有时间盒
```

### 19.5.4 行动项的四个必填字段

```
内容 + 负责人 + 截止日期 + 验收标准
```

**没有验收标准的行动项等于没提**。"完善文档"不是行动项，"在值班手册第一页加三行降级开关速查，并让 3 个值班同学独立找到"才是。

## 19.6 排障决策树速查

```
服务报错/变慢
│
├─ 1. 看基础指标（30 秒）
│     错误率？延迟？QPS？CPU？内存？
│     │
│     ├─ CPU/内存高 → 查自身（GC、死循环、大对象）
│     ├─ 指标全正常 → 可能是"看不见的故障"，跳到 4
│     └─ 有异常 → 继续
│
├─ 2. 看依赖（1 分钟）
│     │
│     ├─ 某下游错误率高 → 是下游问题
│     ├─ 下游正常但调用超时 → 查网络（ping / tc / iptables）
│     └─ 都正常 → 查中间件
│
├─ 3. 看中间件（2 分钟）
│     │
│     ├─ Redis → 连接数 / 阻塞命令 / 主从 / 内存
│     ├─ MySQL → 连接数 / 锁等待 / 复制延迟 / 慢查询
│     └─ Kafka → lag / ISR / rebalance
│
└─ 4. 查"看不见的东西"（最容易卡住的地方）
      │
      ├─ 监控本身坏了吗？（指标停止更新 = 可疑）
      ├─ 最近有变更吗？（配置 / 发布 / 扩容）
      ├─ 证书过期了吗？（尤其只有部分请求失败时）
      ├─ 时钟对吗？（NTP 失效导致 token/证书异常）
      └─ 部分实例异常？（要看按实例分组的指标）
```

::: tip 一句话记住
**走完 1–3 步还没定位，立刻跳到第 4 步。** 90% 的长时间故障卡在"看不见的东西"这一层，而大多数人的本能是"在 1–3 层里继续挖"。
:::

## 19.7 SLO 速查

### 19.7.1 错误预算换算表

| SLO | 每月允许停机 | 每年允许停机 | 每天允许（秒） |
|---|---|---|---|
| 99% | 7.2 小时 | 3.65 天 | 864 |
| 99.5% | 3.6 小时 | 1.83 天 | 432 |
| 99.9% | 43.2 分钟 | 8.76 小时 | 86.4 |
| 99.95% | 21.6 分钟 | 4.38 小时 | 43.2 |
| 99.99% | 4.32 分钟 | 52.6 分钟 | 8.64 |
| 99.999% | 25.9 秒 | 5.26 分钟 | 0.86 |

### 19.7.2 烧钱速度的阈值

| 燃烧率 | 含义 | 告警级别 |
|---|---|---|
| 1× | 30 天烧完 | 不告警 |
| 2× | 15 天烧完 | 一般告警 |
| 6× | 5 天烧完 | 警告 |
| 14.4× | 2 天烧完 | 紧急 |
| > 20× | 1 天烧完 | 立刻止血 |

### 19.7.3 预算余量 vs 演练强度

| 预算余量 | 可以做的演练 |
|---|---|
| > 50% | 全量注入、生产环境、业务时段 |
| 20%–50% | 灰度注入、预发环境 |
| < 20% | 仅影子流量 / 零影响实验 |
| = 0 | 停止一切演练和变更 |

## 19.8 成熟度自评速查

```
L0  无        没有做过
L1  手工级    做过，靠个人，不可复制
L2  可重复    实验即代码，有断言，2 人以上能跑
L3  常态化    有日历、有角色、有考核、有闭环
L4  自适应    生产持续运行，自动发现，自动工单
L5  免疫      架构层面消除故障模式

四级自评（每项 0–2 分，满分 40）：
  A 实验能力   B 安全控制   C 组织   D 闭环   E 数据驱动

  0–10 分 → 从一次手工实验开始
 11–20 分 → 把实验写成代码
 21–30 分 → 建日历、定角色、做闭环
 31–38 分 → 自动化
 39–40 分 → 持续运行

自评法则：没有你，这件事还会发生吗？不会 → 0 分
```

## 19.9 十条铁律

最后，把全书最重要的十条压在这里：

```
 1. 没有假设的实验不是实验，是捣乱。
 2. 爆炸半径要提前装进笼子，而不是事后道歉。
 3. 一键停止必须存在，而且必须试过。
 4. 遗留的故障注入比故障本身更危险 —— 清理要有保证。
 5. 演练免责必须写进制度，否则只会催生"安全但无用"的实验。
 6. 演练发现的问题必须变成下一次演练的题目，否则你无法证明它被解决了。
 7. 任何靠"记得去做"的改进，一年后都会消失。要固化到工具和 CI 里。
 8. 恢复时刻比故障时刻更危险 —— 重连要加抖动。
 9. 走完常规排查没定位，立刻去查"看不见的东西"：监控、变更、证书、时钟。
10. 演练成绩进能力画像，不进个人绩效。越过这条，整个体系就废了。
```
