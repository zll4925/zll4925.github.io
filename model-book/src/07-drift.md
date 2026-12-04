# 第 7 章　数据质量与分布漂移

<!-- part: 第二部分 · 数据 -->

前面两章讲"怎么把数据弄进来",这一章讲"怎么知道数据好不好,以及它什么时候变坏了"。

模型的性能不是一次性达成的,它是一条会缓慢下滑的曲线。让它保持住的唯一办法,是持续监控数据。

## 7.1 数据质量的六个维度

"数据质量"不是一句空话,它可以拆成可测量的六项:

| 维度 | 定义 | 度量方法 | 常见问题 |
|---|---|---|---|
| **完整性** | 该有的字段都有值 | 缺失率 | 上游改字段名,整列变空 |
| **准确性** | 值符合真实情况 | 抽样人工核对 | 年龄 999、金额为负 |
| **一致性** | 同一实体在各处一致 | 跨表比对 | 订单表金额 ≠ 支付表金额 |
| **唯一性** | 一个实体一条记录 | 主键重复率 | 重试导致重复写入 |
| **时效性** | 数据及时更新 | 最新记录的时间差 | 日志延迟 6 小时 |
| **有效性** | 符合业务规则 | 规则校验通过率 | 状态值出现未定义枚举 |

**这六项应该做成一个每日跑的数据质量看板**,而不是等模型效果掉了再回头查。一个简单的实现:

```python
import pandas as pd

def quality_report(df, pk, rules):
    rep = {}
    rep["rows"] = len(df)
    rep["pk_unique"] = df[pk].is_unique
    rep["dup_rate"] = 1 - df[pk].nunique() / len(df)

    # 缺失率 top5
    rep["missing_top"] = (df.isna().mean()
                            .sort_values(ascending=False)
                            .head(5).round(4).to_dict())

    # 自定义规则:每条返回 True/False
    for name, fn in rules.items():
        try:
            ok = fn(df).mean()
            rep[f"rule_{name}"] = round(float(ok), 4)
        except Exception as e:
            rep[f"rule_{name}"] = f"ERROR: {e}"
    return rep

rules = {
    "amount_positive": lambda d: d["amount"] > 0,
    "age_in_range":    lambda d: d["age"].between(0, 120),
    "status_valid":    lambda d: d["status"].isin(["new", "paid", "shipped", "done"]),
}
print(quality_report(df, "order_id", rules))
```

**规则通过率低于 99% 就该报警。** 不是等它掉到 80% 才反应——因为从 99% 掉到 80% 通常只需要上游改一次字段。

## 7.2 数据漂移:模型失效的头号原因

**数据漂移(Data Drift)** 是指线上输入数据的分布,偏离了训练时的分布。

它有三种,严重程度递增:

```text
① 协变量漂移 (Covariate Shift)
   输入 X 的分布变了,但 X→Y 的关系没变
   例:用户年龄结构变年轻了
   → 模型可能还凑合,但需要重训

② 标签漂移 (Label Shift)
   Y 的分布变了,X→Y 的关系没变
   例:促销期正样本比例从 3% 涨到 20%
   → 阈值需要调整

③ 概念漂移 (Concept Drift)
   X→Y 的关系本身变了
   例:欺诈手法升级,原来的特征不再有效
   → 必须重训,甚至重新设计特征
```

**概念漂移最危险**,因为它无法通过"看输入分布"发现——输入看起来完全正常,但模型的判断逻辑已经过时了。

::: warn
**模型不会报错,这是它和传统软件最大的区别。** 一个接口挂了会 500,一个模型失效只会安静地输出错误答案,而且置信度依然很高。所以**没有监控的模型,等于没有上线**。
:::

## 7.3 怎么检测漂移:四种方法

**① PSI(群体稳定性指数)—— 最常用,适合数值和类别**

PSI 衡量两个分布在各个分箱上的差异:

```text
PSI = Σ (实际占比 - 期望占比) × ln(实际占比 / 期望占比)
```

```python
import numpy as np

def psi(expected, actual, bins=10):
    # 数值型:按期望分布分箱
    if expected.dtype.kind in "if":
        edges = np.quantile(expected, np.linspace(0, 1, bins + 1))
        edges[0], edges[-1] = -np.inf, np.inf
    else:
        edges = None

    e = np.histogram(expected, bins=edges)[0] / len(expected) if edges is not None \
        else expected.value_counts(normalize=True).reindex(
            sorted(set(expected) | set(actual)), fill_value=0).values
    a = np.histogram(actual, bins=edges)[0] / len(actual) if edges is not None \
        else actual.value_counts(normalize=True).reindex(
            sorted(set(expected) | set(actual)), fill_value=0).values

    e = np.clip(e, 1e-6, None)
    a = np.clip(a, 1e-6, None)
    return float(np.sum((a - e) * np.log(a / e)))
```

解读阈值(业界惯例):

| PSI | 含义 | 动作 |
|---|---|---|
| < 0.1 | 稳定 | 无需处理 |
| 0.1～0.25 | 轻微漂移 | 关注,排查原因 |
| > 0.25 | 显著漂移 | 告警,考虑重训 |

**② KS 检验 —— 数值特征**

```python
from scipy.stats import ks_2samp
stat, p = ks_2samp(train["amount"], prod["amount"])
# p < 0.01 表示分布显著不同
```

KS 的问题是**样本量大时过于敏感**——10 万条数据,任何微小差异都会 p<0.01。所以它适合"发现问题",不适合"判断严重程度"。严重程度还是看 PSI。

**③ 类别特征的卡方检验**

```python
from scipy.stats import chi2_contingency
table = pd.crosstab(
    pd.concat([train["city"], prod["city"]]),
    pd.Series(["train"] * len(train) + ["prod"] * len(prod)),
)
chi2, p, _, _ = chi2_contingency(table)
```

**④ 模型置信度分布 —— 最灵敏的间接信号**

不直接看输入,而是看模型输出的置信度分布有没有变。如果平均置信度从 0.92 掉到 0.78,说明输入里有模型不熟悉的东西。

```python
print(train_scores.mean(), prod_scores.mean())
# 0.92 0.78  → 强信号
```

**这个方法的好处是"不需要标签"**——线上往往拿不到真实标签,但置信度是实时的。

## 7.4 检测到漂移之后:三个层次的动作

漂移不是"一检测到就重训"。按严重程度分级处理:

| 级别 | 表现 | 动作 | 时间 |
|---|---|---|---|
| **L1 观察** | PSI 0.1～0.2,指标未降 | 记录,加监控,排查原因 | 天级 |
| **L2 调整** | 指标下降 < 3%,PSI > 0.2 | 调阈值、加规则兜底 | 小时级 |
| **L3 重训** | 指标下降 > 5%,或概念漂移 | 补数据、重训、灰度上线 | 天～周 |

**重训不等于"拿新数据再跑一遍"。** 正确的重训流程:

```text
1. 确认漂移源:是上游数据变了,还是业务真的变了?
2. 补充新分布的数据(不是简单覆盖,要保留历史)
3. 重新做特征(概念漂移时,旧特征可能已失效)
4. 训练 + 评估,和线上模型在同一批新数据上对比
5. 灰度 5% → 观察 → 放量
6. 保留旧模型,随时可回滚
```

第 2 步有个陷阱:**只用新数据重训,会忘掉历史**。正确做法是新旧混合,新数据占 60%～80%,历史数据保留一部分。

## 7.5 数据飞轮:让模型越用越好

这是工业界和教程最大的差别。教程里的模型训完就结束了;真实系统里,模型上线才是数据循环的开始。

```text
       ┌──────────────────────────────────┐
       │                                  │
  ① 模型上线                             │
       ↓                                 │
  ② 收集线上反馈                         │
     (点击、采纳、修正、人工审核)          │
       ↓                                 │
  ③ 筛选高价值样本  ←──────────────────────┘
     (错判的、低置信的、用户修正的)
       ↓
  ④ 标注 + 加入训练集
       ↓
  ⑤ 重训 + 评估
       ↓
  ⑥ 灰度上线 → 回到 ①
```

**关键在于 ③:不是所有线上数据都值得标。** 优先级应该是:

1. **用户明确修正过的**(比如改了模型给的分类)→ 最高价值,标签免费;
2. **模型低置信度的**→ 信息量大,标了收益最高;
3. **模型错判的**→ 直接补短板;
4. **随机抽样**→ 用于监控整体分布,比例 1%～5% 即可。

一个实际可用的采样策略:

```python
def select_for_labeling(df, pred, conf, n=1000):
    df = df.copy()
    df["conf"] = conf
    df["pred"] = pred

    # 40% 低置信 + 30% 用户修正 + 20% 随机 + 10% 错判
    low  = df[df["conf"] < 0.6].sample(frac=1).head(int(n * 0.4))
    corr = df[df["user_corrected"] == 1].head(int(n * 0.3))
    rand = df.sample(frac=1).head(int(n * 0.2))
    bad  = df[df["is_error"] == 1].head(int(n * 0.1))
    return pd.concat([low, corr, rand, bad]).drop_duplicates()
```

**没有飞轮的系统,模型会随时间衰减;有飞轮的系统,模型会随时间变强。** 这个差别在半年后会非常明显。

## 7.6 数据文档(Datasheet):写给未来的自己

每个数据集都应该有一份文档,记录它是什么、从哪来、有什么限制。这不是形式主义——半年后你一定会忘记"这个标签是怎么定义的"。

最小可用的模板:

```text
数据集名称:order_escalation_v3
创建时间:2026-11-20
样本数:128,450(训练 102,760 / 验证 12,845 / 测试 12,845)

来源:
  - 工单系统导出(2025-01 ~ 2026-10)
  - 标签:工单最终状态字段

标签定义:
  正类 = 24 小时内 status 变为 escalated
  注意:跨部门转派不算升级

已知限制:
  - 不含 2026-11 之后的数据(系统改版,字段变更)
  - 客服代客提交的工单占比 8%,行为模式与用户自提不同
  - 2025 年 Q3 有 2 周数据缺失(系统故障)

预处理:
  - 去重:按 ticket_id 保留最新
  - 时间切分:2026-08-01 为界
  - 类别列:city 做了 NFKC 归一化

版本指纹: a3f9c2e1b7d4
```

**这份文档最大的价值,是让你在模型出问题时能快速排除"数据问题"。** 没有它,排查会变成猜谜。

::: do
**给一份数据做漂移检测的完整练习。**

1. 取一份有时间戳的数据,按时间切成"前 80%"和"后 20%";
2. 对每个数值特征算 PSI,对每个类别特征算卡方 p 值;
3. 列出 PSI > 0.25 的特征,并解释可能的原因;
4. 用前 80% 训练一个模型,在后 20% 上评估,和随机切分的指标对比。

第 4 步的差距,就是"时间漂移"给你上的第一课。很多人在这一步第一次意识到:**随机切分给出的 0.92,在真实时间顺序下只有 0.78。**
:::
