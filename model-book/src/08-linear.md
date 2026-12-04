# 第 8 章　从线性回归理解"学习"

<!-- part: 第三部分 · 经典机器学习 -->

线性回归是几乎所有教材的第一课,但大多数人学完只记住了"最小二乘"。这一章要用它讲透四件事:损失函数怎么选、闭式解和梯度解的区别、正则化到底在做什么、以及为什么它到今天还在用。

## 8.1 一个模型的三件套

任何监督学习模型,都可以拆成三部分:

```text
模型 = 假设空间 + 损失函数 + 优化方法
       (能表示什么)  (什么叫好)   (怎么找到好的)
```

线性回归的三件套是:

| 组件 | 内容 |
|---|---|
| **假设空间** | `ŷ = w₁x₁ + w₂x₂ + ... + b`,即所有线性函数 |
| **损失函数** | 均方误差 `MSE = (1/n)Σ(ŷᵢ - yᵢ)²` |
| **优化方法** | 闭式解(正规方程)或梯度下降 |

**理解了这三件套,你就理解了所有模型。** 逻辑回归只是把假设空间的输出过了个 sigmoid;神经网络只是把线性函数嵌套了几十层;XGBoost 只是把"一棵树"当成基函数。

## 8.2 为什么是均方误差

损失函数不是随便选的,它背后是一个概率假设。

假设 `y = wX + b + ε`,其中噪声 `ε ~ N(0, σ²)`。那么给定 x 时 y 的分布是正态的,它的**最大似然估计**等价于最小化平方误差:

```text
最大化 Π P(yᵢ|xᵢ)  ⟺  最小化 Σ(yᵢ - ŷᵢ)²
```

**这句话的含义是:MSE 隐含假设"误差是正态分布、且各样本同等重要"。** 如果误差是重尾的(有极端离群点),这个假设就不成立,应该改用 MAE(对应拉普拉斯分布)。

| 损失 | 公式 | 隐含假设 | 对离群点 |
|---|---|---|---|
| **MSE** | (1/n)Σ(y-ŷ)² | 误差正态 | 极敏感(平方放大) |
| **MAE** | (1/n)Σ\|y-ŷ\| | 误差拉普拉斯 | 鲁棒 |
| **Huber** | 小误差用 MSE,大误差用 MAE | 折中 | 较鲁棒 |

```python
import numpy as np

def mse(y, p):   return np.mean((y - p) ** 2)
def mae(y, p):   return np.mean(np.abs(y - p))
def huber(y, p, d=1.0):
    r = np.abs(y - p)
    return np.mean(np.where(r <= d, 0.5 * r ** 2, d * (r - 0.5 * d)))
```

::: warn
**一个离群点能毁掉整个模型。** 假设真实关系是 `y = 2x`,100 个点都在线上,只有 1 个点因为录入错误 y 大了 1000。MSE 会为了迁就这一个点,把整条线拽偏。**上线前一定要看残差图**,残差里孤零零的大点就是它。
:::

## 8.3 两种解法:闭式解 vs 梯度下降

线性回归有一个漂亮的闭式解:

```text
w* = (XᵀX)⁻¹Xᵀy
```

```python
import numpy as np

def closed_form(X, y):
    # 加一列 1 作为截距
    Xb = np.hstack([np.ones((len(X), 1)), X])
    return np.linalg.pinv(Xb.T @ Xb) @ Xb.T @ y
```

**但它有致命问题:`XᵀX` 是 (d+1)×(d+1) 的矩阵,d 是特征数。** 如果 d = 10 万(文本的 one-hot),这个矩阵有 100 亿个元素,存不下也算不动。而且求逆的复杂度是 O(d³)。

所以实际工程里几乎都用**梯度下降**:

```python
def gd(X, y, lr=0.01, epochs=1000):
    Xb = np.hstack([np.ones((len(X), 1)), X])
    w = np.zeros(Xb.shape[1])
    for _ in range(epochs):
        grad = Xb.T @ (Xb @ w - y) / len(y)
        w -= lr * grad
    return w
```

两种解法的分工:

| | 闭式解 | 梯度下降 |
|---|---|---|
| 特征数 | 少(< 1 万) | 任意 |
| 精度 | 精确 | 近似 |
| 速度 | 一次算完,但 O(d³) | 迭代,每步 O(nd) |
| 需要调参 | 不需要 | 需要学习率 |

**判断标准:特征数小于 1 万、数据能放进内存,用闭式解;否则用梯度下降。** 深度学习里特征数动辄上亿,所以只能梯度下降。

## 8.4 正则化:在"拟合"和"简单"之间找平衡

线性回归最容易过拟合的情形是**特征多、样本少**。比如 100 个样本、50 个特征,模型几乎可以完美拟合训练集,但毫无泛化能力。

正则化就是给损失函数加一项"复杂度惩罚":

```text
L = MSE + λ × 惩罚项
```

**L2 正则(Ridge)**:惩罚权重的平方和

```text
L = MSE + λ Σwᵢ²
```

它的效果是**把权重压小、压均匀**。从几何上看,它倾向于让所有特征都贡献一点,而不是让某几个特征权重极大。

**L1 正则(Lasso)**:惩罚权重的绝对值和

```text
L = MSE + λ Σ|wᵢ|
```

它的效果是**把不重要的权重压成 0**,所以天然做特征选择。

**ElasticNet**:两者结合

```text
L = MSE + λ₁Σ|wᵢ| + λ₂Σwᵢ²
```

```python
from sklearn.linear_model import Ridge, Lasso, ElasticNet

ridge = Ridge(alpha=1.0).fit(Xtr, ytr)
lasso = Lasso(alpha=0.01).fit(Xtr, ytr)
print("Lasso 选中的特征数:", (lasso.coef_ != 0).sum())
```

::: tip
**一句话记住**:L2 让权重"变小",L1 让权重"变没"。**特征多且大部分没用 → L1;特征都有用但担心过拟合 → L2;不确定 → ElasticNet。**
:::

**λ 怎么选?** 不能拍脑袋。用交叉验证:

```python
from sklearn.linear_model import RidgeCV
import numpy as np

alphas = np.logspace(-3, 3, 20)
model = RidgeCV(alphas=alphas, cv=5).fit(Xtr, ytr)
print("最优 alpha:", model.alpha_)
```

## 8.5 从线性到逻辑回归:只差一个 sigmoid

分类问题的输出是概率,范围 [0,1],而线性函数的输出是 (-∞,+∞)。所以加一个 sigmoid 把范围压过去:

```text
p = σ(wᵀx + b) = 1 / (1 + e^(-(wᵀx+b)))
```

损失函数不能再用 MSE(会导致非凸、梯度消失),要用**交叉熵**:

```text
L = -[y·log(p) + (1-y)·log(1-p)]
```

**为什么交叉熵比 MSE 好?** 看梯度:

```text
MSE + sigmoid:      ∂L/∂z = (p - y) · σ'(z)
交叉熵 + sigmoid:    ∂L/∂z = (p - y)
```

`σ'(z)` 在 z 很大或很小时接近 0,所以 MSE 版本会**梯度消失**——模型错得很离谱时,反而学不动。交叉熵把 `σ'` 约掉了,梯度只和误差成正比,错得越多学得越快。

```python
import torch, torch.nn as nn

# 注意:PyTorch 的 BCEWithLogitsLoss 已经内含 sigmoid
# 所以模型最后一层不要加 sigmoid,直接输出 logit
model = nn.Linear(20, 1)
criterion = nn.BCEWithLogitsLoss()
loss = criterion(model(x), y.float())
```

::: warn
**`BCEWithLogitsLoss` 前面再加 `Sigmoid` 是新手最常犯的错。** 结果是指标看起来还行(因为 sigmoid 是单调的,排序不变),但概率全部被压到 0.5 附近,阈值完全调不动。判断方法:打印预测值,如果全在 0.4～0.6 之间,基本就是这个原因。
:::

## 8.6 逻辑回归为什么到今天还在用

在深度学习时代,逻辑回归依然是很多场景的首选。原因不是它准,而是它**便宜、可解释、稳**:

| 优势 | 具体表现 |
|---|---|
| **极快** | 百万样本、千级特征,秒级训练 |
| **可解释** | 每个特征的权重方向明确,能向业务解释 |
| **概率校准好** | 输出就是校准过的概率(不像树模型) |
| **稳定** | 不会因为随机种子不同给出差异很大的结果 |
| **易部署** | 一个权重向量,任何语言都能实现 |

**在风控、广告 CTR、医疗评分卡这些领域,逻辑回归仍是主力或基线。** 因为监管要求"必须能解释为什么拒绝这笔贷款",而深度模型给不出。

**实践建议:任何分类项目,先跑一个逻辑回归作为基线。** 如果深度模型比它只好 0.5 个点,那 0.5 个点通常不值得多出来的复杂度和运维成本。

## 8.7 完整代码:从零实现并对比 sklearn

把前面的东西串起来,这是理解"学习"最好的方式:

```python
import numpy as np
from sklearn.datasets import make_regression
from sklearn.linear_model import Ridge
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler

X, y = make_regression(n_samples=1000, n_features=20, noise=10, random_state=0)
Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=0.2, random_state=0)

# 标准化:特征尺度差异会让梯度下降极慢
sc = StandardScaler().fit(Xtr)
Xtr_s, Xte_s = sc.transform(Xtr), sc.transform(Xte)

class MyRidge:
    def __init__(self, alpha=1.0, lr=0.05, epochs=2000):
        self.alpha, self.lr, self.epochs = alpha, lr, epochs

    def fit(self, X, y):
        n, d = X.shape
        self.w = np.zeros(d)
        self.b = 0.0
        for _ in range(self.epochs):
            p = X @ self.w + self.b
            e = p - y
            gw = X.T @ e / n + 2 * self.alpha * self.w   # L2 的梯度
            gb = e.mean()
            self.w -= self.lr * gw
            self.b -= self.lr * gb
        return self

    def predict(self, X):
        return X @ self.w + self.b

mine = MyRidge(alpha=1.0).fit(Xtr_s, ytr)
sk   = Ridge(alpha=1.0).fit(Xtr_s, ytr)

print("mine MSE:", ((mine.predict(Xte_s) - yte) ** 2).mean())
print("sk   MSE:", ((sk.predict(Xte_s) - yte) ** 2).mean())
```

两者应该非常接近。**这个练习的价值在于:你不再是"调用 `Ridge()`",而是知道它内部在做什么。**

::: do
**改一个参数,观察三种现象。**

用上面的 `MyRidge`,分别把 `lr` 设成 `0.001`、`0.05`、`0.5`、`5.0`,记录:
1. loss 曲线形状(收敛 / 震荡 / 发散);
2. 最终 MSE;
3. `alpha` 设成 0 和 100 时的差别。

你会亲眼看到"学习率过大导致发散"和"正则化过强导致欠拟合"这两件事,而不是只记住结论。
:::
