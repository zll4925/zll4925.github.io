#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验二：JWT 的三个验证缺陷。

不实现攻击工具，只对比「三种错误实现」和「一种正确实现」的行为差异。
所有 token 都在本进程内生成，不涉及任何真实系统。

对应第 2 章 2.4 节。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


SECRET = b"server-side-secret-key-32bytes!!"


# ---------------------------------------------------------------- JWT 基础
def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_dec(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def sign_hs256(header: dict, payload: dict, key: bytes = SECRET) -> str:
    h = b64u(json.dumps(header, separators=(",", ":")).encode())
    p = b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(key, f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{b64u(sig)}"


def issue(user: str, role: str, ttl: int = 3600) -> str:
    now = int(time.time())
    return sign_hs256(
        {"alg": "HS256", "typ": "JWT"},
        {"sub": user, "role": role, "iat": now, "exp": now + ttl},
    )


# ---------------------------------------------------------------- 四种验证器
def verify_naive(token: str):
    """缺陷一：不检查 header 里的 alg，直接按 HS256 验签。

    看起来「只支持 HS256」，实际上 header 里的 alg 被完全忽略，
    攻击者把 alg 改成 none 也照样按 HS256 验——但更糟的实现会直接放行。
    """
    try:
        h, p, s = token.split(".")
    except ValueError:
        return None, "malformed"

    header = json.loads(b64u_dec(h))

    # 缺陷：如果 alg 是 none，就不验签
    if header.get("alg") == "none":
        return json.loads(b64u_dec(p)), "accepted(alg=none)"

    expect = b64u(hmac.new(SECRET, f"{h}.{p}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expect, s):
        return None, "bad signature"
    return json.loads(b64u_dec(p)), "accepted"


def verify_no_exp(token: str):
    """缺陷二：验签正确，但不检查 exp。

    这是最常见的实现疏漏——签名是对的，但 token 永不过期。
    """
    try:
        h, p, s = token.split(".")
    except ValueError:
        return None, "malformed"

    expect = b64u(hmac.new(SECRET, f"{h}.{p}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expect, s):
        return None, "bad signature"

    return json.loads(b64u_dec(p)), "accepted(ignored exp)"


def verify_trust_alg(token: str):
    """缺陷三：根据 header 里的 alg 选择验证算法。

    这是「算法混淆」的根源：header 说用什么，就用什么。
    """
    try:
        h, p, s = token.split(".")
    except ValueError:
        return None, "malformed"

    header = json.loads(b64u_dec(h))
    alg = header.get("alg", "HS256")

    if alg == "none":
        return json.loads(b64u_dec(p)), "accepted(alg=none)"
    if alg == "HS256":
        expect = b64u(hmac.new(SECRET, f"{h}.{p}".encode(), hashlib.sha256).digest())
        if hmac.compare_digest(expect, s):
            return json.loads(b64u_dec(p)), "accepted"
        return None, "bad signature"
    return None, f"unsupported alg {alg}"


def verify_strict(token: str):
    """正确实现：强制算法、校验 exp、恒定时间比较。"""
    try:
        h, p, s = token.split(".")
    except ValueError:
        return None, "malformed"

    header = json.loads(b64u_dec(h))

    # ① 算法必须是白名单里的，不看 header 说什么就用什么
    if header.get("alg") != "HS256":
        return None, f"rejected alg={header.get('alg')}"

    # ② 验签
    expect = b64u(hmac.new(SECRET, f"{h}.{p}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expect, s):
        return None, "bad signature"

    payload = json.loads(b64u_dec(p))

    # ③ 校验过期
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < time.time():
        return None, "expired"

    return payload, "accepted"


# ---------------------------------------------------------------- 构造测试用例
def make_none_token(user="alice", role="admin") -> str:
    """header 里写 alg=none，签名段留空。"""
    h = b64u(json.dumps({"alg": "none", "typ": "JWT"}, separators=(",", ":")).encode())
    p = b64u(json.dumps({"sub": user, "role": role}, separators=(",", ":")).encode())
    return f"{h}.{p}."


def make_tampered_token() -> str:
    """拿一个合法的普通用户 token，改 payload 里的 role，签名不变。"""
    good = issue("bob", "user")
    h, p, s = good.split(".")
    payload = json.loads(b64u_dec(p))
    payload["role"] = "admin"
    p2 = b64u(json.dumps(payload, separators=(",", ":")).encode())
    return f"{h}.{p2}.{s}"


def make_expired_token() -> str:
    return issue("carol", "user", ttl=-60)


def main():
    rule("JWT 的三个验证缺陷：正确实现 vs 错误实现")
    print("  所有 token 在本进程内生成，不涉及任何真实系统。\n")

    verifiers = [
        ("不校验 alg", verify_naive),
        ("不校验 exp", verify_no_exp),
        ("信任 header 的 alg", verify_trust_alg),
        ("严格实现", verify_strict),
    ]

    cases = [
        ("正常 token", issue("alice", "user")),
        ("alg=none", make_none_token()),
        ("篡改 role", make_tampered_token()),
        ("已过期", make_expired_token()),
    ]

    # ---------- 行为矩阵 ----------
    rule("一、四种验证器 × 四种 token")
    print("  单元格是验证结果：接受 / 拒绝\n")

    rows = []
    detail = {}
    for vname, fn in verifiers:
        row = [vname]
        for cname, tok in cases:
            payload, reason = fn(tok)
            row.append("接受" if payload else "拒绝")
            detail[(vname, cname)] = (payload, reason)
        rows.append(row)

    table(["验证器"] + [c[0] for c in cases], rows,
          aligns=["l", "l", "l", "l", "l"])

    # ---------- 逐条分析 ----------
    rule("二、每条缺陷的实际后果")

    p, r = detail[("不校验 alg", "alg=none")]
    print(f"  · 不校验 alg + alg=none token → {'接受' if p else '拒绝'}（{r}）")
    if p:
        print(f"    攻击者不需要密钥，就能构造任意身份的 token：role={p.get('role')}")

    p, r = detail[("不校验 exp", "已过期")]
    print(f"\n  · 不校验 exp + 过期 token → {'接受' if p else '拒绝'}（{r}）")
    if p:
        print(f"    用户登出、改密码、被禁用，旧 token 仍然有效")

    p, r = detail[("信任 header 的 alg", "alg=none")]
    print(f"\n  · 信任 alg + alg=none token → {'接受' if p else '拒绝'}（{r}）")

    # ---------- 断言 ----------
    rule("三、验收")

    checks = []

    # 严格实现：四种全拒（除了正常 token）
    strict_ok = all(
        (detail[("严格实现", c)][0] is not None) == (c == "正常 token")
        for c, _ in cases
    )
    checks.append(("严格实现只接受正常 token", strict_ok))

    # 不校验 alg 的实现会接受 alg=none
    naive_bad = detail[("不校验 alg", "alg=none")][0] is not None
    checks.append(("不校验 alg → 接受 alg=none", naive_bad))

    # 不校验 exp 的实现会接受过期 token
    noexp_bad = detail[("不校验 exp", "已过期")][0] is not None
    checks.append(("不校验 exp → 接受过期 token", noexp_bad))

    # 篡改 payload 后签名必然失配，所有实现都该拒绝
    tamper_all_reject = all(
        detail[(v, "篡改 role")][0] is None for v, _ in verifiers
    )
    checks.append(("篡改 payload → 全部拒绝", tamper_all_reject))

    # 信任 alg 的实现会接受 alg=none
    trust_bad = detail[("信任 header 的 alg", "alg=none")][0] is not None
    checks.append(("信任 header alg → 接受 alg=none", trust_bad))

    passed = 0
    for name, good in checks:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 篡改 payload 一定失败，因为签名覆盖了它。")
    print("    所以 JWT 的问题从来不是「签名能被伪造」，而是「验证器写错了」。")
    print("  · alg=none 是历史遗留的调试特性，现代库默认禁用。")
    print("    但只要自己手写验证，就很容易漏掉这一步。")
    print("  · 正确实现的三条铁律：")
    print("      ① 算法白名单，不看 header 说什么")
    print("      ② 必须校验 exp，且 exp 必须是整数")
    print("      ③ 恒定时间比较签名")
    print()
    warn("JWT 签发后无法撤销。要支持登出，必须加黑名单或短过期 + 刷新令牌。")
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
