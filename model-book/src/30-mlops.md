# 第 30 章　MLOps:让模型可复现、可追溯

<!-- part: 第六部分 · 应用与工程化 -->

模型开发有个著名的困境:**"我本地跑出来是 0.87,你那边怎么只有 0.82?"**

这不是能力问题,是工程问题。MLOps 解决的就是这类问题:让每一次实验都能复现,让每一个上线的模型都能追溯。

## 30.1 为什么 ML 比传统软件难管

| 维度 | 传统软件 | 机器学习 |
|---|---|---|
| 确定性 | 同样输入→同样输出 | 随机性无处不在 |
| 产物 | 代码 | 代码 + 数据 + 模型权重 |
| 测试 | 单元测试 | 没有"正确答案",只有统计指标 |
| 变更 | 代码变更 | 代码、数据、超参都可能变 |
| 退化 | 不会自己变坏 | **会随时间衰减** |

**最核心的区别是最后一行**:一个不动的模型,效果会自己变差。这让"部署完就结束"的思路完全失效。

## 30.2 三根支柱:实验管理、模型注册、流水线

```text
① 实验管理(Experiment Tracking)
   记录每一次训练:参数、指标、数据版本、代码版本
        ↓
② 模型注册(Model Registry)
   管理模型版本:谁产的、什么时候、指标多少、能不能上线
        ↓
③ 流水线(Pipeline)
   自动化:数据校验 → 训练 → 评估 → 部署
```

## 30.3 实验管理:MLflow 的最小用法

MLflow 是使用最广的开源方案。核心就四个概念:

| 概念 | 含义 |
|---|---|
| **Experiment** | 一个项目/一个任务 |
| **Run** | 一次训练 |
| **Param** | 超参数 |
| **Metric** | 指标(可以随 step 变化) |

```python
import mlflow

mlflow.set_tracking_uri("http://localhost:5000")
mlflow.set_experiment("churn-prediction")

with mlflow.start_run(run_name="lgbm-v3"):
    # 记录参数
    mlflow.log_params({
        "model": "lightgbm",
        "num_leaves": 63,
        "lr": 0.05,
        "n_estimators": 800,
        "seed": 42,
    })

    model = train(...)

    # 记录指标
    mlflow.log_metrics({"auc": 0.874, "f1": 0.71, "precision": 0.68})
    for epoch, loss in enumerate(history):
        mlflow.log_metric("train_loss", loss, step=epoch)

    # 记录产物
    mlflow.log_artifact("feature_importance.png")
    mlflow.sklearn.log_model(model, "model")

    # 记录数据版本(关键!)
    mlflow.log_param("data_version", "a3f9c2e1")
    mlflow.log_param("git_commit", get_git_commit())
```

**必须记录的六项,缺一项就无法复现:**

| 项目 | 为什么必须 |
|---|---|
| 超参数 | 最基础 |
| 随机种子 | 不记就没法复现 |
| 数据版本/哈希 | 数据变了,结果必然不同 |
| 代码 commit | 代码变了,逻辑就变了 |
| 环境(pip freeze) | 库版本不同,结果可能不同 |
| 指标 | 判断好坏 |

**"环境"这一项最容易被忽略。** 同一个 `torch` 版本号,不同 CUDA 版本、不同 CPU 指令集,浮点结果都可能不同。

## 30.4 模型注册:从"文件"到"资产"

训练产出的 `.pkl` / `.pt` 文件不是资产,只是文件。**注册之后才是资产**——它有版本、有血缘、有状态。

```python
import mlflow

client = mlflow.tracking.MlflowClient()

# 注册模型
result = mlflow.register_model(
    model_uri="runs:/<run_id>/model",
    name="churn-predictor",
)

# 打标签
client.set_model_version_tag("churn-predictor", result.version, "stage", "staging")
client.set_model_version_tag("churn-predictor", result.version, "owner", "data-team")

# 推进到生产(需要审批)
client.transition_model_version_stage(
    name="churn-predictor",
    version=result.version,
    stage="Production",
    archive_existing_versions=True,
)
```

**模型版本应该包含的信息:**

```text
name:        churn-predictor
version:     17
stage:       Production
metrics:     auc=0.874, f1=0.71
data:        churn_v3, hash=a3f9c2e1, 时间范围 2025-01~2026-10
code:        git commit 7f3a2b1
created:     2026-11-28 14:32
created_by:  zhangsan
description: "修复了 last_login 字段的时区问题,auc +0.012"
```

**`description` 那一行最有价值**——它告诉你"这一版为什么比上一版好"。半年后你会需要它。

## 30.5 数据版本化:最容易被跳过的一环

第 4 章提过 DVC,这里给出完整流程:

```bash
$ dvc init
$ dvc add data/train.parquet
$ git add data/train.parquet.dvc data/.gitignore
$ git commit -m "data: add 2026Q4 samples"
$ dvc push                    # 推到远端存储(S3/OSS/本地)
```

**`.dvc` 文件里存的是哈希**,指向真正的数据。所以 `git checkout` 到任何 commit,`dvc checkout` 就能还原当时的数据。

```yaml
# data/train.parquet.dvc
outs:
- md5: a3f9c2e1b7d4f8a9c0e1d2b3a4f5e6d7
  size: 128450
  path: train.parquet
```

**没有数据版本会发生什么?**

```text
线上模型效果下降 → 想回滚到上一版
→ 找到上一版的模型文件 → 能加载
→ 但不知道它用的哪份数据 → 无法重训、无法对比
→ 只能猜
```

## 30.6 流水线:把步骤串起来

一条完整的 ML 流水线有六个阶段:

```text
① 数据校验  → ② 数据准备 → ③ 训练 → ④ 评估 → ⑤ 注册 → ⑥ 部署
   失败就停      生成特征      产出模型   过门槛     打版本    灰度
```

**① 数据校验是最重要但最常被跳过的一步。** 它的作用是"在训练之前发现数据有问题":

```python
import great_expectations as gx

# 定义期望
expectations = [
    {"col": "amount", "type": "not_null", "threshold": 0.99},
    {"col": "amount", "type": "between", "min": 0, "max": 1e6},
    {"col": "label", "type": "in_set", "values": [0, 1]},
    {"col": "user_id", "type": "unique"},
]

def validate(df):
    failures = []
    for e in expectations:
        col = e["col"]
        if e["type"] == "not_null":
            rate = df[col].notna().mean()
            if rate < e["threshold"]:
                failures.append(f"{col} 缺失率过高: {1-rate:.2%}")
        elif e["type"] == "between":
            bad = (~df[col].between(e["min"], e["max"])).sum()
            if bad > 0:
                failures.append(f"{col} 有 {bad} 个值越界")
        elif e["type"] == "unique":
            if not df[col].is_unique:
                failures.append(f"{col} 不唯一")
    return failures
```

**流水线里 `if failures: raise` 这一行,能挡掉 80% 的"训练出一个垃圾模型"的事故。**

**④ 评估门禁**:指标不达标就不许注册:

```python
GATES = {"auc": 0.85, "f1": 0.68, "latency_p99_ms": 100}

def check_gates(metrics):
    failed = [k for k, v in GATES.items() if metrics.get(k, 0) < v]
    if failed:
        raise ValueError(f"未通过门禁: {failed}")
```

## 30.7 CI/CD for ML:和普通 CI/CD 的差别

| | 普通 CI/CD | ML CI/CD |
|---|---|---|
| 触发 | 代码变更 | 代码变更 **+ 数据变更 + 定时** |
| 测试 | 单元测试 | 单元测试 + **数据测试 + 模型测试** |
| 产物 | 镜像 | 镜像 **+ 模型 + 特征定义** |
| 验证 | 测试通过 | 测试通过 **+ 指标达标** |
| 部署 | 蓝绿/灰度 | 同上 **+ 影子流量对比** |

**"模型测试"测什么?**

```python
def test_model(model, X_test, y_test):
    # 1) 性能不退化
    assert roc_auc_score(y_test, model.predict_proba(X_test)[:, 1]) > 0.85

    # 2) 分群公平性:不同群体的误差不能差太多
    for group in ["new_user", "old_user"]:
        mask = X_test["segment"] == group
        auc = roc_auc_score(y_test[mask], model.predict_proba(X_test[mask])[:, 1])
        assert auc > 0.80, f"{group} 组效果过差"

    # 3) 鲁棒性:输入加噪声,输出不应剧变
    noisy = X_test + np.random.normal(0, 0.01, X_test.shape)
    diff = np.abs(model.predict_proba(noisy)[:, 1] -
                  model.predict_proba(X_test)[:, 1]).mean()
    assert diff < 0.05, "模型对噪声过于敏感"

    # 4) 输出范围合理
    p = model.predict_proba(X_test)[:, 1]
    assert p.min() >= 0 and p.max() <= 1
```

**第 2 项"分群公平性"在金融、招聘、医疗领域是合规要求**,必须做。

## 30.8 一个可落地的最小 MLOps 栈

不需要一上来就上全套。按规模选:

| 规模 | 方案 | 成本 |
|---|---|---|
| **个人/小团队** | MLflow(本地) + DVC + GitHub Actions | 免费 |
| **中型团队** | MLflow(服务端) + DVC + GitLab CI + Docker | 低 |
| **大型** | Kubeflow / SageMaker / 自建平台 | 高 |

**最小可用组合(推荐起步):**

```text
实验管理:  MLflow(单机 Docker 就能跑)
数据版本:  DVC + 对象存储
代码版本:  Git
流水线:    GitHub Actions / GitLab CI
模型服务:  FastAPI + Docker(或 vLLM)
监控:      Prometheus + Grafana
```

**这套组合的搭建成本大约 2 人日,但能省掉后面无数次的"这个模型是怎么来的"。**

::: tip
**一句话记住**:MLOps 的目标不是"用最新工具",而是**让任何一个模型都能回答三个问题:用什么数据、什么代码、什么参数训出来的?** 答不出来,就是没做好。
:::

::: do
**给你现有的训练脚本加上最小可用的实验追踪。**

1. 本地起一个 MLflow:`mlflow server --host 0.0.0.0 --port 5000`;
2. 在训练脚本里加 `mlflow.start_run()`,记录:超参、指标、数据哈希、git commit;
3. 跑三次不同的超参,在 MLflow UI 里对比;
4. 把最好的一次注册成模型,打上 `stage=staging` 标签;
5. 尝试"只看 MLflow 记录,复现这次训练"。

第 5 步会暴露你漏记了什么。**大多数人第一次做,都会发现忘了记随机种子或库版本。**
:::

::: note
**本章讲的是"一次训练怎么被记录和复现",第 42 章讲"一百次迭代怎么不互相踩脚"。**

前者的核心是实验追踪,后者的核心是**版本化五件套**(代码、Prompt、模型、数据、配置)和灰度验证。如果你已经在用 MLflow,第 42.2 节会告诉你还差哪几样没管。
:::
