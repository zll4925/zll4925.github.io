#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验八：应急响应的时间账。

把一次事件的处置过程写成时间线，算出 MTTD / MTTR，
再对比「先观察」和「先遏制」两种策略的损失。

对应第 23 章。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


T0 = datetime(2026, 12, 3, 2, 0, 0)


@dataclass
class Step:
    offset_min: int
    phase: str
    action: str
    note: str = ""

    @property
    def ts(self) -> datetime:
        return T0 + timedelta(minutes=self.offset_min)


# ---------------------------------------------------------------- 两条时间线
# 策略 A：先观察，确认「它到底在干什么」
TIMELINE_A = [
    Step(0,   "检测", "Prometheus 告警：web-01 CPU 98%", "告警规则触发"),
    Step(9,   "检测", "值班收到告警", "手机通知"),
    Step(18,  "识别", "登录机器，看到 kdevtmpfsi 进程", "top"),
    Step(26,  "识别", "判断是挖矿木马", "人工判断"),
    Step(41,  "观察", "决定「先观察它要干什么」", "← 关键决策"),
    Step(96,  "观察", "发现它在扫描内网 6379", "tcpdump"),
    Step(131, "观察", "发现另一台机器也被登录", "auth.log"),
    Step(168, "遏制", "决定摘除安全组", "← 已经过去 2h48m"),
    Step(182, "遏制", "web-01、web-02、db-03 摘除", "3 台已感染"),
    Step(196, "取证", "保存进程、连接、crontab", ""),
    Step(232, "根除", "确认入口：Redis 未授权", "ss -lntp"),
    Step(268, "根除", "关闭 6379，加防火墙规则", ""),
    Step(341, "恢复", "重装 web-01", ""),
    Step(402, "恢复", "重装 web-02", ""),
    Step(455, "恢复", "db-03 清理并验证", ""),
    Step(498, "恢复", "全部恢复上线", ""),
    Step(516, "复盘", "开始写报告", ""),
]

# 策略 B：先遏制，再慢慢查
TIMELINE_B = [
    Step(0,   "检测", "Prometheus 告警：web-01 CPU 98%", "告警规则触发"),
    Step(9,   "检测", "值班收到告警", "手机通知"),
    Step(18,  "识别", "登录机器，看到 kdevtmpfsi 进程", "top"),
    Step(24,  "识别", "判断是挖矿木马", "人工判断"),
    Step(31,  "遏制", "立即摘除 web-01 安全组", "← 关键决策：先止血"),
    Step(38,  "遏制", "封禁 6379 出站/入站", ""),
    Step(46,  "取证", "保存进程、连接、crontab", ""),
    Step(74,  "排查", "确认入口：Redis 未授权", "ss -lntp"),
    Step(102, "排查", "检查同网段 12 台机器", "批量脚本"),
    Step(138, "排查", "确认仅 web-01 受影响", "日志分析"),
    Step(196, "根除", "重装 web-01", ""),
    Step(241, "恢复", "恢复上线", ""),
    Step(259, "复盘", "开始写报告", ""),
]


# ---------------------------------------------------------------- 损失模型
INFECT_RATE_MIN = 45      # 不遏制时，每 45 分钟多感染一台
LOSS_PER_HOST_HOUR = 800  # 每台被感染机器每小时损失（元）


def analyze(timeline: list[Step], label: str):
    detect = next(s for s in timeline if s.phase == "检测")
    contain = next(s for s in timeline if s.phase == "遏制")
    recover = [s for s in timeline if s.phase == "恢复"]
    end = recover[-1].offset_min if recover else timeline[-1].offset_min

    mttd = detect.offset_min
    mttc = contain.offset_min          # 到遏制
    mttr = end                          # 到恢复

    # 感染台数：从首次感染到遏制，每 45 分钟多一台
    # 假设首次感染在 T0 之前 30 分钟
    exposed_min = mttc + 30
    hosts = max(1, 1 + exposed_min // INFECT_RATE_MIN)

    # 损失：每台机器从感染到恢复的时间
    loss = hosts * (mttr / 60) * LOSS_PER_HOST_HOUR

    return {
        "label": label,
        "mttd": mttd,
        "mttc": mttc,
        "mttr": mttr,
        "hosts": hosts,
        "loss": loss,
        "end": end,
    }


def main():
    rule("应急响应：先观察 2 小时，代价是多少")
    print(f"  损失模型：不遏制时每 {INFECT_RATE_MIN} 分钟多感染一台，")
    print(f"            每台每小时损失 {LOSS_PER_HOST_HOUR} 元。\n")

    a = analyze(TIMELINE_A, "策略 A：先观察")
    b = analyze(TIMELINE_B, "策略 B：先遏制")

    # ---------- 时间线 ----------
    rule("一、策略 A 的完整时间线")
    rows = []
    for s in TIMELINE_A:
        rows.append([s.ts.strftime("%H:%M"), s.phase, s.action, s.note])
    table(["时间", "阶段", "动作", "备注"], rows,
          aligns=["l", "l", "l", "l"])

    rule("二、策略 B 的完整时间线")
    rows = []
    for s in TIMELINE_B:
        rows.append([s.ts.strftime("%H:%M"), s.phase, s.action, s.note])
    table(["时间", "阶段", "动作", "备注"], rows,
          aligns=["l", "l", "l", "l"])

    # ---------- 指标对比 ----------
    rule("三、四个指标")
    rows = [
        ["MTTD（到发现）", f"{a['mttd']} 分钟", f"{b['mttd']} 分钟"],
        ["到遏制", f"{a['mttc']} 分钟", f"{b['mttc']} 分钟"],
        ["MTTR（到恢复）", f"{a['mttr']} 分钟", f"{b['mttr']} 分钟"],
        ["感染台数", f"{a['hosts']} 台", f"{b['hosts']} 台"],
        ["直接损失", f"{a['loss']:,.0f} 元", f"{b['loss']:,.0f} 元"],
    ]
    table(["指标", "策略 A", "策略 B"], rows, aligns=["l", "r", "r"])

    # ---------- 关键差异 ----------
    rule("四、差异来自哪一步")

    print(f"  两条时间线的前 24 分钟几乎一样：")
    print(f"    告警 0 分、发现 9 分、判断 24 分——这部分没法压缩。")
    print()
    print(f"  分岔点在「判断之后做什么」：")
    print(f"    策略 A：先观察（第 41 分钟）→ 遏制（第 {a['mttc']} 分钟），"
          f"中间 {a['mttc']-41} 分钟")
    print(f"    策略 B：直接遏制（第 {b['mttc']} 分钟）")
    print()
    print(f"  这 {a['mttc']-b['mttc']} 分钟的差别，导致：")
    print(f"    感染台数 {b['hosts']} → {a['hosts']}（多 {a['hosts']-b['hosts']} 台）")
    print(f"    恢复时间 {b['mttr']} → {a['mttr']} 分钟（多 {a['mttr']-b['mttr']} 分钟）")
    print(f"    损失 {b['loss']:,.0f} → {a['loss']:,.0f} 元")

    # ---------- 断言 ----------
    rule("五、验收")
    checks = [
        ("两条时间线的 MTTD 相同（发现能力一样）", a["mttd"] == b["mttd"]),
        ("策略 A 的遏制时间明显更晚", a["mttc"] > b["mttc"] * 3),
        ("策略 A 感染更多机器", a["hosts"] > b["hosts"]),
        ("策略 B 的损失不到 A 的三分之一", b["loss"] < a["loss"] / 3),
        ("策略 B 恢复更快", b["mttr"] < a["mttr"]),
        ("观察阶段占了 A 的一半以上时间",
            (a["mttc"] - 41) > a["mttc"] * 0.5),
    ]
    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 「先观察」的代价是可以算出来的：")
    print(f"    {a['mttc']-b['mttc']} 分钟的观察，换来 {a['hosts']-b['hosts']} 台机器的感染")
    print(f"    和 {a['loss']-b['loss']:,.0f} 元的额外损失。")
    print("  · 观察不是错，错在「边观察边让攻击继续」。")
    print("    正确做法是：先隔离，然后在隔离环境里慢慢观察——")
    print("    机器摘了安全组，攻击者就进不来了，你有一整天时间分析。")
    print("  · MTTD 和 MTTR 要分开看。这条时间线里 MTTD 只占 9 分钟，")
    print("    真正决定损失的是「从判断到遏制」那一段。")
    print()
    warn("时间线的每一行都应该有「信息来源」。没有来源的时间线，"
         "复盘时无法判断「当时基于什么做的决定」。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
