#!/usr/bin/env bash
# ============================================================
# 简易发布脚本：备份 → 更新 → 健康检查 → 失败自动回滚
# 这是所有 CI/CD 系统的核心逻辑，看懂它就懂了"发布"到底在做什么
#
# 用法：
#   bash scripts/deploy.sh <新版本镜像tag>
#   APP_DIR=/opt/myapp HEALTH_URL=http://127.0.0.1:8000/healthz bash scripts/deploy.sh v2
# ============================================================
set -euo pipefail

NEW_TAG="${1:-}"
[[ -z "$NEW_TAG" ]] && { echo "用法：$0 <新版本tag>"; exit 1; }

# ---------- 配置 ----------
APP_NAME="${APP_NAME:-demo-api}"
APP_DIR="${APP_DIR:-/opt/$APP_NAME}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/healthz}"
HEALTH_RETRIES="${HEALTH_RETRIES:-20}"
STATE_FILE="$APP_DIR/.last_good_tag"

RED=$'\033[31m'; GRN=$'\033[32m'; YEL=$'\033[33m'; BOLD=$'\033[1m'; NC=$'\033[0m'
step() { printf '\n%s▶ %s%s\n' "$BOLD" "$1" "$NC"; }
ok()   { printf '  %s✓%s %s\n' "$GRN" "$NC" "$1"; }
bad()  { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; }

cd "$APP_DIR" || { echo "目录不存在：$APP_DIR"; exit 1; }

# ---------- 0. 记录当前版本（回滚用） ----------
PREV_TAG=""
[[ -f "$STATE_FILE" ]] && PREV_TAG=$(cat "$STATE_FILE")
step "当前版本：${PREV_TAG:-未知}  →  目标版本：$NEW_TAG"

# ---------- 1. 更新前检查 ----------
step "更新前检查"
docker compose ps --format '{{.Name}}\t{{.Status}}' | sed 's/^/    /'
if ! curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
  bad "当前服务已经不健康，先修好再发布"
  read -r -p "  仍然继续？(y/N) " ans
  [[ "$ans" != "y" ]] && exit 1
else
  ok "当前服务健康"
fi

# ---------- 2. 备份配置 ----------
step "备份当前配置"
BACKUP=".backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
cp "$COMPOSE_FILE" "$BACKUP/" 2>/dev/null || true
ok "已备份到 $BACKUP/"

# ---------- 3. 更新镜像 ----------
step "拉取并切换镜像"
export IMAGE_TAG="$NEW_TAG"
if ! docker compose pull 2>&1 | tail -3 | sed 's/^/    /'; then
  bad "拉取镜像失败"
  exit 1
fi
docker compose up -d --remove-orphans 2>&1 | tail -5 | sed 's/^/    /'
ok "容器已重建"

# ---------- 4. 健康检查（决定成败的一步） ----------
step "健康检查（最多等 $((HEALTH_RETRIES * 2)) 秒）"
healthy=0
for i in $(seq 1 "$HEALTH_RETRIES"); do
  if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1; then
    healthy=1; break
  fi
  printf '    第 %d 次未通过，2 秒后重试\n' "$i"
  sleep 2
done

if [[ $healthy -eq 1 ]]; then
  ok "服务健康"
  echo "$NEW_TAG" > "$STATE_FILE"
  step "发布成功"
  docker compose ps --format '    {{.Name}}\t{{.Status}}'
  printf '\n%s新版本 %s 已上线。回滚命令：bash %s %s%s\n' "$GRN" "$NEW_TAG" "$0" "${PREV_TAG:-<旧tag>}" "$NC"
  exit 0
fi

# ---------- 5. 自动回滚 ----------
bad "健康检查失败，开始回滚"
if [[ -z "$PREV_TAG" ]]; then
  bad "没有记录上一个版本，无法自动回滚，请手动处理"
  docker compose logs --tail=50 | sed 's/^/    /'
  exit 1
fi

step "回滚到 $PREV_TAG"
export IMAGE_TAG="$PREV_TAG"
docker compose up -d --remove-orphans 2>&1 | tail -3 | sed 's/^/    /'
sleep 5

if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
  ok "已回滚到 $PREV_TAG，服务恢复"
else
  bad "回滚后仍不健康 —— 问题可能不在版本上（配置/依赖/数据库）"
  docker compose logs --tail=80 | sed 's/^/    /'
fi
exit 1
