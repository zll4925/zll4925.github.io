# 第二十章　镜像供应链：你信任的到底是什么

::: note 本章要回答
`docker pull nginx` 拉下来的东西，你怎么知道它是官方发布的？为什么 tag 不能用于生产？一个 7MB 的 alpine 和一个 78MB 的 ubuntu，漏洞数量差多少？
:::

## 一次 pull 里有五次信任

```bash
docker pull nginx:1.25
```

这一条命令，你实际上信任了五件事：

```text
1. 这个镜像确实是 nginx 官方发布的
2. 它没有被中间人篡改（传输完整）
3. 它里面的所有依赖包都没有已知的严重漏洞
4. 它构建时用的基础镜像也是干净的
5. 它构建的机器没有被入侵
```

Docker 只保证了第 2 条（HTTPS + 内容哈希）。其余四条，靠的是约定和流程。

## 第一层：镜像从哪来

Docker Hub 上的镜像分三类：

| 类型 | 标识 | 谁维护 | 可信度 |
|---|---|---|---|
| 官方镜像（Official） | 无前缀，如 `nginx`、`postgres` | Docker 团队审核，上游项目维护 | 较高 |
| 认证镜像（Verified Publisher） | 有蓝色认证标 | 厂商自己维护 | 视厂商 |
| 普通用户镜像 | 带用户名，如 `someuser/nginx` | 任何人 | 未知 |

官方镜像大约 160 个，覆盖主流的基础组件。它们的特点是：构建脚本公开（在 `docker-library/official-images` 仓库），有明确的维护者，更新及时。

**普通用户镜像的风险在于名字。** 有一类攻击叫 typosquatting：注册一个拼写相近的名字。

```text
ngnix        ← nginx 的常见拼写错误
postgress    ← postgres 多一个 s
node-js      ← 正式的是 node
python3      ← 正式的是 python
```

这些镜像可能包含后门，也可能只是「一个好心人打包的版本」但长期不更新。无论哪种，都不该在生产环境用。

**规则：只用无前缀的官方镜像，或者你明确知道维护者的镜像。**

## 第二层：tag 是可变的

```bash
docker pull nginx:1.25
```

`1.25` 是一个 tag。tag 指向一个 manifest，而 manifest 是可以被重新推送覆盖的。

这意味着：

```text
今天 pull nginx:1.25  →  得到镜像 A
下个月 pull nginx:1.25  →  可能得到镜像 B（安全更新）
```

对于「打补丁」这是好事，对于「可复现构建」这是灾难——同一个 Dockerfile，两次构建产出不同的镜像，而且你无法从 tag 看出区别。

digest 不会变：

```bash
docker pull nginx@sha256:a8b1c2d3e4f5...
```

这个 digest 是 manifest 的 SHA-256，内容变了 digest 就变了。

生产环境的正确做法：

```dockerfile
FROM nginx@sha256:a8b1c2d3e4f5...
```

或者用「tag + 记录 digest」的方式：

```bash
# 构建时解析出 digest 并记录
docker buildx imagetools inspect nginx:1.25 --format '{{.Manifest.Digest}}'
# sha256:a8b1c2d3e4f5...

# 部署时用 digest
docker pull nginx@sha256:a8b1c2d3e4f5...
```

K8s 的 `imagePullPolicy: Always` 也不解决这个问题——它只是每次都去仓库问「这个 tag 现在指向什么」，如果 tag 被覆盖，拉到的就是新的。

::: warn tag 可变带来的实际风险
某次安全事件中，攻击者拿到了一个流行镜像仓库的推送权限，把 `latest` 指向了一个含后门的镜像。所有用 `latest` 的部署在下一次重启时自动拉到了恶意版本。

如果用的是 digest，这次攻击不会生效——digest 对不上，拉取直接失败。
:::

## 第三层：镜像里有什么

一个 `node:20` 镜像，解开后大约有：

```text
Debian 12 基础系统        约 350 个包
Node.js 运行时            1 个包 + 依赖
构建工具（npm、yarn）      若干
──────────────────────────────
合计                      约 400 个软件包
```

每个包都可能有 CVE。扫描工具（`trivy`、`docker scout`、`grype`）会告诉你「有 87 个漏洞，其中 12 个高危」。

但这个数字需要正确解读：

| 情况 | 是否真的可利用 |
|---|---|
| 漏洞在 `libssl` 里，但你的服务不处理外部 TLS | 低 |
| 漏洞在 `bash` 里，但镜像用 distroless 没有 bash | 不可利用 |
| 漏洞需要本地登录才能触发，但容器不对外提供 shell | 低 |
| 漏洞在 `openssl` 的解析路径上，你的服务直接暴露 | **高** |

所以「漏洞数」不是决策依据，「可利用性」才是。

一个实用的判断方法：**减少镜像里的包数量，比修复单个漏洞更有效。**

| 基础镜像 | 体积 | 包数 | 典型高危漏洞数 |
|---|---|---|---|
| `ubuntu:22.04` | 78MB | 90+ | 20 到 40 |
| `debian:12-slim` | 75MB | 60+ | 10 到 25 |
| `alpine:3.19` | 7MB | 15+ | 0 到 5 |
| `distroless/static` | 2MB | 0 | 0 |
| `scratch` | 0 | 0 | 0 |

这不是说 alpine 绝对更安全（musl 也有自己的问题），而是说**攻击面的大小和包数量正相关**。一个只有 15 个包的镜像，可被利用的入口远少于 400 个包的镜像。

## 第四层：构建过程可信吗

镜像的内容不只取决于 Dockerfile，还取决于构建时的环境：

```text
Dockerfile  →  构建机  →  镜像
                ↑
          这里可能被污染
```

三种污染方式：

**第一，构建时的网络下载被劫持。**

```dockerfile
RUN curl -fsSL https://example.com/install.sh | sh
```

如果这个 URL 被劫持，或者 `install.sh` 的内容变了，镜像就被污染了。而且这一步不可复现——今天和明天跑出来的结果不同。

正确做法是固定版本 + 校验哈希：

```dockerfile
RUN curl -fsSL https://example.com/tool-1.2.3.tar.gz -o /tmp/tool.tgz \
 && echo "a1b2c3d4...  /tmp/tool.tgz" | sha256sum -c - \
 && tar -xzf /tmp/tool.tgz -C /usr/local/bin
```

**第二，构建机被入侵。**

CI runner 如果被攻破，攻击者可以改构建脚本、注入恶意层。这类攻击最难发现，因为镜像的元数据看起来完全正常。

**第三，依赖包被投毒。**

npm、PyPI 上的包可以被作者（或攻破作者的人）更新。`RUN npm install` 如果不锁版本，可能装到被投毒的版本。

```bash
npm ci                    # 用 package-lock.json，锁定版本和哈希
pip install --require-hashes -r requirements.txt
```

`npm ci` 和 `--require-hashes` 都会校验包的完整性哈希，防止「同名但内容不同」的包。

## 第五层：签名与验证

前面四层都是「流程约束」，签名是「技术保证」。

**cosign（Sigstore）** 是目前最常用的方案：

```bash
# 签名
cosign sign --key cosign.key registry.example.com/app:v1.2.3

# 验证
cosign verify --key cosign.pub registry.example.com/app:v1.2.3
```

签名绑定的是 **digest**，不是 tag。所以即使 tag 被覆盖，验证也会失败。

更进一步的用法是 **keyless 签名**，用 OIDC 身份（比如 GitHub Actions 的工作负载身份）签名，不需要管理密钥：

```bash
cosign sign registry.example.com/app:v1.2.3
# 会打开浏览器做 OIDC 认证，签名记录写进透明日志（Rekor）
```

验证时可以指定「必须由这个仓库的 CI 签名」：

```bash
cosign verify registry.example.com/app:v1.2.3 \
  --certificate-identity=https://github.com/org/repo/.github/workflows/build.yml@refs/heads/main \
  --certificate-oidc-issuer=https://token.actions.githubusercontent.com
```

这样即使有人拿到了仓库的推送权限，只要不是从指定的 CI 流程构建的，签名验证就通不过。

## SBOM：镜像里到底有什么

SBOM（Software Bill of Materials）是一份「这个镜像包含哪些组件、什么版本、什么许可证」的清单。

```bash
# 用 syft 生成
syft registry.example.com/app:v1.2.3 -o spdx-json > sbom.json

# 用 trivy 生成并扫描
trivy image --format spdx-json -o sbom.json registry.example.com/app:v1.2.3
```

SBOM 的价值在于「事后追溯」：当某个库爆出 0-day（比如 Log4Shell），你不需要一个个镜像去查，只要在 SBOM 里搜 `log4j-core` 的版本。

没有 SBOM 的团队，遇到这种情况只能「把所有镜像重新构建一遍，希望已经修好了」。

## 一份可执行的清单

按重要性排序：

```text
必须做：
□ 基础镜像用官方镜像，且固定 digest
□ 依赖锁定版本（npm ci / --require-hashes / go.sum）
□ 定期重建镜像（不是改 tag，是重新 build 拿新的基础层）
□ CI 里的构建凭证最小权限

应该做：
□ 镜像扫描，高危漏洞有处置流程
□ 用 distroless 或 alpine 减少攻击面
□ 构建时不从网络下载未校验的文件

加分项：
□ cosign 签名 + 部署时验证
□ 生成 SBOM 并存档
□ 基础镜像有内部镜像仓库，做过安全审核
```

「定期重建」这一条最容易被忽略。很多团队的做法是「镜像构建一次，之后一直用」。但基础镜像的 CVE 在不断更新，一个两年前构建的镜像，可能积累了上百个已知漏洞。

重建的成本很低（CI 跑一次），收益是「自动获得所有上游的安全修复」。

::: tip 一句话记住
镜像供应链的安全不是「扫描通过就行」，而是五层信任的叠加：来源可信、内容不可变（digest）、包尽量少、构建过程可复现、签名可验证。少任何一层，前面几层都可能被绕过。
:::
