# 实验 3 · Compose 起全栈

对应《IT 运维入门到实战》第 12 章。

**目标**：四个服务按正确顺序启动、只有入口暴露、数据持久化、服务名互通。

前置：先完成实验 2（本编排复用了 `02-docker/Dockerfile`）。

---

## 启动

```bash
cd 03-compose
docker compose up -d --build
docker compose ps
```

**预期**：四个服务，状态全部是 `running (healthy)`。
如果 api 一直 `starting`，等 10 秒；超过 30 秒就 `docker compose logs api`。

```bash
# 打开浏览器
# http://localhost:8080
```

---

## 四个关键验证

### 1. 服务名互通（不写 IP）

```bash
docker compose exec api python -c "
import socket
for h in ['postgres','redis','web']:
    print(h, '->', socket.gethostbyname(h))
"
# 三个都能解析出 IP，说明在同一个自定义网络里，Docker 内置 DNS 生效了
```

### 2. 只有入口暴露

```bash
curl -s -o /dev/null -w 'web: %{http_code}\n' localhost:8080
curl -s -o /dev/null -w 'api 直连: %{http_code}\n' localhost:8000
# 第二个应该是 000（连不上）—— API 没映射端口，这是对的
```

### 3. 数据持久化

```bash
curl -X POST localhost:8080/api/items -H 'Content-Type: application/json' \
     -d '{"name":"持久化测试","qty":1}'

docker compose down          # 删容器，保留卷
docker compose up -d
curl localhost:8080/api/items | head -c 300
# 刚才那条数据还在 → 卷生效
```

再试一次 `docker compose down -v`（删卷），数据就没了。
**这就是 `down` 和 `down -v` 的区别，生产上打错一个字母就是事故。**

### 4. 启动顺序由 healthcheck 控制

```bash
docker compose down
docker compose up -d
docker compose logs -f api postgres
# 观察：api 会等到 postgres 打出 "database system is ready to accept connections" 之后才启动
```

把 `depends_on` 的 `condition: service_healthy` 改成 `service_started` 再试一次，
你会看到 api 启动时报"连接数据库失败"然后重启 —— **这就是没有健康检查的代价**。

---

## 验收标准

- [ ] `docker compose ps` 四个服务全部 healthy
- [ ] 浏览器能打开页面并成功新增一条数据
- [ ] `curl localhost:8000` 失败（API 未暴露）
- [ ] `down` 后 `up` 数据还在，`down -v` 后数据消失
- [ ] 能解释 `depends_on` 的 `service_started` 与 `service_healthy` 的区别

---

## 常用命令

```bash
docker compose ps                     # 状态
docker compose logs -f --tail=50 api  # 跟踪日志
docker compose exec postgres psql -U demo -d demo -c '\dt'   # 进数据库
docker compose exec redis redis-cli   # 进 Redis
docker compose restart api            # 只重启一个
docker compose up -d --scale api=3    # 扩到 3 个（需去掉 container_name）
docker compose config                 # 检查语法并展开变量
```

---

## 常见报错

| 报错 | 原因 | 处理 |
|---|---|---|
| `port is already allocated` | 8080 被占 | `bash ../01-linux/port.sh 8080` 找出占用者 |
| `api` 反复重启，日志 `connection refused postgres:5432` | 数据库没起来就启动了 api | 确认 `condition: service_healthy` |
| 页面 502 Bad Gateway | nginx 连不上 api | `docker compose exec web wget -qO- http://api:8000/healthz` |
| 改了 `init.sql` 没生效 | 初始化脚本只在空数据目录执行 | `docker compose down -v` 后重来 |
| `container_name` 冲突 | 同名容器已存在 | 先 `docker compose down`，或删掉 `container_name` |
| `depends_on` 不生效 | 用了 v1 的 compose 文件格式 | 确认用的是 `docker compose`（v2）而不是 `docker-compose` |

---

## 想再进一步

1. 把 `POSTGRES_PASSWORD` 换成 `secrets`（compose 的 secrets 或外部 `.env`）
2. 给 api 加 `deploy.resources.limits`，用 `docker stats` 观察限制是否生效
3. 加一个 `adminer` 服务做数据库 GUI，但**不要**给它映射公网端口
