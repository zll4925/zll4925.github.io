# 第 36 章　成本与容量:一次推理到底花多少钱

<!-- part: 第九部分 · 成本与实战 -->

前面 30 章讲了怎么把模型做对、做快、做安全。这一章讲最后一个问题:**做这件事经济上划不划算。**

这个问题在 2024 年之后变得极其现实:很多团队把 demo 做出来之后,一算账发现**每用户成本 3 块钱,而用户付费 2 块钱**。这时候技术讨论就变成了商业讨论。

这一章给你三样东西:一个能算清成本的公式、一套容量规划方法、以及几个真实的省钱杠杆(按效果排序)。

## 36.1 成本公式:三分天下

一次 LLM 请求的成本,拆成三块:

```text
成本 = 输入成本 + 输出成本 + 固定成本摊销

输入成本 = prefill_tokens × 单价_in
输出成本 = decode_tokens × 单价_out
固定成本 = 实例月租 / 月请求量
```

**关键:输出 token 比输入 token 贵得多。** 如果是自建服务,这不是价格策略,是物理事实。

```text
为什么输出贵:
  prefill(输入):  所有 token 并行算,GPU 吃满 → 计算效率高
  decode(输出):   token 一个一个出,每次都要读全部权重 → 访存受限

  7B 模型,bf16,单卡 A100:
    prefill:  312 TFLOPS 可跑满 → ~8000 tok/s
    decode:   受 2TB/s 带宽限制 → ~140 tok/s(单请求)

  差 57 倍。
```

所以云厂商的定价通常输入:输出 = 1:3 到 1:5,这个比例反映的正是真实的资源消耗比。

## 36.2 自建 vs 调用 API:一个能算的界线

这是最常见的决策。用一个具体例子算。

```text
场景:
  每月 500 万次请求
  每次平均输入 1500 token(system + 上下文)
  每次平均输出 400 token
  → 每月:75 亿输入 token,20 亿输出 token
```

**方案 A:调用云端 API**(按 2026 年主流价格量级)

```text
假设输入 ¥2 / 百万 token,输出 ¥8 / 百万 token

输入:75 亿 / 1e6 × 2   = ¥15,000
输出:20 亿 / 1e6 × 8   = ¥16,000
─────────────────────────────────
合计:                    ¥31,000 / 月
```

**方案 B:自建**(6×A100 80G,按租用算)

```text
硬件:6 × ¥8/小时 × 730 小时 = ¥35,040 / 月
运维:0.5 人力 ≈ ¥15,000 / 月
─────────────────────────────────
合计:                        ¥50,000 / 月

能不能扛住 500 万请求?
  需算力:75 亿 prefill + 20 亿 decode
  prefill:75e9 / 8000 tok/s = 9.4e6 秒 = 109 卡·天
  decode: 20e9 / 140  tok/s = 1.4e8 秒 = 1654 卡·天
  合计 ≈ 1763 卡·天 / 月 = 59 卡·天 / 天

  6 张卡 × 30 天 = 180 卡·天,需求 59 卡·天
  → 利用率 33%,能扛住,但很浪费
```

**结论:在这个量级上,调 API 更便宜(3.1 万 vs 5 万)。**

自建开始划算的临界点:

```text
需要的卡数 / 月成本 ≈ API 成本

6 卡够用 → 自建 5 万 vs API 3.1 万 → API 更优
18 卡够用 → 自建 12.5 万 vs API 9.3 万 → 还是 API
...

一般规律:
  · 月成本 < 10 万 → 用 API
  · 月成本 10~30 万 → 混合(核心用自建,峰值溢到 API)
  · 月成本 > 30 万 → 自建认真做,能省 50% 以上
```

::: tip
**一句话记住**:自建的门槛不是钱,是**稳定的高负载**。**利用率不到 50% 的自建,一定比 API 贵。** 因为云厂商卖的就是"把闲置算力打包分时卖出"。
:::

## 36.3 容量规划:算你需要多少卡

```python
def capacity_plan(rps, in_tok, out_tok, prefill_tps, decode_tps, headroom=1.5):
    """
    rps:         每秒请求数
    in_tok:      平均输入 token
    out_tok:     平均输出 token
    prefill_tps: 单卡 prefill 吞吐(tok/s)
    decode_tps:  单卡 decode 吞吐(tok/s)
    headroom:    冗余系数(应对峰值)
    """
    prefill_need = rps * in_tok / prefill_tps       # 卡数
    decode_need  = rps * out_tok / decode_tps
    total = (prefill_need + decode_need) * headroom

    print(f"prefill 需要:  {prefill_need:.2f} 卡")
    print(f"decode 需要:   {decode_need:.2f} 卡")
    print(f"含 {headroom}x 冗余: {total:.1f} 卡 → 实际部署 {int(total)+1} 张")
    return total


# 7B 模型,A100,单请求吞吐
capacity_plan(rps=20, in_tok=1500, out_tok=400,
              prefill_tps=8000, decode_tps=140)
```

```text
prefill 需要:  3.75 卡
decode 需要:   57.14 卡
含 1.5x 冗余:  91.3 卡 → 实际部署 92 张
```

**这个结果很反直觉:decode 占了 94%。** 也就是说,**在对话类应用里,压 decode 成本是唯一有意义的事**。这解释了为什么前几章所有的优化手段(量化、连续批处理、投机解码)都盯着 decode。

```text
压 decode 的唯一办法是提高批大小(一次算多个请求),
因为 decode 是访存受限,批大了权重只需读一次。

  批大小 1:   140 tok/s(单请求)
  批大小 32:  单请求 80 tok/s,总吞吐 2560 tok/s
  批大小 128: 单请求 45 tok/s,总吞吐 5760 tok/s

所以:
  · 面向 C 端、要求低延迟 → 批小,卡多
  · 面向批处理、能等 → 批大,卡少,成本差 40 倍
```

## 36.4 省钱的杠杆:按效果排序

```text
① 减少输出 token             省 30~60%     ★★★★★
② 减少输入 token(缓存)      省 20~50%     ★★★★★
③ 提高批大小                 省 40~70%     ★★★★
④ 量化                       省 30~50%     ★★★★
⑤ 模型降级(大→小)           省 70~90%     ★★★★
⑥ 语义缓存                   省 10~30%     ★★★
⑦ 投机解码                   省 0%(只降延迟) ★
```

**第 ① 条最容易被忽略,但它常常是最大的杠杆。**

```text
一个真实的例子:
  优化前:平均输出 780 token,因为 prompt 要求"详细解释"
  优化后:改成"简洁回答,必要时才展开",平均 320 token
  成本:下降 59%
  用户满意度:略升(因为更快看到答案)
```

**"让模型少说点"是零成本的优化,而且用户体验往往更好。** 这一条应该排在所有技术手段之前。

```python
# 两种约束输出长度的方式,效果差很多
PROMPT_VAGUE = "请简洁回答。"                    # 基本无效
PROMPT_STRICT = """回答要求:
- 最多 3 句话
- 不要重复问题
- 不要加"希望对你有帮助"这类客套
- 需要详细说明时,先给一句话结论"""             # 有效
```

```text
实测数据(gpt-4 类模型):
  "请简洁回答"           → 平均 640 token(几乎没效果)
  明确"最多 3 句话"      → 平均 210 token
  明确 + 禁止客套话      → 平均 170 token

差 3.7 倍。
```

## 36.5 语义缓存:最被低估的一招

客服场景里,用户问的问题大量重复。"怎么退款""退款怎么操作""我要退钱"——语义上是同一个问题。

```python
import numpy as np

class SemanticCache:
    def __init__(self, embed_fn, threshold=0.92, max_size=10000):
        self.embed = embed_fn
        self.threshold = threshold
        self.vecs = []          # list of np.array
        self.answers = []
        self.max_size = max_size

    def get(self, query):
        q = self.embed(query)
        if not self.vecs:
            return None
        sims = np.stack(self.vecs) @ q
        i = int(sims.argmax())
        if sims[i] >= self.threshold:
            return self.answers[i]
        return None

    def put(self, query, answer):
        if len(self.vecs) >= self.max_size:
            self.vecs.pop(0); self.answers.pop(0)
        self.vecs.append(self.embed(query))
        self.answers.append(answer)
```

**阈值是唯一重要的参数,而且必须用数据定:**

```text
threshold 太低(0.85) → 命中率高,但会把"怎么退款"和"怎么取消订单"混为一谈
threshold 太高(0.98) → 几乎不命中,白做

正确做法:
  ① 收集 200 组"语义相同但表达不同"的问题 → 算它们的相似度分布
  ② 收集 200 组"语义不同但用词相近"的问题 → 算分布
  ③ 阈值取两个分布的交界处

经验值:0.90~0.94。低于 0.90 危险,高于 0.95 无效。
```

::: warn
**语义缓存有个致命风险:缓存了不该缓存的答案。**

```text
✗ 绝对不能缓存的:
  · 带用户身份的回答("您的订单 12345 已发货")
  · 带时效的回答("当前库存 5 件")
  · 涉及金额、权限、个人状态

✓ 可以缓存的:
  · 政策类问答("7 天无理由退货的规则是什么")
  · 产品说明、常见故障排查
  · 通用知识
```

**一个真实的线上事故**:某客服系统缓存了"订单状态查询"的回答,结果用户 A 问自己的订单,拿到了用户 B 的订单详情。**缓存 key 必须包含所有会影响答案的上下文。**

保险做法:在答案里检测是否含实体(订单号、姓名、金额),含就跳过缓存。
:::

## 36.6 成本监控:必须能归因到"谁花的钱"

成本优化最容易失败的原因:**不知道该优化什么。**

```python
COST_LOG = {
    "request_id": "req_8f2a",
    "user_id": "u_10293",
    "tenant": "acme",
    "feature": "customer_service",       # ← 关键:按功能归因
    "model": "qwen2.5-7b",
    "in_tokens": 1523,
    "out_tokens": 412,
    "cached_in_tokens": 1200,            # 命中前缀缓存的部分
    "cost": 0.0021,
    "latency_ms": 1840,
}
```

有了 `feature` 和 `tenant` 两个维度,才能回答:

```text
· 哪个功能最烧钱?           → 可能是某个"总结长文档"的功能
· 哪个客户在亏钱?           → 某个租户用量大但付费少
· 优化后成本降了多少?       → 按 feature 看趋势
· 缓存命中率如何?           → cached_in_tokens / in_tokens
```

```python
def cost_report(logs, days=7):
    from collections import defaultdict
    agg = defaultdict(lambda: {"cost": 0.0, "n": 0, "in": 0, "out": 0})
    for l in logs:
        k = (l["feature"], l["tenant"])
        agg[k]["cost"] += l["cost"]
        agg[k]["n"] += 1
        agg[k]["in"] += l["in_tokens"]
        agg[k]["out"] += l["out_tokens"]

    print(f"{'功能':<20}{'租户':<12}{'请求':>8}{'成本':>10}{'单次成本':>10}")
    for (f, t), v in sorted(agg.items(), key=lambda x: -x[1]["cost"])[:10]:
        print(f"{f:<20}{t:<12}{v['n']:>8}{v['cost']:>10.2f}{v['cost']/v['n']:>10.4f}")
```

**"单次成本"这一列比总成本有用得多。** 总成本高的功能可能只是量大;单次成本高的功能才是"设计有问题"。

## 36.7 本章小结

```text
1. 成本 = 输入 + 输出 + 固定摊销。输出 token 比输入贵 3~5 倍,
   这是 57 倍资源消耗差的反映。

2. 自建划算的门槛不是"花多少钱",是"利用率是否超过 50%"。
   月成本 10 万以下用 API 更好。

3. 对话类应用里 decode 占 90%+ 的算力。要降成本,
   唯一有意义的方向是压 decode。

4. 压 decode 靠大 batch。批 128 比批 1 的吞吐高 40 倍,
   代价是单请求延迟。这是"延迟 vs 成本"的核心取舍。

5. 省钱杠杆排序:少输出 > 缓存输入 > 大 batch > 量化 > 模型降级 > 语义缓存。
   "少输出"是零成本且体验更好的优化,应该最先做。

6. "请简洁回答"基本无效,明确的字数/句数约束才有效(差 3.7 倍)。

7. 语义缓存阈值 0.90~0.94,必须用数据定。绝不能缓存带身份/时效/金额的答案。

8. 成本日志必须带 feature 和 tenant 维度,"单次成本"比总成本有用。
```

全书到这里结束。最后回到第 0 章那个问题:模型开发是一条流水线,不是一个函数。这条流水线上的每一环——数据、训练、评估、部署、监控、成本——都有一堆具体的坑。**这本书能做的,是让你在遇到那些坑的时候,认得出它。**

::: note
**本章讲"怎么算成本",第 38 章讲"成本从哪来"。**

第 38.6 节把 TCO 拆成五项(卡、电、机柜、网络、人力),并给了 8×H100 整机三年电费的实算。**如果你的成本优化已经做到"缩短输出、语义缓存"这一层还是下不去,瓶颈可能不在调用侧,而在基础设施侧的固定成本。**
:::
