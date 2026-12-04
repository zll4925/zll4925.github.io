<!-- part: 六、高可用与运维 -->

# 第 13 章　运维体系：监控、巡检、日志、补丁在信创环境下变了什么

上一章讲的是"出事的时候能不能扛住"。这一章讲的是"平时怎么知道它正不正常"。

很多信创项目在"系统上线"那一天是成功的，在"系统上线三个月"那一天是失败的。原因往往不是技术栈不行，是**运维体系没跟着搬过去**。

原来的监控脚本里写着 `grep "model name" /proc/cpuinfo | grep Intel`；原来的巡检模板里有 `service network restart`；原来的日志采集规则匹配的是 `/var/log/messages` 里 `kernel: Out of memory`；原来的补丁流程是"等微软补丁日"。

这些东西搬到麒麟上、搬到鲲鹏上、搬到国产数据库上，**大部分会静默失效**——不报错，就是不采集、不告警、不匹配。而你会以为监控在跑，直到出事那天发现没有数据。

这一章按"看到 → 查到 → 找到 → 修好"的顺序讲：监控（看见）、巡检（定期确认）、日志（事后追溯）、补丁（消除已知缺陷）。

::: warn 先定一个基调：静默失效是最大的敌人
在信创环境里，**"配错了"比"没配"更危险**。因为没配你知道要配，配错了你以为已经配了。

举个最小例子：一个磁盘监控项，写成 `df -h | awk '$5+0 > 80 {print}'`。在 x86 上，`df -h` 的输出里容量单位是 `G`、`T`；在麒麟的某些版本上，如果告警阈值（`Use%`）换成不带 `%` 的解析方式，`$5+0` 会把 `85%` 解析成 `85`（这没问题，awk 会截断），但如果列的顺序变化（比如某些文件系统多了一列），解析到的就完全不是那一列。

结果：监控项永远不告警。你看板上是绿的，实际上磁盘已经 98%。

**所以信创环境的监控建设有一条铁律：每一个监控项都必须能被人为触发一次，看到告警真的发出来。** 不能触发验证的监控项，等于不存在。
:::

## 13.1 监控到底变了什么

监控体系分四层：**基础设施层、操作系统层、中间件/数据库层、业务层**。搬到了新平台上，四层的受影响程度不一样。

| 层 | 受影响程度 | 主要变化 |
|---|---|---|
| 基础设施（CPU/内存/温度/电源） | 中 | 采集协议从 IPMI 转向 Redfish；指标名不同；部分 BMC 不兼容旧版 exporter |
| 操作系统层 | 高 | `/proc`、`/sys` 路径与内容差异；工具名差异；systemd 版本差异 |
| 数据库层 | 极高 | exporter 换了一套；指标含义不同；很多熟悉的指标根本不存在 |
| 中间件层 | 高 | JMX 结构不同；控制台 API 不同；日志格式不同 |
| 业务层 | 低 | 基本不变（只要应用本身能跑） |

下面按层讲，重点讲"哪些指标不能直接搬"。

### 13.1.1 操作系统层：那些在 ARM 上含义变了的指标

node_exporter 在 ARM 上能跑，指标名也一样。但有几个指标的**含义或可用性**变了，不注意会得出错误结论。

**第一，`node_cpu_seconds_total` 的 `mode` 标签在 ARM 上有差异。** ARM64 没有 `steal` 的某些细分（虚拟化场景下 `steal` 的统计粒度不同），而且部分国产 CPU 的虚拟化实现会让 `steal` 永远是 0——这不代表没有被偷时间，而是内核没统计。

更可靠的做法是看 `top` 的 `%st`（steal）和宿主机的实际负载交叉验证。如果是虚拟机，还要看宿主机的 CPU ready 时间。

**第二，负载均值（load average）不能跨机器直接比。** `load` 是"可运行队列长度 + 不可中断进程数"，它的量纲是"任务数"，不是 CPU 占用率。在 64 核的鲲鹏上 load=64 意味着跑满；在 8 核的飞腾上 load=64 意味着已经过载 8 倍。

信创环境里常常混用不同规格的机器（鲲鹏 64 核、飞腾 64 核低频、海光 32 核），所以**永远不要在不同机器之间比较 load 绝对值**，要归一化成 `load / cpu_count`。

```bash
# 归一化：load1 / 核数，超过 1.0 就是排队
awk '{print $1}' /proc/loadavg
nproc

# 写成监控项（Prometheus 表达式）
node_load1 / count without(cpu, mode) (node_cpu_seconds_total{mode="idle"})
```

**第三，ARM 上的缺页和页表相关指标要注意。** ARM64 默认页大小可能是 64KB（某些发行版为了大页优化会这么做），而 x86 默认 4KB。这会影响：

- `node_memory_PageTables_bytes` 的量级（页表项少但每项覆盖大）
- THP（透明大页）的行为
- `vmstat` 里的 `pgfault` 数值分布

如果页大小是 64KB，那么一块 1GB 的内存只需要 16K 个页表项（4KB 页则需要 262K 个），页表开销小很多，但**内存内部碎片会变严重**——一个 5KB 的小对象会占用 64KB。对于大量小对象的应用（比如 Java 大量小对象、Redis 小 key），内存占用会比 x86 上明显偏高。

```bash
# 查页大小
getconf PAGE_SIZE          # 4096 或 65536
pagesize                    # 同上

# 查大页配置
grep Huge /proc/meminfo
cat /sys/kernel/mm/transparent_hugepage/enabled
# 麒麟默认可能是 [never]，openEuler 可能是 [always] madvise never
```

**第四，磁盘 IO 指标在国产存储上不可直接信。** `iostat` 的 `await`、`%util` 来自块设备的统计，但在分布式存储（Ceph、华为 OceanStor、曙光 ParaStor）挂载的卷上，这些数字反映的是本地客户端的排队情况，不是后端存储的真实压力。`%util` 在 NVMe 和多队列设备上本身就已经无意义（因为它是按"设备忙时间"算的，多队列并行时永远是低值）。

正确的做法是看 `r_await`/`w_await` 的 P99，以及应用层的实际响应时间。

### 13.1.2 数据库层：指标名全变了

这是信创监控里工作量最大的一块。原来针对 Oracle 写的监控脚本，到了达梦上要重写，因为：

- 视图名不同（`V$SESSION` → `V$SESSIONS`，多了个 S）
- 指标名不同
- 有些指标根本不存在（达梦没有 `V$SEGMENT_STATISTICS` 那种精确到对象的 IO 统计）
- 有些指标有但含义变了

各家国产库的关键监控指标对照：

**达梦 DM 常用监控查询：**

```sql
-- 会话数与活动会话
SELECT STATE, COUNT(*) FROM V$SESSIONS GROUP BY STATE;
-- STATE: IDLE / ACTIVE / WAITING / KILLED

-- 等待事件（Top 10）
SELECT EVENT, COUNT(*) CNT, SUM(WAIT_TIME) TOT
FROM V$SESSION_WAIT
GROUP BY EVENT ORDER BY CNT DESC LIMIT 10;

-- 表空间使用率（这才是真正要告警的）
SELECT NAME,
       TOTAL_SIZE*PAGE/1024/1024      AS TOTAL_MB,
       (TOTAL_SIZE-FREE_SIZE)*PAGE/1024/1024 AS USED_MB,
       ROUND((TOTAL_SIZE-FREE_SIZE)*100.0/TOTAL_SIZE, 2) AS USED_PCT
FROM V$TABLESPACE
JOIN (SELECT TS_ID, COUNT(*) FREE_SIZE FROM V$FREE_SPACE GROUP BY TS_ID) F
  ON V$TABLESPACE.ID = F.TS_ID
ORDER BY USED_PCT DESC;

-- 慢 SQL（需开启 SVR_LOG 或使用 V$LONG_EXEC_SQLS）
SELECT * FROM V$LONG_EXEC_SQLS ORDER BY EXEC_TIME DESC LIMIT 20;

-- 主备同步延迟
SELECT ARCH_STATUS, ARCH_TYPE, SRC_FILE, DEST_FILE FROM V$ARCH_SEND_INFO;
```

**金仓 KingbaseES 常用监控查询（PG 体系）：**

```sql
-- 连接数
SELECT state, COUNT(*) FROM sys_stat_activity GROUP BY state;

-- 长事务（超过 5 分钟）
SELECT pid, now()-xact_start AS dur, state, query
FROM sys_stat_activity
WHERE xact_start IS NOT NULL AND now()-xact_start > interval '5 min'
ORDER BY dur DESC;

-- 锁等待
SELECT w.pid AS waiting_pid, l.pid AS blocking_pid, w.query AS waiting_query
FROM sys_stat_activity w
JOIN sys_locks l1 ON l1.pid = w.pid AND NOT l1.granted
JOIN sys_locks l2 ON l2.locktype = l1.locktype
  AND l2.database IS NOT DISTINCT FROM l1.database
  AND l2.relation IS NOT DISTINCT FROM l1.relation
  AND l2.granted
JOIN sys_stat_activity l ON l.pid = l2.pid;

-- 复制延迟
SELECT client_addr, state, sync_state, replay_lag FROM sys_stat_replication;

-- 表膨胀（PG 系特有，非常重要）
SELECT schemaname, relname, n_live_tup, n_dead_tup,
       ROUND(n_dead_tup*100.0/NULLIF(n_live_tup+n_dead_tup,0), 2) AS dead_pct
FROM sys_stat_user_tables
WHERE n_dead_tup > 10000
ORDER BY dead_pct DESC LIMIT 20;
```

那个"表膨胀"项在 PG 系（金仓）里必须监控。因为 MVCC 机制，更新和删除不会立即回收空间，`VACUUM` 跟不上就会膨胀，导致扫描时读大量死元组，性能断崖式下滑。**在 Oracle/达梦体系里，这个指标不存在，所以从 Oracle 迁过来的人不会想到要看它。**

**OceanBase 常用监控：**

```sql
-- 租户资源使用
SELECT tenant_id, tenant_name FROM oceanbase.DBA_OB_TENANTS;

-- 慢 SQL
SELECT * FROM oceanbase.DBA_OB_SQL_PLAN_STATISTICS
ORDER BY ELAPSED_TIME DESC LIMIT 20;

-- 副本状态（关键：是否有副本落后）
SELECT * FROM oceanbase.DBA_OB_SERVERS;
SELECT * FROM oceanbase.CDB_OB_LS_REPLICA_TASKS;

-- 合并状态（OB 特有，合并卡住会导致读性能下降）
SELECT * FROM oceanbase.DBA_OB_MAJOR_COMPACTION;

-- 转储/合并的磁盘水位
SELECT svr_ip, zone, total_size, used_size,
       ROUND(used_size*100.0/NULLIF(total_size,0),2) AS used_pct
FROM oceanbase.DBA_OB_SERVERS;
```

::: tip 一句话原则
**国产数据库的监控，不要试图去"翻译"Oracle 的脚本，要重新按"这个库自己关心什么"来设计。**

每一家数据库都有它自身架构决定的、必须盯住的几个指标：
- **达梦**：表空间、会话状态、归档发送（主备）
- **金仓/PG**：表膨胀、`xid` 回卷风险、长事务、复制延迟
- **OceanBase**：合并状态、副本落后、租户资源水位、Leader 分布
- **GaussDB**：节点状态、xlog 堆积、连接池

先问厂商要"必须监控的指标清单"（运维手册里通常有），再对照写。凭经验猜，一定会漏。
:::

### 13.1.3 中间件层：JMX 与日志双管

国产中间件（TongWeb、BES、金蝶 Apusic、东方通）都基于 Java，所以 JMX 是通用入口。但 MBean 的域名和属性名各家不同：

| 中间件 | MBean 域 | 常用指标 |
|---|---|---|
| TongWeb | `TongWeb:*` | `ThreadPool`、`JdbcPool`、`Session` |
| BES | `com.bes:*` | `JVM`、`WebModule`、`Connector` |
| Tomcat | `Catalina:*` | `GlobalRequestProcessor`、`DataSource` |
| 金蝶 Apusic | `apusic:*` | 类似 WebLogic 结构 |

采集方式统一用 JMX Exporter：

```yaml
# jmx-config.yaml
rules:
  - pattern: 'TongWeb<type=ThreadPool, name=(.+)><>currentThreadsBusy'
    name: tongweb_threads_busy
    labels:
      pool: "$1"
  - pattern: 'TongWeb<type=ThreadPool, name=(.+)><>maxThreads'
    name: tongweb_threads_max
    labels:
      pool: "$1"
  - pattern: 'TongWeb<type=JdbcPool, name=(.+)><>activeConnectionCount'
    name: tongweb_jdbc_active
    labels:
      pool: "$1"
  - pattern: 'Catalina<type=GlobalRequestProcessor, name="http-(.+)"><>requestCount'
    name: tomcat_requests_total
    labels:
      connector: "$1"
    # 注意：Tomcat 的 requestCount 是累加的，需要按增量化处理
```

线程池耗尽是最常见的中间件故障。监控必须看两个比值：

```promql
# 线程池使用率
tongweb_threads_busy / tongweb_threads_max

# 连接池使用率（活跃 / 最大）
tongweb_jdbc_active / tongweb_jdbc_max
```

**这两个比值超过 0.8 就该告警**，因为线程池满了之后的表现是"请求排队"，用户侧看到的是超时，而服务器 CPU 可能很低——如果你只看 CPU，会完全错过。

### 13.1.4 一个必须补的监控项：兼容性健康度

这是信创环境特有的。前面章节讲的适配问题，有很多是**渐进失效**的——今天没问题，跑到某个量级才出问题。

值得专门监控的"信创特有指标"：

| 指标 | 为什么 | 怎么采 |
|---|---|---|
| glibc 版本 | 升级/打补丁后可能变化，导致二进制不可用 | `ldd --version \| head -1` |
| 内核版本与参数 | 补丁可能重置 sysctl | `uname -r` + `sysctl -a` 快照对比 |
| KySec/SELinux 状态 | 重启后可能被策略重置为 enforcing | `getstatus` 或 `getenforce` |
| 大页分配情况 | 重启后可能没预留上 | `/proc/meminfo` 的 `HugePages_Total` |
| THP 状态 | 默认值可能被更新覆盖 | `/sys/kernel/mm/transparent_hugepage/enabled` |
| CPU 频率/降频 | ARM 服务器可能因温度或功耗策略降频 | `cpupower frequency-info` |
| 国产库版本与补丁级 | 厂商补丁可能改变行为 | 数据库 `SELECT * FROM V$VERSION` |

把这些做成一个每日快照 + 差异告警的脚本，比任何漂亮的看板都实用：

```bash
#!/bin/bash
# host-fingerprint.sh —— 采集主机"配置指纹"，用于每日比对
SNAP=/var/lib/host-fingerprint/$(date +%F).txt
mkdir -p "$(dirname "$SNAP")"

{
  echo "### KERNEL"
  uname -r
  echo "### GLIBC"
  ldd --version | head -1
  echo "### OS"
  cat /etc/os-release | grep -E 'PRETTY_NAME|VERSION_ID'
  echo "### CPU"
  lscpu | grep -E 'Model name|Architecture|CPU\(s\)|MHz'
  echo "### HUGEPAGES"
  grep -i huge /proc/meminfo
  echo "### THP"
  cat /sys/kernel/mm/transparent_hugepage/enabled
  echo "### SECURITY"
  (command -v getstatus >/dev/null && getstatus) || echo "kysec: n/a"
  (command -v getenforce >/dev/null && getenforce) || echo "selinux: n/a"
  echo "### SYSCTL"
  sysctl -a 2>/dev/null | grep -E '^(vm|net|fs|kernel)\.' | sort
  echo "### ULIMIT"
  ulimit -a
  echo "### PKGS"
  rpm -qa 2>/dev/null | sort || dpkg -l | awk '/^ii/{print $2"="$3}' | sort
} > "$SNAP"

# 与昨日比对
PREV=/var/lib/host-fingerprint/$(date -d yesterday +%F).txt
if [ -f "$PREV" ]; then
  diff -u "$PREV" "$SNAP" > /var/lib/host-fingerprint/diff-$(date +%F).txt
  if [ -s /var/lib/host-fingerprint/diff-$(date +%F).txt ]; then
    echo "配置发生变更，详见 /var/lib/host-fingerprint/diff-$(date +%F).txt"
    # 这里接告警
  fi
fi
```

这个脚本的哲学是：**把"配置漂移"当成一种需要监控的故障**。一次不经意的补丁、一次手工 sysctl、一次重启，都可能把你精心调好的参数改回去。信创环境里，这种漂移比 x86 环境更频繁，因为很多东西的默认值还在演进。

## 13.2 巡检：从"跑脚本"到"看趋势"

巡检有两种，价值差别巨大：

- **检查式巡检**：逐项确认"磁盘没满、进程在、端口通"。产出是"全部正常"这个结论。
- **趋势式巡检**：看"磁盘这个月涨了多少、这个表三个月后的增长曲线、这个慢查询的执行计划有没有漂移"。产出是"什么时候会出问题"。

**信创项目最需要的是第二种。** 因为迁移初期系统是新的，容量、性能、增长都还没有历史数据，你不知道它会在哪个量级出问题。而很多兼容性问题恰恰是**在某个量级才暴露**的——比如达梦的临时表空间不够、金仓的表膨胀到某个体积后查询变慢、OceanBase 的合并窗口不够。

### 13.2.1 巡检项的重新分类

传统巡检模板里那一堆 `ps -ef | grep xxx`、`netstat -an | grep LISTEN`，在新平台上有相当一部分是无效的或需要改写的。建议按"会不会真的出问题"重新分类：

**A 类：必须每天看（会直接导致故障）**

| 项 | 命令 | 阈值 |
|---|---|---|
| 文件系统使用率 | `df -h` | >80% 警告，>90% 严重 |
| 数据库表空间使用率 | 见 13.1.2 | >85% 警告 |
| 数据库主备延迟 | 见 13.1.2 | >30s 警告 |
| 中间件线程池使用率 | JMX | >80% 警告 |
| 内存可用量 | `free -g` | avail < 10% |
| 关键进程数 | `systemctl is-active` | 非 active |

**B 类：每周看（会逐渐恶化）**

| 项 | 关注点 |
|---|---|
| 表膨胀率（金仓） | 死元组占比 > 20% 需要 VACUUM |
| 慢查询趋势 | Top 10 是否在变化 |
| 数据文件增长 | 按过去 4 周增长率推算空间何时用完 |
| 归档日志增长 | 归档目录是否会被打满 |
| 数据库连接数峰值 | 是否接近上限 |
| 僵尸进程、defunct 数量 | 应用是否有资源泄漏 |

**C 类：每季度看（架构层面）**

| 项 | 关注点 |
|---|---|
| NUMA 命中率 | 是否有严重跨节点访问 |
| 大页使用率 | 是否真的生效 |
| 磁盘 IO 分布 | 是否所有 IO 打在同一块盘 |
| 网络重传率 | 是否在恶化 |
| 备份可恢复性 | 不只是"备份成功"，是"能恢复" |

::: warn 从 Oracle 迁过来的人最容易漏的巡检项
**临时表空间/临时文件的使用峰值。** 在 Oracle 里 `TEMP` 表空间不够会报 ORA-01652，症状明显。在达梦里临时表空间不够也是类似报错，但**很多人不会去看历史峰值**——平时只用 2GB，某天跑一个月末批量就冲到 180GB，直接失败。

**重建索引的必要性。** Oracle 有 `V$OBJECT_USAGE` 和 `ANALYZE INDEX VALIDATE STRUCTURE`，金仓/PG 有 `REINDEX` 但需要主动判断。MVCC 环境下索引膨胀会悄悄变慢。

**统计信息的陈旧度。** 三家都需要定期 `ANALYZE`/`GATHER STATS`，但触发条件不同。迁移后如果没配自动统计，执行计划会一直用迁移时的旧统计，导致"数据涨了 10 倍还是走老计划"。

**归档空间的独立监控。** 达梦开归档后归档目录会持续增长，如果和数据库数据放同一个文件系统，撑爆文件系统会直接让数据库挂起。这在 x86 上同样存在，但信创环境里磁盘配置通常更保守（为了省成本），更容易撞上。
:::

### 13.2.2 趋势数据的最小实现

不需要上完整的时序数据库，也不需要做精美的看板。趋势巡检的最小实现是**每天把关键数字追加到一个 CSV**，然后定期看。

```bash
#!/bin/bash
# trend-collect.sh —— 每日追加关键指标到 CSV
CSV=/var/lib/trend/metrics.csv
mkdir -p "$(dirname "$CSV")"
[ -f "$CSV" ] || echo "date,host,disk_max_pct,mem_avail_gb,db_ts_max_pct,db_conn,db_repl_lag_s,app_thread_pct" > "$CSV"

D=$(date +%F)
H=$(hostname -s)

DISK=$(df -h --output=pcent / /data 2>/dev/null | tail -n +2 | tr -d '% ' | sort -rn | head -1)
MEM=$(free -g | awk '/^Mem:/{print $7}')
TS=$(psql -h 10.10.1.11 -U monitor -d prod -tA -c "
  SELECT ROUND(MAX(used_pct),1) FROM (
    SELECT (total_size-free_size)*100.0/NULLIF(total_size,0) AS used_pct
    FROM v_tablespace_usage) t;" 2>/dev/null || echo "")
CONN=$(psql -h 10.10.1.11 -U monitor -d prod -tA -c \
  "SELECT COUNT(*) FROM v\$sessions;" 2>/dev/null || echo "")
LAG=$(psql -h 10.10.1.11 -U monitor -d prod -tA -c "
  SELECT COALESCE(MAX(EXTRACT(EPOCH FROM replay_lag))::int, 0)
  FROM sys_stat_replication;" 2>/dev/null || echo "")
THR=$(curl -s http://10.10.1.21:9404/metrics \
  | awk '/tongweb_threads_busy/{b+=$2} /tongweb_threads_max/{m+=$2} END{if(m>0)printf "%.1f", b*100/m}')

echo "$D,$H,$DISK,$MEM,$TS,$CONN,$LAG,$THR" >> "$CSV"
```

一年之后这个 CSV 有 365 行。它比任何看板都更能回答"我们还有多少余量"这个问题。

导出成图不需要工具，用 Python 二十行就够：

```python
import csv, datetime as dt
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

rows = list(csv.DictReader(open("/var/lib/trend/metrics.csv")))
dates = [dt.datetime.strptime(r["date"], "%Y-%m-%d") for r in rows]

fig, ax = plt.subplots(2, 1, figsize=(12, 7), sharex=True)
ax[0].plot(dates, [float(r["disk_max_pct"] or 0) for r in rows], label="disk %")
ax[0].plot(dates, [float(r["db_ts_max_pct"] or 0) for r in rows], label="db tablespace %")
ax[0].axhline(80, ls="--", c="orange"); ax[0].axhline(90, ls="--", c="red")
ax[0].legend(); ax[0].set_ylabel("percent")

ax[1].plot(dates, [float(r["db_repl_lag_s"] or 0) for r in rows], c="purple")
ax[1].set_ylabel("replication lag (s)")

fig.autofmt_xdate(); fig.tight_layout()
fig.savefig("/var/lib/trend/trend.png", dpi=110)
```

关键是**在图上画阈值线**。一条 90% 的红线加上一条持续向上的曲线，会在你还有两个月余量的时候就告诉你该扩容了。这比"今天磁盘 62%，正常"有价值得多。

## 13.3 日志：路径、格式、采集全变

日志是事后排查唯一的证据链。在信创环境里，日志体系有三个具体的变化：

### 13.3.1 路径和格式变了

| 组件 | x86/RHEL 常见路径 | 麒麟/openEuler | 注意 |
|---|---|---|---|
| 系统日志 | `/var/log/messages` | `/var/log/messages` | 一致 |
| 认证日志 | `/var/log/secure` | `/var/log/secure`（部分为 `auth.log`） | 要确认 |
| 内核日志 | `dmesg` / `/var/log/dmesg` | 同 | 一致 |
| 审计 | `/var/log/audit/audit.log` | 同 | KySec 的审计可能在别处 |
| systemd 日志 | `journalctl` | `journalctl` | 一致，但**默认可能不持久化** |
| 数据库 | Oracle `alert_*.log` | 达梦 `dm_*.log` | 名字、位置完全不同 |
| 中间件 | `catalina.out` | TongWeb `logs/server.log` | 格式不同 |

**`journalctl` 默认不持久化是最常踩的坑。** 很多发行版默认 `Storage=auto`，在 `/var/log/journal` 不存在时退回 volatile（存内存），**重启后日志全丢**。而信创环境里恰恰最需要重启前后的日志。

```bash
# 检查是否持久化
ls -d /var/log/journal 2>/dev/null && echo "持久化" || echo "易失（重启丢日志）"

# 开启持久化
mkdir -p /var/log/journal
sed -i 's/^#\?Storage=.*/Storage=persistent/' /etc/systemd/journald.conf
systemctl restart systemd-journald

# 限制日志总量（别让它把 /var 撑爆）
journalctl --vacuum-size=4G
```

### 13.3.2 内核日志里"信创特有"的关键字

不同的硬件平台，内核报的错不一样。ARM 平台有一些特有的硬件错误类型，值得单独配告警：

```bash
# ARM 平台特有：正确的硬件错误（Corrected Error），量大说明内存/缓存有问题
journalctl -k | grep -Ei "corrected error|EDAC|CE memory"

# ARM RAS 子系统（Reliability, Availability, Serviceability）
journalctl -k | grep -Ei "arm64.*ras|SError|IABT"

# 鲲鹏特有的：KAE 加速器错误
journalctl -k | grep -Ei "hisi_|hpre|sec error"

# 通用但重要的
journalctl -k | grep -Ei "oom-killer|Out of memory"
journalctl -k | grep -Ei "I/O error|medium error|blk_update_request"
journalctl -k | grep -Ei "TCP: too many orphaned sockets"
journalctl -k | grep -Ei "nf_conntrack: table full"
```

`corrected error` 这一条在 x86 上也存在（EDAC 子系统），但在 ARM 服务器上，**内存 CE 的频率往往更高**，因为 ARM 服务器常用更多内存条、更密集的 DIMM 排布，而且部分国产内存条的 ECC 实现较弱。CE 本身是可纠正的，不致命，但**频率突然上升是内存即将失效的前兆**。

配一条告警："每小时 CE 数量 > 100 或周环比翻倍"。

### 13.3.3 日志采集的结构化改造

国产中间件和数据库的日志格式通常不是标准 JSON，直接送给 Loki/ELK 后查询体验很差。建议在采集侧就做结构化：

```yaml
# vector 或 filebeat 的解析配置示例
sources:
  tongweb_log:
    type: file
    include: ["/opt/TongWeb/logs/server.log"]
    # 典型行：2024-06-11 14:23:07.891 [http-nio-8080-exec-12] WARN ...
    transforms:
      - type: regex_parser
        regex: '^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) \[(?P<thread>[^\]]+)\] (?P<level>[A-Z]+) (?P<logger>\S+) - (?P<msg>.*)$'
        timezone: "Asia/Shanghai"
```

对数据库的日志，更要小心：达梦的 `dm_实例名_日期.log` 里，不同级别的日志混在一起，且**同一个错误码在不同版本可能含义不同**。所以采集时要同时记录版本号，否则历史日志没办法按版本解释。

::: do 动手试试
挑一条你现在就跑着的日志采集规则，做一次"人为破坏"验证：

1. 手动往日志文件里写一行格式正确的错误日志（模拟真实故障）
2. 等 1–3 分钟
3. 在采集端查：这条日志出现了吗？解析出来的字段对吗？level 认出来了吗？
4. 触发告警条件，看告警有没有发到你手机上

如果第 3、4 步有任何一步失败，你的日志体系在这条路径上是断的。**这件事必须在上线前做，不能等出事时才发现。**
:::

## 13.4 补丁：信创环境里最容易被低估的风险

在 Windows 世界里，补丁有节日性——每个月第二个星期二。在开源的 RHEL/CentOS 世界里，补丁是持续的。到了国产 Linux 发行版，补丁变成了**一件既比前者麻烦得多、又比前者自由得多的事**。

麻烦在于：国产发行版的补丁粒度粗（往往是一个包整体升级）、依赖关系不如 RHEL 严谨、回退方案不一定现成。

自由在于：**你可以自己控制打不打、什么时候打、打哪几个。** 这在很多时候是好事，但前提是你知道自己在做什么。

### 13.4.1 三类补丁，三种处理方式

**第一类：安全补丁（CVE 修复）。** 这类是必须打的，因为等保测评会查。但难点在于**国产发行版的安全公告往往滞后于 CVE 披露**，而等保测评的时间表不会等你。

实用做法是建立一张自己的映射表：

| CVE | 影响组件 | 厂商是否有修复包 | 厂商出包日期 | 实际修复方式 | 缓解措施（临时） |
|---|---|---|---|---|---|
| CVE-2024-XXXX | openssl | 是 | 2024-05-12 | `dnf update openssl` | 关闭受影响协议 |
| CVE-2024-YYYY | kernel | 否 | — | 待 SP4 | 网络层 ACL 限制 |

对于那些厂商还没出包的高危漏洞，**必须写"缓解措施"这一列**。等保测评员看到"未修复"会扣分，但看到"已评估影响，已采取以下缓解措施，并已向厂商提交工单（单号 xxx），计划在 SP4 修复"通常是可以接受的。

**第二类：功能/驱动补丁。** 这类补丁往往和硬件适配有关——比如某个网卡的新驱动、某个国产加密卡的支持、某个 CPU 型号的微码更新。它们不打不行（老驱动有性能问题或 bug），但打了可能引入新问题。

处理方式是**先在参考环境验证**（第 11 章讲的那个），再批量推。绝不能"直接在生产上 dnf update"。

**第三类：内核与 glibc 补丁。** 这是最危险的。因为：

- 内核升级可能改变 sysctl 的默认值（你调好的参数被重置）
- 内核升级可能改变驱动行为（网卡、存储多路径）
- glibc 升级可能改变符号版本（虽然通常向后兼容，但不绝对）
- 内核升级后需要重启，重启会触发一堆"重启才暴露"的问题（大页没预留、服务依赖顺序、开机自启没配）

**信创项目里，内核补丁必须按"变更"对待，而不是按"打补丁"对待。** 要有变更单、要有回退预案（保留旧内核在 GRUB 里能启动）、要有验证清单。

### 13.4.2 补丁前的完整快照

不管打什么补丁，前后各做一次快照是最便宜的保险。

```bash
#!/bin/bash
# patch-snapshot.sh —— 补丁前后配置快照
PHASE=$1   # before / after
DIR=/var/backups/patch-$(date +%F-%H%M)-$PHASE
mkdir -p "$DIR"

# 1. 包清单（这是回退的关键）
rpm -qa --qf '%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n' | sort > "$DIR/packages.txt"

# 2. 内核与启动项
uname -a                    > "$DIR/kernel.txt"
cat /boot/grub2/grub.cfg    > "$DIR/grub.cfg"
grubby --info=ALL           > "$DIR/grubby.txt" 2>/dev/null

# 3. 关键系统参数
sysctl -a 2>/dev/null | sort > "$DIR/sysctl.txt"
ulimit -a                   > "$DIR/ulimit.txt"

# 4. 服务状态与开机自启
systemctl list-units --type=service --state=running > "$DIR/services-running.txt"
systemctl list-unit-files --state=enabled          > "$DIR/services-enabled.txt"

# 5. 网络配置
ip addr      > "$DIR/ip-addr.txt"
ip route     > "$DIR/ip-route.txt"
ss -tlnp     > "$DIR/ports.txt"

# 6. 内核模块
lsmod        > "$DIR/lsmod.txt"

# 7. 安全模块状态
(command -v getstatus && getstatus) > "$DIR/kysec.txt" 2>/dev/null
(command -v getenforce && getenforce) > "$DIR/selinux.txt" 2>/dev/null

# 8. 大页与内存
grep -i huge /proc/meminfo > "$DIR/hugepages.txt"

echo "快照已保存到 $DIR"
```

打完补丁后再跑一次，然后 `diff -r` 两个目录。**这个 diff 就是补丁真实改变了什么**——比你读发行版的 release notes 靠谱得多，因为 release notes 不会告诉你"我们的默认 sysctl 改了"。

```bash
git diff --no-index /var/backups/patch-before /var/backups/patch-after 2>/dev/null | head -200
```

### 13.4.3 回退必须真的可行

"我们有回退方案"这句话，在信创项目里经常是不成立的。因为：

- 内核回退。可行，只要旧内核还在 `/boot` 且 GRUB 有菜单项。但**升级 glibc 后回退内核通常没用**，因为用户态已经变了。
- 包回退。`dnf history undo <id>` 在大部分情况下能work，但在依赖被其他包带走时会失败。`rpm -Uvh --oldpackage` 更可靠，但需要你手上有旧包（所以要在升级前 `dnf download` 存下来）。
- **数据库补丁回退。基本不可行。** 数据库的小版本升级往往伴随元数据变更（数据字典、系统表结构），降级不支持。所以数据库补丁的唯一保障是**升级前做一次全量备份 + 验证过恢复**。

这一条经常被忽略：**数据库补丁前必须做备份，而且必须当场验证这个备份能恢复。** 不是"备份成功了"，是"我用这个备份在另一台机器上恢复出来，能启动、能查数"。

::: warn 一个补丁引发的三个连锁问题
某单位在信创环境里给一台跑达梦的服务器打内核安全补丁，操作是 `dnf update kernel`。过程很顺利，重启后系统起来了，数据库也起来了。

三天后业务反馈"月末统计特别慢"。排查发现：

1. **新内核的 `vm.swappiness` 默认值从 1 变回了 60**（他们原来手工调成 1，写在 `/etc/sysctl.conf`，但新内核的 `systemd-sysctl` 在某次升级后读的路径变了，旧文件被忽略）
2. swappiness 恢复默认后，数据库的 buffer pool 开始被换出到 swap
3. 大量内存页被换出 → 物理 IO 暴增 → 统计查询从 4 小时变成 11 小时

**根因不是补丁有问题，是补丁引入的隐性配置重置没有被发现。** 如果当时打了 13.4.2 的那个快照脚本，diff 会明确显示 `vm.swappiness: 1 → 60`。

这个案例的教训值得单独记住：**在国产发行版上，"打补丁"和"配置漂移"是同一件事的两面。**
:::

## 13.5 变更管理：信创项目里必须加的三道闸

信创期间的系统比平时更脆弱，因为它同时处在三个变化中：**新平台、新参数、新版本**。任何一个变更都可能和另外两个产生叠加效应。

标准变更流程（申请、评审、实施、验证）在信创环境里不够用，建议加三道闸：

**闸一：参数变更必须走"全参数 diff"，不是"变更项清单"。**

正常变更单写的是"我要把 A 从 1 改成 2"。信创项目里要额外做的是：**变更前后各做一次全参数快照，diff 出来看有没有意外改动**。因为国产平台的配置文件经常分布在多个位置（`/etc/sysctl.conf`、`/etc/sysctl.d/*.conf`、`/usr/lib/sysctl.d/*.conf`），生效顺序由文件名决定，你以为改的那个文件可能根本没生效，或者被后面的覆盖了。

```bash
# 看某个参数最终从哪个文件生效
sysctl -a --ignore 2>/dev/null | grep vm.swappiness
systemd-analyze cat-config sysctl.d 2>/dev/null | head -50
# 这个命令会列出所有 sysctl.d 文件的合并结果，是排查"改了没生效"的利器
```

**闸二：任何涉及数据库配置的变更，必须有"影响面说明"。**

达梦的 `SORT_BUF_SIZE`、金仓的 `work_mem`、OceanBase 的 `memory_limit_percentage`——这些参数改了之后影响是什么，必须写清楚。第 5 章和第 11 章里那些参数事故，共同点都是"改了但不知道会影响什么"。

一张最小的影响面表：

| 参数 | 改前 | 改后 | 生效方式 | 立即影响 | 长期影响 | 回退方式 | 观察指标 |
|---|---|---|---|---|---|---|---|
| `SORT_BUF_SIZE` | 8 | 64 | 会话级 | 单会话排序内存 ↑8 倍 | 并发 200 时内存 ↑12GB | 改回原值 | 内存、swap、OOM |
| `work_mem` | 4MB | 32MB | 会话级 | 每个排序/哈希 ↑8 倍 | N 并发 × M 排序 × 32MB | 改回 | 同上 |

**闸三：变更窗口内必须有"停止条件"。**

"如果出现 X，立即停止并回退"——这个条件要提前写，不能临场判断。因为临场时人会倾向于"再等等看"，而"再等等"往往把事情拖到无法回退。

典型的停止条件：
- 关键交易错误率 > 1%
- 核心接口 P99 超过基线 3 倍
- 数据库主备延迟 > 60 秒
- 任意一个节点出现 OOM
- 变更耗时超过计划的 1.5 倍

## 13.6 备份：在信创环境里重新确认一遍

备份这件事在信创项目里有一个特殊要求：**备份不能被信创替换影响。** 具体说，原来用 Veritas、Commvault、EMC NetWorker 的，可能在新平台上没有客户端；原来用 RMAN 的，达梦用的是 `dmrman` 而不是 RMAN，脚本全废。

### 13.6.1 各家的备份方式

| 数据库 | 物理备份工具 | 逻辑备份 | 增量 |
|---|---|---|---|
| 达梦 | `dmrman`（联机/脱机） | `dexp` / `dimp` | 支持（基于 LSN） |
| 金仓 | `sys_basebackup` + WAL 归档 | `sys_dump` / `sys_restore` | 基于 WAL |
| OceanBase | OBServer 备份 + OSS/NFS | `obdumper` / `obloader` | 支持（全量+增量+日志） |
| GaussDB | `gs_basebackup` + `gs_dump` | 同左 | 基于 xlog |

达梦的联机全备示例：

```bash
# 联机物理备份（在 DM 的 bin 目录，用 dmdba 用户）
./dmrman CTLSTMT="BACKUP DATABASE FULL BACKUPSET '/data/backup/full_$(date +%F)'"

# 校验备份集（这一步很多人不做，但它是唯一能证明备份可用的方法）
./dmrman CTLSTMT="CHECK BACKUPSET '/data/backup/full_2024-06-11'"
```

那个 `CHECK BACKUPSET` 是关键。备份文件生成成功但损坏的概率不高，但**备份过程中因为空间不足/IO 错误而生成的"看起来完整"的备份集**是真实存在的。校验能发现它。

金仓的备份：

```bash
# 逻辑备份
sys_dump -h 10.10.1.11 -p 54321 -U sysdba -F c -f /backup/prod_$(date +%F).dmp prod

# 物理备份（在备库上做，避免影响主库）
sys_basebackup -h 10.10.1.12 -D /backup/base -Ft -z -P -X stream
```

### 13.6.2 3-2-1 在信创环境里的具体化

3-2-1 原则（3 份副本、2 种介质、1 份异地）大家都会背。信创项目里的具体化是：

- **3 份**：生产库 + 本地备份 + 异地备份。注意"本地备份"不能和生产数据在同一个存储上，很多项目为了省事放在同一个存储的不同目录，存储一挂全没。
- **2 种介质**：本地备份放磁盘（快），异地用磁带或对象存储（便宜、离得远、不怕勒索软件）。**纯磁盘的 3 份不算满足 3-2-1**，因为它们可能同时被同一种攻击或故障干掉。
- **1 份离线/不可变**：这一条在信创环境里越来越重要。国产对象存储（如华为 OBS、浪潮、曙光）支持 WORM（一次写入多次读取），可以把备份设成不可删除。这是对抗勒索软件唯一有效的手段。

```bash
# 检查对象存储是否支持对象锁定（以 S3 兼容接口为例）
aws --endpoint-url https://obs.local s3api get-object-lock-configuration \
  --bucket db-backup

# 上传时加保留期
aws --endpoint-url https://obs.local s3 cp /backup/prod.dmp s3://db-backup/ \
  --object-lock-mode COMPLIANCE \
  --object-lock-retain-until-date 2025-06-11T00:00:00Z
```

### 13.6.3 恢复验证的频率

**备份的价值只有一个衡量标准：能恢复。** 所以恢复验证的频率是：

- **每周**：抽一个备份，在验证环境恢复一个库，跑一遍行数校验
- **每月**：完整恢复一次，包含应用连接验证（不只是数据库能起，是应用能连上能查）
- **每季度**：做一次"从零重建"演练——假设生产数据全丢，从备份恢复出可用系统，记录耗时

季度演练的耗时就是你的**真实 RTO**。它通常会让人震惊：一个 500GB 的库，从备份恢复到可用，加上应用启动、连接池预热、缓存加载，实测经常是 3–6 小时，而报告里写的是"2 小时"。

::: tip 一句话记住
**在信创环境里，"备份成功"这四个字没有任何意义，"恢复验证通过"才有意义。** 而且恢复验证必须在**另一套环境**上做——在原机器上恢复的验证，验证不了硬件故障场景。
:::

## 13.7 一份信创运维体系的落地清单

把前面几节压缩成一份可以直接照着做的清单：

| 类别 | 必须做的事 | 验收标准 |
|---|---|---|
| 监控 | 每个监控项都能人为触发告警 | 触发出告警，统计触发成功率 100% |
| 监控 | 采集主机配置指纹，每日 diff | 有一次真实漂移被发现的案例 |
| 监控 | 数据库按各家的必看指标建面板 | 厂商运维手册列出的指标全覆盖 |
| 巡检 | A 类项每日跑，B 类每周跑 | 有趋势 CSV，能画出 90 天曲线 |
| 日志 | journald 已持久化 | 重启后 `journalctl -b -1` 有内容 |
| 日志 | 关键日志结构化解析 | 能按 level/模块/错误码检索 |
| 日志 | 内核 ARM 特有错误有告警 | 注入一次 CE 能看到告警 |
| 补丁 | 补丁前后配置快照 | 有 diff 记录，能解释每处变化 |
| 补丁 | 数据库补丁前备份并验证恢复 | 有恢复验证记录 |
| 补丁 | 内核回退路径已验证 | 实际用 GRUB 启动过旧内核 |
| 变更 | 参数变更走全参数 diff | 有一次 diff 发现意外改动的案例 |
| 变更 | 每次变更写了停止条件 | 变更单里有这一栏 |
| 备份 | 3-2-1 真实满足，含一份不可变 | 能指出三份的物理位置 |
| 备份 | 季度从零重建演练 | 有实测 RTO 数字 |

这份清单没有一条是"新技术"，都是老要求。但**在信创环境里，每一条都需要重新确认一次，因为默认行为变了**。

## 13.8 本章小结

| 主题 | 一句话要点 |
|---|---|
| 最大风险 | 不是配错，是配错了以为配对了——静默失效 |
| 监控建设 | 每个监控项必须被人为触发一次并看到告警 |
| CPU 指标 | `%steal` 在部分 ARM 虚拟化上恒为 0，不能当作"没被抢" |
| 负载 | load 要除以核数才可比，跨机型绝对不能直接比 |
| 页大小 | ARM 可能是 64KB 页，影响内存碎片和大页行为 |
| 数据库指标 | 不能翻译 Oracle 脚本，要按每家自己的必看指标重建 |
| 金仓特有 | 表膨胀必须监控（Oracle 体系里没这个概念） |
| 麒麟特有 | KySec 状态要监控，重启后可能被策略重置 |
| 巡检 | 趋势比"是否正常"重要；趋势 CSV 比看板更实用 |
| journald | 默认可能不持久化，重启丢日志；必须显式开启 |
| ARM 内核日志 | `corrected error` 频率上升是内存失效前兆 |
| 补丁 | 数据库补丁基本不可回退，唯一保障是备份 + 验证恢复 |
| 补丁副作用 | 内核升级会重置 sysctl 默认值，这是最常见的隐性故障 |
| 配置漂移 | 在国产发行版上，"打补丁"和"配置漂移"是同一件事 |
| 变更 | 三道闸：全参数 diff、影响面说明、停止条件 |
| 备份 | 3 份里必须有 1 份不可变（WORM），否则挡不住勒索软件 |

第六部分还差最后一章：一次完整的 11 个月迁移复盘。前面这些章节讲的是"应该怎么做"，那一章讲的是"实际发生了什么"——包括那些没按计划走的部分，以及做对了什么让项目最终没有崩掉。
