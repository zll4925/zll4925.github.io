# 两个通用工具

不属于八个实验，但每次上线都会用到。

## eval_report.py · 模型评测报告

```bash
python scripts/eval_report.py --model lab8-serving/artifacts/model.pkl --data my_test.csv --target churn
```

输出一页能交给 leader 的评测结论：

- AUC / PR-AUC（不平衡数据只看 AUC 会高估）
- KS 统计量（风控常用）
- 概率校准（预测 0.3 的样本里，实际正例比例是不是 30%）
- 阈值扫描表（不同阈值下的精确率、召回率、通过率）

**为什么需要校准**：模型说"这个用户 80% 会流失"，如果实际只有 40%，那这个分数就不能直接拿去做业务决策（比如发多大额度的挽留券）。

## drift_check.py · 数据漂移检测

```bash
python scripts/drift_check.py --ref train.csv --cur today.csv
python scripts/drift_check.py --ref train.csv --cur today.csv --threshold 0.2
```

对每个特征算 PSI（Population Stability Index）：

| PSI | 判断 | 动作 |
|---|---|---|
| < 0.1 | 稳定 | 无需处理 |
| 0.1 ~ 0.25 | 有变化 | 观察，检查上游数据源 |
| > 0.25 | 显著漂移 | 排查原因，考虑重训 |

同时输出均值/分位数变化，方便判断是"整体平移"还是"长尾变厚"。

**注意**：PSI 只能发现输入分布变了，不能告诉你模型效果有没有下降。真正的效果监控需要拿到标签后的回算。
