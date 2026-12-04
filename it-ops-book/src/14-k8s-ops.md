# 第 14 章　Kubernetes 进阶:发布、探针与排障手册

入门之后,真正让你在团队里立住脚的,是"K8s 挂了你会不会修"。

而 K8s 的故障有个特点:**它不会告诉你"错了",它只是"一直不达成"。** 你必须学会读它的状态。

## 探针:决定"活着"和"能干活"是两件事

这是 K8s 设计里最精妙、也最容易被配错的东西。三种探针,管三件不同的事:

| 探针 | 回答的问题 | 失败后果 | 什么时候用 |
|---|---|---|---|
| **startupProbe** | 启动完了吗? | 一直重启 | 启动很慢(如 Java 预热 60s) |
| **readinessProbe** | 能接流量吗? | **从 Service 摘掉,不重启** | 所有服务都该有 |
| **livenessProbe** | 还活着吗? | **杀掉容器,重启** | 所有服务都该有 |

举一个真实场景,你就明白区别了:

> 服务启动要加载 30 万条字典到内存,耗时 90 秒。这段时间进程"活着",但不能处理请求。

- 如果只配 `livenessProbe`(延迟 10 秒查):**K8s 认为它死了,反复杀掉重启,永远起不来。** 这是最经典的死亡循环。
- 正确做法:`startupProbe` 给 120 秒宽限,起来之前不查其他探针;`readinessProbe` 查"依赖是否就绪";`livenessProbe` 只查"进程是否卡死"。

```yaml
startupProbe:
  httpGet: { path: /health/live, port: 8080 }
  failureThreshold: 30
  periodSeconds: 5          # 最多等 150 秒
readinessProbe:
  httpGet: { path: /health/ready, port: 8080 }   # 要真查 DB/Redis
  periodSeconds: 5
  failureThreshold: 3
livenessProbe:
  httpGet: { path: /health/live, port: 8080 }    # 只查进程,别查 DB!
  periodSeconds: 20
  failureThreshold: 5
```

::: warn liveness 千万别查数据库
如果 liveness 探针里查数据库,数据库抖动 30 秒 → 所有 Pod 判定自己"死了" → **全部重启** → 雪崩。

liveness 只判断"我这个进程还能不能响应",依赖问题交给 readiness。
:::

## requests 与 limits:一个决定生死的地方

```yaml
resources:
  requests: { cpu: "250m", memory: "512Mi" }   # 调度器按这个找机器
  limits:   { cpu: "1",    memory: "1Gi" }     # 超了会怎样
```

- **CPU 超 limits**:被限流(throttle),变慢但不死。
- **内存超 limits**:**直接被内核杀掉**(OOMKilled,退出码 137),没有商量余地。

所以内存的 `limits` 一定要留余量(通常是实际峰值的 1.2～1.5 倍),否则你会看到"每隔几天莫名重启一次"。

`requests` 写错更麻烦:写太小 → 调度器以为很省,拼命往上堆 → 节点过载;写太大 → 明明有资源却调度不上去(Pending)。

## 发布与回滚:两条命令

```bash
# 改镜像版本,apply 即可,Deployment 自动滚动更新
kubectl set image deploy/order-api api=.../order-api:1.4.3 -n prod

kubectl rollout status deploy/order-api -n prod     # 盯着,别闭眼
kubectl rollout history deploy/order-api -n prod    # 看历史版本
kubectl rollout undo deploy/order-api -n prod       # 出问题,一秒回滚
kubectl rollout undo deploy/order-api --to-revision=3 -n prod
```

滚动更新的节奏由两个参数控制:

- `maxSurge: 1` —— 先多起 1 个新的
- `maxUnavailable: 0` —— 旧的先不杀,等新的 ready 了再杀

这就是**零停机发布**。但有个前提:**你的新版本必须真的能 ready**。如果 readiness 配得糊弄(永远返回 200),滚动更新会一路把坏版本铺满全集群——这就叫"优雅地发布一场故障"。

## 排障手册:六个高频状态,逐条给解法

**① `Pending`(一直不调度)**

```bash
kubectl describe pod xxx | tail -20     # 看 Events
```

- `Insufficient cpu/memory` → 资源不够,加节点或调小 requests
- `node(s) had taint` → 节点有污点,要加 tolerations
- `unbound PVC` → 存储没绑上

**② `ImagePullBackOff`**

镜像拉不下来。三个原因:镜像名/标签写错、私有仓库没配 `imagePullSecrets`、网络到不了仓库。

```bash
kubectl describe pod xxx | grep -A3 "Failed to pull"
```

**③ `CrashLoopBackOff`**

容器起来就挂,反复重启。**看日志,而且要看上一次的**:

```bash
kubectl logs xxx --previous
kubectl logs xxx --previous | tail -50
```

常见:配置文件路径错、环境变量缺、连不上 DB、启动命令写错。

**④ `Running` 但 `0/1 Ready`**

进程活着但 readiness 不过。`kubectl describe` 看 `Readiness probe failed`,再 `exec` 进去手动 `curl localhost:8080/health/ready`,看它返回什么。

**⑤ Service 访问不通**

按顺序查,一步都不能跳:

```bash
kubectl get endpoints order-api -n prod    # ① 有没有 Endpoints?(空 = selector 不匹配)
kubectl get pods -n prod -l app=order-api  # ② Pod 的 label 对吗?ready 吗?
kubectl exec -it <另一个pod> -- curl order-api:80/health   # ③ 集群内通不通?
kubectl get svc order-api -o yaml          # ④ port 和 targetPort 对吗?
```

**最常见的坑:`selector` 和 Pod 的 `labels` 对不上**,导致 Endpoints 为空,Service 就是个空壳。

**⑥ Ingress 404 / 502**

- 404 → 路径或 host 没匹配上,看 Ingress 的 `path` 和 `pathType`
- 502 → Ingress Controller 找不到后端,通常是 Service 名或端口错

```bash
kubectl logs -n ingress-nginx deploy/ingress-nginx-controller --tail=50
```

::: note 记住这个排查顺序
**Pod 状态 → Event → 日志 → 进容器手测 → 网络(Service/Endpoints)→ 入口(Ingress)**

从内到外,一层层往外推。反过来查会让你在 Nginx 配置里绕半小时,而问题其实在镜像标签拼错。
:::

::: do 动手试试
在你本地集群里,故意制造三个故障,然后只用 `kubectl` 命令定位:
1. 把镜像标签改成一个不存在的版本 → 观察 `ImagePullBackOff`
2. 把 `resources.requests.memory` 改成 `64Gi` → 观察 `Pending`
3. 把 Service 的 `selector` 改错一个字母 → 观察 Endpoints 为空
:::
