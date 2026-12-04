# 第 19 章　密钥管理：泄露往往不是被攻破，是被提交

先看一组事实：

```text
GitHub 上每天新增的泄露凭证：数万条
从提交到被扫描到利用：平均几分钟
大部分泄露的密钥从未被轮换
```

密钥泄露最常见的路径不是「黑客攻破了服务器」，而是：

```text
✗ 提交到 Git（然后推到公开仓库）
✗ 写在配置文件里，配置进了镜像
✗ 打印在日志里
✗ 通过聊天工具发给同事
✗ 存在 CI 的环境变量里，被 PR 打印出来
```

这一章讲：密钥的生命周期怎么管、存在哪、怎么轮换、以及泄露之后怎么办。

## 19.1 一个密钥的完整生命周期

```text
生成 → 分发 → 存储 → 使用 → 轮换 → 吊销
```

大部分团队只做了「生成」和「使用」，中间和后面全跳过。

| 阶段 | 常见错误 |
|---|---|
| 生成 | 用弱随机、用可预测的值、长度不够 |
| 分发 | 通过 IM/邮件发送、写进文档 |
| 存储 | 明文配置文件、环境变量、代码仓库 |
| 使用 | 打印到日志、传给子进程、暴露在错误信息里 |
| 轮换 | 从不轮换、或轮换导致大规模故障 |
| 吊销 | 没有吊销机制、泄露了只能等它过期 |

## 19.2 存储：三个层次

### 层次一：加密的配置文件（最低要求）

```bash
# 用 ansible-vault / sops 加密
sops --encrypt --age age1... secrets.yaml > secrets.enc.yaml
```

**关键点：密钥本身不能和加密文件放在一起。** 加密文件进 Git，解密密钥在 KMS 或环境变量里。

这只能防「仓库泄露」，防不住「机器被攻破」。

### 层次二：集中式密钥管理

HashiCorp Vault 是事实标准：

```bash
# 写入
vault kv put secret/myapp db_password=xxx api_key=yyy

# 读取（应用启动时）
vault kv get -field=db_password secret/myapp
```

核心能力：

```text
✓ 访问控制（谁能读哪个路径）
✓ 审计（谁在什么时候读了什么）
✓ 动态凭证（按需生成短期数据库账号）
✓ 租约（到期自动失效）
✓ 加密即服务（应用不接触密钥）
```

**动态凭证是最有价值的功能：**

```text
传统：数据库有一个长期密码，所有应用共用
Vault：每次连接时申请一个临时账号，有效期 1 小时，到期自动删除
```

即使凭证泄露，攻击者也只有 1 小时的窗口。

### 层次三：云厂商的托管服务

```text
AWS      Secrets Manager / Parameter Store / KMS
阿里云    KMS / 凭据管家
腾讯云    SSM / KMS
```

优势是「不用自己运维」，且和 IAM 天然集成。

### K8s 里的做法

```yaml
# External Secrets Operator：把 Vault 的内容同步成 K8s Secret
apiVersion: external-secrets.io/v1beta1
kind: ExternalSecret
metadata:
  name: db-credentials
spec:
  refreshInterval: 1h
  secretStoreRef:
    name: vault-backend
    kind: SecretStore
  target:
    name: db-credentials
  data:
  - secretKey: password
    remoteRef:
      key: secret/myapp
      property: db_password
```

或者用 Secrets Store CSI Driver 直接挂载，**Secret 根本不落 etcd**：

```yaml
volumes:
- name: secrets
  csi:
    driver: secrets-store.csi.k8s.io
    readOnly: true
    volumeAttributes:
      secretProviderClass: vault-db
```

## 19.3 防泄露：在提交之前拦住

这是投入产出比最高的一环。

### 本地钩子

```bash
# 用 gitleaks 做 pre-commit 检查
pip install pre-commit
```

```yaml
# .pre-commit-config.yaml
repos:
- repo: https://github.com/gitleaks/gitleaks
  rev: v8.18.0
  hooks:
  - id: gitleaks
```

### CI 里扫全历史

```bash
# 扫整个 Git 历史（不只是当前文件）
gitleaks detect --source . --verbose

# 扫暂存区（提交前）
gitleaks protect --staged
```

### 常见的高危模式

```text
AWS Access Key     AKIA[0-9A-Z]{16}
私钥               -----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----
JWT                eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.
Slack Token        xox[baprs]-[0-9a-zA-Z-]{10,}
GitHub Token       gh[pousr]_[A-Za-z0-9]{36}
```

### 一个真实的细节：`.gitignore` 不够

```text
.gitignore 只能阻止「未被跟踪」的文件
已经提交过的文件，加进 .gitignore 也不会被移除
```

所以：

```bash
# 检查历史里有没有敏感文件
git log --all --full-history -- "*.env" "*.pem" "*.key" "config/secrets*"

# 如果已经提交，需要重写历史（BFG / git filter-repo）
```

**重写历史之后必须立刻轮换密钥**——因为历史可能已经被克隆、被缓存、被镜像。

## 19.4 轮换：最容易被跳过的一步

「密钥要定期轮换」是一条人人都知道、几乎没人执行的原则。

原因很现实：

```text
✗ 不知道有哪些密钥
✗ 不知道谁在用
✗ 轮换要停机
✗ 轮换出过事故，不敢再动
```

### 先解决「不知道有哪些」

建一个清单，至少包含：

```text
密钥名称
用途
存放位置
负责人
创建时间
上次轮换时间
关联的服务
```

可以从这些地方自动发现：

```bash
# 代码里的硬编码
gitleaks detect --source . --no-git

# K8s Secret
kubectl get secrets -A -o json | jq -r '.items[] | "\(.metadata.namespace)/\(.metadata.name)"'

# 云上的长期凭证
aws iam list-access-keys --query "AccessKeyMetadata[?Status=='Active']"

# 超过 90 天的
aws iam list-access-keys --query "AccessKeyMetadata[?CreateDate<='2026-09-01']"
```

### 轮换要设计成「不停机」

以数据库密码为例，正确的轮换顺序：

```text
① 创建新密码（旧密码仍然有效）
② 把新密码写入密钥管理系统
③ 逐步让应用使用新密码（滚动重启）
④ 确认所有实例都用新密码
⑤ 停用旧密码
⑥ 观察一周，确认无异常
⑦ 删除旧密码
```

关键是 ①② 步：**新旧密码并存一段时间**，这样滚动重启期间不会中断。

如果数据库不支持多密码（MySQL 8 之前），需要用「双账号」方案：

```text
账号 app_v1 / app_v2 交替使用
轮换时：创建 app_v2，切换应用，删除 app_v1
下次：反过来
```

### 自动化轮换

```yaml
# AWS Secrets Manager 的自动轮换
Resources:
  DBSecret:
    Type: AWS::SecretsManager::Secret
    Properties:
      Name: prod/db/password
      GenerateSecretString:
        SecretStringTemplate: '{"username": "app"}'
        GenerateStringKey: password
        PasswordLength: 32
      RotationRules:
        AutomaticallyAfterDays: 30
```

配合 Lambda 做实际的轮换逻辑（改数据库密码 + 更新 Secret）。

## 19.5 泄露之后：一份应急清单

发现密钥泄露（比如被 gitleaks 拦下、或者收到 GitHub 的 secret scanning 告警），按这个顺序做：

```text
① 立即吊销         先让密钥失效，别管影响
② 评估影响         这个密钥能访问什么？有没有被用过？
③ 排查使用记录     云厂商的 Access Log、应用的审计日志
④ 轮换             生成新密钥，更新所有使用方
⑤ 清理历史         从 Git 历史里移除（如果提交过）
⑥ 复盘             怎么泄露的，怎么防下次
```

第 ① 步最容易犹豫：「先确认一下有没有被用」——不要。**先吊销，再评估。** 多停几分钟服务的代价，远小于数据泄露。

第 ③ 步的关键是「有没有异常调用」：

```bash
# AWS CloudTrail 查某个 AccessKey 的调用
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=AccessKeyId,AttributeValue=AKIA... \
  --start-time 2026-12-01T00:00:00Z
```

如果看到来自陌生 IP、陌生地域的调用，说明已经被用了。

## 19.6 几个具体的坑

### 坑一：环境变量会被子进程继承

```python
os.environ["DB_PASSWORD"] = "xxx"
subprocess.run(["some-tool"])     # some-tool 能读到 DB_PASSWORD
```

如果 `some-tool` 是第三方的、或者会打印环境，密码就泄露了。

更好的做法：用文件或 stdin 传递，用完即删。

### 坑二：错误信息带出密钥

```python
# 危险
raise Exception(f"connect failed: {dsn}")     # dsn 里有密码
```

日志里出现 `mysql://user:password@host/db` 是很常见的泄露方式。

### 坑三：崩溃转储

```bash
# core dump 里可能有内存中的密钥
ulimit -c 0        # 关闭 core dump
```

第 5 章的 `fs.suid_dumpable = 0` 也是这个目的。

### 坑四：备份里的密钥

```text
数据库备份 → 里面有 users 表（密码哈希）
配置文件备份 → 里面有数据库密码
```

备份必须加密，且加密密钥不能和备份放在一起。

## 19.7 一个可以今天做的检查

```bash
# ① 仓库里有没有硬编码密钥
gitleaks detect --source . --no-git -v

# ② 环境变量里有没有明文密码
env | grep -iE "pass|secret|token|key" | grep -v "^\s*$"

# ③ 配置文件里的密码
grep -rniE "(password|passwd|secret|api_key)\s*[:=]\s*['\"]?[a-zA-Z0-9]" \
  /etc /opt --include="*.conf" --include="*.yaml" --include="*.yml" 2>/dev/null | head

# ④ 云上超过 90 天的 AccessKey
aws iam list-access-keys --query \
  "AccessKeyMetadata[?CreateDate<='$(date -d '-90 days' +%Y-%m-%d)'].[UserName,AccessKeyId,CreateDate]"

# ⑤ K8s 里有多少 Secret
kubectl get secrets -A --no-headers | wc -l
```

第 ④ 条在大部分云账号里都会有发现。

## 小结

- 密钥泄露主要不是被攻破，是被提交、被打印、被传递
- 存储三层次：加密配置、Vault、云托管
- 动态凭证能把「永久泄露」变成「1 小时窗口」
- 在提交前拦住（pre-commit + CI 扫描）投入产出比最高
- `.gitignore` 不能移除已提交的文件，重写历史后必须轮换
- 轮换要设计成不停机：新旧并存、滚动切换
- 泄露后的第一动作是吊销，不是评估
- 环境变量、错误信息、core dump 都是泄露渠道

下一章讲数据本身：**加密、脱敏、以及「数据出了边界」之后怎么办。**
