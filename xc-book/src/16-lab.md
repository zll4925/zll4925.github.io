<!-- part: 七、收尾 -->

# 第 16 章　从零搭一套信创验证环境（实验）

这一章是动手的。前面十五章讲的所有东西——ARM 的差异、glibc 的坑、KySec 的拦截、达梦的参数、金仓的膨胀、组播的拦截——在这套环境里你都可以自己复现一遍。

::: note 关于硬件的前提
理想情况下你需要一台鲲鹏或飞腾的物理机。但有三个替代方案，按可行性排序：

1. **云上的 ARM 实例。** 各主流云厂商都有鲲鹏/倚天实例，可以按小时计费，装上麒麟或 openEuler 就能用。这是最省事的路。
2. **QEMU 模拟。** 在 x86 机器上模拟 aarch64，性能约为真实硬件的 1/10，但**指令集行为是真的**——SIGILL、原子操作、内存序这些都能验证。慢，但对学习足够。
3. **一台 x86 虚拟机 + openEuler。** 完全放弃"异构"这一维，只练操作系统层、数据库层、中间件层的内容。这是最经济的选择，能覆盖本书 70% 的内容。

下面的实验按"必须做"和"有余力再做"分开标。标 ★ 的是核心，建议一定做完。
:::

## 16.1 实验一 ★：把环境搭起来

### 16.1.1 方案 A：QEMU 模拟 ARM（在 x86 上做）

这是最"低成本体验异构"的方式。缺点很明显：慢。但优点是，当你看到一个 x86 编译的二进制在 ARM 上报 `Illegal instruction`，那个体验是真实的。

**准备（在 x86 Linux 上）：**

```bash
# 安装 QEMU 用户态和系统态
sudo apt install qemu-system-arm qemu-user-static binfmt-support  # Debian/Ubuntu
# 或
sudo dnf install qemu-system-aarch64 qemu-user-static              # RHEL/ openEuler

# 确认 binfmt 已注册（能直接运行 ARM 二进制）
ls /proc/sys/fs/binfmt_misc/ | grep aarch64

# 下载 openEuler 的 aarch64 镜像
# 从 openEuler 官网获取 aarch64 的 qcow2 或 iso
wget https://repo.openeuler.org/openEuler-22.03-LTS/virtual_machine_img/aarch64/openEuler-22.03-LTS.aarch64.qcow2.xz
unxz openEuler-22.03-LTS.aarch64.qcow2.xz
```

**启动虚拟机：**

```bash
#!/bin/bash
# run-arm-vm.sh —— 启动 ARM 虚拟机
qemu-system-aarch64 \
  -M virt -cpu cortex-a72 -smp 4 -m 8192 \
  -drive if=none,file=openEuler-22.03-LTS.aarch64.qcow2,id=hd0 \
  -device virtio-blk-device,drive=hd0 \
  -device virtio-net-device,netdev=net0 \
  -netdev user,id=net0,hostfwd=tcp::2222-:22,hostfwd=tcp::5236-:5236 \
  -nographic \
  -bios /usr/share/qemu-efi-aarch64/QEMU_EFI.fd
```

参数说明：

| 参数 | 作用 | 注意 |
|---|---|---|
| `-M virt` | 虚拟平台类型 | ARM64 通用虚拟平台 |
| `-cpu cortex-a72` | CPU 型号 | 也可以用 `max` 获得更多特性 |
| `-smp 4` | 4 个 vCPU | 模拟很慢，别开太多 |
| `-m 8192` | 8GB 内存 | 跑数据库至少 4GB |
| `hostfwd=2222-:22` | 端口转发 | 从宿主机 `ssh -p 2222` 进 |
| `-nographic` | 无图形 | 串口输出到终端 |

**首次启动后配网络（QEMU user 模式）：**

```bash
# 在 guest 里
ip addr add 10.0.2.15/24 dev eth0
ip link set eth0 up
ip route add default via 10.0.2.2
echo "nameserver 10.0.2.3" > /etc/resolv.conf
```

::: warn QEMU 模拟的三个坑
**坑一：某些指令不被支持会直接崩。** QEMU 的 `cortex-a72` 不支持一些较新的 ARMv8.2 特性（比如 SVE）。如果软件要求 SVE，换成 `-cpu max`。

**坑二：性能差到无法做性能测试。** QEMU 是把每条 ARM 指令翻译成 x86 执行，性能是原生的 1/10 到 1/20。**所以这一章里的性能实验在 QEMU 上没有意义**，只能验证"功能是否正常"。性能要在真机或云上做。

**坑三：数据库装在 QEMU 上会慢到怀疑人生。** 达梦/金仓的初始化可能从 5 分钟变成 1 小时。建议只装一个最小的组件练手，或者干脆跳过数据库部分。
:::

### 16.1.2 方案 B：云上 ARM 实例（推荐）

这是性价比最高的做法。

```text
选型建议：
- 规格：4 vCPU / 16 GB（跑达梦 + TongWeb 够用）
- 系统：openEuler 22.03 LTS 或 麒麟 V10 SP3
- 磁盘：系统盘 40G + 数据盘 100G（数据库要独立盘）
- 台数：2 台（做一次主备实验）
- 时长：按需使用，用完就释放
```

云上有个额外好处：**可以做跨可用区的网络实验**，测真实 RTT 和复制延迟。

### 16.1.3 环境就绪检查 ★

不管用哪个方案，装完系统后先跑一遍这个检查。它同时也是你在真实项目里应该做的第一件事：

```bash
#!/bin/bash
# env-check.sh —— 信创环境基线检查
echo "===== 基础信息 ====="
echo "架构:      $(uname -m)"
echo "内核:      $(uname -r)"
echo "发行版:    $(grep PRETTY_NAME /etc/os-release | cut -d'"' -f2)"
echo "页大小:    $(getconf PAGE_SIZE) 字节"
echo "核数:      $(nproc)"
echo "内存:      $(free -g | awk '/^Mem:/{print $2}') GB"

echo ""
echo "===== CPU 特性（关键：决定能否跑 x86 二进制）====="
lscpu | grep -E 'Model name|Architecture|CPU\(s\)|MHz|BogoMIPS'

echo ""
echo "===== glibc 与编译器 ====="
ldd --version | head -1
gcc --version 2>/dev/null | head -1 || echo "gcc 未安装"

echo ""
echo "===== 安全模块（麒麟特有）====="
if command -v getstatus >/dev/null 2>&1; then
  getstatus
else
  echo "非麒麟系统或无 KySec"
fi
command -v getenforce >/dev/null 2>&1 && getenforce || echo "无 SELinux"

echo ""
echo "===== 大页与 THP ====="
grep -i huge /proc/meminfo
cat /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null

echo ""
echo "===== 包管理器 ====="
command -v dnf >/dev/null && echo "dnf: $(dnf --version | head -1)"
command -v apt >/dev/null && echo "apt: 存在"

echo ""
echo "===== 关键参数（默认值可能和 x86 不同）====="
for p in vm.swappiness vm.overcommit_memory vm.max_map_count \
         net.core.somaxconn net.ipv4.tcp_max_syn_backlog \
         net.ipv4.ip_local_port_range fs.file-max kernel.pid_max; do
  printf "%-32s = %s\n" "$p" "$(sysctl -n $p 2>/dev/null)"
done

echo ""
echo "===== 文件句柄限制（注意：来自 systemd unit，不是 limits.conf）====="
ulimit -n
```

把输出存下来。**这就是你的第一份"环境指纹"**，后面每次出问题都可以和它对比。

在当前这台机器上先跑一遍，看看输出长什么样。这一步的意义是：**你会发现自己对这台机器的了解比想象中少**——很多人第一次看到 `PAGE_SIZE = 65536` 时是惊讶的。

## 16.2 实验二 ★：让一个 x86 二进制失败

这个实验的目的是亲眼看到"异构"这三个字意味着什么。

**在 x86 机器上准备好东西：**

```bash
# 写一个最简单的 C 程序
cat > hello.c <<'EOF'
#include <stdio.h>
#include <stdatomic.h>

int main(void) {
    atomic_long counter = 0;
    for (int i = 0; i < 1000000; i++) {
        atomic_fetch_add(&counter, 1);
    }
    printf("counter = %ld\n", atomic_load(&counter));
    return 0;
}
EOF

# 用 x86 编译（注意：不加 -latomic，在 x86 上也能过，因为 x86 有原生指令）
gcc -O2 -o hello-x86 hello.c
file hello-x86
# 输出：ELF 64-bit LSB executable, x86-64 ...

# 在 ARM 机器上试试运行它
scp hello-x86 root@arm-host:/tmp/
ssh root@arm-host /tmp/hello-x86
```

**你会看到什么：**

```text
-bash: /tmp/hello-x86: cannot execute binary file: Exec format error
```

这是最"友好"的一种失败——exec format error，一眼就知道架构不对。

**但现实中的失败往往不是这一种。** 下面三种更难，因为它们的报错信息不会直接告诉你"架构不对"。

### 16.2.1 第二种失败：glibc 版本不够

**在较新的 x86 系统上编译，在较老的 ARM 系统上运行：**

```bash
# 在 x86 上（glibc 2.35）
gcc -O2 -o hello-new hello.c

# 检查它需要哪些 glibc 符号版本
objdump -T hello-new | grep GLIBC_ | sed 's/.*GLIBC_//' | sort -V -u
# 可能输出：2.2.5  2.34

# 在 ARM 上（glibc 2.28）
# 需要先用交叉编译器编出 ARM 版本，才能测出这个错误
aarch64-linux-gnu-gcc -O2 -o hello-arm hello.c
scp hello-arm root@arm-host:/tmp/
ssh root@arm-host /tmp/hello-arm
# 输出：/tmp/hello-arm: /lib64/libc.so.6: version `GLIBC_2.34' not found
```

**这个错误信息比上一个有用，但也容易误导**——很多人会想"那就装个新 glibc"，然后升级 glibc 把系统搞崩。glibc 是系统的地基，不能随便升级。

正确做法只有两条：
1. 在目标系统上编译（或者用目标系统的 Docker 镜像编译）
2. 静态链接（`-static`），但会失去 NSS 等动态特性

### 16.2.2 第三种失败：指令集不支持（SIGILL）

这是最阴险的一种。**二进制能加载、能开始执行，然后在某条指令上突然崩溃。**

```bash
# 在 x86 上写一个用 AVX2 的版本
cat > simd.c <<'EOF'
#include <immintrin.h>
#include <stdio.h>

int main(void) {
    __m256i a = _mm256_set1_epi32(7);
    __m256i b = _mm256_set1_epi32(6);
    __m256i c = _mm256_mullo_epi32(a, b);
    int out[8];
    _mm256_storeu_si256((__m256i*)out, c);
    printf("%d\n", out[0]);
    return 0;
}
EOF

gcc -mavx2 -O1 -o simd-x86 simd.c
./simd-x86     # 42

# 想看 ARM 上会发生什么？——它根本编译不过
aarch64-linux-gnu-gcc -mavx2 -O1 -o simd-arm simd.c
# error: unrecognized command-line option '-mavx2'
```

**这个例子的价值在于：它证明了 AVX 相关的代码是"硬阻塞"**——不是性能问题，是编译都过不去。所以前期的代码扫描（第 11 章的 `precheck.sh`）里那条 `grep -rn "immintrin\|emmintrin"` 是非常必要的。

如果 Intel 的 intrinsics 只是少量用（比如几个位运算），可以用 `sse2neon` 这个头文件把它映射到 NEON：

```bash
git clone https://github.com/DLTcollab/sse2neon.git
# 编译时把 -msse2 换成 -I sse2neon/ 并 -include sse2neon.h
```

但如果是大量使用（比如视频编解码、加密算法），重写或用库里现成的 ARM 实现（很多库已经内置了 NEON 路径，只是需要打开开关）。

### 16.2.3 第四种失败：原子操作链接失败

这是 ARM 上最经典的编译错误。

```bash
# 在 ARM 上编译（不加 -latomic）
aarch64-linux-gnu-gcc -O2 -o hello hello.c
# 链接阶段报错：
# undefined reference to `__atomic_fetch_add_8'
# undefined reference to `__atomic_load_8'

# 加上 -latomic 就好了
aarch64-linux-gnu-gcc -O2 -o hello hello.c -latomic
```

**为什么 x86 不报错而 ARM 报错？**

因为 x86 有 `LOCK XADD` 这样的原生指令可以直接完成 8 字节原子加。ARMv8.0 没有对应的单条指令（ARMv8.1 才有 LSE 原子指令），所以编译器要生成一段 `ldaxr/stlxr` 的重试循环，这段代码在 `libatomic` 里。不链这个库就找不到。

```bash
# 检查 CPU 是否支持 LSE（ARMv8.1 的原子指令）
grep -o 'atomics' /proc/cpuinfo | head -1
# 有输出说明支持 LSE，编译器可以生成更高效的代码

# 显式开启 LSE 优化
gcc -march=armv8.1-a+lse ...
```

::: tip 这个实验的真正收获
你做完这四个实验会发现：**同一个"编译失败"，背后是四种完全不同的原因，需要四种完全不同的解法。**

- exec format error → 架构不对，重编
- GLIBC_x.yy not found → 环境不匹配，换编译环境
- unrecognized option / SIGILL → 指令集不存在，改代码
- undefined reference to __atomic → 缺库，加链接参数

**在真实项目里，一个 200 个二进制包的清单，你需要逐个判断它属于哪一类。** 这就是第 4 章讲的"三种跑不了"的实践版本。
:::

## 16.3 实验三 ★：KySec 拦截"明明有执行权限"

这个实验只能在麒麟上做。它是"国产系统特有"这个说法最具体的体现。

**准备：**

```bash
# 1. 确认 KySec 状态
getstatus
# kysec status: enabled
# exectl      : enforcing     ← 关键：enforcing 表示强制执行白名单

# 2. 随便写一个脚本
cat > /opt/test.sh <<'EOF'
#!/bin/bash
echo "hello from kysec test"
EOF
chmod +x /opt/test.sh

# 3. 运行它
/opt/test.sh
```

**预期结果（在 enforcing 模式下）：**

```text
-bash: /opt/test.sh: Permission denied
```

奇怪的是：`ls -l /opt/test.sh` 明明显示 `-rwxr-xr-x`。

```bash
# 4. 确认权限确实有
ls -l /opt/test.sh
id
# 你是 root，文件有 x 位，但还是 Permission denied
```

**这就是 KySec 的"可执行完整性控制"。** 它和 SELinux 不一样，不是基于标签和上下文，而是基于"这个可执行文件是否被签名/在白名单里"。

**验证是 KySec 干的（而不是别的）：**

```bash
# 方法一：临时关掉再看
setstatus exectl disable
/opt/test.sh
# hello from kysec test        ← 成功了

setstatus exectl enable
/opt/test.sh
# Permission denied             ← 又失败了

# 方法二：查 KySec 的日志
journalctl -t kysec | tail -20
# 或
cat /var/log/kysec/*.log 2>/dev/null | tail -20
```

**解法（三种，按推荐顺序）：**

```bash
# 解法一：把路径加入白名单（推荐）
kysec-cli whitelist add /opt/test.sh
# 或按目录加
kysec-cli whitelist add /opt/app/bin/

# 解法二：对该应用关闭完整性控制（范围更大，谨慎）
# 在 /etc/kysec/kysec.conf 里调整策略

# 解法三：整个系统的 exectl 设为 disable（不推荐，等保会扣分）
setstatus exectl disable
```

::: warn 这个实验最常见的真实版本
真实项目里不是 `test.sh`，而是：

**场景一：** 应用启动脚本在 `/opt/app/start.sh`，部署上线后 `systemctl start app` 报 `Permission denied`。运维第一反应是 `chmod 777`（无效），第二反应是 `setenforce 0`（无效），第三反应是怀疑 SELinux 配置（其实麒麟用的是 KySec）。折腾两小时。

**场景二：** 数据库的 `dmserver` 二进制被替换成新版本（打补丁），替换后起不来，报 `Permission denied`。因为新文件不在白名单里。

**场景三：** KySec 在系统升级或重启后策略被重置成 enforcing，原来能跑的应用全部报 Permission denied。**这是最危险的一种，因为它在"什么都没改"的情况下发生。**

所以第 13 章的监控清单里有一条"KySec 状态要监控"——就是为了抓场景三。
:::

## 16.4 实验四 ★：数据库的三个"静默错"

这个实验在任何一台机器上都能做（x86 也行），因为它验证的是**数据库行为**，不是平台行为。但它验证的是本书里代价最高的三类问题。

以达梦为例（金仓/PG 类似，差异在注释里标出）。

### 16.4.1 建测试表

```sql
-- 为实验建一个 schema
CREATE USER LAB IDENTIFIED BY "Lab@12345";
GRANT DBA TO LAB;

-- 用 LAB 登录后建表
CREATE TABLE t_date_test (
  id        INT PRIMARY KEY,
  biz_date  DATE,           -- 模拟从 Oracle 迁来的 DATE
  note      VARCHAR(200)
);

CREATE TABLE t_num_test (
  id        INT PRIMARY KEY,
  amount    NUMBER(18,2),   -- 模拟无精度 NUMBER 被映射成这个
  fee_rate  NUMBER(10,4)
);

CREATE TABLE t_null_test (
  id        INT PRIMARY KEY,
  remark    VARCHAR(100)    -- Oracle 里 '' = NULL
);
```

### 16.4.2 陷阱一：DATE 丢时分秒

**这是整个信创迁移里最高频、最贵的一个坑。**

```sql
-- 插入带时间的值
INSERT INTO t_date_test VALUES
  (1, TO_DATE('2024-06-11 14:23:07', 'YYYY-MM-DD HH24:MI:SS'), 'first'),
  (2, TO_DATE('2024-06-11 09:15:33', 'YYYY-MM-DD HH24:MI:SS'), 'second');

-- 查出来看看
SELECT id, biz_date FROM t_date_test;

-- 达梦的 DATE 只有年月日：
-- 1  2024-06-11
-- 2  2024-06-11

-- 你以为存进去了，实际上时间丢了，而且 INSERT 不报错

-- 验证：看时间部分
SELECT id, TO_CHAR(biz_date, 'YYYY-MM-DD HH24:MI:SS') FROM t_date_test;
-- 1  2024-06-11 00:00:00      ← 时间变成 0 了
```

**正确做法：**

```sql
-- 用 TIMESTAMP(0) 而不是 DATE
CREATE TABLE t_date_ok (
  id        INT PRIMARY KEY,
  biz_date  TIMESTAMP(0)
);

INSERT INTO t_date_ok VALUES
  (1, TO_TIMESTAMP('2024-06-11 14:23:07', 'YYYY-MM-DD HH24:MI:SS'));

SELECT id, TO_CHAR(biz_date, 'YYYY-MM-DD HH24:MI:SS') FROM t_date_ok;
-- 1  2024-06-11 14:23:07      ← 正确
```

::: note 各家差异
- **Oracle**：`DATE` = 年月日时分秒（是的，Oracle 的 DATE 含时间，这是最反直觉的地方）
- **达梦**：`DATE` = 年月日（不含时间）；`TIMESTAMP` = 含时间；`DATETIME` = 含时间
- **金仓/PG**：`date` = 年月日；`timestamp` = 含时间（无时区）；`timestamptz` = 含时区
- **MySQL**：`DATE` = 年月日；`DATETIME` = 含时间

所以从 Oracle 迁到任何一家，**`DATE` 都必须映射成 `TIMESTAMP`/`DATETIME`**。

这个错误在迁移工具里通常表现为"映射规则按类型名匹配"，`DATE` → `DATE`，一一对应，看起来毫无问题。**必须人工介入修改映射规则。**
:::

### 16.4.3 陷阱二：NUMBER 精度截断

```sql
-- 场景：手续费率 0.0025，计算出的手续费是 4 位小数
-- Oracle 里 NUMBER 无精度定义时有 38 位有效数字，中间结果不丢
-- 迁到达梦被映射成 NUMBER(18,2)，只有 2 位小数

INSERT INTO t_num_test VALUES (1, 10000.00, 0.0025);

-- 模拟计算：金额 × 费率 = 手续费
SELECT id, amount, fee_rate,
       amount * fee_rate                    AS raw_fee,
       ROUND(amount * fee_rate, 2)          AS rounded_fee
FROM t_num_test;

-- 如果 fee_rate 列是 NUMBER(10,2)，0.0025 会被存成 0.00
-- 结果金额全变 0 —— 这是最严重的情况

-- 正确：费率列必须有足够的小数位
-- fee_rate NUMBER(10,6)
```

**一个可复现的精度累积误差实验：**

```sql
-- 用 2 位小数做中间计算，误差会累积
CREATE TABLE t_calc (id INT, v NUMBER(10,2));

INSERT INTO t_calc VALUES (1, ROUND(10000 * 0.0025, 2));  -- 25.00
INSERT INTO t_calc VALUES (2, ROUND(10000 * 0.0025, 2));  -- 25.00
-- ... 假设 100 笔

-- 如果真实计算是 10000 * 0.0025 = 25.00 精确
-- 没问题

-- 但如果费率是 0.00253，金额 9876.54：
-- 真实：9876.54 * 0.00253 = 24.99574...  → 四舍五入 25.00
-- 2 位截断：0.00 * 9876.54 = 0.00        ← 灾难
```

**排查方法：**

```sql
-- 找出所有"无精度 NUMBER"迁过来后有风险的列
-- 先看实际数据的最大小数位数
SELECT MAX(LENGTH(SUBSTR(TO_CHAR(amount - FLOOR(amount)), 3))) AS max_decimals
FROM t_num_test;

-- 更可靠：直接找小数位超过 2 的数据
SELECT COUNT(*) FROM t_num_test
WHERE amount <> ROUND(amount, 2);
```

### 16.4.4 陷阱三：`''` 与 NULL

```sql
-- 在 Oracle 里：'' 就是 NULL，两者完全等价
-- 在达梦/PG 里：'' 是空字符串，不等于 NULL

INSERT INTO t_null_test VALUES (1, '');      -- 空串
INSERT INTO t_null_test VALUES (2, NULL);    -- NULL

-- 统计
SELECT COUNT(*) AS total FROM t_null_test;                          -- 2

-- Oracle 语义：两个都是 NULL
SELECT COUNT(*) AS null_count FROM t_null_test WHERE remark IS NULL;
-- Oracle：2
-- 达梦/PG：1        ← 空串不算 NULL

-- 这个差异直接导致"迁移后数据条数对不上"
SELECT COUNT(*) FROM t_null_test WHERE remark = '';
-- Oracle：0（因为 '' = NULL，永远不成立）
-- 达梦/PG：1
```

**这个差异为什么麻烦：**

1. **`IS NULL` 查询结果变了**。原来统计"没有备注"的记录数，Oracle 是 2，达梦是 1。
2. **唯一索引行为变了**。Oracle 里多个 NULL 不冲突，迁到金仓后如果数据被转成空串，唯一索引会冲突。
3. **应用代码里的 `if (str == null)` 判断失效**。从库里读出来是 `""` 而不是 `null`，走不到 null 分支。
4. **`NVL(remark, 'x')` 不再生效**。因为 `remark` 是 `''` 不是 NULL。

```sql
-- 迁移后的兼容写法（如果你必须保持 Oracle 语义）
SELECT * FROM t_null_test WHERE remark IS NULL OR remark = '';

-- 或者在迁移时统一转换
UPDATE t_null_test SET remark = NULL WHERE remark = '';
```

::: do 动手试试：三重对比实验
给三个表各插入 1000 行"看起来正常"的数据，然后跑校验脚本，看能发现几个问题。

```sql
-- 造数据（含各种边界）
INSERT INTO t_date_test
SELECT LEVEL, TO_DATE('2024-06-11 14:23:07','YYYY-MM-DD HH24:MI:SS') + LEVEL/86400, 'd'||LEVEL
FROM DUAL CONNECT BY LEVEL <= 1000;

INSERT INTO t_null_test
SELECT LEVEL, CASE WHEN MOD(LEVEL,3)=0 THEN '' ELSE 'v'||LEVEL END FROM DUAL CONNECT BY LEVEL <= 1000;

-- 校验：时间部分是否都丢了
SELECT COUNT(*) FROM t_date_test WHERE biz_date <> TRUNC(biz_date);
-- 应该等于 1000（如果 DATE 类型存不下时间，这条会返回 0 或报错）

-- 校验：空串数量
SELECT COUNT(*) FROM t_null_test WHERE remark = '';
SELECT COUNT(*) FROM t_null_test WHERE remark IS NULL;
-- 两者相加应该等于 1000
```
:::

## 16.5 实验五 ★：索引缺失让计划从索引扫变全表

这个实验在第 14 章的事故里出现过，值得亲手复现一次。

**造两套环境，一套有索引一套没有：**

```sql
-- 建一张 500 万行的表（可以用 CONNECT BY 快速生成）
CREATE TABLE t_big (
  id      INT PRIMARY KEY,
  cust_id INT,
  amount  NUMBER(18,2),
  c_time  TIMESTAMP(0)
);

INSERT INTO t_big
SELECT LEVEL, MOD(LEVEL, 10000), ROUND(DBMS_RANDOM.VALUE(1,10000),2),
       TO_TIMESTAMP('2024-01-01','YYYY-MM-DD') + LEVEL/86400
FROM DUAL CONNECT BY LEVEL <= 5000000;

COMMIT;

ANALYZE TABLE t_big COMPUTE STATISTICS;

-- 无索引时，查某个客户的数据
EXPLAIN SELECT * FROM t_big WHERE cust_id = 1234;
-- 预期：全表扫描（TABLE SCAN）
-- 实际耗时（换成 SELECT COUNT(*) 测量）

-- 建索引
CREATE INDEX idx_cust ON t_big(cust_id);
ANALYZE TABLE t_big COMPUTE STATISTICS;

EXPLAIN SELECT * FROM t_big WHERE cust_id = 1234;
-- 预期：索引扫描（INDEX RANGE SCAN）
```

**关键洞察：在小数据量下，两者没区别。**

```sql
-- 用 1 万行的小表做同样的对比
CREATE TABLE t_small AS SELECT * FROM t_big WHERE id <= 10000;
ANALYZE TABLE t_small COMPUTE STATISTICS;

-- 无索引时
SELECT COUNT(*) FROM t_small WHERE cust_id = 1234;
-- 耗时：可能是 0.005 秒

-- 有索引时
-- 耗时：可能是 0.004 秒
-- 差 1 毫秒，看不出来
```

这就是第 14 章那个事故的根源：**测试环境 1 万行，全表扫描也是毫秒级，所以缺索引完全测不出来。生产 800 万行，全表扫描是 30 秒，12 个并发就把数据库打死了。**

**所以测试环境的数据量必须同量级。** 这个实验是你用来向管理层证明这一点的最好材料——把两个耗时数字并排放在一张表里。

| 数据量 | 无索引耗时 | 有索引耗时 | 差异 |
|---|---|---|---|
| 1 万行 | 0.005 s | 0.004 s | 看不出来 |
| 100 万行 | 0.8 s | 0.006 s | 133 倍 |
| 500 万行 | 4.2 s | 0.007 s | 600 倍 |

**再看一个更隐蔽的：索引存在但没被用上。**

```sql
-- 索引在 cust_id 上（INT 类型）
-- 但查询时传了字符串
SELECT * FROM t_big WHERE cust_id = '1234';

-- 某些数据库会做隐式类型转换，导致索引失效
-- 在大表上这是灾难
EXPLAIN SELECT * FROM t_big WHERE cust_id = '1234';
-- 如果显示 TABLE SCAN 而不是 INDEX SCAN，就是这个问题
```

**规避方法：**

```sql
-- 查字段类型，确认应用传参的类型一致
SELECT column_name, data_type FROM user_tab_columns WHERE table_name='T_BIG';

-- 金仓/PG 里可以查看是否有隐式转换
EXPLAIN (VERBOSE, COSTS) SELECT * FROM t_big WHERE cust_id = '1234';
-- 如果出现 ::integer 之类的转换，说明有隐式转换
```

## 16.6 实验六 ★：排序内存不足导致落盘

这是第 11 章 DM-0042 的复现版。

**准备一张需要大量排序的表：**

```sql
CREATE TABLE t_sort AS
SELECT LEVEL AS id, MOD(LEVEL, 1000) AS grp,
       RPAD('x', 200, 'y') AS payload,
       ROUND(DBMS_RANDOM.VALUE(1,100000),2) AS val
FROM DUAL CONNECT BY LEVEL <= 2000000;

ANALYZE TABLE t_sort COMPUTE STATISTICS;
```

**执行一个需要全排序的查询：**

```sql
-- 按非索引列排序全表 + 聚合
SELECT grp, COUNT(*), SUM(val)
FROM (
  SELECT grp, val FROM t_sort ORDER BY payload, val
)
GROUP BY grp;
```

**监控临时表空间使用（另开一个会话）：**

```sql
-- 达梦：查临时表空间使用
SELECT NAME,
       TOTAL_SIZE*PAGE/1024/1024 AS TOTAL_MB,
       (TOTAL_SIZE-FREE_SIZE)*PAGE/1024/1024 AS USED_MB
FROM V$TABLESPACE WHERE NAME LIKE '%TEMP%';

-- 或看会话级的临时段
SELECT * FROM V$TEMPSEG_USAGE;
```

**观察结果：临时表空间使用量会飙到几百 MB 甚至几 GB。**

**调整参数：**

```sql
-- 保存当前值
SELECT PARA_NAME, PARA_VALUE FROM V$DM_INI
WHERE PARA_NAME IN ('SORT_BUF_SIZE','HJ_BUF_SIZE','TEMP_SIZE');

-- SORT_BUF_SIZE 默认 8（单位 MB），调到 128
SP_SET_PARA_VALUE(1, 'SORT_BUF_SIZE', 128);

-- HJ_BUF_SIZE 默认 8 或 32，调到 256
SP_SET_PARA_VALUE(1, 'HJ_BUF_SIZE', 256);

-- 这些参数需要重启才完全生效
-- 部分参数可以在会话级临时设置（不重启测试）
SET SORT_BUF_SIZE = 128;
```

**重跑查询，再观察临时表空间。**

**注意：这不是"调大就一定好"。**

```text
SORT_BUF_SIZE 是"每个会话"的排序内存

并发 200 个会话 × 128MB = 25.6 GB

如果机器只有 32GB 内存，调大会直接把系统打到 swap
```

**所以正确的方法是先搞清楚"多少个并发会话会同时做排序"**，再定这个值。生产上的经验算法：

```text
可用内存 × 0.3 ÷ 最大并发排序会话数 = 单个会话可用的排序内存

例：64GB × 0.3 ÷ 200 = 96 MB
```

这个数字才是安全的 `SORT_BUF_SIZE`。

::: warn 这个实验最值钱的部分
不是"调大参数让查询变快"，而是**"观察调大参数之后，系统的其他部分发生了什么"**。

做完这个实验再跑一次系统监控，看内存、swap、其他会话的响应时间。你会发现：把 `SORT_BUF_SIZE` 调到 512 的那个瞬间，查询快了 4 倍，但别的查询全慢了——因为内存被排序吃光了。

**参数调优的本质是资源分配，不是单点优化。** 这句话在书上看是理解，在这里做是体会。
:::

## 16.7 实验七 ★：JVM 在 ARM 上到底哪里不一样

这个实验需要装一个 JDK（ARM 版）和一个简单的 Spring Boot 应用。如果没有应用，用一个死循环 + 内存分配的小程序也能看到效果。

### 16.7.1 看 GC 线程数怎么算出来的

**在 x86 上：**

```bash
java -XX:+PrintFlagsFinal -version 2>/dev/null | grep -i "ParallelGCThreads\|ConcGCThreads"

# 典型输出（8 核）：
# uintx ParallelGCThreads = 8
# uintx ConcGCThreads     = 2
```

**在 ARM 上（同样 8 核）：**

```bash
java -XX:+PrintFlagsFinal -version 2>/dev/null | grep -i "ParallelGCThreads"
# 可能是不同的值——因为 GC 线程的计算公式依赖 CPU 的"感知能力"
```

**这个差异是第 0 章那个"9 天事故"的根因之一**：GC 线程数算少了，导致 GC 并行度不够，Minor GC 频率上升，最终导致吞吐下降。

**显式指定（在国产平台上这是推荐做法）：**

```bash
java -XX:ParallelGCThreads=8 \
     -XX:ConcGCThreads=2 \
     -jar app.jar
```

经验公式：

```text
ParallelGCThreads = min(核数, 8 + (核数 - 8) * 5 / 8)
  8 核  → 8
  16 核 → 13
  32 核 → 23
  64 核 → 43

ConcGCThreads ≈ ParallelGCThreads / 4
```

### 16.7.2 看代码缓存够不够

**ARM 上 JIT 生成的机器码比 x86 大 10–30%**（因为 ARM 是定长指令，且寄存器更多、指令更细）。

```bash
# 启动应用后，查看代码缓存使用
jcmd <pid> Compiler.codecache

# 输出示例：
# CodeCache: size=245760Kb used=186432Kb max_used=201344Kb free=59327Kb
#  bounds [0x... , 0x... , 0x...]
#  total_blobs=5821 nmethods=5412 adapters=324
#  compilation: enabled

# 如果 used 接近 size，说明代码缓存快满了
# 满了之后 JVM 会停止 JIT，全部退化成解释执行 → 性能断崖
```

**观察"代码缓存满了"的症状：**

```bash
# 1. 看 GC 日志里的 code cache 相关行
-Xlog:codecache+sweep*=info

# 2. 看有没有 "CodeCache is full. Compiler has been disabled"
grep -i "codecache is full" /path/to/app.log
```

**解，在 ARM 上直接给够：**

```bash
-XX:ReservedCodeCacheSize=512m
-XX:InitialCodeCacheSize=128m
```

### 16.7.3 一个全面的 ARM 友好 JVM 参数模板

```bash
java \
  # 内存
  -Xms8g -Xmx8g \
  -XX:MaxMetaspaceSize=512m \
  -XX:MaxDirectMemorySize=512m \
  # 代码缓存（ARM 要大）
  -XX:ReservedCodeCacheSize=512m \
  -XX:InitialCodeCacheSize=128m \
  # GC（G1 在 ARM 上表现稳定，ZGC 需 JDK 17+）
  -XX:+UseG1GC \
  -XX:MaxGCPauseMillis=200 \
  -XX:ParallelGCThreads=13 \
  -XX:ConcGCThreads=3 \
  -XX:InitiatingHeapOccupancyPercent=45 \
  # 大页与预触
  -XX:+UseTransparentHugePages \
  -XX:+AlwaysPreTouch \
  # NUMA（多 die CPU 上生效）
  -XX:+UseNUMA \
  # 故障诊断
  -XX:+HeapDumpOnOutOfMemoryError \
  -XX:HeapDumpPath=/data/dump/ \
  -Xlog:gc*:file=/data/logs/gc.log:time,uptime,level,tags:filecount=10,filesize=50m \
  # 崩溃时保留现场
  -XX:+CreateCoredumpOnCrash \
  -jar app.jar
```

**容器环境还要改：**

```bash
# 容器里不要用 -Xmx，用百分比（让 JVM 读 cgroup 限额）
-XX:MaxRAMPercentage=70 \
-XX:InitialRAMPercentage=70 \

# 确认容器感知生效
java -XX:+PrintFlagsFinal -version | grep UseContainerSupport
# bool UseContainerSupport = true     ← 必须是 true
java -XshowSettings:system -version 2>&1 | head -20
# 能看到 cgroup 的内存和 CPU 限额被正确识别
```

::: warn 容器里最危险的一个组合
```yaml
# k8s deployment
resources:
  limits:
    memory: "4Gi"        # 没设 requests，或者 requests < limits
```
```bash
java -Xmx3500m -jar app.jar    # 手动指定了 -Xmx
```

这个组合的风险：`-Xmx3500m` 加上 Metaspace、DirectMemory、CodeCache、线程栈、JNI 原生内存，总数很容易超过 4Gi → **容器被 OOMKilled**，而 JVM 自己完全不知道（因为它以为还有 500MB 空间，实际上把这 500MB 用在了堆外）。

正确的做法：**用 `MaxRAMPercentage` 而不是 `-Xmx`**，让 JVM 自己按 cgroup 限额计算，并把百分比控制在 70% 以下。
:::

## 16.8 实验八 ★：优雅停机缺失，请求被掐断

这个实验不需要数据库，一个简单的 HTTP 服务就够。

**写一个"处理很慢"的服务：**

```python
# slow_server.py —— 每个请求耗时 3 秒
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(3)                     # 模拟业务处理
        body = b"done\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass

HTTPServer(("0.0.0.0", 8080), H).serve_forever()
```

**测试一：强制停止（默认行为）**

```bash
python3 slow_server.py &
PID=$!

# 发起 10 个并发请求，每个 3 秒
for i in $(seq 10); do
  curl -s -o /dev/null -w "req$i: %{http_code} %{time_total}s\n" http://127.0.0.1:8080/ &
done

# 1 秒后直接 kill
sleep 1
kill -9 $PID
wait
```

**预期结果：**

```text
req1: 000 1.002s     ← 000 表示连接被断开，请求失败
req2: 000 1.003s
req3: 000 1.001s
...
```

**10 个请求全部失败。** 这就是"重启一次，用户看到一堆错误"的机制。

**测试二：优雅停止**

```python
# slow_server_graceful.py
import signal, time, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

active = 0
lock = threading.Lock()
shutting_down = False

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        global active
        if shutting_down:
            self.send_response(503); self.end_headers(); return
        with lock: active += 1
        try:
            time.sleep(3)
            body = b"done\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            with lock: active -= 1
    def log_message(self, *a): pass

srv = ThreadingHTTPServer(("0.0.0.0", 8080), H)

def on_term(signum, frame):
    global shutting_down
    shutting_down = True                  # 1. 停止接收新请求
    print(f"收到 SIGTERM，等待 {active} 个在途请求完成...")
    def wait_drain():
        while True:
            with lock:
                if active == 0: break
            time.sleep(0.2)
        print("排水完成，退出")
        srv.shutdown()
    threading.Thread(target=wait_drain, daemon=True).start()

signal.signal(signal.SIGTERM, on_term)
srv.serve_forever()
```

**再测一次：**

```bash
python3 slow_server_graceful.py &
PID=$!

for i in $(seq 10); do
  curl -s -o /dev/null -w "req$i: %{http_code} %{time_total}s\n" http://127.0.0.1:8080/ &
done

sleep 1
kill -TERM $PID      # 注意：不是 -9
wait
```

**预期结果：**

```text
req1: 200 3.004s
req2: 200 3.002s
...
（全部成功，只是耗时 3 秒而不是立刻返回）
```

**这就是"排水窗口"的价值。** 用户侧看到的是"慢了一点"，不是"操作失败"。

**把这个理解搬到真实系统上：**

| 环境 | 强制停止 | 优雅停止 |
|---|---|---|
| Spring Boot | 默认（Spring Boot 2.3+ 可配 `server.shutdown=graceful`） | `server.shutdown=graceful` |
| Tomcat | `shutdown.sh` 默认可能是强制 | 检查 `Server` 的 `port` 和 `shutdown` 属性 |
| TongWeb | 管理台"强制停止" | 管理台"优雅停止"，需确认默认值 |
| K8s Pod | `terminationGracePeriodSeconds` 到点后 SIGKILL | `preStop` + 合理宽限期 |
| 负载均衡 | 直接摘除 | 先摘流，等排水窗口，再停应用 |

**K8s 里的完整顺序：**

```yaml
spec:
  terminationGracePeriodSeconds: 60
  containers:
    - name: app
      lifecycle:
        preStop:
          exec:
            # 关键：这 15 秒是给 kube-proxy 更新 iptables 和 LB 摘流的时间
            command: ["sh", "-c", "sleep 15"]
      # 应用侧要能响应 SIGTERM 并在 45 秒内完成排水
```

## 16.9 实验九 ★：做一个"会静默失效"的监控项

这个实验的目的是让你**亲眼看到"配了但不告警"**。这是第 13 章的核心警示。

**写一个看起来完全合理的磁盘监控：**

```bash
#!/bin/bash
# disk-mon-broken.sh —— 一个有 bug 的监控脚本
THRESHOLD=80

USAGE=$(df -h /data | tail -1 | awk '{print $5}' | tr -d '%')

if [ "$USAGE" -gt "$THRESHOLD" ]; then
  echo "ALERT: /data usage ${USAGE}%"
  exit 2
fi
echo "OK: /data usage ${USAGE}%"
exit 0
```

看起来没问题。但实际上有几个隐患：

**隐患一：`df -h` 的输出在文件系统名很长时会换行。** 如果 `/data` 挂载的设备名很长（比如 `/dev/mapper/vg-data-lv`），`df -h` 会在第一行放设备名，第二行放数字。这时 `tail -1` 拿到的可能是数字行也可能不是，取决于具体情况。

```bash
# 更可靠：用 -P（POSIX 格式，强制单行）
df -P /data | tail -1 | awk '{print $5}' | tr -d '%'

# 或者直接指定列
df -h --output=pcent /data | tail -1 | tr -d '% '
```

**隐患二：文件系统不存在时脚本"静默通过"。**

```bash
# 如果 /data 没挂载
df -h /data 2>&1
# df: /data: No such file or directory

USAGE=$(df -h /data | tail -1 | awk '{print $5}' | tr -d '%')
# USAGE = 空字符串（或者 "No" 之类）

[ "" -gt 80 ] 2>/dev/null
# 报错被吞掉，退出码非 0
# 整个 if 不成立，走到 else，输出 "OK"
```

**结果：磁盘没挂载（这在生产上是重大故障），监控报 OK。**

这就是"静默失效"的典型形态：**监控本身出问题的时候，它不报错，它报正常。**

**隐患三：撑满到 100% 后 `df` 的数值格式变了。** 有些实现在 100% 时会显示 `100%`，有些会显示 `-`（无法计算）。后者会让 `tr -d '%'` 得到 `-`，`[ "-" -gt 80 ]` 报错，又静默通过。

**改进后的版本：**

```bash
#!/bin/bash
# disk-mon-fixed.sh —— 修好之后的监控脚本
set -uo pipefail

THRESHOLD=${1:-80}
MOUNT=${2:-/data}
EXIT=0

# 1. 先检查挂载点存在且真的是个挂载点
if ! mountpoint -q "$MOUNT" 2>/dev/null; then
  echo "CRITICAL: $MOUNT 不是挂载点或不存在"
  exit 2
fi

# 2. POSIX 格式解析，明确取第 5 列
LINE=$(df -P "$MOUNT" 2>/dev/null | tail -1)
if [ -z "$LINE" ]; then
  echo "CRITICAL: df 无法读取 $MOUNT"
  exit 2
fi

# 3. 严格校验取到的值必须是数字
USAGE=$(echo "$LINE" | awk '{print $5}' | sed 's/%//')
if ! [[ "$USAGE" =~ ^[0-9]+$ ]]; then
  echo "CRITICAL: 无法解析使用率，原始行: $LINE"
  exit 2
fi

# 4. 判断
if [ "$USAGE" -ge "$THRESHOLD" ]; then
  echo "WARNING: $MOUNT 使用率 ${USAGE}% (阈值 ${THRESHOLD}%)"
  exit 1
fi

echo "OK: $MOUNT 使用率 ${USAGE}%"
exit 0
```

**四个"故障时不再静默"的改动：**
1. 检查挂载点是否真的是挂载点
2. `df` 失败时明确报 CRITICAL
3. 解析结果必须匹配数字正则，否则报 CRITICAL
4. `set -uo pipefail` 让管道中的错误暴露出来

**然后做触发验证：**

```bash
# 测试 1：正常情况
./disk-mon-fixed.sh
# OK: /data 使用率 42%

# 测试 2：触发阈值
./disk-mon-fixed.sh 30
# WARNING: /data 使用率 42% (阈值 30%)

# 测试 3：挂载点不存在
./disk-mon-fixed.sh 80 /nonexistent
# CRITICAL: /nonexistent 不是挂载点或不存在

# 测试 4：用一个假命令模拟 df 失败
PATH=/nonexistent ./disk-mon-fixed.sh
# CRITICAL: df 无法读取 /data
```

**四个测试都通过，才算这个监控项是可用的。** 只测第一个的，等于没测。

::: do 动手试试
把你现在环境里**所有**的监控脚本拿出来，对每一个做上面这四个测试。

统计一下：有多少个在测试 3 和测试 4 里会"报 OK"？

那些就是你的"假监控"。它们的存在比没有监控更危险——因为它给了你虚假的安全感。
:::

## 16.10 实验十 ★：搭一个最小可用的适配中心

第 11 章讲了适配中心的四要素。这里给一个可以在半小时内搭起来的最小版本。

**目录结构：**

```bash
mkdir -p ~/adaptation-center/{entries,tools,scripts,index}
cd ~/adaptation-center
```

**一条适配记录（YAML front-matter + Markdown body）：**

```bash
cat > entries/DM-0001.md <<'EOF'
---
id: DM-0001
component: 达梦 DM8
category: 数据类型
severity: 高
tags: [date, timestamp, 迁移, 精度]
verified_versions: ["DM8 8.1.2.192", "DM8 8.1.3.100"]
created: 2024-03-15
updated: 2024-06-11
author: 张工
---

## 现象

从 Oracle 迁移到达梦后，业务时间字段全部变成 00:00:00。
迁移过程无任何报错，数据校验的行数和金额都对得上。

## 环境

- 源：Oracle 11.2.0.4（Linux x86_64）
- 目标：达梦 DM8 8.1.2.192（麒麟 V10 SP3 / 鲲鹏 920）
- 迁移工具：DM 数据迁移工具 DTS 8.1.2

## 根因

Oracle 的 `DATE` 类型包含年月日时分秒，而达梦的 `DATE` 只有年月日。
DTS 的默认类型映射规则是 `DATE` → `DATE`，时间部分被静默截断。

## 诊断方法

```sql
-- 检查是否有时间部分被截断
SELECT COUNT(*) FROM t WHERE biz_date <> TRUNC(biz_date);
-- 如果这行返回 0 而业务说"应该有非零时间"，就是这个问题

-- 确认列类型
SELECT table_name, column_name, data_type
FROM user_tab_columns WHERE data_type = 'DATE';
```

## 解决方案

修改 DTS 的类型映射规则：Oracle `DATE` → 达梦 `TIMESTAMP(0)`。

```sql
-- 已经迁移完成的，就地修改
ALTER TABLE t MODIFY biz_date TIMESTAMP(0);
-- 注意：这一步不能恢复已丢失的数据，必须重新迁移该表
```

## 验证

1. 重新迁移后，`SELECT TO_CHAR(biz_date,'YYYY-MM-DD HH24:MI:SS')` 输出包含正确时间
2. 抽样对比 100 条记录与源库一致
3. 业务方在 UAT 确认时间显示正常

## 适用范围

所有 Oracle → 达梦的迁移项目。
Oracle `DATE` → 金仓 `timestamp` 同理。

## 相关条目

- DM-0002（VARCHAR2 的 BYTE/CHAR 语义）
- DM-0003（NUMBER 无精度映射）
EOF
```

**索引脚本（生成 index.yaml）：**

```python
#!/usr/bin/env python3
# tools/build-index.py
import os, re, yaml, glob

entries = []
for f in glob.glob("entries/*.md"):
    txt = open(f, encoding="utf-8").read()
    m = re.match(r"^---\n(.*?)\n---\n", txt, re.S)
    if not m:
        print(f"警告: {f} 缺少 front-matter")
        continue
    meta = yaml.safe_load(m.group(1))
    meta["_file"] = os.path.basename(f)
    entries.append(meta)

entries.sort(key=lambda x: x.get("id", ""))
with open("index/entries.yaml", "w", encoding="utf-8") as fh:
    yaml.dump(entries, fh, allow_unicode=True, sort_keys=False)

print(f"索引完成: {len(entries)} 条")
```

**搜索脚本：**

```python
#!/usr/bin/env python3
# tools/adapt-search.py
import sys, yaml, argparse, re, os

ap = argparse.ArgumentParser()
ap.add_argument("keyword", nargs="*", help="关键词")
ap.add_argument("--component", help="按组件过滤")
ap.add_argument("--severity", help="按严重程度过滤")
ap.add_argument("--tag", help="按标签过滤")
ap.add_argument("--show", help="显示指定 ID 的完整内容")
args = ap.parse_args()

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
entries = yaml.safe_load(open(os.path.join(BASE, "index/entries.yaml"), encoding="utf-8"))

if args.show:
    for e in entries:
        if e["id"].lower() == args.show.lower():
            print(open(os.path.join(BASE, "entries", e["_file"]), encoding="utf-8").read())
            sys.exit(0)
    print(f"未找到 {args.show}")
    sys.exit(1)

res = entries
if args.component:
    res = [e for e in res if args.component.lower() in str(e.get("component","")).lower()]
if args.severity:
    res = [e for e in res if e.get("severity") == args.severity]
if args.tag:
    res = [e for e in res if args.tag in (e.get("tags") or [])]
if args.keyword:
    kw = " ".join(args.keyword).lower()
    def hit(e):
        blob = " ".join([str(e.get(k,"")) for k in ("id","component","category")] +
                        [str(t) for t in (e.get("tags") or [])])
        body = open(os.path.join(BASE, "entries", e["_file"]), encoding="utf-8").read().lower()
        return kw in blob.lower() or kw in body
    res = [e for e in res if hit(e)]

if not res:
    print("没有匹配的记录")
    sys.exit(0)

for e in res:
    print(f"{e['id']:12} [{e.get('severity','?'):2}] {e.get('component',''):20} {e.get('category','')}")
    print(f"{'':12} {(e.get('tags') or [])}")
print(f"\n共 {len(res)} 条")
```

**用起来：**

```bash
chmod +x tools/*.py
python3 tools/build-index.py

python3 tools/adapt-search.py date
python3 tools/adapt-search.py --component 达梦
python3 tools/adapt-search.py --severity 高
python3 tools/adapt-search.py --show DM-0001
```

**这 100 行代码就是一个可用的适配中心。** 它的价值不在于代码，在于**它让你"必须写下来"这件事变得足够便宜**——写一个 Markdown 文件，跑一条命令，就能被搜到。

## 16.11 实验十一：参数快照与 diff

最后一个实验，是第 13 章讲的"配置漂移监控"的实践版。

```bash
#!/bin/bash
# param-snapshot.sh —— 采集全量参数快照
OUT=${1:-/tmp/params-$(date +%F-%H%M).txt}

{
  echo "## uname"
  uname -a
  echo ""
  echo "## os-release"
  cat /etc/os-release
  echo ""
  echo "## sysctl (全量)"
  sysctl -a 2>/dev/null | sort
  echo ""
  echo "## hugepages"
  grep -i huge /proc/meminfo
  echo ""
  echo "## thp"
  cat /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null
  echo ""
  echo "## limits (systemd 侧的实际上限)"
  systemctl show -p LimitNOFILE,DefaultLimitNOFILE 2>/dev/null
  echo ""
  echo "## ulimit"
  ulimit -a
  echo ""
  echo "## security modules"
  command -v getstatus >/dev/null && getstatus
  command -v getenforce >/dev/null && getenforce
} > "$OUT"

echo "快照已写入 $OUT ($(wc -l < "$OUT") 行)"
```

**用法：**

```bash
# 打补丁前
./param-snapshot.sh /tmp/before.txt

# 打补丁（比如 dnf update）
sudo dnf update -y

# 重启
sudo reboot

# 重启后
./param-snapshot.sh /tmp/after.txt

# 对比
diff -u /tmp/before.txt /tmp/after.txt | tee /tmp/patch-diff.txt
```

**你会惊讶于 diff 的内容。** 一次内核升级，通常会有：

```text
-vm.swappiness = 1                    ← 你调过的，被重置了
+vm.swappiness = 60

-vm.nr_hugepages = 1024               ← 大页没了
+vm.nr_hugepages = 0

-net.core.somaxconn = 4096            ← 队列长度回去了
+net.core.somaxconn = 128

-fs.file-max = 2097152
+fs.file-max = 9223372036854775807    ← 变大是好事，但要确认

+net.ipv4.tcp_fastopen = 3            ← 新增参数，可能是好事
+vm.watermark_boost_factor = 15000
```

**这份 diff 就是补丁的真实影响。** 发行版的 release notes 不会告诉你这些，只有你自己测。

::: tip 这个实验的延伸
把 `param-snapshot.sh` 放进 cron，每天跑一次，保留 90 天。然后每周 diff 一次（本周 vs 上周）。

这样任何一次未经授权的配置变更都会被发现——**包括那些"不是我改的"的变更**（补丁、自动化脚本、模板下发）。

第 13 章讲的"配置漂移是一种需要监控的故障"，这个 cron 就是它的最小实现。
:::

## 16.12 实验清单自查

做完上面的实验，用这张表确认自己真的做了（不是读了）：

| 编号 | 实验 | 我能不能说出"看到了什么" | 能不能复现 |
|---|---|---|---|
| L1 | x86 二进制在 ARM 上失败（4 种报错） | □ | □ |
| L2 | glibc 版本不匹配 | □ | □ |
| L3 | 页大小/大页/NUMA 的实际读数 | □ | □ |
| L4 | KySec 拦截，`setstatus` 前后对比 | □ | □ |
| L5 | sysctl 被补丁重置（diff 出来） | □ | □ |
| L6 | DATE 丢时间 / NUMBER 精度 / `''` vs NULL | □ | □ |
| L7 | 索引缺失，小数据看不出来大数据差 600 倍 | □ | □ |
| L8 | SORT_BUF_SIZE，调大后临时表空间变化 | □ | □ |
| L9 | ARM 上的 GC 线程数和代码缓存 | □ | □ |
| L10 | 监控脚本的 4 个测试，发现"假监控" | □ | □ |
| L11 | 优雅停机 vs 强制停止，10 个请求的命运 | □ | □ |
| L12 | 适配中心能搜到、能过滤、能看全文 | □ | □ |

**如果某个格子打不上勾，说明那个知识点对你还是"读过的"，不是"会用的"。**

这不是苛责。信创项目的现场压力很大，你没有时间在事故中学习。**在实验室里把坑踩一遍，比在生产上踩一遍便宜两个数量级。**

## 16.13 全书结语

写到这一章结束，这本书就完整了。

回头看这 17 章，讲的东西可以压缩成三句话：

**第一句：信创替换的本质不是"换掉"，是"重新证明"。** 你要证明新的栈能承载旧的业务——功能一样、数据一样、性能可接受、出问题能恢复。这些证明没有捷径，只能一项一项做、一项一项记。

**第二句：80% 的困难不在技术上。** 是"这个 .NET 组件谁负责"、是"参考环境批不下来"、是"测试数据和生产差三个数量级"、是"只有一个人懂这段代码"。技术问题通常能在几天内解决，这些问题会拖几个月。

**第三句：所有踩过的坑都必须变成资产。** 一次踩坑是学费，两次踩坑是管理问题。适配中心、参数快照、监控触发验证、演练记录——这些东西的共同点是：**它们把"人的记忆"变成了"组织的能力"**。

最后一点提醒：**信创是一个持续的过程，不是一次项目。** 硬件会老化、软件会升级、新系统会上线、生态会变化。你今天完成的那套东西，两年后需要重新审视一遍。

所以真正要建的不是"一个完成信创的系统"，是**"一个能持续做信创改造的组织"**。这本书能帮你的部分到此为止，剩下的要靠你的团队在实践中长出来。

祝顺利。
