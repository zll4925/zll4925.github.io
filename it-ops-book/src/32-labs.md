<!-- part: 第八部分 · 动手与自测 -->
# 第 32 章　十个实验:把书上的东西变成手上的本事

这一章的实验按难度递进,每个都有**明确的验收标准**。做完全部十个,你就拥有了一套可以直接写进简历的完整作品。

::: note 环境准备(一次搞定)
- 一台 2 核 4G 的云服务器(或本地虚拟机),系统 Ubuntu 22.04
- 一个能解析的域名(没有也行,用 `curl --resolve` 模拟)
- 本地装好 `git`、`docker`、`kubectl`、`helm`(可选)
- 养成习惯:**每个实验单独建目录,操作前 `git init` 或至少截图存档**
:::

## 实验 1:从裸机到能访问的 HTTPS 网站

**目标**:熟悉 Linux + Nginx + DNS + 证书的完整链路。

```bash
# ① 装 Nginx 并确认在跑
apt update && apt install -y nginx
systemctl status nginx
ss -lntp | grep :80

# ② 放一个自己的页面
mkdir -p /var/www/mysite && echo "<h1>Hello Ops</h1>" > /var/www/mysite/index.html
# /etc/nginx/sites-available/mysite
```

```nginx
server {
    listen 80;
    server_name mysite.example.com;
    root /var/www/mysite;
    index index.html;
    access_log /var/log/nginx/mysite.access.log;
    error_log  /var/log/nginx/mysite.error.log;
}
```

```bash
ln -s /etc/nginx/sites-available/mysite /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx

# ③ 测三层:本机 → 本机 IP → 域名
curl -I http://127.0.0.1
curl -I http://<公网IP> -H "Host: mysite.example.com"
curl -I http://mysite.example.com
```

**验收**:三个 curl 都返回 200;`/var/log/nginx/mysite.access.log` 里有你的访问记录。

**排错提示**:前两个通、域名不通 → 一定是 DNS 或安全组;本机通、公网不通 → 云安全组没放行 80。

## 实验 2:写一个幂等的部署脚本

**目标**:把实验 1 的全过程写成脚本,**重复执行不出错**。

```bash
#!/bin/bash
set -euo pipefail

SITE="mysite.example.com"
ROOT="/var/www/${SITE}"

log() { echo "[$(date '+%F %T')] $*"; }

# 幂等:已存在就跳过
command -v nginx >/dev/null || { log "安装 nginx"; apt install -y nginx; }
[ -d "$ROOT" ] || { log "创建目录"; mkdir -p "$ROOT"; }
[ -f "$ROOT/index.html" ] || echo "<h1>Hello Ops</h1>" > "$ROOT/index.html"

cat > /etc/nginx/sites-available/${SITE} <<EOF
server {
    listen 80;
    server_name ${SITE};
    root ${ROOT};
    index index.html;
}
EOF

[ -L /etc/nginx/sites-enabled/${SITE} ] || ln -s /etc/nginx/sites-available/${SITE} /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
log "部署完成: http://${SITE}"
```

**验收**:连续跑两次,第二次全部走"跳过"分支,且 `nginx -t` 不报错。**这就是幂等。**

## 实验 3:Docker 化 + 把镜像瘦下来

**目标**:构建一个生产可用的镜像。

```bash
# 先做一个"坏"镜像,记录体积
cat > Dockerfile.bad <<'EOF'
FROM ubuntu:22.04
RUN apt update && apt install -y python3 python3-pip curl vim gcc
COPY . /app
WORKDIR /app
CMD ["python3", "app.py"]
EOF
docker build -f Dockerfile.bad -t demo:bad .
docker images demo:bad          # 大概 700MB+
```

```dockerfile
# Dockerfile —— 好的写法
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -m app && chown -R app /app
USER app
EXPOSE 8000
CMD ["python", "app.py"]
```

**验收**:体积降到 150MB 以内;`docker run --rm demo:good id` 显示非 root;`docker history demo:good` 层数不超过 6 层。

## 实验 4:Compose 起一套完整环境

**目标**:一条命令起 web + api + mysql + redis,并验证"服务名互通"。

```bash
docker compose up -d
docker compose ps
docker compose exec api sh -c "getent hosts mysql && nc -zv mysql 3306"
docker compose logs -f --tail 30 api
```

**加分项**:
- 给 mysql 配 `healthcheck`,让 api 用 `condition: service_healthy`
- 把 api 的日志目录挂到宿主机,`docker compose down` 后日志还在
- 故意把 mysql 密码改错,观察 api 的报错长什么样(**记住这个报错,面试常问**)

**验收**:`docker compose down && docker compose up -d` 之后,之前写进 mysql 的数据还在(命名卷生效)。

## 实验 5:部署到 Kubernetes

**目标**:把实验 3 的镜像跑在 K8s 上,并配齐"生产三件套":探针、资源限制、Ingress。

```bash
kubectl create namespace demo
kubectl apply -f k8s/          # Deployment + Service + Ingress
kubectl get pods -n demo -w    # 观察启动过程
kubectl describe pod -n demo <pod> | tail -20
kubectl port-forward -n demo svc/api 8080:80
```

**必做验证**:
1. `kubectl delete pod <name>` → 观察几秒内自动重建
2. 把 `resources.requests.memory` 改成 `64Gi` → 观察 `Pending`
3. 把镜像 tag 改成 `not-exist` → 观察 `ImagePullBackOff`,并在 Events 里找到原因
4. 把 readiness 路径改错 → 观察 Pod `Running` 但 `0/1`,Service 摘掉它

**验收**:四个"故意搞坏"你都能只用 `kubectl` 命令说清原因。

## 实验 6:一条完整 CI 流水线

**目标**:push 代码 → 自动测试 → 构建镜像 → 推送仓库 → 部署。

```yaml
name: ci
on: { push: { branches: [main] } }
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo "跑你的测试"
      - run: docker build -t demo:${{ github.sha }} .
      - run: echo "登录并 push"
  deploy:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: echo "kubectl set image ..."
```

**验收**:从提交到流水线变绿 10 分钟内;故意让测试失败一次,确认流水线变红且后续步骤不执行。

## 实验 7:搭一套能用的监控

**目标**:Prometheus + node_exporter + Grafana + 3 条有意义的告警。

```bash
# 用 compose 起(镜像:prom/prometheus、prom/node-exporter、grafana/grafana)
docker compose -f monitor/compose.yaml up -d
# 访问 9090 看 Targets 是否 UP,访问 3000 看 Grafana
```

**必须自己写出的三条告警**:

```yaml
- alert: InstanceDown
  expr: up == 0
  for: 2m

- alert: DiskWillFillIn4h
  expr: predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4*3600) < 0
  for: 5m

- alert: HighErrorRate
  expr: sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m])) > 0.05
  for: 5m
```

**验收**:手动 `docker stop node-exporter`,2 分钟后 `InstanceDown` 变成 firing;Grafana 面板上能看到 CPU/内存/磁盘三条曲线。

## 实验 8:日志平台(可选,但很加分)

**目标**:Loki + Promtail + Grafana,能按服务名和关键字查日志。

```bash
# promtail 配置关键三行:scrape_configs → static_configs → labels(app, env)
docker compose -f loki/compose.yaml up -d
```

在 Grafana 里执行:`{app="api"} |= "ERROR"`,再试试 `{app="api"} | json | duration_ms > 1000`。

**验收**:能在 30 秒内查出"最近一小时所有 500 错误的请求路径"。

## 实验 9:压测与容量评估

**目标**:找到系统的瓶颈,并写一份能交给老板看的结论。

```bash
apt install -y wrk
wrk -t4 -c200 -d60s --latency http://<你的服务>/
# 同时开一个窗口:top、docker stats、ss -s
```

**要回答的四个问题**:
1. 当前 QPS 上限是多少?P99 是多少?
2. 瓶颈在 CPU、内存、连接数、还是数据库?
3. 要支撑 3 倍流量,该加什么?加多少?
4. 第一个会倒的组件是谁?

**验收**:产出一页报告,含压测曲线截图和上面四个问题的答案。**这一页纸,面试时非常能打。**

## 实验 10:故障演练 + 复盘

**目标**:主动制造四个故障,练习"20 分钟内定位"。

| 剧本 | 制造方式 |
|---|---|
| 磁盘满 | `dd if=/dev/zero of=/data/fill bs=1M count=8000` |
| 服务崩溃 | `docker kill` 或 `kubectl delete pod` 后禁掉自愈 |
| 依赖超时 | 用 `iptables` 或改配置让 DB 不可达 |
| 证书过期 | 换一张已过期的自签证书 |

**要求**:每个故障记录三样东西——**发现时间、定位过程、恢复时间**。然后按第 25 章的模板写一份复盘。

**验收**:四个故障的平均定位时间 < 10 分钟,且每个都有一条"下次怎么更早发现"的改进项。

::: tip 做完这十个实验之后
把它们整理成一个 GitHub 仓库:`README.md` 写架构图和取舍说明,`k8s/` 放部署文件,`.github/workflows/` 放流水线,`monitor/` 放监控配置,`docs/` 放复盘和压测报告。

**这个仓库,比任何证书都有说服力。**
:::
