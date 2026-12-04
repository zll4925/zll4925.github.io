#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境自检：告诉你这台机器能跑哪几个实验。"""
import os
import platform
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from _common import kv, ok, rule, table, warn  # noqa: E402


def main() -> int:
    rule("环境自检")
    kv("Python", f"{platform.python_version()}  ({platform.system()} {platform.machine()})")
    kv("解释器", sys.executable)

    py_ok = sys.version_info >= (3, 9)

    rule("依赖")
    table(["依赖", "状态", "说明"], [
        ["Python >= 3.9", "OK" if py_ok else "缺失",
         "全部实验" if py_ok else "请升级 Python"],
        ["标准库", "OK", "hashlib / hmac / json / random / dataclasses"],
        ["第三方库", "不需要", "八个实验全部零依赖"],
        ["安全工具", "不需要", "不启动 nmap / sqlmap / hashcat"],
        ["网络", "不需要", "日志、配置、时间线都是本地生成"],
        ["root 权限", "不需要", "容器逃逸只做配置判定，不实际逃逸"],
    ])

    rule("可跑的实验")
    rows = []
    for no, name, secs in (
        (1, "密码哈希的成本模型", 1),
        (2, "JWT 的三种验证缺陷", 1),
        (3, "TLS 配置评分", 1),
        (4, "K8s RBAC 求值与提权路径", 1),
        (5, "容器逃逸距离判定", 1),
        (6, "WAF 规则 vs 变形绕过", 1),
        (7, "三个检测器与误报", 1),
        (8, "应急响应的时间线与损失", 1),
    ):
        rows.append([f"实验 {no}", name, "可跑" if py_ok else "缺 Python 3.9+",
                     f"约 {secs}s"])
    table(["#", "名称", "状态", "耗时"], rows)

    print()
    if py_ok:
        ok(f"全部 {len(rows)} 个实验都可以跑，总耗时约 6 秒")
    else:
        warn("请升级到 Python 3.9 以上")

    print("\n  下一步：python run_all.py\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
