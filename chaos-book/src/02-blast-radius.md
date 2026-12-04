<!-- part: 一、地基 -->
# 第 2 章　爆炸半径：把风险装进笼子

> 混沌工程和生产事故的唯一区别，是**爆炸半径是不是你选的**。这一章讲怎么把“影响多少用户、多少数据、多长时间”变成三个可以旋钮的数值。

## 2.1 爆炸半径的四个维度

```text
任何一次注入，都要明确这四个维度各是多少：

  ① 空间维度：影响多少个实例 / 多少个可用区 / 多少比例的流量
  ② 时间维度：持续多久 / 最长多久必须停
  ③ 数据维度：会不会影响数据一致性 / 会不会丢数据
  ④ 用户维度：影响多少真实用户 / 是不是只有内部用户
```

```text
四维的取值建议（按成熟度递增）：

              保守（第一次）      中等（有经验）      激进（成熟）
空间          1 个实例 / 1% 流量  1 个 AZ / 10%      跨 AZ / 50%
时间          30 秒               5 分钟             30 分钟
数据          只读路径            有幂等的写         有对账的写
用户          内部用户            白名单用户         全量用户
```

::: warn 小心踩坑
- **“1% 流量”不等于“1% 用户的安全”**。如果那 1% 刚好是高价值客户，损失比 50% 还大。要么用内部账号，要么用流量比例而不是用户比例。
- **时间维度有“恢复时间”这个隐藏项**。注入 60 秒，但如果恢复需要 10 分钟（比如要等连接池重建），总影响是 11 分钟。
- **数据维度是不可逆的**。空间和时间可以控制，数据损坏不可撤销。所以任何"可能写坏数据"的实验，都要先在影子库做。
:::

## 2.2 第一层笼子：范围选择器

```text
最基础的做法：不要用"全部"，只用"明确列举出来的少数几个"

✗ 危险：target: all pods in namespace prod
✓ 安全：target: pods with label chaos-candidate=true (最多 3 个)
```

```yaml
# 做法：给"允许被注入"的实例打标记，注入器只认标记
apiVersion: apps/v1
kind: Deployment
metadata:
  name: order-service
spec:
  template:
    metadata:
      labels:
        app: order-service
        chaos-candidate: "true"        # ← 只有带这个标签的才可能被选中
```

```bash
# 注入器（或者人）只能操作带标签的
kubectl get pods -l chaos-candidate=true -n prod
# 输出必须 <= 你设定的上限，否则拒绝执行
```

```text
这个标记有额外的好处：
  ① 它是"显式同意"——Service Owner 知道自己可能被注入
  ② 它是"可撤回"——出问题时摘掉标签就排除
  ③ 它是"可审计"——审计日志里能看到谁给谁打了标签
```

## 2.3 第二层笼子：流量比例控制

```text
按实例数削减不够精细。真正的爆炸半径应该按"流量"算。

三种实现：
  ① 网关层（推荐）：在网关做流量分片，只把 1% 的流量路由到实验组
  ② Sidecar / Service Mesh：按请求头或比例注入
  ③ 应用层开关：应用读一个开关决定是否走"故障分支"
```

```yaml
# Istio 的做法：按 header 路由，只有带特定 header 才走实验实例
apiVersion: networking.istio.io/v1
kind: VirtualService
metadata:
  name: order-service
spec:
  hosts: [order-service]
  http:
  - match:
    - headers:
        x-chaos-test:
          exact: "true"
    route:
    - destination:
        host: order-service
        subset: chaos-v1
  - route:
    - destination:
        host: order-service
        subset: stable
```

```bash
# 用 header 触发实验流量（只影响你自己发起的请求）
curl -H 'x-chaos-test: true' https://api.example.com/api/order/create

# 这样做的优点：
#   影响面 = 你主动发的请求
#   不影响任何真实用户
#   可以精确控制并发数
```

```text
但对于"依赖故障"类实验，header 路由不管用——因为依赖是共享的。

比如"Redis 挂了"：不管请求从哪来，都会打到同一个 Redis。
这时候只能靠"实例隔离"：
  ① 部署一套独立的实验实例（连独立的 Redis）
  ② 或者接受"这个实验影响所有走这个实例的流量"
```

## 2.4 第三层笼子：止损开关

```text
三层止损，从快到慢：

① 自动熔断（秒级）
   监控指标跌破熔断线 → 自动停止注入
   → 这是唯一能在故障扩散前生效的

② 一键停止（分钟级）
   人工按一个按钮 / 执行一个命令 → 立即撤销所有注入
   → 必须提前演练过，且必须免密码

③ 全局开关（兜底）
   一个配置中心的开关，关掉后所有注入器停止工作
   → 防止"注入器失去控制"
```

```bash
# ① 自动熔断：用一个独立的监控进程
#!/bin/bash
# chaos-abort.sh —— 独立运行，与注入器解耦
SUCCESS_RATE_THRESHOLD=0.95

while true; do
  RATE=$(curl -s 'http://prometheus:9090/api/v1/query' \
    --data-urlencode 'query=sum(rate(http_requests_total{code=~"2.."}[1m]))/sum(rate(http_requests_total[1m]))' \
    | jq -r '.data.result[0].value[1] // 1')

  if (( $(echo "$RATE < $SUCCESS_RATE_THRESHOLD" | bc -l) )); then
    echo "[$(date)] ABORT: success rate $RATE < $SUCCESS_RATE_THRESHOLD"
    # 执行所有撤销动作
    chaosblade destroy-all || true
    kubernetes-chaos cancel-all || true
    curl -s -X POST "https://alert.example.com/urgent" -d '{"msg":"混沌实验已自动熔断"}'
    exit 0
  fi
  sleep 5
done
```

```bash
# ② 一键停止：做成一个敲得快的命令
cat > /usr/local/bin/abort-chaos <<'EOF'
#!/bin/bash
# 一键停止所有混沌实验
set -x
chaosblade destroy-all 2>/dev/null
kubectl delete -n chaos-mesh --all --all-namespaces -l chaos=active 2>/dev/null
tc qdisc del dev eth0 root 2>/dev/null
pkill -f stress-ng 2>/dev/null
echo "ABORTED at $(date)" >> /var/log/chaos-abort.log
EOF
chmod +x /usr/local/bin/abort-chaos

# 演练：真的按一次，确认 5 秒内所有注入消失
```

```bash
# ③ 全局开关：用 ConfigMap 或者配置中心
kubectl create configmap chaos-master-switch -n chaos-mesh \
  --from-literal=enabled=true

# 注入器每次执行前先读这个
kubectl get cm chaos-master-switch -n chaos-mesh -o jsonpath='{.data.enabled}'
```

::: warn 小心踩坑
- **自动熔断的进程要独立部署**。如果它和注入器在同一台机器/同一个 Pod，注入器把机器搞挂了，熔断也失效。
- **熔断阈值要比"你想停下"的阈值更早触发**。比如你期望成功率不低于 99%，那熔断线设在 98%，而不是 99.1%。
- **一键停止必须免密且真的敲过一次**。需要 sudo 密码、需要审批的"应急预案"，在真出事时等于没有。
- **要防"注入器自己变成故障源"**。比如 tc 规则配错导致全节点断网——所以注入命令必须先在测试环境跑通。
:::

## 2.5 数据安全的特殊处理

```text
三类操作按数据风险排序：

低风险：只读、幂等写
  → 可以直接在生产做
  例：查询慢、接口延迟、返回错误

中风险：非幂等写，但有对账
  → 需要在实验后核对
  例：下单、支付（有对账系统兜底）

高风险：可能造成不可逆数据损坏
  → 绝对不要在生产做
  例：主库数据文件损坏、存储层分区、Kafka 数据目录损坏
```

```text
对于高风险场景，用这三种替代方案：

① 影子环境（Shadow / Dark Launch）
   复制一份真实数据到独立环境，在那边做破坏性实验
   代价：数据脱敏 + 环境成本

② 只读副本实验
   在从库上做破坏，验证"从库损坏"的影响
   代价：不能验证主库相关的场景

③ 逻辑推演 + 单元级验证
   无法实验的，用"故障树分析"+"代码走查"代替
   代价：置信度低于真实实验，但比什么都不做强
```

```bash
# 实验前的数据保护三件套
# ① 快照（如果是数据库）
mysqldump --single-transaction --quick db > /backup/pre-chaos-$(date +%s).sql

# ② 记录关键表的行数与校验和（用于事后比对）
mysql -e "CHECKSUM TABLE orders" db

# ③ 确认对账任务在跑（用于发现数据不一致）
kubectl get cronjob -n finance | grep reconcile
```

## 2.6 爆炸半径的计算示例

```text
场景：订单服务的 12 个实例，每个承载 8.3% 流量
      Redis 分片 0 承载 33% 的 key（约 33% 流量）

实验：杀掉 order-service 的 1 个实例
  空间：1/12 = 8.3% 的实例 → 但负载均衡会把流量分走
       实际影响：0% 的用户感知（有冗余）
  时间：60 秒
  数据：无影响
  用户：0

实验：让 Redis 分片 0 不可用
  空间：33% 的 key → 如果没降级，33% 的请求失败
        如果有降级，可能只有 3% 失败（缓存穿透到 DB）
  时间：60 秒
  数据：如果分布式锁在这个分片上，可能有数据一致性问题
  用户：33% 的用户，持续 60 秒

结论：
  第二个实验的爆炸半径是第一个的 ~100 倍。
  第一次做混沌实验不应该选它。
```

```text
正确的渐进路径：

第 1 次：1 个实例，只读接口，30 秒
第 2 次：1 个实例，写接口（幂等），60 秒
第 3 次：10% 流量，写接口，5 分钟
第 4 次：依赖延迟（最容易恢复的故障类型）
第 5 次：依赖不可用（恢复较慢）
第 6 次：依赖集群级别的故障（AZ 级别）

每次都要观察至少一周再升级。
```

## 2.7 一个"爆炸半径失控"的真实案例

```text
背景：某团队用 chaos-mesh 做 Pod 故障实验，
      配置了 selector: namespaces: [prod]，mode: one。
      他们认为"one 就是只杀一个"。

实际发生的事情：
  ① chaos-mesh 的 mode: one 是"每个 namespace 选一个"
  ② 于是 prod 下的 40 个 Deployment 各被杀了 1 个 Pod
  ③ 看起来是 40 个 Pod，但因为持续执行（duration 10m），
     被杀掉的 Pod 重建后又被杀
  ④ 10 分钟里杀了 800+ 个 Pod
  ⑤ 更糟：kubelet 反复重建 Pod，拉镜像打满了镜像仓库的带宽
  ⑥ 最终导致所有节点的镜像拉取变慢，滚动发布卡住

真正的爆炸半径：
  预期：1 个 Pod
  实际：40 个 Deployment × 10 分钟反复 = 800+ 个 Pod 的重建
        加上镜像仓库被打满的连锁影响

教训：
  ① mode: one 的语义要读文档（它是 per-selector 不是 global）
  ② 必须配 maxPods / 上限
  ③ 必须先在测试 namespace 跑一次，数一数真的影响了几个
```

```yaml
# 正确的配置：显式限制数量
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: pod-kill-safe
  namespace: chaos-mesh
spec:
  action: pod-kill
  mode: fixed                    # ← 用 fixed，明确数量
  value: "1"                     # ← 只杀 1 个
  selector:
    namespaces: [chaos-test]     # ← 不是 prod
    labelSelectors:
      chaos-candidate: "true"    # ← 只杀打了标的
  duration: "60s"
  scheduler:
    cron: "@every 30m"
```

::: tip 一句话记住
爆炸半径的三个旋钮是：**范围（1 个还是全部）、时间（30 秒还是 30 分钟）、数据类型（只读还是可能写坏）**。
每次实验前把这三个值写在纸上，只要有一个说不清，就不要执行。
:::

::: note 补充说明
Google 的混沌工程实践里有个概念叫"爆炸半径预算"：就像错误预算一样，每个季度给混沌实验分配一个"最大可接受影响"的额度。比如"每季度允许在混沌实验上消耗 0.1% 的错误预算"。这样实验就从"要不要做"变成了"这个实验值不值得花这么多预算"，决策更清晰。这个思路在第 17 章展开。
:::

::: do 动手试试
```bash
# 1. 画一下你的爆炸半径地图（哪些服务可以注入什么级别）
cat > /tmp/blast-radius.txt <<'EOF'
服务            可注入故障            最大影响            备注
order-service   实例级杀死            8.3% 流量           有冗余
order-service   依赖超时              100% 流量（降级）    需确认降级逻辑
payment-service 实例级杀死            25% 流量            只有 4 个实例
redis-cluster   单分片不可用          33% key             影响面大，谨慎
mysql-master    主从切换              3% 请求失败（30s）   需要 DBA 在场
EOF
cat /tmp/blast-radius.txt | column -t

# 2. 检查你有没有"允许被注入"的标记机制
kubectl get pods -A -l chaos-candidate=true 2>/dev/null | head
# 如果为空，说明还没有

# 3. 验证你的止损开关（在测试环境）
# 先注入一点小故障
# tc qdisc add dev eth0 root netem delay 100ms
# 然后按停止
# tc qdisc del dev eth0 root
# 计时：从决定停止到故障消失用了多久？

# 4. 算一下你的服务有多少个实例（决定"1 个"的占比）
kubectl get deploy -A -o json | jq -r '
  .items[] | select(.spec.replicas > 0) |
  "\(.metadata.namespace)/\(.metadata.name): \(.spec.replicas) 副本, 单个 = \(100/.spec.replicas | floor)%"' | head -20
```
:::
