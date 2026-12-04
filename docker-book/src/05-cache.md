# 第五章　构建缓存：命中条件与失效链

::: note 本章要回答
为什么只改了一行代码，`npm install` 却重跑了一遍？缓存键到底由什么构成？BuildKit 的 `--mount=type=cache` 解决了什么老问题？
:::

## 缓存键的构成

Docker 的构建缓存是**按层**的。每一层有一个缓存键，键由三部分组成：

```text
缓存键 = 父层 ID  +  指令文本  +  相关文件的内容校验和
```

三者任何一个变了，这一层就未命中。而未命中意味着**它之后的所有层都未命中**——因为子层的键包含父层 ID，父层 ID 变了，子层自然全变。这就是「链式失效」。

不同指令的「相关文件」不一样：

| 指令 | 缓存键包含 | 什么情况下失效 |
|---|---|---|
| `RUN` | 父层 + 命令字符串 | 命令文本改一个字就失效（不管实际效果变没变） |
| `COPY src dst` | 父层 + `src` 下所有文件内容的 SHA-256 | 任何一个文件内容变化 |
| `ADD` | 同 `COPY`，另加 URL 内容 | 同上 |
| `ENV` / `ARG` / `WORKDIR` / `USER` | 父层 + 键值 | 值变了就失效 |
| `FROM` | 基础镜像的 digest | 基础镜像更新 |

注意 `RUN` 的特殊之处：**它只比对命令字符串，不关心命令实际做了什么。**

```dockerfile
RUN apt-get update && apt-get install -y curl
```

这行命令今天执行和三个月后执行，字符串一模一样，缓存直接命中——哪怕三个月后 `apt-get update` 拉到的索引已经完全不同。这就是为什么「缓存的 `apt` 索引会过期」是个经典陷阱：构建时用的是三个月前的索引，装包时 404。

## `COPY . .` 为什么毁掉一切

看这个最常见的结构：

```dockerfile
FROM node:20-slim
WORKDIR /app
COPY . .
RUN npm ci
RUN npm run build
CMD ["node", "dist/server.js"]
```

`COPY . .` 的缓存键是「当前目录下所有文件的 SHA-256 汇总」。你改了一个 `.ts` 文件，这层的键变了，于是：

```text
COPY . .         MISS   （因为源码变了）
RUN npm ci       MISS   （父层变了）
RUN npm run build MISS  （父层变了）
```

明明只改了一行代码，依赖却重装了一遍。在一个依赖 400 个包的 Node 项目里，这一下就是 90 秒到 3 分钟。

改成两段式：

```dockerfile
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build
```

改代码时：

```text
COPY package*.json ./   CACHED
RUN npm ci              CACHED
COPY . .                MISS
RUN npm run build       MISS
```

只剩最后两步，通常 5 到 10 秒。

这个技巧有个前提：**必须锁定依赖版本**。用 `npm ci` 而不是 `npm install`，用 `pip install -r requirements.txt` 配合 `--require-hashes`，用 `go mod download` 配合 `go.sum`。否则锁文件不变但实际装的版本变了，缓存命中反而制造了「同一个镜像 ID 却行为不同」的诡异问题。

## 缓存的作用域与 CI 的困境

本地构建时，缓存存在 `/var/lib/docker` 里，一直有效。但 CI 每次都是一个全新的 runner，缓存是空的。

于是就有了 `--cache-from`：

```bash
# 构建时指定「可以从哪些镜像里找缓存」
docker build --cache-from registry/app:latest -t registry/app:new .
```

它的原理是：拉取 `registry/app:latest` 的镜像，读取它的层元数据（`--build-arg BUILDKIT_INLINE_CACHE=1` 会把缓存元数据写进镜像），如果某一层的键匹配，就直接复用，不重新执行。

注意一个反直觉的点：**`--cache-from` 只能命中「完全相同的层」**。如果你的 `COPY . .` 层每次都不同，那它之后的层全都命中不了。所以这个机制对「依赖层」有效，对「代码层」无效。

要真正解决 CI 的缓存问题，需要 BuildKit 的 registry cache 后端：

```bash
docker buildx build \
  --cache-to type=registry,ref=registry/app:buildcache,mode=max \
  --cache-from type=registry,ref=registry/app:buildcache \
  -t registry/app:new .
```

`mode=max` 表示缓存所有中间层，不只是最终镜像里的层。这对多阶段构建很关键——构建阶段的层默认不进最终镜像，用 `mode=min` 就缓存不到。

## BuildKit 的 `--mount=type=cache`：跳出失效链

前面说「父层变了，子层全失效」。这个规则在包管理器缓存上代价极大：依赖没变，但因为前面的层变了，`pip install` 还是要重新下载所有包。

BuildKit 提供了一个绕开的机制：

```dockerfile
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt
```

这个 `cache` mount 挂载的目录**不在层里**，它在构建之间持久化，不进入最终镜像。所以：

- `pip install` 下载的包留在缓存里，下次构建直接复用，不用重新下载
- 缓存目录本身不占镜像体积
- 即使这一层因故重跑，下载也是秒级

效果对比（一个 60 个依赖的 Python 项目）：

```text
无 cache mount    pip install  42s   （每次全量下载）
有 cache mount    pip install   3s   （命中本地 wheel 缓存）
```

同样的用法适用于：

```dockerfile
# apt
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends curl

# npm
RUN --mount=type=cache,target=/root/.npm npm ci

# go
RUN --mount=type=cache,target=/go/pkg/mod go mod download

# cargo
RUN --mount=type=cache,target=/usr/local/cargo/registry cargo build --release
```

`sharing=locked` 是给 apt 用的，因为 apt 的缓存目录不支持并发访问。不加这个参数，两个构建并行时会互相破坏。

## `--mount=type=secret`：密钥不进层

这是一个安全上的必需功能。传统写法：

```dockerfile
# 危险：密钥永久留在镜像历史里
ARG NPM_TOKEN
RUN echo "//registry.npmjs.org/:_authToken=$NPM_TOKEN" > .npmrc && npm ci && rm .npmrc
```

`rm` 只是 whiteout，`ARG` 的值还在构建历史里（`docker history --no-trunc` 能看到）。

正确写法：

```dockerfile
RUN --mount=type=secret,id=npmrc,target=/root/.npmrc \
    npm ci
```

```bash
docker build --secret id=npmrc,src=$HOME/.npmrc .
```

密钥以 tmpfs 方式挂载，只在那一层执行期间存在，不写入任何层，也不出现在构建历史里。

## 怎么确认缓存到底命中了没有

```bash
docker build --progress=plain .
```

输出里每一步会标 `CACHED`：

```text
#8 [4/6] COPY package.json package-lock.json ./
#8 CACHED

#9 [5/6] RUN npm ci
#9 CACHED

#10 [6/6] COPY . .
#10 DONE 0.3s

#11 RUN npm run build
#11 DONE 7.2s
```

如果某个本该命中的层没命中，先怀疑三件事：

1. 上游有层变了（看它上面第一个 `DONE` 的位置）
2. `.dockerignore` 没排除掉会变的文件（比如日志、`.git`）
3. 用了 `ADD` 远程 URL（每次都重新下载，永远不命中）

## 缓存的三个反直觉之处

**第一，`COPY` 不看 mtime，只看内容。**

```bash
touch app.js          # 只改时间戳
docker build .        # 仍然 CACHED
```

这是好事，说明缓存键是基于内容哈希的。但反过来，如果你用 `tar` 打包再 `COPY` 进去，tar 里包含时间戳，内容哈希就变了——每次都不命中。

**第二，`RUN` 的缓存不看输入文件。**

```dockerfile
COPY script.sh /script.sh
RUN /script.sh        # 缓存键里没有 script.sh 的内容
```

`script.sh` 变了，`COPY` 层失效，`RUN` 层因为父层变了也失效。这是对的。但如果你在 `RUN` 里从网络下载东西，网络内容变了它不知道——这就是「不可复现构建」的根源之一。

**第三，多阶段构建的缓存是分开的。**

```dockerfile
FROM golang:1.22 AS builder
...
FROM alpine:3.19
COPY --from=builder /app/server /server
```

`builder` 阶段的层默认不进最终镜像，但**它们在本地缓存里是存在的**。所以本地重复构建很快，而 CI 里因为缓存没带过去，每次都要重跑。用 `--cache-to type=registry,mode=max` 才能把构建阶段的缓存也带上。

::: tip 一句话记住
缓存键 = 父层 + 指令文本 + 文件内容哈希。父层变了子层全变，所以顺序比什么都重要。依赖清单先拷、代码后拷，是唯一能同时保住速度和正确性的做法。
:::
