# 第二十三章　从 Compose 到 K8s：哪些概念能平移

::: note 本章要回答
`depends_on` 在 K8s 里对应什么？`healthcheck` 为什么要拆成两个？本地配置文件怎么带过去？
:::

## 一张映射表

Compose 和 K8s 的描述对象不同，但大部分概念能找到对应。

| Compose | K8s | 差异 |
|---|---|---|
| `services.app` | `Deployment` + `Service` | 一个变两个：副本管理 + 网络入口 |
| `image` | `containers[].image` | 完全一样 |
| `ports` | `containerPort` + `Service.spec.ports` | 前者只是文档，后者才转发 |
| `environment` | `env` 或 `ConfigMap`/`Secret` | 建议用后者 |
| `volumes`（本地目录） | `ConfigMap` / `hostPath` / `PVC` | 本地目录在 K8s 里是反模式 |
| `volumes`（命名卷） | `PersistentVolumeClaim` | 需要先有 StorageClass |
| `depends_on` | **没有直接对应** | 用 initContainer 或应用重试 |
| `healthcheck` | `livenessProbe` + `readinessProbe` | 一个变两个，语义不同 |
| `restart: always` | 由控制器保证 | 不需要显式写 |
| `deploy.resources` | `resources.requests/limits` | 多了 requests |
| `networks` | `NetworkPolicy` | 默认全通，策略要显式写 |

加粗的那一行是最大的坑。

## 坑一：`depends_on` 没有对应物

K8s 里没有「A 启动完再启动 B」的机制。原因是分布式的本质：A 和 B 可能在不同节点上，节点可能随时故障，启动顺序无法保证。

替代方案有三种：

**方案一：应用自己重试（推荐）。**

```python
# 连接数据库时重试，而不是启动即失败
for attempt in range(30):
    try:
        conn = connect(DB_URL)
        break
    except OperationalError:
        time.sleep(2)
```

这是最健壮的做法——它不依赖任何编排系统的保证。

**方案二：initContainer 等待依赖就绪。**

```yaml
spec:
  initContainers:
    - name: wait-for-db
      image: busybox
      command:
        - sh
        - -c
        - |
          until nc -z db 5432; do
            echo "waiting for db..."
            sleep 2
          done
  containers:
    - name: app
      image: myapp
```

`initContainer` 会在业务容器启动前运行，失败就重试。但要注意：它只能等「端口可连」，不能等「数据库初始化完成」。

**方案三：readinessProbe 兜底。**

即使应用启动时连不上数据库，只要 readinessProbe 失败，K8s 就不会把流量转给它。等数据库就绪、探针通过，才加入 Endpoints。

这三种方案通常组合使用：应用重试 + readinessProbe 兜底。initContainer 只用于「必须等某个一次性任务完成」的场景（比如数据库迁移）。

## 坑二：`healthcheck` 要拆成两个

Compose 里一个 `healthcheck` 就够了。K8s 里有三个探针，语义完全不同：

| 探针 | 失败时做什么 | 该检查什么 |
|---|---|---|
| `startupProbe` | 重启容器 | 应用是否启动完成 |
| `livenessProbe` | 重启容器 | 应用是否还活着（死锁、卡住） |
| `readinessProbe` | 从 Endpoints 移除，不接流量 | 应用是否能处理请求 |

最常见的错误是**只配 liveness，不配 readiness**。

后果：应用启动慢（比如要加载 2GB 模型，需要 60 秒），liveness 在第 30 秒就判定失败，重启容器。重启后又要 60 秒，又失败，无限循环。

正确做法：

```yaml
containers:
  - name: app
    image: myapp
    startupProbe:            # 启动期间只看这个
      httpGet:
        path: /healthz
        port: 8000
      failureThreshold: 30   # 30 次 × 10 秒 = 最多等 5 分钟
      periodSeconds: 10
    livenessProbe:           # 启动完成后才开始检查
      httpGet:
        path: /healthz
        port: 8000
      periodSeconds: 10
      failureThreshold: 3
    readinessProbe:          # 决定要不要接流量
      httpGet:
        path: /ready
        port: 8000
      periodSeconds: 5
      failureThreshold: 2
```

三个探针的检查路径最好不同：

- `/healthz`：只返回 200，表示进程活着
- `/ready`：检查数据库连接、缓存连接，全部正常才返回 200

如果两个用同一个路径，「数据库断了」会被判定为「进程死了」，触发重启——但重启解决不了数据库的问题，只会让情况更糟。

## 坑三：本地配置文件怎么带

Compose 里：

```yaml
volumes:
  - ./config:/app/config:ro
```

K8s 里没有「本地目录」的概念（`hostPath` 有，但是反模式——它把 Pod 绑死在特定节点上）。

正确做法是 `ConfigMap`：

```bash
kubectl create configmap app-config --from-file=./config/
```

```yaml
volumes:
  - name: config
    configMap:
      name: app-config
containers:
  - name: app
    volumeMounts:
      - name: config
        mountPath: /app/config
        readOnly: true
```

注意 `ConfigMap` 的更新不会自动同步到已挂载的卷（有延迟，通常 1 分钟内），而且应用要能重新加载配置。

如果需要「改配置立即生效」，用 `subPath` 挂载反而更糟——`subPath` 挂载的文件**永远不会更新**。

## 一份完整的两版对照

同一个应用，先看 Compose：

```yaml
services:
  app:
    build: .
    ports:
      - "8080:8000"
    environment:
      DATABASE_URL: postgres://app:secret@db:5432/app
      LOG_LEVEL: info
    volumes:
      - ./config:/app/config:ro
    depends_on:
      db:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/healthz"]
      interval: 10s
    deploy:
      resources:
        limits:
          memory: 512m
          cpus: '1.0'
  db:
    image: postgres:16
    environment:
      POSTGRES_PASSWORD: secret
    volumes:
      - pgdata:/var/lib/postgresql/data
volumes:
  pgdata:
```

再看 K8s（三个资源）：

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: app-config
data:
  app.yaml: |
    log_level: info
---
apiVersion: v1
kind: Secret
metadata:
  name: db-secret
type: Opaque
stringData:
  DATABASE_URL: postgres://app:secret@db:5432/app
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
spec:
  replicas: 2
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: app
          image: registry.example.com/app:1.2.3
          ports:
            - containerPort: 8000
          envFrom:
            - secretRef:
                name: db-secret
          volumeMounts:
            - name: config
              mountPath: /app/config
              readOnly: true
          resources:
            requests:
              memory: 256Mi
              cpu: 250m
            limits:
              memory: 512Mi
              cpu: "1"
          startupProbe:
            httpGet: {path: /healthz, port: 8000}
            failureThreshold: 30
            periodSeconds: 10
          livenessProbe:
            httpGet: {path: /healthz, port: 8000}
            periodSeconds: 10
          readinessProbe:
            httpGet: {path: /ready, port: 8000}
            periodSeconds: 5
      volumes:
        - name: config
          configMap:
            name: app-config
---
apiVersion: v1
kind: Service
metadata:
  name: app
spec:
  selector:
    app: web
  ports:
    - port: 80
      targetPort: 8000
```

对照着看，几个关键差异：

**第一，一个 Compose 服务变成两个 K8s 资源。** `Deployment` 管副本，`Service` 管网络。`ports: ["8080:8000"]` 拆成 `containerPort: 8000`（文档）和 `Service.port: 80 → targetPort: 8000`（实际转发）。

**第二，`replicas: 2` 是新增的能力。** Compose 里要 `--scale`，K8s 里声明即可，控制器会保证。

**第三，`requests` 是新增的概念。** Compose 只有 `limits`，K8s 有 `requests`（调度依据）和 `limits`（硬上限）。

`requests` 决定 Pod 被调度到哪个节点（节点必须有这么多空闲资源），`limits` 决定运行时能用到多少。**`requests` 应该接近实际用量，`limits` 应该留余量。**

**第四，`envFrom.secretRef` 而不是 `environment`。** 密钥不该写在 Deployment 的 YAML 里（会进 git）。

## 数据库这类有状态服务

上面的例子只迁移了无状态应用。数据库在 K8s 里要麻烦得多：

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pgdata
spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 20Gi
  storageClassName: ssd
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: db
spec:
  serviceName: db
  replicas: 1
  selector:
    matchLabels:
      app: db
  template:
    metadata:
      labels:
        app: db
    spec:
      containers:
        - name: postgres
          image: postgres:16
          env:
            - name: POSTGRES_PASSWORD
              valueFrom:
                secretKeyRef: {name: db-secret, key: password}
          volumeMounts:
            - name: data
              mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: [ReadWriteOnce]
        resources:
          requests:
            storage: 20Gi
```

`StatefulSet` 而不是 `Deployment`，因为数据库需要稳定的网络标识和独立的存储。

即便如此，单机数据库搬到 K8s 通常不划算——运维复杂度上升，性能可能下降。很多团队的选择是「数据库留在 VM 上，应用跑在 K8s 里」。

## 迁移顺序建议

不要一次全迁。按这个顺序：

```text
1. 无状态、无本地依赖的服务（最简单）
2. 需要多副本、需要弹性伸缩的服务（收益最大）
3. 有本地文件依赖的服务（要改造成对象存储或 PVC）
4. 有状态服务（数据库、消息队列，最后考虑）
```

前两步能覆盖 80% 的收益，后两步的复杂度是前两步的好几倍。

::: tip 一句话记住
Compose 到 K8s 不是「翻译 YAML」，而是三个语义变化：启动顺序依赖变成「应用自己重试」、一个健康检查变成三个探针、本地目录变成 ConfigMap/PVC。这三处不改，迁过去一定出问题。
:::
