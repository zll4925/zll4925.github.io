# 第 11 章　注入：所有注入都是同一个错误

注入（Injection）是一类漏洞的总称：SQL 注入、命令注入、LDAP 注入、模板注入、日志注入……

它们的本质完全相同：

> **把「数据」当成了「代码」执行。**

理解了这一句，所有的注入都是同一个问题的不同表现。

## 11.1 一个模型：数据与代码的边界

程序有两种输入：

```text
代码  程序自己写的，决定「做什么」
数据  外部传进来的，决定「对什么做」
```

正常情况下两者泾渭分明：

```text
代码：SELECT * FROM users WHERE name = ?
数据：alice
```

注入发生的原因是：**程序把数据拼进了代码的语法结构里。**

```python
# 拼接：数据变成了代码的一部分
sql = "SELECT * FROM users WHERE name = '" + name + "'"

# 如果 name = alice' OR '1'='1
# 拼出来的语句变成：
# SELECT * FROM users WHERE name = 'alice' OR '1'='1'
#                                    ↑ 数据提前闭合了引号，后面的成了代码
```

那个单引号是关键：它**结束了数据区域**，让后面的内容被解析器当成语法。

## 11.2 SQL 注入：四种形态

按「怎么把数据带出来」分类：

### 联合查询（Union-based）

利用 `UNION` 把另一个查询的结果拼到正常结果里。

```text
前提：页面会显示查询结果
```

### 报错注入（Error-based）

让数据库在报错信息里带出数据。

```text
前提：错误信息会返回给前端
```

这也说明了为什么「生产环境关闭详细报错」是必须的——它不只是信息泄露，还能成为数据外带通道。

### 布尔盲注（Boolean-based）

页面不显示数据，但「有结果」和「没结果」的响应不同。攻击者构造条件，逐位判断。

```text
? id=1 AND (SELECT SUBSTR(password,1,1) FROM users LIMIT 1)='a'
→ 页面正常，说明第一位是 a
```

### 时间盲注（Time-based）

连「有没有结果」都看不出来时，用延时来判断。

```text
? id=1 AND IF(条件, SLEEP(5), 0)
→ 响应慢了 5 秒，说明条件成立
```

::: tip 为什么时间盲注最难防
它不依赖任何回显，也不需要报错。从 HTTP 层面看，就是一个「有点慢」的请求。

唯一的痕迹是**响应时间分布异常**——这也是检测规则要抓的东西：某个接口的 P99 突然升高，且集中在同一来源。
:::

## 11.3 参数化查询：唯一正确的解法

所有「过滤特殊字符」「转义引号」的方案都是错的。原因是：

```text
黑名单永远不全：还有注释符、编码、宽字节、二次注入……
转义容易漏：不同数据库、不同字符集规则不同
```

正确解法是**参数化查询**（prepared statement）：让数据库把 SQL 结构和数据分开解析。

```python
# 正确：参数化
cur.execute("SELECT * FROM users WHERE name = %s", (name,))

# 正确：ORM 的参数绑定
User.objects.filter(name=name)

# 错误：字符串拼接（哪怕加了引号）
cur.execute(f"SELECT * FROM users WHERE name = '{name}'")

# 错误：手动转义
cur.execute("SELECT * FROM users WHERE name = '%s'" % name.replace("'", "''"))
```

参数化的原理：

```text
① 先把带占位符的 SQL 发给数据库 → 数据库完成语法解析，生成执行计划
② 再把参数值单独发过去       → 值只作为数据，永远不会被解析成语法
```

**结构在参数之前就固定了**，所以参数里有什么都不可能改变语义。

### ORM 也不是绝对安全

ORM 的常见坑：

```python
# 坑 1：raw / extra / 字符串条件
User.objects.raw(f"SELECT * FROM users WHERE name = '{name}'")   # 注入

# 坑 2：order_by 的字段名不能参数化
User.objects.order_by(request.GET["sort"])   # 可以注入子查询

# 坑 3：LIKE 的通配符
User.objects.filter(name__contains="%")      # 逻辑问题，不是注入，但会全表扫

# 坑 4：JSON 字段路径
Model.objects.filter(data__has_key=user_input)
```

第 2 个坑很典型：`order_by` 接受的是**标识符**，不是值，所以没法参数化。正确做法是白名单：

```python
ALLOWED = {"name", "created_at", "-created_at", "score"}
sort = request.GET.get("sort", "name")
if sort not in ALLOWED:
    sort = "name"
```

## 11.4 命令注入：同一类错误的另一个出口

```python
# 危险：拼接 shell 命令
os.system("ping -c 1 " + host)
# host = "8.8.8.8; cat /etc/passwd"
# 实际执行：ping -c 1 8.8.8.8; cat /etc/passwd
```

修法：**不经过 shell，用参数数组**。

```python
# 正确：subprocess + 列表，shell=False
subprocess.run(["ping", "-c", "1", host], shell=False, timeout=5)
```

`shell=False` 时，参数会被直接传给 `execve`，`;` `|` `$()` 都只是普通字符。

但如果程序本身就要执行 shell（比如跑一个复杂的管道），那就必须做严格校验：

```python
import shlex, re

def safe_host(h):
    # 只允许 IPv4 / 域名
    if not re.fullmatch(r"[a-zA-Z0-9.\-]{1,253}", h):
        raise ValueError("invalid host")
    return h

subprocess.run(["ping", "-c", "1", safe_host(host)])
```

**白名单校验 + 参数数组**，两层都要。

### 其它注入点

```text
LDAP        过滤器里的特殊字符  * ( ) \ NUL
XPath       同上
模板注入    {{ 7*7 }} 这类表达式被求值
日志注入    换行符伪造日志条目
Header 注入 换行符注入额外响应头（CRLF）
```

CRLF 注入值得单独说：

```python
# 危险：把用户输入放进响应头
response.headers["Location"] = user_input
# user_input = "/home\r\nSet-Cookie: admin=1"
```

现代框架大多会过滤，但自己拼 HTTP 响应时仍要注意。

## 11.5 防御的三层

```text
第 1 层  参数化       根治，由开发负责
第 2 层  最小权限     降低影响，由运维负责
第 3 层  检测         发现尝试，由运维负责
```

### 第 2 层：数据库账号的最小权限

即使被注入，能造成的破坏也取决于账号权限。

```sql
-- 应用账号：只能读写业务表
CREATE USER 'app'@'10.0.1.%' IDENTIFIED BY '...';
GRANT SELECT, INSERT, UPDATE, DELETE ON shop.* TO 'app'@'10.0.1.%';

-- 绝对不要给
-- GRANT ALL ON *.* TO 'app'
-- GRANT FILE ON *.* TO 'app'      ← 能读写服务器文件
-- GRANT SUPER ON *.* TO 'app'     ← 能改配置
```

`FILE` 权限是提权的关键：有它就能 `SELECT ... INTO OUTFILE` 写 webshell。

```sql
-- 检查现有账号的权限
SELECT user, host FROM mysql.user;
SHOW GRANTS FOR 'app'@'10.0.1.%';
```

::: warn 一个常被忽略的账号
很多应用连接池配的是 `root`，理由是「省事」。

一旦被注入，攻击者就有 `DROP DATABASE` 的能力。

检查方法：

```bash
# 看应用配置里的数据库账号
grep -rn "jdbc:\|mysql://\|postgres://" /etc /opt --include="*.conf" --include="*.properties" 2>/dev/null
```

如果是 root，这就是一个待修项。
:::

### 第 3 层：检测注入尝试

注入尝试在日志里有特征：

```text
URL/Body 里出现：' OR  ' UNION  --  /*  sleep(  benchmark(
响应状态码异常：大量 500（报错注入）
响应时间异常：偶发的长尾延迟（时间盲注）
单 IP 高频访问同一接口
```

一条简单的检测规则：

```python
import re

PATTERNS = [
    r"(?i)\bunion\b.{0,20}\bselect\b",
    r"(?i)\bor\b\s+['\"]?\d+['\"]?\s*=\s*['\"]?\d+",
    r"(?i)\bsleep\s*\(",
    r"(?i)\bbenchmark\s*\(",
    r"(?i)\bwaitfor\s+delay\b",
    r"(?i)\binformation_schema\b",
    r"(?i)\bxp_cmdshell\b",
]

def looks_like_sqli(s):
    return any(re.search(p, s) for p in PATTERNS)
```

这只是「低垂的果实」——能挡住扫描器和脚本小子，挡不住手工测试。

**它的价值不在拦截，在告警**：连续触发说明有人在针对你，值得看一眼。

## 11.6 WAF 的位置

WAF 能挡一部分注入，但要知道它的局限：

```text
✓ 挡自动化扫描器
✓ 挡已知的 payload 模式
✓ 争取响应时间
✗ 挡不住针对性构造
✗ 挡不住编码变形
✗ 挡不住业务逻辑型注入
```

第 13 章会专门讲 WAF 的规则和绕过原理。

这里只需要记住：**WAF 是补充，不是替代。** 如果代码里有注入，WAF 只是让它「更难打」，不是「打不了」。

## 11.7 一个完整的检查清单

| 检查项 | 怎么查 |
|---|---|
| 所有 SQL 都参数化了吗 | 搜 `execute(` `raw(` `format(` 拼接 |
| ORM 的 raw/extra 用了吗 | 搜 `.raw(` `.extra(` |
| `order_by` 有白名单吗 | 看排序参数的处理 |
| 数据库账号是最小权限吗 | `SHOW GRANTS` |
| 生产环境关闭详细报错了吗 | 触发一个错误看响应 |
| 有注入检测规则吗 | 看 WAF 和日志告警 |
| 命令执行用了参数数组吗 | 搜 `os.system` `shell=True` |

第 1 条最值得投入：**一次性把拼接改成参数化，比任何 WAF 规则都有效。**

## 小结

- 所有注入的本质：数据被当成了代码
- 参数化查询是唯一正确的解法，过滤和转义都不行
- ORM 的 `raw`、`order_by`、`extra` 是常见漏洞点
- 命令注入用参数数组 + `shell=False`，不要拼字符串
- 数据库账号最小权限能大幅降低注入的影响
- 检测规则挡不住手工测试，但能发现「有人在打你」
- WAF 是补充不是替代

下一章讲两个更现代的漏洞类型：**SSRF 和反序列化。**
