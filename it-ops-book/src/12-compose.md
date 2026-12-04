# 第 12 章　Docker Compose:一条命令起一套环境

单容器很简单,但真实项目从来不是"一个容器":

> 前端一个 Nginx、后端一个 API、一个 MySQL、一个 Redis、一个定时任务。

用 `docker run` 一个个起?五个命令记五个参数,顺序不能错,网段要手动连,环境变量要一个个传。**换台机器重来一遍,恭喜你,又到了"我本地能跑"环节。**

Compose 就是为这个场景生的:**把"一套环境"写成一份 YAML,一条命令全起来。**

## 一份能直接用的 compose.yaml

```yaml
services:
  web:
    image: nginx:1.27-alpine
    ports:
      - "80:80"
    volumes:
      - ./nginx/default.conf:/etc/nginx/conf.d/default.conf:ro
      - ./dist:/usr/share/nginx/html:ro
    depends_on:
      - api
    restart: unless-stopped

  api:
    build: .                       # 用当前目录的 Dockerfile 构建
    image: shop/api:dev
    environment:
      DB_HOST: mysql               # 直接用服务名当主机名!
      DB_NAME: shop
      REDIS_HOST: redis
    env_file:
      - .env                       # 密码之类的放这里,别写进 yaml
    depends_on:
      mysql:
        condition: service_healthy # 等 mysql 健康再启动
    restart: unless-stopped

  mysql:
    image: mysql:8.4
    command: --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci
    environment:
      MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD}
      MYSQL_DATABASE: shop
    volumes:
      - mysql-data:/var/lib/mysql  # 命名卷,容器删了数据还在
    healthcheck:
      test: ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1"]
      interval: 5s
      retries: 10
    ports:
      - "127.0.0.1:3306:3306"      # 只给本机连,不暴露公网

  redis:
    image: redis:7.2-alpine
    volumes:
      - redis-data:/data
    command: redis-server --appendonly yes

volumes:
  mysql-data:
  redis-data:
```

这份文件里有五个"新手必懵"的点,搞清楚就通了:

**① 服务名就是主机名**

`api` 里配 `DB_HOST: mysql`,因为 Compose 会自动建一个网络,所有服务加入同一个网,**服务名自动解析成容器 IP**。这就是最朴素的"服务发现"。

**② `depends_on` 只管顺序,不管"准备好了没"**

`depends_on: [mysql]` 只保证"先启动 mysql 容器",**不保证 mysql 能接受连接**。MySQL 从启动到 ready 要 20 秒,这段时间你的 API 连上去必然报错。

所以要用 `condition: service_healthy` + `healthcheck`。**这是 Compose 里最容易忽略、也最容易出事故的细节。**

**③ 命名卷 vs 绑定挂载**

- `mysql-data:/var/lib/mysql` —— 命名卷,由 Docker 管理,适合**数据**
- `./dist:/usr/share/nginx/html` —— 绑定挂载宿主机目录,适合**配置和代码**(改完立刻生效)

生产数据永远用命名卷或外部存储,别用 `./data` 这种相对路径——换个目录启动,数据就"丢"了。

**④ 端口绑 `127.0.0.1` 而不是 `0.0.0.0`**

`"127.0.0.1:3306:3306"` 意味着只有宿主机自己能连数据库。**数据库直接暴露公网是重大安全事故**,每年都有因为这个被勒索的。

**⑤ `.env` 放密码**

`${MYSQL_ROOT_PASSWORD}` 会从 `.env` 文件读。`.env` 要加进 `.gitignore`,**永远不要把密码提交到代码仓库**。

## 日常命令,就这六个

```bash
docker compose up -d          # 起全套(后台)
docker compose ps             # 看状态
docker compose logs -f api    # 看某个服务日志
docker compose restart api    # 重启单个服务
docker compose down           # 停 + 删容器(数据卷保留)
docker compose up -d --build api   # 改了代码,重新构建并替换
```

::: warn Compose 的三个坑
1. **`down -v` 会删数据卷** —— 手滑一次数据全没。生产环境禁止随手 `-v`。
2. **改了 nginx 配置不生效** —— 挂载是好的,但 Nginx 不会自动 reload,要 `docker compose restart web`。
3. **`build` 之后没重建容器** —— 只 `up -d` 不会用新镜像,必须 `up -d --build`。
:::

## 它的边界在哪

Compose 的定位非常清楚:**单机多容器编排**。

| 场景 | 合不合适 |
|---|---|
| 个人开发环境、测试环境 | ✅ 完美 |
| 小项目单机部署(日活几千) | ✅ 够用,而且很省心 |
| 多机集群、要自动扩缩容 | ❌ 换 Kubernetes |
| 要零停机滚动发布 | ❌ 有 `--scale` 但没健康滚动,体验差 |

很多团队的真实做法是:**开发测试用 Compose,生产用 K8s**。因为 Compose 的 YAML 和 K8s 的 YAML 概念高度相似(service、volume、env、healthcheck),学过这个,再学 K8s 会顺很多。

::: tip 一句话记住
Compose 的价值不是"少敲几个命令",而是**把环境变成了代码**——它能被 git 管理、被 review、被复现。
:::

::: do 动手试试
用 Compose 起一套"Nginx + 你自己的静态页 + Redis",要求:改本地 HTML 后刷新浏览器就能看到新内容(绑定挂载),Redis 数据在 `down` 之后 `up` 还在(命名卷)。
:::
