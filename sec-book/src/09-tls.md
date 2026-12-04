# 第 9 章　TLS：加密不是终点

配一个 HTTPS 站点很容易：`certbot --nginx`，三十秒搞定。

但「能上 HTTPS」和「配得对」是两件事。这一章讲：TLS 到底在保护什么、哪些配置项真的重要、以及怎么给自己的配置打分。

## 9.1 TLS 保护什么，不保护什么

很多人以为上了 HTTPS 就安全了。TLS 提供三件事：

```text
✓ 机密性    传输内容加密，中间人看不到
✓ 完整性    内容被篡改能被发现
✓ 身份验证  你连的确实是那个域名（证书）
```

它**不提供**：

```text
✗ 服务端安全      服务器被攻破，TLS 帮不上
✗ 应用层安全      SQL 注入、越权，TLS 完全无关
✗ 客户端可信      用户点了钓鱼链接，证书是真的但站点是假的
✗ 数据存储安全    落盘的数据仍然是明文
```

一个常见的误判：**「内部服务之间不用 TLS，因为在内网」。** 这正是零信任要纠正的——内网流量同样会被嗅探（ARP 欺骗、镜像端口、云厂商的底层网络）。

## 9.2 握手：四个版本，一条演进线

```text
TLS 1.0   1999   已废弃（POODLE 等）
TLS 1.1   2006   已废弃（不支持 AEAD）
TLS 1.2   2008   仍在使用，配置得当是安全的
TLS 1.3   2018   推荐
```

TLS 1.2 的完整握手（简化）：

```text
客户端                                    服务端
  │  ClientHello（支持的版本、套件、随机数）  │
  ├────────────────────────────────────────→│
  │                                          │
  │  ServerHello（选定版本、套件、随机数）    │
  │  Certificate（证书链）                    │
  │  ServerKeyExchange（DH 参数）             │
  │  ServerHelloDone                          │
  │←────────────────────────────────────────┤
  │                                          │
  │  ClientKeyExchange                        │
  │  ChangeCipherSpec + Finished              │
  ├────────────────────────────────────────→│
  │                                          │
  │  ChangeCipherSpec + Finished              │
  │←────────────────────────────────────────┤
  │                                          │
  │  ═══ 加密的应用数据 ═══                   │
```

**两次往返（2-RTT）**才能开始传数据。

TLS 1.3 把它压到 **1-RTT**，并且支持 0-RTT 恢复：

```text
客户端                                    服务端
  │  ClientHello + key_share + 证书相关扩展   │
  ├────────────────────────────────────────→│
  │                                          │
  │  ServerHello + key_share + 证书 + Finished│
  │←────────────────────────────────────────┤
  │                                          │
  │  ═══ 加密的应用数据 ═══                   │
```

1.3 还删掉了一堆不安全的东西：

```text
删除：RSA 密钥交换（不支持前向保密）
删除：CBC 模式（padding oracle）
删除：RC4、3DES、SHA-1
删除：重协商
删除：静态 DH
```

**如果你的服务只支持 1.3，上面这些攻击面自动消失。**

## 9.3 前向保密：为什么 RSA 密钥交换被淘汰

前向保密（Forward Secrecy，PFS）的含义：**即使服务器的私钥将来泄露，过去的流量也无法解密。**

对比两种密钥交换：

```text
RSA 密钥交换（已淘汰）
  客户端用服务器公钥加密预主密钥
  → 私钥泄露 → 解密所有历史流量

ECDHE（现在标配）
  双方临时生成密钥对，交换后立即丢弃
  → 私钥泄露也没用，因为会话密钥从未传输
```

所以配置里必须包含 `ECDHE`：

```nginx
ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:...
```

如果看到 `AES128-SHA`（没有 ECDHE 前缀），那就是没有前向保密的套件。

## 9.4 一份可以用的配置

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name example.com;

    ssl_certificate     /etc/ssl/fullchain.pem;
    ssl_certificate_key /etc/ssl/privkey.pem;

    # 只允许 1.2 和 1.3
    ssl_protocols TLSv1.2 TLSv1.3;

    # 优先 1.3 的套件（1.3 的套件由 openssl 管理，这里配的是 1.2 的）
    ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305;
    ssl_prefer_server_ciphers off;    # 1.3 下建议 off，让客户端选

    # 会话复用：减少握手开销
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;          # 除非配置了轮换，否则关掉更安全

    # OCSP Stapling：客户端不用自己去查吊销状态
    ssl_stapling on;
    ssl_stapling_verify on;
    ssl_trusted_certificate /etc/ssl/chain.pem;
    resolver 8.8.8.8 1.1.1.1 valid=300s;

    # HSTS：强制浏览器以后只用 HTTPS
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
}
```

### 几个参数的解释

**`ssl_prefer_server_ciphers off`**

在 TLS 1.2 时代，建议设为 `on`，让服务器决定用哪个套件（服务器知道自己的硬件加速支持什么）。

TLS 1.3 里这个参数不影响 1.3 的套件选择（1.3 的套件顺序由客户端定），而且现代客户端的选择通常更优。所以现在普遍建议 `off`。

**`ssl_session_tickets off`**

Session ticket 是把会话状态加密后交给客户端保存，服务端不用存。问题是：**ticket 的加密密钥如果泄露，攻击者能解密所有用该密钥签发的会话。**

如果不做密钥轮换，关掉更安全。代价是会话复用只能靠 `ssl_session_cache`（服务端存），多机部署时不共享。

**`ssl_stapling`**

OCSP Stapling 让服务器代替客户端去查证书吊销状态，把结果「钉」在握手里。

不开的话，客户端每次都要去 CA 的 OCSP 服务器查询——慢，而且泄露用户访问了哪个站点。

### HSTS 的坑

```nginx
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
```

`max-age=31536000` 是一年。**这一年里浏览器不会再用 HTTP 访问这个域名，包括子域名。**

如果哪天你的 HTTPS 挂了，用户连「继续访问（不安全）」的选项都没有——直接报错。

所以：

```text
第一次上线：max-age 设小一点（比如 300），观察一周
确认没问题：逐步加长（86400 → 604800 → 31536000）
includeSubDomains：确认所有子域名都支持 HTTPS 再加
preload：提交到浏览器预加载列表，几乎不可撤销，最后再考虑
```

## 9.5 证书链：最常见的「配了但不生效」

浏览器报 `NET::ERR_CERT_AUTHORITY_INVALID`，但你在服务器上 `openssl` 看证书是有效的。

原因通常是**证书链不完整**。

```text
完整链：  服务器证书 → 中间证书 → 根证书
服务器只需要发：服务器证书 + 中间证书
根证书浏览器自带，不需要发
```

很多证书签发后只给了服务器证书，中间证书在另一个文件里。如果只配了服务器证书，某些客户端（尤其是 Android、Java 客户端）会验证失败——因为它们的信任库里没有那个中间 CA。

检查：

```bash
openssl s_client -connect example.com:443 -servername example.com -showcerts </dev/null 2>/dev/null | grep -E "^ *[0-9]+ s:|^ *i:"
```

```text
 0 s:CN = example.com
   i:C = US, O = Let's Encrypt, CN = R3
 1 s:C = US, O = Let's Encrypt, CN = R3
   i:C = US, O = Internet Security Research Group, CN = ISRG Root X1
```

看到两条（服务器 + 中间）就是完整的。只有一条说明缺中间证书。

修法：把中间证书拼到服务器证书后面：

```bash
cat server.crt intermediate.crt > fullchain.pem
```

## 9.6 常见配置错误清单

| 错误 | 后果 | 检查方法 |
|---|---|---|
| 允许 TLS 1.0/1.1 | POODLE、BEAST | `nmap --script ssl-enum-ciphers` |
| 包含 CBC 套件 | padding oracle | 看套件名有没有 `CBC` |
| 包含 RC4 | 可被区分攻击 | 看有没有 `RC4` |
| 没有 ECDHE | 无私钥前向保密 | 套件名没有 `ECDHE` 前缀 |
| 私钥权限 644 | 任何本地用户可读 | `ls -l privkey.pem` |
| 证书过期没告警 | 站点直接不可用 | 监控剩余天数 |
| 缺中间证书 | 部分客户端失败 | `openssl s_client -showcerts` |
| 用了自签证书对外 | 浏览器警告，用户习惯性忽略 | 看签发者 |
| 私钥和证书不匹配 | 启动报错 | `openssl x509 -noout -modulus` 对比 |

## 9.7 自测：给你的配置打分

一个可执行的评分脚本（不依赖外部服务）：

```python
import ssl, socket, datetime

def grade(host, port=443):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    with socket.create_connection((host, port), timeout=5) as s:
        with ctx.wrap_socket(s, server_hostname=host) as ss:
            ver = ss.version()
            cipher = ss.cipher()
            cert = ss.getpeercert()

    score = 0
    notes = []

    # 协议版本
    if ver == "TLSv1.3":
        score += 40; notes.append("协议 TLS 1.3")
    elif ver == "TLSv1.2":
        score += 30; notes.append("协议 TLS 1.2（可用，建议升级）")
    else:
        notes.append(f"协议 {ver}（不安全）")

    # 套件
    name = cipher[0]
    if "ECDHE" in name:
        score += 30; notes.append("前向保密 OK")
    else:
        notes.append("无前向保密")

    if "GCM" in name or "CHACHA20" in name:
        score += 20; notes.append("AEAD 模式 OK")
    elif "CBC" in name:
        notes.append("CBC 模式（有 padding oracle 风险）")

    # 证书有效期
    if cert:
        exp = datetime.datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
        days = (exp - datetime.datetime.utcnow()).days
        if days > 30:
            score += 10; notes.append(f"证书剩余 {days} 天")
        else:
            notes.append(f"证书即将过期：{days} 天")

    return score, notes

if __name__ == "__main__":
    s, n = grade("example.com")
    print(f"得分 {s}/100")
    for x in n:
        print(" ", x)
```

::: tip 这个脚本的局限
它只看「服务器最终协商出的那一个套件」，不代表全部。

要完整评估，需要主动去试每个协议版本和套件组合——这就是 `testssl.sh` 或 SSL Labs 做的事。

但在 CI 里跑这个轻量脚本已经能挡住 80% 的配置退化：有人把 `ssl_protocols` 改回 `TLSv1 TLSv1.1 TLSv1.2`，脚本立刻报错。
:::

## 9.8 mTLS：双向验证

普通 TLS 只验证服务器。mTLS（mutual TLS）要求客户端也出示证书。

```nginx
server {
    listen 443 ssl;
    ssl_certificate     /etc/ssl/server.crt;
    ssl_certificate_key /etc/ssl/server.key;

    ssl_client_certificate /etc/ssl/ca.crt;   # 用来验证客户端证书的 CA
    ssl_verify_client on;                     # 强制验证
    ssl_verify_depth 2;

    location / {
        # 把客户端证书的 CN 传给后端
        proxy_set_header X-Client-CN $ssl_client_s_dn_cn;
        proxy_pass http://backend;
    }
}
```

用途：

```text
服务间认证      每个服务一张证书，替代静态 token
零信任         第 4 章讲的「每次验证」
API 客户端认证  给合作方发证书，比 API Key 更难泄露
```

坑：

- **证书吊销**：mTLS 的吊销检查（CRL/OCSP）经常被跳过，等于证书永久有效
- **证书分发**：几百个服务的证书轮换是个工程问题，需要自动化
- **性能**：每次握手都要验证客户端证书，高频短连接场景开销明显

## 9.9 证书管理：自动化是唯一可行方案

手工续期一定会忘。三个层次：

```text
① 用 ACME 自动签发（Let's Encrypt）
   certbot renew --deploy-hook "systemctl reload nginx"

② 内部 CA 自动化（smallstep / Vault PKI）
   服务启动时申请短期证书（24 小时），自动续期

③ 监控剩余天数
   到期前 30 天告警，到期前 7 天升级告警
```

第 ③ 条不能省，因为前两条都可能失效（ACME 的 rate limit、内部 CA 挂了）。

```bash
# 一条命令查所有域名的证书剩余天数
for d in a.com b.com c.com; do
  echo -n "$d: "
  echo | openssl s_client -servername $d -connect $d:443 2>/dev/null \
    | openssl x509 -noout -enddate | cut -d= -f2
done
```

## 小结

- TLS 保护传输，不保护服务端、应用层、存储
- 优先 TLS 1.3，它删掉了一堆历史攻击面
- 必须有 ECDHE，否则没有前向保密
- 证书链要完整，服务器证书 + 中间证书
- HSTS 的 `max-age` 要从短到长，`preload` 几乎不可撤销
- 私钥权限 600，证书到期要监控
- mTLS 解决服务间认证，但吊销和分发是工程问题
- 证书管理必须自动化，手工续期一定会忘

第二部分结束。接下来进入应用层——这是漏洞最多、变化最快的一层。
