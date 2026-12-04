#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验 8：退出码诊断引擎

对应书中第 24 章「容器起不来：退出码与排查顺序」。

十个真实场景，每个给一组「docker inspect 能看到的状态 + 日志片段」，
让引擎给出诊断。重点在 137 —— 它有两个完全不同的来源，
唯一的判据是 State.OOMKilled 这个字段。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    checks.append((name, cond))
    (ok if cond else bad)(name)


@dataclass
class Container:
    name: str
    exit_code: int
    oom_killed: bool = False
    restarts: int = 0
    uptime_sec: float = 0.0
    log: str = ""
    kind: str = "service"        # service / job


@dataclass
class Diagnosis:
    cause: str
    first_step: str
    fix: str


def diagnose(c: Container) -> Diagnosis:
    # ---- 137 必须先分流，它是唯一需要看第二个字段的退出码
    if c.exit_code == 137:
        if c.oom_killed:
            return Diagnosis(
                "内存超过 cgroup limit，被 OOM killer 杀掉",
                "docker inspect 看 OOMKilled=true，再看 memory.stat 的 anon",
                "调大 --memory，或检查运行时是否按宿主机内存算堆大小",
            )
        return Diagnosis(
            "docker stop 超时后发 SIGKILL（不是 OOM）",
            "OOMKilled=false 就排除了内存，看 CMD 是不是 shell 形式",
            "改 exec 形式 CMD，或加 --init",
        )

    if c.exit_code == 0:
        if c.kind == "job":
            return Diagnosis("一次性任务正常完成", "无需操作", "—")
        if c.uptime_sec < 3:
            return Diagnosis(
                "主进程提前退出，容器随之结束",
                "看 CMD 是不是让程序跑到了后台",
                "改成前台运行：nginx -g 'daemon off;' / exec java -jar",
            )
        return Diagnosis("正常退出", "确认是否预期", "—")

    if c.exit_code == 125:
        return Diagnosis(
            "docker 命令本身出错，容器根本没创建",
            "看 docker run 的报错输出，不是容器日志",
            "检查参数拼写、镜像名、端口冲突",
        )

    if c.exit_code == 126:
        if "exec format error" in c.log:
            return Diagnosis(
                "架构不匹配：在 arm64 上跑了 amd64 镜像",
                "docker inspect 看 Architecture 字段",
                "用 buildx 构建多架构镜像，或换对应平台的 tag",
            )
        return Diagnosis(
            "命令存在但没有执行权限",
            "ls -l 看文件权限",
            "chmod +x，或检查 shebang 指向的解释器是否存在",
        )

    if c.exit_code == 127:
        return Diagnosis(
            "命令找不到",
            "看日志里 'exec: xxx: not found' 的那个 xxx",
            "修正 CMD 路径，或确认镜像里真的装了这个命令",
        )

    if c.exit_code == 143:
        return Diagnosis(
            "收到 SIGTERM 并正常退出",
            "这是 docker stop 的预期结果",
            "无需修复",
        )

    if c.exit_code == 139:
        return Diagnosis(
            "SIGSEGV 段错误",
            "ldd 检查动态库依赖，确认 glibc/musl 匹配",
            "换基础镜像，或重新编译原生扩展",
        )

    if c.exit_code == 1:
        low = c.log.lower()
        if "keyerror" in low or "environment variable" in low:
            return Diagnosis(
                "配置缺失：应用启动时读不到必需的环境变量",
                "看日志里的 KeyError 是哪个键",
                "补上环境变量，或用 envFrom 引用 ConfigMap/Secret",
            )
        if "connection refused" in low or "could not connect" in low:
            if c.restarts > 3:
                return Diagnosis(
                    "依赖服务未就绪，应用启动即失败并反复重启",
                    "确认依赖容器是否健康（healthcheck 通过）",
                    "加 depends_on condition: service_healthy，或让应用自己重试",
                )
            return Diagnosis(
                "依赖服务不可达",
                "从容器内 nc -zv 依赖的地址和端口",
                "检查网络、端口、服务是否在跑",
            )
        return Diagnosis(
            "应用层错误（最宽泛的一类）",
            "docker logs --tail 100 找第一条异常栈",
            "按日志里的异常类型处理",
        )

    return Diagnosis(
        f"退出码 {c.exit_code}，未覆盖的情况",
        "docker inspect 看 State.Error",
        "对照 128+n 的规则推算信号：n = 退出码 - 128",
    )


CASES = [
    Container("web", 0, uptime_sec=0.4, log="nginx started"),
    Container("api", 1, log="KeyError: 'DATABASE_URL'"),
    Container("bad-run", 125, log="invalid reference format"),
    Container("node-app", 127, log="exec: \"nodejs\": executable file not found"),
    Container("mem-hog", 137, oom_killed=True, uptime_sec=180,
              log="Killed"),
    Container("slow-stop", 137, oom_killed=False, uptime_sec=12,
              log="received SIGTERM, ignoring"),
    Container("graceful", 143, uptime_sec=3600, log="shutting down"),
    Container("native", 139, log="Segmentation fault (core dumped)"),
    Container("waiter", 1, restarts=47, log="dial tcp 10.0.0.5:5432: connect: connection refused"),
    Container("arm-img", 126, log="exec user process caused: exec format error"),
    Container("migrate", 0, uptime_sec=42, kind="job", log="migration done"),
]


def main() -> None:
    print("实验 8 · 退出码诊断引擎")
    print("十一个容器状态，看引擎能不能给出正确的第一步")

    rule("一、诊断结果")
    rows = []
    for c in CASES:
        d = diagnose(c)
        oom = "是" if c.oom_killed else ("—" if c.exit_code != 137 else "否")
        rows.append([c.name, str(c.exit_code), oom, d.cause])
    table(["容器", "退出码", "OOMKilled", "诊断"], rows)

    rule("二、137 的两种来源")
    a = diagnose(CASES[4])
    b = diagnose(CASES[5])
    table(
        ["字段", "mem-hog", "slow-stop"],
        [
            ["ExitCode", "137", "137"],
            ["OOMKilled", "true", "false"],
            ["诊断", a.cause, b.cause],
            ["第一步", a.first_step, b.first_step],
            ["修复", a.fix, b.fix],
        ],
    )
    check("137 + OOMKilled=true 判为内存不足", "OOM" in a.cause or "内存" in a.cause)
    check("137 + OOMKilled=false 判为 stop 超时", "SIGKILL" in b.cause)

    rule("三、126 和 127 不是一回事")
    c126 = diagnose(CASES[9])
    c127 = diagnose(CASES[3])
    print(f"  126 → {c126.cause}")
    print(f"  127 → {c127.cause}")
    print("  126 是「有这个文件但跑不了」，127 是「压根没这个文件」")
    check("126 和 127 给出不同的诊断", c126.cause != c127.cause)

    rule("四、反复重启要看第一次，不是最后一次")
    w = diagnose(CASES[8])
    print(f"  waiter 重启了 {CASES[8].restarts} 次")
    print(f"  诊断：{w.cause}")
    print(f"  修复：{w.fix}")
    check("重启次数多时，诊断指向依赖未就绪", "依赖" in w.cause)

    rule("五、覆盖度自检")
    covered = {c.exit_code for c in CASES}
    print(f"  覆盖的退出码：{sorted(covered)}")
    for code in (0, 1, 125, 126, 127, 137, 139, 143):
        assert code in covered, f"缺少退出码 {code} 的用例"
    check("八个关键退出码全部有用例", True)

    rule("结论")
    print("  · 先看四个字段：Status、ExitCode、OOMKilled、RestartCount")
    print("  · 137 必须用 OOMKilled 分流，退出码本身不区分")
    print("  · 126 / 127 的差别在「文件在不在」")
    print("  · 反复重启的容器，第一次失败的日志才有信息")

    passed = sum(1 for _, c in checks if c)
    print(f"\n验收：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
