#!/usr/bin/env bash
# ============================================================
# 一键巡检：30 秒看清一台机器的健康状况
# 用法：bash 01-linux/check.sh
# 对应章节：第 1 章 Linux、第 30 章 性能分析
# ============================================================
set -uo pipefail
BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; YEL=$'\033[33m'; GRN=$'\033[32m'; NC=$'\033[0m'

h() { printf '\n%s── %s %s\n' "$BOLD" "$1" "$NC"; }
note() { printf '%s   %s%s\n' "$DIM" "$1" "$NC"; }

h "1. 身份与运行时长"
printf '  主机 %s ｜ 内核 %s ｜ 已运行 %s\n' \
  "$(hostname)" "$(uname -r)" "$(uptime -p 2>/dev/null || uptime | sed 's/.*up //;s/,.*//')"
note "重启过？先怀疑是不是刚被人动过"

h "2. 负载（load average）"
read -r l1 l5 l15 _ < <(awk '{print $1,$2,$3}' /proc/loadavg)
cpus=$(nproc)
printf '  1min=%s  5min=%s  15min=%s   CPU 核数=%s\n' "$l1" "$l5" "$l15" "$cpus"
awk -v l="$l1" -v c="$cpus" 'BEGIN{
  r=l/c;
  if (r>1.5)      printf "  \033[31m严重：每核负载 %.2f，远超 1.0\033[0m\n", r;
  else if (r>0.8) printf "  \033[33m偏高：每核负载 %.2f\033[0m\n", r;
  else            printf "  \033[32m正常：每核负载 %.2f\033[0m\n", r;
}'
note "1min 高、15min 低 = 突发流量；三个都高 = 长期扛不住；load 高但 CPU 闲 = IO 或锁"

h "3. CPU"
cpu_line=$(grep '^cpu ' /proc/stat)
read -r _ u n s i w irq si st _ <<<"$cpu_line"
tot=$((u+n+s+i+w+irq+si+st)); [[ $tot -eq 0 ]] && tot=1
printf '  user=%.1f%% sys=%.1f%% iowait=%.1f%% steal=%.1f%% idle=%.1f%%\n' \
  "$(echo "$u*100/$tot"|bc -l)" "$(echo "$s*100/$tot"|bc -l)" \
  "$(echo "$w*100/$tot"|bc -l)" "$(echo "$st*100/$tot"|bc -l)" "$(echo "$i*100/$tot"|bc -l)"
note "sys 高=系统调用多/上下文切换；iowait 高=磁盘慢；steal 高=虚拟机被宿主机抢资源"

h "4. 内存"
free -h | sed 's/^/  /'
avail=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
swaptot=$(awk '/SwapTotal/{print int($2/1024)}' /proc/meminfo)
swapused=$(awk '/SwapTotal/{t=$2}/SwapFree/{f=$2}END{print int((t-f)/1024)}' /proc/meminfo)
printf '  可用 %s MB ｜ Swap 已用 %s / %s MB\n' "$avail" "$swapused" "$swaptot"
[[ "$avail" -lt 300 ]] && printf '  %s可用内存 < 300MB，OOM 风险高%s\n' "$RED" "$NC"
[[ "$swapused" -gt 100 ]] && printf '  %sSwap 在用，性能会明显下降%s\n' "$YEL" "$NC"
note "看 MemAvailable，不要看 free（free 会把 cache 算成已用）"

h "5. 磁盘"
df -hT -x tmpfs -x devtmpfs -x overlay 2>/dev/null | sed 's/^/  /' | head -12
df -h --output=pcent,target 2>/dev/null | tail -n +2 | while read -r p m; do
  n=${p%\%}
  if [[ "$n" -ge 90 ]]; then printf '  %s%s 使用率 %s，必须处理%s\n' "$RED" "$m" "$p" "$NC"
  elif [[ "$n" -ge 80 ]]; then printf '  %s%s 使用率 %s，注意%s\n' "$YEL" "$m" "$p" "$NC"; fi
done
note "inode 也会满：df -i。小文件多的日志目录最容易踩"

h "6. 占用资源最多的 5 个进程"
printf '  %-8s %-6s %-6s %-6s %s\n' PID %CPU %MEM RSS CMD
ps -eo pid,pcpu,pmem,rss,comm --sort=-pcpu | head -6 | tail -5 \
  | awk '{printf "  %-8s %-6s %-6s %-6s %s\n", $1,$2,$3,$4,$5}'

h "7. 端口监听"
if command -v ss >/dev/null; then
  ss -lntup 2>/dev/null | awk 'NR==1{print "  "$0} NR>1{printf "  %-6s %-22s %-22s %s\n",$1,$5,$6,$7}' | head -14
else
  netstat -lntup 2>/dev/null | head -14 | sed 's/^/  /'
fi
note "0.0.0.0 才是对外监听；127.0.0.1 只有本机能连（最常见的"为什么外部访问不了"）"

h "8. 最近登录与失败尝试"
last -n 3 2>/dev/null | sed 's/^/  /'
failed=$(grep -c 'Failed password' /var/log/auth.log 2>/dev/null || echo 0)
printf '  失败密码尝试：%s 次\n' "$failed"
[[ "$failed" -gt 50 ]] && printf '  %s失败次数偏高，检查是否在被暴力破解%s\n' "$RED" "$NC"

h "9. 系统日志里的错误（最近 50 条中的 ERROR/CRIT）"
journalctl -p err -n 8 --no-pager 2>/dev/null | sed 's/^/  /' || echo "  无法读取 journal"

printf '\n%s巡检结束。任何一项标红，就先处理它，别急着看下一项。%s\n\n' "$BOLD" "$NC"
