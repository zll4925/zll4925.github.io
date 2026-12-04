<!-- part: 第六部分　生产化 -->
# 第 24 章　把 Prometheus 自己管起来

监控系统本身也是一个生产系统。它挂了，你就瞎了。而"瞎了"这件事往往发生在你最需要它的时候 —— 因为故障通常是全局性的。

这一章讲四件事：**自监控、高可用、配置管理、安全**。

## 24.1 自监控：谁来看监控系统

Prometheus 暴露了几百个自己的指标，但真正需要告警的只有 12 个：

| 指标 | 含义 | 告警条件 |
|---|---|---|
| `up == 0` | 目标挂了 | 持续 2m |
| `prometheus_tsdb_head_series` | 活跃序列数 | 日增 > 20% |
| `prometheus_target_scrapes_exceeded_timeout_total` | 抓取超时数 | 增速 > 0 |
| `prometheus_target_scrape_pool_sync_errors_total` | 服务发现失败 | 增速 > 0 |
| `prometheus_rule_evaluation_failures_total` | 规则求值失败 | 增速 > 0 |
| `prometheus_config_last_reload_successful` | 配置重载状态 | == 0 |
| `prometheus_remote_storage_samples_dropped_total` | 远程写丢数据 | 增速 > 0 |
| `prometheus_tsdb_wal_corruptions_total` | WAL 损坏 | 增速 > 0 |
| `prometheus_engine_query_duration_seconds` | 查询延迟 | P99 > 10s |
| `prometheus_rule_group_last_duration_seconds` | 规则耗时 | > interval 的 50% |
| `prometheus_notifications_errors_total` | 告警发送失败 | 增速 > 0 |
| `node_filesystem_avail_bytes` | 磁盘剩余 | 预计 4h 满 |

::: warn 用一个"独立的" Prometheus 监控主 Prometheus
如果主 Prometheus 挂了，它自己的 `up == 0` 也发不出来。标准做法是：

- 部署一个小的、独立的 Prometheus（只抓主集群的 Prometheus + Alertmanager）；
- 或者用外部的黑盒探测（如 blackbox_exporter 在另一台机器上探 `/metrics`）。

**这个"监控的监控"必须和主系统故障域隔离** —— 不同机器、不同网络、最好不同机房。
:::

## 24.2 一份可以直接用的自监控规则

```yaml
groups:
  - name: prometheus-self
    rules:
      - alert: PrometheusConfigReloadFailed
        expr: prometheus_config_last_reload_successful == 0
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "Prometheus 配置重载失败"
          description: "新配置未生效，检查 promtool check config"

      - alert: PrometheusRuleEvaluationSlow
        expr: |
          prometheus_rule_group_last_duration_seconds
          > prometheus_rule_group_interval_seconds * 0.5
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "规则组 {{ $labels.rule_group }} 求值耗时超过 interval 的 50%"

      - alert: PrometheusTSDBHighCardinality
        expr: |
          prometheus_tsdb_head_series > 1500000
          or
          (prometheus_tsdb_head_series / prometheus_tsdb_head_series offset 1d) > 1.2
        for: 30m
        labels: { severity: warning }
        annotations:
          summary: "序列数 {{ $value }}，接近容量上限或在快速增长"

      - alert: PrometheusRemoteWriteDropping
        expr: rate(prometheus_remote_storage_samples_dropped_total[5m]) > 0
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "远程写正在丢数据，检查后端容量与网络"

      - alert: PrometheusScrapeTimeouts
        expr: rate(prometheus_target_scrapes_exceeded_timeout_total[5m]) > 0.1
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "有目标抓取持续超时，可能是该目标响应慢或网络问题"
```

## 24.3 高可用：双副本 + 去重

标准架构：

```text
            ┌──────────────┐
   targets ─┤ Prometheus A │──┐
            └──────────────┘  │
            ┌──────────────┐  ├──→ 查询层去重 ──→ Grafana
   targets ─┤ Prometheus B │──┘
            └──────────────┘
              完全相同配置
              仅 external_labels.replica 不同
```

要点：

1. **两个实例抓同一批 target**（不是主备）。
2. `external_labels` 里加 `replica: a` / `replica: b`。
3. 查询时由 Thanos Querier / Mimir 按 `replica` 去重（保留一份）。
4. Alertmanager 也要双实例组成集群，避免单点。

::: note 为什么不节省一半采集？
因为"监控数据缺一块"的代价远大于"多采一份"的成本。而且双副本让查询可以负载均衡（两个都能查），整体查询能力反而更强。
:::

Alertmanager 集群配置：

```bash
# 两个实例，互相发现
alertmanager --cluster.peer=am-1:9094 --cluster.peer=am-2:9094
```

集群里的静默和通知状态会自动同步。注意：**集群不做数据分片**，每个实例都持有全量告警，只是通知去重。

## 24.4 配置管理：配置即代码

Prometheus 的配置手改是灾难的开始。三个必须做的：

**第一，配置进 Git，走 PR。**

```text
prometheus-config/
├── prometheus.yml
├── rules/
│   ├── availability.yml
│   ├── resource.yml
│   └── slo.yml
├── tests/
│   └── slo_test.yml
└── .github/workflows/ci.yml
```

**第二，CI 里跑校验。**

```yaml
# .github/workflows/ci.yml
name: validate
on: [pull_request]
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: promtool check config
        run: |
          docker run --rm -v $PWD:/cfg prom/prometheus:latest \
            promtool check config /cfg/prometheus.yml
      - name: promtool test rules
        run: |
          docker run --rm -v $PWD:/cfg prom/prometheus:latest \
            promtool test rules /cfg/tests/*.yml
```

**第三，热重载而不是重启。**

```bash
# 方式一：SIGHUP
kill -HUP $(pidof prometheus)

# 方式二：开启生命周期 API 后 POST
curl -X POST http://localhost:9090/-/reload
```

热重载失败不会中断服务（旧配置继续生效），但会设置 `prometheus_config_last_reload_successful = 0`。**所以这条指标必须告警**，否则你会以为新配置生效了，实际上没有。

::: warn 热重载不会重载什么
- 命令行参数（`--storage.tsdb.*`、`--query.*`）改了必须重启；
- 已有的 scrape 状态、WAL 内容不会重置；
- Recording Rule 产生的历史数据不会重算。

**改命令行参数 = 重启 = 有短暂的数据缺口。** 所以能放进配置文件的，不要用命令行参数。
:::

## 24.5 安全：四件必做的事

Prometheus 的默认配置对安全几乎零防护。上线前至少做这四件：

**第一，不要暴露到公网。** 9090 端口等于"完整的数据读取 + 部分管理权限"。用反向代理加认证，或者只在内网。

**第二，关掉管理 API。**

```yaml
# 默认就是关的，别打开
# --web.enable-admin-api
```

这个 API 能删除数据、创建快照。除非你确实需要（比如做备份脚本），否则不要开。

**第三，加 TLS 和认证。**

```yaml
# Prometheus 2.45+ 原生支持
tls_server_config:
  cert_file: /etc/prom/cert.pem
  key_file: /etc/prom/key.pem
basic_auth_users:
  admin: $2y$10$...   # htpasswd 生成的 bcrypt
```

**第四，抓取侧也要认证。** 很多 exporter 暴露了敏感信息（环境变量、连接串）：

```yaml
scrape_configs:
  - job_name: app
    basic_auth:
      username: prometheus
      password_file: /etc/prom/scrape-pass
```

## 24.6 升级：一个不能跳的流程

Prometheus 的升级相对平滑（单二进制，数据格式向后兼容），但有几步不能省：

```bash
# 1. 备份配置和规则（数据不用备，但配置必须）
tar czf prom-config-$(date +%F).tgz /etc/prometheus/

# 2. 看 changelog 里的 breaking changes
#    尤其关注：PromQL 行为变化、配置项废弃、TSDB 格式变化

# 3. 在 staging 用同样的数据量跑 24 小时
#    重点看：内存、查询延迟、规则求值耗时

# 4. 滚动升级（高可用架构下，先升 B 再升 A）
systemctl stop prometheus-b
# 替换二进制
systemctl start prometheus-b
# 确认 B 的 /-/ready 返回 200，且查询正常

# 5. 观察 30 分钟，再升 A
```

::: warn 大版本升级的常见坑
- **2.x → 3.x**：PromQL 的一些边界行为变了（比如 `rate()` 对 staleness 的处理），告警阈值可能需要重校。
- **TSDB 格式**：新版本写的 block 旧版本读不了，**回滚会丢升级后的数据**。
- **配置项废弃**：废弃项通常先警告几个版本再移除，别等到移除才改。

升级前一定在 staging 用**生产规模的样本数据**验证，小数据量测不出问题。
:::

## 24.7 一份上线检查清单

| 类别 | 检查项 | 必须 |
|---|---|---|
| 采集 | `up == 0` 有告警 | ✅ |
| 采集 | 抓取超时 / 服务发现错误有告警 | ✅ |
| 容量 | `head_series` 有告警，日增有监控 | ✅ |
| 容量 | 磁盘剩余有 `predict_linear` 告警 | ✅ |
| 规则 | `promtool check` 在 CI 里跑 | ✅ |
| 规则 | 关键告警有单元测试 | 建议 |
| 可用 | 双副本 + 查询去重 | ✅ |
| 可用 | 独立的"监控的监控" | ✅ |
| 配置 | 配置在 Git 里，走 PR | ✅ |
| 配置 | `config_last_reload_successful` 有告警 | ✅ |
| 安全 | 不暴露公网 / 有认证 | ✅ |
| 安全 | admin API 关闭 | ✅ |
| 告警 | Alertmanager 双实例 | ✅ |
| 告警 | 有抑制规则和分级路由 | ✅ |
| 恢复 | 演练过"Prometheus 挂了"的恢复流程 | 建议 |

最后一行经常被跳过：**你有没有真的演练过"主 Prometheus 挂掉"？** 如果没有，你并不知道恢复需要多久、步骤对不对。这个演练一小时内能做完，价值极高。

## 24.8 这一章要记住的四件事

1. **必须有"监控的监控"，且故障域隔离。**
2. **双副本抓取 + 查询去重是高可用标准做法**，不要用主备。
3. **配置进 Git + `promtool check` + 热重载失败告警**，三件套缺一不可。
4. **升级前在 staging 用生产规模数据验证**，TSDB 格式不可回退。

下一章是六个实验。它们不需要生产集群，用 Python 就能把这本书的核心概念跑一遍 —— 包括一个 200 行的迷你 PromQL 引擎。
