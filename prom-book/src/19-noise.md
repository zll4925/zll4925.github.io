# 第 19 章　降噪与分级：别把值班的人逼疯

有一个数字值得所有做监控的人记住：**如果一个人每班收到超过 20 条告警，其中一半是不可行动的，他会在两周内开始忽略所有告警。**

这就是告警疲劳。一旦发生，监控系统就失效了 —— 不是技术失效，是**组织失效**。而恢复它比搭建它难十倍。

这一章讲怎么从源头控制噪音。

## 19.1 先算一笔账

一个 50 人团队，值班 24×7，每班 8 小时：

| 每班告警数 | 每周总量 | 结果 |
|---|---|---|
| 5 条 | 105 条 | 每条都会认真看 |
| 20 条 | 420 条 | 开始"扫一眼就关" |
| 50 条 | 1050 条 | 只看标题，不看内容 |
| 200 条 | 4200 条 | 全部静音，等用户投诉 |

**阈值在 20 条左右。** 超过之后，告警就从"保护"变成了"噪音源"。

所以降噪不是"优化"，是**维持监控系统有效性的必要条件**。

## 19.2 分级：只有三级

很多团队分了五级甚至七级，最后没人记得清。**三级足够**：

| 级别 | 定义 | 响应 | 通知方式 | 占比目标 |
|---|---|---|---|---|
| **P0 / critical** | 用户已经在受影响，或马上会 | 立即（5 分钟内） | 电话 + 短信 + IM | < 5% |
| **P1 / warning** | 有风险，但用户还没感知 | 工作时间内（4 小时） | IM + 工单 | < 25% |
| **P2 / info** | 只记录，不需要行动 | 不需要 | 只进看板 | 其余 |

关键判断标准不是"严重程度"，而是 **"用户是否已经受影响"**。

| 现象 | 级别 | 理由 |
|---|---|---|
| 支付接口 5xx > 5% | P0 | 用户在丢单 |
| 单台机器磁盘 4 小时写满 | P1 | 还没影响，但会 |
| 某个非核心服务 P99 翻倍 | P1 | 用户可能有感知 |
| 证书 30 天后过期 | P2 | 还早，但要有记录 |
| 某个 Pod 重启了一次 | P2 | 自愈了，不需要人 |

::: warn 最常见的问题：把 P1 当 P0
"磁盘使用率 80%" 报成 P0，半夜打电话。这就是典型的级别错配 —— 它不影响用户，而且 80% 到写满可能还有一周。

**级别错配比漏报更伤团队**，因为它会训练出"所有告警都可以等明天看"的习惯，然后真正的 P0 也被忽略。
:::

## 19.3 Alertmanager 的四个时间参数

这四个参数决定了"什么时候发、发几次"，理解它们能消掉一半噪音：

```yaml
route:
  group_by: ['alertname', 'job']
  group_wait: 30s          # 第一批告警等多久再发（攒一起）
  group_interval: 5m       # 同一组有新告警时，多久再发
  repeat_interval: 4h      # 没恢复的告警，多久重发一次
```

| 参数 | 作用 | 调大的后果 | 调小的后果 |
|---|---|---|---|
| `group_wait` | 攒批 | 首次通知变慢 | 同一故障发很多条 |
| `group_interval` | 同组更新频率 | 新告警被延迟 | 通知太频繁 |
| `repeat_interval` | 重复提醒 | 可能忘记未恢复的告警 | 刷屏 |

**典型场景的取值：**

| 场景 | group_wait | repeat_interval |
|---|---|---|
| 核心业务 P0 | 10s | 30m |
| 一般 P1 | 30s | 4h |
| 批量类 P2 | 5m | 24h |

`group_by` 是最有讲究的：它决定"哪些告警会被合并成一条"。

```yaml
# 按 alertname + job 合并：同一个服务的 10 个实例挂了，只发一条
group_by: ['alertname', 'job']

# 按 instance 合并：每个实例单独一条（适合需要精确定位的场景）
group_by: ['alertname', 'instance']
```

::: tip 一个实用技巧
`group_by: ['alertname', 'cluster', 'job']` 是最常用的组合。它保证"同一个服务在同一集群的同类问题"合成一条，同时不会把不同服务混在一起。
:::

## 19.4 抑制（inhibition）：一条告警压掉一批

抑制的规则是：**当 A 已经触发时，屏蔽 B。**

```yaml
inhibit_rules:
  # 1. 实例挂了，就别再报它上面的服务不可用
  - source_matchers: [alertname="InstanceDown"]
    target_matchers: [alertname=~"ApiHighErrorRate|ApiLatencyHigh"]
    equal: ['instance']

  # 2. 集群级别故障时，屏蔽所有单点告警
  - source_matchers: [alertname="ClusterNotReady"]
    target_matchers: [severity="warning"]
    equal: ['cluster']

  # 3. 维护窗口内，屏蔽该实例所有告警
  - source_matchers: [alertname="MaintenanceWindow"]
    target_matchers: [severity=~"warning|info"]
    equal: ['instance']
```

`equal` 是关键：只有当这些标签**值相同**时才抑制。上面第 1 条的意思是"同一个 instance 上，如果 InstanceDown 已触发，就不再报它的错误率"。

如果没有 `equal`，抑制会变成"只要 A 触发，屏蔽所有 B"，范围过大，可能把真正的问题也屏蔽掉。

::: warn 抑制规则写错的后果很严重
抑制是"看不见的过滤器"。写错了，告警会被静默丢弃，而且**没有任何提示**。

所以：抑制规则上线后，一定要在 Alertmanager 的 `/#/alerts` 页面确认"被抑制的告警"列表里有你预期的那些，且没有意外的。
:::

## 19.5 静默（silence）：临时的、手动的

静默用于"我知道现在会报警，先别报"：

```bash
# 命令行创建静默（4 小时）
amtool silence add alertname=~".*" instance="10.0.1.11:9100" \
  --duration=4h --comment="更换磁盘" --author="zhangsan"
```

静默和抑制的区别：

| | 抑制 | 静默 |
|---|---|---|
| 触发方式 | 自动（基于规则） | 手动 |
| 持续时间 | 跟源告警一致 | 固定时长 |
| 适合 | 级联故障 | 计划维护 |

**静默必须有到期时间和理由。** 一个没有到期时间的静默，等于永久关闭监控 —— 这在真实事故里出现过很多次（"临时静默一下"→ 三个月后发现一直没恢复）。

## 19.6 一份完整的 Alertmanager 配置

```yaml
global:
  resolve_timeout: 5m
  smtp_smarthost: "smtp.example.com:587"
  smtp_from: "alert@example.com"

route:
  receiver: "default"
  group_by: ['alertname', 'cluster', 'job']
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h

  routes:
    # P0：立即打电话
    - matchers: [severity="critical"]
      receiver: "oncall-phone"
      group_wait: 10s
      repeat_interval: 30m
      continue: false

    # 数据库相关：走 DBA 组
    - matchers: [team="dba"]
      receiver: "dba-im"
      group_wait: 30s
      repeat_interval: 2h
      continue: true          # 继续匹配下面的规则

    # 工作时间外的 P1：不打扰，等上班
    - matchers: [severity="warning"]
      receiver: "im"
      mute_time_intervals: ["offhours"]
      repeat_interval: 12h

    # P2：只进看板
    - matchers: [severity="info"]
      receiver: "null"

receivers:
  - name: "default"
    webhook_configs:
      - url: "http://alert-router:8080/hook"

  - name: "oncall-phone"
    webhook_configs:
      - url: "http://alert-router:8080/p0"
    # 实际项目里通常是 pagerduty / 电话告警网关

  - name: "dba-im"
    webhook_configs:
      - url: "http://alert-router:8080/dba"

  - name: "im"
    webhook_configs:
      - url: "http://alert-router:8080/im"

  - name: "null"

time_intervals:
  - name: "offhours"
    time_intervals:
      - weekdays: ['saturday', 'sunday']
      - times:
          - start_time: '20:00'
            end_time: '09:00'

inhibit_rules:
  - source_matchers: [alertname="InstanceDown"]
    target_matchers: [severity=~"warning|info"]
    equal: ['instance']
```

几个值得注意的细节：

- **`continue: true`** 让告警继续匹配后续路由。用于"既发给团队，也发给总值班"。
- **`receiver: "null"`** 是官方支持的"黑洞"，用来丢弃 P2。比在 Prometheus 侧不产生告警更灵活。
- **`mute_time_intervals`** 让 P1 在工作时间外静音。这比"所有告警都半夜叫人"人性得多。

## 19.7 怎么量化噪音

降噪要有数据支撑，三个指标：

```promql
# 1. 每班次告警数（按 severity 分组）
sum by (severity) (increase(alertmanager_alerts_received_total[8h]))

# 2. 通知发送数（这个才是人真正收到的）
sum by (integration) (increase(alertmanager_notifications_total[8h]))

# 3. 告警"存活时间"中位数（太短 = 抖动，太长 = 没人处理）
histogram_quantile(0.5, rate(alertmanager_alert_duration_seconds_bucket[1d]))
```

第 3 条特别有用：**如果大量告警的存活时间 < 2 分钟，说明它们是抖动，应该加 `for` 或 `keep_firing_for`。**

::: do 一次降噪专项
1. 导出过去 7 天的全部告警（Alertmanager API `/api/v2/alerts`）。
2. 按 `alertname` 分组计数，找出 Top 10。
3. 对每一条问："它可行动吗？"
4. 不可行动的：加 `for`、降级、或删掉。
5. 可行动但重复的：加抑制规则。

一次专项通常能砍掉 50%～70% 的噪音。
:::

## 19.8 这一章要记住的四件事

1. **每班超过 20 条告警，团队就会开始忽略**，这是硬阈值。
2. **只有三级：P0 影响用户、P1 有风险、P2 只记录**，级别错配比漏报更伤。
3. **抑制规则是"看不见的过滤器"**，上线后必须验证被抑制列表。
4. **静默必须有到期时间**，否则等于永久关闭监控。

下一章讲 SLO。它是"告警阈值从哪来"这个问题的正解 —— 不是拍脑袋，而是从"用户能忍受多少失败"倒推。
