# 第 2 章　认证：你怎么证明你是你

认证（Authentication）回答一个问题：**你是谁。**

这个问题听起来简单，但它是所有安全的基础。如果认证能被绕过，后面所有的授权、审计、加密都没有意义——因为攻击者已经是你了。

这一章讲三件事：密码怎么存、第二因素怎么加、会话怎么管。

## 2.1 密码存储：为什么 MD5 是错的

先说结论：**不要自己设计密码存储，用 bcrypt / scrypt / Argon2。**

原因不是「这些算法更复杂」，而是它们解决了一个 MD5 解决不了的问题：**计算速度。**

### 哈希函数的两个用途

哈希函数在密码学里有两个完全相反的用途：

```text
用途一：完整性校验   → 希望越快越好（校验文件、算校验和）
用途二：密码存储     → 希望越慢越好（拖慢暴力破解）
```

MD5、SHA-1、SHA-256 属于第一类。它们被设计成极快——现代 CPU 上一秒能算几亿次 SHA-256。

这意味着什么？

```text
一个 8 位纯数字密码，共 1 亿种组合
SHA-256 一秒能算 10 亿次
→ 穷举全部组合不到 0.1 秒
```

即使加了盐（salt），盐只防止「彩虹表预计算」和「相同密码批量识别」，**不防止针对单个哈希的暴力破解**。攻击者拿到 `hash = SHA256(salt + password)`，仍然可以逐个猜密码，每次都重新算一遍 `SHA256(salt + 猜测)`，一秒几亿次。

### 慢哈希的设计思路

bcrypt、scrypt、Argon2 的思路是：**故意让每次计算变慢。**

| 算法 | 抗 GPU | 内存硬 | 可调参数 | 推荐度 |
|---|---|---|---|---|
| MD5 / SHA-256 | 否 | 否 | 无 | 禁止用于密码 |
| PBKDF2 | 一般 | 否 | 迭代次数 | 合规场景可用 |
| bcrypt | 较好 | 否 | cost（2^cost 轮） | 推荐 |
| scrypt | 好 | 是 | N, r, p | 推荐 |
| Argon2id | 最好 | 是 | 内存、时间、并行度 | 首选 |

「内存硬」是关键：bcrypt 只需要几 KB 内存，GPU 可以并行跑几千个；Argon2 需要几十 MB 内存，GPU 的显存很快就被占满，并行度上不去。

### cost 参数怎么选

bcrypt 的 cost 是 2 的指数：`cost=10` 表示 2^10 = 1024 轮。

选法：**让单次哈希耗时在 50–200ms 之间。**

```python
import bcrypt, time

for cost in (10, 11, 12, 13, 14):
    t = time.perf_counter()
    bcrypt.hashpw(b"password", bcrypt.gensalt(rounds=cost))
    print(f"cost={cost}  {(time.perf_counter()-t)*1000:.0f} ms")
```

在一台普通笔记本上大致是：

```text
cost=10   60 ms
cost=11  120 ms
cost=12  240 ms
cost=13  480 ms
cost=14  960 ms
```

`cost=12`（约 240ms）是常见选择：用户登录感知不到，攻击者每秒只能试 4 次。

::: warn 别把 cost 设得太高
有人觉得「越慢越安全」，把 cost 设到 16，单次哈希 15 秒。

结果是登录接口被自己打垮：100 个用户同时登录，CPU 直接打满。而且这成了一个**拒绝服务漏洞**——攻击者只要发 100 个登录请求，就能让你的服务不可用。

安全措施本身也会成为攻击面。
:::

### 加盐的正确做法

盐必须是**每个用户独立、随机、足够长**的。

```text
错误：全局固定盐       hash = bcrypt(password + "mysalt")
错误：盐太短           4 字节，可枚举
错误：盐存在客户端     前端算完再传
正确：随机 16 字节，和哈希一起存
```

bcrypt 的 `gensalt()` 会自动生成 16 字节随机盐，并把盐嵌在结果字符串里：

```text
$2b$12$R9h/cIPz0gi.URNNX3kh2OPST9/PgBkqquzi.Ss7KIUgO2t0jWMUW
 │  │  └──────────────────────┬──────────────────────────┘
 │  │                    盐 + 哈希（60 字符）
 │  └─ cost = 12
 └─ 版本 2b
```

所以数据库里只需要存这一个字段，不需要单独的 salt 列。

### 时序攻击：一个容易被忽略的细节

比较哈希时，如果用普通的字符串比较：

```python
if stored_hash == computed_hash:   # 错误
    return True
```

大多数语言的 `==` 会在第一个不同的字符处返回。攻击者可以通过测量响应时间，逐字节猜出正确的哈希。

正确做法是用**恒定时间比较**：

```python
import hmac
if hmac.compare_digest(stored_hash, computed_hash):   # 正确
    return True
```

实际影响有多大？在本地网络里，每次比较的差异是纳秒级，很难测量。但如果攻击者能发大量请求做统计，理论上可行。

**这是一条「知道就好」的规则**：成本几乎为零，做了没坏处。

## 2.2 账号枚举：登录接口的第一个坑

看这两个响应：

```text
POST /login  {"user":"alice","pass":"wrong"}
→ 401 {"error":"密码错误"}

POST /login  {"user":"nobody","pass":"wrong"}
→ 401 {"error":"用户不存在"}
```

看起来很友好，实际上泄露了信息：**攻击者可以批量判断哪些用户名是有效的。**

有了有效用户名列表，撞库的成功率会高一个数量级——因为不需要浪费尝试在不存在账号上。

正确做法是统一响应：

```text
两种情况都返回：401 {"error":"用户名或密码错误"}
```

而且响应时间也要一致。如果「用户不存在」直接返回，而「密码错误」要算一次 bcrypt，两者耗时差 200ms，一样能枚举。

```python
# 用户不存在时也做一次假哈希，保证耗时一致
user = db.find(username)
if user is None:
    bcrypt.hashpw(b"dummy", DUMMY_HASH)   # 消耗同样的时间
    return error_401()
```

同样的坑还出现在：

- **注册接口**：「该用户名已被占用」= 账号枚举
- **密码重置**：「重置邮件已发送到您的邮箱」是对的；「该邮箱未注册」是错的
- **忘记用户名**：同上

::: tip 枚举的变体
除了响应内容，还有几个泄露渠道：

- **HTTP 状态码**：存在返回 401，不存在返回 404
- **响应长度**：错误信息长短不同
- **重定向**：存在时跳转到 `/login?err=1`，不存在时停在原地
- **Cookie**：失败时是否设置 session

修的时候要四个一起看。
:::

## 2.3 多因素认证：加一道不共享的秘密

密码的问题在于它是**共享秘密**——你知道，服务器也知道，任何一方泄露都完蛋。

多因素认证（MFA）加的是**不同类型的证据**：

```text
你知道的  密码、PIN
你拥有的  手机、硬件令牌、证书
你是什么  指纹、人脸
```

「不同类型」是关键。密码 + 密保问题不算 MFA，因为两者都是「你知道的」。

### TOTP：最实用的选择

TOTP（Time-based One-Time Password）是现在最主流的方案：Google Authenticator、Authy、1Password 用的都是它。

原理很简单：

```text
密钥 K（注册时生成，双方共享，Base32 编码）
counter = floor(当前 Unix 时间 / 30)
OTP = HMAC-SHA1(K, counter) 截断成 6 位数字
```

验证时，服务端用同样的算法算一遍，允许前后各 1 个时间窗（共 90 秒）的偏差。

```python
import hmac, hashlib, struct, time, base64

def totp(secret_b32, t=None, digits=6, period=30):
    key = base64.b32decode(secret_b32)
    counter = int((t or time.time()) // period)
    msg = struct.pack(">Q", counter)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    off = h[-1] & 0x0F
    code = struct.unpack(">I", h[off:off+4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)
```

TOTP 的安全边界：

| 能防 | 不能防 |
|---|---|
| 密码泄露后的直接登录 | 实时钓鱼（用户把验证码输给假站） |
| 撞库 | 中间人代理（攻击者实时转发） |
| 离线暴力破解 | 手机被控 |

对绝大多数场景，TOTP 已经把「密码泄露 = 账号丢失」变成「密码泄露 ≠ 账号丢失」，性价比极高。

### 防重放：验证码只能用一次

TOTP 有一个容易被忽略的问题：**在 30 秒窗口内，同一个验证码可以重复使用。**

如果攻击者通过钓鱼拿到了一个验证码，他可以在窗口内重放。

修法：服务端记录「已经用过的 (用户, 时间窗)」，用过就拒绝。

```python
key = f"totp:used:{user_id}:{counter}"
if redis.set(key, 1, nx=True, ex=90) is False:
    return reject("验证码已使用")
```

### 恢复码：别忘了出口

用户丢了手机怎么办？

必须有恢复机制，否则就是「手机丢了 = 账号永久锁死」。常见做法是注册时生成 10 个一次性恢复码，让用户保存。

这里有个坑：**恢复码的强度必须够。** 如果恢复码是 6 位数字，那 MFA 等于没有——攻击者直接爆破恢复码就行。

用 10 个字符以上的随机串：

```text
a7f3-9c2e-1b8d-4f6a
```

每个只能用一次，用过就标记失效。

## 2.4 会话管理：登录之后怎么记住你

认证成功之后，服务端要「记住」这个用户。有两种方式：

```text
有状态  服务端存 session，客户端只拿一个 ID（Cookie）
无状态  服务端签发 Token（JWT），客户端每次带上
```

### Cookie 的三个必开属性

如果用 Cookie 存 session ID：

```http
Set-Cookie: sid=abc123; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=3600
```

| 属性 | 作用 | 不开会怎样 |
|---|---|---|
| `HttpOnly` | JS 读不到 | XSS 直接偷走 session |
| `Secure` | 只在 HTTPS 发送 | 明文网络下被嗅探 |
| `SameSite` | 跨站请求不带 | CSRF 攻击 |

`SameSite` 有三个值：

```text
Strict  完全不带    最安全，但从外站点链接过来会掉登录态
Lax     顶级导航带  默认值，平衡
None    总是带      必须同时加 Secure
```

对大多数业务，`Lax` 是对的。如果你的站点需要被 iframe 嵌入（比如被别的系统集成），那要 `None; Secure`，并且必须自己做 CSRF 防护——因为 `None` 等于关掉了浏览器这层保护。

### JWT：无状态的代价

JWT 的结构是三段 Base64：

```text
header.payload.signature
eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.xxxxx
```

它的好处是服务端不需要存 session，验证只需要算一次签名。代价是：

**签发之后无法撤销。**

用户登出、改密码、被管理员禁用——这些操作在 JWT 体系里都「不生效」，因为 token 还在有效期内，服务端只验签名不看状态。

常见的补救方案：

| 方案 | 做法 | 代价 |
|---|---|---|
| 短过期 + 刷新令牌 | access token 15 分钟，refresh token 7 天 | 需要实现刷新逻辑 |
| 黑名单 | 登出时把 jti 加入 Redis 黑名单 | 又变成有状态了 |
| 版本号 | 用户表存 `token_version`，改密码时 +1 | 每次验证要查库 |

第 2 章不展开 JWT 的攻击面，那是实验二的内容。这里只需要记住一句：

::: warn JWT 不是「更安全的 session」
它解决的是「多服务共享登录态」的问题，不是「更安全」的问题。

如果你的系统只有一个服务，用服务端 session 更简单也更安全——因为可以随时撤销。
:::

## 2.5 密码策略：那些没用的规则

很多系统还在用这样的密码策略：

```text
必须 8 位以上
必须包含大写、小写、数字、符号
每 90 天必须修改
不能与前 5 次相同
```

这套规则来自 NIST 2004 年的建议，**2017 年就被废除了**。原因：

1. **复杂度要求导致可预测的模式**：`Password1!`、`Summer2024!`——满足所有规则，但字典里都有
2. **强制轮换导致弱密码**：用户改成 `Password1!` → `Password2!` → `Password3!`
3. **频繁修改让用户厌烦，进而写下来贴在显示器上**

NIST SP 800-63B 现在的建议是：

```text
✓ 最小长度 8（推荐 12）
✓ 检查是否在已知泄露库中（Have I Been Pwned）
✓ 允许所有字符，包括空格和 Unicode
✓ 不强制复杂度
✓ 不强制定期更换（除非有泄露证据）
✓ 限制连续失败次数
```

其中最有效的一条是**检查泄露库**：如果用户设的密码已经在公开泄露数据里出现过，直接拒绝。这比任何复杂度规则都管用。

```python
# 用 k-anonymity 查询，不泄露完整密码
# SHA1(password) 前 5 位发给 API，返回该前缀下所有后缀
import hashlib, urllib.request
h = hashlib.sha1(password.encode()).hexdigest().upper()
prefix, suffix = h[:5], h[5:]
resp = urllib.request.urlopen(f"https://api.pwnedpasswords.com/range/{prefix}").read().decode()
breached = any(line.split(":")[0] == suffix for line in resp.splitlines())
```

## 2.6 一个完整的登录流程

把上面的东西串起来：

```text
① 用户提交 用户名 + 密码
② 查用户；不存在 → 做一次假哈希 → 返回统一错误
③ 查是否被锁定（连续失败 5 次，锁 15 分钟）
④ bcrypt 校验密码（cost=12）
⑤ 失败 → 计数 +1，返回统一错误
⑥ 成功 → 检查是否需要 MFA
⑦ 需要 → 进入第二步验证（TOTP）
⑧ 全部通过 → 签发 session 或 token
⑨ 记录审计日志：时间、用户、IP、UA、结果
⑩ 重置失败计数
```

第 ⑨ 步经常被省略，但它决定了你出事之后能不能查清楚。第 21 章会展开讲审计日志。

## 小结

- 密码用 bcrypt / scrypt / Argon2，cost 调到单次 50–200ms
- 盐要随机、每用户独立、够长；比较用恒定时间
- 登录失败要统一响应、统一耗时，否则账号可枚举
- MFA 加的是不同类型证据；TOTP 要防重放，必须有恢复码
- Cookie 三个属性：HttpOnly、Secure、SameSite
- JWT 签发后无法撤销，别把它当「更安全的 session」
- 密码策略的重点是「查泄露库」，不是「强制复杂度」

下一章讲认证之后的事：**你已经知道他是谁了，那他能干什么？**
