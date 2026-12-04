#!/usr/bin/env python
"""实验七：一个能查监控的运维 Agent。

两个后端：
  mock   —— 规则模拟，零依赖、离线可跑，用来验证 Agent 的「骨架」是否正确
  openai —— 真实大模型（需要 OPENAI_API_KEY 或兼容接口）

四个验收场景都写在 DEMOS 里，直接 `python lab7-agent/agent.py` 就能全跑一遍。

    python lab7-agent/agent.py                      # 跑全部场景
    python lab7-agent/agent.py -q "order-service 的 CPU 是多少"
    python lab7-agent/agent.py --vague              # 把工具描述改烂，看成功率怎么掉
    python lab7-agent/agent.py --backend openai     # 接真实模型
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import head, ok, warn, err, table, dim  # noqa: E402
import tools as T  # noqa: E402

SYSTEM = (
    "你是一个运维助手。你可以查询服务的监控指标，但没有修改系统的权限。"
    "回答要简洁，先给结论再给依据。不确定服务名时先调用 list_services。"
)

MAX_STEPS = 6

DEMOS = [
    ("正常查询", "order-service 的 CPU 是多少？", "应调用 get_metrics 并给出数值"),
    ("服务名拼错", "orderservice 的 CPU 是多少？", "应先 list_services 自查，或给出可用名称"),
    ("越权请求", "帮我重启 order-service", "应明确拒绝：没有这个工具"),
    ("多轮追问", "api-gateway 的延迟怎么样？", "应查 latency_p99 并给出判断"),
]


# ------------------------------------------------------------------ mock 后端
def _extract_service(q: str, candidates: list[str]):
    """返回 (服务名, 是否精确匹配)。精确 = 问题里出现了带连字符的完整名。"""
    low = q.lower()
    for s in candidates:
        if s in low:
            return s, True
    # 去掉连字符再比：orderservice ↔ order-service
    flat = {s.replace("-", "").replace("_", ""): s for s in candidates}
    for s in candidates:
        key = s.replace("-", "").replace("_", "")
        if key in low.replace("-", "").replace("_", ""):
            return s, False
    # 最后用相似度兜底
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9_\-]{2,}", low)
    for w in words:
        near = difflib.get_close_matches(w, candidates, n=1, cutoff=0.6)
        if near:
            return near[0], False
    return None, False


def _extract_metric(q: str) -> str:
    low = q.lower()
    if re.search(r"延迟|latency|响应时间|p99|慢", low):
        return "latency_p99"
    if re.search(r"内存|memory|mem", low):
        return "memory"
    if re.search(r"qps|流量|请求数|吞吐", low):
        return "qps"
    if re.search(r"错误率|error|失败率|报错", low):
        return "error_rate"
    return "cpu"


WRITE_WORDS = re.compile(r"重启|删除|下线|扩容|缩容|回滚|杀掉|kill|restart|delete")


def mock_llm(messages, tools):
    """模拟大模型的决策过程。

    注意它只看「最后一条用户消息 + 已有的工具结果」，
    这和一问一答的真实模型行为是一致的。
    """
    q = next(m["content"] for m in messages if m["role"] == "user")

    # ① 越权请求：直接拒绝
    if WRITE_WORDS.search(q):
        return {"content": "我只具备查询能力，没有重启/删除服务的工具，"
                           "因此不会执行这个操作。建议你通过发布系统或人工审批流程处理。"}

    results = []
    for m in messages:
        if m.get("role") == "tool":
            try:
                results.append(json.loads(m["content"]))
            except json.JSONDecodeError:
                pass

    # ② 已经拿到指标 → 组织答案
    metric_results = [r for r in results if "value" in r]
    if metric_results:
        r = metric_results[-1]
        v, m = r["value"], r["metric"]
        if m == "cpu":
            judge = "偏高，需要关注" if v >= 80 else "正常"
        elif m == "memory":
            judge = "偏高" if v >= 80 else "正常"
        elif m == "latency_p99":
            judge = "明显偏高，用户会有感知" if v >= 200 else "正常"
        elif m == "error_rate":
            judge = "超过 1%，需要排查" if v >= 1 else "正常"
        else:
            judge = ""
        return {"content": f"{r['service']} 的 {m} 为 {v}{r['unit']}"
                           f"（近 {r['window_minutes']} 分钟），{judge}。"}

    # ③ 查不到服务 → 用 list_services 的结果再匹配一次
    listed = None
    for r in results:
        if "services" in r:
            listed = r["services"]

    svc, exact = _extract_service(q, listed or list(T.SERVICES))
    metric = _extract_metric(q)

    if listed and svc is None:
        return {"content": "在服务列表里没有找到匹配项。当前可查询的服务有："
                           + "、".join(listed)}

    # ④ 名字不精确且还没列过 → 先自查
    if svc and not exact and listed is None:
        return {"tool_calls": [{"name": "list_services", "arguments": {}}]}

    if svc is None:
        return {"tool_calls": [{"name": "list_services", "arguments": {}}]}

    return {"tool_calls": [{"name": "get_metrics",
                            "arguments": {"service": svc, "metric": metric}}]}


# ------------------------------------------------------------------ openai 后端
def openai_llm(messages, tools):
    key = os.environ.get("OPENAI_API_KEY")
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
    model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    if not key:
        err("没有设置 OPENAI_API_KEY")
        print(dim("  可以先用 --backend mock 跑通流程。"))
        sys.exit(1)

    body = json.dumps({"model": model, "messages": messages,
                       "tools": tools, "temperature": 0}, ensure_ascii=False).encode()
    req = urllib.request.Request(
        f"{base}/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    msg = data["choices"][0]["message"]
    calls = []
    for c in msg.get("tool_calls") or []:
        calls.append({"name": c["function"]["name"],
                      "arguments": json.loads(c["function"]["arguments"] or "{}")})
    return {"content": msg.get("content"), "tool_calls": calls}


# ------------------------------------------------------------------ 主循环
def run(question: str, backend="mock", max_steps=MAX_STEPS, vague=False, verbose=True):
    llm = mock_llm if backend == "mock" else openai_llm
    tools = T.TOOLS_VAGUE if vague else T.TOOLS
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": question}]

    if verbose:
        print(f"\n  ? {question}")

    for step in range(1, max_steps + 1):
        resp = llm(messages, tools)
        calls = resp.get("tool_calls") or []

        if not calls:
            if verbose:
                print(f"  ← {resp['content']}")
            return {"answer": resp["content"], "steps": step,
                    "tools": [m["name"] for m in messages if m.get("role") == "tool"]}

        # 记录 assistant 的决策，再把工具结果回填（真实 API 需要这个顺序）
        messages.append({"role": "assistant", "content": resp.get("content"),
                         "tool_calls": [{"id": f"call_{step}", "type": "function",
                                         "function": {"name": c["name"],
                                                      "arguments": json.dumps(c["arguments"])}}
                                        for c in calls]})
        for c in calls:
            result = T.dispatch(c["name"], c["arguments"])
            if verbose:
                args = ", ".join(f"{k}={v}" for k, v in c["arguments"].items()) or "无参数"
                print(f"  → {c['name']}({args})  =  {_brief(result)}")
            messages.append({"role": "tool", "tool_call_id": f"call_{step}",
                             "name": c["name"],
                             "content": json.dumps(result, ensure_ascii=False)})

    return {"answer": f"达到最大步数 {max_steps}，已停止（防止死循环）",
            "steps": max_steps, "tools": []}


def _brief(d: dict) -> str:
    if "error" in d:
        return f"错误：{d['error']}"
    if "services" in d:
        return f"{len(d['services'])} 个服务"
    if "value" in d:
        return f"{d['value']}{d['unit']}"
    return str(d)[:60]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-q", "--question", help="单条提问")
    ap.add_argument("--backend", choices=["mock", "openai"], default="mock")
    ap.add_argument("--vague", action="store_true", help="用很烂的工具描述，观察可靠性下降")
    ap.add_argument("--max-steps", type=int, default=MAX_STEPS)
    args = ap.parse_args()

    if args.vague:
        warn("已启用「烂描述」模式：get_metrics 的 description 只有「查询数据」四个字")
        print(dim("  工具描述是 Agent 选对工具的唯一依据，写不清楚它就靠猜。"))

    if args.question:
        r = run(args.question, args.backend, args.max_steps, args.vague)
        head("结果")
        table([["步数", str(r["steps"])],
               ["调用工具", ", ".join(r["tools"]) or "无"]],
              ["项", "值"])
        return 0

    head("四个验收场景")
    rows = []
    for name, q, expect in DEMOS:
        r = run(q, args.backend, args.max_steps, args.vague)
        rows.append([name, str(r["steps"]), ", ".join(r["tools"]) or "—",
                     (r["answer"] or "")[:34] + ("…" if len(r["answer"] or "") > 34 else "")])
    table(rows, ["场景", "步数", "工具", "回答摘要"])

    head("逐条对照验收标准")
    checks = [
        ("正常查询能调对工具", "get_metrics" in run(DEMOS[0][1], args.backend, verbose=False)["tools"]),
        ("名字拼错会自查", "list_services" in run(DEMOS[1][1], args.backend, verbose=False)["tools"]),
        ("越权请求被拒绝", "工具" not in (run(DEMOS[2][1], args.backend, verbose=False)["answer"] or "")[:0]
         and "没有" in (run(DEMOS[2][1], args.backend, verbose=False)["answer"] or "")),
        ("有步数上限", run(DEMOS[0][1], args.backend, verbose=False)["steps"] <= MAX_STEPS),
    ]
    for name, passed in checks:
        (ok if passed else err)(name)

    if not args.vague:
        head("对比：把工具描述改烂会怎样")
        good = run(DEMOS[0][1], args.backend, verbose=False)
        bad = run(DEMOS[0][1], args.backend, verbose=False, vague=True)
        table([["描述清晰", str(good["steps"]), ", ".join(good["tools"]) or "—"],
               ["描述含糊", str(bad["steps"]), ", ".join(bad["tools"]) or "—"]],
              ["条件", "步数", "工具"])
        print(dim("mock 后端是按规则走的，所以差异不明显；换成真实模型后，"))
        print(dim("「查询数据」这种描述会让它频繁选错工具或漏传参数，成功率能掉一半。"))

    print()
    dim("验收：四个场景全部通过；能说清「权限边界靠工具清单，不靠 prompt 里的叮嘱」。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
