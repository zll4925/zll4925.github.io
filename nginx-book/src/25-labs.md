<!-- part: 第七部分　收尾：实验、自测与速查 -->
# 第 25 章　八个实验

`nginx-labs/` 里的八个实验，全部用 Python 标准库模拟，**不需要安装 Nginx**。

```bash
cd nginx-labs
python run_all.py        # 约 5 秒，8/8 通过
```

每个实验都以退出码表示结果（0 通过、1 有断言失败），可以直接接 CI。

为什么不用真 Nginx？因为要验证的是**规则**和**顺序**：

- 真跑只能看到 404，实验能打印「最长前缀是谁、为什么没停、正则试到第几条」。
- 真跑要改配置 + reload + curl，实验直接算出 `//users`。
- 真跑要搭三台机器，实验能跑 30 次看分布。

真 Nginx 该验的（证书链、TLS 握手、HTTP/2 协商）这里一个都不做，那些必须用真环境。

## 25.1 实验一：location 匹配引擎

```bash
python lab1-location/location.py
```

实现五条规则：精确、`^~`、正则（区分/不区分大小写）、最长前缀。输出每一步的中间状态。

| URI | 命中 | 为什么 |
|---|---|---|
| `/exact` | `= /exact` | 精确优先 |
| `/exact/sub` | `/` | 精确只匹配完全相等 |
| `/static/app.js` | `^~ /static/` | 最长前缀带 `^~`，跳过正则 |
| `/static/images/a.js` | `~* \.(js\|css)$` | 最长前缀无 `^~`，正则优先 |
| `/static/images/a.png` | `/static/images/` | 正则不命中，回退最长前缀 |
| `/api/users` | `/api/` | 前缀 |
| `/api/v2/orders` | `^/api/v(\d+)/` | 正则先于前缀被检查 |
| `/apix` | `/` | `/api/` 要求斜杠 |

**核心结论**：最长前缀只是**候选**，不是结果。它只有在带 `^~` 时才是终局。

## 25.2 实验二：十一个请求阶段

```bash
python lab2-phases/phases.py
```

七个场景，每个都打印完整的阶段轨迹：

```text
GET /old/page → rewrite last（重新匹配到 NEW）
  POST_READ      uri=/old/page
  SERVER_REWRITE uri=/old/page
  FIND_CONFIG    uri=/old/page  | 命中 OLD
  REWRITE        uri=/old/page  | rewrite → /new/page (last)
  FIND_CONFIG    uri=/new/page  | 命中 NEW
  REWRITE        ...
  CONTENT        uri=/new/page  | proxy_pass → new_backend
  LOG            status=200
```

**核心结论**：

- server 级 `return` 之后，ACCESS 阶段根本不执行——`auth_basic` 形同虚设。
- `break` 改 URI 不换 location；`last` 回到 `FIND_CONFIG`，新 location 的限流和鉴权重跑一遍。
- `limit_req` 在 PREACCESS，比鉴权早：超限的请求连密码都不用验就被拒。
- `try_files` 的最后一项是 URI 时，触发内部跳转，日志里 `$uri` 已经是跳转后的值。

## 25.3 实验三：proxy_pass 的 URI 替换

```bash
python lab3-proxy/proxy_uri.py
```

十个用例，覆盖有无 URI、末尾斜杠、查询串、rewrite 混用。

| location | proxy_pass | 请求 | 转发 |
|---|---|---|---|
| `/api/` | `http://b` | `/api/users` | `/api/users` |
| `/api/` | `http://b/` | `/api/users` | `/users` |
| `/api/` | `http://b/v2/` | `/api/users` | `/v2/users` |
| `/api/` | `http://b/v2` | `/api/users` | `/v2users` |
| `/api` | `http://b/` | `/api/users` | `//users` |
| `/` | `http://b/` | `/api/users` | `/api/users` |
| `/api/` | `http://b/` | `/api/users?id=1` | `/users?id=1` |

**核心结论**：判断依据只有一个——`proxy_pass` 后面有没有路径部分。有就替换，没有就透传。
两个方向的斜杠错位都会产生非法路径，规则是**两头斜杠要成对**。

## 25.4 实验四：负载均衡与扩容迁移

```bash
python lab4-balance/balance.py
```

1000 个客户端（集中在 16 个 `/24` 网段），3 台扩到 4 台。

| 算法 | 迁移 | 倾斜（4 台） |
|---|---|---|
| round-robin | 74.4% | 1.00 |
| ip_hash | 81.4% | 1.26 |
| hash（取模） | 75.4% | 1.02 |
| hash consistent | 18.0%（单次 0.7%–40.4%） | 1.62 |
| 一致哈希 + 100 虚拟节点 | 22.6% | 1.13 |

一致性哈希跑了 30 次不同的新节点，看的是**分布**不是单次：

```text
最小 0.7% / 中位数 14.5% / 平均 18.0% / 最大 40.4%
```

**核心结论**：

- 取模的迁移量是 `1 - 1/N`，加一台等于四分之三的会话失效。
- 一致性哈希的期望是 `1/(N+1) = 25%`，但**方差极大**——节点越少越不稳。
- Nginx 的 `hash ... consistent` 每个节点只有一个点，倾斜明显（1.62）；Ketama 的虚拟节点能压到 1.13。
- `ip_hash` 的问题不在迁移率，在 `/24` 聚合：NAT 后面的几百人全落一台。

## 25.5 实验五：limit_req 漏桶

```bash
python lab5-limit/limit.py
```

`rate=10r/s`、`burst=5`，20 个请求同时到达：

| 模式 | 接受 | 拒绝 | 延迟序列 |
|---|---|---|---|
| 默认（排队） | 6 | 14 | 0/100/200/300/400/500 ms |
| nodelay | 6 | 14 | 全 0 |
| delay=2 | 6 | 14 | 0/0/0/300/400/500 ms |

20r/s 持续 10 秒（200 个请求）：

| 模式 | 接受 | 拒绝 | 放行率 |
|---|---|---|---|
| 默认 | 105 | 95 | 52.5% |
| nodelay | 105 | 95 | 52.5% |
| delay=2 | 105 | 95 | 52.5% |

**核心结论**：三种模式接受的数量**完全一样**。`nodelay` 不提高吞吐，它只是把「等待」
换成「更快被拒」。想提高通过量，要调 `rate` 或 `burst`。

实现上有个细节值得注意：**新 key 的第一个请求不计算 excess**，直接放行；**被拒绝时
不更新状态**（`last` 和 `excess` 都保持原值），否则会出现「被拒一次就永久拒绝」的雪崩。

## 25.6 实验六：proxy_cache

```bash
python lab6-cache/cache.py
```

三个场景：

**A. 正常流量**（20 个 key、2000 请求、TTL 60s、Zipf 分布）

```text
命中 1929 / 未命中 20 / 过期回源 51
命中率 96.5%，回源 71 次
热 key（前 5 个）命中率 97%–99%
```

**B. 击穿**（热点 key 刚过期，200 个请求同时到达）

| 配置 | 回源次数 | 命中 |
|---|---|---|
| 默认（无锁） | 200 | 0 |
| `proxy_cache_lock on` | 1 | 199 |

**C. 上游 30% 失败**

| 配置 | 5xx | 可用率 |
|---|---|---|
| 默认 | 170 | 91.5% |
| `use_stale on` | 13 | 99.4% |

**核心结论**：命中率是 key 分布的函数，不是配置的函数。`use_stale` 不提高命中率，
它提高**上游故障时的可用率**——这是缓存最值钱的地方。

## 25.7 实验七：access.log 归因

```bash
python lab7-log/analyze.py
```

生成 5000 行日志（一个慢 3 倍的实例、5% 慢客户端、4% 重试），然后归因：

```text
状态码：200 95.9% / 500 1.6% / 502 1.3% / 499 1.2%

延迟      rt 总耗时    urt 上游耗时
P50       0.139        0.132
P95       1.150        0.556
P99       2.700        0.968

上游            请求数   平均 urt   P95
10.0.0.2:8080   1631     0.363     0.836   ← 是其他两台的 3.1 倍
10.0.0.1:8080   1659     0.117     0.254
10.0.0.3:8080   1710     0.117     0.258

慢客户端（rt − urt > 0.5s）  5.2%，贡献 P99 = 3.2s
重试                        3.9%，平均多耗 75ms，最大 489ms
```

**核心结论**：

- `rt` 大但 `urt` 小 → 慢在客户端，不在上游。只看 `rt` 会误判。
- 按 `upstream_addr` 分组，一台慢 3 倍立刻显形。
- 重试是「看不见的延迟放大器」：`ua` 有两个地址，`urt` 是两段之和。

## 25.8 实验八：reload 的优雅退出

```bash
python lab8-reload/reload.py
```

1000 个在途连接，200 次蒙特卡洛：

| 场景 | 旧 worker 存活 | 被切断 | 占比 |
|---|---|---|---|
| 无长连接，无 timeout | 2.2s | 0 | 0% |
| 5% 长连接，无 timeout | 4.9min | 0 | 0% |
| 5% 长连接，timeout=30s | 30.0s | 45 | 4.5% |
| 5% 长连接，timeout=1s | 1.0s | 83 | 8.3% |
| 无长连接，timeout=1s | 1.0s | 35 | 3.5% |

**核心结论**：

- 没有长连接时，reload 是无感的（几百毫秒排空）。
- 有长连接且不设 timeout，旧 worker 会活几分钟到几小时，内存不释放、配置不更新。
- `worker_shutdown_timeout` 是「等」和「切」的交易。设 1 秒会误杀 3.5% 的普通请求——
  它们本来只要几百毫秒。

::: tip 怎么用这些实验
不要只跑一遍看「8/8 通过」。改参数再跑，看结论怎么变：

```bash
# 把 rate 改成 5，burst 改成 10，看稳态放行率
# 把 WS_RATIO 改成 0.2，看旧 worker 排空时间
# 把 alpha 改成 0.8，看缓存命中率怎么变
```

每个实验顶部的常量都是可改的，改完直接跑，不需要别的配置。
:::

---

下一章是四十道自测题，覆盖七个部分。答错的题，回到对应章节重读。
