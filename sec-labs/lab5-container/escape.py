#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验五：容器逃逸检测。

给一组容器配置，算出「从容器到宿主机 root 要几步」。
不是攻击工具，是一个配置审计器。

对应第 15 章。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


# ---------------------------------------------------------------- 判定
DANGEROUS_CAPS = {
    "SYS_ADMIN": "可挂载文件系统、改 namespace，事实上的 root",
    "SYS_PTRACE": "可注入其它进程，读内存",
    "SYS_MODULE": "可加载内核模块，直接 root",
    "SYS_RAWIO": "可直接访问硬件设备",
    "DAC_READ_SEARCH": "可绕过文件权限读任意文件",
    "NET_ADMIN": "可改网络配置、抓包",
}

SENSITIVE_MOUNTS = {
    "/": "挂载宿主机根目录",
    "/etc": "可改宿主机配置",
    "/proc": "可读内核信息、改内核参数",
    "/sys": "可访问设备与内核接口",
    "/root": "root 家目录，可能有密钥",
    "/var/lib/docker": "Docker 数据目录",
    "/var/run/docker.sock": "Docker socket，等于宿主机 root",
    "/run/containerd/containerd.sock": "containerd socket，等于宿主机 root",
}


def assess(cfg: dict) -> dict:
    """返回 {distance, level, reasons}。

    distance: 0 = 直接逃逸，1 = 一步操作，2 = 需内核漏洞，None = 未发现路径
    """
    reasons = []
    distance = None

    # ---- 0 步：配置本身就等于没有隔离 ----
    if cfg.get("privileged"):
        reasons.append("privileged 模式（所有 capability 全开，seccomp 关闭）")
        distance = 0

    for m in cfg.get("mounts", []):
        src = m.get("source", "")
        if "docker.sock" in src or "containerd.sock" in src:
            reasons.append(f"挂载了容器运行时 socket：{src}")
            distance = 0
        elif src in ("/", "/etc", "/proc", "/sys", "/root", "/var/lib/docker"):
            reasons.append(f"挂载敏感目录：{src}（{SENSITIVE_MOUNTS.get(src, '')}）")
            distance = 0

    if cfg.get("pid_mode") == "host":
        reasons.append("hostPID（能看到宿主机所有进程，可 ptrace 注入）")
        distance = 0 if distance == 0 else 1

    if cfg.get("network_mode") == "host":
        reasons.append("hostNetwork（能访问宿主机网络栈和元数据服务）")

    # ---- 1 步：需要一次操作 ----
    caps = set(cfg.get("cap_add", []))
    hit_caps = caps & DANGEROUS_CAPS.keys()
    if hit_caps:
        for c in sorted(hit_caps):
            reasons.append(f"capability {c}：{DANGEROUS_CAPS[c]}")
        if distance is None:
            distance = 1

    # ---- 2 步：需要内核漏洞 ----
    if distance is None:
        if cfg.get("user", "").startswith("0") or cfg.get("user") in ("", "root"):
            reasons.append("以 root 运行（内核漏洞可直接利用）")
            distance = 2

    # ---- 无法逃逸 ----
    if distance is None:
        reasons.append("非 root + drop ALL + 只读根，未发现已知路径")

    level = {0: "直接逃逸", 1: "一步逃逸", 2: "需内核漏洞", None: "未发现路径"}[distance]
    return {"distance": distance, "level": level, "reasons": reasons}


# ---------------------------------------------------------------- 五个容器
CONTAINERS = {
    "debug-tool": {
        "image": "nicolaka/netshoot",
        "privileged": True,
        "user": "0",
        "mounts": [],
    },
    "ci-runner": {
        "image": "docker:24-dind",
        "privileged": False,
        "user": "0",
        "mounts": [{"source": "/var/run/docker.sock", "target": "/var/run/docker.sock"}],
    },
    "monitoring-agent": {
        "image": "prom/node-exporter",
        "privileged": False,
        "user": "0",
        "pid_mode": "host",
        "network_mode": "host",
        "mounts": [{"source": "/proc", "target": "/host/proc", "read_only": True}],
    },
    "legacy-app": {
        "image": "myapp:1.0",
        "privileged": False,
        "user": "0",
        "cap_add": ["SYS_ADMIN"],
        "mounts": [],
    },
    "hardened-app": {
        "image": "myapp:2.0",
        "privileged": False,
        "user": "10001:10001",
        "read_only_root": True,
        "cap_add": [],
        "cap_drop": ["ALL"],
        "mounts": [],
    },
}


def main():
    rule("容器逃逸检测：五个容器，几本能直接拿到宿主机 root")
    print("  判定基于配置，不实际执行逃逸。distance=0 表示配置本身就等于没有隔离。\n")

    results = {}
    rows = []
    for name, cfg in CONTAINERS.items():
        r = assess(cfg)
        results[name] = r
        d = "—" if r["distance"] is None else str(r["distance"])
        rows.append([name, r["level"], d, len(r["reasons"])])

    table(["容器", "判定", "距离", "依据条数"], rows, aligns=["l", "l", "r", "r"])

    # ---------- 逐个展开 ----------
    rule("一、每个容器的具体依据")
    for name, cfg in CONTAINERS.items():
        r = results[name]
        print(f"\n  【{name}】{r['level']}")
        for x in r["reasons"]:
            print(f"    · {x}")

    # ---------- 统计 ----------
    rule("二、统计")
    direct = [n for n, r in results.items() if r["distance"] == 0]
    one = [n for n, r in results.items() if r["distance"] == 1]
    kernel = [n for n, r in results.items() if r["distance"] == 2]
    safe = [n for n, r in results.items() if r["distance"] is None]

    print(f"  直接逃逸（distance=0）：{len(direct)} 个  {direct}")
    print(f"  一步逃逸（distance=1）：{len(one)} 个  {one}")
    print(f"  需内核漏洞（distance=2）：{len(kernel)} 个  {kernel}")
    print(f"  未发现路径：{len(safe)} 个  {safe}")

    # ---------- 关键对比 ----------
    rule("三、两个容易误判的点")

    print("  · legacy-app 只加了 SYS_ADMIN，看起来「比 privileged 温和」")
    print("    实际上 SYS_ADMIN 就是事实上的 root——它能挂载 cgroup、改 namespace。")
    print("    很多镜像为了「让它能跑」加上这个，等于把容器变成了虚拟机。")

    print("\n  · monitoring-agent 挂了 /proc（只读）并开了 hostPID")
    print("    看起来是「监控需要」，但 hostPID + /proc 能读到宿主机所有进程的")
    print("    环境变量和内存映射——包括其他容器的凭证。")

    # ---------- 断言 ----------
    rule("四、验收")
    checks = [
        ("privileged 判定为直接逃逸", results["debug-tool"]["distance"] == 0),
        ("挂 docker.sock 判定为直接逃逸", results["ci-runner"]["distance"] == 0),
        ("hostPID + /proc 判定为直接逃逸", results["monitoring-agent"]["distance"] == 0),
        ("SYS_ADMIN 判定为一步逃逸", results["legacy-app"]["distance"] == 1),
        ("安全配置未发现逃逸路径", results["hardened-app"]["distance"] is None),
        ("五个容器里只有一个是安全的", len(safe) == 1),
        ("至少三个能直接逃逸", len(direct) >= 3),
    ]
    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 「privileged 温和一点」是错觉。SYS_ADMIN、SYS_PTRACE、SYS_MODULE")
    print("    任何一个都足够拿到宿主机 root，只是多一步操作。")
    print("  · 挂载 socket 比挂载目录更隐蔽：挂 /var/run/docker.sock 看起来只是")
    print("    一个文件，实际上等于把 Docker daemon 的控制权交出去了。")
    print("  · 只有 hardened-app 是安全的，而它的配置在生产里往往「跑不起来」——")
    print("    只读根要挂 emptyDir，非 root 要改镜像权限。这些改造是必要成本。")
    print()
    warn("大部分集群一跑这个审计，会发现超过一半的容器有直接或一步逃逸路径。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
