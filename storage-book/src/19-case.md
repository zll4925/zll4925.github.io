# 第 19 章　一次真实的存储事故复盘

> 前面 18 章讲的是零件。这一章把它们装成一台机器跑一遍。
> 案例取自一个典型的中型业务系统：自建机房 + 阿里云混合，200 多台服务器，MySQL 主库 2.4TB，日订单 30 万。

## 19.1 事故发生的那 47 分钟

### 时间线

| 时间 | 发生了什么 |
|---|---|
| 21:03 | 值班收到告警：`node_filesystem_avail_bytes` 使用率 **91%** |
| 21:06 | 值班登录，`df -h` 看到 `/data` 2.4T 用了 2.19T，还有 210G |
| 21:08 | 判断“还有 200 多 G，先看看是什么在长”，开始 `du -sh /data/*` |
| 21:14 | `du` 卡在 `/data/mysql` 半天不动——**冷数据在拖慢扫描** |
| 21:19 | 改看 `du -sh --max-depth=1`，发现 `/data/mysql` 8.2T？——**不对，磁盘才 2.4T** |
| 21:22 | 意识到看错了目录（那是挂载点上的旧符号链接），换目录继续 |
| 21:27 | 定位：`/data/logs/app/` 单日 380G，`app.log` 已 62G |
| 21:29 | 决定直接删 `app.log`，`rm -f app.log` |
| 21:30 | `df -h` **没变**，还是 91% |
| 21:33 | 想起“删除未释放”，`lsof | grep deleted`，发现是 8 个 java 进程持有句柄 |
| 21:35 | 不敢重启业务，尝试 `> /proc/PID/fd/N` 截断 |
| 21:38 | 部分进程截断成功，`df` 降到 84% |
| 21:44 | 两个进程截断后日志错位，开始疯狂刷 ERROR |
| 21:47 | 应用线程池被打满，订单接口超时，**业务开始受影响** |
| 21:50 | 决定滚动重启应用，逐台重启 |

**事故的荒诞之处**：容量告警从 21:03 到 21:50，业务真正受影响是从 21:47 开始的。**前 44 分钟全在处理，最后 3 分钟才出事，而 3 分钟的起因是处理方式选错了。**

## 19.2 五个错误决策，每一个都很“合理”

### 错误一：先看 du，不看增长速率

21:06 看到 91%，值班的第一反应是“找出谁占的”。但真正该问的是：

```
剩 210G，按当前增长速度还能撑多久？
```

这一句话决定了后面所有动作的紧迫度。如果答案是“还能撑 8 小时”，那完全可以慢慢查、走到第二天白天再处理；如果答案是“还能撑 20 分钟”，那就要立刻限流、扩容、甚至先停掉非核心写入。

**正确动作**：

```bash
# 1. 先算速率（不用等 du 扫描完）
#    df 记录两个点，间隔 5 分钟
df -B1 /data | tail -1 | awk '{print $4}'   # 21:06 → 225,485,783,040
sleep 300
df -B1 /data | tail -1 | awk '{print $4}'   # 21:11 → 214,748,364,800

# 增量 = 10,737,418,240 字节 / 300 秒 ≈ 35.8 MB/s
# 剩余可撑 = 214,748,364,800 / 35.8e6 ≈ 5998 秒 ≈ 100 分钟

# 2. 用已有监控更快——Prometheus 现成的
predict_linear(node_filesystem_avail_bytes{mountpoint="/data"}[1h], 0)
# 返回的是"多少秒后写满"（负数）或"多久前写满过"（正数）
```

一条 PromQL 就能在 3 秒内给出答案，比 `du` 快 1000 倍。**容量事故里，du 不是第一个工具，它甚至排不进前三。**

### 错误二：直接 rm 打开中的文件

`rm -f app.log` 之后 `df` 不变，这是 Linux 的基本行为：文件名只是 inode 的一个引用，进程还持有 fd，磁盘块就不会释放。

更糟的是，“先删了再说”这个动作**把选择权交出去了**——文件已经不可见了，后面的操作只能在 `/proc/PID/fd/N` 上做，而那里没有任何工具能安全地做“按行截断”。

**正确动作**（按顺序，从最安全到最危险）：

```bash
# ① 首选：让应用自己切日志（最安全，零副作用）
kill -USR1 $(cat /var/run/nginx.pid)        # nginx
logrotate -f /etc/logrotate.d/myapp          # 依赖 copytruncate 或 postrotate 配置

# ② 次选：copytruncate 式截断（进程不重启，但有小窗口丢日志）
cp /dev/null /data/logs/app/app.log          # 等价于 truncate -s 0
truncate -s 0 /data/logs/app/app.log

# ③ 已知打开者时，走 fd 截断（有风险，见下）
for pid in $(lsof -t /data/logs/app/app.log); do
  : > /proc/$pid/fd/$(ls -l /proc/$pid/fd | grep app.log | awk '{print $9}')
done

# ④ 最后手段：滚动重启（有服务中断，但确定可控）
```

**为什么 ③ 有风险**：进程的写入位置（file offset）在 inode 里，截断后 offset 不归零。Java 的 `FileOutputStream` 会从原来的偏移继续写，导致文件前面出现一大段 `\0` 空洞——文件看起来是“稀疏”的，`du` 小但 `ls -l` 还是老大小。有些日志框架读到这个空洞会抛异常，这就是 21:44 那两个进程刷 ERROR 的原因。

**所以这个案例真正的错误链是**：`rm` → 不敢重启 → `fd 截断` → 日志错位 → 应用异常 → 重启。**如果 21:29 直接选“滚动重启”，业务零影响；如果 21:29 先 `truncate -s 0`，可能一行日志都不丢。**

### 错误三：日志暴涨 3 天没被发现

事故之后查 `app.log` 的历史大小，发现在 3 天前就超过了 5GB，而告警阈值是“目录使用率 85%”。单文件从 5G 涨到 62G，目录总使用率却只从 82% 涨到 91%——**百分比阈值对“慢速大文件”天然不敏感**。

正确做法是加**绝对增长量**和**单文件大小**两类告警：

```promql
# 单目录 1 小时增长超过 20GB
delta(node_filesystem_used_bytes{mountpoint="/data/logs"}[1h]) > 20e9

# 也可以用 textfile collector 采集大文件清单
# /var/lib/node_exporter/textfile/large_files.prom
```

```bash
#!/bin/bash
# /usr/local/bin/scan-big-files.sh  每小时跑一次
OUT=/var/lib/node_exporter/textfile/large_files.prom
tmp=$(mktemp)
echo "# HELP bigfile_size_bytes 超过 1GB 的文件" > "$tmp"
echo "# TYPE bigfile_size_bytes gauge" >> "$tmp"
find /data /var/log -xdev -type f -size +1G -printf '%s %p\n' 2>/dev/null |
while read -r sz path; do
  echo "bigfile_size_bytes{path=\"$path\"} $sz" >> "$tmp"
done
mv "$tmp" "$OUT"
```

### 错误四：日志级别被改过，没人知道

62G 的 `app.log` 里，`DEBUG` 级别占 97%。查变更记录：三周前有一次线上排查，有人临时把配置文件里的 `root: INFO` 改成了 `DEBUG`，排查完忘了改回来。

**这类事故的根因不在存储，在变更管理**。但存储侧可以做两件事兜底：

1. **单文件硬上限**：让日志框架自己在超过阈值时滚动，而不是指望外部清理
```xml
<!-- logback 关键三行 -->
<maxFileSize>512MB</maxFileSize>
<maxHistory>7</maxHistory>
<totalSizeCap>20GB</totalSizeCap>
```
2. **DEBUG 级别告警**：启动参数里校验，如果是 DEBUG 就上报一条指标
```bash
# 应用启动脚本末尾加一行
grep -q 'root: *DEBUG' /app/config/logback.xml && \
  curl -s -X POST http://pushgateway:9091/metrics/job/loglevel \
       --data-binary "app_debug_enabled{app=\"$APP\"} 1"
```

### 错误五：容量规划把“日志”当成了“固定值”

事故复盘时翻出半年前的容量规划表，`/data/logs` 写的是“预留 200GB，按季度增长 10% 估算”。而实际是**按日志级别和业务量双重驱动**，最坏情况一天 380GB。

容量规划里最危险的不是算少了，是**算的时候假设了“正常状态”**。正确做法是给每个目录打上“增长驱动因素”标签，并对驱动因素设阈值：

| 目录 | 驱动因素 | 正常日增 | 异常阈值 | 谁负责 |
|---|---|---|---|---|
| `/data/mysql` | 订单量 | 1.2 GB | >3 GB | DBA |
| `/data/logs/app` | **日志级别 + QPS** | 8 GB | **> 50 GB** | 应用 |
| `/data/logs/nginx` | QPS | 2 GB | > 6 GB | 运维 |
| `/data/backup` | 备份策略 | 按策略 | 超出策略总量 | 运维 |

**异常阈值要和告警直接绑定**，不能只写在表格里。

## 19.3 事后改进：四步，三个月落地

### 第一步：一周内（止血）

```bash
# 1. 所有应用统一 logback/log4j2 配置，加上三行硬上限
#    maxFileSize=512MB / maxHistory=7 / totalSizeCap=20GB

# 2. 全量扫描现有大文件，一次清干净
find /data /var/log -xdev -type f -size +5G -printf '%TY-%Tm-%Td %10s %p\n' |
  sort -k2 -n -r | head -50

# 3. 检查所有已删除未释放的文件（往往能一次回收几十 G）
lsof -nP +L1 2>/dev/null | awk '$5=="REG"{print $7, $2, $9}' | sort -rn | head -20

# 4. 加两条告警：单目录小时增量、单文件超 5GB
```

改完这一周，`/data` 使用率从 91% 降到 68%。

### 第二步：一个月内（可见）

部署 textfile collector + 大文件清单指标，把“谁在长”变成可查询的数据：

```promql
# Top 10 大文件
topk(10, bigfile_size_bytes)

# 增长最快的目录（对比 6 小时前）
sort_desc(
  delta(node_filesystem_used_bytes[6h])
)
```

同时在 Grafana 上做一个固定大盘：**每个挂载点的“剩余天数”**。这一张图后来在整个运维团队推广，成了容量管理的标准视图。

```promql
# 剩余天数（按 24 小时增量外推，负值表示已写满过）
clamp_min(
  node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"}
  / (delta(node_filesystem_used_bytes{fstype!~"tmpfs|overlay"}[24h]) / 86400 + 1)
  / 86400,
  -1
)
```

### 第三步：一个季度内（结构）

真正的根因是“日志和数据库抢同一块盘”。改进：

1. **物理隔离**：新采购两块 NVMe，专门挂 `/data/logs`，MySQL 数据盘单独
2. **分层落盘**：应用日志写本地盘（丢了不影响业务），只有审计日志进集中日志平台（ES）
3. **写 `/data/logs` 的配额**：用 XFS project quota 给每个应用目录设上限，超了自己写不进去，但不影响别人

```bash
# XFS 目录配额——比磁盘满了好一万倍
mkdir -p /data/logs/app1
xfs_quota -x -c 'project -s -p /data/logs/app1 1001' /data
xfs_quota -x -c 'limit -p bhard=200g bsoft=180g 1001' /data

# 确认
xfs_quota -x -c 'report -p -h' /data
```

**配额的核心价值**：把“整块盘满导致全线故障”变成“单个应用写不了日志”。故障半径从全局缩到了一个应用。

### 第四步：长期（流程）

事故之后追加了三条流程：

1. **变更审计**：任何配置文件修改必须走 Git，`logback.xml` 的 `level` 字段单独加 CODEOWNERS 审批
2. **容量周会**：每周看一眼“剩余天数 Top 5”目录，低于 30 天的必须给方案
3. **删除类操作手册**：明确规定“删除打开中的文件”的四种做法和优先级，写进值班手册第一章

## 19.4 前后对比

| 指标 | 事故前 | 事故后（3 个月） |
|---|---|---|
| `/data` 使用率 | 91% | **68%** |
| 单文件最大 | 62 GB | **512 MB（硬上限）** |
| 容量告警类型 | 只有百分比 | 百分比 + 增量 + 单文件 + 剩余天数 |
| 平均发现时间 | 事故时 | **提前 6 天**（剩余天数告警） |
| 单应用影响半径 | 全盘 | **单目录配额** |
| 日志级别变更 | 无人知 | Git 审批 + 启动校验 |

最值钱的一行是“平均发现时间”。**容量问题和性能问题不同，它几乎总是可以提前一周看到。看不到，只说明没在量增长速率。**

## 19.5 三条可以今天就照做的检查

不管你管的是 5 台还是 500 台机器，这三条现在就能跑：

### 检查一：有没有“已删除未释放”的幽灵文件

```bash
lsof -nP +L1 2>/dev/null | awk '$5=="REG"{s+=$7} END{printf "幽灵文件共占用 %.1f GB\n", s/1024/1024/1024}'
```

超过 10GB 就值得处理。注意：`lsof +L1` 在大机器上可能跑几分钟，也可能因为 fd 太多报错，可以用 `ls -l /proc/*/fd 2>/dev/null | grep deleted` 替代。

### 检查二：算一下每个挂载点还能撑几天

```bash
#!/bin/bash
# 采集两次，间隔 60 秒，算剩余天数
declare -A before
while read -r mnt avail; do before[$mnt]=$avail; done < <(df -B1 --output=target,avail -x tmpfs -x devtmpfs | tail -n +2)
sleep 60
df -B1 --output=target,avail -x tmpfs -x devtmpfs | tail -n +2 | while read -r mnt avail; do
  b=${before[$mnt]:-}
  [ -z "$b" ] && continue
  used=$(( b - avail ))
  if [ "$used" -le 0 ]; then
    printf "%-20s 未增长  剩余 %.1f GB\n" "$mnt" "$(echo "scale=1; $avail/1073741824" | bc)"
  else
    days=$(echo "scale=1; $avail / $used" | bc)   # 每天增量 = used*1440/60
    printf "%-20s 日增 %.1f GB  剩余 %s 天\n" "$mnt" \
      "$(echo "scale=1; $used*24/1073741824" | bc)" "$days"
  fi
done
```

输出里任何一个“剩余 < 30 天”的，就是这个月要做的事。

### 检查三：找出没有硬上限的日志配置

```bash
# 找所有 logback / log4j2 配置，看有没有 maxFileSize / SizeBasedTriggeringPolicy
find / -xdev \( -name 'logback*.xml' -o -name 'log4j2*.xml' -o -name 'log4j*.properties' \) 2>/dev/null |
while read -r f; do
  if ! grep -qE 'maxFileSize|SizeBasedTriggeringPolicy|MaxFileSize' "$f"; then
    echo "无硬上限: $f"
  fi
done
```

没匹配到的，就是下一次 62GB 的候选。

## 19.6 这一章真正想说的

::: tip 一句话记住
**容量事故的解法从来不是“删得快”，是“看得早”。**
从“发现→定位→清理”这条链上，能提前的只有第一环，而第一环只需要一条 PromQL。
:::

::: warn 小心踩坑
- **`rm` 打开中的文件，磁盘不会释放**。先 `lsof +L1` 确认，再决定截断还是重启。
- **`fd` 截断不重置 offset**，会留下稀疏空洞，可能让应用报错。已知日志框架行为前不要用。
- **百分比告警对慢速大文件无效**。85% 到 91% 中间可能藏了 50GB。
- **`du` 在大目录上很慢且吃 IO**，事故中用 `du` 等于给已经紧张的磁盘再加负载。
:::

::: note 补充说明
这个案例的每一步单看都没错：告警响了就登机器、看到大文件就找占用、删不掉就截断——全都是标准动作。失效的地方在于**没有人先问一句“还剩多久”**。这条问题改变了全部后续决策的时间尺度：8 小时是“明天上班处理”，100 分钟是“马上叫人”，20 分钟是“立刻限流”。技术方案的好坏，很大程度上取决于你还有多少时间。
:::

::: do 动手试试
在测试机 `dd` 写一个文件把某分区填到 95%，然后：
1. 用 `df` 采两个点算日增量，再用 `predict_linear` 对照，看差多少
2. `rm` 掉一个被进程打开的文件，观察 `df` 不变、`lsof +L1` 能查到
3. 用 `truncate -s 0` 走 `/proc/PID/fd/N`，然后 `ls -l` 看文件大小、`du` 看实际占用
4. 给一个目录配 XFS project quota，往里面写到超限，看报什么错
:::
