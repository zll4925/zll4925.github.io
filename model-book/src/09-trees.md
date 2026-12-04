# 第 9 章　树模型与集成学习:表格数据的王者

<!-- part: 第三部分 · 经典机器学习 -->

在表格数据上,深度学习的表现往往不如 XGBoost。这不是玄学,而是因为树模型天然适配"特征异质、有缺失、有异常值"的表格结构。

这一章讲清三件事:一棵树怎么长、为什么"很多棵树加起来"会更强、以及 XGBoost/LightGBM/CatBoost 该怎么选。

## 9.1 一棵决策树:用"如果...就..."切分空间

决策树做的事非常朴素:不断地问"某个特征是否大于某个值",把样本分到不同的叶子,每个叶子给一个预测值。

```text
                年龄 > 30?
               /          \
             是            否
             /              \
     收入 > 1万?          是否学生?
      /      \            /      \
    是        否        是        否
    ↓         ↓         ↓         ↓
  购买      不买       购买      不买
```

**树是怎么"长"出来的?** 在每个节点,遍历所有特征的所有切分点,选那个"切完之后最纯"的。

纯度用**基尼系数**或**信息熵**衡量:

```text
基尼: Gini = 1 - Σ pᵢ²
熵:   H = -Σ pᵢ log pᵢ
```

```python
import numpy as np

def gini(y):
    if len(y) == 0: return 0
    p = np.bincount(y) / len(y)
    return 1 - (p ** 2).sum()

def entropy(y):
    if len(y) == 0: return 0
    p = np.bincount(y) / len(y)
    p = p[p > 0]
    return -(p * np.log2(p)).sum()
```

**分裂的收益 = 分裂前的纯度 - 两个子节点纯度的加权平均。** 树会一直分裂,直到达到 `max_depth`、叶子样本数下限、或纯度不再提升。

树模型的三个天然优势:

- **不需要标准化**:它只比较大小,不关心尺度;
- **能处理非线性与交互**:深层树天然表达"年龄大 且 收入高"这种组合;
- **可解释**:一条从根到叶的路径就是一条规则。

代价是:**单棵树极易过拟合**。不加限制的话,它能把每个训练样本单独放进一个叶子,训练误差为 0。

## 9.2 从一棵树到一片森林:两种集成思路

**Bagging(并行)**:训练很多棵独立的树,每棵用不同的数据子集,最后投票。

```text
数据 → 有放回采样 → 树1
     → 有放回采样 → 树2   → 平均/投票 → 结果
     → 有放回采样 → 树N
```

代表:**随机森林(Random Forest)**。它除了采样数据,还随机采样特征(每次分裂只看一部分特征),进一步降低树之间的相关性。

**Boosting(串行)**:一棵一棵地训,每棵专门修正前面所有树的错误。

```text
树1 → 残差1 → 树2 → 残差2 → 树3 → ... → 累加
```

代表:**GBDT / XGBoost / LightGBM / CatBoost**。

| | Bagging | Boosting |
|---|---|---|
| 训练方式 | 并行,互相独立 | 串行,后一棵依赖前面 |
| 主要降低 | **方差**(过拟合) | **偏差**(欠拟合) |
| 树深度 | 通常很深 | 通常很浅(3～8 层) |
| 过拟合风险 | 低(加树不会明显变差) | 高(树太多会过拟合) |
| 调参重点 | 树的数量、特征采样比例 | 学习率、树的数量、深度 |

::: tip
**一句话记住**:Bagging 是"三个臭皮匠",靠**平均**消除偶然误差;Boosting 是"接力赛",靠**纠错**逐步逼近。表格数据上 Boosting 通常更强,但更容易调坏。
:::

## 9.3 梯度提升:把"加法模型"讲透

GBDT 的核心思想可以用一句话概括:

> **每一棵新树,都去拟合"当前模型还差多少"。**

数学上,它在函数空间做梯度下降:

```text
F₀(x) = 常数(通常是 y 的均值)
F₁(x) = F₀(x) + lr · h₁(x)      h₁ 拟合 y - F₀(x)
F₂(x) = F₁(x) + lr · h₂(x)      h₂ 拟合 y - F₁(x)
...
F_M(x) = F_{M-1}(x) + lr · h_M(x)
```

`lr`(学习率,又叫 shrinkage)控制每棵树贡献多少。**学习率小 + 树多,通常比学习率大 + 树少效果好**,因为小步走更不容易走偏。代价是训练慢。

```python
# 用 60 行实现一个最简 GBDT(回归)
import numpy as np
from sklearn.tree import DecisionTreeRegressor

class MiniGBDT:
    def __init__(self, n_estimators=100, lr=0.1, max_depth=3):
        self.n, self.lr, self.depth = n_estimators, lr, max_depth

    def fit(self, X, y):
        self.base = y.mean()
        self.trees = []
        pred = np.full(len(y), self.base)
        for _ in range(self.n):
            residual = y - pred                       # 当前还差多少
            t = DecisionTreeRegressor(max_depth=self.depth).fit(X, residual)
            pred += self.lr * t.predict(X)            # 只走一小步
            self.trees.append(t)
        return self

    def predict(self, X):
        pred = np.full(len(X), self.base)
        for t in self.trees:
            pred += self.lr * t.predict(X)
        return pred
```

**注意 `residual = y - pred` 这一行**:这就是"拟合残差"的字面含义。XGBoost 的改进是——不用原始残差,而用损失函数的负梯度(对任意可微损失都成立),并加上了二阶导数和正则项。

## 9.4 XGBoost / LightGBM / CatBoost 怎么选

三个库都是 GBDT 的高效实现,差异在工程优化上:

| | XGBoost | LightGBM | CatBoost |
|---|---|---|---|
| **分裂策略** | 预排序,精确 | 直方图 + Leaf-wise | 对称树(Oblivious) |
| **速度** | 中 | **最快** | 中 |
| **内存** | 高 | **低** | 中 |
| **类别特征** | 需手动编码 | 原生支持 | **原生支持,效果最好** |
| **小数据** | 好 | 容易过拟合 | **最稳** |
| **调参难度** | 中 | 中(参数多) | **低(默认就好)** |

**选择建议:**

- 数据量大(> 100 万行)、追求速度 → **LightGBM**
- 类别特征多(比如全是 ID 类)、不想做编码 → **CatBoost**
- 需要极致可控、生态成熟、文档多 → **XGBoost**
- 不确定 → 先跑 CatBoost,它的默认参数最不容易出错

```python
import lightgbm as lgb

dtrain = lgb.Dataset(Xtr, ytr, categorical_feature=cat_cols)
dvalid = lgb.Dataset(Xva, yva, reference=dtrain)

params = {
    "objective": "binary",
    "metric": "auc",
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 50,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "verbose": -1,
}

model = lgb.train(
    params, dtrain, num_boost_round=2000,
    valid_sets=[dvalid],
    callbacks=[lgb.early_stopping(100), lgb.log_evaluation(200)],
)
```

## 9.5 五个最重要的超参数

GBDT 的参数很多,但真正影响结果的只有五个:

| 参数 | 作用 | 典型范围 | 调大的后果 |
|---|---|---|---|
| `learning_rate` | 每棵树的贡献 | 0.01～0.1 | 收敛快,易过拟合 |
| `num_leaves` / `max_depth` | 单棵树复杂度 | 15～255 / 3～10 | 表达力强,易过拟合 |
| `min_data_in_leaf` | 叶子最少样本 | 20～200 | 更保守,防过拟合 |
| `feature_fraction` | 每次用多少特征 | 0.6～0.9 | 降相关性 |
| `n_estimators` | 树的数量 | 配合早停 | 过多会过拟合 |

**调参的正确顺序**(别用 GridSearch 瞎搜):

```text
1. 固定 lr = 0.1,用早停确定 n_estimators
2. 调 num_leaves / max_depth(最重要的容量参数)
3. 调 min_data_in_leaf(控制过拟合)
4. 调 feature_fraction / bagging_fraction
5. 最后把 lr 降到 0.02～0.05,重新确定 n_estimators
```

第 5 步几乎总能带来 0.3～1 个点的提升,代价是训练时间变长 3～5 倍。

::: warn
**`num_leaves` 和 `max_depth` 不要同时调。** LightGBM 是 Leaf-wise 生长,`num_leaves` 才是真正的容量控制,`max_depth` 只是安全阀。同时调会让你分不清是哪个起了作用。
:::

## 9.6 特征重要性:三种算法,结论可能不一样

树模型能给出特征重要性,但三种算法结论经常矛盾,要理解它们的含义:

**① 分裂次数(split)**:某个特征被用来分裂了多少次。偏向高基数特征(取值多的特征更容易被选中)。

**② 增益(gain)**:某个特征带来的纯度提升总和。**最常用,推荐。**

**③ 置换重要性(permutation)**:把某列随机打乱,看指标掉多少。**最可靠,但慢。**

```python
import numpy as np
from sklearn.inspection import permutation_importance

# LightGBM 自带的 gain 重要性
imp = model.feature_importance(importance_type="gain")

# 置换重要性:更可信,但要在验证集上算
r = permutation_importance(model, Xva, yva, n_repeats=10,
                           scoring="roc_auc", random_state=0)
```

**三者不一致时信谁?** 信置换重要性。因为 split/gain 都是在训练集上算的,会被过拟合污染;置换重要性在验证集上算,反映的是"这个特征对泛化真的有贡献吗"。

## 9.7 树模型的三个硬伤

树模型很强,但有三个无法回避的局限:

**① 无法外推。** 树的预测值永远是训练集标签的某种平均,所以它**不可能预测出比训练集最大值更大的数**。预测房价时,如果训练集最高 2000 万,它永远预测不出 5000 万。

**② 对平滑关系不友好。** 真实关系是 `y = sin(x)` 时,树只能用很多阶梯去逼近,效率远低于线性/多项式模型。

**③ 高维稀疏数据表现差。** 文本的 TF-IDF 有 10 万维,树在每个节点都要遍历所有特征找切分点,又慢又容易过拟合。这类数据线性模型或深度模型更合适。

| 数据类型 | 首选 |
|---|---|
| 表格(数值 + 类别混合) | **GBDT** |
| 高维稀疏(文本 TF-IDF) | 线性模型 / 深度模型 |
| 图像、语音 | CNN / Transformer |
| 需要外推(时间趋势) | 线性 / 时间序列模型 |
| 样本极少(< 1000) | 逻辑回归 / 简单树 |

::: do
**在同一份表格数据上对比四个模型。**

1. 逻辑回归(带标准化)
2. 随机森林(`n_estimators=300`)
3. LightGBM(用上面的参数 + 早停)
4. 一个简单的 MLP(2 层,每层 128)

记录:训练时间、验证 AUC、以及"训练集 AUC - 验证集 AUC"的差距。

你会发现两件事:GBDT 通常最好;MLP 在小数据上经常打不过 GBDT,而且训练时间最长。**这个对比能帮你以后不再盲目上深度模型。**
:::
