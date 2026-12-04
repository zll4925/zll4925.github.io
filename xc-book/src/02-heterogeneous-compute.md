<!-- part: 一、全景与算力 -->
# 第 2 章　异构算力：ARM、x86 兼容、LoongArch 的真实差异

> 换 CPU 之后，代码表面上没变，但有三类东西变了：指令、内存模型、缓存与 NUMA 拓扑。前两类会导致"程序跑不起来"，第三类会导致"能跑但慢得不正常"。这一章把这三类差异摊开，重点讲那些**不报错但结果不对**的情况。

## 2.1 指令集差异：什么会跑不起来

### 2.1.1 三类"跑不起来"

```text
① 二进制不兼容（跨指令集）
   x86 的 so/jar(含 JNI)/exe 在 ARM 上直接报
   "cannot execute binary file" 或 "wrong ELF class"

② 指令不支持（同族但缺扩展）
   例如 x86 上用了 AVX-512，海光某个型号不支持
   → 运行时 SIGILL（Illegal instruction）
   → 或者在编译期就失败（-mavx512f 但 CPU 不支持）

③ 依赖的符号/版本缺失
   例如某 so 依赖 glibc 2.28 的符号，目标系统是 2.17
   → "version `GLIBC_2.28' not found"
   这在"跨 OS 大版本迁移"时很常见，比想象中频繁
```

```bash
# ── 快速判断一个可执行文件是否能在本机跑 ──
file /usr/local/bin/app
# 期望：ELF 64-bit LSB executable, x86-64 或 ARM aarch64
# 与 uname -m 对比：x86_64 / aarch64 / loongarch64

# ── 查动态库依赖 ──
ldd /usr/local/bin/app
# 关注 "not found" 的条目

# ── 查所需 glibc 版本 ──
objdump -T /usr/local/bin/app | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -3
# 与 ls /lib/x86_64-linux-gnu/libc.so.6 提供的版本对比

# ── 查是否用了特定指令扩展（反汇编里找）──
objdump -d /usr/local/bin/app | grep -c -E 'avx512|zmm[0-9]'
# 非 0 说明用了 AVX-512，在海光部分型号上会 SIGILL
```

::: warn `file` 只告诉你架构，不告诉你"能不能跑"
两个都是 `x86-64` 的可执行文件，一个能跑一个不能，原因是：
- 一个要求 `GLIBC_2.28`，目标系统只有 `2.17`
- 一个用了 `AVX-512`，目标 CPU 不支持
- 一个依赖 `libstdc++.so.6.0.26`（GCC 9 编译），目标是 `6.0.19`（GCC 4.8）

这三个问题**都要单独查**。自动化脚本见本章末尾。
:::

### 2.1.2 ABI 差异：不只是指令

```text
ARM64 与 x86-64 的 ABI 差异（影响 C/C++ 库兼容）

  参数传递寄存器
    x86-64 System V:  rdi, rsi, rdx, rcx, r8, r9
    ARM64:            x0-x7
    → 这个由编译器处理，正常情况不用管

  long double 的大小 ⚠️
    x86-64 Linux:  80 位（扩展精度）→ sizeof = 16
    ARM64 Linux:   128 位（四精度）  → sizeof = 16
    但内部表示完全不同！
    → 如果跨平台传输 long double 的二进制数据，结果全错
    → 如果只在本机计算，不受影响

  char 的符号性
    x86-64:  char 默认有符号
    ARM64:   char 默认无符号（Linux/Android 上的约定）
    → 如果代码里依赖 char 是负数（比如用 char 存 -1 当 EOF），
      在 ARM 上行为不同
    → 编译加 -fsigned-char 可以对齐，但要找到这类代码
```

```c
// 一个在 x86 上正确、在 ARM 上出错的例子（char 符号性）
char buf[256];
int n = read(fd, buf, sizeof(buf));
for (int i = 0; i < n; i++) {
    if (buf[i] == -1) {   // 想检测 0xFF
        // x86: char 有符号，0xFF 解释为 -1，这里能进分支
        // ARM: char 无符号，0xFF 解释为 255，永远不进
    }
}
```

::: tip 一句话记住
**跨指令集迁移时，`char` 的符号性和 `long double` 的表示是两个必须显式确认的 ABI 差异。** 前者造成静默逻辑错误，后者造成数据错误。
:::

### 2.1.3 内存序：并发 bug 会提前暴露

```text
x86-64 的内存模型：TSO（Total Store Order）——很强的保证
ARM64 的内存模型：弱内存序（weak ordering）——几乎不保证顺序

具体含义

  x86 上，下面这段代码的写操作顺序，硬件会帮你保证
  （store-store 不会重排）
      flag = 1;
      data = 42;

  ARM 上，这两条写可能被重排：
      观察者可能看到 flag=1 但 data 还是旧值

  → 正确的代码必须显式加内存屏障（mfence/dmb）或使用原子操作
  → 但很多老代码在 x86 上"跑得好好的"，从来没加过屏障
  → 迁到 ARM 后，偶发数据错乱、偶发死锁
```

```c
// 错误示范：在 x86 上工作，在 ARM 上偶发失败
volatile int ready = 0;
int data = 0;

// 线程 A
data = 42;
ready = 1;          // x86: store-store 有序，安全
                    // ARM: 可能先写 ready 再写 data

// 线程 B
while (!ready) { }
assert(data == 42); // ARM 上可能失败
```

```c
// 正确写法：使用 C11 原子或显式屏障
#include <stdatomic.h>
atomic_int ready = 0;
int data = 0;

// 线程 A
data = 42;
atomic_store_explicit(&ready, 1, memory_order_release);

// 线程 B
while (!atomic_load_explicit(&ready, memory_order_acquire)) { }
assert(data == 42);   // 安全
```

::: warn 这类 bug 的排查难度极高
- 只在多核高负载下出现
- 现象是"某个字段偶尔是旧值"，没有报错
- 用 x86 上的压测跑不出来（TSO 掩盖了问题）
- `volatile` 在 C/C++ 里**不是内存屏障**，很多人误以为它是

检测手段：
1. **ThreadSanitizer（TSan）**：`gcc -fsanitize=thread`，能发现数据竞争
2. **在 ARM 上做长稳测试**：跑 72 小时以上的压测
3. **代码审查**：`grep` 所有的 `volatile` 全局变量，检查是否跨线程共享
:::

## 2.2 缓存与 NUMA：能跑但慢的原因

### 2.2.1 缓存行与伪共享

```text
x86-64 缓存行：64 字节（主流）
ARM64 缓存行：64 字节（鲲鹏/飞腾），但也可能是 128 字节

→ 如果代码用手工 padding 优化伪共享，padding 大小按 64 写死的，
  在 128 字节缓存行的机器上就失效了
```

```c
// 错误的 padding（按 64 字节缓存行写死）
struct counter {
    long value;
    char pad[64 - sizeof(long)];   // 凑满 64 字节
};
// 在 128 字节缓存行的机器上，两个 counter 仍在同一行 → 伪共享仍在

// 正确写法
struct counter {
    long value;
    char pad[128];                 // 保险起见用 128
} __attribute__((aligned(128)));
```

```bash
# 查本机缓存行大小
getconf LEVEL1_DCACHE_LINESIZE
# 或
cat /sys/devices/system/cpu/cpu0/cache/index0/coherency_line_size
```

### 2.2.2 NUMA：鲲鹏上必须理解的东西

```text
鲲鹏 920 的 NUMA 结构（4 die 封装）

  一颗 CPU = 4 个 NUMA node
  每个 node：独立的内存控制器 + 16 核（以 64 核型号为例）

  node 内访问延迟：约 100 ns
  跨 node 访问延迟：约 160 ns（1.6 倍）
  跨 socket 访问：更慢

  这意味着：
  如果进程的线程和内存不在同一个 node
  → 每次访存都多 60% 延迟
  → 对数据库这类访存密集型的程序，性能直接掉 30%
```

```bash
# ── 查看 NUMA 拓扑 ──
numactl --hardware
# available: 4 nodes (0-3)
# node 0 cpus: 0 1 2 ... 15
# node 0 size: 32000 MB
# node distances:
# node   0   1   2   3
#   0:  10  16  16  32
#   1:  16  10  32  16
#   2:  16  32  10  16
#   3:  32  16  16  10
# 数字是相对延迟，10 = 本地，16 = 同 socket 跨 die，32 = 跨 socket

# ── 查看进程的 NUMA 分布 ──
numastat -p $(pgrep -f 'java.*app.jar')
# 关键看 per-node 的分配是否均衡，以及 local_node / other_node 的比例

# ── 绑定 CPU 和内存到同一 node ──
numactl --cpunodebind=0 --membind=0 java -jar app.jar
```

::: warn 数据库和 JVM 必须做 NUMA 感知配置
```text
数据库侧
  Oracle:      默认会做 NUMA 感知（_enable_NUMA_optimization）
  达梦:        NUMAPARALLEL / 相关参数，要显式开
  MySQL:       innodb_numa_interleave = ON
  PostgreSQL:  由 OS 的 numa 策略控制

JVM 侧（JDK 10+）
  -XX:+UseNUMA            启用 NUMA 感知的堆分配
  -XX:+AlwaysPreTouch     启动时把所有页都触碰一遍（预分配）
                          → 避免运行中因缺页而分配到错误 node
  -XX:ParallelGCThreads   GC 线程数，按 NUMA 节点数考虑

典型事故
  某系统在鲲鹏上比在 x86 上慢 2.5 倍，
  排查发现：容器没有做 NUMA 绑定，
  且 JVM 没加 AlwaysPreTouch，
  结果堆内存分散在 4 个 node，GC 时跨 node 访问
  → 加 -XX:+AlwaysPreTouch -XX:+UseNUMA 后恢复到 1.2 倍差距
```
:::

### 2.2.3 大页：ARM 上更重要的东西

```text
x86-64 的页大小：4KB（默认），2MB（大页），1GB（巨大页）
ARM64 的页大小：4KB / 16KB / 64KB（编译内核时决定，也可以 4KB）
  麒麟/openEuler 的 ARM 版本：常见 4KB 或 64KB

  如果系统页大小是 64KB
  → 一次缺页要清零 64KB（而不是 4KB）
  → 内存碎片问题更严重
  → 但同时 TLB 命中率更高，整体访存效率可能更好

对数据库的影响
  Oracle/达梦/OceanBase 都推荐开大页（HugePages）
  在 ARM 上：
  ① 先确认 OS 的页大小：getconf PAGE_SIZE
  ② HugePages 的大小（2MB / 512MB / 1GB）
  ③ 配置 /etc/sysctl.conf 的 vm.nr_hugepages
```

```bash
# ── 查页大小 ──
getconf PAGE_SIZE                     # 4096 / 65536
cat /proc/meminfo | grep -i huge

# ── 配置 2MB 大页（以需要 16GB 为例）──
# 16GB / 2MB = 8192 页
echo "vm.nr_hugepages = 8192" >> /etc/sysctl.conf
sysctl -p

# 验证
grep HugePages_Total /proc/meminfo

# ⚠️ 大页是"预留"的，会从可用内存里扣掉
#    如果预留后剩余内存不够 OS 用，系统会 OOM
#    建议：vm.nr_hugepages 按数据库实际需要的 1.1 倍配置
```

::: warn 大页没开，数据库性能会莫名下降
```text
症状：内存明明够，但数据库的 buffer pool 命中率低，
      或者 "free" 命令显示有很多页表占用

原因：
  没开大页时，数据库的共享内存用 4KB 页
  一个 32GB 的 buffer pool = 838 万页
  → 页表项占 838万 × 8字节 = 64MB（还行）
  → 但 TLB 装不下，每次访存都要查页表（多级）
  → 访存延迟显著上升

在 ARM 上这个问题更明显（因为 TLB 相对较小）
```
:::

## 2.3 浮点与数值：静默错误的重灾区

### 2.3.1 浮点结果会不同

```text
IEEE 754 只规定了"结果应该是什么"，没规定"怎么算"
→ 不同的指令集、不同的编译器优化，可能得到不同的末位结果

具体表现
  ① 累加顺序不同 → 结果不同
     (a+b)+c  ≠  a+(b+c)  在浮点下不成立
     → 并行归约（多核求和）的顺序不同，结果不同

  ② FMA（Fused Multiply-Add）
     x86 和 ARM 都支持，但编译器是否生成 FMA 指令不同
     a*b+c 一次算完（更高精度）vs 分开算（两次舍入）

  ③ 超越函数（sin/cos/exp/log）
     不同的 libm 实现，结果可能差 1-2 个 ULP

  ④ 扩展精度中间结果
     x87（x86 老式）用 80 位中间结果，SSE/ARM 用 64 位
```

```text
业务上的影响

  金融对账    分到分的计算结果可能差 1 分钱
              → 大批量汇总后差异放大
  科学计算    迭代 10000 次后误差放大
  报表        汇总数字对不上明细之和
  图计算      PageRank 等迭代算法的收敛点不同
```

::: warn 这不是"精度不够"，是"精度实现不同"
很多人会说"用 BigDecimal 就没事了"。但对：
- 统计类计算（均值、方差、回归）
- 科学计算（仿真、信号处理）
- 机器学习推理

这些场景无法用定点数替代，只能：
1. **接受微小差异**，并且把"允许的误差范围"写进验收标准
2. **用同一套库**（比如统一用某个高精度库，自己在两边都编译）
3. **对账类业务**，把"差异检测"做成常规监控，而不是"保证零差异"

第 6 章会给出一个"容忍度矩阵"的模板。
:::

### 2.3.2 整数与字节序

```text
字节序
  x86-64：小端（little-endian）
  ARM64：可配置，但 Linux 上统一用小端
  LoongArch：小端
  → 这一层基本没问题

整数溢出
  不同架构的 int 都是 32 位，long 都是 64 位（LP64）
  → 没问题

但要注意：某些老代码用 long 假设 32 位（Windows 上是 LLP64）
  → Linux 上 long 是 64 位，Windows 上是 32 位
  → 这个坑在 Windows → Linux 迁移时才有，跨 CPU 不会遇到
```

### 2.3.3 时间精度

```text
时钟源
  x86：TSC（Time Stamp Counter），高精度，但与 CPU 频率绑定
       → 变频时会漂移，需要内核校正
  ARM：ARM Generic Timer（arch_timer），基于固定频率的系统计数器
       → 更稳定，不受变频影响

这对业务的影响
  ① System.nanoTime() / clock_gettime(CLOCK_MONOTONIC) 的精度
     在 ARM 上可能更好，但要确认 OS 选了哪个时钟源
  ② 依赖时间戳排序的分布式系统（如 Snowflake ID）
     行为可能略有不同
```

```bash
# 查当前时钟源
cat /sys/devices/system/clocksource/clocksource0/current_clocksource
# x86 常见：tsc / hpet / acpi_pm
# ARM 常见：arch_sys_counter

# 测试时间精度（跑 100 万次 nanoTime，看最小间隔）
cat > /tmp/ClockTest.java <<'EOF'
public class ClockTest {
    public static void main(String[] a) {
        long min = Long.MAX_VALUE, prev = System.nanoTime();
        for (int i = 0; i < 1_000_000; i++) {
            long now = System.nanoTime();
            long d = now - prev;
            if (d > 0 && d < min) min = d;
            prev = now;
        }
        System.out.println("最小可测间隔: " + min + " ns");
    }
}
EOF
javac /tmp/ClockTest.java && java -cp /tmp ClockTest
```

## 2.4 一个诊断脚本：迁移前扫描二进制

```bash
#!/bin/bash
# scan-binaries.sh —— 扫描一个目录下所有可执行文件和 so，
# 输出架构、glibc 要求、以及是否用了高风险指令
# 用法：./scan-binaries.sh /opt/app

set -u
DIR="${1:-.}"
ARCH=$(uname -m)

echo "本机架构: $ARCH"
echo "本机 glibc: $(ldd --version | head -1 | awk '{print $NF}')"
echo "─────────────────────────────────────────"
printf "%-50s %-10s %-12s %s\n" "文件" "架构" "需要GLIBC" "高风险指令"

find "$DIR" -type f \( -perm -u+x -o -name '*.so*' \) 2>/dev/null | while read -r f; do
    ft=$(file -b "$f" 2>/dev/null)
    case "$ft" in
        *ELF*) ;;
        *) continue ;;
    esac

    a=$(echo "$ft" | grep -o -E 'x86-64|ARM aarch64|LoongArch|Intel 80386' | head -1)
    [ -z "$a" ] && a="unknown"

    glibc=$(objdump -T "$f" 2>/dev/null | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -1)
    [ -z "$glibc" ] && glibc="-"

    risky=""
    if [ "$a" = "x86-64" ]; then
        n=$(objdump -d "$f" 2>/dev/null | grep -c -E 'zmm[0-9]|avx512')
        [ "${n:-0}" -gt 0 ] && risky="AVX512($n)"
    elif [ "$a" = "ARM aarch64" ]; then
        n=$(objdump -d "$f" 2>/dev/null | grep -c -E 'sm4|sha3|sve2')
        [ "${n:-0}" -gt 0 ] && risky="ARM扩展($n)"
    fi

    # 只报"架构不匹配"或"有风险"的
    if [ "$a" != "$ARCH" ] && [ "$a" != "unknown" ]; then
        printf "%-50s %-10s %-12s %s\n" "$f" "$a" "${glibc:-?}" "❌架构不符"
    elif [ -n "$risky" ] || { [ "$glibc" != "-" ] && [ "$(printf '%s\n%s\n' "$glibc" "GLIBC_2.28" | sort -V | head -1)" = "GLIBC_2.28" ] && [ "$glibc" != "GLIBC_2.28" ]; }; then
        printf "%-50s %-10s %-12s %s\n" "$f" "$a" "${glibc:-?}" "⚠️${risky:-glibc偏高}"
    fi
done

echo "─────────────────────────────────────────"
echo "扫描完成。❌ = 必须处理，⚠️ = 需要确认"
```

::: do 把这个脚本用在你的存量系统上
在**老环境**（x86）上跑一遍，你会得到一份"哪些二进制在换平台后会有问题"的清单。这份清单是迁移工作量的第一手依据。

特别注意：
- 清单里 `❌架构不符` 的每一行，都是一次"必须重新编译或找替代"
- `⚠️AVX512` 的行，在海光上要专门验证
- `⚠️glibc偏高` 的行，说明它要求比目标系统更新的 glibc
:::

## 2.5 性能基准：怎么测才可信

### 2.5.1 三类基准与它们的局限

```text
① 硬件基准（如 UnixBench、SPECint）
   用途：横向比较硬件的绝对性能
   局限：与你的业务无关。SPECint 高的机器，跑你的系统不一定快

② 组件基准（如 sysbench、fio、pgbench）
   用途：比较单组件（CPU/磁盘/数据库）的性能
   局限：测的是"理论能力"，不是"业务表现"

③ 业务基准（用真实请求回放）
   用途：唯一能回答"我们的系统在新平台上能不能扛"的方法
   局限：成本高，需要真实的流量数据
```

::: tip 一句话记住
**迁移项目的性能验收，必须用业务基准；组件基准只能用来定位瓶颈。** 用 sysbench 跑出的"CPU 性能下降 25%"，不能推导出"业务响应时间增加 25%"。
:::

### 2.5.2 一个最小可用的业务基准方法

```bash
# ── 方法：记录真实请求，然后回放 ──
# 工具选型
#   HTTP 接口：JMeter / wrk / Vegeta / k6
#   数据库：  自己写脚本，按真实 SQL 和参数比例回放
#   整体：    线上流量镜像（mirror）到新环境

# ── 最小方案：用访问日志构造回放脚本 ──
# 假设 Nginx 日志格式为 combined，能拿到 method/path/耗时/响应大小
awk '{print $6, $7}' access.log | sort | uniq -c | sort -rn | head -50
#   输出：调用次数  方法 路径
#   → 前 50 个路径覆盖了 90% 的请求量（典型的幂律分布）
```

```bash
# ── 用 wrk 做最小压测（按真实比例混合 URL）──
cat > urls.txt <<'EOF'
/api/order/list
/api/order/detail?id=1001
/api/user/profile
/api/report/summary
EOF

# 注意：wrk 一次只能打一个 URL，混合场景要用 Lua 脚本
cat > mix.lua <<'EOF'
urls = {
  {"/api/order/list", 50},        -- 50% 流量
  {"/api/order/detail?id=1001", 30},
  {"/api/user/profile", 15},
  {"/api/report/summary", 5},
}
function request()
  local r = math.random(100)
  local acc = 0
  for _, u in ipairs(urls) do
    acc = acc + u[2]
    if r <= acc then
      return wrk.format("GET", u[1])
    end
  end
end
EOF

wrk -t8 -c200 -d300s -s mix.lua --latency http://new-app:8080
```

### 2.5.3 对比时要注意的六件事

```text
① 数据量要一样
   1000 万行和 100 万行，执行计划完全不同

② 缓存状态要一样
   冷缓存 vs 热缓存，差 10 倍
   → 每次测试前清 cache（重启或 echo 3 > /proc/sys/vm/drop_caches）

③ 并发模型要一样
   wrk 的 200 连接 vs JMeter 的 200 线程，压出来的结果不同

④ 网络路径要一样
   同机房 vs 跨机房，延迟差几十毫秒

⑤ 监控要同步采集
   只看 QPS/TPS 不够，要同时看 CPU、IO、GC、锁等待
   否则"为什么慢"无从分析

⑥ 跑够时间
   至少 10 分钟，覆盖 GC 周期、缓存预热、批处理窗口
   5 分钟的测试经常得出错误的结论
```

```bash
# ── 一个可复用的压测记录模板（CSV）──
cat > bench-record.csv <<'EOF'
平台,场景,数据量,并发,时长,QPS,P50,P95,P99,CPU%,IOwait%,GC次数,备注
x86-8C16G,订单查询,1000万,200,900s,1850,32ms,95ms,180ms,62,3,12,基线
鲲鹏-8C16G,订单查询,1000万,200,900s,1120,55ms,210ms,520ms,71,2,28,未调优
鲲鹏-8C16G,订单查询,1000万,200,900s,1680,36ms,110ms,210ms,63,2,13,调优后
EOF
```

## 2.6 本章小结

六条要带走：

1. **"跑不起来"有三种**：二进制不兼容、指令不支持、glibc 版本不足。三种都要单独查。
2. **`char` 的符号性和 `long double` 的表示是必须确认的 ABI 差异。** 后者会造成数据错误。
3. **ARM 的弱内存序会让 x86 上隐藏的并发 bug 暴露。** 用 TSan 在迁移前扫一遍。
4. **鲲鹏的 NUMA 是大坑。** 数据库和 JVM 都要做 NUMA 绑定 + 大页 + AlwaysPreTouch。
5. **浮点结果会不同，这是物理事实。** 关键是定义"可接受的差异"，而不是追求"零差异"。
6. **性能验收必须用业务基准。** 组件基准只能定位瓶颈，不能作为验收依据。

第一部分（全景与算力）到此结束。下一部分进入操作系统层：国产 OS 的内核、包管理、systemd 有什么不同，以及那些会让部署脚本集体失效的地方。
