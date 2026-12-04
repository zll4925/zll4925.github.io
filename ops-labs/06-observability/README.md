# 实验 6 · 监控、日志与告警

对应《IT 运维入门到实战》第 19～22 章。

**目标**：从零搭起一套能用的可观测体系，并且能自己写出"值得半夜叫醒人"的告警。

---

## 启动

```bash
cd 06-observability
docker compose up -d
docker compose ps
```

首次启动要拉 8 个镜像，约 1～2 GB，耐心等。全部 `running` 后：

| 入口 | 地址 | 账号 |
|---|---|---|
| Grafana | http://localhost:3000 | admin / admin |
| Prometheus | http://localhost:9090 | 无 |
| Alertmanager | http://localhost:9093 | 无 |
| 应用指标 | http://localhost:8000 通过容器内网 | — |

打开 Grafana → 左侧 Dashboards → **Ops Labs** 文件夹 → `Ops Labs · 服务总览`。
**仪表盘是自动加载的**，不用手工导入。

---

## 1. 先确认数据在流

Prometheus 页面 → Status → Targets，应该看到 5 个 job 全是 UP：
`prometheus`、`node`、`cadvisor`、`demo-api`、`docker-discovered`。

如果 `docker-discovered` 是 DOWN，说明没挂载 `/var/run/docker.sock`，检查 compose。

---

## 2. 六个 PromQL 练习

在 Prometheus 的查询框里逐条粘贴，**先猜结果，再看**。

### ① 当前 QPS

```promql
sum(rate(http_requests_total{job="demo-api"}[1m]))
```

> `rate()` 只能用于 counter，且窗口内至少要两个样本。
> 窗口太短（如 `[10s]`）在 15s 抓取间隔下会算不出来。

### ② 错误率（百分比）

```promql
sum(rate(http_errors_total{job="demo-api"}[5m]))
/
sum(rate(http_requests_total{job="demo-api"}[5m]))
```

> 分母可能是 0，生产里要用 `clamp_min(..., 0.0001)` 兜底，否则会得到 NaN。

### ③ P95 延迟

```promql
histogram_quantile(0.95,
  sum by (le) (rate(http_request_duration_seconds_bucket{job="demo-api"}[5m]))
)
```

> **三个必须记住的点**：
> 1. `by (le)` 不能少，否则分位数算错；
> 2. 分位数**不能跨实例求平均**（P95 的平均不是平均的 P95）；
> 3. 桶边界决定了精度，P99 在粗桶上基本没意义。

### ④ 磁盘还能用几天

```promql
predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 24*3600) < 0
```

> 用过去 6 小时的趋势线性外推 24 小时，比"使用率 > 90%"有用得多 ——
> 90% 的磁盘可能还能用一年，70% 的磁盘可能今晚就满。

### ⑤ CPU 到底在干什么

```promql
avg by (mode) (rate(node_cpu_seconds_total{mode!="idle"}[5m]))
```

> 看 `mode` 的分布：`system` 高 = 系统调用/上下文切换多；
> `iowait` 高 = 磁盘慢；`steal` 高 = 虚拟机被宿主机抢了 CPU。

### ⑥ 容器被 CPU 限流的比例

```promql
sum by (name) (rate(container_cpu_cfs_throttled_periods_total[5m]))
/
sum by (name) (rate(container_cpu_cfs_periods_total[5m]))
```

> **这条最容易被忽略**：CPU limit 设太低时，容器会被 cgroup 限流，
> 表现是"延迟莫名其妙变高，但 CPU 使用率看着不高"。查这个指标一眼就能确认。

---

## 3. 制造故障，看告警响不响

### 场景 A：错误率飙升

```bash
# 连续打 100 个会失败的请求
for i in $(seq 100); do
  curl -s "localhost:8000/readyz?fail=1" > /dev/null
done
```

等等，API 没有映射端口。用容器内执行：

```bash
docker compose exec demo-api python -c "
import urllib.request
for _ in range(100):
    try: urllib.request.urlopen('http://127.0.0.1:8000/readyz?fail=1')
    except Exception: pass
"
```

然后去 Prometheus → Alerts，看 `HighErrorRate` 是否进入 `pending` → `firing`。
（注意 `for: 5m`，要等 5 分钟才 firing。想快就把规则里的 for 改成 30s 再 reload。）

### 场景 B：延迟飙升

```bash
docker compose exec demo-api python -c "
import urllib.request
for _ in range(30):
    try: urllib.request.urlopen('http://127.0.0.1:8000/slow?ms=2000', timeout=5)
    except Exception: pass
"
```

### 场景 C：磁盘快满了（不用真写满）

```promql
# 直接看预测值，不用等告警
predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[1h], 4*3600) / 1024/1024/1024
```

### 场景 D：容器 OOM

```bash
# 把 limit 改小再打内存
docker compose exec demo-api python -c "
import urllib.request
try: urllib.request.urlopen('http://127.0.0.1:8000/burn?mb=500', timeout=5)
except Exception as e: print(e)
"
docker inspect obs-api --format '{{.State.OOMKilled}}'
```

---

## 4. 热重载规则（改完不用重启）

```bash
# prometheus 启动时带了 --web.enable-lifecycle
curl -X POST http://localhost:9090/-/reload

# 验证规则语法（改之前先查，比 reload 失败好）
docker compose exec prometheus promtool check rules /etc/prometheus/rules/alert-rules.yml
```

---

## 5. 查日志

Grafana → Explore → 选 Loki：

```logql
# 所有 demo-api 日志
{service="demo-api"}

# 只看错误
{service="demo-api"} | json | level="error"

# 关键字过滤（|= 包含，!= 排除，|~ 正则）
{service="demo-api"} |= "listening"
{service="demo-api"} != "healthz"

# 统计：每分钟错误数（能直接画成图）
sum(count_over_time({service="demo-api"} | json | level="error" [1m]))
```

> **LogQL 和 PromQL 的核心区别**：LogQL 先按 label 选流（`{}`），再对内容过滤（`|=`）。
> label 越少查询越快，**不要把 msg 内容做成 label**（会造成 label 爆炸）。

---

## 验收标准

- [ ] Grafana 里能看到 4 个 stat 面板有数据、延迟曲线有波动
- [ ] 能不看笔记写出"错误率"和"P95 延迟"两条 PromQL
- [ ] 制造一次错误率飙升，`HighErrorRate` 进入 firing
- [ ] 在 Loki 里用 `|=` 过滤出含关键字的日志
- [ ] 能说出 `for: 5m` 的作用，以及为什么不能所有告警都不写 for
- [ ] 自己新增一条告警规则（改 yml → reload → 在 Alerts 页面看到它）

---

## 常见坑

| 现象 | 原因 | 处理 |
|---|---|---|
| Targets 里 `docker-discovered` DOWN | 没挂 docker.sock | 检查 compose 的 volumes |
| Grafana 仪表盘空白 | 数据源 uid 不匹配 | 确认 `ds.yml` 里 uid 是 `prometheus` |
| 查询返回 "no data" | 时间范围不对 / 指标名拼错 | 先在 Prometheus 的 Graph 页确认指标存在 |
| `histogram_quantile` 返回 NaN | 忘了 `by (le)`，或桶里没有数据 | 加 `by (le)`，并确认有流量 |
| 告警一直 pending 不 firing | `for` 时间没到 | 等，或临时改小 for |
| Loki 报 `entry too far behind` | 日志时间戳太旧 | 配置里 `reject_old_samples: false` |
| Prometheus 内存涨得快 | 抓取目标太多 / 保留期太长 | 加 `metric_relabel_configs` 过滤，缩短 retention |
| cadvisor 起不来 | 需要 privileged | compose 里已加，确认 Docker 允许 |

---

## 三条设计原则（比工具重要）

1. **告警要对"用户能感知的"或"即将不可逆的"**。
   CPU 80% 不该告警，因为用户没感觉；磁盘 4 小时内写满该告警，因为不可逆。

2. **每条告警都要能写下一步动作**。
   写不出 runbook 的告警，就是噪音，删掉。

3. **先有指标，再有仪表盘，最后才有告警**。
   顺序反了会做出一堆没人看的图。
