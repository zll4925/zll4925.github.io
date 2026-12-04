#!/usr/bin/env bash
# ============================================================
# 端口占用排查：谁占了 8080？为什么外部连不上？
# 用法：bash 01-linux/port.sh 8080
# ============================================================
set -uo pipefail
PORT="${1:-}"
BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GRN=$'\033[32m'; NC=$'\033[0m'

[[ -z "$PORT" ]] && { echo "用法：$0 <端口>"; exit 1; }

echo "=============================================="
echo " 端口 $PORT 排查"
echo "=============================================="

echo -e "\n${BOLD}[1] 谁在监听${NC}"
if command -v ss >/dev/null; then
  out=$(ss -lntp 2>/dev/null | awk -v p=":$PORT\$" 'NR==1 || $4 ~ p')
  if [[ $(echo "$out" | wc -l) -le 1 ]]; then
    echo "  没有进程监听 $PORT"
  else
    echo "$out" | sed 's/^/  /'
  fi
else
  netstat -lntp 2>/dev/null | grep ":$PORT " | sed 's/^/  /'
fi

echo -e "\n${BOLD}[2] 监听地址含义${NC}"
addr=$( (ss -lnt 2>/dev/null || netstat -lnt) | awk -v p=":$PORT\$" '$4 ~ p {print $4; exit}')
case "$addr" in
  0.0.0.0:*|\[::\]:*) echo -e "  ${GRN}对外监听${NC}（所有网卡）—— 外部仍不通的话，问题在防火墙/安全组" ;;
  127.0.0.1:*|\[::1\]:*) echo -e "  ${RED}只听本机${NC} —— 这就是"外部访问不了"最常见的原因"
     echo -e "  ${DIM}改法：把服务配置里的 bind 地址改成 0.0.0.0，或加反向代理${NC}" ;;
  "") echo "  未监听" ;;
  *) echo "  监听在 $addr（指定网卡）" ;;
esac

echo -e "\n${BOLD}[3] 进程详情${NC}"
pid=$( (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | awk -v p=":$PORT\$" '$4 ~ p' \
       | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
if [[ -n "${pid:-}" ]]; then
  ps -p "$pid" -o pid,ppid,user,%cpu,%mem,etime,cmd --no-headers 2>/dev/null | sed 's/^/  /'
  echo -e "  ${DIM}工作目录：$(readlink -f /proc/$pid/cwd 2>/dev/null)${NC}"
  echo -e "  ${DIM}启动命令：$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null | cut -c1-160)${NC}"
else
  echo "  找不到进程（可能是容器端口映射，看下一步）"
fi

echo -e "\n${BOLD}[4] 是否被 Docker 占用${NC}"
if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
  hit=$(docker ps --format '{{.Names}}\t{{.Ports}}' 2>/dev/null | grep ":$PORT->")
  if [[ -n "$hit" ]]; then
    echo "$hit" | sed 's/^/  /'
    echo -e "  ${DIM}容器占了宿主机端口，要改的是 compose 里的 ports 映射${NC}"
  else
    echo "  没有容器映射该端口"
  fi
fi

echo -e "\n${BOLD}[5] 本机防火墙${NC}"
if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  echo "  firewalld 运行中，开放端口：$(firewall-cmd --list-ports 2>/dev/null)"
elif command -v ufw >/dev/null; then
  echo "  ufw 状态：$(ufw status 2>/dev/null | head -1)"
else
  echo "  未检测到 firewalld / ufw"
fi
echo -e "  ${DIM}别忘了云主机的安全组——它在本机防火墙之外，本机看不到${NC}"

echo -e "\n${BOLD}[6] 本机连通性测试${NC}"
if timeout 2 bash -c "</dev/tcp/127.0.0.1/$PORT" 2>/dev/null; then
  echo -e "  ${GRN}127.0.0.1:$PORT 可连${NC}"
else
  echo -e "  ${RED}127.0.0.1:$PORT 连不上${NC}（服务本身有问题）"
fi
ip=$(hostname -I 2>/dev/null | awk '{print $1}')
if [[ -n "$ip" ]] && timeout 2 bash -c "</dev/tcp/$ip/$PORT" 2>/dev/null; then
  echo -e "  ${GRN}$ip:$PORT 可连${NC}"
elif [[ -n "$ip" ]]; then
  echo -e "  ${RED}$ip:$PORT 连不上${NC}（监听地址或本机防火墙问题）"
fi

echo ""
