#!/usr/bin/env python
"""环境自检：告诉你这台机器能跑哪几个实验。

用法：
    python 00-setup/check-env.py
"""
from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import head, ok, warn, err, table, dim  # noqa: E402

CORE = ["numpy", "pandas", "sklearn", "matplotlib"]
OPT = ["torch", "transformers", "peft", "datasets", "trl", "accelerate",
       "sentence_transformers", "faiss", "rank_bm25", "fastapi", "uvicorn",
       "locust", "mlflow"]


def ver(mod_name: str):
    try:
        m = __import__(mod_name)
    except Exception:
        return None
    return getattr(m, "__version__", "?")


def mem_gb():
    """跨平台读物理内存，避免为一行信息引入 psutil。"""
    try:
        if sys.platform == "win32":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = MS()
            st.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullTotalPhys / 1e9
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    return int(line.split()[1]) / 1e6
    except Exception:
        pass
    return None


def main() -> int:
    head("基础环境")
    py = ".".join(map(str, sys.version_info[:3]))
    ok(f"Python {py}  ({platform.system()} {platform.machine()})")
    if sys.version_info < (3, 9):
        err("本仓库要求 Python >= 3.9")
        return 1

    cores = os.cpu_count() or 0
    gb = mem_gb()
    total, used, free = shutil.disk_usage(Path.cwd())
    ok(f"CPU {cores} 核" + (f" · 内存 {gb:.1f} GB" if gb else "") +
       f" · 当前磁盘可用 {free/1e9:.1f} GB")

    head("核心依赖（实验 1～4、8 需要）")
    rows, miss_core = [], []
    for m in CORE:
        v = ver(m)
        rows.append([m, v or "缺失", "必需" if not v else ""])
        if not v:
            miss_core.append(m)
    table(rows, ["库", "版本", "状态"])
    if miss_core:
        err("缺核心依赖，实验 1～4 跑不了")
        print("  pip install " + " ".join({"sklearn": "scikit-learn"}.get(m, m) for m in miss_core))
    else:
        ok("核心依赖齐全")

    head("可选依赖（实验 5～7、压测、追踪）")
    rows = []
    for m in OPT:
        v = ver(m)
        rows.append([m, v or "未安装"])
    table(rows, ["库", "版本"])

    head("GPU")
    cuda = False
    try:
        import torch
        if torch.cuda.is_available():
            cuda = True
            n = torch.cuda.device_count()
            name = torch.cuda.get_device_name(0)
            vram = torch.cuda.get_device_properties(0).total_memory / 1e9
            ok(f"CUDA 可用：{n} 张卡，{name}，{vram:.0f} GB")
            if vram < 16:
                warn("显存 < 16GB：实验 5 请用 Qwen2.5-0.5B 或 4bit 量化，并把 batch 调到 1")
        else:
            warn("torch 已装但 CUDA 不可用（CPU 版或无驱动）")
    except ImportError:
        warn("未安装 torch，无法检测 GPU")

    head("结论：这台机器能跑哪些")

    def has(*mods):
        return all(ver(m) for m in mods)

    checks = [
        ("实验 1  数据清洗", has("numpy", "pandas", "sklearn"), "numpy pandas scikit-learn"),
        ("实验 2  过拟合", has("numpy", "sklearn"), "numpy scikit-learn"),
        ("实验 3  手写反向传播", has("numpy", "sklearn"), "numpy scikit-learn"),
        ("实验 4  五个训练 bug（numpy 版）", has("numpy", "sklearn"), "numpy scikit-learn"),
        ("实验 5  LoRA 微调", has("torch", "transformers", "peft") and cuda,
         "torch transformers peft + GPU"),
        ("实验 6  RAG 检索（零依赖）", has("numpy"), "numpy"),
        ("实验 6  --dense 向量对照（可选）", has("sentence_transformers", "faiss"),
         "sentence-transformers faiss-cpu"),
        ("实验 7  Agent（mock 后端）", True, ""),
        ("实验 7  Agent（真实模型）", bool(os.environ.get("OPENAI_API_KEY")),
         "export OPENAI_API_KEY=..."),
        ("实验 8  部署与压测", has("fastapi", "uvicorn"), "fastapi uvicorn"),
    ]
    ready = 0
    for name, okk, need in checks:
        if okk:
            ready += 1
            ok(name)
        else:
            mark = "可选" if "可选" in name or "真实模型" in name else "缺依赖"
            print(f"  {mark:6s} {name}" + (f"   → 需要 {need}" if need else ""))
    print()
    if ver("matplotlib") is None:
        dim("提示：matplotlib 未装，实验 2 加 --plot 会跳过出图，其余功能不受影响。")
    print(f"  共 {ready}/{len(checks)} 项可跑。")

    print()
    dim("提示：实验 1～4、8 在 8GB 内存的笔记本上就能完整跑完，不需要 GPU。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
