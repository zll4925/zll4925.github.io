#!/usr/bin/env bash
# ============================================================
# 网络四问：连不上？按这四步走，别乱试
#   1. DNS 通不通    2. 路由通不通    3. 端口通不通    4. 服务有没有响应
# 用法：bash 01-linux/net.sh <目标主机> [端口]
# 例：  bash 01-linux/net.sh api.example.com 443
# ============================================================
set -uo pipefail
HOST="${1:-}"
PORT="${2:-443}"
BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GRN=$'\033[32m'; NC=$'\033[0m'

[[ -z "$HOST" ]] && { echo "用法：$0 <host> [port]"; exit 1; }

step() { printf '\n%s[%s] %s%s\n' "$BOLD" "$1" "$2" "$NC"; }
ok()   { printf '  %s✓%s %s\n' "$GRN" "$NC" "$1"; }
bad()  { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; }
info() { printf '  %s%s%s\n' "$DIM" "$1" "$NC"; }

echo "=============================================="
echo " 诊断目标：$HOST:$PORT"
echo "=============================================="

# ---------- 1. DNS ----------
step 1 "DNS 解析"
if [[ "$HOST" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  info "目标是 IP，跳过 DNS"
  IP="$HOST"
else
  if command -v dig >/dev/null; then
    IP=$(dig +short "$HOST" A | grep -E '^[0-9.]+$' | head -1)
    info "dig 返回：$(dig +short "$HOST" A | head -3 | tr '\n' ' ')"
  else
    IP=$(getent hosts "$HOST" | awk '{print $1; exit}')
  fi
  if [[ -z "$IP" ]]; then
    bad "解析失败 —— 后面的步骤都不用做了"
    info "排查顺序：/etc/resolv.conf → 本地 DNS 能否解析其他域名 → 域名是否过期 → 是否只在公司内网 DNS 有记录"
    exit 1
  fi
  ok "解析到 $IP"
  # 多 IP 时提示：可能只有部分 IP 有问题
  cnt=$( (command -v dig >/dev/null && dig +short "$HOST" A | grep -cE '^[0-9.]+$') || echo 1)
  [[ "$cnt" -gt 1 ]] && info "该域名有 $cnt 个 A 记录 —— 如果是"有时能通有时不能"，怀疑其中一台挂了"
fi

# ---------- 2. 路由 ----------
step 2 "路由可达性"
if command -v traceroute >/dev/null; then
  info "traceroute 前 5 跳："
  traceroute -n -m 5 -w 1 "$IP" 2>/dev/null | sed 's/^/    /'
elif command -v tracepath >/dev/null; then
  tracepath -n -m 5 "$IP" 2>/dev/null | sed 's/^/    /'
else
  info "未安装 traceroute，用 ping 代替"
  ping -c 2 -W 2 "$IP" 2>&1 | tail -3 | sed 's/^/    /'
fi
if ping -c 2 -W 2 "$IP" >/dev/null 2>&1; then
  ok "ICMP 可达"
else
  info "ICMP 不通 —— 不代表服务不通，很多云主机禁 ping，继续看端口"
fi

# ---------- 3. 端口 ----------
step 3 "TCP 端口 $PORT"
if command -v nc >/dev/null; then
  if nc -z -w 3 "$IP" "$PORT" 2>/dev/null; then
    ok "端口开放"
  else
    bad "端口不通"
    info "三种可能：① 服务没启动 ② 服务只听 127.0.0.1 ③ 防火墙/安全组挡了"
    info "在本机执行：ss -lntp | grep :$PORT   看监听地址是 0.0.0.0 还是 127.0.0.1"
    exit 2
  fi
else
  if timeout 3 bash -c "</dev/tcp/$IP/$PORT" 2>/dev/null; then
    ok "端口开放（bash /dev/tcp 探测）"
  else
    bad "端口不通"; exit 2
  fi
fi

# ---------- 4. 应用层 ----------
step 4 "应用层响应"
if [[ "$PORT" == "443" || "$PORT" == "8443" ]]; then
  info "HTTPS 握手信息："
  echo | timeout 8 openssl s_client -connect "$IP:$PORT" -servername "$HOST" 2>/dev/null \
    | openssl x509 -noout -subject -issuer -dates 2>/dev/null | sed 's/^/    /' || info "证书读取失败"
  code=$(curl -sS -o /dev/null -w '%{http_code} %{time_total}s' --max-time 8 "https://$HOST:$PORT/" 2>/dev/null)
  info "HTTP 状态与耗时：$code"
else
  code=$(curl -sS -o /dev/null -w '%{http_code} %{time_total}s' --max-time 8 "http://$HOST:$PORT/" 2>/dev/null)
  info "HTTP 状态与耗时：$code"
fi

printf '\n%s结论模板（直接抄给同事）：%s\n' "$BOLD" "$NC"
printf '  从 $(hostname) 访问 %s:%s —— DNS %s，TCP %s，HTTP %s\n\n' \
  "$HOST" "$PORT" "正常($IP)" "正常" "${code%% *}"
