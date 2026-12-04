<!-- part: 第六部分　检测与响应：从告警到复盘 -->
# 第 21 章　审计日志：出事之后唯一的证据

前面二十章讲的都是「降低概率」。这一章开始讲「降低损失」。

两者的区别在事故之后会非常明显：

```text
有审计日志：知道谁在什么时候做了什么，能界定影响范围，能交代
没有审计日志：只知道「被入侵了」，其余全是猜测
```

## 21.1 审计日志和普通日志的区别

```text
普通日志    给开发调试用    格式自由，可随时改，保留几天
审计日志    给调查取证用    格式固定，只追加，保留数月到数年
```

审计日志有三个硬要求：

```text
① 不可篡改   应用只能写，不能改不能删
② 完整       关键操作一个都不能漏
③ 可关联     能用请求 ID 把一次操作串起来
```

## 21.2 记什么：四类事件

### 认证事件

```text
登录成功          谁、从哪、用什么方式
登录失败          这是暴力破解检测的原料
MFA 成功/失败
密码修改
账号锁定/解锁
Token 签发/刷新/吊销
```

### 授权事件

```text
权限变更          谁给谁加了什么角色
越权尝试          访问了不属于自己的资源
管理接口调用
```

### 数据事件

```text
批量查询          一次查了多少条
导出              导出了什么、多少行
删除
敏感字段访问      谁看了身份证号
```

### 管理事件

```text
配置变更
服务启停
部署发布
密钥轮换
```

## 21.3 每条日志包含什么

最小字段集：

```json
{
  "ts": "2026-12-03T14:23:11.482+08:00",
  "event": "auth.login",
  "result": "fail",
  "actor": {
    "id": "u_10231",
    "name": "alice",
    "ip": "203.0.113.45",
    "ua": "Mozilla/5.0 ..."
  },
  "target": {
    "type": "account",
    "id": "u_10231"
  },
  "request_id": "req_8f3a2b",
  "detail": { "reason": "bad_password", "attempt": 3 }
}
```

几个容易漏的字段：

| 字段 | 为什么重要 |
|---|---|
| `ts` 带时区 | 跨时区排查时，没有时区的时间是废的 |
| `request_id` | 把一次请求的所有日志串起来 |
| `result` | 成功和失败都要记，失败往往更重要 |
| `actor.ip` | 判断来源，注意要取真实 IP 不是代理 IP |
| `target` | 操作对象，用于界定影响范围 |

### 真实 IP 的问题

```text
用户 → CDN → Nginx → 应用
```

应用看到的 `remote_addr` 是 Nginx 的 IP。

需要从 `X-Forwarded-For` 取，但**这个头可以被伪造**：

```text
攻击者发：X-Forwarded-For: 1.2.3.4
如果应用直接取第一个，日志里就是假的
```

正确做法：只信任已知代理追加的那一段。

```nginx
# Nginx 层用 real_ip 模块还原
set_real_ip_from 10.0.0.0/8;        # 信任的内网
set_real_ip_from 172.16.0.0/12;
real_ip_header X-Forwarded-For;
real_ip_recursive on;               # 从右往左跳过可信代理
```

还原后，`$remote_addr` 就是真实客户端 IP，应用直接用它，不要自己解析 header。

## 21.4 不可篡改：怎么做到

### 方案一：写远端（最简单有效）

```bash
# rsyslog 同步转发
# /etc/rsyslog.d/50-forward.conf
*.* @@log-collector.internal:6514

# 用 TLS 加密传输
$DefaultNetstreamDriver gtls
$DefaultNetstreamDriverCAFile /etc/ssl/ca.pem
$ActionSendStreamDriverMode 1
```

应用只写本地缓冲，rsyslog 负责转发。本机被攻破时，攻击者删本地日志也没用——远端已经有了。

### 方案二：只追加权限

```bash
# 日志文件只能追加，不能删除或修改
chattr +a /var/log/app/audit.log

# 查看
lsattr /var/log/app/audit.log
# -----a-------------- /var/log/app/audit.log
```

`+a` 属性下，即使是 root 也只能追加，不能 `rm` 或覆盖。

::: warn chattr 不是万能的
攻击者拿到 root 后可以 `chattr -a` 去掉属性再删。

所以它只能防「误删」和「低权限攻击者」，防不住 root。

**真正的不可篡改只能靠「日志不在攻击者能控制的机器上」。**
:::

### 方案三：哈希链

每条日志包含前一条的哈希，形成链。删改任何一条，后面的哈希都对不上。

```python
import hashlib, json

class AuditChain:
    def __init__(self):
        self.prev = "0" * 64

    def append(self, event: dict) -> dict:
        event = dict(event)
        event["prev"] = self.prev
        raw = json.dumps(event, sort_keys=True, ensure_ascii=False)
        event["hash"] = hashlib.sha256(raw.encode()).hexdigest()
        self.prev = event["hash"]
        return event
```

验证时从头算一遍，任何一条被改都会断链。

这是「可证明未篡改」的方案，但实现成本高，一般只用于合规要求严格的场景。

## 21.5 存储与保留

```text
热数据   最近 7–30 天     ES / ClickHouse，可查询
温数据   1–6 个月         对象存储，按需加载
冷数据   6 个月–数年      归档存储，合规要求
```

保留期限看合规要求：

```text
等保二级    6 个月
等保三级    6 个月
PCI DSS     1 年（其中 3 个月可立即查询）
GDPR        没有固定期限，但要求「必要时」
```

## 21.6 一个完整的实现示例

```python
import json, time, uuid, logging
from datetime import datetime, timezone

audit_logger = logging.getLogger("audit")
audit_logger.setLevel(logging.INFO)
# 输出到 syslog，由 rsyslog 转发到远端
handler = logging.handlers.SysLogHandler(address=("/dev/log"))
audit_logger.addHandler(handler)

def audit(event: str, result: str, actor: dict, target: dict = None, **detail):
    record = {
        "ts": datetime.now(timezone.utc).astimezone().isoformat(),
        "event": event,
        "result": result,
        "actor": actor,
        "target": target or {},
        "request_id": getattr(g, "request_id", None) or str(uuid.uuid4()),
        "detail": detail,
    }
    audit_logger.info(json.dumps(record, ensure_ascii=False))


# 使用
@app.post("/login")
def login(req):
    user = verify(req.username, req.password)
    if not user:
        audit("auth.login", "fail",
              actor={"name": req.username, "ip": request.remote_addr, "ua": request.user_agent.string},
              reason="bad_password")
        return error(401)

    audit("auth.login", "success",
          actor={"id": user.id, "name": user.name, "ip": request.remote_addr,
                 "ua": request.user_agent.string},
          target={"type": "account", "id": user.id})
    return ok()
```

::: tip 审计日志不要用应用的主日志
```python
logging.info(f"user {uid} logged in")     # 混在业务日志里
```

问题：

```text
✗ 格式不统一，没法结构化查询
✗ 业务日志会被调低级别或关掉
✗ 保留策略不同（业务日志 7 天，审计要 6 个月）
```

审计日志应该有独立的 logger、独立的输出、独立的保留策略。
:::

## 21.7 查询：出事时怎么用

场景：怀疑某个账号被盗。

```bash
# ① 这个账号最近的所有操作
jq -c 'select(.actor.id=="u_10231")' audit.log | tail -50

# ② 从哪些 IP 登录过
jq -r 'select(.event=="auth.login" and .result=="success") | .actor.ip' audit.log \
  | sort | uniq -c | sort -rn

# ③ 有没有异常时间的登录（凌晨 2-5 点）
jq -r 'select(.event=="auth.login" and .result=="success") |
       select(.ts[11:13] | tonumber | . >= 2 and . <= 5) | .ts + " " + .actor.ip' audit.log
```

场景：怀疑数据被批量导出。

```bash
# 找导出量异常大的操作
jq -c 'select(.event=="data.export" and .detail.rows > 10000)' audit.log
```

场景：怀疑有越权尝试。

```bash
# 短时间内大量 403
jq -c 'select(.result=="forbidden")' audit.log | \
  jq -r '.actor.ip' | sort | uniq -c | sort -rn | head
```

## 21.8 告警：从日志到信号

审计日志不能只是「存着」，要能主动告警。

几条高价值的规则：

```text
① 同一账号 5 分钟内失败 10 次         → 暴力破解
② 同一 IP 1 小时内登录成功 5 个不同账号 → 撞库成功
③ 管理员在非工作时间登录              → 可疑
④ 单个账号 1 小时内导出 > 1 万行      → 数据外泄
⑤ 权限变更（尤其是加管理员）          → 需要确认
⑥ 敏感字段访问量突增                  → 内部威胁或已被入侵
```

第 ② 条特别有价值：**撞库成功的特征是「一个 IP 打很多账号，且有几个成功」。**

## 21.9 一个常见的失败模式

```text
① 上线审计日志，全量记录
② 日志量太大，磁盘告警
③ 调低级别或缩短保留
④ 关键事件也丢了
⑤ 出事时发现没数据
```

避免方式：

```text
✓ 分级记录：关键事件全量，普通操作采样
✓ 容量规划：按「每秒事件数 × 平均大小 × 保留天数」算
✓ 定期演练：随机抽一个时间点，试着回答「当时发生了什么」
```

最后一条最有效：**如果你没法回答「上周三下午三点谁改了配置」，说明审计日志是失效的。**

## 小结

- 审计日志的三个硬要求：不可篡改、完整、可关联
- 记四类事件：认证、授权、数据、管理
- `request_id` 是把一次操作串起来的关键
- 真实 IP 要从可信代理还原，不能直接读 header
- 不可篡改最有效的方案是「写远端」，本机怎么保护都有限
- 审计日志要用独立 logger，不要混在业务日志里
- 告警规则里「一个 IP 登录多个账号」价值最高
- 定期演练：能不能回答「上周三谁改了什么」

下一章讲检测规则怎么写。
