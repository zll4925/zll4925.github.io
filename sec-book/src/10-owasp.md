<!-- part: 第三部分　应用层：漏洞、边界与流量 -->
# 第 10 章　OWASP Top 10：运维该看哪几条

OWASP Top 10 是给开发者看的清单，但运维读它会有另一种收获：**很多条目最终是「部署配置」问题，不是代码问题。**

这一章按「运维能不能直接管」重新分类 2021 版的十条。

## 10.1 先看全貌

| # | 类别 | 主要责任方 | 运维能直接管吗 |
|---|---|---|---|
| A01 | 访问控制失效 | 开发 | 部分（网关、权限配置） |
| A02 | 加密机制失效 | 开发 + 运维 | **能**（TLS、存储加密） |
| A03 | 注入 | 开发 | 部分（WAF、最小权限） |
| A04 | 不安全设计 | 架构 | 否 |
| A05 | 安全配置错误 | **运维** | **能，且是主责** |
| A06 | 易受攻击的组件 | 运维 | **能**（依赖扫描、升级） |
| A07 | 身份认证失效 | 开发 + 运维 | 部分（SSO、MFA、限流） |
| A08 | 软件和数据完整性失效 | 运维 | **能**（签名验证、CI 安全） |
| A09 | 日志与监控失效 | **运维** | **能，且是主责** |
| A10 | SSRF | 开发 + 网络 | 部分（出口管控） |

**A05、A06、A08、A09 这四条，运维是主责。** 这一章重点讲这四条，其余几条讲「运维能做什么补充」。

## 10.2 A05 安全配置错误：运维的主战场

这一条常年排在前列，因为它的成因极其日常：

```text
① 默认账号没改          admin/admin
② 调试模式上线          DEBUG=True，报错页带堆栈和源码
③ 目录列表开启          /static/ 列出所有文件
④ 云存储桶公开          S3 bucket 允许 ListBucket
⑤ 不必要的功能开启      Swagger UI、Actuator、phpMyAdmin
⑥ 错误信息太详细        数据库报错直接返回给前端
⑦ 安全头缺失            没有 CSP、X-Frame-Options
⑧ 版本信息泄露          Server: nginx/1.18.0
```

### 一个可执行的检查清单

```bash
# ① 响应头里泄露了什么
curl -sI https://your-domain.com/ | grep -Ei "server|x-powered-by|x-aspnet"

# ② 调试/管理路径是否可达
for p in /debug /actuator /actuator/env /swagger-ui.html /api-docs /.git/config /.env; do
  code=$(curl -s -o /dev/null -w "%{http_code}" https://your-domain.com$p)
  [ "$code" != "404" ] && echo "$p → $code"
done

# ③ 目录列表
curl -s https://your-domain.com/static/ | grep -i "index of"

# ④ 安全头
curl -sI https://your-domain.com/ | grep -Ei "content-security-policy|x-frame-options|x-content-type-options|strict-transport-security"
```

第 ② 条最值得跑。`.git/config` 可访问意味着整个源码仓库泄露；`.env` 可访问意味着数据库密码泄露。

### 安全头：五个必配

```nginx
add_header X-Content-Type-Options "nosniff" always;
add_header X-Frame-Options "SAMEORIGIN" always;
add_header Referrer-Policy "strict-origin-when-cross-origin" always;
add_header Permissions-Policy "geolocation=(), microphone=(), camera=()" always;
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'self'" always;
```

| 头 | 挡什么 |
|---|---|
| `X-Content-Type-Options: nosniff` | 浏览器猜 MIME 类型导致的 XSS |
| `X-Frame-Options` | 点击劫持（iframe 套你的站） |
| `Referrer-Policy` | 跳转时把 URL 里的 token 泄露给第三方 |
| `Permissions-Policy` | 第三方脚本调用摄像头/麦克风 |
| `Content-Security-Policy` | XSS 的最后一道防线 |

CSP 是最有效的 XSS 缓解措施，也是最容易配错的。先从 `default-src 'self'` 开始，用 `Content-Security-Policy-Report-Only` 观察一周，看有哪些资源被拦，再逐步放开。

::: warn 隐藏版本号不是安全措施
```nginx
server_tokens off;
```

这只能挡住「按版本号找已知漏洞」的自动化扫描器。真正针对你的攻击者不需要版本号——他会直接试。

做了没坏处，但**不要把它当成加固**。真正的加固是打补丁。
:::

## 10.3 A06 易受攻击的组件：依赖是最大的攻击面

现代应用的代码量里，自己写的可能只占 10%，其余都是依赖。

```text
一个典型 Node.js 项目：直接依赖 30 个，间接依赖 800+
一个典型 Python 项目：直接依赖 20 个，间接依赖 150+
一个容器镜像：基础镜像 + 系统包，几百个 CVE 是常态
```

### 三个层次的扫描

```text
① 代码依赖     npm audit / pip-audit / govulncheck
② 容器镜像     trivy image / grype
③ 主机系统     trivy rootfs / 发行版的 security tracker
```

示例：

```bash
# Python
pip install pip-audit
pip-audit -r requirements.txt

# Node
npm audit --production

# 容器镜像
trivy image --severity HIGH,CRITICAL myapp:latest

# 文件系统
trivy fs --security-checks vuln .
```

### 怎么处理扫描结果

一个真实项目扫出来通常是几百个 CVE，全修不可能。分级：

```text
Critical + 有公开 EXP + 组件在请求路径上  → 24 小时内修
Critical + 无 EXP                        → 一周内
High + 在请求路径上                       → 一周内
High + 不在请求路径上                     → 一个月
Medium / Low                             → 随版本升级
```

「在请求路径上」是关键判断。一个只在构建时用的依赖有高危漏洞，优先级远低于一个处理用户输入的库。

### 锁定版本与校验

```bash
# Python：锁定 + 哈希校验
pip install --require-hashes -r requirements.txt

# Node：用 package-lock.json，不要用 ^ 范围
npm ci    # 而不是 npm install

# Go：go.sum 自动校验
```

`--require-hashes` 会校验每个包的哈希，防止「同一个版本号但内容被替换」——这是供应链攻击的常见手法。

## 10.4 A08 软件和数据完整性：供应链

2020 年的 SolarWinds、2021 年的 Codecov、2022 年的 `colors` 和 `node-ipc`——供应链攻击已经不是理论风险。

三个防线：

```text
① 来源可信    用私有源/代理，不从公网直接拉
② 内容校验    哈希、签名
③ 构建可追溯  SBOM、构建证明
```

### SBOM：你用了什么，得说得清

SBOM（Software Bill of Materials）是一份「这个镜像/应用包含哪些组件」的清单。

```bash
# 用 syft 生成
syft myapp:latest -o spdx-json > sbom.json

# 用 trivy 扫描 SBOM（不用重新拉镜像）
trivy sbom sbom.json
```

它的价值在「漏洞爆发时的响应速度」：Log4Shell 出来那天，能五分钟内回答「我们哪些服务用了 log4j」的团队，和花两天翻代码的团队，损失完全不同。

### 镜像签名

```bash
# 用 cosign 签名
cosign sign --key cosign.key myregistry/myapp:v1.2.3

# 部署前验证
cosign verify --key cosign.pub myregistry/myapp:v1.2.3
```

K8s 里可以用 Kyverno 或 OPA Gatekeeper 强制「只允许已签名的镜像」，第 17 章会讲。

## 10.5 A09 日志与监控：出事之后能不能查清

这一条经常被当成「运维的日常」，但它其实是安全能力的基础。

没有日志，你：

```text
✗ 不知道有没有被入侵
✗ 不知道入侵者做了什么
✗ 不知道泄露了什么数据
✗ 无法向监管和客户交代
```

### 必记的四类事件

```text
① 认证事件    登录成功/失败、MFA 失败、密码修改、账号锁定
② 授权事件    权限变更、角色分配、越权尝试
③ 数据事件    批量导出、删除、敏感字段访问
④ 管理事件    配置变更、服务重启、部署
```

每条至少包含：

```text
时间（带时区）、用户 ID、来源 IP、操作、对象、结果、请求 ID
```

### 日志的三个原则

```text
① 集中    不能只存在本机（攻击者会删）
② 只追加  应用只能写，不能改不能删
③ 有保留  至少 6 个月，合规场景更长
```

第 ② 条的实现：日志直接写到远端的 syslog / Kafka / 对象存储，本机不留或只留短期缓冲。

```bash
# rsyslog 转发到远端
# /etc/rsyslog.d/50-forward.conf
*.* @@log-server.internal:6514
```

第 21 章会展开讲审计日志的设计。

## 10.6 其余六条：运维能补什么

### A01 访问控制失效

运维能做：

```text
✓ 网关层统一鉴权，别只靠应用
✓ 管理接口独立域名 + IP 白名单
✓ 定期导出权限清单做审计
```

### A02 加密机制失效

运维能做：

```text
✓ 强制 HTTPS（HSTS）
✓ 数据库连接用 TLS
✓ 备份加密
✓ 敏感字段加密存储（这个要开发配合）
```

### A03 注入

运维能做：

```text
✓ 数据库账号最小权限（应用账号不能 DROP）
✓ 开启慢查询和全量日志，便于事后分析
✓ WAF 作为补充（不是替代）
```

### A04 不安全设计

这一条运维插不上手，但可以推动：

```text
✓ 上线前的安全评审（威胁建模，第 1 章）
✓ 把「安全设计」纳入技术方案模板
```

### A07 身份认证失效

运维能做：

```text
✓ 统一 SSO，减少独立账号体系
✓ 强制 MFA（至少管理后台）
✓ 登录接口限流
✓ 检查密码存储是否用了强哈希
```

### A10 SSRF

运维能做：

```text
✓ 出口管控（第 8 章）——这是最有效的一条
✓ 禁止应用访问云元数据地址（169.254.169.254）
✓ 内网服务加认证，不依赖「内网可信」
```

## 10.7 一张运维视角的优先级表

如果只能做五件事：

| 优先级 | 事项 | 覆盖的 OWASP 条目 | 成本 |
|---|---|---|---|
| 1 | 关闭调试接口与默认账号 | A05 | 低 |
| 2 | 依赖与镜像扫描接入 CI | A06 | 中 |
| 3 | 集中日志 + 关键事件告警 | A09 | 中 |
| 4 | 出口管控 + 元数据地址封禁 | A10 | 低 |
| 5 | 强制 HTTPS + 安全头 | A02 / A05 | 低 |

这五件做完，能挡掉大部分「 opportunistic 」攻击——就是那种扫描器批量扫、看到洞就打的攻击。

**真正有针对性的攻击挡不住，但那需要另一套能力（检测与响应），是第六部分的内容。**

## 小结

- OWASP Top 10 里 A05、A06、A08、A09 是运维主责
- 配置错误的检查要写成脚本，定期跑
- 依赖扫描分三层：代码、镜像、主机
- 漏洞处理按「是否在请求路径上」分级
- SBOM 的价值在漏洞爆发时的响应速度
- 日志三原则：集中、只追加、有保留
- 运维能补的五件事：关调试、扫依赖、集中日志、出口管控、强制 HTTPS

下一章深入最经典的漏洞类型：**注入。**
