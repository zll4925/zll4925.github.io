# 实验 5 · 三份等价的 CI/CD 流水线

对应《IT 运维入门到实战》第 15～17 章。

同一个流水线，用三种工具各写一遍。**看懂它们的差异，比背语法有用得多。**

---

## 三份文件放在哪

| 文件 | 放到仓库的位置 | 适用 |
|---|---|---|
| `github/ci.yml` | `.github/workflows/ci.yml` | GitHub 托管，开源项目首选 |
| `gitlab/.gitlab-ci.yml` | `.gitlab-ci.yml` | 自建 GitLab，国内企业最常见 |
| `jenkins/Jenkinsfile` | `Jenkinsfile` | 老牌企业、复杂定制、内网环境 |

---

## 核心概念对照表

| 概念 | GitHub Actions | GitLab CI | Jenkins |
|---|---|---|---|
| 流水线定义 | `jobs` | `stages` + job | `stages` |
| 执行环境 | `runs-on: ubuntu-latest` | `image:` + `services:` | `agent` + `docker` |
| 步骤 | `steps: - run:` | `script:` | `steps { sh }` |
| 依赖 | `needs: [test]` | `stage` 顺序 + `needs:` | `stage` 顺序 |
| 变量 | `env:` / `secrets.XXX` | `variables:` / `$CI_*` | `environment {}` / `withCredentials` |
| 条件执行 | `if:` | `rules:` | `when {}` |
| 人工审批 | `environment:` + protection rules | `when: manual` | `input` 步骤 |
| 缓存 | `actions/cache` | `cache:` | 手动 stash / 插件 |
| 产物 | `actions/upload-artifact` | `artifacts:` | `archiveArtifacts` |
| 密钥管理 | Repository secrets | CI/CD Variables（可设 masked） | Credentials（最规范） |

---

## 流水线的四个阶段（三份都一样）

```
test  →  build  →  smoke  →  deploy
  ↑        ↑         ↑          ↑
 快      耗时长     防坏镜像    唯一需要权限的
```

设计原则：

1. **快的放前面**。语法检查 5 秒、单元测试 30 秒，构建镜像 2 分钟。
   先失败先省时间。
2. **构建完必须自测**。推上去的镜像自己不跑一遍，等于把验证成本转给下游。
3. **部署必须可回滚**。`kubectl rollout undo` 要写在失败分支里，不能靠人记。
4. **生产留人工闸门**。`when: manual` / `environment` 审批，这是最低成本的保险。

---

## 怎么跑起来

### GitHub Actions

```bash
# 1. 把 ci.yml 放到 .github/workflows/
mkdir -p .github/workflows && cp 05-cicd/github/ci.yml .github/workflows/

# 2. 配置 secrets（仓库 Settings → Secrets and variables → Actions）
#    KUBE_CONFIG = base64 -w0 ~/.kube/config 的输出
base64 -w0 ~/.kube/config

# 3. push
git add . && git commit -m "ci: add pipeline" && git push
```

### GitLab CI

```bash
cp 05-cicd/gitlab/.gitlab-ci.yml .
# 在 Settings → CI/CD → Variables 里加：
#   KUBE_CONFIG（Masked，base64 后的 kubeconfig）
# Runner 需要 privileged = true 才能用 dind
```

### Jenkins

```bash
cp 05-cicd/jenkins/Jenkinsfile .
# 新建 Pipeline 任务 → Pipeline script from SCM → 指向仓库
# 需要先在 Jenkins 里创建凭据：
#   registry-creds  （Username with password）
#   kubeconfig-staging（Secret file）
```

---

## 验收标准

- [ ] push 到 main 后，流水线自动跑完四个阶段
- [ ] 故意把 `app/main.py` 改出语法错误，流水线在 test 阶段失败（不是到部署才失败）
- [ ] 看一次完整的构建日志，能指出"哪一行是拉基础镜像、哪一行是推镜像"
- [ ] 手动触发一次 `rollback`，集群回到上一版本
- [ ] 能说出三份文件里"部署失败自动回滚"分别写在哪

---

## 常见坑

| 现象 | 原因 | 处理 |
|---|---|---|
| GitHub Actions 里 `docker build` 很慢 | 没配 cache | 用 `cache-from: type=gha` |
| GitLab `dind` 报 `Cannot connect to the Docker daemon` | Runner 没开 privileged | Runner 配置 `privileged = true` |
| Jenkins 里 `docker: command not found` | agent 没装 docker | 用 `agent { docker { image 'docker:27' } }` 或给节点装 docker |
| 部署成功但服务 502 | 只更新了镜像没等就绪 | 必须加 `kubectl rollout status` |
| 流水线里 `kubectl` 权限不足 | kubeconfig 用的账号没有 namespace 权限 | 建一个只对 `demo` 命名空间有权限的 ServiceAccount |
| 镜像 tag 全是 `latest` | 没用 commit sha | 用 `sha-$(git rev-parse --short HEAD)`，回滚才能精确 |

---

## 进阶：最小权限的部署账号

不要用集群管理员 kubeconfig 跑 CI。给流水线单独建一个账号：

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ci-deployer
  namespace: demo
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ci-deployer
  namespace: demo
rules:
  - apiGroups: ["apps"]
    resources: ["deployments"]
    verbs: ["get", "list", "patch", "update"]
  - apiGroups: ["apps"]
    resources: ["deployments/rollback"]
    verbs: ["create"]
  - apiGroups: [""]
    resources: ["pods", "services"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ci-deployer
  namespace: demo
subjects:
  - kind: ServiceAccount
    name: ci-deployer
    namespace: demo
roleRef:
  kind: Role
  name: ci-deployer
  apiGroup: rbac.authorization.k8s.io
```

然后取它的 token 生成 kubeconfig：

```bash
kubectl -n demo create token ci-deployer --duration=8760h
```

**这个账号只能改 deployment，删不掉 namespace、读不到 secret** —— 这才叫最小权限。
