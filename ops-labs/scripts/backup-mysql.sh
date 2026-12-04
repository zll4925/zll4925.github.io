#!/usr/bin/env bash
# ============================================================
# MySQL 备份：全量 + 压缩 + 校验 + 保留策略
# 核心原则：没验证过能恢复的备份，等于没有备份
#
# 用法：
#   bash scripts/backup-mysql.sh
#   BACKUP_DIR=/data/backup RETENTION_DAYS=14 bash scripts/backup-mysql.sh
# ============================================================
set -euo pipefail

# ---------- 配置（用环境变量覆盖，不要把密码写进脚本） ----------
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-3306}"
DB_USER="${DB_USER:-backup}"
DB_PASS="${DB_PASS:-}"
DB_NAME="${DB_NAME:-demo}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/mysql}"
RETENTION_DAYS="${RETENTION_DAYS:-7}"

TS=$(date +%Y%m%d-%H%M%S)
FILE="$BACKUP_DIR/${DB_NAME}-${TS}.sql.gz"
LOG="$BACKUP_DIR/backup.log"

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"; }
die() { log "错误：$*"; exit 1; }

mkdir -p "$BACKUP_DIR"
[[ -z "$DB_PASS" ]] && die "DB_PASS 未设置。用 MYSQL_PWD 或 --defaults-extra-file 传密码，不要硬编码"

# ---------- 1. 备份前检查 ----------
log "=== 开始备份 $DB_NAME ==="
command -v mysqldump >/dev/null || die "找不到 mysqldump"

# 先确认能连上，避免备份出一个空文件还以为成功
if ! mysql -h"$DB_HOST" -P"$DB_PORT" -u"$DB_USER" -p"$DB_PASS" \
     -e "SELECT 1" >/dev/null 2>&1; then
  die "无法连接数据库 $DB_HOST:$DB_PORT"
fi

# 记录 binlog 位置 —— 做时间点恢复（PITR）必须靠它
BINLOG_INFO=$(mysql -h"$DB_HOST" -P"$DB_PORT" -u"$DB_USER" -p"$DB_PASS" \
  -e "SHOW MASTER STATUS\G" 2>/dev/null | grep -E "File|Position" || echo "（未开启 binlog）")
log "binlog 位置：$(echo "$BINLOG_INFO" | tr '\n' ' ')"

# ---------- 2. 备份 ----------
log "写入 $FILE"
# --single-transaction：InnoDB 一致性快照，不锁表
# --quick：逐行读取，不把整表塞进内存
# --routines --triggers --events：这些对象默认不备份，必须显式加
if mysqldump \
    -h"$DB_HOST" -P"$DB_PORT" -u"$DB_USER" -p"$DB_PASS" \
    --single-transaction --quick --lock-tables=false \
    --routines --triggers --events \
    --set-gtid-purged=OFF \
    --databases "$DB_NAME" 2>>"$LOG" | gzip -9 > "$FILE"; then
  log "备份完成，大小 $(du -h "$FILE" | cut -f1)"
else
  rm -f "$FILE"
  die "mysqldump 失败，已删除不完整文件"
fi

# ---------- 3. 校验（最重要的一步） ----------
log "校验备份完整性"
if ! gzip -t "$FILE" 2>/dev/null; then
  die "压缩包损坏"
fi
# 检查末尾是否有 mysqldump 的结束标记
if ! zcat "$FILE" | tail -5 | grep -q "Dump completed"; then
  die "备份文件缺少结束标记，可能被截断"
fi
# 检查是否真的包含表结构
tables=$(zcat "$FILE" | grep -c "^CREATE TABLE" || true)
log "校验通过，包含 $tables 张表"
[[ "$tables" -eq 0 ]] && die "备份里没有任何表，检查 --databases 参数"

# ---------- 4. 清理旧备份 ----------
log "清理 $RETENTION_DAYS 天前的备份"
deleted=$(find "$BACKUP_DIR" -name "${DB_NAME}-*.sql.gz" -mtime +"$RETENTION_DAYS" -print -delete | wc -l)
log "删除 $deleted 个旧文件"

# 磁盘水位提醒
usage=$(df --output=pcent "$BACKUP_DIR" 2>/dev/null | tail -1 | tr -dc '0-9')
[[ -n "$usage" && "$usage" -gt 85 ]] && log "警告：备份分区已用 ${usage}%"

log "=== 完成 ==="

# ---------- 恢复演练（建议每周跑一次） ----------
# 真正验证备份的方式是"恢复到一个临时库，对比行数"：
#
#   zcat $FILE | mysql -u root -p -e "CREATE DATABASE demo_verify"
#   zcat $FILE | sed 's/`demo`/`demo_verify`/g' | mysql -u root -p demo_verify
#   mysql -u root -p -e "SELECT COUNT(*) FROM demo_verify.items"
#
# 只在备份目录里躺着、从没恢复过的文件，不叫备份。
