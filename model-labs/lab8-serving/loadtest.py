#!/usr/bin/env python
"""实验八 · 第三步：压测。

不依赖 locust——用标准库的线程池就能测出 QPS 和分位延迟，
而且你能看清每一行代码在做什么。

用法：
    python lab8-serving/loadtest.py -n 2000 -c 20
    python lab8-serving/loadtest.py -n 5000 -c 50 --url http://localhost:8000/predict

看结果时注意：P50 和 P99 的差距比平均值重要得多。
P99 是 P50 的 20 倍，说明有慢路径，平均值会把这个信号完全掩盖掉。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import http.client
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

SAMPLE = {"features": [35.7, 42.2, 59.06, 1.0, 14.0]}


def worker(host, port, path, payload: bytes, n: int, timeout: float):
    """一个线程跑 n 个请求，复用同一条 TCP 连接。

    这一步很关键：如果每个请求都新建连接，你测到的主要是
    TCP 握手和 TIME_WAIT 的开销，而不是服务本身的处理能力。
    实测差别能有 10 倍以上。
    """
    out = []
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            conn.request("POST", path, body=payload,
                         headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            r.read()
            code = r.status
        except Exception:                  # noqa: BLE001
            code = 0
            conn.close()
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        out.append(((time.perf_counter() - t0) * 1000, code))
    conn.close()
    return out


def pct(vals, q):
    if not vals:
        return 0.0
    k = (len(vals) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000/predict")
    ap.add_argument("-n", "--requests", type=int, default=2000)
    ap.add_argument("-c", "--concurrency", type=int, default=20)
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--payload", help="自定义 JSON 请求体")
    args = ap.parse_args()

    payload = (args.payload or json.dumps(SAMPLE)).encode()

    # 先探活，避免对着没起来的服务打一堆超时
    try:
        with urllib.request.urlopen(args.url.replace("/predict", "/healthz"), timeout=3) as r:
            if r.status != 200:
                print(f"服务健康检查返回 {r.status}")
                return 1
    except Exception as e:                 # noqa: BLE001
        print(f"连不上 {args.url}：{e}")
        print("先在 lab8-serving 目录执行：uvicorn app:app --port 8000")
        return 1

    print(f"压测 {args.url}")
    print(f"总请求 {args.requests}，并发 {args.concurrency}\n")

    u = urlparse(args.url)
    # 按并发数分片：每个线程固定跑 n 个，最后补齐余数
    per = args.requests // args.concurrency
    extra = args.requests % args.concurrency
    chunks = [per + (1 if i < extra else 0) for i in range(args.concurrency)]

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(worker, u.hostname, u.port or 80, u.path,
                               payload, c, args.timeout) for c in chunks]
        results = []
        for f in futures:
            results.extend(f.result())
    wall = time.perf_counter() - t0

    lat = sorted(r[0] for r in results)
    codes = {}
    for _, c in results:
        codes[c] = codes.get(c, 0) + 1
    ok_n = codes.get(200, 0)
    err_n = args.requests - ok_n

    print(f"耗时        {wall:.2f}s")
    print(f"QPS         {args.requests/wall:.1f}")
    print(f"成功率      {ok_n/args.requests*100:.1f}%   （状态码分布：{codes}）")
    print(f"平均延迟    {statistics.mean(lat):.1f} ms")
    print(f"P50         {pct(lat,.5):.1f} ms")
    print(f"P90         {pct(lat,.9):.1f} ms")
    print(f"P95         {pct(lat,.95):.1f} ms")
    print(f"P99         {pct(lat,.99):.1f} ms")
    print(f"最大        {lat[-1]:.1f} ms")

    ratio = pct(lat, .99) / max(1e-6, pct(lat, .5))
    print()
    if ratio > 10:
        print(f"! P99 是 P50 的 {ratio:.0f} 倍：存在明显的长尾，平均值会掩盖它。")
        print("  常见原因：连接建立、GC、缓存未命中、线程池排队、日志同步写盘。")
    else:
        print(f"P99/P50 = {ratio:.1f}，长尾不严重。")

    if err_n:
        print(f"! 有 {err_n} 个请求失败，先看错误率再看延迟——错误率高时延迟数字没有意义。")

    print()
    print("怎么判断有没有到瓶颈：把并发从 1 逐步加到 50，各测一轮。")
    print("  · QPS 还在涨、延迟基本不变 → 没到瓶颈，可以继续加压")
    print("  · QPS 不涨了、延迟线性上升 → 已经饱和，再加并发只会让用户等更久")
    return 0 if err_n == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
