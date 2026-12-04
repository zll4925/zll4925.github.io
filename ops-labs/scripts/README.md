# scripts · 日常运维脚本

四个脚本，对应运维值班最常做的四件事。**每个都按"能直接改改就用"的标准写。**

| 脚本 | 用途 | 危险等级 |
|---|---|---|
| `healthcheck.sh` | 批量检查 URL 可用性 | 只读 |
| `backup-mysql.sh` | MySQL 全量备份 + 校验 + 保留策略 | 只读（写备份文件） |
| `log-clean.sh` | 清理旧日志 | **默认 dry-run**，加 `--yes` 才删 |
| `deploy.sh` | 发布 + 健康检查 + 失败自动回滚 | 会重建容器 |

---

## 1. healthcheck.sh

```bash
bash scripts/healthcheck.sh https://www.baidu.com https://api.example.com/healthz

# 从文件读（一行一个，# 开头是注释）
bash scripts/healthcheck.sh -f urls.txt
```

输出示例：

```
URL                                            状态    耗时      备注
------------------------------------------------------------------------
https://www.baidu.com                          OK      0.083s
https://api.example.com/healthz                FAIL    —s        连接失败/DNS/超时
```

**看点**：失败会重试 2 次（避免偶发抖动误报），超过 1 秒会标"响应偏慢"。

---

## 2. backup-mysql.sh

```bash
export DB_PASS='xxx'          # 不要写进脚本
export BACKUP_DIR=/data/backup
bash scripts/backup-mysql.sh
```

它做了 5 件大多数备份脚本漏掉的事：

1. **备份前先连一次** —— 避免"备份出一个空文件还以为成功"
2. **记录 binlog 位置** —— 做时间点恢复（PITR）必须靠它
3. **`--single-transaction`** —— InnoDB 不锁表
4. **`--routines --triggers --events`** —— 这三个对象默认不备份
5. **备份后校验** —— 检查 gzip 完整性 + 是否有 `Dump completed` + 表数量

> 最后一段注释里给了"恢复演练"的命令。**没恢复过的备份不算备份。**

---

## 3. log-clean.sh

```bash
# 先看会删什么（默认 dry-run）
bash scripts/log-clean.sh /var/log 7

# 确认后真删
bash scripts/log-clean.sh /var/log 7 --yes
```

安全设计（写删除脚本必须遵守）：

- 默认 dry-run，**必须显式 `--yes`** 才真删
- 只删 `*.log` / `*.gz` / `*.old` / `*.bak`，不碰目录
- 用 `lsof` 跳过正在写入的文件
- 不递归删目录本身（`rm -rf` 一律不用）

---

## 4. deploy.sh

```bash
cd /opt/myapp
bash scripts/deploy.sh v2
```

流程：**记录当前版本 → 检查现状 → 备份配置 → 拉镜像 → 重建 → 健康检查 → 失败自动回滚**

这是所有 CI/CD 系统的核心逻辑。看懂这 120 行，你就懂了"发布"到底在做什么 ——
GitLab CI、Argo Rollouts、Spinnaker 做的事情本质上都一样，只是加了编排和界面。

关键设计：

- 上一版 tag 存在 `.last_good_tag` 里，**回滚不靠人记**
- 健康检查失败**自动回滚**，不需要人工介入
- 回滚后仍不健康会明确提示"问题可能不在版本上"

---

## 写脚本的三条纪律

1. **`set -euo pipefail`** 放在第二行。
   `-e` 出错即停、`-u` 未定义变量报错、`pipefail` 管道中任一环失败就算失败。
   不加这三条，脚本会在出错后继续往下跑，把问题放大。

2. **删除类操作默认 dry-run**。
   加 `--yes` 才真删。这条规则救过无数人的生产环境。

3. **每个脚本都要能重复执行**。
   跑第二次不应该产生新的副作用。做不到就说明状态管理有问题。
