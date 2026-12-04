<!-- part: 二、操作系统层 -->
# 第 4 章　编译与二进制：为什么"重新编译"不是万能钥匙

> 迁移评审会上最常听到的一句话是"这个有源码，重新编译一下就行"。这句话在 70% 的情况下成立，在剩下 30% 的情况下会消耗掉项目最宝贵的时间。这一章讲清那 30% 是什么，以及怎么提前识别。

## 4.1 "重新编译"的四个前提

```text
一句话"重新编译就行"，隐含了四个前提

  ① 源码能拿到
     - 开源项目：能
     - 商业软件：通常不能
     - 二开过的开源项目：取决于二开方给不给

  ② 源代码本身可移植
     - 没有内联汇编 / 没有 x86 特有的 intrinsic
     - 没有假设 char 有符号 / long 是 32 位
     - 没有依赖特定编译器扩展

  ③ 构建系统能跑
     - 依赖的构建工具（cmake/autotools/maven）在新平台上可用
     - 依赖的第三方库在新平台上有包
     - 构建脚本里没有硬编码 x86 路径

  ④ 编译出来的东西行为一致
     - 这是最容易漏的：编译过 ≠ 行为一样
```

::: tip 一句话记住
**"重新编译"解决的是"能不能跑"，解决不了"跑得对不对"。** 后者要靠测试，而测试的成本远高于编译。
:::

## 4.2 三类会让你卡住的代码

### 4.2.1 第一类：内联汇编与 intrinsic

```c
// 典型的内联汇编（x86 特有的 CPUID 查询）
static inline void cpuid(int code, uint32_t *a, uint32_t *d) {
    asm volatile("cpuid" : "=a"(*a), "=d"(*d) : "a"(code));
}
// ARM 上没有 cpuid 指令 → 编译失败
// 需要改成条件编译，ARM 用 mrs 读系统寄存器

// 典型的 x86 intrinsic
#include <immintrin.h>
__m256i a = _mm256_loadu_si256((__m256i*)buf);   // AVX2
// ARM 上要换成 NEON：
#include <arm_neon.h>
int8x16_t a = vld1q_s8(buf);
// 两者不是一一对应，需要重写
```

```bash
# ── 在源码里找这些特征（迁移评估阶段就能做）──
grep -rn --include='*.c' --include='*.cc' --include='*.cpp' --include='*.h' \
    -E '__asm__|asm volatile|asm\(' . | head -30

grep -rn --include='*.c' --include='*.h' \
    -E 'immintrin\.h|xmmintrin\.h|emmintrin\.h|_mm_|_mm256_|_mm512_' . | head -30

grep -rn --include='*.c' --include='*.h' \
    -E '__builtin_ia32|__rdtsc|__cpuid|_rdrand' . | head -30
```

```text
遇到这类代码怎么办

  ① 找上游是否已有 ARM 支持
     很多流行的库（openssl、zlib、lz4、ffmpeg、sqlite）
     早就做了 ARM 优化，只是你用的版本太老
     → 升级版本是成本最低的方案

  ② 用条件编译跳过
     如果这段代码是"性能优化路径"，
     可以禁用它在 ARM 上走通用实现
     → 功能正确，性能下降（可接受）

  ③ 自己写 ARM 版本
     成本最高，只在关键路径上做

  ④ 换库
     如果只是某个功能用了某库，找有 ARM 支持的替代品
```

### 4.2.2 第二类：未定义行为（UB）

```text
UB 的意思是"编译器可以假设它不会发生，并据此优化"
→ x86 上的编译器、ARM 上的编译器，优化策略不同
→ 同一个 UB，在两个平台上表现可能完全不同

典型的 UB 触发点
  ① 有符号整数溢出
     int a = INT_MAX; a + 1;    // UB
     → 优化器可能直接假设 a+1 > a 永远成立，把循环写成死循环

  ② 越界访问数组
     arr[10] 越界 → 可能读到别的变量，也可能崩溃

  ③ 类型双关（type punning）
     float f = 1.0f; int i = *(int*)&f;   // UB
     → 应该用 memcpy 或 union

  ④ 未初始化的变量
     在 x86 上可能恰好读到 0，在 ARM 上可能读到垃圾

  ⑤ 数据竞争
     见第 2 章的弱内存序

  ⑥ 移位超过位宽
     int x = 1 << 32;    // UB
```

```bash
# ── 用 UBSan 在编译时插桩，把 UB 抓出来 ──
gcc -fsanitize=undefined -fno-omit-frame-pointer -g -O2 \
    -o app app.c
./app
# 运行时如果触发 UB，会打印：
# app.c:42:12: runtime error: signed integer overflow: 2147483647 + 1 cannot be represented in type 'int'
```

::: warn UBSan 是迁移前最划算的一次投入
```bash
# 把整个项目用 UBSan 编一遍，跑一遍完整的测试用例
# 会抓出一批"在 x86 上碰巧没问题"的 UB
# 这些在 ARM 上大概率会变成真 bug

# 更彻底的组合
gcc -fsanitize=undefined,address -fno-sanitize-recover=all -g -O1
#   undefined: UB 检测
#   address:   内存错误检测
#   -fno-sanitize-recover=all: 一遇到就 abort（而不是继续跑）
```

成本：一次编译 + 跑测试用例。
收益：把上线后 3 天的排查提前到编译阶段。
:::

### 4.2.3 第三类：构建系统的隐式假设

```makefile
# ── 硬编码的架构路径 ──
CFLAGS += -I/usr/include/x86_64-linux-gnu
LDFLAGS += -L/usr/lib/x86_64-linux-gnu
# ARM 上是 /usr/include/aarch64-linux-gnu
# → 编译失败：找不到头文件

# ── 硬编码的库名 ──
LIBS += -l:libssl.so.1.1
# 某些发行版上这个 so 的 soname 不同

# ── 硬编码的编译器选项 ──
CFLAGS += -march=native
# 在 x86 上生成 AVX2 指令，在 ARM 上 -march=native 的含义完全不同
# 交叉编译时 -march=native 直接报错

# ── 硬编码的 JDK 路径 ──
JAVA_HOME=/usr/lib/jvm/java-1.8.0-openjdk-1.8.0.362.b08-1.el7_9.x86_64
# 名字里带 x86_64！ARM 上这个目录不存在
```

```bash
# ── 迁移前扫描构建脚本 ──
grep -rn -E 'x86_64|amd64|i686|-march=native|-mtune' \
    Makefile* CMakeLists.txt configure.ac *.mk build.gradle pom.xml 2>/dev/null

# ── 检查是否依赖 `uname -m` 的结果做分支 ──
grep -rn -E 'uname -m|\$\(arch\)|dpkg --print-architecture' \
    Makefile* configure* *.sh 2>/dev/null
```

::: note 正确的写法：用工具链自动探测，不要硬编码
```makefile
# ❌ 硬编码
CFLAGS += -I/usr/include/x86_64-linux-gnu

# ✅ 用 pkg-config 或编译器自动路径
CFLAGS += $(shell pkg-config --cflags openssl)
LDFLAGS += $(shell pkg-config --libs openssl)

# ✅ 需要判断架构时用标准宏
ifeq ($(shell uname -m),aarch64)
    CFLAGS += -march=armv8-a
else ifeq ($(shell uname -m),x86_64)
    CFLAGS += -march=x86-64-v2
endif
```
:::

## 4.3 二进制分发的三种情况

### 4.3.1 情况一：有官方 ARM 包

```text
最常见的好情况。判断方法

  ① 直接查项目官网/Release 页
     GitHub Release 里通常有 linux-amd64.tar.gz 和 linux-arm64.tar.gz

  ② 查包管理器的架构支持
     # RPM 系
     dnf repolist
     dnf list --showduplicates nginx
     # 看输出里有没有 aarch64

     # Debian 系
     apt-cache policy nginx

  ③ 查镜像的多架构支持
     docker manifest inspect nginx:latest | grep architecture
     # 输出里的 architecture 字段，看有没有 arm64
```

```bash
# ── 批量检查一批镜像是否有 arm64 ──
for img in nginx:1.25 redis:7 mysql:8.0 postgres:16 kafka:3.5; do
    archs=$(docker manifest inspect "$img" 2>/dev/null | \
            grep -o '"architecture": "[^"]*"' | cut -d'"' -f4 | sort -u | tr '\n' ',')
    printf "%-20s %s\n" "$img" "${archs:-未知（无 manifest）}"
done
```

### 4.3.2 情况二：有源码但无 ARM 包

```bash
# ── 标准流程 ──
# 1. 装构建依赖（RPM 系）
dnf groupinstall "Development Tools"
dnf install -y gcc gcc-c++ make cmake autoconf automake libtool \
              zlib-devel openssl-devel pcre-devel

# 2. 配置 + 编译（以 Nginx 为例）
./configure --prefix=/opt/nginx --with-http_ssl_module
make -j$(nproc)
make install

# 3. 常见编译错误的处理
```

```text
编译错误的四类与处理

  error: unrecognized command-line option '-m64'
    → 老 configure 脚本传给编译器的 x86 专用选项
    → 改 configure.ac 或打补丁去掉

  error: 'GLIBC_2.28' not found  （链接阶段）
    → 用了比目标系统新的 glibc 构建
    → 要么在目标系统上构建，要么用较老的构建环境（容器）

  undefined reference to '__atomic_...'
    → 需要 -latomic
    → ARM 上 8 字节以上的原子操作需要单独链接

  error: '__int128' is not supported
    → ARM 32 位不支持，ARM 64 位支持
    → 如果交叉编译到 armv7 会失败
```

```bash
# ── 关键技巧：在容器里构建，保证环境一致 ──
# 用目标发行版的镜像做构建环境（而不是在宿主机上直接编）
docker run --rm -v "$PWD:/src" -w /src \
    openeuler/openeuler:22.03 \
    bash -c "dnf install -y gcc make && ./configure && make -j4"

# 好处：
#   ① 构建环境的 glibc 与目标系统一致
#   ② 不污染宿主机
#   ③ 可复现（镜像固定）
```

::: warn `-latomic` 这个坑在 ARM 上很常见
```bash
# 症状
/usr/bin/ld: ./libfoo.a(bar.o): undefined reference to `__atomic_fetch_add_8'
# ...

# 原因：ARM 上对 16 字节以下的原子操作需要 libatomic
#       （x86 上大多数用指令实现，不需要额外链接）

# 解决：链接时加 -latomic
LDLIBS += -latomic
```

这个链接错误在交叉编译时几乎必经。看到 `__atomic_` 开头的 undefined reference，第一反应就是加 `-latomic`。
:::

### 4.3.3 情况三：只有二进制，无源码

```text
这是最麻烦的情况

  能不能跑，取决于三个条件

  ① 架构匹配
     x86 二进制 → 海光/兆芯（x86 兼容）可以直接跑
     x86 二进制 → 鲲鹏/飞腾/龙芯 不能跑

  ② glibc 版本匹配
     用 objdump -T 查它要求的 GLIBC 版本
     与目标系统对比

  ③ 依赖库齐全
     ldd 查所有依赖，包括间接依赖
```

```bash
# ── 完整判断流程 ──
judge-binary.sh() {
    f=$1
    echo "═══ $f ═══"
    echo "架构:   $(file -b "$f" | grep -o -E 'x86-64|ARM aarch64|LoongArch' | head -1)"
    echo "本机:   $(uname -m)"
    echo "需要GLIBC: $(objdump -T "$f" 2>/dev/null | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -1)"
    echo "本机GLIBC: $(ldd --version | head -1 | awk '{print "GLIBC_"$NF}')"
    echo "缺失依赖:"
    ldd "$f" 2>/dev/null | grep 'not found' | sed 's/^/  /' || echo "  (无)"
    echo
}

for f in /opt/app/bin/* /opt/app/lib/*.so*; do
    [ -f "$f" ] && judge-binary.sh "$f"
done
```

```text
如果架构不匹配且无源码，四条路

  ① 找厂商要 ARM 版本
     商业软件通常有 ARM 版，只是不公开下载
     这是首选，成本最低

  ② 用 qemu-user 做实验性运行
     qemu-x86_64 ./app
     性能下降到 1/5 ~ 1/20，只能用于功能验证，不能生产

  ③ 保留 x86 例外区
     海光/兆芯机器专门跑这些
     
  ④ 找替代品
     迁移成本可能低于维持例外区的长期成本
```

## 4.4 语言运行时的移植质量

### 4.4.1 JVM：最成熟的移植

```text
JVM 在 ARM64 上的成熟度（按 JDK 版本）

  JDK 8    Oracle JDK 无官方 ARM64 Linux 版
           → 必须用：华为毕昇 JDK 8、龙井 JDK、Amazon Corretto 8、
             或 OpenJDK 的 aarch64 构建
  JDK 11   OpenJDK 11 起有官方 aarch64 构建
           → 华为毕昇、阿里 Dragonwell、腾讯 Kona 都有 ARM 版
  JDK 17+  各厂商都有 ARM 版，成熟度高

  选型建议
    能用 JDK 17 就别用 8（性能好得多，ARM 优化更充分）
    必须用 8 的话，优先选"针对目标平台优化过"的发行版
    （毕昇 JDK 对鲲鹏有专门的优化，比如 KAE 加速）
```

```bash
# ── 确认 JVM 的架构 ──
java -XshowSettings:properties -version 2>&1 | grep -E 'os.arch|java.version|java.vendor'
# os.arch = aarch64

# ── 确认 JIT 编译器可用 ──
java -XX:+PrintFlagsFinal -version 2>&1 | grep -E 'UseAOT|TieredCompilation'

# ── 确认是否用到了平台优化 ──
# 毕昇 JDK 在鲲鹏上会打印优化信息（如果开了 -XX:+PrintOptoAssembly）
```

::: warn ARM 上 JVM 的三个专属坑
```text
① 堆外内存（DirectByteBuffer）的回收
   x86 上 Cleaner 线程的行为与 ARM 上略有差异，
   大量 NIO 的场景可能观察到堆外内存增长曲线不同
   → 设 -XX:MaxDirectMemorySize 显式限制

② 大页配置
   ARM 上如果不配 -XX:+UseTransparentHugePages 或显式大页，
   GC 的标记阶段会明显变慢

③ JIT 的代码缓存
   ARM 生成的机器码通常比 x86 大（RISC 指令更短但条数更多）
   → ReservedCodeCacheSize 需要比 x86 上大，否则编译到一半就停了
   → 现象：运行一段时间后出现 "CodeCache is full" 警告，性能下降
   → 建议：x86 上设 240m 的，ARM 上设 512m
```
:::

### 4.4.2 Go：交叉编译最省事

```bash
# Go 的交叉编译是"零配置"的
GOOS=linux GOARCH=arm64 go build -o app-arm64
GOOS=linux GOARCH=amd64 go build -o app-amd64
GOOS=linux GOARCH=loongarch64 go build -o app-loong    # Go 1.19+

# 一个二进制，静态链接，没有 glibc 依赖
file app-arm64
# ELF 64-bit LSB executable, ARM aarch64, statically linked

# → Go 是信创迁移里成本最低的语言
```

```text
Go 在 ARM 上的注意事项

  ① CGO
     如果用了 CGO（调用 C 库），就会引入 glibc 依赖和架构问题
     → 能关就关：CGO_ENABLED=0

  ② 汇编
     少数库里手写了 x86 汇编（比如 crypto 的某些优化）
     → 标准库早就做了 ARM64 版本，第三方库要检查

  ③ 依赖库的架构支持
     检查 go.mod 里有没有仅在 amd64 上的构建标签
     → 编译时会直接跳过那部分文件，编译成功但功能缺失
```

```bash
# ── 检查 CGO 依赖 ──
CGO_ENABLED=0 go build ./...
# 如果报错说某个包需要 cgo，说明有 C 依赖

# ── 看最终二进制是否静态 ──
file ./app
ldd ./app    # 静态的话输出 "not a dynamic executable"
```

### 4.4.3 Python：依赖包才是问题

```bash
# Python 本身好办，pip 装的包才是难点
pip3 install psycopg2
# 在 ARM 上如果没有对应的 wheel，会尝试从源码编译
# → 需要装 postgresql-devel、gcc、python3-devel

# ── 检查一个包的 wheel 支持哪些平台 ──
pip3 download --no-deps --only-binary=:all: psycopg2-binary -d /tmp/x
# 如果失败，说明没有匹配当前平台的 wheel

# ── 看 PyPI 上的文件列表（网页或 API）──
curl -s https://pypi.org/pypi/psycopg2-binary/json | \
    python3 -c "import json,sys; d=json.load(sys.stdin); \
    print([u['filename'] for u in d['urls']])"
```

```text
Python 依赖的三类情况

  ① 有 universal wheel（纯 Python）
     → 无障碍

  ② 有 per-platform wheel（含 C 扩展）
     → 检查是否有 manylinux_aarch64 的 wheel
     → 主流项目（numpy、pandas、cryptography）通常都有

  ③ 没有 wheel，只能源码编译
     → 需要 gcc + 相应的 -devel 包
     → 某些老版本可能编译不过（需要打补丁）

  务实建议
    用较新的版本。老版本的包在 ARM 上没有 wheel 的概率高得多。
```

## 4.5 一个真实的编译事故：浮点差异导致对账不平

```text
背景：一个做气象数据处理的系统，从 x86 迁到鲲鹏
      用 C 写，依赖 BLAS 做矩阵运算

现象：迁移后，同样的输入数据，输出的数值结果有微小差异
      小数点后第 9 位开始不同
      业务侧的对账要求是"完全一致"，卡在这里两周

排查
  1. 确认输入数据完全一致（MD5 比对）
  2. 确认程序逻辑一致（同一份源码）
  3. 输出 diff：只有经过 BLAS 的部分有差异
  4. 查 BLAS：x86 上用的是 Intel MKL，ARM 上用的是 OpenBLAS

根因
  MKL 和 OpenBLAS 的矩阵乘法实现不同：
  - 分块策略不同 → 归约顺序不同
  - 是否用 FMA 不同
  - 向量化宽度不同
  → 浮点累加顺序不同 → 结果末位不同

这不是 bug，是浮点的本质。

解决
  1. 业务侧接受"允许 1e-9 的相对误差"（改了验收标准）
  2. 关键指标用定点数计算（把浮点换成 int64 的定点表示）
  3. 保留一条"x86 参考实现"用于对账（成本高，最后没采用）
```

::: warn 这个事故的通用教训
**"同一份源码 + 同一份输入 ≠ 同一个输出"。** 中间隔着编译器、库实现、浮点归约顺序。

迁移评审时要问的问题不是"有没有浮点计算"，而是：
- 输出的精度要求是什么？
- 谁在消费这个输出？（人看 / 机器比对 / 入库）
- 如果是机器比对，允许的误差是多少？

**如果是"机器逐位比对"，那就要在设计层面避开跨平台浮点。**
:::

## 4.6 本章小结

五条要带走：

1. **"重新编译"隐含四个前提**：有源码、可移植、构建能跑、行为一致。第四个最容易被忽略。
2. **内联汇编、intrinsic、UB 是三类硬骨头。** 用 grep 和 UBSan 提前扫。
3. **`-latomic` 是 ARM 编译的必经坑**，看到 `__atomic_` undefined reference 就加它。
4. **Go 是迁移成本最低的语言，Java 次之，C/C++ 最高。** 选技术栈时要考虑这一条。
5. **浮点差异不是 bug，但会被当成 bug。** 项目早期就要定义精度容忍度。

下一章进入数据层：Oracle 到达梦/金仓/OceanBase 的迁移，存储过程、SQL 方言、执行计划，以及那些"能跑但结果不对"的地方。
