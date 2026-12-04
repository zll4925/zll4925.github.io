# 第 24 章　安全基线:运维最容易被追责的地方

一个残酷的事实:**业务挂了,损失是钱;数据泄露了,损失是公司。**

而绝大多数泄露,不是因为黑客多厉害,而是因为**一台服务器还留着默认密码、一个 Redis 敞在公网上、一个密钥提交到了 GitHub。**

这一章给一份可以直接照着做的基线清单。做完这十条,你能挡掉 90% 的"脚本小子"。

## 一、账号与权限:最小够用

```bash
# ① 禁止 root 直接登录 SSH
# /etc/ssh/sshd_config
PermitRootLogin no
PasswordAuthentication no        # 只允许密钥登录
Port 22022                       # 改默认端口(减少 99% 的爆破噪音)

# ② 用普通账号 + sudo,并且只授权必要的命令
useradd -m -G wheel ops
# /etc/sudoers.d/ops
ops ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart nginx, /usr/bin/tail

# ③ 定期清理离职账号与无用账号
awk -F: '$3>=1000 && $7!~/nologin/ {print $1}' /etc/passwd
```

**核心原则:能不给 root 就不给,能只给一条命令就不给全部。** `NOPASSWD: ALL` 是懒,不是运维。

## 二、网络:能不开的端口一律不开

```bash
ss -lntp                          # 先看清自己开了什么
firewall-cmd --list-all           # 或 ufw status
```

| 该做的事 | 说明 |
|---|---|
| 数据库不暴露公网 | 只监听 `127.0.0.1`,或走内网/跳板机 |
| 云安全组只开必要端口 | 22(限公司 IP 段)、80、443 |
| 管理后台加 IP 白名单 | 别让 `/admin` 全世界可访问 |
| 用跳板机/堡垒机 | 所有运维操作留痕、可审计 |

::: warn 三个"每年都上热搜"的漏洞
1. **Redis 未授权访问** —— 默认无密码 + 监听 `0.0.0.0` = 攻击者可以写你的 SSH 公钥。
2. **Docker API 暴露 2375** —— 等于把 root 权限送人,可以直接挂载宿主机根目录。
3. **Elasticsearch/Nacos/Actuator 暴露公网** —— 数据全裸。
:::

## 三、密钥与密码:别写在代码里

```bash
# 错误示范(每年都有几万个仓库这样)
spring.datasource.password=Admin@123

# 正确做法分层:
# ① 开发/测试:环境变量 + .env(进 .gitignore)
# ② 生产:K8s Secret + KMS 加密,或 Vault
# ③ 云上:用 RAM 角色 / 实例元数据,根本不放密钥
```

再加三条硬规矩:

- **定期轮换**:数据库密码、AK/SK 90 天一轮。
- **一人一号**:绝不共享账号,否则出事查不到人。
- **提交前扫描**:用 `gitleaks` / `trufflehog` 挂在 pre-commit 和 CI 上,**把泄露拦在 commit 之前**。

## 四、补丁与镜像:漏洞是"已知"的

```bash
# 系统补丁(每月一次,高危漏洞当天)
apt list --upgradable && apt upgrade -y      # Ubuntu
dnf update -y                                # Rocky/CentOS

# 镜像漏洞扫描(CI 里跑,别等上线)
trivy image --severity HIGH,CRITICAL registry.../order-api:1.4.2
```

**关键认知:大部分被利用的漏洞,补丁早就发布了。** 攻击者不破解,他只是扫"谁还没打补丁"。

## 五、日志与审计:出事了要能查

```bash
# 关键操作留痕
# /etc/ssh/sshd_config: LogLevel VERBOSE
# 审计系统调用(等保要求)
auditctl -w /etc/passwd -p wa -k passwd_change
```

必须记录的:**登录成功/失败、sudo 提权、关键配置变更、数据导出**。日志要**异地保存**,因为攻击者第一件事就是删本地日志。

## 六、容器与 K8s 的额外基线

| 项目 | 要求 |
|---|---|
| 镜像来源 | 只用可信仓库,禁 `latest`,开镜像签名校验 |
| 运行用户 | `USER nonroot`,禁 `--privileged` |
| 资源限制 | 必须设 `limits`,防资源耗尽 |
| 网络策略 | 默认拒绝 Pod 间互访,按需放行 |
| Secret | 开启 etcd 加密,不用 ConfigMap 存密码 |
| API 权限 | ServiceAccount 按最小 RBAC 授权 |

```yaml
# 一个"安全一点"的 Pod 安全上下文
securityContext:
  runAsNonRoot: true
  runAsUser: 1000
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: ["ALL"] }
```

## 七、备份:最后一道防线

勒索软件的套路是:进来 → 加密生产数据 → 加密备份 → 要钱。

所以备份必须满足:**离线或不可变(immutable)、异地、定期验证恢复**。第 4 章的 3-2-1 原则在这里就是保命条款。

## 一张自查表

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | SSH | 禁 root、禁密码、改端口、密钥登录 |
| 2 | 账号 | 一人一号,无共享,离职即删 |
| 3 | 端口 | 公网只开 80/443/受限 22 |
| 4 | 数据库 | 不暴露公网,强密码 |
| 5 | 凭证 | 无硬编码,有轮换,有扫描 |
| 6 | 补丁 | 月度更新,高危当天 |
| 7 | 镜像 | 非 root、扫漏洞、无 latest |
| 8 | 日志 | 关键操作留痕,异地保存 |
| 9 | 备份 | 3-2-1,季度恢复演练 |
| 10 | 告警 | 异常登录、暴力破解有告警 |

::: tip 一句话记住
安全不是"加个防火墙",是**"假设每一层都会被打穿,让下一层还能挡住"**。纵深防御,没有银弹。
:::

::: do 动手试试
对着上面那张表,给自己的一台服务器做一次体检。**十条里你能过几条?** 把没过的列成清单,一周内改完——这比看十篇安全文章有用。
:::
