# 第 12 章　SSRF 与反序列化：两个「信任了不该信任的东西」

这两类漏洞看起来毫不相干，但根因相同：**程序信任了它不该信任的输入，并替攻击者执行了动作。**

- SSRF：信任了用户给的 URL，替他去访问
- 反序列化：信任了用户给的数据，把它还原成对象

## 12.1 SSRF：让服务器替你发请求

SSRF（Server-Side Request Forgery，服务端请求伪造）发生在「服务端根据用户输入去请求一个地址」的场景。

典型功能：

```text
图片抓取     用户给一个 URL，服务端下载图片
网页预览     用户给一个链接，服务端渲染缩略图
Webhook      用户配置回调地址
文档转换     给一个 URL，转成 PDF
代理/加速    用户指定源站
```

这些功能本身合理，问题在于：**服务端能访问的网络，比用户能访问的多得多。**

```text
用户能访问：公网
服务端能访问：公网 + 内网 + 云元数据 + localhost
```

## 12.2 为什么云上特别危险

云环境有一个特殊的地址：**元数据服务**。

```text
AWS        http://169.254.169.254/latest/meta-data/
GCP        http://metadata.google.internal/
Azure      http://169.254.169.254/metadata/instance
阿里云     http://100.100.100.200/latest/meta-data/
腾讯云     http://metadata.tencentyun.com/
```

这些地址**不需要认证**（在实例内部），返回的是实例的配置信息，包括：

```text
实例 ID、区域、可用区
绑定的 IAM 角色名称
角色的临时凭证（AccessKey / Token）
用户数据（user-data，可能含启动脚本里的密码）
```

如果 SSRF 能访问到元数据服务，攻击者就能拿到云账号的临时凭证，进而控制整个云账号。

```text
一个图片抓取功能
→ 用户传入 http://169.254.169.254/latest/meta-data/iam/security-credentials/
→ 返回角色名
→ 再请求 .../security-credentials/<角色名>
→ 拿到 AccessKey + Token
→ 接管云账号
```

这是 2019 年 Capital One 数据泄露的路径。**一个配置错误的 WAF + 一个 SSRF，泄露了一亿用户数据。**

## 12.3 防护：四层，缺一不可

### 第 1 层：协议白名单

只允许 `http` / `https`。

```python
from urllib.parse import urlparse

ALLOWED_SCHEMES = {"http", "https"}

def check_scheme(url):
    p = urlparse(url)
    if p.scheme not in ALLOWED_SCHEMES:
        raise ValueError("scheme not allowed")
```

这挡住了 `file://`（读本地文件）、`gopher://`（构造任意 TCP 流）、`dict://`、`ftp://`。

`gopher://` 特别危险：它能构造任意协议的数据包，可以用来打 Redis、MySQL 等内部服务。

### 第 2 层：地址黑名单

```python
import ipaddress, socket

BLOCKED_NETS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),     # 链路本地，含云元数据
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),      # 运营商 NAT
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]

def is_blocked(host):
    try:
        # 解析成 IP（域名也要解析，防止 DNS 指向内网）
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return True      # 解析失败，拒绝

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if any(ip in net for net in BLOCKED_NETS):
            return True
    return False
```

::: warn 黑名单为什么不够
因为绕过方式太多：

```text
① DNS 重绑定    第一次解析返回公网 IP（通过校验），第二次返回 127.0.0.1
② 十进制/八进制   http://2130706433/ = 127.0.0.1
③ 短域名        http://127.1/ = 127.0.0.1
④ IPv6 映射     http://[::ffff:127.0.0.1]/
⑤ 重定向       公网 URL 302 到内网地址
⑥ 开放重定向   利用你信任的第三方域名跳转
```

所以黑名单必须配合第 3 层：**在真正发起请求的那一刻再校验一次，且禁止跟随重定向。**
:::

### 第 3 层：请求时校验（关键）

校验和请求必须针对**同一个解析结果**，否则就有 DNS 重绑定的窗口。

```python
import http.client

def safe_fetch(url, timeout=5):
    p = urlparse(url)
    if p.scheme not in ALLOWED_SCHEMES:
        raise ValueError("scheme")
    if is_blocked(p.hostname):
        raise ValueError("blocked host")

    # 关键：解析一次，用这个 IP 直连，不再走 DNS
    ip = socket.getaddrinfo(p.hostname, p.port or 80)[0][4][0]
    if is_blocked(ip):
        raise ValueError("blocked ip")

    conn = http.client.HTTPConnection(ip, p.port or 80, timeout=timeout)
    # Host 头仍然用域名，保证虚拟主机正确
    conn.request("GET", p.path or "/", headers={"Host": p.hostname})
    return conn.getresponse()
```

三个要点：

```text
① 用解析后的 IP 直连，不用域名 → 避免二次解析
② 禁止跟随重定向（或每次跳转都重新校验）
③ 设置超时和响应大小上限 → 防止慢速攻击和内存打爆
```

### 第 4 层：网络层出口管控

即使代码有漏洞，网络层也能兜底：

```text
✓ 应用所在网段禁止访问元数据地址（169.254.169.254）
✓ 应用只能出站到白名单域名/IP
✓ 内网服务要求认证，不依赖「内网可信」
```

云上的具体做法：

```bash
# AWS：强制使用 IMDSv2（需要 token，SSRF 拿不到）
aws ec2 modify-instance-metadata-options \
  --instance-id i-xxx \
  --http-tokens required \
  --http-put-response-hop-limit 1
```

IMDSv2 要求先 PUT 拿一个 token，再用 token 访问。SSRF 通常只能发 GET，拿不到 token。

**这是成本最低、收益最高的一条。**

## 12.4 反序列化：把数据变成代码执行

反序列化的场景：

```text
Java      ObjectInputStream.readObject()
PHP       unserialize()
Python    pickle.loads()
Ruby      Marshal.load()
Node      node-serialize
```

问题在于：**反序列化不只是「还原数据」，它会调用类的构造/魔术方法。**

以 Python 为例：

```python
import pickle

class Exploit:
    def __reduce__(self):
        import os
        return (os.system, ("id",))

payload = pickle.dumps(Exploit())
pickle.loads(payload)      # 执行 id 命令
```

`pickle.loads` 遇到这个对象时，会调用 `__reduce__` 返回的函数——**这就是代码执行**。

Java 的 `readObject` 类似：反序列化时会调用 `readObject` 方法，如果某个类的 `readObject` 里有危险操作，就形成了利用链（gadget chain）。

## 12.5 防护：不要反序列化不可信数据

这是唯一的根本解法。

```text
✗ 不要用 pickle 传数据（用 JSON）
✗ 不要用 Java 原生序列化（用 JSON / Protobuf）
✗ 不要用 unserialize 处理用户输入（用 json_decode）
✗ 不要用 Marshal.load 处理外部数据
```

如果必须用（比如框架内部、RPC），加限制：

```python
# Python：用受限的 Unpickler，白名单类
import pickle, io

class SafeUnpickler(pickle.Unpickler):
    ALLOWED = {"myapp.models.User", "myapp.models.Order"}

    def find_class(self, module, name):
        if f"{module}.{name}" not in self.ALLOWED:
            raise pickle.UnpicklingError(f"blocked: {module}.{name}")
        return super().find_class(module, name)

data = SafeUnpickler(io.BytesIO(raw)).load()
```

```java
// Java：用 ObjectInputFilter（JDK 9+）
ObjectInputFilter filter = ObjectInputFilter.Config.createFilter(
    "com.myapp.dto.*;!*"
);
ois.setObjectInputFilter(filter);
```

```php
// PHP：unserialize 的 allowed_classes
unserialize($data, ["allowed_classes" => ["MyClass"]]);
```

::: tip 签名能防篡改，但不防利用
有人用「序列化数据加 HMAC 签名」来防反序列化漏洞。

这能防「攻击者构造恶意数据」，但防不住「攻击者拿到了签名密钥」或者「合法用户提交恶意对象」。

所以签名是补充，不是替代白名单。
:::

## 12.6 这两个漏洞的共同点

| | SSRF | 反序列化 |
|---|---|---|
| 信任了什么 | 用户给的 URL | 用户给的数据 |
| 替攻击者做了什么 | 发请求 | 还原对象并执行方法 |
| 根本解法 | 白名单 + 出口管控 | 不反序列化不可信数据 |
| 兜底 | 网络层限制 | 类白名单 |
| 检测难点 | 请求看起来合法 | 数据看起来正常 |

**共同点是「功能本身合理，但边界没划清」。**

SSRF 的功能是「抓取 URL」，反序列化的功能是「传对象」——都是合理需求。问题在于没有区分「可信的 URL/对象」和「不可信的」。

## 12.7 一个检查清单

| 检查项 | 怎么查 |
|---|---|
| 有哪些功能接受用户给的 URL | 搜 `requests.get(` `urllib` `http.Client` 的参数来源 |
| 是否限制协议 | 看有没有 scheme 白名单 |
| 是否校验解析后的 IP | 看有没有 `getaddrinfo` + 私有网段判断 |
| 是否禁止跟随重定向 | `allow_redirects=False` |
| 云实例是否强制 IMDSv2 | `aws ec2 describe-instances` 看 `HttpTokens` |
| 是否用 pickle / 原生序列化 | 搜 `pickle.loads` `readObject` `unserialize` |
| 反序列化是否有类白名单 | 看 `find_class` / `ObjectInputFilter` |

第 5 条最容易被忽略，也最容易修——改一个实例属性就行。

## 小结

- SSRF 的本质：服务端能访问的网络比用户多
- 云上 SSRF 的终点是元数据服务，能拿到临时凭证
- 防护四层：协议白名单、地址黑名单、请求时校验（防 DNS 重绑定）、出口管控
- 强制 IMDSv2 是成本最低的一条
- 反序列化会调用类方法，等于代码执行
- 根本解法是不反序列化不可信数据，用 JSON 替代
- 签名防篡改，不防利用

下一章讲一个「看起来很有效，实际上经常没用」的东西：**WAF。**
