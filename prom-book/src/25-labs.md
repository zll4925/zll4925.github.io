<!-- part: 第六部分　生产化 -->
# 第 25 章　六个实验：把书上的结论跑一遍

这一章的六个实验都在 `prom-labs/` 里，**不需要装 Prometheus、不需要 Docker、不需要集群**，一台装了 Python 的电脑就能全部做完，总耗时约 20 秒。

它们的设计原则是：**每个实验都在验证书里的一个结论**，而不是"搭一套环境看看"。所以每个实验都有明确的验收标准，跑出来的数字也对得上书里的说法。

## 25.1 准备

```bash
cd prom-labs
python 00-setup/check-env.py      # 先看这台机器能跑哪几个
python run_all.py                 # 一次跑完
```

| # | 目录 | 对应章节 | 依赖 | 耗时 |
|---|---|---|---|---|
| 1 | `lab1-cardinality/` | 第 3 章 | 无 | 1s |
| 2 | `lab2-promql/` | 第 6–12 章 | 无 | 1s |
| 3 | `lab3-alerts/` | 第 14、18 章 | pyyaml | 1s |
| 4 | `lab4-slo/` | 第 19–20 章 | 无 | 1s |
| 5 | `lab5-relabel/` | 第 5 章 | pyyaml | 1s |
| 6 | `lab6-pipeline/` | 第 4、6、8、18 章 | 无 | 14s |

## 25.2 实验一：基数体检

**做什么：** 造一份"典型但有毒"的 `/metrics`，量出 series 数，找出元凶标签，再用两招压下去。

**数据构造：** 400 条路径 × 4 种方法 × 6 种状态码 × 3 个实例 = **28,800 条序列**，全部来自一个 `http_requests_total`。加上容器指标（6 次发布 × 20 个 Pod，每个 `container_id` 都不同）和主机指标，合计 29,264 条。

**三个观察：**

**第一，"基数是乘法"要打个补丁。** 书里说 `series = ∏(标签取值数)`，但实验里发现：

| 指标 | 实际 series | 各标签取值数相乘 | 结论 |
|---|---|---|---|
| `http_requests_total` | 28,800 | 28,800 | 精确 |
| `container_cpu_usage_seconds_total` | 120 | 2,400 | 上界（20×） |

因为 `container_id` 和 `pod` 是 1:1 关联的（一个 Pod 只有一个容器），乘积高估了 20 倍。**所以乘积是上界，不是精确值** —— 但容量规划用上界是安全的，宁可高估。

**第二，元凶一眼就能看出来。** 每个指标里取值最多的那个标签，就是嫌疑犯：

| 指标 | 元凶标签 | 取值数 | 删掉后 series | 降幅 |
|---|---|---|---|---|
| `http_requests_total` | `path` | 400 | 72 | 99.8% |
| `container_cpu_usage_seconds_total` | `container_id` | 120 | 20 | 83.3% |

**第三，两招的收益：**

| 手段 | 治理前 | 治理后 | 降幅 |
|---|---|---|---|
| path 归一化（应用改一行） | 28,800 | 144 | 99.5% |
| labeldrop container_id（relabel） | 240 | 40 | 83.3% |

合计：**29,264 → 408 条序列，内存 171.5 MB → 2.4 MB，磁盘 3.5 GB → 50 MB。**

::: tip 这个实验最值钱的地方
两处改动**都在采集前生效**，一处是应用改一行正则，一处是 relabel 加三条规则。没有一行查询要改，没有任何业务损失。

这就是第 3 章说的"能在采集侧丢的，不要让它进存储"。
:::

## 25.3 实验二：迷你 PromQL 引擎

**做什么：** 自己实现词法分析 → 语法树 → 求值，约 880 行，然后跑 19 条用例。

这个实验是整本书的技术核心。**它把 `rate()` 的语义从"大概是求速率"变成了"我知道它每一步在算什么"。**

```bash
python lab2-promql/promql.py            # 19 条用例
python lab2-promql/promql.py --demo     # 看结果
python lab2-promql/promql.py -q 'rate(http_requests_total[1m])' --at 70
```

**支持的语法：**

```text
选择器  metric{a="b", c=~"re"}  {__name__="x"}
区间    metric[5m]
修饰    offset 1h   @ 1234567890
聚合    sum/avg/min/max/count/topk/bottomk by(...)|without(...)
函数    rate irate increase delta idelta
        avg_over_time max_over_time min_over_time sum_over_time count_over_time
        abs ceil floor clamp_min clamp_max histogram_quantile
        absent scalar vector time sort sort_desc
运算    + - * / % ^、比较（过滤式与 bool 式）、and/or/unless
匹配    on(...) / ignoring(...)
```

**19 条用例，每条对应书里一个结论。** 摘几条关键的：

| 用例 | 表达式 | 期望 | 说明 |
|---|---|---|---|
| rate 外推 | `rate(http_requests_total[1m])` @70 | 2.0 | 第 8.1 节的手算例子 |
| 窗口太短 | `rate(http_requests_total[20s])` | 空 | 只有 2 个样本，不够外推 |
| counter reset | `rate(reset_total[1m])` @60 | 0.667 | 第 8.4 节的例子 |
| 正则锚定 | `count(up{job=~"api"})` | 2 | 不匹配 `api-v2` |
| `!=` 语义 | `count(up{job!="web"})` | 3 | 包含"标签不存在"的 |
| 过滤 vs bool | `count(up == 0)` / `count(up == bool 0)` | 1 / 4 | 前者丢序列，后者保留 |
| 直方图插值 | `histogram_quantile(0.99, ...)` | 0.9 | 第 12.2 节的例子 |

::: warn 这个实验改了我书里的一个错误
写引擎时我发现第 8.4 节的 counter reset 例子算错了。原来写的是"两段增量相加 = 60，rate = 1.0"，但 Prometheus 的真实算法是：

```text
增量 = 末值 − 首值 + Σ(每次重置前的值)
```

按这个算：`30 − 1030 + 1030 = 30`，外推后 `rate = 30 × (60/45) / 60 ≈ 0.667`。

书里的那一节已经改正。**这就是"跑一遍"和"读一遍"的差别** —— 读的时候觉得懂了，写的时候才知道错在哪。
:::

## 25.4 实验三：告警规则检查 + 单元测试

**做什么：** 两件事 —— 静态检查 13 条反模式，和一个能跑 `for` 的测试运行器。

```bash
python lab3-alerts/check_rules.py lab3-alerts/rules/bad.yml
python lab3-alerts/check_rules.py lab3-alerts/rules/good.yml
python lab3-alerts/check_rules.py --test lab3-alerts/rules/tests/api_test.yml
```

**静态检查抓出什么：**

| 编号 | 检查项 | bad.yml 是否命中 |
|---|---|---|
| C01 | 缺 `for` | ✅ |
| C02 | 缺 `labels.severity` | ✅ |
| C03 | 缺 `annotations.summary` | ✅ |
| C04 | 用了 `irate` | ✅ |
| C05 | 用 `topk` 做阈值 | ✅ |
| C06 | `histogram_quantile` 没按 `le` 聚合 | ✅ |
| C07 | 先 `sum` 后 `rate` | ✅ |
| C08 | 对 Gauge 用了 `rate` | ✅ |

结果：**bad.yml 8 个 error，good.yml 零 error。**

**单元测试运行器**用实验二的引擎真的求值，逐点模拟 `for` 的累加过程：

```yaml
tests:
  - interval: 1m
    input_series:
      - series: 'http_requests_total{job="api",status="200"}'
        values: "0+100x30"
      - series: 'http_requests_total{job="api",status="500"}'
        values: "0+10x30"        # 错误率 9.09%
    alert_rule_test:
      - eval_time: 10m
        alertname: ApiHighErrorRate
        exp_alerts:
          - exp_labels: { severity: critical, job: api }
```

**3/3 通过。** 其中两条是"不该报"的用例 —— 零错误时不报、没数据时不报。后者验证的是 `or ... * 0` 的补零写法：没有这个写法，零错误时分子为空，除法结果为空，图上断线。

::: tip 为什么告警必须写测试
一条写错的告警可能三个月不触发，然后在真正出事那天也不触发 —— 而你因为"有这个告警"而没有做别的准备。

测试能覆盖三类错误：表达式永远为假、`for` 时长不对、标签缺失导致无法定位。**这三类只要测一次，就能永久防住。**
:::

## 25.5 实验四：SLO 与燃烧率

**做什么：** 用同一份 28 天数据，对比三种告警策略。

**数据：** 40,320 分钟，3,223 万请求，包含：

- **故障 1（快烧）**：第 10 天 03:00，40 分钟，15% 错误率（150 倍超额）
- **故障 2（慢烧）**：第 20 天 00:00，6 小时，0.8% 错误率（8 倍超额，**低于 1% 静态阈值**）
- **12 次非故障抖动**：2～8 分钟，1.5%～4% 错误率（发布预热、缓存穿透、定时任务）

**结果：**

| 策略 | 告警次数 | 误报 | 故障 1 检测 | 故障 2 检测 |
|---|---|---|---|---|
| A 静态阈值 err>1% for 5m | 10 | **9** | 5 分钟 | **漏** |
| B 燃烧率 1h>14.4 for 2m | 1 | 0 | 7 分钟 | **漏** |
| C 多窗口（1h/6h/3d） | 2 | 0 | 7 分钟 | 269 分钟 |

**这个结果值得逐条看：**

- **A 的问题不是"漏"，是"吵"。** 12 次抖动里它报了 9 次。值班的人一周后就学会忽略它了。
- **B 安静得多，但漏了慢烧。** 0.8% 的错误率在 1 小时窗口里只有 8x，远低于 14.4x 的阈值。
- **C 用长窗口抓住了慢烧。** 但它花了 269 分钟 —— 这不是缺陷，是必然：**长窗口需要时间积累才能看出趋势。**

**各窗口的燃烧率实测（故障 2 进行到第 4 小时）：**

| 场景 | 5m | 1h | 6h | 3d |
|---|---|---|---|---|
| 故障 1 @ 03:20 | 149.81x | 50.99x | 10.92x | 1.02x |
| 故障 2 @ 04:00 | 7.45x | 7.47x | 5.52x | 0.55x |

故障 2 的 1h 燃烧率是 7.47x —— **它在实实在在地烧预算，但任何以 14.4x 为阈值的告警都不会响。** 这就是为什么需要多窗口，也是为什么慢烧归为 ticket 而不是 page。

## 25.6 实验五：relabel 模拟器

**做什么：** 把"抓取前 → 抓取后"的标签变化逐条打印出来。

```bash
python lab5-relabel/relabel.py
```

四个案例，每个都对应书里的一个易错点：

| 案例 | 关键点 |
|---|---|
| `keep` 按注解过滤 | 3 个 Pod 只留 1 个 |
| `replace` 重写 `__address__` | 多个 `source_labels` 用 `;` 拼接后再匹配 |
| `labelmap` | `__meta_kubernetes_pod_label_app` → `app` |
| `hashmod` 分片 | 6 个目标稳定分成 2 片 |

第二个案例的输出最能说明问题：

```text
10.1.0.11:8080 │ replace: __address__=10.1.0.11:8080
10.1.0.12:9090 │ replace: __address__=10.1.0.12:9090
```

`regex: "([^:]+)(?::\d+)?;(\d+)"` 里的那个 `;` 就是分隔符 —— `source_labels` 有多个时，它们的值用 `;` 拼起来再匹配。**这个细节坑过无数人**，而模拟器能让你一眼看到。

## 25.7 实验六：端到端

**做什么：** 真的起一个 exporter，真的每秒抓一次，真的算 `rate()`，真的等 `for` 到点。

```bash
python lab6-pipeline/mini_prom.py
```

**时间线（for = 3s）：**

| 时刻 | 状态 | 错误率 | 发生了什么 |
|---|---|---|---|
| 0–7s | inactive | 4.76% | 基线，正常 |
| 7s | — | — | 注入 5xx 故障 |
| 8s | **pending** | 22.33% | 首次超过 20% 阈值 |
| 9s | pending | 34.43% | |
| 10s | pending | 43.26% | |
| 11s | **firing** | 50.00% | 满足 for=3s |

**从故障注入到 firing 共 4 秒。** 这个数字可以拆解：

```text
窗口填满（5s 窗口，1s 间隔）→ 约 1 秒就够，因为故障前已有基线样本
+ for 等待 3 秒
= 4 秒
```

同时它还演示了 `up=0`：第二个目标指向一个没有服务监听的端口，每次抓取都 `FAIL URLError`，但 Prometheus 进程本身毫发无损，只是 `up{job="ghost"} = 0`。

::: note 一个真实的坑
第一次跑这个实验时，`rate()` 一直返回空。原因是抓取间隔被"死目标"的超时拖成了 2 秒，而窗口只设了 `[3s]` —— 窗口内只有 1 个样本，`rate()` 直接返回空。

这正是第 8 章那条经验规则的来源：**窗口 ≥ 4 × 抓取间隔**。把窗口改成 `[5s]` 之后一切正常。
:::

## 25.8 做完之后

六个实验做完，你应该能回答这些问题：

1. 一个 `path` 标签能把 series 从 288 涨到 28800 —— 你现在的系统里有几个这样的标签？
2. `rate()` 在 counter 重启时到底返回什么？能不看书画出公式吗？
3. 你的告警里有没有"缺 for"或"用 irate"的？跑一下 `check_rules.py` 就知道。
4. 你的 SLO 是 99.9% 还是 99.99%？对应的错误预算是多少分钟？
5. 你的 relabel 配置，能说清每一个 action 在做什么吗？

如果有一题答不上来，回到对应章节再看一遍 —— 那个地方就是你的知识缺口。

::: do 下一步：换成你自己的数据
把 `lab1-cardinality` 里的 `build_exposition()` 换成你真实服务的 `/metrics` 输出（脱敏后），跑一遍。你会看到自己的系统里藏着哪些基数炸弹。

这是这个仓库最实用的用法。
:::
