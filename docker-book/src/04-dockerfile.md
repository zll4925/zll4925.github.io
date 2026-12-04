<!-- part: 第二部分　镜像：构建、体积与缓存 -->

# 第四章　Dockerfile 的十二条规则

::: note 本章要回答
为什么同样的指令换个顺序，镜像就从 1.2GB 变成 180MB？`CMD` 和 `ENTRYPOINT` 到底什么关系？为什么 `EXPOSE 8080` 之后还是访问不了？
:::

Dockerfile 只有二十来条指令，语法五分钟能学完。但写出「小、快、安全」的 Dockerfile，靠的是理解每条指令在层和进程上留下了什么。下面十二条，每一条都对应一个真实踩过的坑。

## 一、顺序即语义：不常变的放前面

构建缓存的失效是**链式**的：某一层变了，它后面所有层都失效。所以层的顺序应该按「变化频率」从低到高排。

```dockerfile
# 反例：改一行代码，重装所有依赖
FROM node:20-slim
WORKDIR /app
COPY . .                    # 代码一变，这层失效
RUN npm ci                  # 于是依赖也重装，3 分钟
CMD ["node", "server.js"]
```

```dockerfile
# 正例：代码变了，只重跑最后一层
FROM node:20-slim
WORKDIR /app
COPY package.json package-lock.json ./   # 依赖清单很少变
RUN npm ci                               # 只在清单变时重跑
COPY . .                                 # 代码天天变，放最后
CMD ["node", "server.js"]
```

第二种写法下，改业务代码的构建耗时从 3 分钟降到 3 秒。这个差别在 CI 里是几十倍的账单差异。

## 二、一条 `RUN` 一层，写和删要在同一层

第 2 章讲过，跨层的删除只是 whiteout。所以「装完就清」必须写在同一条 `RUN` 里：

```dockerfile
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
```

拆成三条 `RUN`，镜像会大 30 到 60MB，而且这 60MB 永远删不掉。

同样的道理适用于 `pip install` 的缓存、`npm` 的 cache、`go build` 的模块缓存。

## 三、`CMD` 和 `ENTRYPOINT` 是「默认参数」与「固定命令」

这两个最容易被搞混。一句话说清：

```text
ENTRYPOINT  容器的「可执行文件」，不会被 docker run 后面的参数覆盖
CMD         默认参数，会被 docker run 后面的参数整体替换
```

组合起来有四种情况：

| Dockerfile | `docker run img` | `docker run img --help` |
|---|---|---|
| 只有 `CMD ["a","b"]` | 执行 `a b` | 执行 `--help` |
| 只有 `ENTRYPOINT ["a"]` | 执行 `a` | 执行 `a --help` |
| 两者都有 | 执行 `a b` | 执行 `a --help` |
| 都没有 | 报错 | 报错 |

实践建议：

- **服务类镜像**用 `ENTRYPOINT` 固定程序 + `CMD` 给默认参数。这样 `docker run img --port 9090` 能直接改参数。
- **工具类镜像**用 `ENTRYPOINT`，让容器像一个命令。
- **不要用 shell 形式**（`CMD java -jar app.jar`）。shell 形式会被包成 `sh -c "..."`，PID 1 变成 `sh`，信号转发失效（第 3 章讲过）。

## 四、`COPY` 优于 `ADD`

`ADD` 比 `COPY` 多两个功能：自动解压 tar、支持远程 URL。两个都是坑。

- 自动解压：你以为拷进去一个 `.tar.gz`，实际得到一个目录。想拷 tar 文件本身，只能用 `COPY`。
- 远程 URL：下载的文件权限是 600，而且不进构建缓存（每次都要重新下），还绕过了校验。

除了「确实要解压一个本地 tar」这一种情况，一律用 `COPY`。

## 五、`.dockerignore` 是必需品

没有 `.dockerignore`，`docker build` 会把整个目录（包括 `.git`、`node_modules`、`dist`、日志、测试数据）打包发给 daemon。这就是那句经典输出的来源：

```text
=> [internal] load build context
=> => transferring context: 892.31MB
```

892MB 的上下文，每次构建都要传一遍。加了 `.dockerignore` 之后通常能降到几 MB：

```text
.git
node_modules
dist
*.log
.env*
coverage
.idea
.vscode
**/__pycache__
```

第 7 章会专门讲这件事。

## 六、`ARG` 不进镜像，`ENV` 进

```dockerfile
ARG VERSION=1.0          # 构建时可用的变量，构建完就没了
ENV APP_VERSION=$VERSION # 写进镜像的 config，运行时可见
```

这条差别有安全含义：**`ARG` 的值会出现在构建历史里，`ENV` 的值会出现在 `docker inspect` 里。两者都不适合放密钥。**

构建时传参：

```bash
docker build --build-arg VERSION=2.0 .
```

`ARG` 还会影响缓存：`ARG` 的值变了，用到它的那一层以及之后所有层都失效。所以不要把「每次构建都不同」的值（比如 git commit hash）放在靠前的位置。

## 七、`WORKDIR` 用绝对路径，别用 `cd`

```dockerfile
# 反例：cd 只影响当前这条 RUN
RUN cd /app && npm install

# 正例
WORKDIR /app
RUN npm install
```

`WORKDIR` 会创建目录（如果不存在），并且对后续所有指令生效。`RUN cd` 只在那一条 `RUN` 的 shell 里有效，下一条 `RUN` 又回到原目录。

## 八、`USER` 要在最后切，且先建用户

默认容器以 root 运行。这是第 18 章的主题，但 Dockerfile 层面要做的就两件事：

```dockerfile
RUN groupadd -r app && useradd -r -g app -u 10001 app
# ... 所有需要 root 的操作（装包、改权限、建目录）...

USER 10001
CMD ["node", "server.js"]
```

注意顺序：`USER` 之后的 `RUN` 都以非 root 执行，所以装包必须在 `USER` 之前。

用数字 UID 而不是用户名，因为 K8s 的 `runAsNonRoot` 校验的是数字——如果镜像里没有对应的 `/etc/passwd` 条目，用名字会启动失败。

## 九、`COPY --chown` 而不是 `RUN chown -R`

这是体积杀手。看对比：

```dockerfile
# 反例：多一层，且这一层的大小等于整个目录
COPY . /app
RUN chown -R app:app /app        # 500MB 的目录 → 新增 500MB 的层

# 正例：复制时就设好属主，不新增层
COPY --chown=app:app . /app
```

`chown -R` 会修改每个文件的元数据，overlayfs 触发写时复制，把整个目录复制到新层。500MB 的代码目录，镜像直接多 500MB。

## 十、`EXPOSE` 不发布端口

```dockerfile
EXPOSE 8080
```

这一行**只写元数据**，不打开任何端口。它是给人和工具看的文档，`docker run -P` 会读它来做随机映射。

要真的能访问，必须 `-p`：

```bash
docker run -p 8080:8080 myapp
```

忘了 `-p` 是「容器起来了但访问不了」的第一大原因。

## 十一、`VOLUME` 有副作用

```dockerfile
VOLUME /data
```

这一行声明「这个目录应该挂卷」。看起来无害，但它有一个隐蔽的后果：**声明之后，后续层对该目录的修改会丢失。**

```dockerfile
VOLUME /data
RUN echo "config" > /data/config.txt   # 这行写入的内容，在容器启动时会被卷覆盖掉
```

因为容器启动时，Docker 会为 `/data` 挂一个空卷，把镜像里那一层的内容盖住。

正确做法是把 `VOLUME` 放在最后，或者干脆不在 Dockerfile 里声明，交给 `docker run -v` 或 compose 处理。

## 十二、不要在 `RUN` 里 `apt-get upgrade`

```dockerfile
# 危险
RUN apt-get update && apt-get upgrade -y
```

两个问题：

- **不可复现**。今天构建和明天构建，装到的包版本不同，同一个 Dockerfile 产出不同镜像。
- **可能破坏基础镜像的假设**。基础镜像里的某些包是被刻意固定版本的，升级会打破兼容性。

正确做法是定期重建基础镜像（`docker pull debian:12` 拿到最新的 patch 版本），而不是在应用镜像里升级。

同理，`apt-get update` 不要单独一条 `RUN`。缓存会过期，而 Docker 的层缓存不会——今天 `update` 的索引，明天装包时可能已经失效，导致 404。

## 一份综合起来的 Dockerfile

把十二条用上，一个 Python 服务的 Dockerfile 长这样：

```dockerfile
# ---- 构建阶段 ----
FROM python:3.12-slim AS builder

WORKDIR /build

# 只拷依赖清单，先装依赖（这一层最慢，也最稳定）
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ---- 运行阶段 ----
FROM python:3.12-slim

# 元数据
LABEL org.opencontainers.image.source="https://example.com/repo"

# 建用户（必须在装包之后、切用户之前）
RUN groupadd -r app && useradd -r -g app -u 10001 app

# 只拷装好的依赖，不拷编译工具链
COPY --from=builder /install /usr/local

WORKDIR /app
COPY --chown=app:app . .

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 10001
EXPOSE 8000
ENTRYPOINT ["python", "-m", "uvicorn"]
CMD ["app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

这份文件对应的镜像通常在 150MB 左右。如果用 `python:3.12`（完整版）单阶段构建，会是 1GB 以上。

::: tip 一句话记住
Dockerfile 的每一条指令都在回答两个问题：它产生多大一层？它让后面的缓存失效多少次？把这两个问题答对，Dockerfile 就写好了。
:::
