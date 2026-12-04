# 第七章　构建上下文：那 892MB 是怎么传上去的

::: note 本章要回答
`docker build .` 里的那个 `.` 到底是什么？为什么构建一开始就卡在 `transferring context`？`.dockerignore` 和 `.gitignore` 有什么区别？
:::

## 上下文不是「Dockerfile 所在目录」

很多人以为 `docker build .` 是「用当前目录的 Dockerfile 构建」。只对了一半。

`.` 是**构建上下文**（build context）：Docker 会把这个目录下的所有文件打包成一个 tar，发给 daemon（或 BuildKit）。Dockerfile 只是从这个包里读出来的一份文件。

```bash
docker build .
```

实际发生的事：

```text
1. CLI 递归扫描当前目录（跟随 .dockerignore 排除）
2. 打包成 tar（内存里或临时文件）
3. 通过 socket 发给 daemon
4. daemon 解包到一个临时目录
5. 从这个目录里读 Dockerfile
6. 执行构建
```

所以那句输出：

```text
=> [internal] load build context
=> => transferring context: 892.31MB
```

892MB 就是打包后的体积。每一次构建都要传一遍，哪怕你只改了一个字符。

更麻烦的是第 4 步：daemon 解包到 `/var/lib/docker/tmp/`，构建期间一直占着这块空间。上下文 892MB，同时跑三个构建就是 2.7GB 临时空间。

## 892MB 从哪来

一个典型的 Node 项目，不带 `.dockerignore`：

```text
node_modules/     620MB
.git/             180MB
dist/              45MB
coverage/          28MB
*.log              12MB
其他               7MB
────────────────────────
合计              892MB
```

而构建真正需要的只有：`package.json`、`package-lock.json`、`src/`、几个配置文件，加起来不到 1MB。

`.dockerignore` 一加：

```text
=> => transferring context: 4.12MB
```

从 892MB 到 4MB，构建启动时间从 8 秒降到 0.2 秒。

## `.dockerignore` 的写法

语法和 `.gitignore` 很像，但有几处关键差异。

```text
# 注释
.git
node_modules
dist
coverage

# 通配
*.log
**/*.tmp

# 排除某类但保留一个
*.md
!README.md

# 只排除根目录下的
/tmp

# 排除所有子目录下的同名目录
**/__pycache__
```

三个容易踩的差异：

**第一，`*` 不跨目录，`**` 才跨。** `.gitignore` 里 `dist` 会匹配任何层级的 `dist`，`.dockerignore` 里 `dist` 只匹配根目录下的。要匹配所有层级得写 `**/dist`。

**第二，不支持目录尾斜杠语义。** `.gitignore` 里 `build/` 表示「只匹配目录」，`.dockerignore` 里写了 `build/` 也能用，但语义是「匹配名字为 build 的目录或文件」，实际效果差不多。

**第三，`!` 取反的顺序有讲究。** 必须「先全部排除，再逐个放行」，反过来无效：

```text
# 正确
*
!package.json
!src

# 错误：!src 之后又被 * 覆盖了？不，是 * 在最前面，
# 所以 !src 有效；但如果写成
!src
*
# 那 src 还是会被排除
```

## 三个真实事故

**事故一：`.git` 进了镜像。**

```dockerfile
COPY . /app
```

镜像里就有完整的 `.git` 目录。任何拿到镜像的人都能 `git log`、`git show`，翻出三个月前误提交、后来又删掉的那个 AWS 密钥。

「删掉了」在 git 里不等于消失。历史还在。

**事故二：`.env` 进了镜像。**

```text
# .env
DATABASE_URL=postgres://admin:P@ssw0rd@db:5432/prod
STRIPE_KEY=sk_live_...
```

`COPY . .` 之后，这些值永久留在镜像层里。即使后面写了 `RUN rm .env`，也只是 whiteout（第 2 章讲过），`docker save` 出来解包还能看到。

**事故三：`node_modules` 进了镜像。**

这看起来只是体积问题，实际还会引发更隐蔽的故障：本地 `node_modules` 里可能有平台相关的二进制（比如 `sharp`、`bcrypt` 的预编译版本），本地是 macOS 的 arm64 版本，容器里是 Linux amd64，加载时直接报 `invalid ELF header`。

所以 `node_modules` 必须在 `.dockerignore` 里，让容器内重新 `npm ci`。

## 一个可以直接抄的模板

**Node 项目：**

```text
node_modules
npm-debug.log*
yarn-error.log*
.pnpm-store
.git
.gitignore
.DS_Store
*.md
!README.md
dist
build
coverage
.nyc_output
.env
.env.*
!.env.example
.idea
.vscode
*.log
Dockerfile
.dockerignore
docker-compose*.yml
```

**Python 项目：**

```text
__pycache__
*.py[cod]
*.egg-info
.pytest_cache
.mypy_cache
.ruff_cache
.venv
venv
env
.git
.idea
.vscode
*.log
.env
.env.*
!.env.example
htmlcov
.coverage
dist
build
Dockerfile
.dockerignore
```

**Go 项目：**

```text
.git
*.exe
*.test
*.out
vendor
bin
dist
.env
*.log
Dockerfile
.dockerignore
```

注意每个模板最后都排除了 `Dockerfile` 和 `.dockerignore` 自己。这不是必须的（Docker 会强制把 Dockerfile 加进上下文），但能减少干扰。

## 上下文的其他形式

`docker build` 的第一个参数除了本地目录，还支持：

```bash
# 从 stdin 读 Dockerfile，上下文是当前目录
docker build -f- . < Dockerfile

# 从 git 仓库构建（daemon 自己 clone）
docker build https://github.com/user/repo.git#main:subdir

# 从 tar 包构建
docker build - < context.tar.gz

# 完全不用上下文（Dockerfile 里不能有 COPY/ADD）
docker build -f Dockerfile.scratch -
```

**git 上下文**值得单独提一句。`docker build https://github.com/...` 是让 daemon 去 clone，不是本地 clone 再传。好处是不占本地带宽，坏处是需要 daemon 能访问外网，而且无法用私有凭证（除非配了 git credential helper）。

CI 里更常用的是本地上下文，因为代码已经在 runner 上了。

## BuildKit 带来的变化

BuildKit（Docker 23 之后默认）对上下文做了两个优化：

**第一，增量传输。** 本地构建时，BuildKit 会记录上次传了哪些文件，第二次只传变化的。所以 `transferring context: 892MB` 在第二次构建时可能变成 `transferring context: 1.2MB`。

**第二，`--mount=type=bind` 可以按需挂载。**

```dockerfile
RUN --mount=type=bind,source=.,target=/src,ro \
    cp /src/config.yaml /etc/app/
```

这种方式不把文件打进层，而是构建时临时挂载。适合「只需要读一下某个文件」的场景。

但它不能替代 `COPY`——`COPY` 的结果会进镜像层，`--mount=type=bind` 不会。要留下文件，还得 `COPY` 或 `cp` 到层里。

## 怎么知道上下文里到底有什么

Docker 没有直接列出上下文的命令，但可以自己模拟：

```bash
# 看打包后的大小（不真正构建）
tar -czf /tmp/ctx.tgz --exclude-from=.dockerignore . 2>/dev/null
ls -lh /tmp/ctx.tgz

# 看哪些文件最大
du -ah --exclude=.git . | sort -rh | head -20
```

如果 `du` 显示某个目录特别大，而它又不需要进镜像，就该进 `.dockerignore`。

::: tip 一句话记住
`docker build .` 的那个 `.` 是整个目录的打包上传，不是「Dockerfile 的位置」。`.dockerignore` 不是优化项，是必需品——它同时决定构建速度、镜像体积，以及会不会把密钥和 git 历史一起打包送出去。
:::
