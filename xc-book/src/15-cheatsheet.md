<!-- part: 七、收尾 -->

# 第 15 章　速查表

这张表的用法和别的不一样：**它不按技术分类，按症状分类。**

因为出事的时候，你手上只有症状——"数据库连不上了"、"应用 502"、"系统特别慢"。你不可能先判断"这是文件系统层面的问题"再翻到对应章节。

所以下面的组织方式是：**看到什么 → 敲什么 → 大概率是什么**。

::: tip 使用建议
1. 打印出来贴在工位上。它的价值在于"不用打开电脑就能看"。
2. 每一条后面的"根因"列，如果在你这里真的发生过，用笔圈上。圈过的条目就是你这个环境的高发故障。
3. 如果某个命令你没有对应权限，提前跟 DBA/网络/系统管理员确认谁有，写在旁边。
:::

## 15.1 启动类：起不来

| 症状 | 第一条命令 | 大概率根因 |
|---|---|---|
| 服务 `systemctl start` 报 `Permission denied` 但文件有 x 位 | `getstatus` | **KySec** 可执行完整性控制拦截（麒麟特有） |
| 服务启动即退出，无日志 | `journalctl -u xxx -n 100 --no-pager` | 缺依赖库 / 配置文件语法错 / 端口被占 |
| `error while loading shared libraries: libxxx.so` | `ldd /path/to/binary \| grep "not found"` | 库不在搜索路径 / 架构不匹配（ARM 装了 x86 包） |
| `undefined reference to '__atomic_*'` | `grep -r atomic Makefile` | ARM 上 ≥8 字节原子操作要加 `-latomic` |
| `GLIBC_2.28 not found` | `ldd --version` | 编译环境 glibc 高于运行环境，需在目标系统上编译 |
| `Illegal instruction` (SIGILL) | `grep -o 'avx\|sse4\|avx512' /proc/cpuinfo \| sort -u` | 二进制含 x86 SIMD 指令，ARM 无法执行 |
| 数据库启动报 `dminit` 失败 | `df -h` / `free -g` | 磁盘满 / 内存不足 / 目录权限错误 |
| 数据库起了但连不上 | `ss -tlnp \| grep 5236` | 监听未起 / 防火墙 / 只监听了 localhost |
| 应用 502/503 | `curl -v http://ip:port/health` | 后端没起 / 端口不一致 / LB 健康检查路径错 |
| Tomcat 系启动报 `Address already in use` | `ss -tlnp \| grep :8080` | 上次进程未退干净 / `shutdown` 端口冲突 |

**KySec 的详细处理：**

```bash
# 查看状态
getstatus
# 输出示例：
#   kysec status: enabled
#   exectl     : enforcing
#   file protect: on

# 临时关闭可执行控制（重启后恢复）
setstatus exectl disable

# 永久关闭
setstatus exectl disable
vim /etc/kysec/kysec.conf    # 确认 exectl 为 disable

# 或者给特定路径加白
kysec-cli whitelist add /opt/app/bin/start.sh
```

**ARM 原子操作问题的完整解法：**

```bash
# 编译时
gcc -o app app.c -latomic

# CMake 项目
set(CMAKE_C_STANDARD_LIBRARIES "${CMAKE_C_STANDARD_LIBRARIES} -latomic")
```

**glibc 版本问题的判断：**

```bash
# 看二进制需要的最高 glibc 版本
objdump -T /path/to/binary | grep GLIBC_ | sed 's/.*GLIBC_//' | sort -V -u | tail -3

# 看运行环境的 glibc 版本
ldd --version | head -1

# 判断是否兼容：二进制要求的 <= 环境提供的
```

## 15.2 性能类：慢，但不知道为什么慢

这一节的核心是**先分清"等待"还是"计算"**。方法只有一个：**看 CPU 使用率**。

```text
CPU 利用率低（< 40%）但很慢   → 在等（锁、IO、网络、GC）
CPU 利用率高（> 90%）但很慢   → 在算（或者空转）
```

| 症状 | 第一条命令 | 大概率根因 |
|---|---|---|
| 全线慢，CPU 很低 | `vmstat 1 5` 看 `wa` 和 `b` 列 | IO 瓶颈；或锁等待 |
| 全线慢，CPU 很高 | `top -H -p <pid>` 看哪个线程 | 死循环 / 频繁 GC / 自旋锁 |
| 应用慢，数据库 CPU 低 | `top` 看应用进程状态 `S`/`D` | 应用在等数据库响应，或连接池耗尽 |
| 数据库慢，CPU 低 | 查看等待事件（见下） | 锁 / IO / 检查点 |
| 平时正常，批量时慢 10 倍 | `iostat -x 1` 看 `await` 和 `avgrq-sz` | 排序内存不足落盘 / 临时表空间 |
| 只有部分请求慢（长尾） | 看 P99 而非平均；`pidstat -w` | GC 停顿 / 慢 SQL / 锁竞争 |
| 单机正常，集群慢 | `ss -tin` 看 `retrans` | 网络重传 / 组播丢包 / 会话复制开销 |
| 每天固定时间慢 | `crontab -l` / `systemctl list-timers` | 定时任务冲突（备份、统计、日志切割） |
| 换了新机器反而慢 | `lscpu` 对比主频和缓存 | ARM 单核性能低 / NUMA 跨节点访问 / 降频 |

**数据库等待事件的查法（达梦）：**

```sql
SELECT EVENT, COUNT(*) CNT, ROUND(AVG(WAIT_TIME)/1000,2) AVG_S
FROM V$SESSION_WAIT GROUP BY EVENT ORDER BY CNT DESC;
```

**常见等待事件与含义：**

| 事件 | 含义 | 怎么处理 |
|---|---|---|
| `db file sequential read` | 索引单块读慢 | IO 慢 / 索引缺失走了全表 |
| `db file scattered read` | 多块读（全表扫描） | 缺索引 / 统计信息陈旧 |
| `enq: TX - row lock contention` | 行锁等待 | 找阻塞会话，看事务是否太长 |
| `DFS lock handle` | 序列/字典争用 | 序列缓存太小（`CACHE` 调大） |
| `log file sync` | 等日志落盘 | 磁盘 IO 慢 / 提交过于频繁 |
| `direct path write temp` | 写临时表空间 | 排序/哈希内存不足 |

**金仓（PG 系）的对应查法：**

```sql
-- 当前正在等待的会话
SELECT pid, wait_event_type, wait_event, state, query
FROM sys_stat_activity WHERE wait_event IS NOT NULL;

-- 阻塞链
SELECT blocked.pid, blocking.pid AS blocker_pid,
       blocked.query AS blocked_q, blocking.query AS blocker_q
FROM sys_stat_activity blocked
JOIN sys_locks bl ON bl.pid = blocked.pid AND NOT bl.granted
JOIN sys_locks kl ON kl.locktype = bl.locktype
  AND kl.relation IS NOT DISTINCT FROM bl.relation
  AND kl.granted
JOIN sys_stat_activity blocking ON blocking.pid = kl.pid;
```

**NUMA 相关（ARM 多 die 常见）：**

```bash
# 看进程是否跨 NUMA 访问
numastat -p <pid>
# 关注 Foreign 和 各 node 的 Local 比例
# Foreign 高 = 大量跨节点访问，性能损失

# 绑定到单节点
numactl --cpunodebind=0 --membind=0 ./app

# 交错分配（内存带宽敏感型）
numactl --interleave=all ./app
```

## 15.3 内存类：OOM、泄漏、swap

| 症状 | 第一条命令 | 大概率根因 |
|---|---|---|
| 进程被 kill，日志有 `Killed` | `dmesg -T \| grep -i "killed process"` | OOM killer；cgroup 限额或物理内存不足 |
| 系统越来越慢，swap 用满 | `free -g` / `vmstat 1 5` 的 `si` `so` | `vm.swappiness` 太大（重装后被重置） |
| Java 报 OOM: heap space | `jmap -heap <pid>` | 堆太小 / 泄漏 / `MaxRAMPercentage` 没算 off-heap |
| Java 报 OOM: Metaspace | `jstat -gc <pid>` 看 `MC/MU` | 类加载泄漏 / 动态代理过多 / 热部署 |
| Java 报 OOM: Direct buffer | `jcmd <pid> VM.native_memory` | NIO 未释放 / Netty 池配置过大 |
| 容器被 OOMKilled 但堆没满 | `cat /sys/fs/cgroup/memory.current` | **容器没设 limits 但 JVM 以为有很多内存** |
| 内存占用比 x86 上高 20%+ | `getconf PAGE_SIZE` | 64KB 页导致小对象碎片严重 |
| 大页没生效 | `grep Huge /proc/meminfo` | `vm.nr_hugepages=0` / THP 为 never / 重启后没预留 |
| 内存泄漏查不到 | `jcmd <pid> GC.heap_info` 连续观察 | 老年代持续增长不下降 = 泄漏 |

**JVM 在容器里的正确配置：**

```bash
# 关键：三个数要留 25% 给堆外
# 假设 limits.memory = 4Gi
java -XX:MaxRAMPercentage=70 \
     -XX:InitialRAMPercentage=70 \
     -XX:MaxMetaspaceSize=256m \
     -XX:MaxDirectMemorySize=256m \
     -XX:ReservedCodeCacheSize=256m \
     -Xss512k \
     -jar app.jar
```

`MaxRAMPercentage=70` 加上 Metaspace、DirectMemory、CodeCache、线程栈、JNI，总共约 25–30% 的堆外开销。**如果设成 90%，容器一定会 OOMKilled。**

**ARM 上的额外注意：**

```bash
# ARM 上 JIT 生成的代码比 x86 大 10-30%
-XX:ReservedCodeCacheSize=512m       # x86 通常 256m 够，ARM 要加

# 显式指定 GC 线程数（ARM 上自动计算结果可能不合理）
-XX:ParallelGCThreads=8 -XX:ConcGCThreads=2

# 大页
-XX:+UseTransparentHugePages
-XX:+AlwaysPreTouch                  # 启动时预触，避免运行中缺页
```

## 15.4 数据类：数据不对

| 症状 | 第一条命令 | 大概率根因 |
|---|---|---|
| 时间字段少了时分秒 | `DESC table` 看类型 | `DATE` 应为 `TIMESTAMP(0)`（达梦 `DATE` 无时间） |
| 金额差几分 | 查列定义精度 | `NUMBER` 无精度 → 被映射成 `(18,2)` |
| 空字符串变成了 NULL 或反之 | `SELECT COUNT(*) FROM t WHERE c=''` | Oracle `''`=NULL，达梦/PG 不等价 |
| 中文乱码 | `SHOW SERVER_ENCODING` / `SHOW CLIENT_ENCODING` | 字符集不一致（GBK/UTF-8） |
| 生僻字变问号 | `SELECT LENGTH(c), LENGTHB(c) FROM t` | GBK 无法表示，需 UTF-8 |
| 分页查询结果错乱 | 看 `ORDER BY` 是否唯一 | 排序不唯一 + 不同库的实现差异 |
| 某查询突然变慢但数据没变 | `EXPLAIN` 对比 | 统计信息陈旧 / 计划漂移 |
| 分区表查询没走分区裁剪 | `EXPLAIN` 看是否扫全部区 | 分区键类型不匹配（隐式转换） |
| 索引"存在但没用上" | `EXPLAIN` + 检查字段类型 | 隐式类型转换导致索引失效 |
| 迁移后行数少了 | 对比 `COUNT(*)` | 迁移工具跳过了错误行（看日志 WARNING） |

**数据一致性校验的最小脚本：**

```sql
-- 行数对比（对所有表）
SELECT 'orders' AS tbl, COUNT(*) FROM orders
UNION ALL SELECT 'order_item', COUNT(*) FROM order_item
UNION ALL SELECT 'customer', COUNT(*) FROM customer;

-- 聚合指纹（金额、数量）
SELECT COUNT(*), ROUND(SUM(amount),2), ROUND(SUM(qty),0) FROM orders;

-- 分块指纹（避免单次聚合过大）
SELECT FLOOR(id/100000) AS blk, COUNT(*), ROUND(SUM(amount),2)
FROM orders GROUP BY FLOOR(id/100000) ORDER BY blk;
```

**四大差异源的自查清单：**

```text
□ DATE/TIMESTAMP：源库 DATE 是否含时间？目标库映射成什么？
□ VARCHAR2 长度语义：源库 BYTE 还是 CHAR？目标库默认是哪个？
□ NUMBER 无精度：实际最大值是多少位？决定目标精度
□ 空串与 NULL：业务代码是否依赖 '' != NULL？
□ 字符集：源库 GBK/UTF8？目标库？生僻字怎么办？
```

## 15.5 网络类

| 症状 | 第一条命令 | 大概率根因 |
|---|---|---|
| 集群节点互相发现不了 | `socat - UDP4-RECV:45564,...` | 组播被交换机拦截 → 用静态成员 |
| 连接偶发超时 | `ss -tin \| grep retrans` | 链路丢包 / 拥塞窗口过小 |
| 长连接一夜之间全断 | 检查防火墙/NAT 会话老化时间 | 空闲连接被中间设备回收 → 配 `validationQuery` |
| 跨机房复制延迟高 | `ping -c 300` 看 P99 和抖动 | 链路带宽不足 / 丢包 / BDP 限制单流吞吐 |
| VIP 不漂移 | `tcpdump -i eth0 vrrp` | VRRP 心跳被隔离 / 优先级配错 |
| DNS 解析慢或错 | `dig +trace` / `nslookup` 对比 | 多 DNS 配置不一致 / 缓存过期 |
| 时间不对导致认证失败 | `chronyc sources -v` | NTP 单点挂了（Kerberos 容忍 5 分钟） |
| 只在一个节点上慢 | `ethtool eth0` 看速率和双工 | 网卡协商成半双工 / 单网卡跑了全部流量 |
| 带宽跑不满 | `iperf3 -c x -P 8` 多流测试 | 单流受 BDP 限制；或多队列未开启 |
| 容器跨节点通信丢包 | `ip link` 看 MTU | overlay 网络 MTU 小于物理 MTU，大包被丢 |

**MTU 问题的诊断：**

```bash
# 测路径最大 MTU（不分片）
ping -M do -s 1472 -c 3 10.20.1.1     # 1472+28 = 1500
# 如果不通，逐步减小 -s 直到通，得到实际 MTU

# 容器网络常见：物理 1500，overlay 需要 1450
ip link set dev eth0 mtu 1450
```

## 15.6 高可用类

| 症状 | 第一条命令 | 大概率根因 |
|---|---|---|
| 主库挂了但备库没接管 | 看监视器/仲裁状态 | **确认监视器不在线或处于 MANUAL** |
| 主备延迟持续增长 | 查复制状态（见下） | 主库写入压力大 / 备库 IO 慢 / 大事务 |
| 备库故障导致主库阻塞 | 看主库会话状态 | 同步复制指定了单个备库，用 `ANY N` 兜底 |
| 切换后业务连不上 | `ip addr` 看 VIP | 只切了角色没切 VIP / 连接池未重连 |
| 切换后丢了一部分数据 | 对比切换前后的 LSN/SCN | 异步复制，属预期，需评估能否接受 |
| 两边都在写（脑裂） | 查两边的数据 | 仲裁缺失 / 无 fencing / 分区时无人决策 |
| 会话在切换后丢失 | 检查会话复制配置 | 组播不通 / 无状态化未做 |
| 节点重启后数据重复 | 查业务唯一约束 | 接口不幂等 + 客户端重试 |

**复制状态检查（金仓/PG）：**

```sql
SELECT client_addr, state, sync_state,
       pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS lag_bytes,
       EXTRACT(EPOCH FROM replay_lag)::int AS lag_seconds
FROM sys_stat_replication;
```

**RTO 的真实拆解（记住这个公式）：**

```text
RTO = 发现时间 + 判定时间 + 切换时间 + 应用恢复 + 验证时间
     (心跳周期)  (N×心跳)   (脚本执行)  (连接池重建)  (人工确认)
```

## 15.7 编译与二进制类

| 症状 | 第一条命令 | 解法 |
|---|---|---|
| 二进制在 ARM 上跑不了 | `file binary` | `Architecture` 必须是 `ARM aarch64` |
| 有源码但编译不过 | `gcc -v` 看架构 | 装 aarch64 的 gcc/g++（`gcc-aarch64-linux-gnu`） |
| 需要 x86 的汇编 | `grep -rn "asm\|__asm__"` | 必须重写（或用通用 C 替代） |
| 需要 AVX/SSE 内联函数 | `grep -rn "immintrin\|emmintrin"` | 用 SIMD 抽象库（如 `sse2neon`）或手写 NEON |
| 第三方 jar 里的 JNI 报错 | `unzip -l xxx.jar \| grep '\.so'` | 找 ARM 版 jar，或去掉该依赖 |
| Python 包装不上 | `pip3 install --only-binary=:all: xxx` | 找 ARM wheel；没有就离线编译 |
| Go 编译出来是 x86 | `CGO_ENABLED=0 GOARCH=arm64 go build` | 设对两个环境变量 |
| Docker 镜像架构不对 | `docker manifest inspect` / `buildx` | `--platform linux/arm64` 重新构建 |
| 编译通过但运行段错误 | `gdb` + `-fsanitize=address` | 内存对齐 / 非对齐访问 / 未定义行为 |

**ARM 上的三个"代码层面的坑"：**

```c
// 1. memory ordering：x86 是强一致（TSO），ARM 是弱一致
//    x86 上能跑的代码，ARM 上可能重排
__atomic_thread_fence(__ATOMIC_SEQ_CST);   // 必须显式加屏障

// 2. char 默认无符号：ARM 上 char 是 unsigned char
//    判断负值时出错
signed char c;    // 显式声明

// 3. 结构体对齐：缓存行可能 128 字节（不是 64）
struct {
    char pad[128];    // 按 128 而不是 64 填充
    atomic_long counter;
} __attribute__((aligned(128)));
```

## 15.8 数据库迁移类

| 症状 | 第一条命令 | 解法 |
|---|---|---|
| PL/SQL 编译报错 | 看错误码 | 达梦支持大部分，但 `%TYPE`、`BULK COLLECT` 等有差异 |
| hint 无效 | `EXPLAIN` 看是否被解析 | 达梦 hint 语法不同；PG 系要装 `pg_hint_plan` |
| 序列/自增不连续 | 检查 `CACHE` 设置 | 缓存 + 重启导致跳号，非故障 |
| 空表统计信息为 0 导致计划差 | `ANALYZE` 后重测 | 迁移后必须重跑统计信息 |
| 大批量导入极慢 | 看临时表空间使用 | 关约束/索引 → 分批提交 → 用 `dmfldr DIRECT=TRUE` |
| 导入后约束缺失 | 对比源库约束清单 | 迁移工具常在导入时禁约束，导完忘了启用 |
| 表达式索引没迁过来 | 对比 `USER_INDEXES` | 语法不兼容被静默跳过（**高危**） |
| 分区策略失效 | `EXPLAIN` 看是否裁剪 | 分区键类型隐式转换 |
| 存储过程执行慢 | 对比两边的执行计划 | 优化器差异，需改写 SQL |
| 事务隔离级别不一致 | 查 `SELECT @@tx_isolation` 等 | Oracle 默认 RC，MySQL 默认 RR |

**导入加速的标准动作顺序：**

```text
1. 关闭归档（如果能接受）
   ALTER DATABASE NOARCHIVELOG;

2. 删非唯一索引（唯一索引和主键保留，用于校验）
3. 禁用外键约束
4. 调整参数：
   - 达梦：SORT_BUF_SIZE 调到 128M+，HJ_BUF_SIZE 调到 256M+
   - 金仓：maintenance_work_mem 调到 2GB，synchronous_commit=off
5. 用直接路径加载
   - 达梦：dmfldr DIRECT=TRUE PARALLEL=TRUE
   - 金仓：COPY ... FROM (比 INSERT 快 5-10 倍)
6. 分批提交（10000 行一批，不要整表一个事务）
7. 重建索引（建完后 ANALYZE）
8. 启用外键约束（VALIDATE）
9. 恢复归档
```

## 15.9 中间件类

| 症状 | 第一条命令 | 解法 |
|---|---|---|
| 类冲突，`NoSuchMethodError` | `-verbose:class` 看加载顺序 | 子类优先加载器导致老版本 jar 遮住新的 |
| 多个应用互相影响 | 检查是否共用同一个 classloader | 每个应用独立部署目录 |
| JNDI 查找失败 | 检查是否带 `java:comp/env/` | WebLogic 可不带，TongWeb 必须带 |
| 连接池一夜之间失效 | 看 `validationQuery` | 中间设备回收空闲连接，需配验证语句 |
| 集群会话不同步 | 测组播 / 改静态成员 | 组播被拦 |
| 部署报 `OutOfMemoryError: PermGen/Metaspace` | `jstat -gc` | 热部署多次导致类泄漏，重启清理 |
| 启动慢 | `-XX:+PrintClassLoading` | 扫描了大量 jar / 注解扫描范围过大 |
| 停止时请求被掐断 | 检查是否配了优雅停机 | 默认可能是强制停止 |
| 控制台登录不了 | 检查是否改过默认端口/密码 | 默认密码 = 等保违规，必须改 |

**类冲突定位方法：**

```java
// 在代码里打一行，就能看出这个类是从哪个 jar 加载的
System.out.println(
  SomeClass.class.getProtectionDomain().getCodeSource().getLocation()
);
```

```bash
# 或者启动时加参数，过滤出目标类
java -verbose:class -jar app.jar 2>&1 | grep -i "com/foo/Bar"
```

## 15.10 十条"看到就想到"的经验

这些不是命令，是直觉。它们在排查时比任何工具都快。

1. **"以前好好的"** → 找变化。补丁、配置、数据量、依赖升级，四选一。
2. **"只有一台有问题"** → 对比这台和其他台的配置 diff，别猜。
3. **"重启就好了"** → 说明是状态问题（内存、连接、锁、句柄），不是逻辑问题。**不要因为重启好了就结案。**
4. **"测试环境没问题"** → 数据量、并发量、配置、网络拓扑，四者必有差异。
5. **"报错信息看不懂"** → 报错的第一行是关键，后面的堆栈是它引起的。
6. **"所有人都说不是自己的问题"** → 从最上游的输入开始查，一路往下。别从中间猜。
7. **"慢但查不出原因"** → 先回答一个问题：慢的时候，CPU 在干什么？
8. **"刚做完变更"** → 90% 是变更引起的。先回退，再分析。
9. **"偶发"** → 偶发一定有时间规律或触发条件（整点、峰值、特定用户、特定数据）。
10. **"文档上写着可以"** → 你的版本可能不一样。查版本对应的文档。

## 15.11 常用命令速查

**系统信息**

```bash
uname -a                                  # 内核
cat /etc/os-release                       # 发行版（麒麟/openEuler 都看这里）
lscpu                                     # CPU 架构、核数、主频、缓存
getconf PAGE_SIZE                         # 页大小（4096 或 65536）
free -g                                   # 内存
df -h                                     # 磁盘
lsblk -o NAME,SIZE,TYPE,MOUNTPOINT,ROTA   # 块设备
cat /proc/cpuinfo | grep -c processor     # 逻辑核数
```

**性能**

```bash
top -H -p <pid>                # 线程级 CPU
vmstat 1 5                     # r/b/wa/si/so 全在这
iostat -x 1 3                  # await / %util / avgrq-sz
pidstat -w -p <pid> 1          # 上下文切换
pidstat -d -p <pid> 1          # 进程级 IO
perf top -p <pid>              # 热点函数（ARM 上需 perf 支持）
numastat -p <pid>              # NUMA 命中
ss -tin                        # TCP 详情（retrans / cwnd / rtt）
sar -n DEV 1 5                 # 网卡流量
```

**日志**

```bash
journalctl -u <svc> -n 200 --no-pager
journalctl -k --since "1 hour ago" | grep -i error
journalctl -b -1               # 上一次启动的日志（需持久化）
dmesg -T | tail -50            # 带时间戳的内核日志
dmesg -T | grep -i "oom\|killed"
```

**进程与服务**

```bash
systemctl status <svc>
systemctl list-units --failed
systemctl cat <svc>            # 看 unit 全文（含 LimitNOFILE 等）
systemctl show <svc> -p LimitNOFILE
systemd-analyze cat-config sysctl.d    # sysctl 合并结果
lsof -p <pid> | wc -l          # 打开的文件数
```

**数据库（通用套路）**

```bash
# 达梦
disql SYSDBA/pass@127.0.0.1:5236
# 金仓
ksql -h host -p 54321 -U system -d db
# OceanBase
obclient -h host -P 2881 -u root@sys -p
```

**JVM**

```bash
jps -lv                                    # 有哪些 Java 进程
jstat -gcutil <pid> 1000 10                # GC 概况
jcmd <pid> VM.flags                        # 生效的 JVM 参数
jcmd <pid> GC.heap_info                    # 堆使用
jcmd <pid> Thread.print                    # 线程栈（= jstack）
jcmd <pid> Compiler.codecache              # 代码缓存使用
jcmd <pid> VM.native_memory summary        # 需 -XX:NativeMemoryTracking=summary
jmap -histo:live <pid> | head -30          # 对象数量 Top30
```

## 15.12 本章小结

这张表的价值不在于它列了多少条，而在于它把"排查"这件事拆成了**症状 → 命令 → 根因**的三段式。

这三段式背后的假设是：**你不需要知道所有原理，你需要知道往哪看**。

但有一件事这张表帮不了你：**如果你的监控没有采集那个指标，你就看不到。** 所以第 13 章讲的那些"监控项必须能人为触发"，比这张表更基础。

最后一章是实验：从零搭一套信创验证环境。它会把这本书里讲过的东西，变成一台你可以随便折腾的机器。
