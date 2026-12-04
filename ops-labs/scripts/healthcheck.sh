#!/usr/bin/env bash
# ============================================================
# 批量健康检查：给一组 URL，输出谁挂了、挂在哪一步
# 用法：
#   bash scripts/healthcheck.sh https://a.com/healthz https://b.com/api/ping
#   bash scripts/healthcheck.sh -f urls.txt
# ============================================================
set -uo pipefail

RED=$'\033[31m'; GRN=$'\033[32m'; YEL=$'\033[33m'; DIM=$'\033[2m'; NC=$'\033[0m'
TIMEOUT=5
RETRIES=2

urls=()
if [[ "${1:-}" == "-f" && -n "${2:-}" ]]; then
  while IFS= read -r line; do
    [[ -z "$line" || "$line" =~ ^# ]] && continue
    urls+=("$line")
  done < "$2"
else
  urls=("$@")
fi

if [[ ${#urls[@]} -eq 0 ]]; then
  echo "用法：$0 <url1> [url2 ...]  或  $0 -f urls.txt"
  exit 1
fi

fail=0
printf '%-46s %-7s %-9s %s\n' "URL" "状态" "耗时" "备注"
printf '%s\n' "------------------------------------------------------------------------"

for u in "${urls[@]}"; do
  code="000"; total=""; note=""
  for ((i=0; i<=RETRIES; i++)); do
    out=$(curl -sS -o /dev/null \
          -w '%{http_code} %{time_total} %{time_connect} %{time_starttransfer}' \
          --max-time "$TIMEOUT" "$u" 2>/dev/null) || true
    code=$(awk '{print $1}' <<<"$out")
    total=$(awk '{print $2}' <<<"$out")
    [[ "$code" =~ ^2 ]] && break
    sleep 1
  done

  if [[ "$code" =~ ^2 ]]; then
    color=$GRN; status="OK"
  elif [[ "$code" =~ ^3 ]]; then
    color=$YEL; status="3xx"; note="重定向，检查是否预期"
  elif [[ "$code" == "000" ]]; then
    color=$RED; status="FAIL"; note="连接失败/DNS/超时"
    fail=$((fail+1))
  else
    color=$RED; status="$code"; note="服务端或网关异常"
    fail=$((fail+1))
  fi

  # 慢请求提示：超过 1 秒标黄
  if [[ -n "$total" ]] && awk -v t="$total" 'BEGIN{exit !(t>1)}'; then
    note="${note:+$note；}响应偏慢"
  fi

  printf '%s%-46s %-7s %-9s%s %s\n' "$color" "$u" "$status" "${total:-—}s" "$NC" "$DIM$note$NC"
done

printf '%s\n' "------------------------------------------------------------------------"
if [[ $fail -eq 0 ]]; then
  printf '%s全部正常（%d 个）%s\n' "$GRN" "${#urls[@]}" "$NC"
else
  printf '%s%d / %d 个异常%s\n' "$RED" "$fail" "${#urls[@]}" "$NC"
fi
exit $(( fail > 0 ? 1 : 0 ))
