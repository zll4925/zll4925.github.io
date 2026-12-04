# Prom Labs · 6 个可运行的监控实验

配套《Prometheus 可观测性深度手册》的代码仓库。**不需要装 Prometheus、不需要 Docker、不需要集群**，一台装了 Python 的电脑就能做完。

## 六个实验

| # | 目录 | 对应章节 | 你会得到什么 | 依赖 |
|---|---|---|---|---|
| 1 | `lab1-cardinality/` | 第 3 章 | 量出基数爆炸的元凶，两招把 series 降 98% | 无 |
| 2 | `lab2-promql/` | 第 6–12 章 | 一个约 880 行的 PromQL 引擎，19 条语义用例全过 | 无 |
| 3 | `lab3-alerts/` | 第 14、18 章 | 13 条反模式检查 + 告警单元测试运行器 | pyyaml |
| 4 | `lab4-slo/` | 第 19–20 章 | 28 天数据上对比三种告警策略 | 无 |
| 5 | `lab5-relabel/` | 第 5 章 | relabel 模拟器，看清每个 action 的效果 | pyyaml |
| 6 | `lab6-pipeline/` | 第 4、6、8、18 章 | 真的起一个 exporter、真的抓、真的告警 | 无 |

## 快速开始

```bash
# 0. 检查环境（会告诉你能跑哪几个）
python 00-setup/check-env.py

# 1. 一次跑完（约 20 秒）
python run_all.py

# 2. 或者单个跑
python lab1-cardinality/cardinality.py
python lab2-promql/promql.py
python lab3-alerts/check_rules.py lab3-alerts/rules/bad.yml
python lab3-alerts/check_rules.py --test lab3-alerts/rules/tests/api_test.yml
python lab4-slo/slo.py
python lab5-relabel/relabel.py
python lab6-pipeline/mini_prom.py
```

## 每个实验在验证什么

### 实验一：基数体检

造一份"典型但有毒"的 `/metrics`（400 条路径 × 4 方法 × 6 状态 × 3 实例 = 28,800 条序列），然后：

- 验证 **series 数 = 各标签取值数相乘**（并指出它是上界：标签 1:1 关联时会高估）；
- 找出元凶标签（`path`、`container_id`）；
- 量出两招的收益：**path 归一化 −99.5%，labeldrop container_id −83%**；
- 合成后总 series **29,264 → 408**，内存 171MB → 2.4MB。

### 实验二：迷你 PromQL 引擎

不是"调用库"，是自己实现词法 → 语法树 → 求值：

- 支持 `rate/irate/increase/delta`、`sum by/topk`、`histogram_quantile`、`offset`、`@`、`on/ignoring`；
- **`rate()` 复刻了 Prometheus 的 `extrapolatedRate()`**，包括 counter reset 的处理和外推规则；
- 19 条用例，每条对应书里一个结论，全部通过。

```bash
python lab2-promql/promql.py --demo
python lab2-promql/promql.py -q 'sum by (job)(rate(http_requests_total[5m]))' --at 60
```

### 实验三：告警规则检查 + 单元测试

两个能力：

1. **静态检查**：13 条规则（缺 `for`、用 `irate`、`topk` 做阈值、`histogram_quantile` 没 `by (le)`、先 sum 后 rate、缺 runbook…）；
2. **单元测试**：用实验二的引擎真的求值，模拟 `for` 的累加过程，判断"该报的报、不该报的不报"。

`rules/bad.yml` 会被抓出 8 个 error，`rules/good.yml` 零 error，`tests/api_test.yml` 3/3 通过。

### 实验四：SLO 与燃烧率

同一份 28 天数据（3200 万请求、两次真实故障、12 次非故障抖动），对比：

| 策略 | 告警次数 | 误报 | 快烧检测 | 慢烧检测 |
|---|---|---|---|---|
| A 静态阈值 1% | 10 | 9 | 5 分钟 | **漏** |
| B 燃烧率 1h>14.4 | 1 | 0 | 7 分钟 | **漏** |
| C 多窗口（1h/6h/3d） | 2 | 0 | 7 分钟 | 269 分钟 |

慢烧是 0.8% 持续 6 小时 —— 低于静态阈值，1h 燃烧率也只有 8x，只有长窗口能看见。

### 实验五：relabel 模拟器

四个案例，把"抓取前 → 抓取后"的标签变化逐条打印：

- `keep` 按注解过滤 Pod；
- `replace` 用 `;` 拼接后匹配，`$1/$2` 展开；
- `labelmap` 把 `__meta_kubernetes_pod_label_*` 变成普通标签；
- `hashmod` 做稳定分片。

### 实验六：端到端

真的起一个 HTTP exporter，真的每秒抓一次，真的算 `rate()`，真的等 `for` 到点再 firing：

```text
0s..7s   inactive   错误率 4.76%（基线）
8s       pending    错误率 22.33%（第 7 秒注入故障）
11s      firing     错误率 50.00%
```

顺带演示 `up=0`：一个没有服务监听的端口，每次抓取都失败，但 Prometheus 不会崩。

## 环境要求

- Python 3.9+（用了 `dict | dict`、`match` 之外的语法，3.8 也行但没测）
- `pyyaml`：只有实验 3、5 需要
- 其余全部标准库

```bash
pip install pyyaml
```

## 目录结构

```
prom-labs/
├── _common.py              共享内核：exposition 解析、迷你 TSDB、表格输出
├── run_all.py              一次跑完
├── 00-setup/check-env.py   环境自检
├── lab1-cardinality/
├── lab2-promql/promql.py   迷你 PromQL 引擎
├── lab3-alerts/
│   ├── check_rules.py
│   └── rules/{bad,good}.yml + tests/api_test.yml
├── lab4-slo/slo.py
├── lab5-relabel/relabel.py
├── lab6-pipeline/mini_prom.py
└── index.html              可视化清单
```

## 三个刻意的取舍

1. **不实现子查询 `expr[1h:1m]`。** 它需要"在时间轴上反复求值"，会让引擎复杂度翻倍，而它的语义在书里已经讲清楚了。引擎会在遇到时给出明确报错。
2. **不实现 `group_left/group_right`。** 同上。需要时用 `on()` 能覆盖大部分场景。
3. **不连真实 Prometheus。** 目的是"理解语义"，不是"替代 Prometheus"。如果你已经有 Prometheus，用 `promtool` 和 `promlens` 更合适。

## 已知的"和真实 Prometheus 不一样"的地方

| 差异 | 原因 |
|---|---|
| 没有 staleness marker | 简化实现，5 分钟 lookback 已能模拟"数据消失" |
| `topk` 不处理并列 | 真实实现按 series 顺序稳定排序 |
| 没有 `@ start()/end()` | 需要图表上下文 |
| 时间戳用相对秒 | 便于构造测试数据，不影响语义 |

这些差异不影响书里所有结论的正确性 —— 实验二的 19 条用例已经覆盖了这些结论。
