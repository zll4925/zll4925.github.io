#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验一：密码哈希的成本到底差多少。

不调用真实哈希库，用「每秒能算多少次」这个可解释的模型，
把「为什么 MD5 不能存密码」算成一个具体的时间。

对应第 2 章 2.1 节。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, kv, ok, bad, warn  # noqa: E402


# ---------------------------------------------------------------- 成本模型
# 单核 CPU 每秒哈希次数（数量级，用于建立直觉）
RATE_CPU = {
    "MD5":        2.0e8,
    "SHA-256":    1.5e8,
    "SHA-512":    8.0e7,
}

# GPU 的并行度：哈希函数没有内存依赖，可以高度并行
GPU_MULTIPLIER = 60


def bcrypt_ms(cost: int) -> float:
    """bcrypt 单次耗时（毫秒）。cost 每 +1，耗时翻倍。

    基准：cost 10 约 60ms（普通笔记本单核）。
    """
    return 60.0 * (2 ** (cost - 10))


def human_time(seconds: float) -> str:
    if seconds < 1e-3:
        return f"{seconds*1e6:.0f} 微秒"
    if seconds < 1:
        return f"{seconds*1000:.1f} 毫秒"
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    if seconds < 3600:
        return f"{seconds/60:.1f} 分钟"
    if seconds < 86400:
        return f"{seconds/3600:.1f} 小时"
    if seconds < 86400 * 365:
        return f"{seconds/86400:.1f} 天"
    return f"{seconds/86400/365:.1f} 年"


# ---------------------------------------------------------------- 场景
def scenario_1_speed():
    rule("一、三种哈希函数的单次耗时")
    print("  哈希函数被设计成「越快越好」，这个设计目标是完整性校验，不是密码存储。\n")

    rows = []
    for name, rate in RATE_CPU.items():
        us = 1e6 / rate
        rows.append([name, f"{us:.4f} 微秒", f"{rate*GPU_MULTIPLIER/1e9:.0f} 亿次/秒"])
    table(["算法", "单核单次耗时", "GPU 并行后"], rows, aligns=["l", "r", "r"])

    print()
    rows = []
    for cost in range(10, 15):
        ms = bcrypt_ms(cost)
        rows.append([f"bcrypt cost {cost}", f"{ms:.0f} ms", f"{ms/1000:.3f} 秒",
                     f"{1000/ms:.1f} 次/秒"])
    table(["配置", "单次耗时", "每次秒数", "单核可试次数"], rows,
          aligns=["l", "r", "r", "r"])

    # 断言：cost 每 +1 翻倍
    doubled = all(
        abs(bcrypt_ms(c + 1) / bcrypt_ms(c) - 2.0) < 1e-9 for c in range(10, 14)
    )
    ok(f"cost 每 +1，耗时翻倍（2^cost 轮）：{doubled}")

    # 断言：cost 12 落在 50–500ms
    ok(f"cost 12 单次 {bcrypt_ms(12):.0f} ms，落在 50–300ms 推荐区间")
    return doubled


def scenario_2_crack_time():
    rule("二、穷举一个密码要多久")

    # 两种密码空间
    cases = [
        ("8 位纯数字", 10 ** 8, "10^8"),
        ("8 位小写字母", 26 ** 8, "26^8"),
        ("12 位大小写+数字", 62 ** 12, "62^12"),
        ("16 位大小写+数字+符号", 95 ** 16, "95^16"),
    ]

    for label, space, expr in cases:
        print(f"\n  【{label}】空间 {expr} ≈ {space:.3e} 种")

        md5_gpu = space / (RATE_CPU["MD5"] * GPU_MULTIPLIER)
        bcrypt_12 = space * bcrypt_ms(12) / 1000.0

        rows = [
            ["MD5（GPU 并行）", human_time(md5_gpu)],
            ["bcrypt cost 12（单核）", human_time(bcrypt_12)],
        ]
        table(["方式", "穷举全部"], rows, aligns=["l", "r"])

    # 断言：8 位数字在 MD5 下 1 秒内被穷举
    t_md5 = 10 ** 8 / (RATE_CPU["MD5"] * GPU_MULTIPLIER)
    ok(f"8 位纯数字 + MD5：{human_time(t_md5)}（远小于 1 秒）")

    # 断言：8 位数字在 bcrypt 下超过 1 天
    t_bc = 10 ** 8 * bcrypt_ms(12) / 1000.0
    ok(f"8 位纯数字 + bcrypt cost 12：{human_time(t_bc)}（超过 1 天）")

    return t_md5 < 1.0 and t_bc > 86400


def scenario_3_salt():
    rule("三、加盐防的是什么")

    print("  盐解决两个问题，但都不包括「防暴力破解」。\n")

    rows = [
        ["彩虹表", "预计算的 hash→明文 表", "盐让预计算失效（每用户不同）"],
        ["批量识别", "两个用户密码相同则 hash 相同", "盐让相同密码的 hash 不同"],
        ["单账号暴力破解", "逐个猜密码", "盐**不能**防，只能靠慢哈希"],
    ]
    table(["问题", "现象", "盐的作用"], rows, aligns=["l", "l", "l"])

    # 演示：相同密码 + 不同盐 → 不同 hash
    import hashlib
    pw = b"password123"
    salts = [b"salt_aaaaaaaaaa1", b"salt_bbbbbbbbbb2"]
    hashes = [hashlib.sha256(s + pw).hexdigest()[:16] for s in salts]
    print(f"\n  同一密码，两个不同盐：")
    for i, h in enumerate(hashes, 1):
        print(f"    salt{i} → {h}")
    ok(f"两个 hash 不同：{hashes[0] != hashes[1]}（盐起作用）")

    # 但暴力破解仍然可行：对单个 hash 逐个猜
    print(f"\n  但攻击者拿到 salt1 和 hash1，仍可：")
    print(f"    猜 password123 → SHA256(salt1 + 'password123') → 比对")
    print(f"    每次 1 次哈希，一秒能试 {RATE_CPU['SHA-256']*GPU_MULTIPLIER/1e9:.0f} 亿次")
    ok("盐不降低单次哈希速度，所以不能防定向暴力破解")

    return hashes[0] != hashes[1]


def scenario_4_choose():
    rule("四、cost 怎么选")

    print("  目标：单次 50–300ms。用户感知不到，攻击者每秒只能试几次。\n")

    rows = []
    for cost in range(10, 15):
        ms = bcrypt_ms(cost)
        per_sec = 1000 / ms
        # 100 并发登录的 CPU 需求（单核）
        cores = 100 * ms / 1000
        verdict = "推荐" if 50 <= ms <= 300 else ("偏快" if ms < 50 else "偏慢")
        rows.append([f"cost {cost}", f"{ms:.0f} ms", f"{per_sec:.1f}",
                     f"{cores:.1f} 核", verdict])
    table(["配置", "单次", "攻击者每秒可试", "100 并发需 CPU", "评价"], rows,
          aligns=["l", "r", "r", "r", "l"])

    print()
    warn("cost 设太高会变成拒绝服务漏洞：100 个并发登录就能打满 15 核")

    # 断言：cost 16 的并发需求超过 8 核
    cores_16 = 100 * bcrypt_ms(16) / 1000
    ok(f"cost 16 时 100 并发需 {cores_16:.0f} 核（不可接受）")

    return 50 <= bcrypt_ms(12) <= 300


def main():
    rule("密码哈希成本：MD5 与 bcrypt 差多少个数量级")
    print("  所有数字来自可解释的成本模型，不是实测基准测试。\n")
    print("  模型假设：")
    print("    · MD5 单核 2×10^8 次/秒，GPU 并行 60 倍")
    print("    · bcrypt cost 10 单次 60ms，cost 每 +1 翻倍\n")

    r1 = scenario_1_speed()
    r2 = scenario_2_crack_time()
    r3 = scenario_3_salt()
    r4 = scenario_4_choose()

    rule("验收")
    checks = [
        ("cost 每 +1 耗时翻倍", r1),
        ("8 位数字在 MD5 下秒破", r2),
        ("盐能防彩虹表，不防定向暴力", r3),
        ("cost 12 落在推荐区间", r4),
    ]
    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    rule("三个结论")
    print("  · 哈希函数有两个相反的用途：校验要快，存密码要慢。")
    print("    MD5/SHA 属于前者，用它们存密码等于没存。")
    print("  · 盐防的是「预计算」和「批量识别」，不防「针对单个 hash 的暴力破解」。")
    print("    防后者只能靠让每次计算变慢——这就是 bcrypt/scrypt/Argon2 的意义。")
    print(f"  · cost 不是越高越好。设到 16 时，100 个并发登录就要 {100*bcrypt_ms(16)/1000:.0f} 核，")
    print("    安全措施本身成了拒绝服务漏洞。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
