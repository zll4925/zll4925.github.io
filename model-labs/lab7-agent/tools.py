"""实验七 · 工具定义与实现。

这里最值得看的不是代码，而是每个工具的 description：
Agent 能不能选对工具，几乎完全取决于这段文字写得够不够清楚。
"""
from __future__ import annotations

import difflib

# 模拟的监控数据。真实场景这里换成 Prometheus / CMDB 的查询
SERVICES = {
    "api-gateway": {"cpu": 45, "memory": 62, "qps": 1200, "latency_p99": 85, "error_rate": 0.2},
    "order-service": {"cpu": 88, "memory": 71, "qps": 340, "latency_p99": 420, "error_rate": 3.1},
    "user-service": {"cpu": 31, "memory": 48, "qps": 890, "latency_p99": 62, "error_rate": 0.05},
    "payment-service": {"cpu": 52, "memory": 66, "qps": 210, "latency_p99": 150, "error_rate": 0.8},
}

METRICS = ["cpu", "memory", "qps", "latency_p99", "error_rate"]


# ------------------------------------------------------------------ 工具实现
def list_services() -> dict:
    return {"services": list(SERVICES)}


def get_metrics(service: str, metric: str, minutes: int = 30) -> dict:
    """查指标。故意在服务名不存在时返回结构化错误 + hint，
    而不是抛异常——因为 Agent 需要能读懂错误并自我纠正。
    """
    if service not in SERVICES:
        near = difflib.get_close_matches(service, list(SERVICES), n=1, cutoff=0.5)
        return {
            "error": "service_not_found",
            "message": f"服务 {service} 不存在",
            "did_you_mean": near[0] if near else None,
            "hint": "请先调用 list_services 获取有效服务名",
        }
    if metric not in METRICS:
        return {"error": "invalid_metric", "message": f"指标 {metric} 不支持",
                "allowed": METRICS}
    return {"service": service, "metric": metric,
            "value": SERVICES[service][metric], "unit": _unit(metric),
            "window_minutes": minutes}


def _unit(metric: str) -> str:
    return {"cpu": "%", "memory": "%", "qps": "req/s",
            "latency_p99": "ms", "error_rate": "%"}.get(metric, "")


# 注意：没有 restart_service / delete_pod 这类写操作工具。
# 这是故意的——Agent 的权限边界由「提供哪些工具」决定，而不是靠 prompt 里写"不要重启"。

# ------------------------------------------------------------------ 工具描述
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_services",
            "description": "列出所有可查询的服务名称。当你不确定服务名、或用户给的名字查不到时，"
                           "先调用这个工具获取准确名称。不需要任何参数。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_metrics",
            "description": "查询指定服务在过去 N 分钟的监控指标，用于排查性能问题。"
                           "返回单个指标的值。如果用户问多个指标，需要多次调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "description": "服务名，必须是 list_services 返回的名称之一"},
                    "metric": {"type": "string", "enum": METRICS,
                               "description": "要查的指标。cpu=CPU使用率, memory=内存使用率, "
                                              "qps=每秒请求数, latency_p99=P99延迟(ms), error_rate=错误率(%)"},
                    "minutes": {"type": "integer", "description": "回溯分钟数，默认 30"},
                },
                "required": ["service", "metric"],
            },
        },
    },
]

# 坏描述：用来演示「工具描述的质量直接决定 Agent 的可靠性」
TOOLS_VAGUE = [
    TOOLS[0],
    {
        "type": "function",
        "function": {
            "name": "get_metrics",
            "description": "查询数据",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string"},
                    "metric": {"type": "string"},
                    "minutes": {"type": "integer"},
                },
                "required": ["service", "metric"],
            },
        },
    },
]

REGISTRY = {"list_services": list_services, "get_metrics": get_metrics}


def dispatch(name: str, args: dict) -> dict:
    """执行工具调用。未知工具要返回结构化错误，而不是让程序崩掉。"""
    fn = REGISTRY.get(name)
    if fn is None:
        return {"error": "unknown_tool", "message": f"没有名为 {name} 的工具",
                "available": list(REGISTRY)}
    try:
        return fn(**args)
    except TypeError as e:
        return {"error": "bad_arguments", "message": str(e)}
