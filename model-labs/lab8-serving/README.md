# 实验八 · 部署、压测与灰度

对应第 24 章。把模型包成服务，压测，再演练一次回滚。

## 跑起来

```bash
# 1) 训练并落盘（含 metadata）
python lab8-serving/train_and_dump.py

# 2) 起服务
cd lab8-serving && uvicorn app:app --host 127.0.0.1 --port 8000

# 3) 验证端点
curl -s localhost:8000/healthz
curl -s localhost:8000/readyz
curl -s localhost:8000/predict -H "Content-Type: application/json" \
  -d '{"features":[35.7,42.2,59.06,1.0,14.0]}'

# 4) 压测
python lab8-serving/loadtest.py --url http://127.0.0.1:8000/predict -n 2000 -c 20

# 5) 容器化
docker build -t churn-svc:0.1 lab8-serving/
docker run -p 8000:8000 churn-svc:0.1
```

## 实测参考（Windows 笔记本，单进程）

| 并发 | QPS | P50 | P99 |
|---|---|---|---|
| 1 | 312 | 3.0 ms | 4.6 ms |
| 5 | 377 | 12.9 ms | 22.6 ms |
| 50 | 349 | 135.5 ms | 345.4 ms |

**这就是排队饱和的样本**：并发从 1 加到 50，QPS 卡在 370 不动，延迟涨了 45 倍。
再加并发只会让用户等更久，不会提高吞吐。

## 三个容易做错的点

1. **`/healthz` 和 `/readyz` 必须分开**。存活探针只回答"进程还在吗"，就绪探针回答"能接流量吗"。模型没加载好时，`/readyz` 返 503 但 `/healthz` 仍 200——这样编排系统不会反复重启一个正在加载的容器。
2. **输入校验在入口做**。NaN 和 inf 流进模型会得到 NaN 分数，而且很难追查。现在直接返回 400 并指出是第几个特征。
3. **模型加载失败不能让进程崩**。否则容器反复重启，日志里全是重启记录，真正的原因被淹没。

## 验收标准

- 压测 QPS > 200，P99 < 100ms（单机；Windows 上单进程 370 左右是正常的）
- 模型加载失败时 `/readyz` 503、`/healthz` 200
- 能解释 P99/P50 的比值意味着什么

## 回滚演练

```bash
# 把 metadata.json 的 version 改成 v2，同时故意把 threshold 改错
# 重新 /admin/reload，观察到预测结果异常
# 再改回 v1 重新加载
curl -X POST localhost:8000/admin/reload
```

## 思考题

1. 为什么压测时要用 127.0.0.1 而不是 localhost？（提示：IPv6 回退，每次多 2 秒）
2. `--workers 2` 改成 4，QPS 会翻倍吗？在什么情况下不会？
3. 如果 P99 是 P50 的 30 倍，你会先查什么？
