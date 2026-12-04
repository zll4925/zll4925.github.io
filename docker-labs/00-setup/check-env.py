#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docker-labs 环境自检：只需要 Python 3.8+ 和标准库。

这套实验全是模拟器，不依赖 Docker，也不需要 root 权限。
"""
import os
import platform
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _common import rule, table, ok, bad, warn  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(name: str, cond: bool, note: str = "") -> None:
    checks.append((name, cond))
    (ok if cond else bad)(f"{name}{('  ' + note) if note else ''}")


def main() -> int:
    print("docker-labs 环境自检")

    rule("一、Python 版本")
    v = sys.version_info
    print(f"  {platform.python_version()}  ({platform.system()} {platform.machine()})")
    check("Python >= 3.8", v >= (3, 8), "需要 f-string、dataclass、类型注解")

    rule("二、标准库")
    need = ["hashlib", "dataclasses", "random", "math", "subprocess", "pathlib"]
    missing = []
    for m in need:
        try:
            __import__(m)
        except ImportError:
            missing.append(m)
    check("六个必需模块全部可用", not missing,
          "" if not missing else "缺少 " + ", ".join(missing))

    rule("三、第三方依赖")
    print("  这套实验不需要任何 pip 包")
    check("无第三方依赖", True)

    rule("四、目录结构")
    labs = ["lab1-layers", "lab2-cache", "lab3-overlay", "lab4-cgroup",
            "lab5-net", "lab6-dns", "lab7-size", "lab8-exitcode"]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    missing_dir = [d for d in labs if not os.path.isdir(os.path.join(root, d))]
    check("八个实验目录齐全", not missing_dir,
          "" if not missing_dir else "缺少 " + ", ".join(missing_dir))

    rule("五、磁盘空间")
    free = shutil.disk_usage(root).free / (1024 ** 3)
    print(f"  可用空间 {free:.1f}GB")
    check("可用空间 > 50MB", free > 0.05)

    rule("六、编码")
    enc = sys.getfilesystemencoding()
    print(f"  文件系统编码 {enc}")
    check("文件系统编码是 utf-8 或兼容", enc.lower().replace("-", "") in ("utf8", "cp936", "gbk"),
          "" if enc.lower().replace("-", "") == "utf8" else "非 utf-8 环境下中文表格可能错位")

    rule("七、Docker（可选）")
    docker = shutil.which("docker")
    if docker:
        print(f"  找到 {docker}")
        print("  这套实验不调用它，但你可以用它验证书里的命令")
    else:
        print("  未安装 Docker —— 不影响实验运行")

    rule("结果")
    passed = sum(1 for _, c in checks if c)
    print(f"  {passed}/{len(checks)} 项通过")
    if passed == len(checks):
        print("\n  可以开始：python run_all.py")
    else:
        print("\n  请先解决上面标记为 FAIL 的项")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
