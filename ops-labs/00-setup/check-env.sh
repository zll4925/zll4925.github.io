#!/usr/bin/env bash
# ============================================================
# 环境自检：跑一遍就知道缺什么、怎么装
# 用法：bash 00-setup/check-env.sh
# ============================================================
set -uo pipefail

RED=$'\033[31m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; DIM=$'\033[2m'; NC=$'\033[0m'
ok=0; miss=0

say()  { printf '%s\n' "$*"; }
pass() { printf '%s[ OK ]%s %s\n' "$GREEN" "$NC" "$1"; ok=$((ok+1)); }
fail() { printf '%s[MISS]%s %s %s%s%s\n' "$RED" "$NC" "$1" "$DIM" "$2" "$NC"; miss=$((miss+1)); }
warn() { printf '%s[WARN]%s %s\n' "$YELLOW" "$NC" "$1"; }

has() { command -v "$1" >/dev/null 2>&1; }

say "=============================================="
say " Ops Labs 环境自检"
say "=============================================="
say ""

# ---------- 系统 ----------
say "── 系统 ──"
say "内核    : $(uname -srm)"
if [[ "$(uname -s)" == "Linux" ]]; then
  pass "运行在 Linux 上"
elif [[ "$(uname -s)" == "Darwin" ]]; then
  warn "macOS：Docker 能用，但部分 Linux 命令行为不同（如 free、ss）"
  ok=$((ok+1))
else
  fail "非 Linux/macOS" "建议用 WSL2：wsl --install -d Ubuntu-22.04"
fi

if [[ "$(uname -s)" == "Linux" ]]; then
  cpus=$(nproc 2>/dev/null || echo 0)
  mem_mb=$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 0)
  [[ "$cpus" -ge 2 ]] && pass "CPU ${cpus} 核" || fail "CPU 只有 ${cpus} 核" "至少 2 核"
  [[ "$mem_mb" -ge 3500 ]] && pass "内存 ${mem_mb} MB" || warn "内存只有 ${mem_mb} MB，K8s 实验会吃紧（建议 8G）"
  disk_gb=$(df -BG --output=avail / 2>/dev/null | tail -1 | tr -dc '0-9')
  [[ "${disk_gb:-0}" -ge 15 ]] && pass "根分区剩余 ${disk_gb} GB" || warn "磁盘剩余 ${disk_gb:-?} GB，镜像会占 10G+"
fi

say ""
say "── 工具 ──"

# ---------- Docker ----------
if has docker; then
  if docker info >/dev/null 2>&1; then
    pass "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null)"
  else
    fail "docker 已装但守护进程没起来" "sudo systemctl start docker ｜ 或把当前用户加入 docker 组"
  fi
else
  fail "docker 未安装" "https://docs.docker.com/engine/install/"
fi

if docker compose version >/dev/null 2>&1; then
  pass "docker compose $(docker compose version --short 2>/dev/null)"
elif has docker-compose; then
  warn "只有旧版 docker-compose，本仓库用的是 'docker compose'（v2）"
  ok=$((ok+1))
else
  fail "docker compose 未安装" "随 Docker Desktop 自带；Linux 需装 docker-compose-plugin"
fi

# ---------- K8s ----------
if has kubectl; then
  pass "kubectl $(kubectl version --client -o json 2>/dev/null | grep -o '"gitVersion":"[^"]*"' | head -1 | cut -d'"' -f4)"
else
  fail "kubectl 未安装" "https://kubernetes.io/docs/tasks/tools/"
fi

if has kind; then
  pass "kind $(kind version 2>/dev/null | awk '{print $2}')"
elif has minikube; then
  pass "minikube $(minikube version --short 2>/dev/null)"
else
  fail "kind / minikube 都没有" "实验 4 需要一个本地集群：go install sigs.k8s.io/kind@latest"
fi

if has helm; then pass "helm $(helm version --short 2>/dev/null)"; else warn "helm 未安装（实验 4 的可选部分会跳过）"; fi
if has kustomize; then pass "kustomize $(kustomize version --short 2>/dev/null)"; else warn "kustomize 未安装（kubectl 内置 apply -k 也能用）"; fi

# ---------- 其他 ----------
has git     && pass "git $(git --version | awk '{print $3}')"     || fail "git 未安装" "apt install git"
has curl    && pass "curl"                                        || fail "curl 未安装" "apt install curl"
has jq      && pass "jq $(jq --version)"                          || warn "jq 未安装（部分脚本用它格式化 JSON）：apt install jq"
has ansible && pass "ansible $(ansible --version | head -1 | awk '{print $2}')" || warn "ansible 未安装（实验 7 需要）：pip install ansible"

say ""
say "=============================================="
if [[ "$miss" -eq 0 ]]; then
  printf '%s全部就绪（%d 项通过）%s\n' "$GREEN" "$ok" "$NC"
  say "下一步：cd 02-docker && cat README.md"
else
  printf '%s缺 %d 项，按上面的提示装完再跑一次%s\n' "$RED" "$miss" "$NC"
fi
say "=============================================="
exit 0
