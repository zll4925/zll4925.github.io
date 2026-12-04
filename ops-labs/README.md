# Ops Labs · 运维实验仓库

配套《IT 运维入门到实战》第 32 章与《Kubernetes 深度手册》第 25 章。
每个目录都是一个**独立可运行**的实验，按顺序做下来，覆盖从裸机到 K8s 再到可观测的完整链路。

> 原则：**每个实验都有明确的验收标准**。跑完不算完成，能看到"预期的现象"才算。

---

## 0. 环境准备

### 最低要求

| 项目 | 要求 | 检查命令 |
|---|---|---|
| 操作系统 | Linux（Ubuntu 22.04 / Rocky 9）或 macOS；Windows 用 WSL2 | `uname -a` |
| CPU / 内存 | 2 核 / 4 GB（做 K8s 实验建议 4 核 / 8 GB） | `nproc`、`free -h` |
| Docker | 24.x+ | `docker version` |
| Docker Compose | v2（`docker compose` 子命令） | `docker compose version` |
| kubectl | 1.28+ | `kubectl version --client` |
| kind 或 minikube | 任一 | `kind version` |
| Ansible | 2.15+（仅实验 7） | `ansible --version` |

### 一键自检

```bash
bash 00-setup/check-env.sh
```

输出会告诉你缺什么、怎么装。

### 建议的学习节奏

```
实验 1  Linux 基础      0.5 天   ← 不打牢后面全是坑
实验 2  Docker 镜像     1 天
实验 3  Compose 全栈    1 天
实验 4  K8s 部署        2 天     ← 最花时间，也最值
实验 5  CI/CD 流水线    1 天
实验 6  监控与日志      1.5 天
实验 7  Ansible 自动化  1 天
实验 8  故障演练        1 天     ← 建议最后做，检验前面所有
```

---

## 1. 实验清单

| # | 目录 | 你会做什么 | 验收标准 |
|---|---|---|---|
| 1 | [`01-linux/`](01-linux/) | 用 8 个脚本排查 CPU/内存/磁盘/网络 | 能不看答案说出 `load 12 但 CPU 5%` 的三种原因 |
| 2 | [`02-docker/`](02-docker/) | 把一个 Python 应用从 900MB 瘦身到 120MB | `docker images` 里镜像 < 150MB，且以非 root 运行 |
| 3 | [`03-compose/`](03-compose/) | 起 web + api + postgres + redis 全栈 | `docker compose ps` 全部 healthy，浏览器能写入数据 |
| 4 | [`04-k8s/`](04-k8s/) | 部署到 kind 集群，故意搞坏 4 次再修好 | 4 个故障都能在 5 分钟内定位 |
| 5 | [`05-cicd/`](05-cicd/) | 三份等价的流水线（Actions / GitLab / Jenkins） | push 后自动构建镜像并部署 |
| 6 | [`06-observability/`](06-observability/) | Prometheus + Grafana + Loki 全套 | 能自己写出 3 条有意义的告警规则 |
| 7 | [`07-ansible/`](07-ansible/) | 用 playbook 装 nginx、建用户、配防火墙 | 重复执行两次，第二次 `changed=0` |
| 8 | [`scripts/`](scripts/) | 巡检、备份、日志清理等日常脚本 | 能在自己机器上跑通并看懂每一行 |

---

## 2. 快速开始

```bash
# 实验 2：构建并运行
cd 02-docker
docker build -t demo-api:1.0 .
docker run -d -p 8000:8000 --name demo demo-api:1.0
curl localhost:8000/healthz

# 实验 3：全栈
cd ../03-compose
docker compose up -d --build
docker compose ps
curl localhost:8080/api/items

# 实验 4：K8s
cd ../04-k8s
kind create cluster --name lab
kubectl apply -k overlays/dev
kubectl get pods -n demo -w

# 实验 6：可观测
cd ../06-observability
docker compose up -d
open http://localhost:3000    # Grafana，admin/admin
```

---

## 3. 清理

```bash
docker compose down -v          # 清掉容器和卷
kind delete cluster --name lab
docker system prune -af --volumes   # 谨慎：清掉所有未使用镜像
```

---

## 4. 约定

- **不要在生产机上跑这些脚本**。`scripts/` 里的清理类脚本会删文件。
- 所有密码都是 `demo` 级别，只为实验方便，**不要复制到任何真实环境**。
- 每个目录的 README 里都有「常见报错」一节，先看那里再搜索。
