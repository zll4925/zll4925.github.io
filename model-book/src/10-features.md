# 第 10 章　特征工程:模型效果的一半在这里

<!-- part: 第三部分 · 经典机器学习 -->

有一句在工业界流传很广的话:**"数据和特征决定了机器学习的上限,模型和算法只是逼近这个上限。"**

这一章讲四类特征:数值变换、类别编码、时间特征、以及交叉特征。每一类都给出"什么时候用、怎么用、坑在哪"。

## 10.1 数值特征:先看分布,再决定怎么变

拿到一个数值列,第一件事不是标准化,而是**画分布**。

```python
import matplotlib.pyplot as plt
import numpy as np

fig, axes = plt.subplots(1, 3, figsize=(12, 3))
for ax, col in zip(axes, ["amount", "age", "income"]):
    ax.hist(df[col].dropna(), bins=50)
    ax.set_title(f"{col}  skew={df[col].skew():.2f}")
```

看偏度(skew)决定变换方式:

| 分布形态 | 变换 | 适用 |
|---|---|---|
| 近似正态 | 标准化 (z-score) | 线性模型、神经网络 |
| 右偏(长尾) | log1p / 开方 | 金额、收入、点击数 |
| 有界(0～1) | 保持原样 | 比率类 |
| 重尾有离群点 | 分位数截断 / rank | 时长、距离 |
| 双峰 | 分箱 或 加"是否属于某峰"标志 | 需要业务判断 |

```python
# 长尾金额的标准处理
df["amount_log"] = np.log1p(df["amount"])          # log(1+x),能处理 0

# 截断:把超过 99 分位的值压到 99 分位
q99 = df["amount"].quantile(0.99)
df["amount_clip"] = df["amount"].clip(upper=q99)

# rank 变换:彻底消除分布形状,只保留顺序
df["amount_rank"] = df["amount"].rank(pct=True)
```

**`log1p` 里的 `1+` 很关键**。直接用 `log(x)`,x=0 时会变成 `-inf`,整个训练就毁了。

::: warn
**标准化必须在训练集上 fit。** 这是第 5 章讲过的泄漏,但它在特征工程里出现得最频繁:

```python
# ❌ 用全量数据算均值方差
scaler.fit(df[["amount"]])

# ✅ 只用训练集
scaler.fit(train[["amount"]])
train_s = scaler.transform(train[["amount"]])
test_s  = scaler.transform(test[["amount"]])
```

用全量数据 fit,测试集的均值信息会泄漏进训练,指标虚高 1～3 个点是常事。
:::

## 10.2 类别特征:五种编码,选错了会掉点

类别编码是最容易做错的一环。五种方法,适用场景完全不同:

**① One-Hot(独热)**

```python
pd.get_dummies(df["city"], prefix="city")
```

适用:类别数 < 15,且类别之间无顺序。缺点:类别多时维度爆炸,且每个类别只有很少样本时学不到东西。

**② Label Encoding(序号编码)**

```python
df["city"] = df["city"].astype("category").cat.codes
```

适用:**树模型**。因为树只比较大小,序号大小不影响分裂效果。
**不适用:线性模型**。因为线性模型会认为"北京(0) + 上海(1) = 广州(2)",这毫无意义。

**③ 目标编码(Target Encoding)**

用该类别的目标均值代替类别本身:

```python
# 必须用折外(out-of-fold)方式,否则严重泄漏
from sklearn.model_selection import KFold

def target_encode(train, test, col, target, n_splits=5, smooth=20):
    prior = train[target].mean()
    oof = np.zeros(len(train))
    kf = KFold(n_splits=n_splits, shuffle=True, random_state=42)

    for tr, va in kf.split(train):
        stat = train.iloc[tr].groupby(col)[target].agg(["mean", "count"])
        # 平滑:样本少的类别往全局均值靠
        stat["enc"] = (stat["mean"] * stat["count"] + prior * smooth) / (stat["count"] + smooth)
        oof[va] = train.iloc[va][col].map(stat["enc"]).fillna(prior).values

    # 测试集用全量训练数据算
    stat = train.groupby(col)[target].agg(["mean", "count"])
    stat["enc"] = (stat["mean"] * stat["count"] + prior * smooth) / (stat["count"] + smooth)
    test_enc = test[col].map(stat["enc"]).fillna(prior)

    return oof, test_enc
```

**`smooth` 参数是精髓**。一个只出现 3 次、均值 1.0 的类别,直接用它做特征会让模型过拟合;平滑后它会被拉向全局均值。`smooth` 一般取 10～50。

适用:高基数类别(用户 ID、商品 ID),且**树模型**。

**④ 频次编码**

```python
freq = df["city"].value_counts()
df["city_freq"] = df["city"].map(freq)
```

用"出现次数"代替类别本身。适用:频次本身有信息量的场景(热门商品、常见故障类型)。

**⑤ 嵌入(Embedding)**

把类别映射成稠密向量,向量在训练中学习。这是深度学习的做法,第 14 章详述。

| 编码 | 类别数 | 模型 | 泄漏风险 |
|---|---|---|---|
| One-Hot | < 15 | 任意 | 无 |
| Label | 任意 | **树模型** | 无 |
| 目标编码 | 任意 | 树模型 | **高,必须折外** |
| 频次 | 任意 | 任意 | 低 |
| 嵌入 | 任意 | 深度模型 | 低 |

## 10.3 时间特征:最有价值也最容易泄漏

时间戳本身对模型没用(它只是个递增的数),要拆成有意义的成分:

```python
dt = pd.to_datetime(df["created_at"])

df["hour"]       = dt.dt.hour
df["dow"]        = dt.dt.dayofweek        # 0=周一
df["is_weekend"] = (df["dow"] >= 5).astype("int8")
df["day"]        = dt.dt.day
df["month"]      = dt.dt.month

# 周期性编码:让 23 点和 0 点在数值上接近
df["hour_sin"] = np.sin(2 * np.pi * df["hour"] / 24)
df["hour_cos"] = np.cos(2 * np.pi * df["hour"] / 24)
```

**周期性编码(sin/cos)非常重要。** 如果直接用 `hour` 当数值,模型会认为"23 点和 0 点差 23",实际上它们只差 1 小时。用 sin/cos 把小时映射到圆上,距离才是对的。

**时间差特征往往比时间点更有用**:

```python
# 距离上次购买多少天
df = df.sort_values(["user_id", "dt"])
df["days_since_last"] = df.groupby("user_id")["dt"].diff().dt.days

# 距离某个固定锚点多少天(比如活动开始)
df["days_from_campaign"] = (df["dt"] - campaign_start).dt.days
```

::: warn
**时间特征的头号陷阱:用了"未来"的聚合。**

```python
# ❌ 用户的总订单数(包含了当前这笔之后的订单)
df["user_total_orders"] = df.groupby("user_id")["order_id"].transform("count")

# ✅ 只算当前时刻之前的
df = df.sort_values(["user_id", "dt"])
df["user_orders_before"] = (df.groupby("user_id")
                              .cumcount())
```

`transform("count")` 看起来无害,但它把未来的信息带进来了。**任何"累计""总计""均值"类特征,都必须确认时间窗口是"截至当前时刻"。**
:::

## 10.4 交叉特征:让模型看见"组合"

线性模型无法自动发现"年龄大 且 收入高"这种交互,必须手工构造:

```python
# 数值 × 数值
df["income_per_age"] = df["income"] / (df["age"] + 1)

# 类别 × 类别
df["city_x_channel"] = df["city"] + "_" + df["channel"]

# 类别 × 数值(分组统计)
grp = df.groupby("city")["amount"]
df["amount_vs_city_mean"] = df["amount"] / grp.transform("mean")
df["amount_rank_in_city"] = grp.rank(pct=True)
```

**最后两个是"相对特征",往往比绝对值更有用。** "这笔订单 5000 元"信息量有限,"这笔订单是本市平均值的 8 倍"信息量大得多。

**但交叉特征不是越多越好**:

| 特征数 | 风险 |
|---|---|
| < 50 | 通常安全 |
| 50～500 | 需要正则化 + 特征选择 |
| > 500 | 严重过拟合,必须做筛选 |

树模型虽然能自动学交互,但显式给出交叉特征仍能提升效果,因为**它降低了树的学习难度**——本来需要深 5 层才能表达的交互,现在 1 层就够。

## 10.5 特征选择:三种方法,组合使用

特征不是越多越好。冗余特征会增加过拟合风险、拖慢训练、让模型难以解释。

**① 过滤法(Filter):按统计量筛,与模型无关**

```python
from sklearn.feature_selection import mutual_info_classif, VarianceThreshold

# 去掉方差为 0 的(常数列)
sel = VarianceThreshold(threshold=0.0).fit(X)

# 互信息:衡量特征与标签的非线性相关
mi = mutual_info_classif(X, y, random_state=0)
```

**② 包裹法(Wrapper):用模型效果评估特征子集**

```python
from sklearn.feature_selection import RFECV
from sklearn.ensemble import RandomForestClassifier

rfecv = RFECV(RandomForestClassifier(n_estimators=100),
              step=5, cv=3, scoring="roc_auc", n_jobs=-1)
rfecv.fit(X, y)
print("保留特征数:", rfecv.n_features_)
```

慢,但效果最好。适合特征数在几百以内的场景。

**③ 嵌入法(Embedded):模型训练时自带选择**

L1 正则会把权重压成 0;树模型的 `feature_importances_` 也是嵌入式的。

**实践顺序:先用方差/缺失率粗筛(去掉明显没用的),再用互信息或树重要性筛到 100 以内,最后用 RFECV 精筛。** 不要一上来就 RFECV,1000 个特征跑一次要几小时。

## 10.6 特征工程的检查清单

在把特征喂给模型之前,过一遍这个清单:

| 检查项 | 命令/方法 | 不合格的表现 |
|---|---|---|
| 有无常数列 | `df.nunique() == 1` | 方差为 0,无信息 |
| 有无高缺失列 | `df.isna().mean() > 0.5` | 填充后基本是噪声 |
| 有无泄漏 | 单特征 AUC > 0.85 | 指标虚高 |
| 类别是否归一 | `value_counts()` | "北京"/"北京市"并存 |
| 时间窗口是否正确 | 人工 review | 用了未来数据 |
| 训练/测试分布是否一致 | PSI | 线上效果差 |
| 特征是否可在线获取 | 人工 review | 上线时拿不到这个字段 |

**最后一项最容易被忽略,也最致命。** 你离线用"用户过去 30 天总消费"做特征,效果很好;上线时发现这个字段要跑一个 10 分钟的离线任务,实时拿不到——整个模型就得重做。

::: tip
**一句话记住**:特征工程的目标不是"造更多特征",而是"把业务知识翻译成模型能用的数字"。**每一个特征都应该能用一句业务语言解释清楚**,解释不清的特征,大概率是噪声或泄漏。
:::

::: do
**给一份表格数据做完整的特征工程,并量化每一步的收益。**

基线:原始特征直接喂 LightGBM,记录 AUC。
然后依次加入,每加一步记录一次 AUC:

1. 长尾数值做 `log1p`;
2. 高基数类别做目标编码(折外);
3. 加时间特征(hour/dow/sin-cos);
4. 加"相对特征"(除以分组均值);
5. 做特征选择,砍掉重要性最低的 30%。

**预期结果:第 2 步和第 4 步收益最大,第 5 步通常不掉点甚至小涨。** 如果第 5 步掉点超过 0.5,说明你的重要性排序有问题,回去用置换重要性重排。
:::
