<!-- part: 第六部分　运维：配置怎么管、故障怎么查 -->
# 第 24 章　容器与 Ingress：Nginx 在 K8s 里的三个身份

Nginx 在 Kubernetes 里有三种用法，混起来会出很多问题：

```text
① 反向代理容器    →  自己的镜像，配置打进镜像
② Ingress Controller →  ingress-nginx，监听 Ingress 资源
③ Sidecar         →  和服务跑在同一个 Pod 里
```

它们的配置方式、reload 时机、排障手段完全不同。

## 24.1 容器里的 Nginx：四个必须改的地方

**第一，前台运行。**

```dockerfile
CMD ["nginx", "-g", "daemon off;"]
```

默认是 daemon 模式，master fork 出 worker 后父进程退出——容器会认为主进程结束了，直接退出。

**第二，日志到 stdout。**

```nginx
access_log /dev/stdout main;
error_log  /dev/stderr warn;
```

注意 `error_log` 不能写 `/dev/stdout` 加 `main` 格式——`error_log` 的第二个参数是级别，不是格式。

更稳的做法是软链：

```dockerfile
RUN ln -sf /dev/stdout /var/log/nginx/access.log \
 && ln -sf /dev/stderr /var/log/nginx/error.log
```

**第三，PID 文件。**

```nginx
pid /tmp/nginx.pid;
```

容器里的 `/var/run` 可能不可写（非 root 用户）。

**第四，临时目录。**

```nginx
client_body_temp_path /tmp/client_temp;
proxy_temp_path       /tmp/proxy_temp;
fastcgi_temp_path     /tmp/fastcgi_temp;
uwsgi_temp_path       /tmp/uwsgi_temp;
scgi_temp_path        /tmp/scgi_temp;
```

非 root 运行时，默认的 `/var/cache/nginx` 不可写，启动会报 `mkdir() failed (13: Permission denied)`。

::: note 非 root 镜像
```dockerfile
FROM nginx:1.27-alpine
RUN chown -R nginx:nginx /var/cache/nginx /var/log/nginx \
 && sed -i 's/user  nginx;/user  nginx;/' /etc/nginx/nginx.conf
USER nginx
```

但 nginx 官方镜像的 master 默认以 root 启动（为了绑定 80 端口）。非 root 运行时：

- 监听端口要改成 8080（1024 以下是特权端口）
- PID 文件、临时目录要改到可写位置
- `nginx -s reload` 需要能读到 PID 文件

这也是为什么很多团队用 8080 + Service 映射 80。
:::

## 24.2 配置怎么进容器

**方式一：打进镜像。**

```dockerfile
COPY nginx.conf /etc/nginx/nginx.conf
COPY conf.d/ /etc/nginx/conf.d/
```

优点：不可变，版本可追溯。
缺点：改一行配置要重新构建、推送、滚动更新。

**方式二：ConfigMap 挂载。**

```yaml
volumes:
  - name: config
    configMap:
      name: nginx-config
```

优点：改配置不用重建镜像。
缺点：**ConfigMap 更新不会自动 reload**，而且挂载是软链接替换，`nginx -s reload` 有时读不到新内容。

更麻烦的是：ConfigMap 挂载到 `/etc/nginx/conf.d` 时，整个目录被替换，镜像里原有的文件消失。

**方式三：Init Container 拷贝。**

```yaml
initContainers:
  - name: config
    image: busybox
    command: ['sh', '-c', 'cp /configmap/* /etc/nginx/conf.d/']
    volumeMounts:
      - name: config
        mountPath: /configmap
      - name: nginx-conf
        mountPath: /etc/nginx/conf.d
```

用一个 emptyDir 做中转，避免软链接问题。这是最稳的方式。

## 24.3 ingress-nginx 的五个常用 annotation

```yaml
metadata:
  annotations:
    nginx.ingress.kubernetes.io/proxy-body-size: "50m"
    nginx.ingress.kubernetes.io/proxy-read-timeout: "300"
    nginx.ingress.kubernetes.io/proxy-buffer-size: "16k"
    nginx.ingress.kubernetes.io/ssl-redirect: "true"
    nginx.ingress.kubernetes.io/affinity: "cookie"
```

| annotation | 对应指令 | 默认值 | 什么时候要改 |
|---|---|---|---|
| `proxy-body-size` | `client_max_body_size` | `1m` | 有上传功能 |
| `proxy-read-timeout` | `proxy_read_timeout` | `60s` | 长轮询、大报表 |
| `proxy-buffer-size` | `proxy_buffer_size` | `4k` | 502 + too big header |
| `ssl-redirect` | 强制跳转 | `true` | 有 HTTP 接口要保留 |
| `affinity` | 会话保持 | 无 | 有状态服务 |

`proxy-body-size` 是最常改的——默认 1MB，任何上传功能都会 413。

`proxy-buffer-size` 是 502 的高发原因：JWT 放在 Authorization 头里，一个 4KB 的 token 就能把默认的 4KB 缓冲撑爆。

## 24.4 reload 风暴

ingress-nginx 的工作方式：监听 Ingress/Service/Secret 资源变化 → 重新生成 nginx.conf → reload。

一个中等规模的集群（200 个 Ingress），一次批量发布可能触发几十次 reload。每次 reload：

- fork 新 worker（内存翻倍，短暂）
- 旧 worker 优雅退出
- 连接短暂抖动

表现：发布期间 P99 抖动、CPU 尖刺、偶发 502。

缓解手段：

```yaml
# ingress-nginx 的启动参数
args:
  - --sync-period=60s                    # 降低同步频率（默认 10m，但事件仍会触发）
  - --enable-dynamic-certificates=true   # 证书更新不 reload
  - --watch-ingress-without-class=false  # 只监听自己 class 的资源
```

更根本的办法是**减少 Ingress 数量**：用通配符域名 + 路径路由，而不是每个服务一个 Ingress。

## 24.5 Sidecar 模式：什么时候值得

```yaml
spec:
  containers:
    - name: app
      image: myapp
    - name: nginx
      image: nginx:1.27
      ports:
        - containerPort: 80
```

Sidecar 的典型用途：

- **TLS 终结**：应用只会 HTTP，用 sidecar 加 HTTPS。
- **静态资源**：应用只处理 API，静态文件由 sidecar 直接返回。
- **请求缓冲**：应用处理慢，sidecar 先接住请求。

代价：

- 每个 Pod 多一个容器，资源开销翻倍
- 网络多一跳（localhost，开销很小）
- 配置要跟着应用一起发布

**如果只是想做「统一入口 + 路由」，用 Ingress 就够了，不需要 sidecar。**

## 24.6 与 Service Mesh 的边界

Istio/Linkerd 的 sidecar 也是「在应用前面拦流量」。和 Nginx sidecar 的区别：

| 维度 | Nginx sidecar | Mesh sidecar |
|---|---|---|
| 主要职责 | 七层代理、静态资源、TLS | 服务间通信、mTLS、遥测 |
| 配置方式 | 配置文件 | CRD（VirtualService 等） |
| 东西向流量 | 不擅长 | 核心能力 |
| 南北向流量 | 擅长 | 需要 Gateway |

一个常见的架构是：

```text
用户 → Ingress（南北向）→ Service → Mesh sidecar → 应用
```

Ingress 处理「外部进来」，Mesh 处理「内部互调」。两层职责清晰，不要互相替代。

::: warn 不要在 Ingress 上做业务逻辑
见过在 Ingress 的 annotation 里配 `rewrite-target` 做复杂的路径改写，配了几十条规则。

结果是：没人能说清一个请求最终去了哪，改一条规则影响三条路由，测试覆盖不了。

Ingress 只该做「域名 + 路径 → Service」的映射。复杂的改写放在应用层，或者用专门的 API Gateway。
:::

## 24.7 容器里的排障

```bash
# 1. 配置有没有生效
kubectl exec -it <pod> -- nginx -T | grep -A5 'server_name'

# 2. 日志
kubectl logs <pod> --tail=100

# 3. 进容器手动测
kubectl exec -it <pod> -- curl -v http://localhost/health

# 4. 看 ingress-nginx 的 reload 次数
kubectl exec -it <ingress-pod> -- cat /var/log/nginx/error.log | grep reload
```

容器里没有 `curl`、`ss`、`tcpdump` 是常态。准备一个 debug 镜像：

```bash
kubectl debug -it <pod> --image=nicolaka/netshoot --target=nginx
```

`netshoot` 里有完整的网络工具集。

---

第七部分收尾：八个实验的说明、四十道自测题、以及一页速查表。
