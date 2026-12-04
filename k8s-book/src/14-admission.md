# 第 14 章　准入控制与运行时安全：把风险挡在创建之前

RBAC 管的是"谁能操作"，但**一个合法用户创建的合法 Pod 也可能是个炸弹**：

```yaml
spec:
  hostPID: true
  hostNetwork: true
  containers:
  - name: pwn
    image: alpine
    securityContext:
      privileged: true
    volumeMounts:
    - {name: host, mountPath: /host}
  volumes:
  - name: host
    hostPath: {path: /}
```

这个 Pod 一旦跑起来，容器里 `chroot /host` 就是节点 root。**而创建它的用户可能只有 `edit` 权限——完全合法。**

准入控制就是拦这类东西的。

## 14.1 准入链的位置

```
请求 → 认证 → 鉴权 → 【准入控制】 → 写 etcd
                        │
                        ├─ Mutating（改）  ：注入 sidecar、填默认值
                        └─ Validating（拒） ：配额、安全策略、镜像来源
```

**两个关键特性：**

1. **准入是"最后一道闸"**，过了这道闸就直接落库。所以它只能拒绝，不能"事后修正"。
2. **准入 webhook 挂了会怎样？** 默认 `failurePolicy: Fail` —— **所有创建请求都会被拒绝**。这就是"某个 webhook 挂了导致整个集群不能创建 Pod"的原因。

```bash
# 看有哪些 webhook
kubectl get validatingwebhookconfigurations
kubectl get mutatingwebhookconfigurations

# 看某个 webhook 的后端服务是否健康
kubectl get svc -n <ns> <webhook-svc>
```

::: warn webhook 是集群的单点
生产上至少要：
1. 给 webhook 配 `failurePolicy: Ignore`（对非关键策略）；
2. webhook 的 Service 至少 2 副本，加 PDB；
3. `timeoutSeconds` 设小一点（默认 10s，设 3s）；
4. 用 `namespaceSelector` 排除 `kube-system`，否则 webhook 挂了连 CoreDNS 都起不来，集群直接死。
:::

## 14.2 Pod Security Admission：官方内置的安全基线

1.25 起，PodSecurityPolicy（PSP）被移除，替代品是 **Pod Security Admission（PSA）**。它简单得多：给 Namespace 打个 label，就自动执行对应级别的检查。

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: prod
  labels:
    pod-security.kubernetes.io/enforce: restricted    # 强制
    pod-security.kubernetes.io/audit: restricted      # 记录（不拒）
    pod-security.kubernetes.io/warn: restricted       # 警告（不拒）
```

三个级别：

| 级别 | 允许什么 | 适合 |
|---|---|---|
| `privileged` | 几乎一切（包括 privileged、hostPath、hostNetwork） | 系统组件、CNI、监控 agent |
| `baseline` | 禁止明显危险的配置（privileged、hostPID、hostPath 的部分、危险 capability） | 一般业务 |
| `restricted` | 最严：必须非 root、必须 drop ALL capabilities、必须限制 seccomp、只读根文件系统 | 高安全要求 |

### restricted 级的要求（一个能过的 Pod）

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: secure
spec:
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    seccompProfile:
      type: RuntimeDefault
  containers:
  - name: app
    image: myapp:1.0
    securityContext:
      allowPrivilegeEscalation: false
      capabilities:
        drop: ["ALL"]
      readOnlyRootFilesystem: true
    volumeMounts:
    - {name: tmp, mountPath: /tmp}
  volumes:
  - name: tmp
    emptyDir: {}
```

**五个必填项**，少一个就过不了：

| 字段 | 值 | 为什么 |
|---|---|---|
| `runAsNonRoot` | `true` | 禁止 root 运行 |
| `allowPrivilegeEscalation` | `false` | 禁止 setuid 提权 |
| `capabilities.drop` | `["ALL"]` | 丢掉所有 capability |
| `seccompProfile.type` | `RuntimeDefault` | 启用系统调用过滤 |
| `readOnlyRootFilesystem` | `true` | 防止写恶意文件 |

::: warn `readOnlyRootFilesystem: true` 会让很多应用起不来
因为应用要写 `/tmp`、`/var/cache`、日志文件。解法是挂 `emptyDir`：

```yaml
    volumeMounts:
    - {name: tmp, mountPath: /tmp}
    - {name: cache, mountPath: /var/cache/nginx}
    - {name: run, mountPath: /var/run}
```

Nginx 尤其麻烦，要挂三个目录。**建议在镜像构建阶段就测试这个配置**，而不是上线时才发现。
:::

### 渐进式落地 PSA

直接给生产 Namespace 打 `enforce: restricted` 会**立刻让所有 Pod 创建失败**（包括滚动更新）。正确姿势：

```yaml
# 第一步：只审计和警告，不拒
metadata:
  labels:
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
```

跑一周，看有哪些 Pod 会违规：

```bash
# 看审计日志里的 PSA 拒绝
kubectl logs -n kube-system kube-apiserver-xxx | grep -i "pod-security"
```

改造完之后再开 `enforce`。

## 14.3 用 Kyverno 做更强的策略

PSA 只有三个级别，粒度粗。真正精细的策略要用 **Kyverno**（YAML 写策略，不用学 Rego）或 **OPA Gatekeeper**（Rego，功能强但学习曲线陡）。

Kyverno 的四个能力：

| 能力 | 作用 | 例子 |
|---|---|---|
| `validate` | 拒绝不合规的 | 镜像必须来自私有仓库 |
| `mutate` | 自动改写 | 自动加 resources、自动加 label |
| `generate` | 自动创建资源 | 新 Namespace 自动建 NetworkPolicy |
| `verifyImages` | 校验镜像签名 | 只允许签过名的镜像 |

**例 1：只允许私有仓库的镜像**

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: restrict-image-registry
spec:
  validationFailureAction: Enforce
  rules:
  - name: validate-registry
    match:
      any:
      - resources:
          kinds: ["Pod"]
    validate:
      message: "镜像必须来自 registry.example.com"
      pattern:
        spec:
          containers:
          - image: "registry.example.com/*"
```

**例 2：自动给所有 Pod 加 resources（防止有人忘写）**

```yaml
  - name: add-default-resources
    match:
      any:
      - resources: {kinds: ["Pod"]}
    mutate:
      patchStrategicMerge:
        spec:
          containers:
          - (name): "*"
            resources:
              requests:
                +(cpu): "100m"
                +(memory): "128Mi"
```

`+()` 表示"如果不存在才加"，不会覆盖用户写的值。

**例 3：禁止 latest 标签**

```yaml
  - name: disallow-latest
    match:
      any:
      - resources: {kinds: ["Pod"]}
    validate:
      message: "禁止使用 latest 标签"
      pattern:
        spec:
          containers:
          - image: "!*:latest"
```

这条规则看着简单，但价值极高——**`latest` 标签意味着"每次拉镜像可能拿到不同的东西"，是不可复现部署的根源**。

**例 4：新 Namespace 自动生成 NetworkPolicy（默认拒绝）**

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: add-default-netpol
spec:
  rules:
  - name: generate-default-deny
    match:
      any:
      - resources:
          kinds: ["Namespace"]
    generate:
      apiVersion: networking.k8s.io/v1
      kind: NetworkPolicy
      name: default-deny
      namespace: "{{request.object.metadata.name}}"
      data:
        spec:
          podSelector: {}
          policyTypes: ["Ingress", "Egress"]
          egress:                     # 至少放行 DNS
          - ports:
            - {protocol: UDP, port: 53}
            - {protocol: TCP, port: 53}
```

这一条能把"新建 Namespace 忘了配网络策略"的问题彻底消灭。

## 14.4 镜像供应链：从构建到运行

一条完整的链路，四个环节：

```
① 构建：基础镜像要可信（distroless / alpine，别用 latest）
② 扫描：CI 里扫漏洞（Trivy / Grype），高危阻断
③ 签名：cosign 签名，记录到透明日志
④ 准入：运行时校验签名（Kyverno verifyImages / Connaisseur）
```

**扫描**（CI 里一行）：

```bash
trivy image --severity HIGH,CRITICAL --exit-code 1 registry.example.com/app:1.2.3
```

**签名**：

```bash
# 生成密钥对
cosign generate-key-pair
# 签名
cosign sign --key cosign.key registry.example.com/app:1.2.3
# 验证
cosign verify --key cosign.pub registry.example.com/app:1.2.3
```

**准入校验**：

```yaml
  - name: verify-signature
    match:
      any:
      - resources: {kinds: ["Pod"]}
    verifyImages:
    - imageReferences:
      - "registry.example.com/*"
      attestors:
      - entries:
        - keys:
            publicKeys: |-
              -----BEGIN PUBLIC KEY-----
              ...
              -----END PUBLIC KEY-----
```

::: note 镜像瘦身也是安全措施
一个 1.2GB 的镜像（基于 `ubuntu:latest` + 全套工具）和一个 15MB 的镜像（distroless），攻击面差几十倍。

生产建议：
- 用 `distroless` 或 `alpine` 作为运行时基础镜像；
- 多阶段构建，最终镜像只留二进制；
- **不要在镜像里放 curl/wget/bash**（攻击者拿到 shell 也没工具用）；
- 需要调试时用 `kubectl debug` 挂临时容器，而不是往镜像里塞工具。
:::

## 14.5 容器逃逸的六条路径

"容器不安全"这个说法太笼统。具体是这六条：

| 路径 | 原理 | 防护 |
|---|---|---|
| **特权容器** | `privileged: true` 给了所有 capability + 所有设备访问 | PSA `baseline` 直接禁 |
| **hostPath 挂载 /** | 挂载宿主机根目录，`chroot` 就是 root | PSA `baseline` 限制；Kyverno 白名单路径 |
| **hostPID + nsenter** | 看到宿主机进程，`nsenter -t 1 -m` 进入 | `hostPID: false`（默认） |
| **危险 capability** | `CAP_SYS_ADMIN` 可以做 mount、`CAP_NET_ADMIN` 可以改网络 | `drop: ALL` |
| **内核漏洞** | 利用内核 CVE 提权 | 及时打补丁 + seccomp 限制系统调用 |
| **挂载 docker.sock** | 通过 socket 控制宿主机 Docker，起一个特权容器 | 别挂；用 Kaniko/BuildKit 构建镜像 |

**最容易被忽略的是第 6 条**：CI 里跑 `docker build` 时把 `/var/run/docker.sock` 挂进容器。这等于把宿主机 root 权限交给了这个容器。

```yaml
# 危险配置
volumes:
- name: docker-sock
  hostPath:
    path: /var/run/docker.sock
```

替代方案：用 **Kaniko**、**BuildKit rootless**、或 **Buildah**，它们不需要 docker daemon。

## 14.6 seccomp：限制系统调用

容器里的进程能调用宿主机内核的**所有**系统调用。一个 Java 应用理论上可以调用 `mount`、`reboot`、`ptrace`——它不需要，但可以。

seccomp 就是白名单：

```yaml
spec:
  securityContext:
    seccompProfile:
      type: RuntimeDefault      # 用运行时（containerd）的默认 profile
```

`RuntimeDefault` 已经能挡掉大部分危险调用（`mount`、`reboot`、`kexec_load` 等），而且**几乎不影响正常应用**。这是性价比最高的一条安全配置。

更严格的话可以自定义 profile：

```json
{
  "defaultAction": "SCMP_ACT_ERRNO",
  "architectures": ["SCMP_ARCH_X86_64"],
  "syscalls": [
    {
      "names": ["read", "write", "open", "close", "stat", "mmap", "..."],
      "action": "SCMP_ACT_ALLOW"
    }
  ]
}
```

但对大多数团队来说，`RuntimeDefault` 就够了。**别一开始就追求自定义 profile，那是个无底洞。**

## 14.7 其他运行时加固

**AppArmor / SELinux**：这两个是内核的强制访问控制，比 capability 更细。

```yaml
metadata:
  annotations:
    container.apparmor.security.beta.kubernetes.io/app: runtime/default
```

1.30 起有更规范的字段（`securityContext.appArmorProfile`）。**云上托管 K8s 通常已经开了，自建集群要确认 `/sys/kernel/security/apparmor` 存在。**

**只读根文件系统**：前面讲过，配合 emptyDir 用。

**非 root 用户**：镜像的 Dockerfile 里就要写 `USER 10001`，不要依赖 K8s 的 `runAsUser`（有些镜像的入口脚本需要 root 才能改权限）。

**限制 /proc 访问**：`procMount: Default` 是默认值，`Unmasked` 是危险的（会暴露宿主机的 /proc）。

## 14.8 kubelet 的安全配置

节点上的 kubelet 有三个端口，默认配置很容易出问题：

| 端口 | 用途 | 安全要求 |
|---|---|---|
| 10250 | 认证的 API（exec、logs） | 必须开，要认证 |
| 10255 | **只读端口（已废弃）** | **必须关**（`--read-only-port=0`） |
| 10248 | healthz | 只监听 127.0.0.1 |

```yaml
# /var/lib/kubelet/config.yaml
authentication:
  anonymous:
    enabled: false          # 必须 false
  webhook:
    enabled: true
authorization:
  mode: Webhook             # 必须 Webhook，不能 AlwaysAllow
readOnlyPort: 0             # 必须 0
protectKernelDefaults: true
```

::: warn 10255 端口是重大风险
老的 kubelet 默认开 10255，**无需认证**就能读到：
- 所有 Pod 的配置（含环境变量里的密码）
- 节点的资源使用
- 容器的镜像和命令

这个端口在公网暴露的集群上，等于把集群配置全公开。**检查方法：**

```bash
curl http://<node-ip>:10255/pods
# 如果能返回 JSON，说明没关
```
:::

## 14.9 安全基线检查清单

上线前过一遍（这是 CIS Benchmark 的简化版）：

**控制面**
- [ ] apiserver 开了 `--anonymous-auth=false`
- [ ] apiserver 开了审计日志
- [ ] etcd 只监听内网，开了客户端证书认证
- [ ] etcd 数据目录权限 700，属主 etcd
- [ ] 控制面节点不打业务 Pod（有 taint）

**节点**
- [ ] kubelet `anonymous-auth=false`、`authorization-mode=Webhook`
- [ ] kubelet `readOnlyPort=0`
- [ ] 容器运行时不用 docker（用 containerd/CRI-O）
- [ ] 节点开了自动安全更新（或定期打补丁）

**工作负载**
- [ ] 所有 Namespace 都有 PSA label（至少 `baseline`）
- [ ] 生产 Namespace 用 `restricted`
- [ ] 没有 `privileged: true` 的业务 Pod
- [ ] 没有挂 `docker.sock` 的 Pod
- [ ] 镜像来自私有仓库，不用 `latest`
- [ ] CI 里有镜像扫描，高危阻断
- [ ] `automountServiceAccountToken: false`（不需要 API 访问的 Pod）

**RBAC**
- [ ] `cluster-admin` 绑定数 < 5，且都有审批记录
- [ ] 没有 `system:authenticated` 的宽权限绑定
- [ ] 没有 `resources: ["*"], verbs: ["*"]` 的自定义角色
- [ ] 定期审计（每月一次 `auth can-i --list` 导出对比）

**网络**
- [ ] 默认拒绝的 NetworkPolicy（至少生产的数据库 Namespace）
- [ ] Ingress 强制 HTTPS
- [ ] Service 不必要地暴露 NodePort 的要清理

::: do 动手试试
亲手撞一次 PSA 的墙，看清错误信息：

```bash
kubectl create ns psa-lab
kubectl label ns psa-lab pod-security.kubernetes.io/enforce=restricted

# ① 普通 Pod（会失败）
kubectl run bad --image=nginx -n psa-lab
# 错误：
# Error from server (Forbidden): pods "bad" is forbidden: violates PodSecurity
# "restricted:latest": allowPrivilegeEscalation != false (container "bad" must
# set securityContext.allowPrivilegeEscalation=false), ...

# ② 改成合规的（能过）
kubectl apply -n psa-lab -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata: {name: good}
spec:
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    seccompProfile: {type: RuntimeDefault}
  containers:
  - name: good
    image: nginx:1.25
    securityContext:
      allowPrivilegeEscalation: false
      capabilities: {drop: ["ALL"]}
      readOnlyRootFilesystem: true
    volumeMounts:
    - {name: tmp, mountPath: /tmp}
    - {name: cache, mountPath: /var/cache/nginx}
    - {name: run, mountPath: /var/run}
  volumes:
  - {name: tmp, emptyDir: {}}
  - {name: cache, emptyDir: {}}
  - {name: run, emptyDir: {}}
EOF
kubectl get pod good -n psa-lab
```

第 ① 步的报错信息会**逐条列出违反了哪些规则**，这是最好的学习材料——它等于告诉你"restricted 到底要求什么"。
:::

下一章讲多租户：Namespace 到底能不能隔离，以及"给不同团队一个集群"这件事的风险在哪。
