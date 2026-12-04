# 第 8 章　配置与密钥：为什么"改了不生效"

"我改了 ConfigMap，Pod 也重启了，配置还是旧的。"
"我改了 Secret 里的密码，服务连不上数据库了，但 Pod 显示一切正常。"

这两句话，几乎每个 K8s 使用者都说过。原因都藏在这一章里。

## 8.1 ConfigMap 的两种挂载方式，行为完全不同

### 方式一：作为环境变量

```yaml
spec:
  containers:
  - name: app
    envFrom:
    - configMapRef:
        name: app-config
    env:
    - name: LOG_LEVEL
      valueFrom:
        configMapKeyRef:
          name: app-config
          key: log_level
```

**关键行为：环境变量在容器启动时注入，之后永不更新。** 改 ConfigMap 后，必须重启 Pod 才生效。

### 方式二：作为文件挂载

```yaml
    volumeMounts:
    - name: config
      mountPath: /etc/app
  volumes:
  - name: config
    configMap:
      name: app-config
```

**关键行为：kubelet 会定期同步（默认 1 分钟，`--sync-period`），文件内容会自动更新。**

但是——**应用得自己重新读文件**。绝大多数应用只在启动时读一次配置，所以"文件变了但行为没变"。

::: warn 最坑的一个：subPath 不更新
```yaml
    volumeMounts:
    - name: config
      mountPath: /etc/app/config.yaml
      subPath: config.yaml      # ← 加了 subPath
```

**用 `subPath` 挂载的文件，永远不会被更新。** 因为 subPath 是把单个文件 bind mount 进去，而 ConfigMap 更新是"替换整个目录的符号链接"，bind mount 的文件指向的还是旧 inode。

这个坑极其常见，因为很多教程教人用 `subPath` 来"只挂一个文件，不覆盖整个目录"。

**解法**：不要用 subPath。要么挂整个目录，要么用 initContainer 把文件复制到 emptyDir 再挂。

```yaml
  initContainers:
  - name: copy-config
    image: busybox
    command: ['sh','-c','cp /config-src/* /config-dst/']
    volumeMounts:
    - {name: config-src, mountPath: /config-src}
    - {name: config-dst, mountPath: /config-dst}
```
:::

## 8.2 一个能自动生效的配置方案

想让"改配置 → 自动生效"，需要三件事配合：

**① 挂载整个目录，不用 subPath**
**② 应用支持热加载**（监听文件变化，或定期重新读）
**③ 或者用"配置变更触发滚动更新"**

第 ③ 种最通用，不要求应用改造。原理：在 Pod 模板里加一个 annotation，值是配置的 hash。配置变了，hash 变，Pod 模板变，触发滚动更新。

Helm 里是标准做法：

```yaml
spec:
  template:
    metadata:
      annotations:
        checksum/config: {{ include (print $.Template.BasePath "/configmap.yaml") . | sha256sum }}
```

不用 Helm 的话，可以用 **Reloader**：

```bash
helm install reloader stakater/reloader -n kube-system
```

然后在 Deployment 上加注解：

```yaml
metadata:
  annotations:
    reloader.stakater.com/auto: "true"       # 监控所有引用的 CM/Secret
    # 或者精确指定
    configmap.reloader.stakater.com/reload: "app-config"
    secret.reloader.stakater.com/reload: "db-secret"
```

配置一变，Reloader 自动触发 `rollout restart`。**这是目前最省事的方案。**

## 8.3 Secret 不是加密的

这一点必须说清楚：**Secret 只是 base64 编码**。

```bash
kubectl get secret db -o jsonpath='{.data.password}' | base64 -d
```

任何有 `get secret` 权限的人都能拿到明文。所以：

| 威胁 | 防护 |
|---|---|
| 有 RBAC 权限的人读 Secret | 收紧 RBAC（第 13 章），用 `resourceNames` 限定 |
| etcd 被拖库 | 开启 etcd 加密 at rest |
| Secret 被提交到 Git | 用 SealedSecret / External Secrets |
| 节点被入侵 | 限制 `hostPath` 挂载，用 PSA 限制特权容器 |
| 内存 dump | 无解（运行时必须有明文） |

### 开启 etcd 加密 at rest

kubeadm 集群上：

```yaml
# /etc/kubernetes/enc/encryption-config.yaml
apiVersion: apiserver.config.k8s.io/v1
kind: EncryptionConfiguration
resources:
- resources: ["secrets", "configmaps"]
  providers:
  - aescbc:
      keys:
      - name: key1
        secret: <32 字节 base64>
  - identity: {}          # 未加密的旧数据用这个读
```

然后在 `/etc/kubernetes/manifests/kube-apiserver.yaml` 加：

```yaml
    - --encryption-provider-config=/etc/kubernetes/enc/encryption-config.yaml
    - --encryption-provider-config-automatic-reload=true
```

改完 kubelet 会自动重建 apiserver。**记住要轮换旧数据**：

```bash
kubectl get secrets -A -o json | kubectl replace -f -
```

这条命令会把所有 Secret 重写一遍，用新密钥加密。

::: warn 加密配置丢了等于集群废了
`encryption-config.yaml` 里的 key 丢了，所有 Secret 都解不开。**必须和 etcd 备份一起备份这个文件**，并且分开存放。
:::

## 8.4 Secret 的几种类型

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: db
type: Opaque                    # 默认，任意键值
data:
  password: cGFzc3dvcmQ=        # base64
stringData:                     # 直接写明文，apiserver 会自动 base64
  username: admin
```

| type | 用途 | 特殊字段 |
|---|---|---|
| `Opaque` | 通用 | 任意 |
| `kubernetes.io/dockerconfigjson` | 镜像仓库凭据 | `.dockerconfigjson` |
| `kubernetes.io/tls` | TLS 证书 | `tls.crt`、`tls.key` |
| `kubernetes.io/service-account-token` | SA token | 自动生成 |
| `kubernetes.io/basic-auth` | 用户名密码 | `username`、`password` |
| `kubernetes.io/ssh-auth` | SSH 密钥 | `ssh-privatekey` |

镜像仓库凭据最常用：

```bash
kubectl create secret docker-registry regcred \
  --docker-server=registry.example.com \
  --docker-username=robot \
  --docker-password='xxx' \
  -n prod

# 或者用它作为默认（不用每次写 imagePullSecrets）
kubectl patch serviceaccount default -n prod \
  -p '{"imagePullSecrets":[{"name":"regcred"}]}'
```

第二条命令很实用——**把 imagePullSecrets 挂到 ServiceAccount 上，所有用这个 SA 的 Pod 自动带上**，不用每个 Deployment 都写一遍。

## 8.5 不要把配置塞进镜像，也不要把密码塞进 ConfigMap

两种极端都是错的：

- **配置打进镜像** → 每次改配置都要重新构建、推送、拉取，一个参数改动要走完整发布流程；
- **密码放 ConfigMap** → 任何人 `kubectl get cm` 就能看到，而且会被 GitOps 同步到 Git 里。

正确的分层：

| 内容 | 放哪 | 谁管 |
|---|---|---|
| 代码、依赖、默认配置 | 镜像 | 开发 |
| 环境相关配置（不敏感） | ConfigMap | 运维/平台 |
| 密码、密钥、证书 | Secret（外部密钥管理） | 安全 |
| 启动参数、资源 | Deployment YAML | 平台 |

## 8.6 生产级的密钥方案：External Secrets

把密钥存在 Vault / AWS Secrets Manager / 阿里云 KMS，K8s 里只放"引用"，由 Operator 同步成 Secret。

```yaml
apiVersion: external-secrets.io/v1beta1
kind: SecretStore
metadata:
  name: vault
  namespace: prod
spec:
  provider:
    vault:
      server: https://vault.example.com
      path: kv
      auth:
        kubernetes:
          mountPath: kubernetes
          role: prod-app
          serviceAccountRef:
            name: app-sa
---
apiVersion: external-secrets.io/v1beta1
kind: ExternalSecret
metadata:
  name: db-credentials
  namespace: prod
spec:
  refreshInterval: 1h
  secretStoreRef:
    name: vault
    kind: SecretStore
  target:
    name: db-secret          # 生成这个 Secret
  data:
  - secretKey: password
    remoteRef:
      key: prod/db
      property: password
```

好处：

1. **Git 里没有明文密码**，只有路径；
2. **密钥轮换自动同步**（`refreshInterval`）；
3. **审计在 Vault 侧**，谁什么时候取的密钥一目了然；
4. **可以按环境隔离权限**（prod 的 SA 只能读 prod 的路径）。

`refreshInterval` 到了会更新 Secret，但**Pod 里的环境变量不会变**——又回到 8.1 的问题。所以密钥轮换要配合"应用支持从文件读 + 定期重载"或"滚动重启"。

## 8.7 不可变 ConfigMap：大集群的性能优化

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: app-config-v42
immutable: true
```

设了 `immutable: true` 之后：

- 不能修改（只能删了重建）；
- **kubelet 不用 watch 它**，大幅降低 apiserver 和 etcd 的负载。

在 5000 Pod 的集群里，几千个 ConfigMap 的 watch 是 apiserver 的真实压力来源。**用"版本化命名 + immutable"是标准优化手段**：`app-config-v1`、`app-config-v2`，改配置就换名字。

## 8.8 配置的版本化与灰度

配置变更比代码变更更危险，因为它**绕过了一切测试**。所以配置也要版本化：

```yaml
# 不好的做法：一个 ConfigMap 改来改去，没有历史
kind: ConfigMap
metadata:
  name: app-config

# 好的做法：带版本号，可回滚
kind: ConfigMap
metadata:
  name: app-config-v20241203
  labels:
    app: web
    version: "20241203"
```

Deployment 引用具体版本：

```yaml
    envFrom:
    - configMapRef:
        name: app-config-v20241203
```

回滚就是把引用改回上一个版本，`kubectl rollout undo` 也能一起回滚（因为模板变了）。

## 8.9 一份配置管理的检查清单

上线前对着过一遍：

- [ ] 所有配置都在 ConfigMap/Secret 里，镜像里没有环境相关的东西
- [ ] 没有用 `subPath` 挂载需要热更新的配置
- [ ] 配置变更会触发滚动更新（checksum 注解或 Reloader）
- [ ] Secret 开了 etcd 加密 at rest
- [ ] Git 仓库里没有明文密码（用 SealedSecret 或 ExternalSecret）
- [ ] `imagePullSecrets` 挂在 ServiceAccount 上，不是每个 Deployment 写一遍
- [ ] ConfigMap 加了 `immutable: true`（如果用版本化命名）
- [ ] 有配置回滚的演练记录

::: do 动手试试
亲手验证三个"不生效"的场景：

```bash
# ① 环境变量方式：改 CM 后不重启，看环境变量变不变
kubectl create cm env-test --from-literal=FOO=bar
kubectl run t1 --image=busybox --restart=Never --env=FOO=bar -- sleep 3600
kubectl exec t1 -- env | grep FOO
kubectl patch cm env-test -p '{"data":{"FOO":"baz"}}'
kubectl exec t1 -- env | grep FOO        # 还是 bar

# ② 目录挂载：改 CM 后等 60 秒，看文件变不变
kubectl create cm file-test --from-literal=a.txt=hello
kubectl run t2 --image=busybox --restart=Never --overrides='
{"spec":{"containers":[{"name":"t2","image":"busybox","command":["sleep","3600"],
"volumeMounts":[{"name":"c","mountPath":"/cfg"}]}],
"volumes":[{"name":"c","configMap":{"name":"file-test"}}]}}'
kubectl exec t2 -- cat /cfg/a.txt
kubectl patch cm file-test -p '{"data":{"a.txt":"world"}}'
sleep 70 && kubectl exec t2 -- cat /cfg/a.txt    # 变了

# ③ subPath 挂载：同样等 60 秒，看变不变
# （用上面同样的方式，但加 subPath: a.txt）
# 结果：永远是 hello
```

第 ③ 个是重点。**亲眼看到它不变，你以后就不会再犯这个错。**
:::

到这里第二部分结束。下一部分进入 K8s 最容易让人崩溃的领域：网络。我们从"一个包从 Pod A 到 Pod B 到底经过了什么"开始。
