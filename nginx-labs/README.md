# Nginx Labs

八个可运行的 Nginx 配置实验。**不需要安装 Nginx**，全部用 Python 标准库模拟。

```bash
python run_all.py        # 约 5 秒跑完，8/8 通过
```

配套教材：`../nginx-book/Nginx运维深度手册.html`

---

## 为什么不用真 Nginx

因为要验证的是**规则**和**顺序**，不是进程：

- 「`/static/images/a.js` 为什么没命中 `location /static/`」——真跑只能看到 404，
  实验能打印出「最长前缀是谁、为什么没停、正则试到第几条」。
- 「`proxy_pass` 少一个斜杠会变成什么路径」——真跑要改配置、reload、curl，
  实验直接算出 `//users`。
- 「一致性哈希扩容迁移多少」——真跑要搭三台机器，实验跑 30 次看分布。

真 Nginx 该验的（证书链、TLS 握手、HTTP/2 协商）这里一个都不做，那些必须用真环境。

---

## 八个实验

| # | 实验 | 命令 | 对应章节 |
|---|---|---|---|
| 1 | location 匹配引擎 | `python lab1-location/location.py` | 第 5 章 |
| 2 | 十一个请求阶段 | `python lab2-phases/phases.py` | 第 3 章 |
| 3 | proxy_pass URI 替换 | `python lab3-proxy/proxy_uri.py` | 第 6 章 |
| 4 | 负载均衡与扩容迁移 | `python lab4-balance/balance.py` | 第 9 章 |
| 5 | limit_req 漏桶 | `python lab5-limit/limit.py` | 第 13 章 |
| 6 | proxy_cache 命中与击穿 | `python lab6-cache/cache.py` | 第 10 章 |
| 7 | access.log 归因分析 | `python lab7-log/analyze.py` | 第 17 章 |
| 8 | reload 优雅退出 | `python lab8-reload/reload.py` | 第 19 章 |

每个实验都以退出码表示结果：`0` 通过，`1` 有断言失败。`run_all.py` 汇总。

---

## 实测数据

### 1. location：最长前缀不等于最终结果

| URI | 命中 | 为什么 |
|---|---|---|
| `/exact` | `= /exact` | 精确匹配优先 |
| `/static/app.js` | `^~ /static/` | 最长前缀带 `^~`，跳过正则 |
| `/static/images/a.js` | `~* \.(js\|css)$` | 最长前缀是 `/static/images/`（无 `^~`），继续试正则 |
| `/static/images/a.png` | `/static/images/` | 正则不命中，回退最长前缀 |
| `/apix` | `/` | `/api/` 要求斜杠 |

### 2. 阶段：return 能跳过鉴权

```
server 级 return 200 → ACCESS 阶段根本没跑，auth_basic 形同虚设
rewrite break       → URI 变了，location 没变
rewrite last        → 回到 FIND_CONFIG，新 location 的限流/鉴权重跑
```

### 3. proxy_pass：两个斜杠坑

| location | proxy_pass | 请求 | 转发 |
|---|---|---|---|
| `/api/` | `http://b` | `/api/users` | `/api/users` |
| `/api/` | `http://b/` | `/api/users` | `/users` |
| `/api/` | `http://b/v2` | `/api/users` | `/v2users` ← 粘连 |
| `/api` | `http://b/` | `/api/users` | `//users` ← 双斜杠 |

### 4. 负载均衡：3 台扩到 4 台

| 算法 | 迁移 | 倾斜（4 台） |
|---|---|---|
| round-robin | 74.4% | 1.00 |
| ip_hash | 81.4% | 1.26 |
| hash（取模） | 75.4% | 1.02 |
| hash consistent | 18.0%（单次 0.7%–40.4%） | 1.62 |
| 一致哈希 + 100 虚拟节点 | 22.6% | 1.13 |

一致性哈希的理论迁移量是 1/(N+1) = 25%，实测均值 18%，30 次里从 0.7% 到 40.4%。
**方差比均值更重要**——只跑一次会得出完全错误的印象。

### 5. 限流：三种模式接受数一样

`rate=10r/s`、`burst=5`、20 个请求同时到达：

| 模式 | 接受 | 延迟序列 |
|---|---|---|
| 默认（排队） | 6 | 0 / 100 / 200 / 300 / 400 / 500 ms |
| nodelay | 6 | 全 0 |
| delay=2 | 6 | 0 / 0 / 0 / 300 / 400 / 500 ms |

20r/s 持续 10 秒：放行 105/200 = 52.5%，三种模式完全一致。
**nodelay 不提高吞吐，只消除等待。**

### 6. 缓存

| 场景 | 结果 |
|---|---|
| 20 key / 2000 请求 / TTL 60s | 命中 96.5%，回源 71 次 |
| 热点 key 过期，200 并发 | 无锁回源 200 次 → 有锁回源 1 次 |
| 上游 30% 失败 | 可用率 91.5% → 99.4%（use_stale） |

### 7. 日志归因

```
上游 10.0.0.2  平均 0.362s  ← 是其他两台的 3.1 倍
慢客户端（rt − urt > 0.5s）  5.2%，贡献 P99 = 3.2s
重试 3.9%，平均多耗 75ms，最大 489ms
```

### 8. reload 排空

| 场景 | 旧 worker 存活 | 被切断 |
|---|---|---|
| 无长连接，无 timeout | 2.2s | 0 |
| 5% 长连接，无 timeout | 4.9min | 0 |
| 5% 长连接，timeout=30s | 30.0s | 4.5%（全是长连接） |
| 5% 长连接，timeout=1s | 1.0s | 8.3%（其中 3.5% 是普通请求） |

---

## 三个刻意的取舍

**一、不启动真实 Nginx。**
实验要验证的是「规则」和「顺序」。用 Python 能打印每一步的中间状态；真跑只能看到最终结果，
中间发生了什么全靠猜。

**二、日志和流量都是生成的。**
真实日志里「哪台慢」要靠运气遇到。生成时可以精确控制变量（一个慢 3 倍的实例、5% 慢客户端、
4% 重试），结论才能归因。代价是这些数字不是生产数据，只用来验证「分析方法有效」。

**三、一致性哈希跑 30 次。**
单次扩容的迁移率方差极大。跑一次得到 7.8%，跑一次得到 40%，都「对」但都误导。
跑 30 次看分布，才能得出「平均接近 25%，但单次不可预测」这个正确结论。

---

## 目录结构

```
nginx-labs/
├── _common.py              输出工具（table / kv / ok / bad）
├── run_all.py              一次跑完，汇总退出码
├── 00-setup/check-env.py   环境自检
├── lab1-location/          location 匹配引擎
├── lab2-phases/            11 个请求阶段
├── lab3-proxy/             proxy_pass URI 替换
├── lab4-balance/           四种负载均衡
├── lab5-limit/             漏桶三种模式
├── lab6-cache/             缓存命中/击穿/stale
├── lab7-log/               access.log 归因
└── lab8-reload/            优雅退出
```

## 环境

- Python ≥ 3.9
- 零第三方依赖
- 不需要 Nginx、Docker、网络
