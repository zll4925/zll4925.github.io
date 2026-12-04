# 第六章　把 1.2GB 减到 20MB

::: note 本章要回答
镜像体积到底由什么构成？从 1.2GB 到 180MB 的每一步各省了多少？为什么 Go 应用能压到 15MB，而 Java 应用很难低于 80MB？
:::

## 先量，再改

体积治理最容易犯的错是凭感觉优化。先看数据：

```bash
docker history --no-trunc --format "{{.Size}}\t{{.CreatedBy}}" myapp:latest \
  | sort -h | tail -12
```

按大小排序，最大的几层一目了然。一个典型的 Spring Boot 镜像长这样：

```text
1.05GB   /bin/sh -c #(nop) ADD file:... in /        ← 基础镜像 openjdk:8
92.4MB   /bin/sh -c mvn -B package -DskipTests      ← 构建产物 + maven 缓存
61.2MB   /bin/sh -c #(nop) COPY dir:... in /app     ← 源码
18.7MB   /bin/sh -c apt-get update && apt-get ...   ← 装了几个工具
4.1MB    /bin/sh -c #(nop) COPY file:... in /app.jar
```

结论很清楚：**1.05GB 的基础镜像占了 87%**。这时候去优化 `apt-get` 是浪费时间，换个基础镜像立刻省一半。

## 基础镜像的体积阶梯

同一个运行时，官方通常提供三到四个变体。以 Python 为例：

| 镜像 | 体积 | 基于 | 适用场景 |
|---|---|---|---|
| `python:3.12` | 1.02GB | Debian 12 完整版 | 不推荐，几乎总能用 slim 替代 |
| `python:3.12-slim` | 130MB | Debian 12 slim | 通用默认选择 |
| `python:3.12-alpine` | 52MB | Alpine + musl | 体积敏感，但注意 glibc 兼容性 |
| `gcr.io/distroless/python3` | 57MB | 无 shell | 安全敏感，无法 `exec` 进去调试 |

其他语言的对照：

| 运行时 | 完整版 | slim | alpine | distroless |
|---|---|---|---|---|
| Node | `node:20` 1.10GB | `node:20-slim` 220MB | `node:20-alpine` 130MB | 约 90MB |
| Java | `openjdk:8` 643MB | — | `temurin:17-jre-alpine` 170MB | `distroless/java17` 220MB |
| Go | `golang:1.22` 800MB | — | — | `distroless/static` 2MB |
| Nginx | `nginx:1.25` 187MB | — | `nginx:1.25-alpine` 43MB | — |

**第一刀：换基础镜像。** 对那个 Spring Boot 应用，`openjdk:8` 换 `eclipse-temurin:17-jre`，1.05GB 降到 275MB。这一刀省了 775MB。

::: warn Alpine 的 musl 陷阱
Alpine 用的是 musl libc 而不是 glibc。绝大多数程序没问题，但三类会出问题：预编译的 glibc 二进制（比如某些 Oracle 客户端）、依赖 `nsswitch` 的 DNS 解析（`/etc/nsswitch.conf` 不存在时 `getaddrinfo` 行为不同）、Python 的 `manylinux` wheel（需要重新编译）。

遇到「alpine 镜像里 DNS 解析慢」「某个 .so 加载失败」，先怀疑 musl。
:::

## 第二刀：多阶段构建

基础镜像换完，镜像是 275MB + 应用 100MB = 375MB。但里面还有 Maven、JDK 编译器、源码——这些东西运行时完全用不到。

多阶段构建把它们挡在外面：

```dockerfile
# ---- 阶段 1：构建 ----
FROM maven:3.9-eclipse-temurin-17 AS builder
WORKDIR /build
COPY pom.xml .
RUN mvn -B dependency:go-offline          # 依赖先下载，单独一层
COPY src ./src
RUN mvn -B package -DskipTests

# ---- 阶段 2：运行 ----
FROM eclipse-temurin:17-jre
WORKDIR /app
COPY --from=builder /build/target/app.jar .
ENTRYPOINT ["java", "-jar", "/app.jar"]
```

关键在 `COPY --from=builder`：它只从 builder 阶段拷一个文件过来。builder 阶段的 800MB（Maven + JDK + 源码 + 依赖）**完全不进最终镜像**。

结果：375MB → 285MB（275MB JRE + 10MB jar）。省了 90MB，更重要的是镜像里没有源码和构建工具了。

同样的模式适用于所有编译型语言：

```dockerfile
# Go：从 800MB 到 15MB
FROM golang:1.22 AS builder
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -ldflags="-s -w" -o /server ./cmd/server

FROM scratch
COPY --from=builder /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=builder /usr/share/zoneinfo /usr/share/zoneinfo
COPY --from=builder /server /server
ENTRYPOINT ["/server"]
```

`CGO_ENABLED=0` 是必须的——它让 Go 静态链接，不依赖任何 libc，才能用 `scratch` 作为基础镜像。`-ldflags="-s -w"` 去掉符号表和调试信息，能再省 30%。

这个 Go 镜像最终 15MB 左右，其中 3MB 是 ca-certificates，1.5MB 是时区数据，10MB 是二进制本身。

## 第三刀：精简依赖

回到 Debian 系的镜像，`apt-get install` 有两个默认行为会偷偷装很多东西：

- **推荐包（Recommends）**：默认安装。`curl` 的推荐包里有 `ca-certificates`、`libcurl4` 等等，一套下来 30MB。
- **建议包（Suggests）**：默认不装，但有些包会带。

```dockerfile
# 默认行为
RUN apt-get update && apt-get install -y curl
# 装了 42 个包，58MB

# 加 --no-install-recommends
RUN apt-get update && apt-get install -y --no-install-recommends curl
# 装了 11 个包，9MB
```

一个 `--no-install-recommends` 省 49MB，成本是可能要手动补几个确实需要的包。

同理，Python 的 `pip install` 要加 `--no-cache-dir`（否则 wheel 缓存进镜像），Node 要 `npm ci --omit=dev`（不装 devDependencies）。

## 第四刀：Spring Boot 的分层 jar

Java 应用有个特殊问题：一个 80MB 的 fat jar，改一行代码就要重新 COPY 80MB，缓存完全失效。

Spring Boot 2.3 之后提供了 `layertools`，把 jar 拆成四层：

```dockerfile
FROM eclipse-temurin:17-jre AS builder
WORKDIR /extract
COPY target/app.jar app.jar
RUN java -Djarmode=layertools -jar app.jar extract

FROM eclipse-temurin:17-jre
WORKDIR /app
# 按变化频率从低到高拷贝
COPY --from=builder /extract/dependencies/ ./
COPY --from=builder /extract/spring-boot-loader/ ./
COPY --from=builder /extract/snapshot-dependencies/ ./
COPY --from=builder /extract/application/ ./
ENTRYPOINT ["java", "org.springframework.boot.loader.JarLauncher"]
```

四个层的体积和变化频率：

| 层 | 体积 | 变化频率 |
|---|---|---|
| `dependencies` | 约 45MB | 只在改 `pom.xml` 时变 |
| `spring-boot-loader` | 约 400KB | 几乎不变 |
| `snapshot-dependencies` | 约 5MB | 内部快照包更新时变 |
| `application` | 约 2MB | 每次改代码都变 |

效果：改业务代码时，只有最后 2MB 的层需要重建和推送。发布耗时从「推 80MB」降到「推 2MB」。

体积没变，但**发布速度变了 40 倍**。这在第 23 章讲镜像分发时会再提到。

## 体积的完整账本

把四刀串起来，一个真实的 Spring Boot 服务：

| 阶段 | 操作 | 体积 | 本步省下 |
|---|---|---|---|
| 起点 | `openjdk:8` + Maven 单阶段 | 1.20GB | — |
| 1 | 换 `eclipse-temurin:17-jre` | 375MB | 825MB |
| 2 | 多阶段，只拷 jar | 285MB | 90MB |
| 3 | `--no-install-recommends` + 清缓存 | 268MB | 17MB |
| 4 | 分层 jar（不影响体积，影响发布） | 268MB | 0 |
| 5 | `jlink` 裁剪运行时（只保留用到的模块） | 148MB | 120MB |

第 5 步值得单独说。`jlink` 能生成一个只含所需模块的定制 JRE：

```bash
jlink --add-modules java.base,java.logging,java.sql,java.naming \
      --strip-debug --no-man-pages --no-header-files \
      --compress=2 --output /opt/jre
```

一个完整的 JDK 17 是 275MB，`jlink` 裁完通常 40 到 60MB。加上应用本身，最终镜像能到 100MB 以内。

代价是构建复杂度上升，而且需要显式声明模块依赖——漏一个，运行时才报 `NoClassDefFoundError`。

## 一个必须说的取舍

体积不是越小越好。三个反例：

**distroless 没有 shell。** 出问题时你 `docker exec` 不进去，只能靠日志和 `kubectl debug` 的临时容器。团队没有对应的排障流程时，这个代价可能比省下的 100MB 大得多。

**scratch 没有 `ca-certificates`。** 所有 HTTPS 请求都会失败，报 `x509: certificate signed by unknown authority`。这是 Go 应用用 scratch 最常见的坑。

**alpine 的时区是 UTC。** 容器里 `date` 显示 UTC，日志时间戳和本地差 8 小时。要装 `tzdata` 并设 `TZ=Asia/Shanghai`。

::: tip 一句话记住
体积优化的顺序是固定的：先换基础镜像（省几百 MB），再多阶段（省构建工具），再精简依赖（省几十 MB），最后才是合并层和清缓存（省几 MB）。顺序反了，投入产出比会差十倍。
:::
