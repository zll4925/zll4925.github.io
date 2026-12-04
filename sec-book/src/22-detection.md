# 第 22 章　检测：从日志里捞出那一条

上一章讲怎么「记下来」。这一章讲怎么「看出来」。

检测的核心矛盾是：**日志太多，真实攻击太少。**

```text
一天 1000 万条日志
真实攻击可能只有 3 次
检测规则如果误报率高，分析员会在第三天开始忽略告警
```

所以检测规则的设计目标不是「检出所有攻击」，而是「**在可接受的误报率下，检出高价值的攻击**」。

## 22.1 三个层次的检测

```text
第 1 层  基于特征    正则匹配已知的恶意模式      准确率高，只能抓已知
第 2 层  基于行为    统计异常（频率、时间、量）  能抓未知，误报多
第 3 层  基于情报    已知的恶意 IP / 哈希       准确率高，覆盖面窄
```

好的检测体系三层都要有。

## 22.2 暴力破解：最经典的检测

特征很明显：

```text
同一账号，短时间多次失败
同一 IP，短时间尝试多个账号
失败后紧跟一次成功
```

```python
from collections import defaultdict
from datetime import datetime, timedelta

def detect_bruteforce(events, window=300, threshold=10):
    """events: [(ts, ip, user, result)]"""
    alerts = []

    # 按 (ip, user) 统计窗口内的失败次数
    buckets = defaultdict(list)
    for ts, ip, user, result in events:
        if result == "fail":
            buckets[(ip, user)].append(ts)

    for (ip, user), times in buckets.items():
        times.sort()
        for i in range(len(times)):
            window_end = times[i] + timedelta(seconds=window)
            cnt = sum(1 for t in times[i:] if t <= window_end)
            if cnt >= threshold:
                alerts.append({
                    "type": "bruteforce",
                    "ip": ip,
                    "user": user,
                    "count": cnt,
                    "first": times[i].isoformat(),
                })
                break

    return alerts
```

### 更有效的变体：撞库

暴力破解打一个账号，撞库打很多账号。

```python
def detect_credential_stuffing(events, window=3600, distinct=5):
    """同一 IP 在窗口内登录成功超过 distinct 个不同账号"""
    by_ip = defaultdict(list)
    for ts, ip, user, result in events:
        if result == "success":
            by_ip[ip].append((ts, user))

    alerts = []
    for ip, items in by_ip.items():
        items.sort()
        for i in range(len(items)):
            end = items[i][0] + timedelta(seconds=window)
            users = {u for t, u in items[i:] if t <= end}
            if len(users) >= distinct:
                alerts.append({
                    "type": "credential_stuffing",
                    "ip": ip,
                    "accounts": len(users),
                    "sample": sorted(users)[:5],
                })
                break
    return alerts
```

**这个规则的价值极高**：正常用户不会在一个小时内从同一个 IP 登录 5 个不同账号（除非是 NAT 后面的大公司，所以阈值要按场景调）。

## 22.3 异常登录

```text
✓ 从未出现过的国家/地区
✓ 凌晨 2–5 点的管理后台登录
✓ 登录后立即执行敏感操作
✓ 同一账号在两个相距很远的地点短时间内登录（不可能旅行）
```

「不可能旅行」的判定：

```python
from math import radians, sin, cos, asin, sqrt

def distance_km(lat1, lon1, lat2, lon2):
    R = 6371
    dlat, dlon = radians(lat2-lat1), radians(lon2-lon1)
    a = sin(dlat/2)**2 + cos(radians(lat1))*cos(radians(lat2))*sin(dlon/2)**2
    return 2 * R * asin(sqrt(a))

def impossible_travel(logins, max_speed_kmh=900):
    """logins: [(ts, lat, lon, ip)] 按时间排序"""
    alerts = []
    for a, b in zip(logins, logins[1:]):
        dt = (b[0] - a[0]).total_seconds() / 3600
        if dt <= 0:
            continue
        d = distance_km(a[1], a[2], b[1], b[2])
        if d / dt > max_speed_kmh:
            alerts.append({
                "type": "impossible_travel",
                "from": a[3], "to": b[3],
                "km": round(d), "hours": round(dt, 2),
                "kmh": round(d/dt),
            })
    return alerts
```

`900 km/h` 是客机巡航速度的上限。超过它，要么是 VPN，要么是账号被盗。

## 22.4 权限提升

```text
✓ 普通账号被加入管理员组
✓ ServiceAccount 被绑定到 cluster-admin
✓ sudo 执行了从未执行过的命令
✓ 创建了新的 UID 0 账号
```

K8s 的检测：

```yaml
# 审计日志里找 RoleBinding 的创建
- level: Request
  resources:
  - group: rbac.authorization.k8s.io
    resources: ["rolebindings", "clusterrolebindings"]
  verbs: ["create", "update", "patch"]
```

Linux 侧：

```bash
# 检测 UID 0 账号的创建
ausearch -k identity -ts recent | grep "uid=0"

# 检测 sudo 的异常命令
journalctl -u sudo | grep "COMMAND=" | awk -F'COMMAND=' '{print $2}' | sort | uniq -c
```

## 22.5 数据外泄

```text
✓ 单次查询返回行数异常大
✓ 导出接口调用频率突增
✓ 敏感表被非业务账号访问
✓ 出站流量突增（尤其是到陌生 IP）
```

```python
def detect_bulk_export(events, threshold=10000, window=3600):
    """events: [(ts, user, rows, endpoint)]"""
    by_user = defaultdict(list)
    for ts, user, rows, ep in events:
        if rows > 0:
            by_user[user].append((ts, rows, ep))

    alerts = []
    for user, items in by_user.items():
        items.sort()
        for i in range(len(items)):
            end = items[i][0] + timedelta(seconds=window)
            total = sum(r for t, r, _ in items[i:] if t <= end)
            if total >= threshold:
                alerts.append({"type": "bulk_export", "user": user, "rows": total})
                break
    return alerts
```

## 22.6 Sigma：让规则可移植

Sigma 是一个「通用的检测规则格式」，可以转换成 Splunk、Elastic、QRadar 等各家查询语言。

```yaml
title: Multiple Failed Logins Followed by Success
id: 8f3a2b1c-4d5e-6f70-8192-a3b4c5d6e7f8
status: experimental
description: 同一账号在短时间内多次失败后成功，可能是暴力破解成功
logsource:
  product: linux
  service: sshd
detection:
  selection_fail:
    message|contains: "Failed password"
  selection_success:
    message|contains: "Accepted publickey"
  timeframe: 10m
  condition: selection_fail | count() by src_ip > 10 and selection_success
level: high
tags:
  - attack.credential_access
  - attack.t1110
```

`tags` 里的 `attack.t1110` 是 MITRE ATT&CK 的编号——它把检测规则和攻击技术对应起来，方便评估「我覆盖了哪些攻击手法」。

## 22.7 误报：检测的真正成本

一条规则的「准确率 99%」听起来很好，但如果一天有 100 万条日志：

```text
99% 准确 → 1 万条误报 → 分析员直接忽略所有告警
```

所以设计规则时要算「每天会产生多少告警」。

```text
每日告警数 = 事件量 × 触发率
```

经验值：

```text
每天 < 10 条     可接受，会认真看
每天 10–50 条    需要分级，只看高危
每天 > 100 条    一定会被忽略
```

### 降低误报的手段

```text
① 加白名单      已知的扫描器、监控探针、内部 IP
② 提高阈值      从 5 次提到 10 次
③ 组合条件      不只看失败次数，还要看「失败后是否成功」
④ 分级         低置信度的只记录不告警
```

第 ③ 条最有效：**「10 次失败」单独看误报很多（用户忘了密码），但「10 次失败 + 第 11 次成功」几乎一定是攻击。**

## 22.8 覆盖度：你防住了哪些攻击

用 MITRE ATT&CK 的框架自评：

| 阶段 | 技术 | 有检测吗 |
|---|---|---|
| 初始访问 | 弱口令 | 暴力破解规则 |
| 初始访问 | 钓鱼 | 邮件网关日志 |
| 执行 | 命令执行 | 进程审计 |
| 持久化 | 定时任务 | cron 变更监控 |
| 持久化 | SSH 公钥 | authorized_keys 监控 |
| 提权 | sudo 滥用 | sudo 日志 |
| 横向 | SSH 跳转 | 异常连接 |
| 收集 | 批量查询 | 数据量异常 |
| 外泄 | 大流量出站 | 流量基线 |

**没有检测的阶段，就是攻击者可以「安静工作」的空间。**

## 22.9 一个最小可用的规则集

如果只能写十条规则：

```text
1. 同一账号 5 分钟失败 10 次
2. 同一 IP 1 小时登录 5 个不同账号（撞库成功）
3. 不可能旅行
4. 新增 UID 0 账号
5. authorized_keys 被修改
6. sudo 执行了从未出现过的命令
7. 单账号 1 小时导出 > 1 万行
8. 数据库被非业务账号访问
9. 出站流量超过基线 3 倍
10. 审计日志服务停止
```

第 10 条最容易被忽略，也最重要：**攻击者拿到 root 后第一件事往往是关掉日志。**

检测「日志停止」的方法：

```bash
# 日志平台侧：超过 N 分钟没收到某台机器的日志就告警
```

## 小结

- 检测的矛盾：日志太多，攻击太少
- 三层：特征、行为、情报
- 暴力破解和撞库要分开检测，撞库的「一个 IP 多个账号」价值最高
- 不可能旅行用速度判断（>900 km/h）
- Sigma 让规则可移植，MITRE ATT&CK 用来评估覆盖度
- 误报是检测的真正成本，一天超过 100 条告警就会被忽略
- 「失败 N 次 + 成功」比「失败 N 次」准确得多
- 一定要检测「日志停止」本身

下一章讲：**真的被入侵了，怎么办。**
