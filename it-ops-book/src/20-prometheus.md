# 第 20 章　Prometheus + Grafana 实战

这是目前云原生监控事实上的标准组合。**Prometheus 负责"采和存",Grafana 负责"看",Alertmanager 负责"喊"。**

## 它的架构,一句话说清

```
exporter(暴露 /metrics)  ←── Prometheus 主动来抓(每 15 秒一次)
                                     │
                                     ▼
                              时序数据库 TSDB
                                     │
                     ┌───────────────┴───────────────┐
                     ▼                               ▼
              Grafana(画图)                  Alertmanager(发告警)
```

**注意方向:是 Prometheus 去拉(pull),不是被监控方推(push)。** 这个设计的好处是:目标挂了,Prometheus 自己就知道(`up == 0`),不需要额外的心跳机制。

## 第一步:把机器的指标暴露出来

```bash
# node_exporter 采集 CPU/内存/磁盘/网络
wget https://github.com/prometheus/node_exporter/releases/download/v1.8.2/node_exporter-1.8.2.linux-amd64.tar.gz
tar xzf node_exporter-*.tar.gz && cd node_exporter-*
nohup ./node_exporter --web.listen-address=:9100 &

curl -s localhost:9100/metrics | head -20     # 能看到一堆指标就成功了
```

要采 Nginx、MySQL、Redis、JVM,就装对应的 exporter:nginx-exporter、mysqld-exporter、redis-exporter、jmx-exporter。**套路完全一样:跑一个进程,开一个端口,吐 `/metrics`。**

## 第二步:告诉 Prometheus 去抓谁

```yaml
# prometheus.yml
global:
  scrape_interval: 15s
  evaluation_interval: 15s

scrape_configs:
  - job_name: 'node'
    static_configs:
      - targets:
          - '10.0.1.21:9100'
          - '10.0.1.22:9100'
        labels:
          env: 'prod'
          role: 'web'

  - job_name: 'app'
    metrics_path: '/actuator/prometheus'
    static_configs:
      - targets: ['10.0.1.21:8080']
```

生产环境别用 `static_configs` 手写 IP——用**服务发现**(K8s 里 Prometheus 会自动发现带注解的 Pod,云上用 `ec2_sd_configs` 之类)。

## 第三步:PromQL,只需掌握六种写法

PromQL 看起来吓人,其实日常就这几类:

```promql
# ① 每秒请求速率(Counter 必须用 rate)
sum(rate(http_requests_total[5m])) by (path)

# ② 错误率(5xx 占比)
sum(rate(http_requests_total{status=~"5.."}[5m]))
  / sum(rate(http_requests_total[5m]))

# ③ CPU 使用率(1 - 空闲占比)
100 - avg by(instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100

# ④ 内存使用率
(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100

# ⑤ P99 延迟(直方图专用)
histogram_quantile(0.99,
  sum by (le) (rate(http_request_duration_seconds_bucket[5m])))

# ⑥ 磁盘还有几小时满(超实用)
predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4*3600) < 0
```

**第 ⑥ 条值得单独说**:它不是"现在满了没有",而是"按过去 6 小时的写入速度,4 小时后会不会满"。这是**预测型告警**——在磁盘真的爆掉之前就通知你,而不是等业务挂了才喊。

`[5m]` 是时间窗口,**窗口太短会抖,太长会钝**。一般用 `[5m]` 做速率,`[1h]` 做趋势。

## 第四步:告警规则

```yaml
groups:
  - name: host
    rules:
      - alert: HostHighCPU
        expr: 100 - avg by(instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))*100 > 85
        for: 10m                       # 持续 10 分钟才报,过滤抖动
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} CPU 使用率 {{ $value | printf \"%.1f\" }}%"
          description: "持续 10 分钟高于 85%,请检查是否有异常进程"

      - alert: HostDiskWillFillIn4h
        expr: predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4*3600) < 0
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }} 磁盘预计 4 小时内写满"
```

**`for: 10m` 是降噪神器**。没有它,一次 GC 抖动就会把你半夜叫醒。

Alertmanager 负责"怎么喊":分组(同一台机器的 20 条告警合成 1 条)、抑制(磁盘满了就别再报"应用无响应")、静默(维护窗口内不报)、路由(P0 打电话,P2 发群)。

```yaml
route:
  receiver: 'default'
  group_by: ['alertname', 'instance']
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes:
    - matchers: [severity="critical"]
      receiver: 'phone'
    - matchers: [severity="warning"]
      receiver: 'wechat'
```

`group_wait` / `group_interval` / `repeat_interval` 三个参数,直接决定"告警轰炸"还是"漏报",是 Alertmanager 调优的核心。

## 第五步:Grafana,别做"仪表盘艺术"

Grafana 谁都会拖,但**好面板和坏面板的差别在信息密度**。

一个运维值班面板,建议只放四块:

1. **顶部**:服务健康总览(红/绿大色块)+ 当前告警数
2. **左上**:QPS 与错误率(双轴)
3. **右上**:延迟 P50/P95/P99 三条线
4. **下方**:资源饱和度(CPU/内存/连接数/磁盘)

**别的都放到二级面板。** 值班时人只想在 5 秒内知道"现在正常吗、哪里不正常"。

用好两个功能:

- **模板变量**:`$instance`、`$env`,一个面板切换所有机器,别做 20 个重复面板。
- **时间范围联动**:出问题时先看大图,再拖到故障时间段细看。

::: warn 四个高频坑
1. **标签基数爆炸** —— 别把 `user_id`、`request_id` 当标签!每个唯一值一条时间序列,几百万条标签能把 Prometheus 打死。**高基数的东西属于日志,不属于指标。**
2. **本地存储不会自动清理** —— 默认只保留 15 天,磁盘满了 Prometheus 会崩。要么配 `--storage.tsdb.retention.time`,要么上远程存储(Thanos/VictoriaMetrics)。
3. **时间不同步** —— 被监控机器时间差 30 秒,数据就会错位,图表全是锯齿。**所有机器必须跑 NTP**。
4. **抓取超时** —— `scrape_interval` 15s,但 exporter 响应要 20s,数据就会断断续续。
:::

::: tip 一句话记住
Prometheus 的 pull 模型让"目标是否存活"变成一个普通指标(`up`),这是它比传统推模式优雅的地方。
:::

::: do 动手试试
用 docker compose 起一套 `prometheus + node_exporter + grafana`(官方镜像都有),抓本机指标。然后在 Grafana 里手写一条 PromQL:算出本机最近 5 分钟的 CPU 使用率曲线。**别导入现成面板,自己写一遍才记得住。**
:::
