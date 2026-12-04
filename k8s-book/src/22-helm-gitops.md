# 第 22 章　Helm 与 GitOps：让交付可重复

到这一章为止，你已经会"手写 YAML 部署服务"了。但生产上真正的问题是：

> 50 个微服务、4 套环境、每天 30 次发布。谁来保证"开发环境跑的和生产环境是同一份配置"？

答案是：**模板化 + 版本化 + 自动同步**。这一章讲这三件事。

## 22.1 从"复制 YAML"到"参数化模板"

最原始的做法是每个环境复制一份 YAML，改改镜像 tag。问题：

- 3 个环境 × 50 个服务 = 150 份 YAML，改一个字段要改 150 次；
- 环境之间会"漂移"（有人手工改了一处，忘了同步）；
- 没有版本概念，回滚靠 `kubectl apply` 上一个 Git commit。

**Helm** 解决的是"模板化"：一份模板 + 每个环境一份 values。

## 22.2 Chart 的结构

```bash
helm create web
```

```
web/
├── Chart.yaml            # 元数据：名字、版本、依赖
├── values.yaml           # 默认值
├── templates/
│   ├── _helpers.tpl      # 可复用的模板片段
│   ├── deployment.yaml
│   ├── service.yaml
│   ├── ingress.yaml
│   ├── hpa.yaml
│   ├── serviceaccount.yaml
│   ├── configmap.yaml
│   └── NOTES.txt         # 安装后显示的提示
├── charts/               # 依赖的子 chart
└── .helmignore
```

`Chart.yaml`：

```yaml
apiVersion: v2
name: web
description: A generic web service chart
version: 1.2.0            # chart 版本（改了模板要升这个）
appVersion: "1.25"        # 应用版本（改了镜像要升这个）
dependencies:
- name: postgresql
  version: 12.x.x
  repository: https://charts.bitnami.com/bitnami
  condition: postgresql.enabled      # 可以用 values 关掉
```

**`version` 和 `appVersion` 是两个不同的东西**，很多团队搞混：

| 字段 | 含义 | 什么时候改 |
|---|---|---|
| `version` | chart 包本身的版本 | 模板变了（加了字段、改了默认值） |
| `appVersion` | 里面装的应用版本 | 镜像变了 |

## 22.3 模板的四个必会语法

```yaml
# ① 取值
image: {{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}

# ② 条件
{{- if .Values.ingress.enabled }}
apiVersion: networking.k8s.io/v1
kind: Ingress
...
{{- end }}

# ③ 循环
{{- range .Values.env }}
- name: {{ .name }}
  value: {{ .value | quote }}
{{- end }}

# ④ include + 缩进（最常用）
metadata:
  labels:
    {{- include "web.labels" . | nindent 4 }}
```

`_helpers.tpl` 里定义的片段：

```
{{- define "web.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
```

::: warn `{{-` 和 `-}}` 的空格控制
Helm 模板最容易出错的地方是"渲染出来的 YAML 缩进不对"。

- `{{-` 去掉**左边**的空白（含换行）；
- `-}}` 去掉**右边**的空白。

不加这两根横线，渲染结果里会多出空行，导致 YAML 解析失败。调试方法：

```bash
helm template web ./web -f values-prod.yaml | less
```
:::

## 22.4 values 的分层

一套 chart 服务多环境，标准做法是：

```
web/
├── values.yaml              # 默认值（所有环境共享）
└── values/
    ├── dev.yaml
    ├── staging.yaml
    └── prod.yaml
```

```yaml
# values/prod.yaml
replicaCount: 6
image:
  tag: "1.2.3"
resources:
  requests: {cpu: 500m, memory: 512Mi}
  limits: {memory: 1Gi}
ingress:
  enabled: true
  hosts:
  - host: www.example.com
```

```bash
helm upgrade --install web ./web -f values/prod.yaml -n prod
```

**叠加顺序**（后面的覆盖前面的）：

```
chart 的 values.yaml
  → 父 chart 的 values（如果是子 chart）
    → -f 指定的文件（按顺序，后面的覆盖前面的）
      → --set 的参数
```

## 22.5 Helm 的三个坑

**① `--set` 的字符串陷阱**

```bash
helm install web ./web --set image.tag=1.20
# chart 里会变成 "1.20"（字符串），但如果是 1.20 会被解析成 1.2
```

**版本号、布尔值一定要加引号或 `--set-string`**：

```bash
helm install web ./web --set-string image.tag=1.20
```

**② Hooks 的执行时机**

```yaml
metadata:
  annotations:
    "helm.sh/hook": pre-install,pre-upgrade
    "helm.sh/hook-weight": "-5"
    "helm.sh/hook-delete-policy": before-hook-creation
```

四个常用 hook：

| hook | 时机 | 典型用途 |
|---|---|---|
| `pre-install` | 资源创建前 | 建数据库、跑迁移 |
| `post-install` | 资源创建后 | 发通知、初始化数据 |
| `pre-upgrade` | 升级前 | 备份、迁移 |
| `post-upgrade` | 升级后 | 验证 |

**`hook-weight` 决定顺序**（小的先执行），**`hook-delete-policy` 决定要不要清理旧 Job**（不设的话，重装会报"Job 已存在"）。

**③ `helm upgrade` 不删旧资源**

如果新版本删掉了某个资源（比如关掉了 Ingress），`helm upgrade` **不会删除它**——这是 Helm 的已知行为。

```bash
# 用 --cleanup-on-fail 或者手动删
helm upgrade web ./web --cleanup-on-fail
```

## 22.6 Helm vs Kustomize

| | Helm | Kustomize |
|---|---|---|
| 本质 | 模板 + 变量 | 叠加（overlay）+ patch |
| 学习成本 | 中（要学模板语法） | 低（就是 YAML） |
| 复杂逻辑 | 强（条件、循环、函数） | 弱（只能 patch） |
| 可读性 | 模板难读 | 原始 YAML 好读 |
| 生态 | 大量现成 chart | 内置在 kubectl 里 |
| 适合 | 给别人用的通用组件 | 自己的应用、多环境 |

**Kustomize 的例子**：

```
base/
├── deployment.yaml
├── service.yaml
└── kustomization.yaml
overlays/
├── dev/
│   ├── kustomization.yaml
│   └── patch-replicas.yaml
└── prod/
    ├── kustomization.yaml
    └── patch-resources.yaml
```

```yaml
# overlays/prod/kustomization.yaml
resources:
- ../../base
namespace: prod
images:
- name: web
  newTag: "1.2.3"
patches:
- path: patch-resources.yaml
```

```bash
kubectl apply -k overlays/prod
```

**实践中的选择**：

- 基础设施组件（Prometheus、Ingress、cert-manager）→ **用 Helm**（有现成 chart）；
- 自己的业务应用 → **用 Kustomize**（YAML 更直观，patch 够用）；
- 或者两个都用：Helm 装组件，Kustomize 管应用。

## 22.7 GitOps：把 Git 变成唯一真相

GitOps 的核心思想只有一句：**Git 是期望状态，集群是实际状态，有个东西负责让它们一致。**

```
开发者 push → Git 仓库 → ArgoCD 检测到变化 → 同步到集群
                              ↑
                        持续对比，发现漂移就修正
```

**和传统 CI/CD 的区别**：

| | 传统 push 模式 | GitOps pull 模式 |
|---|---|---|
| 谁连集群 | CI 系统（要存 kubeconfig） | 集群内的 Agent（主动拉） |
| 凭据 | CI 里存高权限 kubeconfig | 不需要（Agent 在集群内） |
| 漂移检测 | 无 | 有（持续对比） |
| 回滚 | 重跑流水线 | `git revert` |
| 审计 | CI 日志 | Git 历史 |

**安全上的关键差异**：GitOps 不需要把集群凭据给外部系统。CI 只需要推 Git，不碰集群。

## 22.8 ArgoCD 的核心概念

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: web-prod
  namespace: argocd
spec:
  project: default
  source:
    repoURL: https://github.com/example/k8s-manifests
    targetRevision: main
    path: apps/web/overlays/prod
  destination:
    server: https://kubernetes.default.svc
    namespace: prod
  syncPolicy:
    automated:
      prune: true          # 删除 Git 里没有的资源
      selfHeal: true       # 集群被手工改了，自动改回来
    syncOptions:
    - CreateNamespace=true
    - ApplyOutOfSyncOnly=true
    retry:
      limit: 5
      backoff:
        duration: 5s
        factor: 2
        maxDuration: 3m
```

三个状态要分清：

| 状态 | 含义 |
|---|---|
| **Synced** | Git 和集群一致 |
| **OutOfSync** | 不一致（有变更待同步，或被手工改了） |
| **Unknown** | 无法比较（比如仓库连不上） |

**`selfHeal: true` 是 GitOps 的灵魂**：有人 `kubectl edit` 改了副本数，ArgoCD 会在几分钟内改回去。这就是"Git 是唯一真相"的强制执行。

::: warn `prune: true` 的危险
`prune` 会删除"Git 里没有但集群里存在"的资源。

如果有人在 Git 里误删了一个文件，ArgoCD 会**真的把那个 Deployment 删掉**。

生产建议：
1. 先开 `selfHeal`，观察一周再开 `prune`；
2. Git 仓库开分支保护，禁止直接 push main；
3. 用 `Application` 的 `ignoreDifferences` 排除某些字段（比如 HPA 管的 replicas）。
:::

## 22.9 HPA 与 GitOps 的冲突

这是 GitOps 落地最常见的坑：

```yaml
# Git 里的 Deployment
spec:
  replicas: 3        # ← ArgoCD 一直想把它改成 3
```

但 HPA 把它改成了 8。ArgoCD 检测到"不一致"，改回 3；HPA 又改成 8……**无限循环，Pod 疯狂创建删除。**

**三种解法**：

**① YAML 里不写 replicas**（最简单）

```yaml
spec:
  # replicas: 3      ← 注释掉，让 HPA 全权管理
```

**② 用 `ignoreDifferences`**

```yaml
spec:
  ignoreDifferences:
  - group: apps
    kind: Deployment
    jsonPointers:
    - /spec/replicas
```

**③ 用 Server-Side Apply 的字段所有权**（1.22+）
让 HPA 成为 `replicas` 字段的所有者，ArgoCD 不去碰它。

**推荐 ①**，最简单也最不容易出问题。

## 22.10 多环境管理：三种模式

**模式一：目录分离（最简单）**

```
apps/
├── web/
│   ├── base/
│   └── overlays/{dev,staging,prod}/
```

每个环境一个 ArgoCD Application 指向对应目录。

**模式二：分支分离**

```
main      → prod
develop   → dev
release/* → staging
```

缺点是"合并方向多"，容易漏。

**模式三：ApplicationSet（推荐，适合多集群）**

```yaml
apiVersion: argoproj.io/v1alpha1
kind: ApplicationSet
metadata:
  name: web-all-envs
  namespace: argocd
spec:
  generators:
  - list:
      elements:
      - {env: dev, cluster: https://kubernetes.default.svc, ns: dev}
      - {env: staging, cluster: https://staging.example.com, ns: staging}
      - {env: prod, cluster: https://prod.example.com, ns: prod}
  template:
    metadata:
      name: 'web-{{env}}'
    spec:
      project: default
      source:
        repoURL: https://github.com/example/k8s-manifests
        targetRevision: main
        path: 'apps/web/overlays/{{env}}'
      destination:
        server: '{{cluster}}'
        namespace: '{{ns}}'
      syncPolicy:
        automated: {prune: true, selfHeal: true}
```

一个 ApplicationSet 管理所有环境，加环境只要加一行。

## 22.11 密钥怎么进 GitOps

**绝对不要把明文密码提交到 Git。** 三种方案：

| 方案 | 原理 | 优点 | 缺点 |
|---|---|---|---|
| **SealedSecret** | 用集群公钥加密，只能集群内解密 | 简单，纯 GitOps | 换集群要重新加密 |
| **External Secrets** | Git 里只放"引用"，从 Vault/云 KMS 拉 | 密钥不落 Git | 依赖外部系统 |
| **SOPS** | 文件级加密，Git 里是密文 | 支持多密钥 | 需要管 age/PGP 密钥 |

**SealedSecret 最快落地**：

```bash
# ① 装 controller
helm install sealed-secrets sealed-secrets/sealed-secrets -n kube-system

# ② 用 kubeseal 加密
kubectl create secret generic db --from-literal=password=xxx --dry-run=client -o yaml \
  | kubeseal --format yaml > db-sealed.yaml

# ③ 提交这个文件（密文，安全）
git add db-sealed.yaml
```

`db-sealed.yaml` 里是加密后的内容，只有目标集群能解密。**它不能用在别的集群**（因为密钥对不同）。

## 22.12 一条完整的 GitOps 流水线

```
① 开发者改代码 → push 到 app 仓库
② CI（GitHub Actions / GitLab CI）：
   - 跑测试
   - 构建镜像，推送到 registry，tag = git sha
   - 用 kustomize edit set image 更新 manifests 仓库的镜像 tag
   - 提交到 manifests 仓库（或提 PR）
③ ArgoCD 检测到 manifests 仓库变化
   - 对比 Git 和集群
   - OutOfSync → 自动同步（或等人工审批）
④ 滚动更新，探针检查，PDB 保护
⑤ ArgoCD 状态变 Synced，通知 Slack
```

关键设计：

- **镜像 tag 用 git sha**，不用 `latest`，保证可追溯、可回滚；
- **manifests 仓库和生产集群分离**（生产仓库权限更严）；
- **生产环境用"手动同步"**（`automated` 不开），需要人点一下，留出审批窗口；
- **回滚 = `git revert`**，比 `kubectl rollout undo` 更彻底（连 ConfigMap 一起回滚）。

::: do 动手试试
用 kind + ArgoCD 跑通一次完整的 GitOps：

```bash
kind create cluster --name gitops-lab

# ① 装 ArgoCD
kubectl create ns argocd
kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml
kubectl -n argocd rollout status deploy/argocd-server

# ② 拿初始密码
kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' | base64 -d

# ③ 暴露 UI
kubectl port-forward -n argocd svc/argocd-server 8080:443
# 浏览器 https://localhost:8080，admin / 上面的密码

# ④ 用 CLI 创建一个应用（指向一个公开的示例仓库）
kubectl apply -f - <<'EOF'
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata: {name: guestbook, namespace: argocd}
spec:
  project: default
  source:
    repoURL: https://github.com/argoproj/argocd-example-apps.git
    targetRevision: HEAD
    path: guestbook
  destination:
    server: https://kubernetes.default.svc
    namespace: default
  syncPolicy:
    automated: {prune: true, selfHeal: true}
EOF

# ⑤ 观察自动同步
kubectl get application -n argocd guestbook -w
kubectl get pod -l app=guestbook

# ⑥ 制造"漂移"：手工改副本数，看 ArgoCD 改回来
kubectl scale deploy guestbook-ui --replicas=5
kubectl get deploy guestbook-ui -w
# 几分钟后会被改回 1（Git 里的值）
```

第 ⑥ 步会让你直观感受到 `selfHeal` 的威力——**手工修改会被自动撤销，这是"Git 是唯一真相"的具体体现**。
:::

下一章讲成本与规模化：当集群从 10 个节点长到 500 个节点，哪些东西会先坏。
