# 第 2 章　Python 数据栈:从一堆文件到一张能训的表

<!-- part: 第一部分 · 地基 -->

模型开发 80% 的时间在和数据打交道,而 80% 的数据工作是"把数据搬来搬去、改改形状、填填空值"。这一章讲清四个库的分工,以及那些教程不会告诉你、但每天都会踩的坑。

## 2.1 四个库,四种职责

| 库 | 管什么 | 一句话定位 |
|---|---|---|
| **NumPy** | 同构数值数组 | 一切数值计算的底座 |
| **pandas** | 带标签的异构表格 | 数据清洗与探索的主力 |
| **Polars** | 同上,但多线程/惰性执行 | pandas 的性能替代品 |
| **PyArrow / Parquet** | 列式存储与零拷贝交换 | 大数据的"通用货币" |

关系是这样的:

```text
CSV / JSON / Parquet  ──读──→  pandas DataFrame  ──to_numpy──→  NumPy
                                      │
                                      └──→  PyTorch Dataset  ──→  Tensor
```

**关键认知:训练框架只认 Tensor,不认 DataFrame。** DataFrame 是给人看的,张量是给 GPU 算的。两者之间的转换点,就是所有"数据管道" bug 的高发区。

## 2.2 NumPy:记住"视图"和"拷贝"的区别

NumPy 最快的写法是"不要复制",最坑的地方也是"你以为复制了,其实是视图"。

```python
import numpy as np

a = np.arange(12).reshape(3, 4)
b = a[0]              # 视图!改 b 会改 a
c = a[0].copy()       # 真拷贝

b[0] = 999
print(a[0, 0])        # 999 —— a 被改了
```

切片、`reshape`、`transpose` 通常返回视图;`fancy indexing`(用列表索引)和布尔索引返回拷贝。这个区别在调试时非常致命——你以为是"取了子集做实验",结果把原数据改了。

三个高频操作:

```python
# 1) 广播:形状不同也能算,但规则要清楚
x = np.random.randn(32, 1)      # 列向量
y = np.random.randn(1, 128)     # 行向量
z = x + y                       # (32, 128) —— 自动扩展

# 2) 轴:axis=0 是"跨行"(沿列方向聚合),axis=1 是"跨列"
m = np.array([[1, 2, 3], [4, 5, 6]])
print(m.mean(axis=0))   # [2.5 3.5 4.5]  每列均值
print(m.mean(axis=1))   # [2. 5.]        每行均值

# 3) 原地运算省内存(大数据集必用)
big = np.random.randn(10000, 1000)
big *= 2                # 不新建数组
```

::: warn
**`axis` 记不住怎么办?** 记住一句话:**`axis=k` 表示"把第 k 维压掉"**。`(3,4)` 沿 `axis=0` 聚合,结果形状是 `(4,)`——第 0 维被压掉了。这个规则对 `sum/mean/max/argmax` 全部成立,比背"跨行跨列"可靠得多。
:::

## 2.3 pandas:80% 的工作是这八个操作

不要试图背完 pandas 的 API,真实工作里反复用的就这些:

```python
import pandas as pd

df = pd.read_csv("orders.csv")

# 1) 先看形状和类型,别急着算
print(df.shape, df.dtypes)
df.head()
df.describe(include="all")

# 2) 缺失值:先看比例,再决定怎么处理
df.isna().mean().sort_values(ascending=False).head(10)

# 3) 筛选
sub = df[(df["amount"] > 100) & (df["city"].isin(["北京", "上海"]))]

# 4) 分组聚合
stat = df.groupby(["city", "month"], as_index=False).agg(
    orders=("order_id", "count"),
    gmv=("amount", "sum"),
    avg=("amount", "mean"),
)

# 5) 连接(注意 how 和重复键)
merged = df.merge(users, on="user_id", how="left", validate="many_to_one")

# 6) 时间处理
df["dt"] = pd.to_datetime(df["created_at"])
df["dow"] = df["dt"].dt.dayofweek

# 7) 透视
pivot = df.pivot_table(index="city", columns="month", values="amount", aggfunc="sum")

# 8) 写出
df.to_parquet("orders.parquet", index=False)
```

**`validate="many_to_one"` 这个参数值得单独说。** 它会在键不唯一时直接报错。不加这个参数,一次"多对多"的连接可能让 10 万行变成 800 万行,而且不报错——你只会觉得"内存怎么炸了"。

## 2.4 数据清洗:六个必查项

拿到任何一份新数据,按这个清单过一遍,能省掉后面几天的时间:

| 检查项 | 命令 | 为什么重要 |
|---|---|---|
| **重复行** | `df.duplicated().sum()` | 重复样本会让模型过拟合到这些点 |
| **主键唯一性** | `df["id"].is_unique` | 不唯一说明粒度不对,后续聚合全错 |
| **缺失比例** | `df.isna().mean()` | 超过 50% 的列通常该丢 |
| **类别取值** | `df["city"].value_counts(dropna=False)` | 发现 "北京"/"北京市"/" 北京" 三种写法 |
| **数值范围** | `df.describe()` | 发现年龄 999、金额 -1 |
| **时间范围** | `df["dt"].min(), .max()` | 发现未来日期、1970 默认值 |

**字符串清洗是最脏的活**,但收益极高:

```python
s = df["city"].astype("string")
s = s.str.strip()                      # 去首尾空格
s = s.str.replace(r"\s+", "", regex=True)   # 去中间空格
s = s.str.replace("北京市", "北京")
s = s.str.lower()                      # 英文统一小写
s = s.str.normalize("NFKC")            # 全角转半角,"ＡＢＣ" -> "ABC"
```

`NFKC` 归一化这一条尤其容易被忽略。中文数据里全角数字、全角括号、"（"和"("混用非常普遍,不做归一化,同一个类别会被拆成多个。

## 2.5 类型陷阱:object 是性能杀手

pandas 的 `object` 类型就是"Python 对象指针数组",每个元素都是一个独立对象,内存占用是 `int64` 的 5～10 倍,而且无法向量化。

```python
# 一个 100 万行的类别列,三种存法
# object:      ~60 MB
# category:    ~1 MB     ← 类别数远小于行数时
# pyarrow str: ~8 MB
df["city"] = df["city"].astype("category")
```

判断标准:**唯一值数量 / 总行数 < 5%**,就该用 `category`。城市、状态、商品类目都属于这类。

数值列也有讲究:

```python
df["cnt"] = pd.to_numeric(df["cnt"], downcast="integer")   # int64 -> int8/16/32
df["amt"] = pd.to_numeric(df["amt"], downcast="float")     # float64 -> float32
```

1000 万行数据,这一行通常能省 40%～60% 内存。内存不够时的第一招,不是换机器,是先降类型。

## 2.6 大数据:什么时候该离开 pandas

pandas 的硬伤是**单线程 + 全量载入内存**。经验阈值:

| 数据规模 | 建议 |
|---|---|
| < 1 GB | pandas 完全够用 |
| 1～10 GB | Polars 或 DuckDB(单机就能跑) |
| 10～100 GB | DuckDB / Spark,或先聚合再载入 |
| > 100 GB | Spark / 数据仓库,别用单机硬扛 |

**DuckDB 是这两年最值得学的一个工具**,它能直接对 Parquet/CSV 执行 SQL,不需要建库、不需要集群:

```python
import duckdb

# 直接查 50GB 的 parquet 文件,内存只占几百 MB
df = duckdb.sql("""
    SELECT city, count(*) AS n, avg(amount) AS avg_amt
    FROM 'orders/*.parquet'
    WHERE dt >= '2026-01-01'
    GROUP BY city
    ORDER BY n DESC
""").df()
```

它的执行引擎是列式 + 向量化的,单机处理几十 GB 比 pandas 快一到两个数量级。**如果你还在用 pandas 读 5GB 的 CSV,先把这一节看完。**

## 2.7 从 DataFrame 到 Dataset:训练管道的正确写法

这是新手最容易写错的地方。反面教材:

```python
# ❌ 错误:每个 epoch 都在做全量转换,内存翻倍,还没有打乱
X = df[features].values.astype("float32")
y = df["label"].values
for epoch in range(10):
    for i in range(0, len(X), 32):
        xb = torch.tensor(X[i:i+32])     # 每次都在拷贝
        yb = torch.tensor(y[i:i+32])
```

正确写法是 `Dataset` + `DataLoader`,把"取一条"和"组一批"分开:

```python
import torch
from torch.utils.data import Dataset, DataLoader

class TabularDS(Dataset):
    def __init__(self, df, feat_cols, label_col):
        # 一次性转成连续内存的 float32,避免每条都转换
        self.X = torch.from_numpy(
            df[feat_cols].to_numpy(dtype="float32", copy=True))
        self.y = torch.from_numpy(
            df[label_col].to_numpy(dtype="float32", copy=True))

    def __len__(self):
        return len(self.y)

    def __getitem__(self, i):
        return self.X[i], self.y[i]

ds = TabularDS(df, feat_cols, "label")
dl = DataLoader(ds, batch_size=256, shuffle=True,
                num_workers=4, pin_memory=True, drop_last=True)
```

三个参数值得解释:

- `num_workers=4`:用 4 个子进程并行读数据。**如果数据在内存里,设 0 更快**(进程间传数据有开销);如果要从磁盘读图,设 4～8 才有效。
- `pin_memory=True`:把批次放在页锁定内存,GPU 拷贝会快 2～3 倍。只有用 GPU 时才需要。
- `drop_last=True`:丢掉最后一个不满的批次。**训练时必须开**,否则 BatchNorm 在只有 1 个样本的批次上会报错或产生错误统计量。

::: tip
**一句话记住**:`Dataset` 定义"第 i 个样本是什么",`DataLoader` 定义"怎么凑成一批"。把这两件事分开,你才能独立优化——数据慢就调 worker,显存不够就调 batch_size,互不干扰。
:::

## 2.8 一个完整的例子:把脏 CSV 变成能训的数据

下面这段代码把前面的要点串起来,是真实项目里最常见的开头:

```python
import pandas as pd, numpy as np

def load_and_clean(path):
    df = pd.read_csv(path, dtype={"user_id": "string"})

    # 1) 去重(按业务主键,不是整行)
    df = df.drop_duplicates(subset=["order_id"], keep="last")

    # 2) 类型与字符串归一
    df["city"] = (df["city"].astype("string")
                    .str.strip().str.normalize("NFKC")
                    .str.replace("市", "", regex=False))
    df["city"] = df["city"].fillna("未知").astype("category")

    # 3) 时间
    df["dt"] = pd.to_datetime(df["created_at"], errors="coerce")
    df = df[df["dt"].notna()]

    # 4) 数值异常
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
    df.loc[df["amount"] <= 0, "amount"] = np.nan
    df["amount"] = df["amount"].fillna(df["amount"].median())

    # 5) 标签(注意:这一步最需要和业务确认)
    df["label"] = (df["amount"] > 500).astype("int8")

    return df.reset_index(drop=True)

df = load_and_clean("orders.csv")
print(df.shape, df["label"].mean())
```

注意第 4 步:把负金额设成 NaN 再填中位数,而不是直接 `clip(lower=0)`。因为负金额往往代表退款,和"0 元订单"语义完全不同,**强行截断等于伪造数据**。这类判断没有标准答案,必须问业务。

::: do
**找一份真实数据练手**:Kaggle 上随便下一个带缺失值和类别列的数据集(比如 Titanic、House Prices)。

要求:
1. 用 2.4 的六个检查项过一遍,把发现写成 5 行结论;
2. 把所有 `object` 列转成 `category` 或数值,记录内存变化(`df.memory_usage(deep=True).sum()`);
3. 用 `Dataset` + `DataLoader` 包起来,`num_workers` 分别设 0 和 4,比较一个 epoch 的耗时。

第 3 步的结果经常会反直觉——内存数据用多进程反而更慢。
:::
