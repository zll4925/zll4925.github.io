# SSH 登录失败排查

## 分清是哪种失败
Connection refused：sshd 没起来或端口不对。
Connection timed out：网络或安全组不通。
Permission denied：认证失败，密码错或密钥不对。

## 认证问题
`ssh -vvv user@host` 看详细握手过程。检查 ~/.ssh 权限必须是 700，authorized_keys 是 600，
权限过宽 sshd 会直接拒绝。检查 /etc/ssh/sshd_config 里 PubkeyAuthentication 和
AllowUsers 配置。

## 日志
服务端看 /var/log/secure 或 /var/log/auth.log，能看到具体拒绝原因。
