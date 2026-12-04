# 实验四 · 五个训练 bug

对应第 12 章。目标不是"知道有这五个 bug"，而是**看到现象就能反推原因**。

## 跑起来

```bash
python lab4-bugs/bugs_numpy.py              # 正常基线
python lab4-bugs/bugs_numpy.py --bug all    # 六种情况一张表
python lab4-bugs/bugs_numpy.py --bug no-zero-grad
python lab4-bugs/bugs_numpy.py --bug no-eval
python lab4-bugs/bugs_numpy.py --bug double-softmax
python lab4-bugs/bugs_numpy.py --bug lr-huge
python lab4-bugs/bugs_numpy.py --bug keep-graph
```

**纯 numpy 实现，不需要装 torch。** 想对照书里的 torch 代码：`python lab4-bugs/train_ok.py`（需 torch）。

## 你会看到

| 情况 | 最终 loss | 测试准确率 | 验证抖动 | 内存峰值 |
|---|---|---|---|---|
| 正常 | 0.238 | 94.2% | 0.7% | — |
| no-zero-grad | 1.442 | 62.8% | 3.7% | — |
| no-eval | 0.329 | 90.6% | 1.3% | — |
| double-softmax | 1.806 | 65.0% | 3.4% | — |
| lr-huge | 2.314 | 10.0% | 0.1% | — |
| keep-graph | 0.238 | 94.2% | 0.7% | 23.3 MB |

注意 `keep-graph` 那一行：**准确率完全正常，只有内存在涨**。这类 bug 最难发现，因为指标看起来毫无问题。

## 验收标准

- 六种情况的现象都能复现
- 只凭现象就能判断是哪个 bug
- 能写出"从现象反推原因"的判断顺序

## 思考题

1. `double-softmax` 为什么不报错？（数学上仍然成立，只是梯度被压得极小）
2. `no-eval` 的准确率只掉了 3.6 个点，但抖动翻倍。哪个信号更早暴露问题？
3. `keep-graph` 在真实训练里，几百步后会怎样？怎么提前发现？
