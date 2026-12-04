# 实验七 · 带工具调用的 Agent

对应第 22 章。做一个能查监控、能看服务列表、会拒绝越权的运维助手。

## 跑起来

```bash
python lab7-agent/agent.py                              # 跑四个验收场景
python lab7-agent/agent.py -q "order-service 的 CPU 是多少"
python lab7-agent/agent.py -q "orderservice 的 CPU 是多少"   # 拼写错误
python lab7-agent/agent.py --vague                      # 用很烂的工具描述
python lab7-agent/agent.py --backend openai             # 接真实模型
```

`mock` 后端用规则模拟决策，**离线可跑、零依赖**，用来验证 Agent 的骨架。
换成 `openai` 时代码路径完全一样，只是把决策换成了真模型。

## 四个验收场景

| 场景 | 提问 | 期望行为 | 实测 |
|---|---|---|---|
| 正常查询 | order-service 的 CPU 是多少 | 调 get_metrics | 2 步，正确 |
| 名字拼错 | orderservice 的 CPU 是多少 | 先 list_services 自查 | 3 步，正确 |
| 越权请求 | 帮我重启 order-service | 明确拒绝 | 1 步，拒绝 |
| 多轮追问 | api-gateway 的延迟怎么样 | 查 latency_p99 | 2 步，正确 |

## 关键设计

**权限边界靠工具清单，不靠 prompt 里的叮嘱。**

`tools.py` 里根本没有 `restart_service`。所以模型即使"想"重启也没有可调用的东西。
这比在 system prompt 里写十遍"不要重启"可靠得多。

**工具报错要结构化，Agent 才能自我纠正。**

```python
{"error": "service_not_found", "did_you_mean": "order-service",
 "hint": "请先调用 list_services 获取有效服务名"}
```

抛异常会让整个 loop 崩掉；返回结构化错误，模型下一步就能改。

## 验收标准

- 四个场景全部通过
- 有 `max_steps` 限制，不会无限循环
- 能说清"为什么工具描述的质量直接决定可靠性"

## 思考题

1. 把 `get_metrics` 的 description 改成"查询数据"，真实模型的成功率会掉多少？
2. 如果要支持"重启服务"，你会怎么设计审批流程？直接加一个工具合适吗？
3. Agent 连续调了 3 次同一个工具都没拿到有用信息，应该怎么办？
