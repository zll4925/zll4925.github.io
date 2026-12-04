# 第 17 章　云上多可用区：逐层检查表

云厂商的"可用区（AZ）"和传统机房的"楼"不完全一样：它们是独立供电、独立制冷、独立网络的物理区域，通常相距几公里到几十公里，网络延迟 < 2ms。

所以"跨可用区部署"在云上是**同城双活的等价物，而且成本极低**。但极低的前提是：**每一层都真的跨了**。

这一章给一张逐层检查表——照它查一遍，90% 的"伪多可用区"会被找出来。

## 17.1 逐层检查表

| 层级 | 检查项 | 命令/位置 | 是 | 否 |
|---|---|---|---|---|
| DNS | 解析是否返回多 AZ 的地址 | `dig +short api.example.com` | | |
| CDN | 是否开启多区回源 | 控制台 | | |
| 负载均衡 | LB 实例本身是否多 AZ | 控制台 / `describe-load-balancer` | | |
| 应用 | 实例是否分布在 ≥2 个 AZ | `kubectl get pods -o wide` | | |
| 应用 | 是否配置了反亲和（避免全在一个节点/AZ） | `topologySpreadConstraints` | | |
| 数据库 | 主从是否跨 AZ | `SHOW REPLICA STATUS` / 控制台 | | |
| 数据库 | 半同步或同步复制 | `rpl_semi_sync` / MGR | | |
| 缓存 | 主从是否跨 AZ | Redis 控制台 | | |
| 消息队列 | Broker 是否跨 AZ | Kafka `broker.rack` | | |
| 对象存储 | 是否开了多 AZ / 跨区复制 | 控制台 | | |
| 文件存储 | NFS/EFS 是否多 AZ | 控制台 | | |
| 密钥/证书 | KMS 是否多 AZ | 控制台 | | |
| NAT 网关 | 是否每个 AZ 一个 | VPC 控制台 | | |
| 出口 IP | 白名单是否包含所有 AZ 的 NAT IP | 上游配置 | | |

第 13 行是最容易翻车的：**应用跨了 AZ，但出口 NAT 只有一个 AZ**。数据库故障切换后，新主库所在的 AZ 防火墙不放行——因为白名单里只有旧 AZ 的 NAT IP。

## 17.2 一个真实的排查过程

某团队声称"全域多可用区部署"，架构评审时被要求做一次"杀掉一个 AZ"的演练。结果：

| 层级 | 实际状态 | 杀掉 AZ-A 之后 |
|---|---|---|
| 应用 | 3 个 AZ 各有 Pod | ✓ 正常 |
| 数据库 | 主 AZ-A，从 AZ-B | ✗ 切换要 90 秒 |
| Redis | 主 AZ-A，从 AZ-C | ✗ 切换丢 3 秒数据 |
| Kafka | 3 broker 全在 AZ-A | ✗ **消息队列全挂** |
| 对象存储 | 单区 | ✗ 上传全失败 |
| NAT | 只有 AZ-A 一个 | ✗ AZ-B 的 Pod 出不了网 |

**表面上"多可用区"，实际杀一个 AZ 就挂了 5 个组件。**

这个排查过程可以直接复用：**在测试环境把某个 AZ 的网络 ACL 全禁掉，看会发生什么。** 这是最有效的验证方式。

## 17.3 K8s 里的多 AZ 配置

K8s 不会自动把 Pod 打散到不同 AZ，需要显式配置。

```yaml
# 1. 让 Pod 尽量分散到不同 AZ
spec:
  topologySpreadConstraints:
    - maxSkew: 1
      topologyKey: topology.kubernetes.io/zone
      whenUnsatisfiable: DoNotSchedule   # 严格，调度不上去会 Pending
      labelSelector:
        matchLabels:
          app: order-service

# 2. 或用反亲和（更常见，但只保证"不在一台机器"）
  affinity:
    podAntiAffinity:
      preferredDuringSchedulingIgnoredDuringExecution:
        - weight: 100
          podAffinityTerm:
            topologyKey: topology.kubernetes.io/zone
            labelSelector:
              matchLabels:
                app: order-service
```

| 写法 | 效果 | 风险 |
|---|---|---|
| `preferred` | 尽量分散，均匀性不保证 | 可能全挤在一个 AZ |
| `required` / `DoNotSchedule` | 强制分散 | 资源不足时 Pod 起不来 |
| `topologySpreadConstraints` | 精确控制均匀度 | 配置复杂 |

**生产建议：核心服务用 `topologySpreadConstraints` + `maxSkew: 1`，非核心用 `preferred`。**

还要检查 PDB（PodDisruptionBudget），否则节点维护时可能把某个 AZ 的所有 Pod 一起驱逐。

```yaml
apiVersion: policy/v1
kind: PodDisruptionBudget
spec:
  minAvailable: 66%       # 4 个副本时保留至少 3 个
  selector:
    matchLabels:
      app: order-service
```

## 17.4 AZ 故障时的自动行为

| 组件 | AZ 故障时 | 是否自动 | 耗时 |
|---|---|---|---|
| LB | 健康检查摘除该 AZ 的后端 | 自动 | 5～30 秒 |
| 应用 | 该 AZ 的 Pod 被重建到其他 AZ | 自动 | 1～5 分钟 |
| 数据库（云 RDS 高可用） | 主库切换 | 自动 | 30～60 秒 |
| 数据库（自建 MGR） | 选主 | 自动 | 10～30 秒 |
| Redis | 主从切换 | 自动 | 10 秒～1 分钟 |
| Kafka | 分区 leader 重选 | 自动 | 秒级（若副本在别的 AZ） |
| 对象存储 | 无感（多 AZ 时） | — | — |
| NAT | **不自动** | 手动/重建 | 10 分钟+ |

注意倒数第二行的前提："若副本在别的 AZ"。**如果 Kafka 每个分区只有 1 个副本、且全在 AZ-A，那分区就丢了。**

## 17.5 成本：多 AZ 要花多少钱

| 项目 | 跨 AZ 的额外成本 |
|---|---|
| 计算（ECS/VM） | 0（同价） |
| 块存储 | 多 AZ 副本存储价格略高（约 10～30%） |
| 跨 AZ 流量 | **收费**（通常 0.01～0.02 元/GB） |
| RDS 高可用版 | 约为单机版 2 倍 |
| 对象存储多 AZ | 约 1.3～1.5 倍 |
| Redis 集群 | 约为单机 2 倍 |

跨 AZ 流量成本容易被忽略：一个每天 5TB 跨 AZ 读的业务，一个月流量费可能就是几十万。

**降低成本的做法：读请求尽量在同 AZ 内完成**（同 AZ 优先路由），跨 AZ 只用于容灾复制。

## 17.6 Region 级别：要不要做

| 场景 | 是否需要跨 Region |
|---|---|
| 用户主要在一个国家，业务集中 | 否，多 AZ 足够 |
| 用户分布多国 | 是（就近服务，不是容灾） |
| 有合规要求（数据不出境） | 是（数据本地化） |
| 需要防厂商级故障 | 是（但成本极高） |

**跨 Region 的主要驱动力通常是"延迟"和"合规"，而不是"容灾"。** 真正为了容灾做跨 Region 的公司很少，因为成本是"另一个完整数据中心"。

::: tip 一句话记住
**多可用区的成本极低、收益极大，是性价比最高的容灾投入。** 但它要求"每一层都跨"，少一层就等于没跨。
:::

## 17.7 这一章要记住的四件事

1. 多 AZ 是云上最划算的容灾手段，前提是逐层检查。
2. **出口 NAT IP、白名单、Kafka 副本数**是最常漏的三个点。
3. K8s 需要显式配置 `topologySpreadConstraints`，不会自动打散。
4. 验证方法：禁掉一个 AZ 的流量，看什么会挂。
