# 第 3 章　把集群搭起来：四种方案与一次完整实操

看别人搭集群，你会觉得就是几条命令。自己搭，你会发现 80% 的时间花在：swap 没关、`br_netfilter` 没加载、`cgroupDriver` 不一致、镜像拉不下来、CNI 装了但网不通。

这一章把这四个坑提前填掉。

## 3.1 四种方案，按目的选

| 方案 | 适合 | 代价 | 一句话 |
|---|---|---|---|
| **kind** | 本地开发、CI 里跑测试 | 需要 Docker | 把集群跑在容器里，30 秒起一个 |
| **minikube** | 学习、单机体验 | 资源占用大 | 最"完整"的本地集群，插件齐全 |
| **k3s** | 边缘、小规模生产、树莓派 | 精简掉了一些云厂商相关 | 单二进制，200MB 内存能跑 |
| **kubeadm** | 真正的生产、想懂原理 | 要自己管证书、升级 | 官方标准，其他都是它的封装 |

**学习阶段用 kind 或 minikube，理解原理用 kubeadm 手搭一次，生产用 kubeadm 或托管（EKS/ACK/TKE）。**

本书的实验都用 kind，因为快、干净、可随时删。但第 20 章讲高可用时，必须用 kubeadm，因为 kind 隐藏了太多细节。

## 3.2 方案一：kind（推荐做实验）

kind = Kubernetes IN Docker。每个"节点"是一个 Docker 容器，里面跑着 kubelet 和 containerd。

```bash
# 安装（macOS）
brew install kind
# Linux
curl -Lo ./kind https://kind.sigs.k8s.io/dl/v0.20.0/kind-linux-amd64
chmod +x ./kind && sudo mv ./kind /usr/local/bin/kind
```

一个三节点集群（1 控制面 + 2 工作节点）的配置文件：

```yaml
# kind-3node.yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
name: demo
nodes:
- role: control-plane
  kubeadmConfigPatches:
  - |
    kind: InitConfiguration
    nodeRegistration:
      kubeletExtraArgs:
        node-labels: "ingress-ready=true"
  extraPortMappings:
  - containerPort: 80
    hostPort: 80
    protocol: TCP
  - containerPort: 443
    hostPort: 443
    protocol: TCP
- role: worker
- role: worker
```

```bash
kind create cluster --config kind-3node.yaml
kubectl get nodes
# NAME                 STATUS   ROLES           AGE   VERSION
# demo-control-plane   Ready    control-plane   40s   v1.30.0
# demo-worker          Ready    <none>          20s   v1.30.0
# demo-worker2         Ready    <none>          15s   v1.30.0
```

kind 会自动把 kubeconfig 合并到 `~/.kube/config`，context 名字是 `kind-demo`。

::: warn kind 的局限
1. **LoadBalancer 类型的 Service 没有外部 IP**（除非装 MetalLB），一直是 `<pending>`；
2. **节点不能重启**，停了就没了；
3. **网络是嵌套的**，抓包比较麻烦；
4. 默认**只允许一个 control-plane**，做 HA 实验要额外配。

所以 kind 适合"验证 YAML 对不对"，不适合"验证网络为什么不通"。
:::

## 3.3 方案二：minikube

```bash
minikube start --nodes=3 --cpus=4 --memory=8192 --driver=docker
minikube addons enable ingress
minikube addons enable metrics-server
minikube dashboard
```

minikube 的好处是 **addons 生态**：`ingress`、`metrics-server`、`dashboard`、`registry` 一条命令装好。做第 11 章 Ingress 实验时特别省事。

`minikube service web --url` 可以直接拿到访问地址，不用折腾端口映射。

## 3.4 方案三：k3s（最快见到 Running）

```bash
# 单节点，一条命令
curl -sfL https://get.k3s.io | sh -

# 多节点：先起 server
curl -sfL https://get.k3s.io | K3S_TOKEN=mysecret sh -s - server --cluster-init

# 工作节点
curl -sfL https://get.k3s.io | K3S_URL=https://server-ip:6443 K3S_TOKEN=mysecret sh -
```

k3s 把 etcd 换成了 SQLite（单节点）或内嵌 etcd（HA），把 cloud-controller 等去掉了，二进制只有 70MB。

**国内环境 k3s 特别友好**，因为它的镜像清单可以指向国内仓库：

```bash
curl -sfL https://get.k3s.io | INSTALL_K3S_MIRROR=cn sh -
```

## 3.5 方案四：kubeadm 手搭（认真做一次）

这一段请务必亲手做一遍。做完你会真正理解"控制面"是什么。

### 3.5.1 前置条件（三台机器都要做）

假设三台 Ubuntu 22.04，IP 分别是 `10.0.0.11/12/13`，主机名 `k8s-master`、`k8s-node1`、`k8s-node2`。

```bash
# ① 关 swap（kubelet 要求；不关会直接启动失败）
sudo swapoff -a
sudo sed -i '/ swap / s/^/#/' /etc/fstab

# ② 加载内核模块
cat <<EOF | sudo tee /etc/modules-load.d/k8s.conf
overlay
br_netfilter
EOF
sudo modprobe overlay && sudo modprobe br_netfilter

# ③ 开启网桥转发（不开的话 Pod 跨节点不通，且 CNI 会报错）
cat <<EOF | sudo tee /etc/sysctl.d/k8s.conf
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
EOF
sudo sysctl --system

# ④ 关防火墙（或放行 6443/10250/8472/2379-2380）
sudo ufw disable
```

::: warn 第 ③ 步是最容易被忽略的
`net.bridge.bridge-nf-call-iptables=1` 不设，会出现：**同一节点内 Pod 互通，跨节点不通**，或者 **Service 完全不通但 Pod IP 能通**。因为 iptables 看不到桥接流量，kube-proxy 的规则不生效。

这个坑极其难查，因为 `kubectl get pods` 全绿。记住它。
:::

### 3.5.2 装容器运行时（containerd）

```bash
# 官方脚本（国内可能慢，可换阿里云镜像）
sudo apt-get update && sudo apt-get install -y containerd

# 生成默认配置
sudo mkdir -p /etc/containerd
containerd config default | sudo tee /etc/containerd/config.toml >/dev/null

# ★ 关键：cgroupDriver 必须是 systemd
sudo sed -i 's/SystemdCgroup = false/SystemdCgroup = true/' /etc/containerd/config.toml

# 国内换镜像加速
sudo sed -i 's|registry.k8s.io|registry.aliyuncs.com/google_containers|g' /etc/containerd/config.toml

sudo systemctl restart containerd && sudo systemctl enable containerd
```

::: warn 两个致命细节
1. **`SystemdCgroup = false` 会导致 kubelet 和 containerd 用不同的 cgroup 驱动**，Pod 起不来或资源限制失效。1.22 之后必须显式设为 `true`。
2. **`pause` 镜像地址**必须可达。kubeadm init 时的 `--image-repository` 和 containerd 配置里的 sandbox 镜像要一致，否则报 `failed to pull sandbox image`。
:::

### 3.5.3 装 kubeadm / kubelet / kubectl

```bash
sudo apt-get install -y apt-transport-https ca-certificates curl gpg
curl -fsSL https://pkgs.k8s.io/core:/stable:/v1.30/deb/Release.key | \
  sudo gpg --dearmor -o /etc/apt/keyrings/kubernetes-apt-keyring.gpg
echo 'deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] https://pkgs.k8s.io/core:/stable:/v1.30/deb/ /' | \
  sudo tee /etc/apt/sources.list.d/kubernetes.list

sudo apt-get update
sudo apt-get install -y kubelet kubeadm kubectl
sudo apt-mark hold kubelet kubeadm kubectl   # 防止意外升级
```

**`apt-mark hold` 一定要做**。Ubuntu 自动更新把 kubelet 升到新版本、而控制面没升，会出现版本偏差告警甚至节点 NotReady。

### 3.5.4 初始化控制面

```bash
sudo kubeadm init \
  --apiserver-advertise-address=10.0.0.11 \
  --pod-network-cidr=10.244.0.0/16 \
  --image-repository=registry.aliyuncs.com/google_containers \
  --kubernetes-version=v1.30.0
```

`--pod-network-cidr` 必须和你要装的 CNI 匹配：

| CNI | 默认 Pod CIDR |
|---|---|
| Calico | `192.168.0.0/16` |
| Flannel | `10.244.0.0/16` |
| Cilium | `10.0.0.0/8`（可自定义） |

**写错了不是"稍微有点问题"，而是完全不通**，且要重装集群才能改。

成功后会输出一段 `kubeadm join ...`，**复制下来存好**。忘了可以用 `kubeadm token create --print-join-command` 重新生成。

配置 kubectl：

```bash
mkdir -p $HOME/.kube
sudo cp -i /etc/kubernetes/admin.conf $HOME/.kube/config
sudo chown $(id -u):$(id -g) $HOME/.kube/config
kubectl get nodes    # 此时是 NotReady，正常，因为还没装 CNI
```

### 3.5.5 装 CNI

```bash
# Calico（生产常用，支持 NetworkPolicy）
kubectl apply -f https://raw.githubusercontent.com/projectcalico/calico/v3.28.0/manifests/calico.yaml

# 或 Cilium（eBPF，性能好，可替代 kube-proxy）
helm repo add cilium https://helm.cilium.io/
helm install cilium cilium/cilium --namespace kube-system \
  --set ipam.mode=kubernetes --set kubeProxyReplacement=true
```

**不要同时装两个 CNI**。会出现"每个节点两个网卡、路由表打架、时通时不通"的灵异现象。装之前先 `kubectl get ds -n kube-system` 确认没有残留。

### 3.5.6 加入工作节点

在 node1、node2 上执行控制面输出的 join 命令：

```bash
sudo kubeadm join 10.0.0.11:6443 --token abcdef.1234567890abcdef \
  --discovery-token-ca-cert-hash sha256:xxxxx
```

然后回到 master：

```bash
kubectl get nodes
# NAME         STATUS   ROLES           AGE   VERSION
# k8s-master   Ready    control-plane   10m   v1.30.0
# k8s-node1    Ready    <none>          2m    v1.30.0
# k8s-node2    Ready    <none>          1m    v1.30.0
```

### 3.5.7 验收：跑通才算搭完

```bash
# ① 系统组件全绿？
kubectl get pods -n kube-system

# ② 能调度到工作节点？
kubectl create deploy verify --image=nginx:1.25 --replicas=4
kubectl get pods -o wide          # 应该分布在不同节点

# ③ 跨节点网络通？
kubectl exec -it <pod-on-node1> -- ping <pod-ip-on-node2>

# ④ Service 通？
kubectl expose deploy verify --port=80
kubectl run test --rm -it --image=busybox -- wget -qO- --timeout=3 verify

# ⑤ DNS 通？
kubectl run test --rm -it --image=busybox -- nslookup verify
```

五条全过，集群才算"搭好了"。**任何一条不过，都别急着往上装东西**——后面的问题会全部归因到这一层，你会浪费几天时间。

## 3.6 kubectl 的配置管理

`~/.kube/config` 是个 YAML，结构是三段：

```yaml
clusters:      # 集群：地址 + CA 证书
- name: prod
  cluster:
    server: https://10.0.0.11:6443
    certificate-authority-data: LS0t...
contexts:      # 上下文：集群 + 用户 + 默认 namespace
- name: prod-admin
  context:
    cluster: prod
    user: prod-admin
    namespace: default
users:         # 用户：证书 / token
- name: prod-admin
  user:
    client-certificate-data: LS0t...
current-context: prod-admin
```

日常操作：

```bash
kubectl config get-contexts              # 列出所有
kubectl config use-context kind-demo     # 切换
kubectl config set-context --current --namespace=prod   # 改默认 ns
kubectl config view --minify             # 只看当前
kubectl config rename-context old new
```

推荐装两个提效工具：

```bash
# kubectx / kubens：切集群、切 namespace
brew install kubectx
kubectx          # 交互式选集群
kubens           # 交互式选 namespace

# k9s：终端 UI，排障神器
brew install k9s
k9s
```

**k9s 值得单独说**：它能 `:pod` 看 Pod、`l` 看日志、`s` 进 shell、`d` describe、`ctrl-d` 删、`y` 看 YAML，还有实时资源占用。排障时比敲命令快十倍。第 17 章会给一份 k9s 快捷键清单。

## 3.7 一套顺手的别名与补全

```bash
# ~/.bashrc 或 ~/.zshrc
source <(kubectl completion bash)
alias k=kubectl
complete -F __start_kubectl k

# 高频缩写
alias kgp='kubectl get pods -o wide'
alias kgs='kubectl get svc'
alias kgn='kubectl get nodes -o wide'
alias kd='kubectl describe'
alias kl='kubectl logs -f --tail=100'
alias ke='kubectl exec -it'
alias kaf='kubectl apply -f'
alias kdel='kubectl delete'

# 看非 Running 的 Pod（排障第一命令）
alias kbad='kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded'

# 按重启次数排序
alias krestart='kubectl get pods -A --sort-by=.status.containerStatuses[0].restartCount'
```

## 3.8 搭完之后立刻做的五件事

一个裸集群是不能上生产的。这五件事建议在装完 CNI 后立刻做：

```bash
# ① 装 metrics-server（HPA 和 kubectl top 依赖它）
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
# 自签证书集群需要加 --kubelet-insecure-tls

# ② 装 Ingress Controller
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
helm install ingress-nginx ingress-nginx/ingress-nginx -n ingress-nginx --create-namespace

# ③ 建几个标准 Namespace
kubectl create ns prod
kubectl create ns staging

# ④ 给 Namespace 加默认资源限制（防止一个 Pod 吃满节点）
kubectl apply -f - <<'EOF'
apiVersion: v1
kind: LimitRange
metadata:
  name: default-limits
  namespace: prod
spec:
  limits:
  - type: Container
    default:        {cpu: "500m", memory: "512Mi"}
    defaultRequest: {cpu: "100m", memory: "128Mi"}
EOF

# ⑤ 加配额（防止 Namespace 无限膨胀）
kubectl apply -f - <<'EOF'
apiVersion: v1
kind: ResourceQuota
metadata:
  name: prod-quota
  namespace: prod
spec:
  hard:
    requests.cpu: "20"
    requests.memory: 40Gi
    limits.cpu: "40"
    limits.memory: 80Gi
    pods: "100"
EOF
```

::: tip 一句话记住
**`LimitRange` 决定"单个 Pod 默认吃多少"，`ResourceQuota` 决定"整个 Namespace 最多吃多少"。两个都要有，缺一个就会出现"某个 Pod 把节点打满"或"某个团队把集群占满"。**
:::

## 3.9 常见搭建失败对照表

| 现象 | 原因 | 修法 |
|---|---|---|
| `kubelet` 起不来，`failed to run Kubelet: misconfiguration: kubelet cgroup driver: "systemd" is different from docker cgroup driver: "cgroupfs"` | 驱动不一致 | containerd 配 `SystemdCgroup = true` |
| `kubeadm init` 卡在 `waiting for the kubelet to boot up` | swap 没关 / 运行时没起 | `swapoff -a`；`systemctl status containerd` |
| 节点 NotReady，kubelet 日志 `network plugin is not ready` | CNI 没装或没起来 | 装 CNI，检查 `kubectl get pods -n kube-system` |
| `failed to pull sandbox image` | pause 镜像拉不到 | 配镜像加速，或用 `--image-repository` |
| Pod 跨节点不通，同节点通 | `br_netfilter` / `ip_forward` 没开 | 执行 3.5.1 的 ②③ |
| `x509: certificate has expired` | 证书过期（默认 1 年） | `kubeadm certs renew all`，重启控制面 |
| `The connection to the server ... was refused` | apiserver 没起 / 端口不通 | `crictl ps \| grep apiserver`，看 6443 是否监听 |
| join 报 `token id ... is invalid` | token 过期（24h） | `kubeadm token create --print-join-command` |

::: do 动手试试
用 kind 搭一个集群，然后故意制造两个故障并修好：

```bash
kind create cluster --name lab
# 故障 1：把某个节点的 kubelet 停掉，观察 Pod 状态变化
docker exec lab-control-plane systemctl stop kubelet
kubectl get nodes -w        # 看多久变 NotReady
docker exec lab-control-plane systemctl start kubelet

# 故障 2：删掉 CNI 的一个 Pod，看新 Pod 还能不能起来
kubectl delete pod -n kube-system -l k8s-app=kindnet
kubectl run t --image=nginx
kubectl get pod t -w        # 观察是否卡在 ContainerCreating
```

这两个实验能让你对"节点故障"和"网络故障"的**表现形态**形成直觉，比读十篇文章有用。
:::

地基打完了。下一章开始拆 Pod——它是 K8s 里唯一真正"跑起来"的东西，其他所有对象都是为了让 Pod 跑得好。
