<!-- part: 五、组织与流程 -->
# 第 12 章　演练体系：从一次性实验到常态化

> 大多数团队的混沌工程死在一件事上：**第一次演练很成功，然后再也没有第二次**。原因不是工具不行，是没有把它变成流程的一部分。这一章讲怎么从"某个人想做一次演练"变成"每个月固定有人在做、有制度保障、有指标考核"的常态化体系。

## 12.1 为什么一次性演练必然消亡

先看一个典型的时间线：

```
第 1 月：读完混沌工程的书，决定搞一次演练
第 2 月：准备环境、写脚本、协调各方，终于做成一次
第 3 月：写了个漂亮的复盘报告，被表扬
第 4 月：想再做一次，发现"上次那个脚本找不到了"
第 5 月：有人说"最近太忙，下个月吧"
第 6 月：没人再提
```

这条曲线有名字：**热情衰减曲线**。它的根本原因是：**演练的成本落在个人身上，收益落在组织身上，而个人没有动力承担成本**。

要打破它，必须让演练满足三个条件：

| 条件 | 含义 | 反例 |
|---|---|---|
| **低成本** | 从"想做"到"做成"的路径 < 1 天 | 每次都要从零搭环境 |
| **有归属** | 有明确的团队和人对它负责 | "大家一起搞" |
| **被计量** | 有指标证明它有用 | 只在出事时才想起它 |

### 12.1.1 三个阶段的成熟度

演练体系的建设通常走三步，每一步解决一个问题：

```
┌─────────────────────────────────────────────────────┐
│ 阶段一：可重复（Repeatable）                         │
│   解决"每次都要从零开始"                             │
│   标志：一条命令能跑完一次标准实验                    │
├─────────────────────────────────────────────────────┤
│ 阶段二：可编排（Orchestrated）                       │
│   解决"一个人做不了复杂演练"                         │
│   标志：多故障组合、有前置检查、有自动判读            │
├─────────────────────────────────────────────────────┤
│ 阶段三：常态化（Continuous）                         │
│   解决"没人做就没人做"                               │
│   标志：进 CI/CD、进发布流程、有演练日历              │
└─────────────────────────────────────────────────────┘
```

这三步不能跳。直接做第三步（进 CI/CD），但没有第一、二步的积累，结果是 CI 里加了一堆跑不通的脚本，最后被人注释掉。

## 12.2 阶段一：让实验可重复

### 12.2.1 实验即代码

第一个也是最基础的转变：**把实验从"手工操作"变成"仓库里的文件"**。

```
chaos-experiments/
├── README.md
├── catalog/                      # 实验目录（可用实验的清单）
│   ├── redis-master-failover.yaml
│   ├── mysql-replica-lag.yaml
│   ├── kafka-broker-kill.yaml
│   └── network-partition.yaml
├── schedules/                    # 定时执行的定义
│   ├── daily-smoke.yaml
│   └── weekly-full.yaml
├── runbooks/                     # 每个实验的执行手册
│   └── redis-master-failover.md
└── results/                      # 历史结果（可由 CI 自动生成）
    └── 2025-12-03-redis-failover.json
```

```yaml
# ═══ catalog/redis-master-failover.yaml ═══
# 这是一个"可重复的实验"应该包含的完整信息
apiVersion: chaos.example.com/v1
kind: Experiment
metadata:
  name: redis-master-failover
  labels:
    tier: critical
    domain: cache
spec:
  # ── 1. 为什么做这个实验 ──
  hypothesis: |
    当 Redis 主节点被强制终止时，哨兵应在 30 秒内完成切换，
    订单服务的主接口成功率保持在 95% 以上，
    且不出现因会话丢失导致的用户登出。

  # ── 2. 前提条件（不满足就不跑）──
  preconditions:
    - check: cluster.redis.replicas == 2
      message: "必须有 2 个从节点才能做切换演练"
    - check: cluster.redis.sentinel.count >= 3
      message: "哨兵至少 3 个才有 quorum"
    - query: |
        sum(rate(http_requests_total{service="order",code=~"5.."}[5m]))
        / sum(rate(http_requests_total{service="order"}[5m]))
      expect: "< 0.001"
      message: "基线错误率必须低于 0.1%"
    - check: business_hours == false
      message: "只允许在非业务时段执行"

  # ── 3. 操作步骤 ──
  steps:
    - name: baseline
      action: capture_baseline
      duration: 120s
      metrics: [order.success_rate, order.p99, redis.failover_time]

    - name: inject
      action: pod-kill
      target:
        namespace: app
        selector: { app: redis, role: master }
      grace_period: 0

    - name: observe
      duration: 180s
      assertions: &assertions
        - metric: order.success_rate
          operator: ">="
          value: 0.95
        - metric: redis.failover_time_seconds
          operator: "<="
          value: 30
        - metric: auth.logout_rate
          operator: "<="
          value: 0.01

  # ── 4. 失败时的回滚 ──
  abort:
    on_assertion_failure: true
    actions:
      - restart: { namespace: app, selector: { app: redis } }
      - notify: { channel: "#chaos-alerts" }

  # ── 5. 结果怎么记录 ──
  result:
    format: json
    retain: 90d
    assertions: *assertions
```

::: tip 一句话记住
一个实验能不能重复，就看**别人拿到这个文件能不能在半小时内跑起来**。做不到，就还是"某个人的脚本"。
:::

### 12.2.2 一条命令跑完

```bash
# ═══ 理想的用法：一条命令 ═══
./chaos run catalog/redis-master-failover.yaml --env staging

# 输出：
# ✓ Preconditions passed (4/4)
# ✓ Baseline captured: success=99.98%, p99=178ms
# ⚡ Injecting: pod-kill redis-master
# ⏱ Observing 180s...
#   t+10s  success=99.80%  p99=190ms
#   t+20s  success=91.20%  p99=3020ms   ← 切换期间
#   t+25s  success=99.60%  p99=210ms   ← 恢复
# ══════════════════════════════════════
# Assertions:
#   order.success_rate        99.60% ≥ 95%    PASS
#   redis.failover_time       22.4s ≤ 30s     PASS
#   auth.logout_rate          0.30% ≤ 1%      PASS
# ══════════════════════════════════════
# Result: PASS  (failover 22.4s, 3 assertions passed)
# Report: results/2025-12-03-redis-failover.json
```

这个体验的关键是 **assertions 自动判读**。如果没有自动判读，演练的结论就靠人看图表，而人对图表的解读会随心情变化——今天觉得"这个抖动还好"，明天觉得"这个抖动不能接受"。

### 12.2.3 实验结果的数据结构

```json
{
  "experiment": "redis-master-failover",
  "id": "20251203-140322-a7f2",
  "env": "staging",
  "started_at": "2025-12-03T14:03:22Z",
  "ended_at": "2025-12-03T14:08:41Z",
  "result": "PASS",
  "hypothesis": "Redis 主节点被终止时，哨兵 30s 内切换，订单成功率 ≥95%",
  "baseline": {
    "order.success_rate": 0.9998,
    "order.p99_ms": 178,
    "redis.failover_time_s": null
  },
  "timeline": [
    {"t": 0,   "event": "baseline_start"},
    {"t": 120, "event": "inject_pod_kill", "target": "redis-master-0"},
    {"t": 131, "event": "sentinel_detect"},
    {"t": 142, "event": "new_master_elected", "node": "redis-master-1"},
    {"t": 144, "event": "clients_reconnected"},
    {"t": 300, "event": "observe_end"}
  ],
  "metrics": {
    "order.success_rate": {"min": 0.912, "final": 0.996, "samples": 181},
    "redis.failover_time_s": 22.4,
    "auth.logout_rate": 0.003
  },
  "assertions": [
    {"metric": "order.success_rate", "op": ">=", "expect": 0.95, "actual": 0.996, "pass": true},
    {"metric": "redis.failover_time_s", "op": "<=", "expect": 30, "actual": 22.4, "pass": true},
    {"metric": "auth.logout_rate", "op": "<=", "expect": 0.01, "actual": 0.003, "pass": true}
  ],
  "findings": [
    "切换期间 22 秒内 3.2% 的请求失败，符合预期",
    "会话未丢失，说明 Redis 持久化 + 主从同步正常"
  ],
  "artifacts": {
    "grafana_snapshot": "https://grafana.example.com/snap/abc123",
    "logs": "s3://chaos-artifacts/20251203-140322-a7f2/"
  }
}
```

这个结构最重要的部分是 **`timeline` 和 `findings`**。三个月后有人问"上次 Redis 切换演练什么情况"，看这个 JSON 就够了，不用去翻 Grafana。

## 12.3 阶段二：编排复杂演练

### 12.3.1 为什么需要编排

一个真实场景的故障从来不是单一的：

```
真实故障：机房空调故障 → 3 台服务器过热降频 → 
          Redis 主节点响应慢 → 哨兵误判切换 → 
          新主数据落后 → 缓存脏数据 → 
          订单服务读到旧价格 → 用户下单价格错误
```

要演练这个，需要：先让 Redis 变慢，再触发切换，同时保持业务流量，最后检查数据一致性。这是 5 个步骤，每步之间有时间关系和条件判断。

### 12.3.2 编排的三要素

| 要素 | 作用 | 例子 |
|---|---|---|
| **串并行** | 步骤之间的时序 | 先注入 A，30 秒后再注入 B |
| **条件等待** | 等某个现象出现再继续 | 等到 lag > 1000 再做下一步 |
| **清理保证** | 无论成败都要清理 | `defer` 语义 |

```yaml
apiVersion: chaos.example.com/v1
kind: Scenario
metadata:
  name: cache-avalanche-chain
spec:
  hypothesis: |
    在 Redis 主节点慢 + 主从切换的复合故障下，
    订单服务不应产生错误价格，且 P99 < 3s

  flow:
    - name: traffic
      type: load
      rate: 200rps
      duration: 10m
      target: order-service

    - name: slow-redis
      type: inject
      depends_on: traffic
      wait: 30s
      action: network-delay
      params: { target: redis-master, delay: 200ms }
      duration: 4m

    - name: trigger-failover
      type: inject
      depends_on: slow-redis
      wait_until:
        metric: redis.master.p99_ms
        operator: ">"
        value: 500
        timeout: 120s
      action: pod-kill
      params: { target: redis-master, grace_period: 0 }

    - name: wait-recovery
      type: wait
      depends_on: trigger-failover
      wait_until:
        metric: redis.sentinel.new_master_ready
        value: true
        timeout: 60s

    - name: check-integrity
      type: verify
      depends_on: wait-recovery
      commands:
        - name: no-wrong-price
          query: |
            count(order_total{mismatch="true"})
          expect: "== 0"
        - name: latency-recovered
          query: |
            histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket{service="order"}[1m])) by (le))
          expect: "< 0.5"

  cleanup:
    always:
      - restore: { target: redis-master, delay: 0 }
      - delete: { kind: PodChaos, labelSelector: { chaos-group: cache-avalanche } }
```

### 12.3.3 清理保证：最容易被忽略的部分

::: warn 演练制造的资源泄漏，比故障本身更危险
一个实验忘了删 `NetworkChaos`，结果那条 500ms 延迟规则在集群里留了两周。这两周的"偶发慢"被排查了无数次，最后才发现是一个演练遗留。

**规矩**：所有注入的资源必须带统一的 label，清理时按 label 删，而不是按名字删。

```bash
# 注入时带 label
kubectl label networkchaos my-exp chaos-group=exp-20251203

# 清理时按 label（不关心具体名字）
kubectl delete chaoses --all -n chaos-testing -l chaos-group=exp-20251203
```
:::

更好的做法是**在实验定义里写明 cleanup，并且由执行器强制执行**（类似 `defer`）。混沌工程的框架（Litmus、Chaos Mesh Workflow）都可以做到这一点。

### 12.3.4 演练的执行者：机器还是人

这是个容易争论的问题。经验答案是：

| 演练类型 | 执行者 | 原因 |
|---|---|---|
| 冒烟实验（单点、低风险） | 机器（定时） | 高频，人工成本太高 |
| 标准实验（有 runbook） | 机器执行 + 人观察 | 机器执行准确，人负责判断异常 |
| 探索性实验（不知道会发生什么） | 人执行 | 需要临场判断 |
| 游戏日（GameDay） | 人 | 目的就是练习人的反应 |

**机器执行 + 人观察**是最常见的组合。人不需要操作，但要在场——因为自动断言只能覆盖你想到的情况，想不到的情况需要人现场判断是否立即中止。

## 12.4 阶段三：常态化

### 12.4.1 融入研发流程的四个位置

```
需求 → 开发 → 单测 → 集成测试 → 预发环境 → 灰度 → 全量
                        ↑           ↑          ↑
                     位置①        位置②      位置③
                                    ↑
                              位置④：生产环境定时

位置①：PR 合入后自动跑"依赖故障"实验
位置②：发布前跑"本服务相关的故障注入"
位置③：灰度期间注入"小比例故障"，验证降级
位置④：每天/每周固定时间在生产跑
```

**位置②（发布前）最容易被接受**，因为它和"质量门禁"的概念一致：

```yaml
# ═══ CI 里的故障验证门禁 ═══
stages:
  - test
  - chaos-verify        # 新增
  - deploy-staging
  - approval
  - deploy-prod

chaos-verify:
  stage: chaos-verify
  script:
    # 只跑和本次改动相关的实验
    - ./chaos select --changed-services=$(git diff --name-only HEAD~1) \
        --output /tmp/experiments.txt
    - cat /tmp/experiments.txt | while read e; do
        ./chaos run $e --env staging --fail-fast || exit 1
      done
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  allow_failure: false
```

::: warn 别一上来就把所有实验放进 CI
CI 里的实验必须满足三个条件：**快（< 5 分钟）、稳（不 flaky）、无副作用**。大部分"网络分区""杀掉主库"这类实验都不满足，强行放进 CI 的结果是天天失败，然后被人加 `allow_failure: true`，最后彻底失效。

CI 里只放**轻量级实验**：单个 Pod 的延迟、单个依赖的 503、缓存失效。重量级的放定时任务或 GameDay。
:::

### 12.4.2 演练日历

最有效的常态化手段，比任何工具都管用：

```
┌───────────┬────────────────────────────────────────────┐
│ 每天      │ 冒烟实验（自动）：随机选 1 个低风险实验     │
│ 每周三    │ 标准实验（自动+人观察）：1 个中风险实验     │
│ 每月第一个│ GameDay（人工）：1 个复合场景               │
│ 每季度    │ 全域演练（人工）：跨团队、含灾备切换        │
│ 大促前    │ 专项演练：容量 + 依赖故障组合               │
└───────────┴────────────────────────────────────────────┘
```

日历的作用不是"多跑几次"，而是**把演练变成可预期的**。可预期意味着：
- 业务方可以提前知道"周三下午 Redis 可能闪断一下"
- 值班表可以安排人在场
- 不会因为"没人知道"而被投诉

### 12.4.3 演练的考核：三个指标

考核指标设计得不好，会直接毁掉整个体系。常见的错误指标：

| ❌ 错误指标 | 为什么会毁掉体系 |
|---|---|
| 演练次数 | 会为了凑次数跑无意义的实验 |
| 发现的 bug 数 | 会故意设计容易出 bug 的实验 |
| 实验成功率 | 会只跑一定能通过的实验，失去发现价值 |

**正确的指标有三类**：

```
1. 覆盖率（Coverage）
   - 关键服务中有演练实验的比例
   - 关键依赖中有故障注入覆盖的比例
   - 目标：从 20% → 80%

2. 有效性（Effectiveness）
   - 演练发现的真实缺陷数（不是实验失败数）
   - 缺陷的平均修复时长
   - 演练后 90 天内同类型故障的重发率

3. 时效性（Timeliness）
   - 从代码合入到有对应实验覆盖的时长
   - 演练结论转化为改进的周期
   - 目标：< 2 周
```

::: tip 一句话记住
考核"覆盖率"和"修复率"，不考核"次数"和"成功率"。前者推动体系变好，后者推动体系造假。
:::

## 12.5 组织：谁来做这件事

### 12.5.1 三种组织形态

| 形态 | 描述 | 适用阶段 | 风险 |
|---|---|---|---|
| **虚拟团队** | 各团队出 1 人，兼职 | 起步期 | 容易散架 |
| **平台团队** | 1 个专职小团队做平台，业务团队执行 | 成长期 | 平台和业务脱节 |
| **嵌入式** | 每个业务团队有 1 个 Chaos Champion | 成熟期 | 依赖个人 |

大多数公司走的是：**平台团队建能力 → 虚拟团队推广 → 嵌入式常态**。

### 12.5.2 Chaos Champion 的角色定义

这个角色是整个体系的关键。它的职责不是"跑实验"，是：

1. **为本团队维护实验目录**：哪些服务、哪些依赖、哪些故障场景
2. **组织本团队的 GameDay**：每季度至少一次
3. **审查实验结果**：判断"这个抖动是否可接受"
4. **推动改进落地**：把演练发现的问题转成需求单
5. **做知识的二传手**：把别的团队的教训带到自己团队

```markdown
# ═══ Chaos Champion 的季度检查清单 ═══
## 覆盖率
- [ ] 本团队所有 P0 服务的依赖清单已更新
- [ ] 每个 P0 依赖至少有 1 个对应的故障实验
- [ ] 上个季度新增的服务已有实验覆盖

## 执行
- [ ] 本季度完成至少 1 次 GameDay
- [ ] 所有实验在最近 90 天内至少执行过一次
- [ ] 失败实验的修复项已全部关闭

## 沉淀
- [ ] 新发现的故障模式已写入团队知识库
- [ ] 改进项的落地情况已在复盘会上过一遍
```

### 12.5.3 与 SRE / 运维的分工

演练体系和 SRE 的日常工作有交叉，需要划清边界：

| 事项 | 归谁 |
|---|---|
| 实验平台的建设和维护 | 平台团队 |
| 实验的设计和执行 | 业务团队（Champion 主导） |
| 演练引发的生产事故 | SRE 负责处理 |
| 演练发现的问题的修复 | 业务团队 |
| 演练制度、日历、考核 | SRE / 稳定性负责人 |
| 演练结果的汇总和健康度 | SRE |

一条关键原则：**演练引发的事故，算演练的成本，不算事故**。如果不这样约定，没人敢做有风险的实验。

::: warn 一定要在制度里写清楚"演练免责"
"演练期间，由注入故障直接导致的业务影响不计入 SLA 违约、不计入个人事故考核。" 这句话必须写在制度文件里，并且被管理层明确背书。

没有这句话，Champion 会本能地选择"最安全的实验"——也就是没有价值的实验。
:::

## 12.6 从 0 到 1 的落地路线

### 12.6.1 前 90 天

```
第 1–2 周：立项与授权
  · 找到业务方（不是技术方）的痛点：上次故障损失多少？
  · 拿到"演练免责"的书面授权
  · 确定第一个试验田：1 个服务、1 个团队、1 个故障场景

第 3–4 周：第一次手工演练
  · 不追求工具，手工执行
  · 重点是走完流程：假设 → 注入 → 观测 → 复盘
  · 产出第一份复盘报告（这是后续说服别人的材料）

第 5–8 周：可重复化
  · 把第一次的实验写成 YAML
  · 实现自动断言判读
  · 建实验目录仓库

第 9–10 周：第二个团队
  · 带着第一个团队的复盘报告去谈
  · 复制流程，不复制工具（工具还没成熟）

第 11–12 周：定制度
  · 演练日历
  · Champion 角色
  · 考核指标
  · 第一次月度 GameDay
```

### 12.6.2 前 12 个月的关键决策点

| 时间 | 决策 | 错误选择 |
|---|---|---|
| 第 1 月 | 先做工具还是先做演练 | 先做工具（做完没人用） |
| 第 3 月 | 是否引入商业平台 | 过早引入（需求还没清楚） |
| 第 6 月 | 是否进 CI/CD | 全面进入（大量 flaky） |
| 第 9 月 | 是否考核 | 考核次数（体系造假） |
| 第 12 月 | 是否扩展到生产 | 直接全量（一次事故全毁） |

### 12.6.3 常见的三种"死亡方式"

```
死亡方式 1：做成一个项目
  有明确的起止时间，交付一份报告，然后团队解散。
  对策：从一开始就定位为"能力建设"，不是"项目交付"。

死亡方式 2：被一次事故杀死
  第一次生产演练引发了真实故障，管理层叫停。
  对策：从非核心业务开始；提前准备回滚；明确免责。

死亡方式 3：被完美主义拖死
  想把工具做到完美再推广，做了 8 个月还没上线。
  对策：第一个版本用 shell 脚本 + kubectl 就够了。
```

## 12.7 本章小结

演练体系的建设，本质是把"个人英雄主义"变成"组织能力"。三件事必须做到：

1. **实验即代码**：可重复是前提，一个别人能在半小时内跑起来的 YAML，胜过十次手把手教学。
2. **编排与清理**：复杂场景必须能编排，但更重要的是**清理保证**——遗留的故障注入比故障本身更危险。
3. **制度与免责**：没有免责条款的演练制度，只会催生"安全但无用"的实验。

下一章讲 GameDay——这是把演练从"技术活动"变成"组织活动"的关键形式，也是唯一能同时锻炼**系统**和**人**的演练方式。
