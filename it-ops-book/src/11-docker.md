# 第 11 章　Docker 实战:从命令到 Dockerfile

理论讲完了,这一章全是手上的活。

## 六条命令,覆盖日常 80%

```bash
docker ps -a                      # 看所有容器(不加 -a 只看运行中的)
docker logs -f --tail 100 web     # 看日志(-f 实时,--tail 只看最后 100 行)
docker exec -it web bash          # 进容器内部(排查第一动作)
docker stop web && docker rm web  # 停 + 删
docker images                     # 本地有哪些镜像
docker pull nginx:1.27            # 拉镜像(生产千万别用 latest)
```

::: note 为什么不要用 latest
`latest` 是个"会变的标签"。今天拉和明天拉可能不是同一个东西,导致"相同的部署,不同的结果"。

生产环境必须钉死版本:`nginx:1.27.3`、`redis:7.2.4`。**镜像不可变,是一切可重复交付的前提。**
:::

## `docker run` 的那堆参数,其实都在补容器的"短板"

容器是隔离的,所以你要手动把"外面的东西"接进去:

```bash
docker run -d \
  --name order-api \
  -p 8080:8080 \                          # 宿主机端口:容器端口
  -v /data/order/logs:/app/logs \         # 挂目录(日志、上传文件)
  -v /data/order/conf:/app/conf:ro \      # :ro 只读,更安全
  -e SPRING_PROFILES_ACTIVE=prod \        # 环境变量(配置注入)
  -e DB_HOST=10.0.1.30 \
  --restart=unless-stopped \              # 挂了自动重启(别用 always,手动停会被拉起)
  --memory=2g --cpus=2 \                  # 资源限制(防止一个容器吃垮机器)
  --health-cmd="curl -f http://localhost:8080/health || exit 1" \
  --health-interval=10s \
  registry.cn-hangzhou.aliyuncs.com/shop/order-api:1.4.2
```

四个最常用的参数,记住它们的"为什么要":

| 参数 | 解决什么 | 不加会怎样 |
|---|---|---|
| `-p 8080:8080` | 对外暴露端口 | 宿主机连不上 |
| `-v 宿主:容器` | 数据持久化 | 容器删了,数据/日志全丢 |
| `-e KEY=VALUE` | 注入配置 | 只能把配置烤进镜像,一改就得重新构建 |
| `--restart` | 进程崩了自动拉起 | 半夜崩了没人知道 |

**其中 `-v` 是最容易出事的**。请记住一条:**容器里除了代码,什么都不该存。** 日志、上传文件、数据库文件,全部要挂出来。

## Dockerfile:把"怎么装"写成代码

Dockerfile 是一份说明书,`docker build` 按它一层层叠出镜像。

| 指令 | 作用 | 常见写法 |
|---|---|---|
| `FROM` | 基础镜像 | `FROM eclipse-temurin:21-jre` |
| `WORKDIR` | 工作目录 | `WORKDIR /app` |
| `COPY` | 复制文件进镜像 | `COPY target/app.jar .` |
| `RUN` | 构建时执行命令 | `RUN apt-get update && apt-get install -y curl` |
| `ENV` | 环境变量 | `ENV TZ=Asia/Shanghai` |
| `EXPOSE` | 声明端口(仅文档性质) | `EXPOSE 8080` |
| `USER` | 切换运行用户 | `USER 1000` |
| `ENTRYPOINT` / `CMD` | 启动命令 | `ENTRYPOINT ["java","-jar","app.jar"]` |

一个 Java 服务的生产级 Dockerfile:

```dockerfile
# ---- 构建阶段 ----
FROM maven:3.9-eclipse-temurin-21 AS builder
WORKDIR /build
COPY pom.xml .
RUN mvn -B dependency:go-offline        # 先下载依赖,利用层缓存
COPY src ./src
RUN mvn -B clean package -DskipTests

# ---- 运行阶段 ----
FROM eclipse-temurin:21-jre-alpine
WORKDIR /app

RUN addgroup -S app && adduser -S -G app app   # 建非 root 用户
ENV TZ=Asia/Shanghai JAVA_OPTS="-Xms512m -Xmx1024m"

COPY --from=builder /build/target/*.jar app.jar

USER app
EXPOSE 8080
ENTRYPOINT ["sh","-c","exec java $JAVA_OPTS -jar app.jar"]
```

这个文件里有四个关键工程实践,值得逐条理解:

**① 多阶段构建** —— 构建用完整的 Maven 镜像(几百 M),运行只用 JRE(几十 M)。**最终镜像里没有源码、没有 Maven、没有构建缓存**,体积小、攻击面小。

**② 先 COPY 依赖清单,再 COPY 源码** —— 因为 Docker 的层缓存是"这层没变就复用"。代码天天改,依赖很少变。这个顺序能让每次构建从 3 分钟降到 10 秒。

**③ 用非 root 用户运行** —— `USER app`。容器里默认是 root,一旦被逃逸就是宿主机 root。这一行是安全基线(第 24 章)的硬要求。

**④ `exec` 启动** —— `sh -c "exec java ..."` 让 java 进程变成 PID 1,能正常接收停止信号。不加 `exec` 的话,`docker stop` 会等 10 秒然后强杀,导致服务不能优雅退出。

```bash
docker build -t order-api:1.4.2 .
docker tag order-api:1.4.2 registry.cn-hangzhou.aliyuncs.com/shop/order-api:1.4.2
docker push registry.cn-hangzhou.aliyuncs.com/shop/order-api:1.4.2
```

## 排查容器问题的四板斧

```bash
docker ps -a                 # ① 先看状态:Exited?Restarting?Up 但不健康?
docker logs --tail 200 web   # ② 看日志(90% 的问题这里就有答案)
docker inspect web | grep -A5 State    # ③ 看退出码、OOM、健康检查结果
docker exec -it web sh       # ④ 进去看:进程在不在、端口通不通、磁盘满不满
```

退出码会说话,背这几个:

| 退出码 | 含义 | 常见原因 |
|---|---|---|
| 0 | 正常退出 | 主进程跑完就结束了 |
| 1 | 应用报错 | 配置错、连不上数据库 |
| **137** | 被 SIGKILL 杀 | **内存超限被 OOM,最经典** |
| 143 | 被 SIGTERM 停 | 正常 `docker stop` |
| 126/127 | 命令不能执行/找不到 | 入口脚本权限或路径错 |

看到 137,直接去 `docker inspect` 看 `OOMKilled` 是不是 true,然后调 `-m` 或者查内存泄漏。

::: warn 三个高频坑
1. **容器里时间不对** —— 挂 `-v /etc/localtime:/etc/localtime:ro` 或设 `TZ=Asia/Shanghai`,否则日志时间差 8 小时。
2. **磁盘被镜像撑爆** —— `/var/lib/docker` 会越用越大,定期 `docker system prune -af --filter "until=168h"`(先确认没有要留的容器)。
3. **改了配置没生效** —— 配置是挂载进去的,`docker restart` 才重新读;`docker exec` 里手改的文件,容器一删就没。
:::

::: do 动手试试
1. 用上面的 Java Dockerfile 思路(或者换成 Python)构建一个你自己的镜像,要求:体积小于 200M、非 root 运行。
2. 故意做错:给容器 `--memory=64m` 跑一个吃内存的程序,然后 `docker inspect` 看 `OOMKilled` 和退出码 137。
3. 把 Nginx 的配置文件挂载进容器,改一下首页文案,`docker restart` 后验证生效。
:::
