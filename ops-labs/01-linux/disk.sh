#!/usr/bin/env bash
# ============================================================
# 磁盘去哪了：按"谁在占、占在哪、能不能删"三步找
# 用法：bash 01-linux/disk.sh [目录]      默认 /
# ============================================================
set -uo pipefail
ROOT="${1:-/}"
BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; YEL=$'\033[33m'; NC=$'\033[0m'

h() { printf '\n%s── %s%s\n' "$BOLD" "$1" "$NC"; }

h "1. 各分区使用率"
df -hT -x tmpfs -x devtmpfs 2>/dev/null | sed 's/^/  /'

h "2. inode 使用率（小文件太多会先满这个）"
df -i -x tmpfs -x devtmpfs 2>/dev/null | awk 'NR==1 || $5+0>20 {print "  "$0}'

h "3. 已删除但没释放的文件（df 显示满、du 却对不上，就是它）"
if command -v lsof >/dev/null; then
  found=$(lsof +L1 2>/dev/null | awk 'NR==1 || $NF ~ /deleted/ {print}' | head -12)
  if [[ -n "$found" ]]; then
    echo "$found" | sed 's/^/  /'
    printf '  %s处理方式：重启对应进程，或 > /proc/<pid>/fd/<n> 清空%s\n' "$YEL" "$NC"
  else
    echo "  没有发现"
  fi
else
  echo "  需要 lsof：apt install lsof"
fi

h "4. $ROOT 下最大的 15 个目录"
du -xhd2 "$ROOT" 2>/dev/null | sort -rh | head -15 | sed 's/^/  /'
printf '  %s注：-x 表示不跨文件系统，避免把挂载的 /data 算进 /%s\n' "$DIM" "$NC"

h "5. 最大的 15 个文件"
find "$ROOT" -xdev -type f -size +100M -printf '%s\t%p\n' 2>/dev/null \
  | sort -rn | head -15 \
  | awk -F'\t' '{printf "  %8.1f MB  %s\n", $1/1048576, $2}'
printf '  %s小于 100MB 的文件不会出现在这里%s\n' "$DIM" "$NC"

h "6. 日志目录排行（最常见的元凶）"
for d in /var/log /var/lib/docker /var/lib/containerd /tmp; do
  [[ -d "$d" ]] && printf '  %8s  %s\n' "$(du -sh "$d" 2>/dev/null | cut -f1)" "$d"
done

h "7. journal 日志占用"
if command -v journalctl >/dev/null; then
  journalctl --disk-usage 2>/dev/null | sed 's/^/  /'
  printf '  %s清理到 500M：journalctl --vacuum-size=500M%s\n' "$DIM" "$NC"
fi

h "8. Docker 占用（如果装了）"
if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
  docker system df 2>/dev/null | sed 's/^/  /'
  printf '  %s清理：docker system prune -af --volumes（会删未使用的镜像和卷，先确认）%s\n' "$YEL" "$NC"
fi

printf '\n%s结论：先删"能重新生成的"（日志、缓存、旧镜像），再删"能搬走的"（归档到对象存储），最后才考虑扩容。%s\n\n' "$BOLD" "$NC"
