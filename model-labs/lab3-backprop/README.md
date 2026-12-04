# 实验三 · 手写反向传播

对应第 11、12 章。不用 autograd，两层网络，全部梯度自己推。

## 跑起来

```bash
python lab3-backprop/bp_numpy.py                # 正常训练
python lab3-backprop/bp_numpy.py --gradcheck    # 梯度数值校验
python lab3-backprop/bp_numpy.py --init zero    # 全 0 初始化
python lab3-backprop/bp_numpy.py --lr 10        # 学习率过大
python lab3-backprop/bp_numpy.py --no-max-sub   # 不减去最大值
python lab3-backprop/bp_numpy.py --act sigmoid  # 换激活函数
python lab3-backprop/bp_numpy.py --mnist        # 用 MNIST（需下载）
```

默认用 sklearn 内置的 8×8 手写数字（1797 张），零下载、1 秒跑完。

## 你会看到

- **梯度校验**：有限差分 vs 解析梯度，最大相对误差约 `7.7e-09`。这一步能省掉后面几小时的瞎调。
- **正常训练**：准确率 ~92%，loss 从 2.4 降到 0.02。
- **四个失败模式**：

| 开关 | 现象 | 原因 |
|---|---|---|
| `--init zero` | 停在 10.3% | 对称性：所有隐藏单元学成同一个特征 |
| `--lr 10` | 停在 9.7%，loss 不降 | 一步推到饱和区，梯度消失 |
| `--lr 10 --no-max-sub` | loss 变 NaN | exp 溢出 |
| `--act sigmoid` | 收敛明显变慢 | 梯度最大只有 0.25 |

## 验收标准

- 梯度校验相对误差 < 1e-4
- 正常训练准确率 > 90%
- 四个失败模式都能复现，并能说出机制

> 为什么默认只有 92% 而不是书里说的 95%？因为 digits 只有 1797 张，纯 SGD 单隐层的上限就在这附近。想要 95%+ 用 `--mnist`（6 万张），或把 SGD 换成 Adam。

## 思考题

1. `--init zero` 时，如果只把 `b1` 随机初始化、`W1` 保持全 0，能学起来吗？
2. `--lr 10` 为什么是"卡死"而不是"NaN"？（提示：看 `max_sub` 那一行）
3. 把 `--hidden` 从 128 改成 8，准确率掉多少？这说明什么？
