# 第二十二章　Compose 的边界：它能做什么，不能做什么

::: note 本章要回答
`depends_on` 为什么不能保证依赖就绪？Compose 能不能用于生产？什么时候该从 Compose 迁到 K8s？
:::

## Compose 是什么

一句话：**Compose 是「一个应用由哪些容器组成」的声明文件，加上一组管理它们的命令。**

```yaml
services:
  web:
    build: .
    ports:
      - "8080:8000"
    environment:
      DATABASE_URL: postgres://app:secret@db:5432/app
    depends_on:
      db:
        condition: service_healthy
  db:
    image: postgres:16
    environment:
      POSTGRES_PASSWORD: secret
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app"]
      interval: 5s
      timeout: 3s
      retries: 5
volumes:
  pgdata:
```

三个顶层块：`services`（容器）、`volumes`（卷）、`networks`（网络）。

`docker compose up -d` 会：

1. 创建一个专用网络 `<项目名>_default`
2. 按依赖顺序启动服务
3. 把服务名注册进内嵌 DNS
4. 创建并挂载声明的卷

## 它不是「小 K8s」

这个误解很常见。Compose 和 K8s 解决的是不同层面的问题。

| 能力 | Compose | K8s |
|---|---|---|
| 多容器定义 | 有 | 有（Pod + Deployment） |
| 服务发现 | 有（内嵌 DNS） | 有（Service + CoreDNS） |
| 健康检查 | 有 | 有（liveness/readiness） |
| 自动重启 | 有（`restart` 策略） | 有（控制器） |
| 跨节点调度 | **无** | 有 |
| 滚动更新 | **无**（`up` 会重建） | 有 |
| 水平扩缩容 | 有限（`--scale`） | 有（HPA） |
| 自愈（节点故障迁移） | **无** | 有 |
| 配置与密钥管理 | 环境变量 / 文件 | ConfigMap / Secret |
| 存储编排 | 本地卷 | PV/PVC + StorageClass |

加粗的三行是分界线。Compose 只能在**一台机器**上跑，没有调度、没有自愈、没有滚动更新。

所以「Compose 能不能用于生产」的答案是：**能，但只适合单机、小规模、能接受短暂中断的场景。**

## 坑一：`depends_on` 不等于「就绪」

这是 Compose 最高频的坑。

```yaml
services:
  web:
    depends_on:
      - db
```

这个写法只保证「db 容器先启动」，不保证「Postgres 已经能接受连接」。Postgres 从容器启动到接受连接通常需要 1 到 3 秒，而 web 容器可能 200 毫秒就起来了，然后立刻连数据库，报：

```text
could not connect to server: Connection refused
```

正确写法要配合 healthcheck：

```yaml
services:
  db:
    image: postgres:16
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app -d app"]
      interval: 3s
      timeout: 3s
      retries: 10
      start_period: 10s
  web:
    depends_on:
      db:
        condition: service_healthy
```

`condition: service_healthy` 表示「等 db 的 healthcheck 通过后再启动 web」。

三个 healthcheck 参数的含义：

| 参数 | 作用 |
|---|---|
| `interval` | 每隔多久检查一次 |
| `retries` | 连续失败几次判定为 unhealthy |
| `start_period` | 启动宽限期，这期间的失败不计入 retries |

`start_period` 很关键。没有它，一个启动需要 30 秒的应用会在第 3 次检查（9 秒）时就被判定失败，容器被标记为 unhealthy，即使它只是还在启动。

## 坑二：`restart` 策略的四种取值

```yaml
services:
  app:
    restart: unless-stopped
```

| 值 | 行为 |
|---|---|
| `no` | 不重启（默认） |
| `always` | 总是重启，包括手动 `docker stop` 之后被 daemon 重启 |
| `on-failure` | 只在非 0 退出时重启 |
| `unless-stopped` | 总是重启，但手动 stop 后不再重启 |

`always` 和 `unless-stopped` 的差别只在「手动停止后」：`always` 会在 Docker daemon 重启后把容器也拉起来，`unless-stopped` 不会。

生产环境推荐 `unless-stopped`——它符合直觉：你说停了就是停了，机器重启也不会自己起来。

还有一个隐蔽的问题：**`restart` 不解决「启动即崩」的循环。**

一个配置错误的容器会不断重启，日志刷屏，CPU 空转。Compose 没有指数退避机制（K8s 有 `CrashLoopBackOff`），所以它会一直以固定间隔重试。

## 坑三：`--scale` 和端口映射冲突

```bash
docker compose up -d --scale web=3
```

如果 `web` 服务写了 `ports: ["8080:8000"]`，这个命令会失败：

```text
Error response from daemon: Bind for 0.0.0.0:8080 failed: port is already allocated
```

因为三个副本都想绑同一个宿主机端口。

解法是让 Docker 随机分配宿主机端口：

```yaml
ports:
  - "8000"        # 只写容器端口，宿主机端口随机
```

然后用 `docker compose ps` 看实际映射到了哪个端口。前面加一个反向代理（nginx / traefik）做负载均衡。

这也暴露了 Compose 的一个局限：它没有「Service」这个概念，不能像 K8s 那样给一组副本一个稳定的虚拟 IP。

## 坑四：多环境配置的叠加

Compose 支持多个文件叠加：

```bash
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

后一个文件覆盖前一个的同名字段。但覆盖规则有几个反直觉的地方：

**列表是追加还是替换？** 对于 `ports`、`volumes` 这类列表，是**追加**（合并），不是替换。

```yaml
# compose.yaml
services:
  app:
    ports:
      - "8080:8000"

# compose.prod.yaml
services:
  app:
    ports:
      - "9090:8000"
```

结果：两个端口都映射（8080 和 9090），不是只留 9090。

要替换，得用 `!reset` 标签（Compose 2.24+）：

```yaml
services:
  app:
    ports: !reset []
```

**标量是替换。** `image`、`restart`、`command` 这类单值字段，后面的覆盖前面的。

这个差异很容易造成「以为改了一个值，实际加了两个」。

## profiles：按需启动

```yaml
services:
  app:
    image: myapp
  debug:
    image: nicolaka/netshoot
    profiles: ["debug"]
  test:
    image: myapp-test
    profiles: ["test"]
```

```bash
docker compose up -d                    # 只启动 app
docker compose --profile debug up -d    # app + debug
docker compose --profile test up -d     # app + test
```

适合「平时不需要，偶尔用一下」的服务：调试工具、测试数据库、一次性迁移任务。

注意：`depends_on` 引用的服务如果被 profile 排除，Compose 会报错。要么把依赖也放进同一个 profile，要么用 `required: false`。

## 什么时候该迁到 K8s

四个信号，出现两个就该考虑了：

```text
□ 需要跑在多台机器上（单机资源不够，或需要高可用）
□ 需要零停机发布（滚动更新、蓝绿、金丝雀）
□ 需要自动扩缩容（流量波动大）
□ 需要细粒度的资源隔离和配额（多团队共享集群）
```

反过来，这些情况留在 Compose 更合适：

```text
□ 单机部署的内部工具
□ 开发/测试环境
□ 边缘设备、IoT 网关（资源受限，K8s 太重）
□ 团队规模小，没有专职运维
```

一个常见的中间状态：**用 Compose 管单机，用 systemd 管 Compose**。

```ini
# /etc/systemd/system/myapp.service
[Unit]
Description=My App
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/myapp
ExecStart=/usr/bin/docker compose up -d
ExecStop=/usr/bin/docker compose down

[Install]
WantedBy=multi-user.target
```

这样机器重启后应用自动拉起，不需要人登录。

## 一份生产可用的 Compose

```yaml
services:
  app:
    image: registry.example.com/app:1.2.3
    restart: unless-stopped
    ports:
      - "127.0.0.1:8080:8000"     # 只监听本机，由外层 nginx 转发
    environment:
      DATABASE_URL: postgres://app:${DB_PASS}@db:5432/app
    depends_on:
      db:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/healthz"]
      interval: 10s
      timeout: 3s
      retries: 3
      start_period: 20s
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    deploy:
      resources:
        limits:
          memory: 512m
          cpus: '1.0'

  db:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_PASSWORD: ${DB_PASS}
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app"]
      interval: 5s
      retries: 10
      start_period: 15s

volumes:
  pgdata:
```

这份配置把前面几个坑都避开了：healthcheck + `condition: service_healthy`、端口只监听本机、日志有上限、资源有配额。

密码用 `${DB_PASS}` 从 `.env` 读取，不写在文件里。

::: tip 一句话记住
Compose 是「单机多容器的定义文件」，不是「小 K8s」。它没有调度、没有自愈、没有滚动更新——`depends_on` 默认只等容器启动，不等服务就绪，必须配 `condition: service_healthy`。
:::
