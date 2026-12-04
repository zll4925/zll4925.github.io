<!-- part: 第七部分 · 收尾：速查与实战 -->
# 第 27 章　速查表

## 27.1 指标换算

```text
可用性 → 每年停机
  99%       3.65 天
  99.9%     8.76 小时
  99.95%    4.38 小时
  99.99%    52.6 分钟
  99.999%   5.26 分钟

串联：A × B × C
并联：1 − (1−A)(1−B)（前提：故障独立）
```

## 27.2 RTO / RPO 分段

| RTO 组成 | 典型值 | 压缩手段 |
|---|---|---|
| 发现 | 1～20 分钟 | 合成探测、燃烧率告警 |
| 确认 | 5～30 分钟 | 预设"免确认"条件 |
| 决策 | 1～60 分钟 | **预授权** |
| 执行 | 5～60 分钟 | 自动化脚本 |
| 验证 | 5～15 分钟 | 冒烟自动化 |

| RPO 组成 | 控制点 |
|---|---|
| 提交 → 本地落盘 | `sync_binlog=1`、`innodb_flush_log_at_trx_commit=1` |
| 主 → 从 | 半同步 / 同步复制 |
| 从 → 备份 | binlog 连续归档 |
| 本地 → 异地 | 复制链路 |

## 27.3 备份四要素

```text
3-2-1-1-0
  3 份副本
  2 种介质
  1 份异地
  1 份离线/不可变（WORM）
  0 错误（恢复验证通过）
```

## 27.4 备份类型对照

| | 全量 | 增量 | 差异 |
|---|---|---|---|
| 备份耗时 | 长 | 短 | 中 |
| 恢复依赖 | 1 份 | 全量+N | 全量+1 |
| 存储 | 大 | 小 | 中 |
| 风险 | 低 | 依赖链断裂 | 中 |

## 27.5 复制模式

| 模式 | RPO | 写延迟 | 适用距离 |
|---|---|---|---|
| 同步 | 0 | +1 RTT | 同城（< 5ms） |
| 半同步 | ≈0 | +1 RTT | 同城 |
| 异步 | 秒级 | 0 | 跨城、跨国 |

## 27.6 复制延迟三段

```text
主库 → ① 发送 → 网络 → ② 传输 → 从库IO → ③ 重放 → 可见

① 慢：主库磁盘/大事务
② 慢：带宽不足
③ 慢：并行度低、无主键表、锁等待
```

## 27.7 脑裂防护

| 手段 | 说明 |
|---|---|
| 三节点 / 奇数节点 | 形成多数派 |
| STONITH | 强制关机旧主 |
| 多数派提交 | etcd / MGR / Patroni |
| 切换顺序 | **先隔离旧主，再提升新主** |

## 27.8 切换 checklist

```text
□ DNS TTL 已提前调至 60（提前 24h）
□ 目标侧容量可承接 N% 流量
□ 依赖白名单/证书/密钥已就绪
□ 长连接处理方案（重启 or 缩短寿命）
□ 定时任务、内部调用、回调已覆盖
□ 观察 10 分钟 + 明确判据
□ 旧侧保留只读，24h 内可回切
```

## 27.9 演练频率

| 类型 | 频率 | 产出 |
|---|---|---|
| 桌面推演 | 每月 | 流程问题清单 |
| 单点验证 | 每季度 | 技术验证记录 |
| 备份恢复测试 | 每月（自动） | 恢复时长、校验结果 |
| 全链路演练 | 每半年 | RTO 实测值 |
| 生产演练 | 每年 | 真实 RTO / 改进项 |

## 27.10 灾备能力阶梯

```text
L0 只有本机
L1 本地备份
L2 异地备份（冷）
L3 温备（Pilot Light）
L4 热备（Warm Standby）
L5 双活 / 多活（单元化）
```

## 27.11 常用命令

```bash
# ---- MySQL binlog 定位误操作位点 ----
mysqlbinlog --base64-output=DECODE-ROWS -v \
  --start-datetime="2026-12-03 14:20:00" \
  --stop-datetime="2026-12-03 14:25:00" \
  /backup/binlog/mysql-bin.000042 | grep -B5 -A20 "UPDATE"

# ---- 恢复到临时实例到指定位置 ----
mysqlbinlog --start-position=987654321 --stop-position=1234567 \
  /backup/binlog/mysql-bin.000041 mysql-bin.000042 \
  | mysql -h 127.0.0.1 -P 3307 -u root -p

# ---- 查看复制状态三段的进度 ----
mysql -e "SHOW REPLICA STATUS\G" | grep -E "Source_Log|Relay_Log|Seconds_Behind|Running"

# ---- 找出没有主键的表（MGR 前提）----
mysql -e "SELECT t.table_schema, t.table_name FROM information_schema.tables t
LEFT JOIN information_schema.table_constraints c
 ON c.table_schema=t.table_schema AND c.table_name=t.table_name
 AND c.constraint_type='PRIMARY KEY'
WHERE t.table_type='BASE TABLE' AND c.constraint_name IS NULL
AND t.table_schema NOT IN ('mysql','sys','information_schema','performance_schema');"

# ---- 备份限速 ----
systemd-run --scope -p IOReadBandwidthMax="/dev/sdb 100M" xtrabackup --backup --target-dir=/backup
mysqldump --single-transaction db | pv -L 50m | gzip > /backup/db.sql.gz

# ---- 校验和清单 ----
find /backup/2026-12-01 -type f -exec sha256sum {} + > /backup/2026-12-01.sha256
sha256sum -c /backup/2026-12-01.sha256 --status && echo OK

# ---- 备份心跳（独立探针采集）----
date +%s > /var/lib/backup-heartbeat
```

## 27.12 一次切换的命令行骨架

```bash
#!/bin/bash
set -euo pipefail        # 任何异常立即中止

echo "[$(date +%T)] 1. 检查磁盘与复制状态"
mysql -h $OLD_MASTER -e "SHOW REPLICA STATUS\G" | grep -E "Running|Seconds_Behind"

echo "[$(date +%T)] 2. 隔离旧主"
mysql -h $OLD_MASTER -e "SET GLOBAL super_read_only=ON;" || ipmitool -H $BMC power off

echo "[$(date +%T)] 3. 提升新主"
mysql -h $NEW_MASTER -e "STOP REPLICA; RESET REPLICA ALL; SET GLOBAL super_read_only=OFF;"

echo "[$(date +%T)] 4. 其他从库改指向"
for s in $SLAVES; do
  mysql -h $s -e "STOP REPLICA; CHANGE REPLICATION SOURCE TO SOURCE_HOST='$NEW_MASTER'; START REPLICA;"
done

echo "[$(date +%T)] 5. 验证"
curl -sf https://api.example.com/healthz || { echo "健康检查失败"; exit 1; }

echo "[$(date +%T)] 切换完成"
```

## 27.13 容量与时间估算

```text
恢复时间 ≈ 数据量 / 恢复带宽 + 导入时间
  HDD 顺序读 ≈ 150 MB/s
  SSD ≈ 500 MB/s
  千兆网 ≈ 100 MB/s（有效 80）

1TB 数据经千兆网恢复 ≈ 3.6 小时（仅传输）
```

## 27.14 关键问题自查

| 问题 | 答不出来说明 |
|---|---|
| 最远能恢复到哪一秒？ | 没看 binlog 保留期 |
| 全量恢复要多久？ | 从没测过 |
| 谁有权宣布切换？ | 预案没写授权 |
| 上一个演练是什么时候？ | 没演练过 |
| 单机房能扛全量流量吗？ | 双活是伪的 |
| 备份能被删除吗？ | 缺 WORM |
