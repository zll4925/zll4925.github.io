"""model-labs 公共工具。

只做三件事：终端着色、依赖检查、合成数据生成。
刻意不引入额外依赖——除了 numpy 之外都在函数内部 import，
这样任何一个实验单独拷走也能跑。
"""
from __future__ import annotations

import sys

# ---------------------------------------------------------------- 终端着色
_C = {"g": "\033[32m", "y": "\033[33m", "r": "\033[31m",
      "b": "\033[36m", "d": "\033[2m", "0": "\033[0m"}
if not sys.stdout.isatty():          # 重定向到文件或 IDE 时不输出转义码
    _C = {k: "" for k in _C}


def ok(msg: str) -> None:
    print(f"{_C['g']}✓{_C['0']} {msg}")


def warn(msg: str) -> None:
    print(f"{_C['y']}!{_C['0']} {msg}")


def err(msg: str) -> None:
    print(f"{_C['r']}✗{_C['0']} {msg}")


def head(msg: str) -> None:
    print(f"\n{_C['b']}━━ {msg} ━━{_C['0']}")


def dim(msg: str) -> str:
    return f"{_C['d']}{msg}{_C['0']}"


def table(rows, headers=None) -> None:
    """极简表格输出，避免为了打印一张表引入 tabulate。"""
    rows = [[str(c) for c in r] for r in rows]
    if headers:
        rows = [[str(h) for h in headers]] + rows
    if not rows:
        return
    widths = [max(_w(r[i]) for r in rows) for i in range(len(rows[0]))]
    for n, r in enumerate(rows):
        line = "  ".join(c + " " * (widths[i] - _w(c)) for i, c in enumerate(r))
        if n == 0 and headers:
            print(_C["b"] + line + _C["0"])
            print("  ".join("-" * w for w in widths))
        else:
            print(line)


def _w(s: str) -> int:
    """中文按 2 个字符宽度计算，保证表格不错位。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in s)


# ---------------------------------------------------------------- 依赖检查
def need(*mods: str, hint: str = "") -> None:
    """检查依赖，缺了就给出安装命令并退出（而不是抛一堆 traceback）。"""
    missing = []
    for m in mods:
        try:
            __import__(m)
        except ImportError:
            missing.append(m)
    if not missing:
        return
    err("缺少依赖：" + ", ".join(missing))
    print("  安装：pip install " + " ".join(_PIP_NAME.get(m, m) for m in missing))
    if hint:
        print("  " + hint)
    sys.exit(1)


_PIP_NAME = {"sklearn": "scikit-learn", "yaml": "pyyaml", "cv2": "opencv-python",
             "faiss": "faiss-cpu", "PIL": "pillow"}


# ---------------------------------------------------------------- 合成数据
def synth_tabular(n: int = 1200, seed: int = 42):
    """造一份"像真实业务"的脏表：有缺失、有异常值、有高基数类别、有泄漏风险列。

    不依赖 Kaggle，离线也能做实验一。字段设计对应电商用户流失场景。
    """
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    age = rng.normal(34, 9, n).clip(16, 80)
    tenure = rng.gamma(2.0, 8.0, n).clip(0, 120)          # 在网月数
    monthly = rng.lognormal(4.2, 0.5, n).clip(9, 300)      # 月费
    tickets = rng.poisson(1.2, n)                          # 工单数
    logins = rng.poisson(14, n)                            # 月登录次数
    plan = rng.choice(["basic", "standard", "premium", "enterprise"],
                      n, p=[.35, .35, .22, .08])
    channel = rng.choice(["app", "web", "agent", "store"], n, p=[.42, .33, .18, .07])
    city = rng.choice([f"city_{i:02d}" for i in range(1, 26)], n)   # 高基数
    coupon = rng.choice(["", "SAVE10", "NEW20", "VIP30"], n, p=[.6, .18, .14, .08])

    # 真实信号：在网短、工单多、登录少、月费高 → 更容易流失
    # 系数刻意调大，保证「清洗」带来的收益能被观察到（否则噪音会盖过信号）
    # 最后一个交互项是故意加的：高价套餐 + 多工单 = 强烈流失信号。
    # 线性模型抓不到这种「相乘」关系，树模型和衍生特征能——这正是实验一想让你看见的。
    logit = (-0.09 * tenure + 0.55 * tickets - 0.075 * logins
             + 0.008 * monthly + (plan == "basic") * 0.9
             + 0.40 * tickets * (monthly > 80) - 1.5)
    p = 1 / (1 + np.exp(-logit))
    churn = (rng.random(n) < p).astype(int)

    df = pd.DataFrame({
        "user_id": [f"U{i:06d}" for i in range(n)],
        "age": age.round(1), "tenure_months": tenure.round(1),
        "monthly_fee": monthly.round(2), "tickets_30d": tickets,
        "logins_30d": logins, "plan": plan, "channel": channel,
        "city": city, "coupon_code": coupon,
        # 缺失 68% 的列：填 0 会把「没参加活动」误当成「活动效果差」
        "last_campaign": np.where(rng.random(n) < .32, rng.integers(0, 6, n), np.nan),
        # 泄漏列：这是流失之后才产生的记录，训练时绝对不能进特征
        "cancel_reason": np.where(churn == 1, rng.choice(["price", "service", "moved"], n), ""),
        "churn": churn,
    })

    # 人为制造脏数据。注意 logins / tickets 的缺失：填 0 等于把「未知」当成「不活跃」，
    # 这会直接把样本推向「高流失风险」，所以基线分数会被拉低——这就是要清洗的理由。
    for col, ratio in [("age", .10), ("monthly_fee", .06), ("logins_30d", .12),
                       ("tickets_30d", .08), ("city", .12)]:
        idx = rng.choice(n, int(n * ratio), replace=False)
        df.loc[idx, col] = np.nan
    df.loc[rng.choice(n, 5, replace=False), "monthly_fee"] = 99999   # 异常值
    df = pd.concat([df, df.sample(20, random_state=seed)], ignore_index=True)  # 重复行
    return df


def synth_text_corpus(n_docs: int = 12, seed: int = 0):
    """给 RAG 实验用的迷你知识库：运维文档风格，含标题层级。"""
    topics = [
        ("磁盘空间告警处理", ["df -h 查看挂载点使用率", "du -sh * 定位大目录",
                              "lsof +L1 找已删除但被占用的文件", "日志轮转 logrotate 配置"]),
        ("CPU 使用率过高排查", ["top 按 P 排序看进程", "pidstat -u 1 看单进程",
                                "perf top 看热点函数", "确认是 us 高还是 sy 高"]),
        ("内存不足与 OOM", ["free -h 看 available 而非 free", "dmesg | grep -i oom 找被杀进程",
                            "检查容器 memory limit", "slabtop 看内核占用"]),
        ("Kubernetes Pod 一直 Pending", ["kubectl describe pod 看 Events", "检查资源 requests 是否超过节点可分配",
                                          "检查 nodeSelector 与污点容忍", "查看 PVC 是否绑定成功"]),
        ("数据库连接池耗尽", ["现象是 CPU 不高但请求排队", "show processlist 看 Sleep 连接",
                              "检查连接是否泄漏未关闭", "调大 pool 前先修泄漏"]),
        ("HTTPS 证书过期", ["openssl s_client -connect 查看有效期", "确认证书链完整",
                            "acme.sh 自动续期", "续期后 reload 而非 restart"]),
        ("DNS 解析失败", ["dig +trace 逐级查询", "检查 /etc/resolv.conf",
                          "确认 search domain 与 ndots", "内网域名是否走了外部 DNS"]),
        ("服务 502 错误", ["502 表示网关连不上上游", "检查上游进程是否存活",
                           "确认 upstream 端口与健康检查", "看 nginx error.log"]),
    ]
    docs = []
    for i in range(n_docs):
        title, points = topics[i % len(topics)]
        body = "\n".join(f"{j+1}. {p}。" for j, p in enumerate(points))
        docs.append({
            "id": f"doc{i:02d}",
            "title": f"{title}（案例 {i//len(topics)+1}）",
            "text": f"# {title}\n\n适用场景：生产环境出现{title}时按以下顺序排查。\n\n{body}\n\n"
                    f"经验：先看现象再看指标，不要一上来就重启服务。",
        })
    return docs
