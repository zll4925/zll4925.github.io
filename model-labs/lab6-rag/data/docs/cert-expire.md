# HTTPS 证书过期

## 确认到期时间
`openssl s_client -connect example.com:443 -servername example.com 2>/dev/null | openssl x509 -noout -dates`
能看到 notBefore 和 notAfter。也可以 `curl -vI https://example.com` 看证书信息。

## 常见坑
证书链不完整：浏览器能打开但移动端或 Java 客户端报错，因为中间证书没配。
续期后没生效：Nginx 需要 reload 而不是 restart，reload 是平滑加载，restart 会断连接。
时间不同步：服务器时间偏差过大会导致证书被判定为未生效。

## 自动化
用 acme.sh 或 certbot 做自动续期，配 `--reloadcmd "nginx -s reload"`。
再加一条监控：证书剩余天数小于 30 天就告警，别等过期。
