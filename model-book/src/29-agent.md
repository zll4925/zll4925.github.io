# 第 29 章　Agent:让模型自己动手

<!-- part: 第六部分 · 应用与工程化 -->

RAG 让模型"知道更多",Agent 让模型"能做更多"。区别在于:**RAG 只读,Agent 会写——它会调用工具,改变外部世界。**

这带来了能力,也带来了风险。这一章讲清 Agent 的三种架构、工具调用怎么实现、以及怎么防止它"乱来"。

## 29.1 Agent 的本质:一个循环

Agent 不是新模型,而是一个**循环**:

```text
while 未完成:
    ① 观察当前状态(用户问题 + 历史 + 工具结果)
    ② 思考下一步做什么
    ③ 选择一个动作(调工具 / 回答 / 结束)
    ④ 执行动作,得到结果
    ⑤ 把结果加入历史,回到 ①
```

**和普通 LLM 调用的区别只有一个:多了"工具结果"这个反馈回路。**

```text
普通调用:  问题 → 模型 → 回答        (一次)
Agent:     问题 → 模型 → 工具 → 模型 → 工具 → ... → 回答   (多次)
```

这个循环带来三个新问题:

- **什么时候停?** 无限循环是常见故障;
- **工具怎么选对?** 工具描述不清会选错;
- **出错怎么办?** 工具报错、参数错、结果无意义。

## 29.2 三种架构:从简单到复杂

**① ReAct(推理 + 行动)**

最经典的范式,模型交替输出"思考"和"行动":

```text
问题:北京今天适合跑步吗?

思考:我需要知道北京今天的天气和空气质量。
行动:get_weather("北京")
观察:晴,18℃,微风

思考:天气不错。还需要空气质量。
行动:get_aqi("北京")
观察:AQI 45,优

思考:天气和空气都好,适合跑步。
回答:适合。今天北京晴,18℃,空气质量优(AQI 45)。
```

**优点**:可解释(能看到思考过程),实现简单。
**缺点**:串行,慢;每一步都可能出错。

**② Plan-and-Execute(先规划再执行)**

先让模型列出完整计划,再逐步执行:

```text
计划:
1. 查北京天气
2. 查北京空气质量
3. 综合判断
4. 给出建议

执行:依次完成 1-3,第 4 步用结果生成答案
```

**优点**:全局视野,不会走一步看一步;可以并行执行独立步骤。
**缺点**:计划可能一开始就错,中途发现不对需要重规划。

**③ 多 Agent 协作**

多个角色分工,比如"规划者 + 执行者 + 审查者":

```text
Planner → 拆解任务
   ↓
Executor → 执行每一步
   ↓
Reviewer → 检查结果,不合格打回
   ↓
最终输出
```

**优点**:每个角色 prompt 更专注,质量更高。
**缺点**:**成本是单 Agent 的 3～5 倍**,而且容易互相推诿、陷入死循环。

::: warn
**不要一上来就上多 Agent。** 绝大多数任务用单 Agent + 好工具就能解决。多 Agent 的复杂度、成本、调试难度都是指数级上升的。**先用最简单的方案跑通,不够再升级。**
:::

## 29.3 工具调用:模型怎么"用"工具

工具调用的本质是:**模型输出一个结构化的"调用请求",由你的代码执行,再把结果喂回去。**

**第一步:定义工具**

```python
tools = [
    {
        "type": "function",
        "function": {
            "name": "query_metrics",
            "description": "查询指定服务在指定时间段的监控指标。适用于排查性能问题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "description": "服务名,如 api-gateway"},
                    "metric": {
                        "type": "string",
                        "enum": ["cpu", "memory", "qps", "latency_p99", "error_rate"],
                        "description": "指标类型",
                    },
                    "minutes": {"type": "integer", "description": "回溯多少分钟,默认 30"},
                },
                "required": ["service", "metric"],
            },
        },
    }
]
```

**`description` 是工具调用成功率的决定因素。** 写清"什么时候该用",比写清"参数是什么"更重要。

| 差的描述 | 好的描述 |
|---|---|
| "查询指标" | "查询指定服务在指定时间段的监控指标。**适用于排查性能问题**,不适用于查询配置" |
| "执行命令" | "在**只读**模式下执行 shell 命令,不能修改文件。用于查看日志、进程、磁盘状态" |

**第二步:循环执行**

```python
import json

def run_agent(user_query, tools, tool_impl, max_steps=10):
    messages = [
        {"role": "system", "content": "你是一个运维助手。优先使用工具获取真实数据,不要凭记忆回答。"},
        {"role": "user", "content": user_query},
    ]

    for step in range(max_steps):
        resp = client.chat.completions.create(
            model="qwen2.5-7b-instruct",
            messages=messages,
            tools=tools,
            tool_choice="auto",
        )
        msg = resp.choices[0].message

        # 没有工具调用 → 直接回答,结束
        if not msg.tool_calls:
            return msg.content

        messages.append(msg)

        # 执行每个工具调用
        for tc in msg.tool_calls:
            name = tc.function.name
            args = json.loads(tc.function.arguments)
            try:
                result = tool_impl[name](**args)
                content = json.dumps(result, ensure_ascii=False)
            except Exception as e:
                content = json.dumps({"error": str(e)}, ensure_ascii=False)

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": content,
            })

    return "抱歉,任务步骤过多未能完成。"
```

**注意 `max_steps`**:没有它,模型可能陷入"调工具→结果不对→再调"的死循环。**这是 Agent 最基础的防护。**

**第三步:错误处理**

工具报错时,**不要把异常直接抛给用户**,也不要让模型"猜"发生了什么:

```python
# ❌ 直接把异常信息塞回去
content = f"Error: {e}"

# ✅ 结构化错误,告诉模型该怎么办
content = json.dumps({
    "error": type(e).__name__,
    "message": str(e),
    "hint": "服务名可能拼写错误,请先调用 list_services 获取有效名称",
}, ensure_ascii=False)
```

**那个 `hint` 字段是关键**:它把"错误"变成了"下一步的指引",模型能自我纠正。

## 29.4 工具设计的五条原则

**① 工具要少而精。** 5～10 个工具最好。工具太多,模型选择困难,错误率飙升。

**② 一个工具做一件事。** 不要设计 `do_everything(action="...")`,要拆成 `get_logs`、`restart_service`、`scale_replicas`。

**③ 返回值要精简。** 返回 10 万行日志会撑爆上下文:

```python
def get_logs(service, level="error", limit=50):
    logs = fetch(...)
    return {
        "total": len(logs),
        "returned": min(limit, len(logs)),
        "logs": logs[:limit],          # 截断
        "note": "已截断,如需更多请缩小时间范围",
    }
```

**④ 危险操作要二次确认。** 删除、重启、扩容这类操作,不能让模型直接执行:

```python
def delete_resource(name, confirm_token=None):
    if confirm_token != expected_token:
        return {"status": "need_confirmation",
                "message": f"即将删除 {name},请确认后携带 confirm_token 重试"}
    do_delete(name)
    return {"status": "deleted"}
```

**⑤ 幂等。** 同一个调用重复执行,结果应该一致。否则 Agent 重试会造成重复操作。

## 29.5 记忆:Agent 怎么"记住"

| 类型 | 存什么 | 实现 |
|---|---|---|
| **短期** | 当前对话历史 | messages 列表 |
| **长期** | 用户偏好、历史事实 | 向量库 + 检索 |
| **工作记忆** | 中间结果、计划状态 | 结构化变量 |

**短期记忆的问题:上下文会爆。** 对话 50 轮后,messages 可能有 5 万 token。三种处理:

```python
# ① 滑动窗口:只保留最近 N 轮
messages = messages[-20:]

# ② 摘要:把早期对话压缩成一段摘要
if len(messages) > 30:
    summary = llm("总结以下对话的要点:" + str(messages[:20]))
    messages = [{"role": "system", "content": f"之前对话摘要:{summary}"}] + messages[20:]

# ③ 检索式:把历史存向量库,按需检索
relevant = memory.search(current_query, top_k=3)
```

**实践中最有效的是 ② + ③ 组合**:近期完整保留,远期压缩成摘要,关键事实存向量库。

## 29.6 五个典型故障与防护

| 故障 | 表现 | 防护 |
|---|---|---|
| **无限循环** | 反复调同一个工具 | `max_steps` + 检测重复调用 |
| **工具选错** | 该查日志却去重启 | 优化 description + few-shot 示例 |
| **参数幻觉** | 传了不存在的服务名 | 先调 `list_*` 获取有效值 |
| **忽略工具结果** | 工具说 A,它答 B | prompt 强调"必须基于工具结果" |
| **越权操作** | 删了不该删的 | 权限校验 + 二次确认 |

**检测重复调用的实现:**

```python
seen = set()
for tc in msg.tool_calls:
    key = (tc.function.name, tc.function.arguments)
    if key in seen:
        messages.append({"role": "tool", "tool_call_id": tc.id,
                         "content": '{"error":"duplicate_call","hint":"这个调用已经执行过,请换一种方式或直接回答"}'})
        continue
    seen.add(key)
    ...
```

## 29.7 什么时候不该用 Agent

Agent 很酷,但很多场景用它是过度设计:

| 场景 | 该用什么 |
|---|---|
| 单轮问答 | 普通 LLM 调用 |
| 查知识库 | **RAG**(不需要循环) |
| 固定流程(3 步以内) | **硬编码流程**,不用 Agent |
| 需要多步决策、路径不固定 | Agent |
| 需要调用多个外部系统 | Agent |
| 对延迟敏感(< 1s) | 不用 Agent(每次循环都要一次 LLM 调用) |

**判断标准:如果"下一步做什么"是确定的,就不要用 Agent。** Agent 的价值在于处理"路径不确定"的任务,比如"帮我排查这个故障"——因为排查路径取决于每一步的发现。

::: tip
**一句话记住**:Agent = LLM + 工具 + 循环 + 停止条件。**能力来自工具,风险也来自工具**。给它多大权限,就要配多大防护。
:::

::: do
**做一个只有两个工具的 Agent,并故意让它出错。**

1. 工具一:`list_services()` 返回服务列表;
2. 工具二:`get_metrics(service, metric)` 返回指标,但服务名不存在时报错;
3. 问它:"api-gateway 的 CPU 使用率是多少?"(存在)
4. 再问:"api-gatewya 的 CPU 使用率是多少?"(拼写错误)
5. 观察它是否会先调 `list_services` 自查,还是直接失败。

如果它直接失败,就在错误返回里加 `hint`:"服务名无效,请先调用 list_services"。**这个改动通常能把成功率从 50% 提到 95%。**
:::
