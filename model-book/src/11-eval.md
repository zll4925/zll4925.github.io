# 第 11 章　评估与调参:别被自己的指标骗了

<!-- part: 第三部分 · 经典机器学习 -->

这是全书最重要的一章之一。因为**模型开发中最常见的失败,不是模型不够好,而是你以为它很好。**

离线 AUC 0.95,上线效果一塌糊涂——这种事每周都在发生。这一章讲清:指标该怎么选、评估该怎么设计、以及怎么通过错误分析找到真正的提升点。

## 11.1 混淆矩阵:一切分类指标的母亲

所有分类指标都从这四个数推出来:

|  | 预测正 | 预测负 |
|---|---|---|
| **实际正** | TP(真正例) | FN(假负例,漏报) |
| **实际负** | FP(假正例,误报) | TN(真负例) |

```python
from sklearn.metrics import confusion_matrix, classification_report
print(confusion_matrix(y_true, y_pred))
print(classification_report(y_true, y_pred, digits=4))
```

四个派生指标,含义完全不同:

```text
精确率 Precision = TP / (TP + FP)     预测为正的里面,真的有多少
召回率 Recall    = TP / (TP + FN)     真的正的里面,找到了多少
特异度 Specificity = TN / (TN + FP)   真的负的里面,排除了多少
准确率 Accuracy  = (TP + TN) / 全部    整体对了多少(不平衡时无用)
```

**精确率和召回率是一对矛盾。** 想把所有正例都找出来(高召回),就得放宽标准,必然混进更多误报(低精确)。反之亦然。

所以真正该问的问题是:**在这个业务里,漏报和误报哪个更贵?**

| 场景 | 更贵的是 | 优化方向 |
|---|---|---|
| 癌症筛查 | 漏报(病人被放过) | 高召回,容忍误报 |
| 垃圾邮件拦截 | 误报(正常邮件被拦) | 高精确,容忍漏报 |
| 欺诈检测 | 都贵,但漏报更贵 | 高召回 + 人工复核 |
| 推荐系统 | 误报(推了不相关的) | 高精确 |

## 11.2 AUC 是什么,以及它骗人的三种方式

**AUC(ROC 曲线下面积)** 的含义是:**随机取一个正样本和一个负样本,模型给正样本打分更高的概率。**

它的好处是与阈值无关、对类别不平衡不敏感。所以它是"模型排序能力"的标准度量。

```python
from sklearn.metrics import roc_auc_score, roc_curve
auc = roc_auc_score(y_true, y_score)
fpr, tpr, thr = roc_curve(y_true, y_score)
```

**但 AUC 会骗人,有三种典型情况:**

**① 不平衡时过于乐观。** 正样本 1%、负样本 99% 时,AUC 0.9 可能意味着"在 100 个预测为正的样本里,只有 3 个是真的"。因为 AUC 只看排序,不看绝对水平。

这时该看 **PR-AUC(精确率-召回率曲线下面积)**,它对少数类更敏感:

```python
from sklearn.metrics import average_precision_score
pr_auc = average_precision_score(y_true, y_score)
```

**② 业务只关心某一段。** 比如风控只拦截分数最高的 1%,那全体的 AUC 意义不大,应该看"Top 1% 里的精确率"。

```python
k = int(len(y_score) * 0.01)
top_idx = np.argsort(y_score)[::-1][:k]
precision_at_k = y_true[top_idx].mean()
```

**③ 概率不可信。** AUC 只看排序,模型可以把所有概率压到 0.01～0.02 之间,排序仍然正确,AUC 依然很高,但概率完全没法用来算期望损失。

| 指标 | 关心什么 | 什么时候用 |
|---|---|---|
| **AUC** | 整体排序能力 | 模型对比、基线 |
| **PR-AUC** | 少数类的识别 | 极不平衡数据 |
| **Precision@K** | 头部精度 | 推荐、风控(只处理 top K) |
| **KS** | 正负分布的最大分离度 | 风控评分卡 |
| **LogLoss** | 概率的准确性 | 需要概率做决策时 |
| **Brier Score** | 概率的校准 | 同上 |

::: warn
**只看 AUC 选模型,是工业界最常见的错误之一。** 两个模型 AUC 差 0.002,但在业务阈值处的精确率可能差 10 个点。**永远要在"业务实际使用的阈值"上比较模型。**
:::

## 11.3 概率校准:模型说 0.9,到底有多可信

一个校准良好的模型,满足:

```text
在所有预测为 0.9 的样本中,实际正例比例 ≈ 90%
```

但很多模型不满足。树模型(尤其是随机森林)倾向于把概率推向 0 和 1(过度自信);SVM 输出的根本不是概率;深度网络通常过度自信。

**检查方法:可靠性曲线(Reliability Diagram)**

```python
from sklearn.calibration import calibration_curve
import matplotlib.pyplot as plt

for name, score in [("RF", rf_score), ("LR", lr_score)]:
    prob_true, prob_pred = calibration_curve(y_true, score, n_bins=10)
    plt.plot(prob_pred, prob_true, marker="o", label=name)

plt.plot([0, 1], [0, 1], "k--", label="完美校准")
plt.xlabel("预测概率"); plt.ylabel("实际正例比例"); plt.legend()
```

曲线在对角线下方 = 过度自信(说 0.9 实际只有 0.7);在上方 = 过度保守。

**修正方法:**

```python
from sklearn.calibration import CalibratedClassifierCV

# 方法一:Platt Scaling(假设 sigmoid 形状),适合小样本
cal = CalibratedClassifierCV(base_model, method="sigmoid", cv=5)

# 方法二:Isotonic Regression(非参数,更灵活),适合大样本
cal = CalibratedClassifierCV(base_model, method="isotonic", cv=5)
```

**注意:校准必须在独立的验证集上做**,不能和训练集混。而且校准后 AUC 不变(因为排序没变),变的是概率值。

**什么时候必须校准?** 当业务要用概率做决策时——比如"期望损失 = P(违约) × 金额",概率不准,期望损失就不准,定价就会错。

## 11.4 回归指标:MAE、RMSE、MAPE 各管什么

| 指标 | 公式 | 特点 | 适用 |
|---|---|---|---|
| **MAE** | mean(\|y-ŷ\|) | 与 y 同单位,对离群点鲁棒 | 解释性好,首选 |
| **RMSE** | √mean((y-ŷ)²) | 惩罚大误差 | 大误差代价高时 |
| **MAPE** | mean(\|y-ŷ\|/y) | 相对误差,无量纲 | 跨量级比较 |
| **R²** | 1 - SS_res/SS_tot | 解释了多少方差 | 整体拟合度 |

```python
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
import numpy as np

mae  = mean_absolute_error(y, p)
rmse = np.sqrt(mean_squared_error(y, p))
mape = np.mean(np.abs((y - p) / np.where(y == 0, 1, y)))
r2   = r2_score(y, p)
```

**MAPE 有个致命缺陷:y 接近 0 时爆炸。** 所以它只适合"所有 y 都明显大于 0"的场景(比如销量、价格)。如果 y 可能为 0,用 **sMAPE** 或 **WAPE**:

```text
WAPE = Σ|y - ŷ| / Σ|y|      # 加权绝对百分比误差,分母是总和,不会被单个小值炸掉
```

**R² 也有陷阱**:它不是"准确率"。R²=0.3 意味着模型解释了 30% 的方差,在有噪声的真实数据里,这可能是很好的结果。而且 R² 可以是负数(模型比"直接预测均值"还差)。

## 11.5 交叉验证:五个必须注意的细节

```python
from sklearn.model_selection import cross_val_score, StratifiedKFold

cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
scores = cross_val_score(model, X, y, cv=cv, scoring="roc_auc", n_jobs=-1)
print(f"{scores.mean():.4f} ± {scores.std():.4f}")
```

**细节一:报告标准差,不只报均值。** `0.85 ± 0.03` 和 `0.85 ± 0.001` 是两回事。前者说明模型不稳定,换个数据可能掉到 0.80。

**细节二:预处理必须放进 Pipeline。** 否则标准化、特征选择会在全量数据上 fit,造成泄漏:

```python
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression

pipe = Pipeline([
    ("sc", StandardScaler()),
    ("clf", LogisticRegression(max_iter=1000)),
])
scores = cross_val_score(pipe, X, y, cv=cv, scoring="roc_auc")
```

**细节三:时序数据用 `TimeSeriesSplit`,不要用 `KFold`。**

**细节四:分组数据用 `GroupKFold`,防止同一实体跨折。**

**细节五:嵌套交叉验证。** 如果你既要用 CV 调参,又要用 CV 报告性能,必须用嵌套——外层评估,内层调参。否则报告的指标会偏乐观。

```python
from sklearn.model_selection import GridSearchCV, cross_val_score

inner = GridSearchCV(model, param_grid, cv=3, scoring="roc_auc")
outer_scores = cross_val_score(inner, X, y, cv=5, scoring="roc_auc")
```

## 11.6 错误分析:提升效果最有效的办法

**这一步比调参重要十倍,但 90% 的人不做。**

错误分析就是:把模型预测错的样本一条条看过去,找出规律。

```python
# 找出错得最离谱的样本
err = Xte.copy()
err["y_true"] = yte
err["y_pred"] = model.predict(Xte)
err["score"] = model.predict_proba(Xte)[:, 1]
err["loss"] = (err["y_true"] - err["score"]).abs()

worst = err.sort_values("loss", ascending=False).head(50)
```

然后按维度分组统计错误率:

```python
# 按类别看
print(err.groupby("city")["is_error"].mean().sort_values(ascending=False))

# 按数值分箱看
err["amount_bin"] = pd.qcut(err["amount"], 5, duplicates="drop")
print(err.groupby("amount_bin")["is_error"].agg(["mean", "count"]))
```

**常见的发现:**

| 现象 | 含义 | 动作 |
|---|---|---|
| 某个类别错误率是其他的 3 倍 | 该类样本少或标注有问题 | 补数据 / 查标注 |
| 长尾(极端值)错误率高 | 模型没见过这类 | 加特征 / 分箱建模 |
| 某时间段错误率高 | 概念漂移或数据问题 | 查该时段 |
| 高置信度但错了 | 校准问题或系统性偏差 | 校准 / 查特征 |
| 错误集中在少数用户 | 该用户行为特殊 | 加用户特征 / 单独处理 |

**错误分析的正确姿势:一次只看 20～30 条,做笔记,归类。** 看完 100 条,你通常能总结出 3～5 类系统性问题,每一类都对应一个明确的改进方向。

::: tip
**一句话记住**:调参是在"已有的框里挤水分",错误分析是"换一个更大的框"。**先做错误分析,再调参。**
:::

## 11.7 调参:三种方法,从笨到聪明

**① 网格搜索(Grid Search)**

```python
from sklearn.model_selection import GridSearchCV
param_grid = {"clf__C": [0.01, 0.1, 1, 10], "clf__penalty": ["l1", "l2"]}
gs = GridSearchCV(pipe, param_grid, cv=5, scoring="roc_auc", n_jobs=-1)
```

穷举所有组合。参数多时组合爆炸(5 个参数 × 5 个值 = 3125 次训练)。

**② 随机搜索(Random Search)**

```python
from sklearn.model_selection import RandomizedSearchCV
rs = RandomizedSearchCV(pipe, param_dist, n_iter=60, cv=5, scoring="roc_auc")
```

在分布中随机采样 60 组。**研究表明,随机搜索在相同预算下通常优于网格搜索**,因为大多数超参数只有少数几个真正重要,随机采样能更广地覆盖重要维度。

**③ 贝叶斯优化(Bayesian Optimization)**

用已试过的点建模"参数→性能"的关系,智能选择下一个点:

```python
import optuna

def objective(trial):
    params = {
        "num_leaves": trial.suggest_int("num_leaves", 15, 255),
        "learning_rate": trial.suggest_float("learning_rate", 1e-3, 0.3, log=True),
        "min_data_in_leaf": trial.suggest_int("min_data_in_leaf", 10, 200),
        "feature_fraction": trial.suggest_float("feature_fraction", 0.5, 1.0),
    }
    model = lgb.train({**params, "objective": "binary", "verbose": -1},
                      lgb.Dataset(Xtr, ytr), num_boost_round=500)
    return roc_auc_score(yva, model.predict(Xva))

study = optuna.create_study(direction="maximize")
study.optimize(objective, n_trials=100)
print(study.best_params)
```

**贝叶斯优化通常比随机搜索少用 30%～50% 的试验次数达到同样效果。** 但它有随机性,结果不可完全复现,要固定 `sampler` 的 seed。

| 方法 | 试验次数 | 适合 |
|---|---|---|
| 网格 | 全组合 | 参数 ≤ 3 个,取值少 |
| 随机 | 人为设定 | 参数多,预算有限 |
| 贝叶斯 | 人为设定 | 单次训练慢,预算紧 |

## 11.8 一份可用的评估报告模板

模型交付时,报告里必须有这些内容。缺一项,别人就无法判断它能不能上线:

```text
1. 数据
   - 样本量、时间范围、正负比
   - 切分方式(时间/随机/分组),切分点
   - 已知的数据问题

2. 指标
   - 主指标 + 95% 置信区间(交叉验证的 mean ± std)
   - 业务阈值下的精确率/召回率
   - 分群指标(按城市、按新老用户、按金额分箱)
   - 校准曲线(如果需要概率)

3. 对比
   - 与基线(规则/旧模型)的对比
   - 提升幅度是否超过噪声(用统计检验)

4. 错误分析
   - Top 3 类系统性错误
   - 每类的占比和可能原因

5. 限制
   - 不适用的场景
   - 已知会失效的条件(比如某类用户、某个时间段)

6. 上线建议
   - 推荐阈值及依据
   - 灰度比例与观察指标
   - 回滚条件
```

**第 5 项"限制"是最能体现专业度的一节。** 一个敢说"这个模型在 X 情况下不可靠"的人,比一个说"我的模型 AUC 0.95"的人可信得多。

::: do
**做一次完整的错误分析,不要调参。**

1. 训练一个基线模型(逻辑回归或 LightGBM 都行);
2. 在验证集上找出预测错的样本;
3. 按至少三个维度分组统计错误率(类别、数值分箱、时间);
4. 逐条阅读 30 条错得最离谱的样本,写下你的观察;
5. 总结出 3 条"这个模型系统性地在什么地方失败"。

第 5 步的结论,通常比调参能带来更多提升。做完再回来对比:你是先调参还是先看错误?大多数人做反了。
:::
