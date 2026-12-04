# 第 11 章　DNS 与 Ingress：那个"偶发 5 秒超时"的真相

有一个故障现象在 K8s 里出现频率极高，而且几乎所有人第一次遇到都查不出来：

> 服务大部分请求正常，但**每隔一段时间会有一次耗时正好 5 秒的请求**，超时后重试就成功了。

这一章的答案是：**`ndots:5` + 两次 DNS 查询超时。** 我们从头讲起。

## 11.1 Pod 里的 resolv.conf 长什么样

```bash
kubectl exec web-xxx -- cat /etc/resolv.conf
```

```
search default.svc.cluster.local svc.cluster.local cluster.local
nameserver 10.96.0.10
options ndots:5
```

三行，每行都有含义：

**`nameserver 10.96.0.10`** —— 这是 CoreDNS 的 ClusterIP。所有 DNS 查询都发给它。

**`search ...`** —— 搜索域列表。当你查一个"短名字"（比如 `mysql`），DNS 会依次尝试：

```
mysql.default.svc.cluster.local
mysql.svc.cluster.local
mysql.cluster.local
mysql.                          ← 最后才查绝对域名
```

这让你在同一个 Namespace 里能直接写 `mysql`，跨 Namespace 写 `mysql.prod`，都很方便。

**`options ndots:5`** —— 关键。意思是：**如果域名里的点少于 5 个，就先走 search 列表**。

## 11.2 5 秒超时的完整推演

现在你的应用要访问 `api.example.com`（外部服务）。这个域名有几个点？2 个。2 < 5，所以走 search 列表：

```
① 查 api.example.com.default.svc.cluster.local  → NXDOMAIN（不存在）
② 查 api.example.com.svc.cluster.local          → NXDOMAIN
③ 查 api.example.com.cluster.local              → NXDOMAIN
④ 查 api.example.com.                           → 成功
```

正常情况这 4 次查询都在几毫秒内完成，因为 CoreDNS 本地就有答案（前三个直接返回 NXDOMAIN）。

**但如果 CoreDNS 前面的上游 DNS（比如 `/etc/resolv.conf` 里的 8.8.8.8 或内网 DNS）不通呢？**

前三次查询，CoreDNS 也不知道 `api.example.com.default.svc.cluster.local` 存不存在（因为它不在 cluster.local 域内），于是**转发给上游**。上游不通 → **每次查询等 5 秒超时** → 三次就是 15 秒？

实际上更常见的是：**只有前两次超时**（因为 CoreDNS 有 `autopath` 或缓存），然后第三次成功。所以是 **5 秒 + 5 秒 = 10 秒**，或者单次 5 秒。

不管具体几次，**"正好 5 秒"这个数字就是 DNS 超时的指纹**。glibc 的默认 `timeout:5`，`attempts:2`。

::: tip 一句话记住
**看到"每次正好 5 秒"的超时，先怀疑 DNS，不要怀疑网络。这是 K8s 里最可靠的一个特征。**
:::

## 11.3 三种解法

**解法一：用 FQDN（最简单，应用侧改）**

```bash
# 访问外部服务时，末尾加一个点
curl https://api.example.com.        # 注意这个点
```

加了点表示"这是绝对域名，不要走 search 列表"，DNS 直接查一次。但大多数 HTTP 客户端不允许在 URL 里加尾点，所以更实用的是配置里写全：

```yaml
env:
- name: UPSTREAM_URL
  value: "https://api.example.com"    # 应用内部拼 URL 时不好加尾点
```

**解法二：调小 `ndots`（集群侧改）**

```yaml
# Pod spec 里覆盖
spec:
  dnsConfig:
    options:
    - name: ndots
      value: "2"
```

或者全局改 CoreDNS 的 ConfigMap（影响所有 Pod）：

```
# CoreDNS Corefile
.:53 {
    errors
    health
    kubernetes cluster.local in-addr.arpa ip6.arpa {
        pods insecure
        fallthrough in-addr.arpa ip6.arpa
    }
    prometheus :9153

    # 关键：对特定域名不做 search 展开
    template IN A example.com {
        rcode NXDOMAIN
    }

    forward . /etc/resolv.conf {
        max_concurrent 1000
    }
    cache 30
    loop
    reload
    loadbalance
}
```

`ndots:2` 的效果：`api.example.com`（2 个点）不满足 `< 2`，直接查绝对域名，一次搞定。而 `mysql`（0 个点）仍然走 search，集群内短名照常可用。

**解法三：装 NodeLocal DNSCache（生产推荐）**

在每个节点上跑一个 DNS 缓存 Pod，Pod 的 DNS 指向**本节点的缓存**（169.254.20.10），而不是 CoreDNS：

```
Pod → 本节点 nodelocaldns (169.254.20.10) → 缓存命中就返回
                                        → 未命中才转发给 CoreDNS
```

好处：
1. **减少 CoreDNS 压力**（几万个 Pod 的查询打到几个 CoreDNS 副本上，很容易打挂）；
2. **减少网络跳数**（不用跨节点）；
3. **conntrack 冲突更少**（UDP 短连接容易被 conntrack 表项耗尽）。

```bash
# 官方部署方式
kubectl apply -f https://raw.githubusercontent.com/kubernetes/kubernetes/master/cluster/addons/dns/nodelocaldns/nodelocaldns.yaml
```

## 11.4 DNS 排查的标准动作

```bash
# ① 从 Pod 里查，看到底解析成什么
kubectl exec web-xxx -- nslookup kubernetes.default
kubectl exec web-xxx -- nslookup mysql.prod.svc.cluster.local

# ② 用 dig 看完整的查询过程（需要装 dnsutils）
kubectl exec web-xxx -- dig +search mysql
kubectl exec web-xxx -- dig @10.96.0.10 mysql.prod.svc.cluster.local +short

# ③ 看 CoreDNS 有没有收到查询
kubectl logs -n kube-system -l k8s-app=kube-dns --tail=50
# 开启 query log（改 Corefile 加 log 插件）能看到每一条

# ④ 直接问 CoreDNS 的 Pod IP（绕过 Service，排除 Service 问题）
kubectl get pod -n kube-system -l k8s-app=kube-dns -o wide
kubectl exec web-xxx -- dig @<coredns-pod-ip> mysql.prod
```

如果 ④ 能通但 ① 不能，说明问题是 **Service 的 DNS 转发**（kube-proxy 规则），不是 CoreDNS 本身。

如果 ① 和 ④ 都不通，看 CoreDNS 的日志和它自己的解析（`kubectl exec -n kube-system coredns-xxx -- cat /etc/resolv.conf`）。

## 11.5 CoreDNS 的几个常见故障

**① CoreDNS Pod 全挂了**
所有域名解析失败，报 `no such host` 或 `Temporary failure in name resolution`。

```bash
kubectl get pod -n kube-system -l k8s-app=kube-dns
kubectl logs -n kube-system -l k8s-app=kube-dns
```

常见原因：节点资源不足被驱逐、ConfigMap 改错导致 CrashLoop。

**② CoreDNS 在跑，但查询超时**
- 上游 DNS 不通（`forward . /etc/resolv.conf` 里的地址）；
- conntrack 表满（`nf_conntrack: table full`，看 `dmesg`）；
- CoreDNS 的 Service 没有 Endpoints（selector 被改）。

**③ 偶发解析失败**
- CoreDNS 副本数太少（默认 2 个），扛不住高峰；
- 没装 NodeLocal DNSCache，UDP 包被 conntrack 丢弃。

```bash
# 扩容 + 反亲和
kubectl scale deploy coredns -n kube-system --replicas=4
```

**④ `ndots` 导致外部域名慢**
就是 11.2 讲的问题。

::: warn 改 CoreDNS ConfigMap 的危险
CoreDNS 的配置在 `kube-system/coredns` 这个 ConfigMap 里。**改错一个字符，所有 DNS 全挂**，而且 CoreDNS 会 CrashLoop，集群里所有服务立刻不可用。

改之前：
1. 备份：`kubectl get cm coredns -n kube-system -o yaml > coredns-backup.yaml`
2. 改完观察：`kubectl logs -n kube-system -l k8s-app=kube-dns -f`
3. 出问题立刻回滚：`kubectl apply -f coredns-backup.yaml`
4. 生产建议至少 3 个副本，并且和业务节点分开
:::

## 11.6 Ingress：七层入口

Service 是四层（TCP/UDP），只能根据 IP 和端口转发。但实际需求是：

- `www.example.com` → 前端
- `api.example.com` → 后端
- `www.example.com/admin` → 管理后台（不同服务）
- 统一在这里做 TLS 终止、限流、鉴权

这些都需要**看 HTTP 的 Host 和 Path**，也就是七层。这就是 Ingress。

```
                 ┌──────────────────────────┐
用户 ──HTTPS──>  │  Ingress Controller      │
                 │  （本身是个 Pod）         │
                 └────┬──────────┬──────────┘
                      │          │
              ┌───────▼──┐  ┌────▼─────┐
              │ svc-web  │  │ svc-api  │
              └──────────┘  └──────────┘
```

**关键认知：Ingress 只是一个"配置对象"，真正干活的是 Ingress Controller。** 你不装 Controller，Ingress 对象就毫无作用。

## 11.7 一份生产级的 Ingress

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: web
  annotations:
    # 上传大小限制（默认 1m，传文件必改）
    nginx.ingress.kubernetes.io/proxy-body-size: "50m"
    # 后端超时（默认 60s，长任务要改）
    nginx.ingress.kubernetes.io/proxy-read-timeout: "300"
    nginx.ingress.kubernetes.io/proxy-send-timeout: "300"
    # 强制 HTTPS
    nginx.ingress.kubernetes.io/ssl-redirect: "true"
    # 限流：每秒 100 个请求，突发 200
    nginx.ingress.kubernetes.io/limit-rps: "100"
    nginx.ingress.kubernetes.io/limit-burst-multiplier: "2"
    # 会话保持（cookie）
    nginx.ingress.kubernetes.io/affinity: "cookie"
    nginx.ingress.kubernetes.io/session-cookie-name: "route"
    # 后端协议
    nginx.ingress.kubernetes.io/backend-protocol: "HTTP"
spec:
  ingressClassName: nginx
  tls:
  - hosts: ["www.example.com"]
    secretName: example-tls
  rules:
  - host: www.example.com
    http:
      paths:
      - path: /api
        pathType: Prefix
        backend:
          service:
            name: api
            port: {number: 80}
      - path: /
        pathType: Prefix
        backend:
          service:
            name: web
            port: {number: 80}
```

`pathType` 必须写，三种：

| pathType | 匹配规则 | 例子 |
|---|---|---|
| `Prefix` | 前缀匹配（按路径段） | `/api` 匹配 `/api`、`/api/v1`，不匹配 `/apix` |
| `Exact` | 完全相等 | `/api` 只匹配 `/api` |
| `ImplementationSpecific` | 由 Controller 决定 | 通常是正则 |

## 11.8 Ingress 的 502 / 504 怎么查

这是生产上最高频的两个错误码，原因完全不同：

| 错误 | 含义 | 原因 |
|---|---|---|
| **502 Bad Gateway** | 后端返回了非法响应，或连接被重置 | 后端进程崩了、后端返回了非 HTTP 响应、协议不匹配（后端是 HTTPS 但配了 HTTP） |
| **504 Gateway Timeout** | 后端没在超时时间内响应 | 后端慢、`proxy-read-timeout` 太短、后端连接池耗尽 |
| **503 Service Unavailable** | 没有可用后端 | Endpoints 为空（Pod 没 Ready） |

排查顺序：

```bash
# ① 看 Ingress 的 Events
kubectl describe ingress web

# ② 直接绕过 Ingress，测 Service
kubectl run t --rm -it --image=busybox -- wget -qO- --timeout=5 http://web
# 通 → 问题在 Ingress；不通 → 问题在 Service/Pod

# ③ 看 Ingress Controller 的日志（最有用）
kubectl logs -n ingress-nginx deploy/ingress-nginx-controller --tail=100
# 会看到类似：
# [error] 123#123: *456 upstream prematurely closed connection

# ④ 看后端的实际响应
kubectl exec -it web-xxx -- curl -v localhost:8080/healthz
```

::: warn 502 的一个经典原因：后端是 HTTPS
如果后端 Pod 监听的是 HTTPS（比如 8443），但 Ingress 用 HTTP 去连，Nginx 会收到 TLS 握手包并按 HTTP 解析，报 `400 Bad Request` 或直接 502。

修法：加注解

```yaml
nginx.ingress.kubernetes.io/backend-protocol: "HTTPS"
```
:::

## 11.9 证书：别手工管

用 **cert-manager** 自动申请和续期 Let's Encrypt 证书：

```bash
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/download/v1.14.0/cert-manager.yaml
```

```yaml
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: letsencrypt-prod
spec:
  acme:
    server: https://acme-v02.api.letsencrypt.org/directory
    email: ops@example.com
    privateKeySecretRef:
      name: letsencrypt-prod
    solvers:
    - http01:
        ingress:
          class: nginx
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: example-tls
  namespace: prod
spec:
  secretName: example-tls        # 生成的 Secret 名字
  issuerRef:
    name: letsencrypt-prod
    kind: ClusterIssuer
  dnsNames:
  - www.example.com
  - api.example.com
```

cert-manager 会在 30 天前自动续期，更新 Secret。Ingress 引用的就是这个 Secret，所以续期后自动生效（Nginx 会 reload）。

**国内环境用不了 Let's Encrypt 的 HTTP-01 时**，改用 DNS-01（配阿里云/腾讯云 DNS 的 API Key），或者直接上传企业证书。

## 11.10 Ingress vs Gateway API

Ingress 的设计比较简陋：所有高级功能都靠 annotation，而 annotation 是**厂商私有的**——`nginx.ingress.kubernetes.io/*` 换个 Controller 就不认。

Gateway API 是官方的新一代标准，把"基础设施"和"路由规则"拆开：

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: prod-gateway
spec:
  gatewayClassName: nginx
  listeners:
  - name: https
    port: 443
    protocol: HTTPS
    tls:
      mode: Terminate
      certificateRefs:
      - name: example-tls
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: web
spec:
  parentRefs:
  - name: prod-gateway
  hostnames: ["www.example.com"]
  rules:
  - matches:
    - path: {type: PathPrefix, value: /api}
    backendRefs:
    - name: api
      port: 80
  - matches:
    - path: {type: PathPrefix, value: /}
    backendRefs:
    - name: web
      port: 80
```

好处：
1. **标准化的能力**（超时、重试、灰度、header 匹配都是 spec 字段，不是 annotation）；
2. **角色分离**：平台团队管 Gateway，业务团队管 HTTPRoute；
3. **支持 TCP/UDP/gRPC**（Ingress 只支持 HTTP）。

**新项目建议直接用 Gateway API**，Ingress 会长期共存但新特性都往 Gateway 走。

::: do 动手试试
复现那个"正好 5 秒"的 DNS 故障：

```bash
# ① 先看 Pod 的 resolv.conf
kubectl run t --image=busybox --restart=Never -- sleep 3600
kubectl exec t -- cat /etc/resolv.conf

# ② 正常解析外部域名，计时
kubectl exec t -- time nslookup www.baidu.com

# ③ 制造故障：把 CoreDNS 的上游改成一个不存在的 IP
kubectl get cm coredns -n kube-system -o yaml > /tmp/coredns-bak.yaml
kubectl edit cm coredns -n kube-system
# 把 forward . /etc/resolv.conf 改成 forward . 1.2.3.4
kubectl rollout restart deploy coredns -n kube-system
sleep 20

# ④ 再解析一次，计时——应该正好 5 秒
kubectl exec t -- time nslookup www.baidu.com
kubectl exec t -- time nslookup kubernetes.default    # 集群内的仍然很快

# ⑤ 恢复
kubectl apply -f /tmp/coredns-bak.yaml
kubectl rollout restart deploy coredns -n kube-system
```

这个实验会让你永远记住"5 秒 = DNS 超时"。**注意：一定要在实验集群做，改 CoreDNS 会让整个集群的域名解析异常几分钟。**
:::

下一章讲存储：为什么 PVC 删了数据还在、为什么 Pod 卡在 `ContainerCreating`、以及 StatefulSet 的数据到底安不安全。
