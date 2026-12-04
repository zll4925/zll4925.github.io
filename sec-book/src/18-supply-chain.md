<!-- part: 第五部分　数据与供应链：从依赖到密钥 -->
# 第 18 章　供应链：你信任的每一层都可能被投毒

传统攻击打的是你的代码。供应链攻击打的是**你依赖的东西**——而这些东西你几乎从不审查。

一次成功的供应链攻击，能同时打中所有使用该组件的公司。

## 18.1 四种投毒方式

### 方式一：抢注相似包名（typosquatting）

```text
真实的：requests          （Python HTTP 库）
抢注的：request          requsts  re-quests

真实的：lodash
抢注的：1odash          （数字 1 冒充字母 l）
```

攻击者发布名字极像的包，等你打错字或者复制粘贴时中招。

安装时执行恶意代码的方式：

```text
setup.py 的 install 钩子（Python）
postinstall 脚本（npm）
init 函数（Go 的 init()）
```

### 方式二：接管废弃包

一个包没人维护了，作者把发布权转给「热心人」，新维护者加一段恶意代码，发个补丁版本。

2018 年的 `event-stream` 事件就是这样：一个广受欢迎的 npm 包，维护者把权限给了一个陌生人，后者加了针对比特币钱包的恶意代码。

### 方式三：依赖混淆（dependency confusion）

```text
公司内部包：@company/utils     （发布在私有源）
攻击者：在公共 npm 上发布同名包，版本号设得更高（99.0.0）
→ 包管理器优先拉公共源的「更新版本」
```

这是 2021 年被大量披露的攻击方式，Alex Birsan 用它打进了苹果、微软、PayPal 等几十家公司。

防御：

```text
✓ 私有源配置 scope，明确 @company/* 只从私有源拉
✓ 公共源禁止发布公司 scope（npm 支持）
✓ 锁定版本 + 哈希校验
```

### 方式四：攻破构建流水线

不投毒依赖，直接改你的构建产物。

```text
① 拿到 CI 的凭证（环境变量泄露、日志泄露、第三方 Action 投毒）
② 在构建过程中注入代码
③ 产物签名是真的（因为是你自己的 CI 签的）
```

SolarWinds 就是这样：攻击者进入构建系统，在编译时插入后门，签名和哈希全部正常。

**这类攻击最难防，因为所有验证都通过了。**

## 18.2 依赖管理：四道防线

### 第 1 道：锁定版本

```bash
# Python
pip freeze > requirements.txt       # 精确版本
pip install --require-hashes -r requirements.txt

# Node
npm ci                              # 用 package-lock.json，不用 ^ 范围
# package.json 里不要写 "^1.2.3"，写 "1.2.3"

# Go
go mod tidy                         # go.sum 自动校验哈希
```

`^1.2.3` 的意思是「允许 1.x.x 的任何更新」——这意味着每次 `npm install` 都可能拉到不同的代码。

### 第 2 道：哈希校验

```bash
# pip 的 --require-hashes
# requirements.txt 格式：
requests==2.31.0 \
    --hash=sha256:58cd2187c01e70e6e26505bca751777aa9f2ee0b7f4300988b709f44e013003f
```

哈希锁定的意义：**即使攻击者发布了同版本号的恶意包，哈希不匹配就装不上。**

### 第 3 道：私有源与代理

```bash
# pip.conf
[global]
index-url = https://pypi.internal/simple/
trusted-host = pypi.internal
```

```ini
# .npmrc
registry=https://npm.internal/
@company:registry=https://npm.internal/
```

私有源的价值：

```text
✓ 缓存，不受公网波动影响
✓ 审查，可以拦住新发布的包（比如「发布 24 小时内不允许使用」）
✓ 隔离，公网包出问题不影响已缓存的版本
```

「新包冷却期」是一个很实用的策略：**刚发布的包不立刻允许使用**，因为很多投毒包在几小时内就会被发现并下架。

### 第 4 道：SBOM

```bash
syft myapp:latest -o spdx-json > sbom.json
trivy sbom sbom.json
```

SBOM 的价值在「响应速度」：漏洞爆发时，能在几分钟内查出「哪些服务受影响」。

## 18.3 CI/CD：最值得攻击的目标

CI 系统通常有：

```text
✓ 源码读写权限
✓ 镜像仓库推送权限
✓ 生产环境部署凭证
✓ 云平台的 IAM 角色
```

**攻破 CI = 攻破一切。**

### 常见风险

```text
① PR 触发的流水线能读 secrets
   攻击者提一个 PR，在流水线里打印 secrets
   
② 第三方 Action / 插件被投毒
   用 actions/checkout@v3 这种浮动 tag，作者改了 tag 就中招

③ 构建日志泄露凭证
   set -x 打开了，或者报错时打印了环境变量

④ 构建产物可被替换
   构建和发布之间没有校验

⑤ 自托管 runner 复用了宿主机的凭证
   上一个任务的密钥还在环境里
```

### 加固清单

```yaml
# GitHub Actions 示例
jobs:
  build:
    runs-on: ubuntu-latest
    permissions:
      contents: read          # 默认给最小权限
      packages: write
    steps:
    - uses: actions/checkout@8f4b7f84864484a7bf31766abe9204da3cbe65b3   # 锁定 commit SHA
      with:
        persist-credentials: false    # 不让 git 把 token 留在 .git/config

    - name: Build
      run: |
        set +x                # 不要在日志里回显命令
        ./build.sh
      env:
        TOKEN: ${{ secrets.TOKEN }}

    - name: Scan
      run: trivy image --exit-code 1 --severity CRITICAL myapp:${{ github.sha }}
```

关键几点：

| 措施 | 作用 |
|---|---|
| `permissions` 最小化 | 默认 token 权限太大 |
| Action 锁 commit SHA | 防止 tag 被改 |
| `persist-credentials: false` | 防止 token 留在 `.git/config` |
| `set +x` | 防止命令回显 |
| 扫描失败即失败 | 不让有高危漏洞的镜像通过 |

### PR 流水线的特殊处理

来自 fork 的 PR **绝对不能**拿到 secrets：

```yaml
on: pull_request          # 不给 secrets
# 而不是
on: pull_request_target   # 给 secrets，且能跑 fork 的代码 —— 极度危险
```

`pull_request_target` 是一个著名的坑：它为了「让 fork 的 PR 能跑 CI」而给了 secrets 和写权限，如果 workflow 里 checkout 了 PR 的代码并执行，就等于让攻击者在你信任的环境里跑任意代码。

## 18.4 镜像：从构建到运行

```text
构建       多阶段构建，产物镜像不含编译工具
扫描       trivy / grype，HIGH+CRITICAL 阻断
签名       cosign，私钥在 KMS
验证       部署时验证签名（Kyverno）
运行时     只读根、非 root、drop caps（第 15 章）
```

### 最小镜像

```dockerfile
# 多阶段：构建环境不进最终镜像
FROM golang:1.22 AS build
WORKDIR /src
COPY . .
RUN CGO_ENABLED=0 go build -o /app ./cmd/server

# 最终镜像：只有二进制
FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /app /app
USER nonroot:nonroot
ENTRYPOINT ["/app"]
```

`distroless` 镜像里没有 shell、没有包管理器，攻击者即使拿到 RCE 也很难进一步利用——没有 `bash` 可用。

### 一个必须做的检查

```bash
# 镜像里有没有 shell、包管理器、编译工具
docker run --rm --entrypoint sh myimage -c "which bash sh apt yum curl wget gcc" 2>/dev/null
```

有这些不是错，但要知道它们的存在意味着「拿到 RCE 之后能干更多事」。

## 18.5 签名与验证的完整链路

```text
① 生成密钥对（私钥存 KMS，不落盘）
   cosign generate-key-pair

② 构建时签名
   cosign sign --key awskms:///alias/cosign myregistry/myapp@sha256:abc...

③ 生成 SBOM 并附加
   syft myapp -o spdx-json > sbom.json
   cosign attach sbom --sbom sbom.json myregistry/myapp@sha256:abc...

④ 部署时验证
   cosign verify --key cosign.pub myregistry/myapp@sha256:abc...
```

**注意 `@sha256:` 而不是 `:tag`。** tag 可以被覆盖，digest 不能。

```yaml
# K8s 里用 digest 而不是 tag
image: myregistry/myapp@sha256:abc123...
```

这是很多人忽略的一点：即使你验证了 `myapp:v1.2.3` 的签名，攻击者仍然可以把 `v1.2.3` 这个 tag 指向另一个镜像。用 digest 才能锁死。

## 18.6 供应链安全的现实评估

坦白说，完整的供应链安全很难做到。一个务实的优先级：

| 优先级 | 措施 | 成本 | 收益 |
|---|---|---|---|
| 1 | 锁定版本 + 哈希 | 低 | 高 |
| 2 | CI 最小权限 + Action 锁 SHA | 低 | 高 |
| 3 | 镜像扫描接入流水线 | 中 | 高 |
| 4 | 私有源 + 冷却期 | 中 | 中 |
| 5 | SBOM 生成与归档 | 中 | 中（应急时价值高） |
| 6 | 镜像签名 + 部署验证 | 高 | 中 |
| 7 | 可复现构建 | 很高 | 低（除极端场景） |

前三条投入产出比最高，建议先做完。

## 小结

- 供应链攻击打的是你依赖的东西，一次能打中所有使用者
- 四种方式：抢注包名、接管废弃包、依赖混淆、攻破构建流水线
- 四道防线：锁版本、哈希校验、私有源、SBOM
- CI 是最值得攻击的目标，因为它有全部凭证
- `pull_request_target` 是著名的坑
- 镜像用 digest 而不是 tag
- 优先级：锁版本 > CI 权限 > 扫描 > 私有源 > SBOM > 签名

下一章讲密钥：**怎么存、怎么轮换、怎么不泄露。**
