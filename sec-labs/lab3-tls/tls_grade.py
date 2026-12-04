#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验三：TLS 配置评分。

不连真实服务器，用一组「配置描述」按规则打分。
目的是把「哪些参数真的重要」变成可量化的差异。

对应第 9 章。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


# ---------------------------------------------------------------- 评分规则
def score_protocol(cfg):
    protos = set(cfg["protocols"])
    if protos == {"TLSv1.3"}:
        return 40, ["只开 TLS 1.3"]
    if "TLSv1.3" in protos and protos <= {"TLSv1.2", "TLSv1.3"}:
        return 35, ["TLS 1.2 + 1.3"]
    if protos <= {"TLSv1.2", "TLSv1.3"}:
        return 30, ["只开 TLS 1.2（可用，建议加 1.3）"]
    if protos & {"TLSv1", "TLSv1.1"}:
        return 5, [f"包含已废弃版本 {sorted(protos & {'TLSv1', 'TLSv1.1'})}"]
    return 15, ["未知协议组合"]


def score_ciphers(cfg):
    ciphers = cfg["ciphers"]
    protos = set(cfg["protocols"])
    pts, notes = 0, []

    if not ciphers:
        return 0, ["没有配置套件"]

    # TLS 1.3 的套件强制使用 (EC)DHE，但名字里没有 ECDHE 前缀
    # （TLS_AES_128_GCM_SHA256 这类），不能按字符串判断
    implicit_pfs = protos == {"TLSv1.3"}
    has_ecdhe = implicit_pfs or any("ECDHE" in c for c in ciphers)
    has_aead = any(("GCM" in c or "CHACHA20" in c) for c in ciphers)
    has_cbc = any("CBC" in c for c in ciphers)
    has_rc4 = any("RC4" in c for c in ciphers)
    has_rsa_kex = any(c.startswith("AES") or c.startswith("DES") for c in ciphers)

    if has_ecdhe:
        pts += 25
        notes.append("有前向保密（1.3 强制 ECDHE）" if implicit_pfs else "有前向保密（ECDHE）")
    else:
        notes.append("无前向保密")

    if has_aead:
        pts += 15; notes.append("有 AEAD 模式")
    if has_cbc:
        pts -= 10; notes.append("包含 CBC 模式")
    if has_rc4:
        pts -= 20; notes.append("包含 RC4")
    if has_rsa_kex:
        pts -= 10; notes.append("包含 RSA 密钥交换（无 PFS）")

    return max(0, pts), notes


def score_cert(cfg):
    pts, notes = 0, []
    if cfg.get("chain_complete"):
        pts += 15; notes.append("证书链完整")
    else:
        notes.append("证书链不完整（缺中间证书）")

    days = cfg.get("cert_days_left", 0)
    if days > 30:
        pts += 5; notes.append(f"证书剩余 {days} 天")
    elif days > 0:
        notes.append(f"证书即将过期：{days} 天")
    else:
        notes.append("证书已过期")

    if cfg.get("key_mode", "644") in ("600", "400", "640"):
        pts += 5; notes.append(f"私钥权限 {cfg.get('key_mode')}")
    else:
        notes.append(f"私钥权限过宽：{cfg.get('key_mode')}")

    return pts, notes


def score_extras(cfg):
    pts, notes = 0, []
    if cfg.get("hsts"):
        pts += 5; notes.append(f"HSTS max-age={cfg['hsts']}")
    if cfg.get("ocsp_stapling"):
        pts += 5; notes.append("OCSP Stapling 开启")
    if cfg.get("session_tickets") is False:
        pts += 5; notes.append("Session Ticket 已关闭")
    elif cfg.get("session_tickets") is True:
        notes.append("Session Ticket 开启（密钥泄露可解密历史会话）")
    return pts, notes


def grade(cfg):
    total, all_notes = 0, []
    for fn in (score_protocol, score_ciphers, score_cert, score_extras):
        pts, notes = fn(cfg)
        total += pts
        all_notes.extend(notes)
    return min(100, max(0, total)), all_notes


def label(score):
    if score >= 90:
        return "A"
    if score >= 75:
        return "B"
    if score >= 60:
        return "C"
    if score >= 40:
        return "D"
    return "F"


# ---------------------------------------------------------------- 四组配置
CONFIGS = {
    "2010 年的默认配置": {
        "protocols": ["TLSv1", "TLSv1.1", "TLSv1.2"],
        "ciphers": ["AES128-SHA", "AES256-SHA", "DES-CBC3-SHA", "RC4-SHA"],
        "chain_complete": False,
        "cert_days_left": 200,
        "key_mode": "644",
        "hsts": None,
        "ocsp_stapling": False,
        "session_tickets": True,
    },
    "能过合规检查": {
        "protocols": ["TLSv1.2"],
        "ciphers": ["ECDHE-RSA-AES128-GCM-SHA256", "ECDHE-RSA-AES256-GCM-SHA384",
                    "AES128-SHA"],
        "chain_complete": True,
        "cert_days_left": 60,
        "key_mode": "600",
        "hsts": 31536000,
        "ocsp_stapling": False,
        "session_tickets": True,
    },
    "配得比较认真": {
        "protocols": ["TLSv1.2", "TLSv1.3"],
        "ciphers": ["ECDHE-ECDSA-AES128-GCM-SHA256", "ECDHE-RSA-AES128-GCM-SHA256",
                    "ECDHE-RSA-CHACHA20-POLY1305"],
        "chain_complete": True,
        "cert_days_left": 75,
        "key_mode": "600",
        "hsts": 31536000,
        "ocsp_stapling": True,
        "session_tickets": False,
    },
    "只开 1.3": {
        "protocols": ["TLSv1.3"],
        "ciphers": ["TLS_AES_128_GCM_SHA256", "TLS_CHACHA20_POLY1305_SHA256"],
        "chain_complete": True,
        "cert_days_left": 85,
        "key_mode": "600",
        "hsts": 31536000,
        "ocsp_stapling": True,
        "session_tickets": False,
    },
}


def main():
    rule("TLS 配置评分：四种配置差多少分")
    print("  评分基于配置描述，不连真实服务器。满分 100。\n")

    results = {}
    rows = []
    for name, cfg in CONFIGS.items():
        s, notes = grade(cfg)
        results[name] = (s, notes)
        rows.append([name, s, label(s)])

    table(["配置", "得分", "等级"], rows, aligns=["l", "r", "l"])

    # ---------- 逐项差异 ----------
    rule("一、扣分项在哪")

    for name in CONFIGS:
        s, notes = results[name]
        print(f"\n  【{name}】{s} 分 · {label(s)}")
        for n in notes:
            mark = "✗" if ("包含" in n or "无" in n or "不完整" in n
                           or "过期" in n or "过宽" in n or "已过期" in n) else "·"
            print(f"    {mark} {n}")

    # ---------- 关键对比 ----------
    rule("二、三个关键差异")

    a = results["2010 年的默认配置"][0]
    d = results["只开 1.3"][0]
    print(f"  · 协议版本：2010 默认配置 {a} 分 → 只开 1.3 {d} 分")
    print(f"    差 {d - a} 分，主要来自废弃协议和弱套件。")

    b = results["能过合规检查"][0]
    c = results["配得比较认真"][0]
    print(f"\n  · 「过合规」{b} 分 vs「认真配」{c} 分，差 {c - b} 分")
    print(f"    合规只要求「不用 1.0/1.1」，认真配还要看前向保密、AEAD、HSTS、OCSP。")
    print(f"    差距不大，但每一条都是「出事时能少一个借口」。")

    print(f"\n  · 只开 1.3 的隐性收益：")
    print(f"    1.3 删掉了 RSA 密钥交换、CBC、RC4、重协商，")
    print(f"    这些攻击面在配置层面就不存在了，不依赖「有没有配对」。")

    # ---------- 断言 ----------
    rule("三、验收")
    checks = [
        ("2010 默认配置不及格（< 60）", a < 60),
        ("只开 1.3 得 A（>= 90）", d >= 90),
        ("认真配 > 过合规", c > b),
        ("缺中间证书被扣分", "证书链不完整（缺中间证书）"
            in results["2010 年的默认配置"][1]),
        ("CBC 被扣分", any("CBC" in n for n in results["2010 年的默认配置"][1])),
        ("私钥 644 被扣分", any("过宽" in n for n in results["2010 年的默认配置"][1])),
    ]
    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 分数差得最多的不是「用没用 1.3」，而是「有没有把废弃的东西关掉」。")
    print("    一套 2010 年的默认配置，即使证书有效，也是 F。")
    print(f"  · 「过合规」和「真安全」差 {c - b} 分。合规检查项是下限，不是目标。")
    print("  · 只开 1.3 是唯一能「用配置消灭攻击面」的选择：")
    print("    1.2 需要你正确禁用 CBC、RC4、RSA 密钥交换，漏一个就白配。")
    print()
    warn("评分脚本只能看「协商出来的那一个套件」。完整评估要主动试每个组合。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
