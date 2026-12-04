# 实验 2 · Docker 镜像构建与瘦身

对应《IT 运维入门到实战》第 10、11 章。

**目标**：同一个应用，从 1GB 做到 130MB，并且是非 root、有健康检查、能优雅退出。

---

## 1. 先看看"错误写法"有多胖

```bash
cd 02-docker

docker build -f Dockerfile.naive -t demo-api:naive .
docker images demo-api
# 预计 1.0GB 左右
```

## 2. 再用优化版

```bash
docker build -t demo-api:1.0 .
docker images demo-api
# 预计 130MB 左右
```

**对比一下，差了约 8 倍。** 生产环境里这个差距意味着：拉镜像从 3 分钟变成 20 秒，
节点磁盘从撑爆变成够用，滚动更新从"心惊胆战"变成"无感"。

## 3. 验证它真的能跑

```bash
docker run -d --name demo -p 8000:8000 demo-api:1.0
sleep 2

curl localhost:8000/healthz          # ok
curl localhost:8000/api/items        # JSON 列表
curl -X POST localhost:8000/api/items \
     -H 'Content-Type: application/json' -d '{"name":"book","qty":3}'
curl localhost:8000/metrics | head -20

docker inspect --format '{{.State.Health.Status}}' demo   # healthy
```

## 4. 验证"非 root"

```bash
docker exec demo id
# uid=10001(appuser) gid=10001(appuser) —— 不是 root 就对了

docker exec demo whoami
```

## 5. 验证"优雅退出"

```bash
time docker stop demo
# real 0.3s 左右 —— 说明信号直达进程，立刻退出
# 如果卡了 10 秒，说明用了 shell 形式 CMD（PID 1 是 sh，信号没传到）
```

---

## 验收标准

- [ ] `docker images` 里优化版 < 150MB
- [ ] `docker exec demo id` 显示非 root（uid 不是 0）
- [ ] `docker inspect` 的 Health.Status 是 `healthy`
- [ ] `docker stop` 在 2 秒内完成
- [ ] 能说出 `Dockerfile.naive` 里 5 个错误分别错在哪

---

## 五个瘦身手段（按收益排序）

| 手段 | 省多少 | 代价 |
|---|---|---|
| 换 `-slim` / `-alpine` 基础镜像 | 700～900MB | alpine 用 musl libc，某些二进制不兼容 |
| 多阶段构建，运行阶段不装编译工具 | 200～400MB | Dockerfile 变长 |
| `.dockerignore` 排除无用文件 | 视项目而定，常有 100MB+ | 要维护一份清单 |
| 合并 RUN 并清理 apt 缓存 | 50～200MB | 无 |
| 删掉文档、测试、示例 | 10～50MB | 无 |

---

## 常见报错

| 报错 | 原因 | 处理 |
|---|---|---|
| `permission denied while trying to connect to the Docker daemon socket` | 当前用户不在 docker 组 | `sudo usermod -aG docker $USER` 然后重新登录 |
| `failed to solve: ... no space left on device` | 磁盘满 | `docker system prune -af` |
| 容器起来就退出 | 前台进程结束了 | `docker logs demo` 看原因；CMD 必须是前台运行 |
| 改了代码但镜像没变 | 层缓存 | `docker build --no-cache` |
| `exec format error` | 架构不匹配（M1 构建、x86 运行） | `docker build --platform linux/amd64` |
| 中文乱码 | 镜像没有 locale | 加 `ENV LANG=C.UTF-8` |

---

## 延伸：镜像里到底有什么

```bash
# 看每一层有多大
docker history demo-api:1.0

# 进容器翻一遍（比 history 更直观）
docker run --rm -it --entrypoint sh demo-api:1.0
# 然后 du -sh /* | sort -h
```
