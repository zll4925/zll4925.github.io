<!-- part: 第七部分　收尾：实验、自测与速查 -->
# 第 27 章　速查表

## 27.1 威胁建模：STRIDE 六问

| 威胁 | 问自己 | 典型场景 | 对策方向 |
|---|---|---|---|
| **S**poofing 伪造 | 我怎么知道「你是你」 | 弱密码、会话固定 | 强认证、MFA |
| **T**ampering 篡改 | 数据在路上/盘上会变吗 | 明文传输、无签名 | TLS、签名、校验和 |
| **R**epudiation 抵赖 | 做了能赖掉吗 | 日志可删、无时间戳 | 审计日志、哈希链 |
| **I**nformation 泄露 | 谁能看到不该看的 | 过度返回、目录遍历 | 最小权限、脱敏 |
| **D**oS 拒绝服务 | 打挂了怎么办 | 无限流、无超时 | 限流、降级、弹性 |
| **E**levation 提权 | 能越界吗 | 越权、容器逃逸 | 授权校验、隔离 |

建模顺序：**画数据流图 → 标信任边界 → 在每条跨界线上跑一遍 STRIDE → 只修「值得修」的**。

## 27.2 认证方式怎么选

| 方式 | 适合 | 不适合 | 关键点 |
|---|---|---|---|
| 密码 | 兜底，人人都有 | 高价值系统单独使用 | 慢哈希 + 长度下限，不要复杂度规则 |
| TOTP | 通用第二因子 | 需要防中间人的场景 | 时间窗 ±1，必须防重放 |
| WebAuthn | 高价值、可管设备 | 老旧浏览器 | 抗钓鱼，绑定源 |
| OAuth2/OIDC | 第三方登录、SSO | 当成认证协议直接用 | 用 OIDC 的 `id_token`，别用 access_token 当身份 |
| mTLS | 服务间 | 面向人的场景 | 证书轮换是主要成本 |

密码存储三选一：**bcrypt（cost 10–12）/ scrypt / Argon2id**。永远不用 MD5、SHA-1、SHA-256 裸哈希。

```text
cost 选择：目标单次 50–300 ms
  cost 10 = 60 ms   cost 11 = 120 ms   cost 12 = 240 ms
  设到 16 → 100 并发登录要 384 核，安全措施变成 DoS 漏洞
```

## 27.3 JWT 验证清单

```text
① 算法白名单：只接受 RS256/ES256，不看 header 里的 alg
② 必须校验 exp（且是整数）、nbf、iss、aud
③ 签名用恒定时间比较
④ 密钥不能是弱口令，不能和别的系统共用
⑤ 需要登出/禁用 → 加黑名单，或短过期 + refresh token
```

| 缺陷 | 后果 |
|---|---|
| 不校验 alg | `alg=none` 直接伪造任意身份 |
| 不校验 exp | 登出、改密、禁用后旧 token 仍有效 |
| 信任 header 的 alg | 算法混淆（RS256 → HS256，用公钥当 HMAC 密钥） |

## 27.4 授权模型对比

| 模型 | 表达力 | 复杂度 | 适合 |
|---|---|---|---|
| ACL | 低 | 低 | 文件、单资源分享 |
| RBAC | 中 | 中 | 企业内部系统、K8s |
| ABAC | 高 | 高 | 属性多、规则常变 |
| ReBAC | 高 | 中 | 有「关系」的场景（文档共享、组织架构） |

两条铁律：

- **默认拒绝**，只列白名单。RBAC 没有 deny，「除了 X 都能」是写不出来的。
- **每次请求都在服务端校验**，不信任前端隐藏按钮、不信任网关已经验过。

## 27.5 零信任的四句话

```text
① 网络位置不是身份      —— 内网也要认证
② 每次访问都要验证      —— 不是「登录一次管一天」
③ 假设已被入侵          —— 默认拒绝、最小权限、分段
④ 凭证要短命            —— 小时级，不是年级
```

落地顺序：**先做资产清单和服务间认证（mTLS），再做分段（NetworkPolicy 默认拒绝），最后才是动态策略**。反过来做会失败——没有清单的动态策略只能靠猜。

## 27.6 主机基线：五条命令

```bash
ss -lntup                              # 谁在监听，监听在哪个地址
awk -F: '$3==0' /etc/passwd            # 有几个 UID 0
ps aux --sort=-%cpu | head             # 有没有在挖矿
crontab -l; ls -l /etc/cron.*          # 有没有持久化
find / -perm -4000 -type f 2>/dev/null # 有几个 SUID
```

看到 `0.0.0.0:6379`、`0.0.0.0:3306`、`0.0.0.0:9200` 这类，第一件事是收回到 `127.0.0.1` 或加防火墙——**先收暴露面，再谈加固**。

## 27.7 SSH 六条必改

```text
PermitRootLogin no                     # 禁止 root 直登
PasswordAuthentication no              # 只留密钥（收益最大的一条）
PubkeyAuthentication yes
MaxAuthTries 3
ClientAliveInterval 300
AllowUsers deploy ops                  # 白名单，不给「所有系统用户」
```

改端口只是减少扫描噪音，不是安全措施。`fail2ban` 只挡在线爆破，挡不住已泄露的密钥。

审计时看到 `authorized_keys` 里有 `command=`、`from=`、`environment=` 要逐个确认——这些是限制，也可能被反过来利用。

## 27.8 SELinux 三件套

```bash
getenforce                                  # Enforcing / Permissive / Disabled
ls -Z /var/www/html                         # 看安全上下文
semanage fcontext -a -t httpd_sys_content_t "/data/www(/.*)?"
restorecon -Rv /data/www                    # 按策略库重新打标签
semanage port -a -t httpd_port_t -p tcp 8088
getsebool -a | grep httpd                   # 看 boolean
setsebool -P httpd_can_network_connect on   # -P 才持久
```

| 命令 | 作用 | 坑 |
|---|---|---|
| `chcon` | 改当前标签 | 被 `restorecon` / relabel / 升级还原 |
| `semanage fcontext` | 改策略库 | 必须配 `restorecon` 才生效 |
| `audit2allow` | 从 AVC 生成策略 | 它只让「不再报错」，不判断「该不该允许」 |

排查顺序：`/var/log/audit/audit.log` 里的 `denied` → 判断是**标签错**还是**策略缺** → 九成是标签错。

## 27.9 防火墙规则模板

```bash
# 默认拒绝
iptables -P INPUT DROP
iptables -P FORWARD DROP
iptables -P OUTPUT ACCEPT        # 出站建议也收紧，先观察再改

# 本机回环
iptables -A INPUT -i lo -j ACCEPT

# 已建立连接的回包
iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT

# 白名单
iptables -A INPUT -p tcp --dport 22 -s 10.0.0.0/8 -j ACCEPT
iptables -A INPUT -p tcp --dport 443 -j ACCEPT

# 兜底（可以省略，因为 -P 已经是 DROP）
iptables -A INPUT -j DROP
```

| 规则 | 含义 |
|---|---|
| 第一条匹配即生效 | DROP 写前面，后面全不检查 |
| `ESTABLISHED,RELATED` | 有状态，回包放行 |
| 云安全组 | 只有 allow、有状态、默认拒绝 |
| 出站管控 | 不做出站，等于给攻击者留了自由通道 |

分段三段式：**DMZ（只暴露 443）→ APP（只接受 DMZ）→ DATA（只接受 APP）**。

## 27.10 TLS 配置要点

```nginx
ssl_protocols TLSv1.2 TLSv1.3;
ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:...;
ssl_prefer_server_ciphers off;          # 1.2/1.3 时代让客户端选
ssl_session_tickets off;                # 密钥泄露可解密历史会话
ssl_stapling on;                        # OCSP Stapling
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
```

| 检查项 | 标准 |
|---|---|
| 协议 | 只留 1.2 + 1.3（或只留 1.3） |
| 前向保密 | 有 ECDHE；只开 1.3 时天然满足 |
| 套件 | 只留 AEAD（GCM / CHACHA20），无 CBC、无 RC4 |
| 证书链 | 必须带中间证书 |
| 私钥权限 | `600`，属主 root |
| HSTS | 从 `max-age=300` 起，逐步加到一年 |
| 续期 | 剩余 < 30 天才算健康 |

## 27.11 注入防护

```text
唯一解：参数化查询 / 预编译语句
不是：转义、过滤、黑名单、WAF
```

| 位置 | 危险写法 | 正确写法 |
|---|---|---|
| SQL | `"SELECT * FROM t WHERE id=" + id` | `cursor.execute("... WHERE id=%s", (id,))` |
| ORM | `raw()` / `extra()` / 拼接 `order_by` | 用 ORM 的查询构造器 |
| 命令 | `os.system("ping " + host)` | `subprocess.run(["ping", host], shell=False)` |
| 模板 | 拼接 HTML 字符串 | 模板引擎的自动转义 |
| LDAP/XPath | 拼接过滤器 | 参数化 API |

命令注入的正解是**参数数组 + `shell=False`**，不是把 `;|&` 过滤掉。

## 27.12 SSRF 四层防护

```text
① 协议白名单：只允许 http/https
② 解析后校验 IP：把域名解析成 IP，检查 IP 是否内网，用这个 IP 发请求
③ 禁止内网段：10/8、172.16/12、192.168/16、127/8、169.254/16、::1、fc00::/7
④ 出网走代理：应用不直连外网，统一从代理出
```

| 目标 | 说明 |
|---|---|
| `169.254.169.254` | AWS/GCP/Azure 元数据 |
| `100.100.100.200` | 阿里云元数据 |
| `metadata.tencentyun.com` | 腾讯云元数据 |

根本治理：**强制 IMDSv2**（需要 token + PUT 请求），或关掉元数据服务改用 IAM role 的其他传递方式。

## 27.13 WAF 的正确期待

| 能做 | 不能做 |
|---|---|
| 挡扫描器、挡已知 payload | 挡语义等价变形（`union all select`） |
| 虚拟补丁，争取修复时间 | 替代参数化查询 |
| 提供攻击日志 | 替代代码审计 |

调参顺序：先开 **audit/log 模式**跑一周 → 看误杀 → 再开 blocking → paranoia level 从 1 起，不要一上来 3。

误杀成本 > 漏杀成本时，业务会绕过你（加白名单、关 WAF），那时你的防护等于零。

## 27.14 DDoS 分层防御

| 层 | 手段 |
|---|---|
| L3/L4 流量 | 云清洗、Anycast、SYN cookies |
| L4 连接 | `limit_conn`、conntrack 调优 |
| L7 请求 | `limit_req`（按 IP / 按用户 / 按接口） |
| 应用 | 缓存、降级、排队、验证码 |
| 组织 | 预案、联系人、阈值预先约定 |

放大倍数参考：DNS 50×、NTP 500×、memcached **50000×**。

`limit_req burst` 是**排队数**，不是「额外的令牌」。`nodelay` 不提高吞吐，只把等待换成快速拒绝。

## 27.15 容器安全检查清单

```text
[ ] runAsNonRoot: true
[ ] allowPrivilegeEscalation: false
[ ] capabilities: drop: ["ALL"]，按需 add
[ ] readOnlyRootFilesystem: true（需要写的地方挂 emptyDir）
[ ] seccompProfile: RuntimeDefault
[ ] 不挂 docker.sock / containerd.sock / /proc / /sys
[ ] 不用 hostPID / hostNetwork / hostIPC
[ ] 镜像用 digest，不用 latest
[ ] 基础镜像 distroless 或 alpine，不带 shell
```

| 配置 | 实际含义 |
|---|---|
| `privileged: true` | 所有 capability 全开 + seccomp 关闭 = 没有隔离 |
| `CAP_SYS_ADMIN` | 能挂载、能改 namespace = 事实上的 root |
| 挂 `docker.sock` | 等于交出 daemon 控制权，只读挂载也挡不住 |
| `hostPID` + `/proc` | 能读所有进程的环境变量（含其他容器凭证） |

**容器 root ≠ 宿主机 root，前提是开了 USER namespace。** 没开就是同一个。

## 27.16 K8s RBAC 排错

```bash
kubectl auth can-i create pods --as=system:serviceaccount:prod:ci -n prod
kubectl auth can-i --list --as=system:serviceaccount:prod:ci -n prod
kubectl get rolebinding,clusterrolebinding -A -o wide | grep <sa>
```

| 现象 | 原因 |
|---|---|
| 权限「多出来了」 | 多条绑定取并集，找 ClusterRoleBinding |
| 权限「少了」 | RoleBinding 不跨命名空间 |
| 能读 secret 但只有一个 | `resourceNames` 限定 |
| 三个 `*` | 等于 cluster-admin |

高危组合（任意一个都能通向 node root）：

```text
create pods（可挂 hostPath）
create pods/exec（进任意 Pod 偷 SA token）
get secrets（直接读凭证）
create clusterrolebinding（自己给自己授权）
```

## 27.17 PSA 三级与 NetworkPolicy

| 级别 | 关键限制 |
|---|---|
| `privileged` | 无限制（默认） |
| `baseline` | 禁 `privileged`、禁 hostPath 高危路径、禁 hostNetwork |
| `restricted` | 再加：必须非 root、必须 drop ALL、必须 seccomp、必须设资源限制 |

三档标签可以并存：`enforce` 拦、`audit` 记、`warn` 提示。**先 `warn` 一周看影响面，再 `enforce`。**

```yaml
# 默认拒绝 + 放行 DNS
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: default-deny, namespace: prod}
spec:
  podSelector: {}
  policyTypes: ["Ingress", "Egress"]
---
# 单独一条放行 DNS，UDP 和 TCP 都要
  egress:
  - to: [{namespaceSelector: {matchLabels: {name: kube-system}}}]
    ports: [{protocol: UDP, port: 53}, {protocol: TCP, port: 53}]
```

**一旦有 Policy 选中某个 Pod，它就是默认拒绝。** 忘了放行 DNS 的现象是「所有外部依赖都超时」。

## 27.18 供应链与密钥

| 攻击 | 手法 | 防护 |
|---|---|---|
| Typosquatting | `reqeusts` 冒充 `requests` | 锁版本 + 私有源 + 人工 review |
| 依赖混淆 | 私有包名在公网抢注更高版本 | 锁源、`--index-url` 指向私有 |
| 接管废弃包 | 联系原作者移交维护权 | 依赖数量最小化、定期审计 |
| 攻破流水线 | 改 CI 脚本、偷 token | 最小权限 token、`pull_request_target` 慎用 |
| 镜像投毒 | 重推同名 tag | **用 digest**，`cosign` 验签 |

```bash
pip install --require-hashes -r requirements.txt
docker pull nginx@sha256:...
cosign verify --key cosign.pub $IMAGE
syft $IMAGE -o spdx-json > sbom.json
gitleaks detect --source . --verbose
```

密钥管理三条：

- 泄露主因是**提交、打印、传递**，不是被攻破。所以扫描（gitleaks）比换算法收益高。
- 轮换要**不停机**：新旧并存 → 切换 → 旧的下线。一次性替换必然出事故。
- `.gitignore` 不能移除**已提交**的文件，历史里还在。要用 `git filter-repo` 重写。

## 27.19 数据分级与脱敏

| 级别 | 例子 | 要求 |
|---|---|---|
| L1 公开 | 产品文档 | 无 |
| L2 内部 | 内部报表 | 登录可见 |
| L3 敏感 | 手机号、地址 | 加密存储、脱敏展示、访问审计 |
| L4 极敏感 | 身份证、银行卡、密码 | 字段级加密、双人审批、禁止导出 |

| 需求 | 做法 |
|---|---|
| 展示脱敏但保持可关联 | 带密钥的 HMAC（不是随机替换） |
| 需要还原 | 字段级加密（KMS 托管密钥） |
| 统计分析 | 聚合 / 分桶，不返回明细 |
| 测试环境 | 生成式假数据，不是「打星号」 |

磁盘加密防的是「硬盘被偷」，**不防**「数据库被拖」。字段级加密才防后者。

## 27.20 审计日志必带字段

```text
时间（UTC，带时区）   事件类型      操作者（用户 + 来源 IP）
动作（verb + 资源）   结果（成功/失败）   请求 ID
对象（改前/改后）     会话 ID       真实客户端 IP
```

| 坑 | 说明 |
|---|---|
| 记了 `$remote_addr` 但在 LB 后面 | 全是 LB 的 IP，要配 `real_ip` + `real_ip_recursive` |
| 日志可删 | `chattr +a` 只是提高门槛，root 能改；真正防篡改要靠外发 + 哈希链 |
| 写入前不脱敏 | 日志里的密码、token 比数据库泄露更常见 |
| 没有 `request_id` | 跨服务串不起来，排障只能靠时间猜 |

## 27.21 检测规则三条经验

```text
① 「失败 N 次 + 成功」比「失败 N 次」更值得告警（前者是进来了）
② 降误报靠加条件，不靠降阈值（加「失败率 ≥ 20%」排除 NAT）
③ 检出率 100% 但每天 500 条误报 = 0，因为没人看
```

| 场景 | 特征 | 常见误报源 |
|---|---|---|
| 暴力破解 | 单 IP 对单账号高频失败 | 无（特征够硬） |
| 撞库 | 单 IP 多账号、失败率高 | NAT 出口、共享代理 |
| 不可能旅行 | 两地距离 / 时间 > 900 km/h | VPN、移动网络出口 |
| 横向移动 | 内网主机访问多个 22/445/6379 | 运维跳板机、扫描器 |

## 27.22 应急响应六阶段

```text
① 准备   预案、联系人、取证工具包、离线介质
② 检测   告警 → 确认（不是所有告警都是事件）
③ 遏制   先止血：摘安全组 / 断出网 / 停服务
④ 根除   找入口、清持久化、打补丁
⑤ 恢复   重装 > 清理；分批上线、加强监控
⑥ 复盘   无指责、五个为什么、措施可验收
```

**顺序不能换：先遏制再分析。** 实验算过：137 分钟的「先观察」，换来 3 台机器感染和 26,773 元额外损失。

| 判断 | 结论 |
|---|---|
| 只拿到普通用户 | 清理 + 改密 + 排查持久化 |
| 确认拿到 root | **重装**，不给「可能还有后门」留余地 |
| 不确定有没有 root | 按「有」处理 |

取证四件套：`ps`（进程树）、`ss`（连接）、`crontab`（持久化）、`last`/`auth.log`（登录）。**先 dump 再分析**，不要在受害机上跑 `ps` 之后又重启。

## 27.23 复盘：五个为什么问到「能改」为止

```text
现象：Redis 未授权导致挖矿
① 为什么被挖矿？—— 6379 暴露在公网且无密码
② 为什么暴露？—— 部署时为了「方便联调」改了 bind
③ 为什么改 bind 没人发现？—— 没有配置基线检查
④ 为什么没有基线检查？—— 安全不在发布流程里
⑤ 为什么不在流程里？—— 没人负责这件事
→ 措施：把「端口暴露检查」加进 CI，一条命令验收
```

| 措施类型 | 例子 |
|---|---|
| 预防 | 默认配置模板、CI 检查、权限收紧 |
| 检测 | 新增告警规则、加审计字段 |
| 遏制 | 安全组默认拒绝、分段 |
| 恢复 | 备份验证、演练 |

每条措施要能用**一条命令**验收，否则等于没做。「加强安全意识」不是措施。

---

全书完。回到主页可以看到七本书、六套实验和三条学习路线。
