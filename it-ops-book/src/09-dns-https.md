# 第 9 章　域名、HTTPS 与证书

用户在浏览器里敲下的不是 IP,是 `shop.com`。这个"翻译"过程(DNS),以及随之而来的"上锁"过程(HTTPS),几乎是所有线上事故的高发区——**而且它们有一个共同特点:平时完全没人管,一到期就全站打不开。**

## 域名:从右往左读

`www.shop.com.` 这个域名,读的时候要**从右往左**:

```
.            根域(全球 13 组根服务器)
  └ com      顶级域(TLD)
      └ shop 主域(你在阿里云/腾讯云买的就是这个)
          └ www  子域(你自己随便配)
```

买域名时,注册商(阿里云、腾讯云、GoDaddy)只负责"这个名字归你了"。**真正回答"它对应哪个 IP"的,是 DNS 服务器**——通常就用注册商提供的免费解析。

国内还有个额外关卡:**域名备案**。服务器在国内,没备案的域名会被拦截,这个流程要 1～20 个工作日,提早上车。

## 五种必须认识的解析记录

| 类型 | 作用 | 例子 |
|---|---|---|
| **A** | 域名 → IPv4 | `www → 1.2.3.4` |
| **AAAA** | 域名 → IPv6 | `www → 2408:...` |
| **CNAME** | 域名 → 另一个域名 | `www → shop.cdn.com`(最常用) |
| **MX** | 邮件服务器 | `@ → mx.qq.com` |
| **TXT** | 任意文本,常用于验证所有权 | SSL 验证、SPF 防伪造 |

`CNAME` 之所以最常用,是因为它让"换 IP"变成改一处即可:域名指向 CDN 或云 SLB 的域名,后端怎么变都不用改解析。

::: warn 改解析不生效?三个原因
1. **TTL 缓存**:解析记录有 TTL(如 600 秒),全球各地 DNS 缓存过期时间不同。**重要变更前先把 TTL 调小到 60 秒**,等一天再改。
2. **改错了主机记录**:`www` 和 `@`(根域)是两个独立记录,只改一个等于没改。
3. **本地 hosts 文件**:`/etc/hosts` 优先级高于 DNS,自己挖的坑自己踩。
:::

## HTTPS 到底加密了什么

不用背密码学,记住这个比喻:

> 你要给银行寄一份机密文件。**先用银行的公开挂锁(公钥)把箱子锁上**,只有银行有钥匙(私钥)能打开。这样路上谁捡到都打不开。

技术上是"两步走":

1. **非对称加密**协商出一个临时密钥(慢,但安全)
2. 之后的数据用**对称加密**传输(快)

证书的作用不是"加密",而是**证明"这把锁真的是银行的"**——它由 CA(证书颁发机构)签名背书。浏览器内置了受信任的 CA 列表,签名对得上,地址栏才会出现小锁。

## 证书怎么拿、怎么续

```bash
# 最常用:Let's Encrypt 免费证书,90 天有效,自动续期
curl https://get.acme.sh | sh -s email=ops@shop.com

# 申请(DNS 方式最省事,不依赖 80 端口)
~/.acme.sh/acme.sh --issue -d shop.com -d www.shop.com --dns dns_ali

# 安装到 Nginx 目录
~/.acme.sh/acme.sh --install-cert -d shop.com \
  --key-file /etc/nginx/ssl/shop.key \
  --fullchain-file /etc/nginx/ssl/shop.crt \
  --reloadcmd "systemctl reload nginx"
```

`acme.sh` 装完会自带一个定时任务自动续期。**但千万别以为这就万无一失了**——续期失败是静默的(第 4 章的坑在这里重演),必须加监控:**证书剩余天数 < 15 天就告警**。

Nginx 配置:

```nginx
server {
    listen 443 ssl http2;
    server_name shop.com;

    ssl_certificate     /etc/nginx/ssl/shop.crt;      # 必须是 fullchain(含中间证书)
    ssl_certificate_key /etc/nginx/ssl/shop.key;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_session_cache   shared:SSL:10m;
}

# 80 端口全部跳到 https
server {
    listen 80;
    server_name shop.com;
    return 301 https://$host$request_uri;
}
```

## 五个证书相关的经典故障

| 现象 | 原因 | 怎么查 |
|---|---|---|
| 提示"证书已过期" | 续期失败/没配自动续 | `echo \| openssl s_client -connect shop.com:443 2>/dev/null \| openssl x509 -noout -dates` |
| 部分手机报错,电脑正常 | **证书链不全**(少了中间证书) | 用 `fullchain.crt` 而不是 `cert.crt` |
| `unable to get local issuer` | 服务端信任链缺失 | 补齐 CA 根证书 |
| 报 `certificate has expired` 但证书没过期 | **服务器时间不对** | `date`,用 `chronyd`/`ntpdate` 校时 |
| 一个 IP 多个域名报错 | 客户端不支持 **SNI** | 现代浏览器都支持,老客户端只能独立 IP |

::: note 顺手做三件安全小事
1. 开 **HSTS**(`add_header Strict-Transport-Security "max-age=31536000"`),强制浏览器以后只走 HTTPS。
2. 关掉 TLS 1.0/1.1 和老弱的加密套件(等保和渗透测试都会查)。
3. 私钥文件权限 `600`,属主 root——私钥泄露等于网站被冒充。
:::

::: tip 一句话记住
域名和证书是"入口的两把钥匙"。它们不出问题的时候你感觉不到,一出问题就是全站不可用,而且往往在半夜。
:::

::: do 动手试试
用 `openssl s_client -connect www.baidu.com:443 -servername www.baidu.com` 连上去,看它返回的证书链有几张、颁发者是谁、有效期到哪天。再想想:如果证书后天过期,你的监控会发现吗?
:::
