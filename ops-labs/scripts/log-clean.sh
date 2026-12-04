#!/usr/bin/env bash
# ============================================================
# 日志清理 —— 默认只报告，不删除
#
# 用法：
#   bash scripts/log-clean.sh /var/log 7           # 只看看会删什么
#   bash scripts/log-clean.sh /var/log 7 --yes     # 真的删
#
# 安全设计：
#   1. 默认 dry-run，必须显式加 --yes
#   2. 只删匹配 *.log / *.gz / *.old / *.1 的文件
#   3. 绝不递归删除目录本身
#   4. 跳过正在被写入的文件（用 lsof 检查）
# ============================================================
set -uo pipefail

TARGET="${1:-/var/log}"
DAYS="${2:-7}"
CONFIRM="${3:-}"

RED=$'\033[31m'; GRN=$'\033[32m'; YEL=$'\033[33m'; DIM=$'\033[2m'; NC=$'\033[0m'

[[ ! -d "$TARGET" ]] && { echo "目录不存在：$TARGET"; exit 1; }
[[ ! "$DAYS" =~ ^[0-9]+$ ]] && { echo "天数必须是数字"; exit 1; }

DRY=1
[[ "$CONFIRM" == "--yes" ]] && DRY=0

echo "=============================================="
echo " 目标目录：$TARGET"
echo " 保留天数：$DAYS 天"
echo " 模式    ：$([ $DRY -eq 1 ] && echo '仅报告（dry-run）' || echo '真实删除')"
echo "=============================================="

total_kb=0; count=0; skipped=0

echo -e "\n${DIM}匹配规则：*.log *.log.1 *.gz *.old *.bak，且最后修改时间超过 $DAYS 天${NC}\n"

while IFS= read -r -d '' f; do
  # 跳过正在被写入的文件
  if command -v lsof >/dev/null && lsof "$f" >/dev/null 2>&1; then
    skipped=$((skipped+1))
    continue
  fi
  size_kb=$(du -k "$f" 2>/dev/null | cut -f1)
  size_kb=${size_kb:-0}
  total_kb=$((total_kb + size_kb))
  count=$((count+1))
  printf '  %8s KB  %s\n' "$size_kb" "$f"
  if [[ $DRY -eq 0 ]]; then
    rm -f -- "$f"
  fi
done < <(find "$TARGET" -type f \
           \( -name '*.log' -o -name '*.log.[0-9]*' -o -name '*.gz' \
              -o -name '*.old' -o -name '*.bak' \) \
           -mtime +"$DAYS" -print0 2>/dev/null)

echo ""
printf '共 %d 个文件，合计 %.1f MB' "$count" "$(awk -v k="$total_kb" 'BEGIN{print k/1024}')"
[[ $skipped -gt 0 ]] && printf '，跳过 %d 个正在写入的文件' "$skipped"
echo ""

if [[ $DRY -eq 1 && $count -gt 0 ]]; then
  printf '\n%s这是 dry-run，什么都没删。确认无误后加 --yes：%s\n' "$YEL" "$NC"
  printf '  bash %s %s %s --yes\n' "$0" "$TARGET" "$DAYS"
elif [[ $DRY -eq 0 ]]; then
  printf '%s已删除。%s\n' "$GRN" "$NC"
fi

# ---------- 顺带提醒 ----------
echo ""
echo "别忘了这两个更大的空间占用："
if command -v journalctl >/dev/null; then
  echo "  journal: $(journalctl --disk-usage 2>/dev/null | grep -o '[0-9.]*[GM]')"
  echo "    清理: sudo journalctl --vacuum-size=500M"
fi
if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
  echo "  docker : $(docker system df --format '{{.Type}}: {{.Size}}' 2>/dev/null | tr '\n' ' ')"
  echo "    清理: docker image prune -a --filter 'until=168h'"
fi
