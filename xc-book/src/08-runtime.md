<!-- part: 四、应用与中间件层 -->
# 第 8 章　Java / .NET / Go 在国产平台上的适配与调优

> 换平台之后，运行时本身通常是"能用"的，问题出在**默认参数是按 x86 的假设写的**。这一章按语言分开讲，重点是那些"不改参数就一定会出问题"的项，以及为什么。

## 8.1 JVM：参数必须重写

### 8.1.1 五个必须改的 JVM 参数

```text
① 堆大小（-Xmx / -Xms）
   ❌ 不要用百分比（-XX:MaxRAMPercentage）而不知道容器限制
      → 容器里 JVM 可能读不到 cgroup limit，
        误以为有整台机器的内存 → 堆设成 64G → OOM Kill

   ✅ 显式指定绝对值，或者确认 JVM 支持容器感知
      JDK 8u191+ / JDK 10+ 才支持 UseContainerSupport

② GC 选择
   ❌ -XX:+UseParallelGC（默认在服务端类机器上启用）
      → 老版本 JVM 在 ARM 上计算线程数的公式不同，
        导致线程数暴涨（第 0 章的事故）
   ✅ G1（JDK 8u202+ 已稳定）或 ZGC（JDK 15+）
      大堆（>16G）用 G1，超大堆（>64G）考虑 ZGC

③ GC 线程数
   ❌ 让 JVM 自己算
   ✅ 显式指定 -XX:ParallelGCThreads 和 -XX:ConcGCThreads

④ 代码缓存
   ❌ 默认 ReservedCodeCacheSize（240m）
      → ARM 生成的机器码通常更大，容易"CodeCache is full"
   ✅ 设 512m

⑤ 大页与预触碰
   ❌ 不配置
   ✅ -XX:+AlwaysPreTouch -XX:+UseTransparentHugePages
      （或显式大页 -XX:+UseLargePages）
```

```bash
# ══════ 一个面向 ARM 平台的 JVM 参数模板 ══════
JAVA_OPTS="
  -server
  -Xms8g -Xmx8g
  -XX:+AlwaysPreTouch
  -XX:+UseG1GC
  -XX:MaxGCPauseMillis=200
  -XX:G1HeapRegionSize=8m
  -XX:ParallelGCThreads=8
  -XX:ConcGCThreads=4
  -XX:InitiatingHeapOccupancyPercent=45
  -XX:ReservedCodeCacheSize=512m
  -XX:+UseTransparentHugePages
  -XX:+HeapDumpOnOutOfMemoryError
  -XX:HeapDumpPath=/data/dump
  -XX:+PrintGCDetails -XX:+PrintGCDateStamps
  -Xloggc:/data/logs/gc.log
  -XX:+UseGCLogFileRotation
  -XX:NumberOfGCLogFiles=10
  -XX:GCLogFileSize=50M
  -XX:MaxDirectMemorySize=2g
  -Duser.timezone=Asia/Shanghai
  -Dfile.encoding=UTF-8
"
```

::: warn `-XX:+UseTransparentHugePages` 依赖 OS 的 THP 设置
```bash
# 查 THP 状态
cat /sys/kernel/mm/transparent_hugepage/enabled
# 输出：[always] madvise never  ← always 表示启用

# 如果输出是 [never]，JVM 的这个参数不生效，只是白设
# 需要 OS 层开启：
echo always > /sys/kernel/mm/transparent_hugepage/enabled
# 或者用 madvise 模式（更安全，只对明确请求的进程生效）
echo madvise > /sys/kernel/mm/transparent_hugepage/enabled
```

麒麟/openEuler 的默认值可能是 `never`（为了兼容某些老应用），迁移后一定要检查。
:::

### 8.1.2 容器里的 JVM

```dockerfile
# ══════ 容器化的 JVM 应用（ARM 基础镜像）══════
FROM openeuler/openeuler:22.03

# 装 JRE（用发行版的包，避免自己下 JDK 的架构问题）
RUN dnf install -y java-17-openjdk-headless \
    && dnf clean all

ENV LANG=C.UTF-8 \
    TZ=Asia/Shanghai \
    JAVA_OPTS="-XX:MaxRAMPercentage=75 -XX:InitialRAMPercentage=75 \
               -XX:+UseG1GC -XX:+AlwaysPreTouch \
               -XX:ReservedCodeCacheSize=512m"

WORKDIR /app
COPY app.jar /app/app.jar

ENTRYPOINT ["sh","-c","exec java $JAVA_OPTS -jar /app/app.jar"]
```

```yaml
# Kubernetes 里必须设 limit，且 JVM 要能读到
resources:
  requests:
    memory: "4Gi"
    cpu: "2"
  limits:
    memory: "8Gi"       # ⚠️ 必须设！否则 JVM 看到的是宿主机内存
    cpu: "4"
```

```text
容器里 JVM 内存的三层限制（必须都搞清楚）

  ① 宿主机物理内存
  ② cgroup limit（K8s 的 resources.limits.memory）
  ③ JVM 堆（-Xmx 或 MaxRAMPercentage 算出来的）

  关系必须满足：堆 + 堆外 + 元空间 + 线程栈 + 代码缓存 + 直接内存
              < cgroup limit（留 20-25% 余量）

  常见错误
  - limits.memory = 8Gi，MaxRAMPercentage = 75
    → 堆 6G，但堆外（元空间 + 直接内存 + 线程栈）超过 2G → OOM Kill
  - 正确：MaxRAMPercentage = 60，或者显式 -Xmx5g + MaxDirectMemorySize=1g
```

```bash
# ── 验证 JVM 是否正确识别容器限制 ──
kubectl exec -it <pod> -- java -XX:+PrintFlagsFinal -version | grep -E 'MaxHeapSize|UseContainerSupport'

# JDK 10+ 输出
#   size_t MaxHeapSize = 6442450944   ← 6G（8G limit × 75%）
#   bool UseContainerSupport = true
```

### 8.1.3 ARM 上 JVM 的性能特征

```text
与 x86 的三个主要差异

① JIT 预热期更长
   ARM 的指令更多、编译时间略长
   → 启动后到"稳态性能"的时间可能比 x86 长 20-30%
   → 对策：用 AppCDS / AOT 缓存（见下）

② 代码缓存需求更大
   同等的 Java 方法，ARM 生成的机器码体积通常大 10-30%
   → ReservedCodeCacheSize 要加大
   → 否则运行几小时后 "CodeCache is full" → 性能骤降

③ 内存屏障的代价
   ARM 的弱内存序意味着 JIT 要插入更多屏障指令
   → 高度并发的代码（大量 volatile / 原子操作）开销更大
   → 对策：减少不必要的 volatile，用更粗的同步粒度
```

```bash
# ── 用 AppCDS 缩短预热（JDK 13+ 支持动态归档）──
# 第一步：跑一遍应用，记录所有加载的类
java -XX:ArchiveClassesAtExit=app.jsa -jar app.jar
# （跑完业务后正常退出）

# 第二步：带归档启动
java -XX:SharedArchiveFile=app.jsa -jar app.jar

# 效果：启动时间减少 20-40%，预热期缩短
```

```bash
# ── 检查代码缓存使用率 ──
jcmd <pid> Compiler.codecache
# 输出类似：
# CodeCache: size=524288Kb used=180000Kb max_used=190000Kb free=344288Kb
# 如果 used 接近 size，就要加大 ReservedCodeCacheSize
```

::: tip 一句话记住
**ARM 上 JVM 调优的三个关键词：加大代码缓存、显式 GC 线程数、确认大页真的开了。** 这三条不做，性能会莫名下降 30%。
:::

## 8.2 .NET：三条不同的路

```text
.NET 在信创环境里的三种可能

  ① .NET Framework（4.x）应用
     → 只能在 Windows 上跑，无法迁到国产 OS
     → 必须改写为 .NET Core / .NET 6+

  ② .NET Core / .NET 5+ 应用
     → 官方支持 Linux ARM64（从 .NET Core 2.1 起）
     → 需要确认目标版本的支持情况
     → .NET 8 的 ARM64 支持最好

  ③ Mono
     → 不建议新用，但有些老应用是基于 Mono 的
```

```bash
# ── 确认 .NET 的架构支持 ──
dotnet --info
# 输出里的 "RID" 字段：linux-arm64 / linux-x64

# ── 发布为特定平台 ──
dotnet publish -c Release -r linux-arm64 --self-contained true
# self-contained: 把运行时一起打包，目标机器不需要装 .NET
# 优点：不受目标系统的 .NET 版本影响
# 缺点：包大（100MB+）
```

```text
.NET 在国产 OS 上的注意事项

  ① 依赖 libicu
     .NET 的全球化功能（字符串比较、日期格式）依赖 ICU 库
     → 国产 OS 通常有 libicu，但版本可能不同
     → 如果缺失，可以用 InvariantGlobalization 模式（但不推荐：
        会让中文排序、日期格式化行为改变）

  ② 依赖 openssl
     .NET 的 TLS 走 OpenSSL
     → 国产 OS 的 OpenSSL 版本与 .NET 期望的可能不匹配
     → 检查：ldd $(which dotnet) | grep ssl

  ③ 依赖 libgdiplus（如果用 System.Drawing）
     → 需要单独装，且功能受限
     → 建议：把图形处理移到独立服务，或换用 SkiaSharp
```

::: warn .NET Framework 应用是"硬阻塞"
```text
如果存量系统是 .NET Framework 4.x（经典 ASP.NET / WinForms / WCF）
→ 无法迁移到国产 OS（因为 .NET Framework 只有 Windows 版）

三条路
  ① 重写为 .NET 6+（工作量大，但一劳永逸）
  ② 用 Wine 跑（不推荐，稳定性差，且 Wine 在 ARM 上更差）
  ③ 保留 Windows 例外区（数据库迁走，应用留在 Windows）

评估这类系统时，要单独列为"高风险"，
因为它不是"迁移"，是"重写"。
```

## 8.3 Go：最省心的一个

```bash
# ══════ 交叉编译 ══════
# 静态编译（无外部依赖，最推荐）
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -ldflags="-s -w" -o app-arm64

# 如果要跨架构支持多个，可以用 buildx + 多阶段 Dockerfile
```

```dockerfile
# ═══════════════════════════════════════════
# 多架构构建：一条 Dockerfile 同时产出 amd64 和 arm64
# 用法：docker buildx build --platform linux/amd64,linux/arm64 -t app:1.0 --push .
# ═══════════════════════════════════════════
FROM --platform=$BUILDPLATFORM golang:1.22-alpine AS build
ARG TARGETARCH
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH \
    go build -ldflags="-s -w" -o /out/app ./cmd/app

FROM --platform=$TARGETPLATFORM alpine:3.19
RUN apk add --no-cache ca-certificates tzdata
COPY --from=build /out/app /usr/local/bin/app
ENTRYPOINT ["app"]
```

```text
Go 在 ARM 上的注意事项

  ① GOMAXPROCS
     Go 1.5+ 会自动设为 CPU 核数
     但在容器里，老版本 Go（<1.19）会读到宿主机的核数
     → 用 automaxprocs 库，或升级到 Go 1.19+
        （1.19 起默认支持 cgroup 感知）

  ② CGO
     如果必须用 CGO（比如调用某些 C 库）
     → 需要交叉编译工具链
     → 通常会退化成"在目标架构的容器里构建"

  ③ 原子操作
     Go 的 sync/atomic 在 ARM 上使用 LL/SC 指令
     行为是正确的，但高竞争场景性能与 x86 不同
     → 用 atomic 做计数器时，注意竞争程度

  ④ 内存对齐
     Go 的 struct 在 ARM 上对某些类型有更严格的 8 字节对齐要求
     → 用 unsafe.Pointer 做类型转换的代码要检查
```

```go
// 容器里的 GOMAXPROCS（Go 1.19 之前）
import _ "go.uber.org/automaxprocs"

func main() {
    // automaxprocs 会在 init 阶段读取 cgroup limit
    // 设置 GOMAXPROCS 为 limit 对应的核数
    ...
}
```

## 8.4 Python：依赖是主要挑战

```python
# ══════ 检查依赖的架构支持 ══════
import subprocess, json, sys

def check_wheels(pkg, version=None):
    spec = f"{pkg}=={version}" if version else pkg
    r = subprocess.run(["pip", "index", "versions", pkg],
                       capture_output=True, text=True)
    print(f"── {pkg} ──")
    print(r.stdout[:500])

# 更直接：看 PyPI 的 JSON
import urllib.request
def list_wheels(pkg):
    url = f"https://pypi.org/pypi/{pkg}/json"
    with urllib.request.urlopen(url) as f:
        d = json.load(f)
    urls = d["urls"]
    archs = set()
    for u in urls:
        fn = u["filename"]
        if "manylinux" in fn:
            for a in ("aarch64", "x86_64", "i686"):
                if a in fn:
                    archs.add(a)
    return archs

for p in ["numpy", "pandas", "psycopg2-binary", "cryptography", "lxml"]:
    print(p, "->", list_wheels(p) or "纯 Python / 无 manylinux wheel")
```

```bash
# ── 生产环境的做法：锁版本 + 预编译 wheel 仓库 ──
# 1. 在 ARM 机器上把所有依赖编译成 wheel
pip3 wheel -r requirements.txt -w /data/wheels-arm64/

# 2. 在内网发布（用 nginx 做简单的 pypi 索引，或 devpi）
# 3. 客户端配源
pip3 config set global.index-url http://pypi.local/simple
pip3 config set global.trusted-host pypi.local

# 4. 安装时强制只用 wheel（不允许现场编译）
pip3 install --only-binary=:all: -r requirements.txt
```

::: warn `--only-binary=:all:` 是生产环境的正确姿势
```text
不用的后果：
  某台机器上因为少装了 gcc，pip 现场编译失败
  或者编译出来的库与其它机器不一致（因为编译时链接的库版本不同）
  → 表现："同样的代码，某台机器上行为不同"
```

用了 `--only-binary=:all:`：
- 要么装成功（用的是预编译 wheel）
- 要么失败（缺 wheel，必须先去补）
不会出现"静默编译出不一样的东西"。
:::

## 8.5 一个真实的 JVM 调优案例

```text
背景：某系统从 x86（Intel Xeon 3.0GHz，8核）迁到鲲鹏 920（2.6GHz，32核）
      压测结果：TPS 从 2800 降到 1150（下降 59%）

第一轮排查（怀疑"平台性能不行"）
  用 sysbench 测 CPU：单核性能约为 x86 的 65%
  → 按这个推算，TPS 应该降到 1800 左右
  → 实际只有 1150，差距还有一半无法解释

第二轮排查（看 GC 日志）
  发现：
    Full GC 频率：x86 上每 4 小时一次，鲲鹏上每 20 分钟一次
    Young GC 耗时：x86 上 30ms，鲲鹏上 120ms
  → 内存压力大

第三轮排查（看 JVM 参数）
  原参数（从 x86 环境抄来的）：
    -Xms16g -Xmx16g -XX:+UseParallelGC -XX:ParallelGCThreads=8
  → 机器有 32 核，但只给了 8 个 GC 线程
  → 而且 UseParallelGC 在 32 核上的扩展性不如 G1
     （ParallelGC 的 Stop-The-World 时间随堆大小线性增长）

第四轮排查（看 NUMA）
  容器没做 NUMA 绑定
  numastat -p <pid> 显示：
    node0: 12G   node1: 4G   node2: 0   node3: 0
  → 内存严重倾斜，大量跨 node 访问
  → 且没加 -XX:+AlwaysPreTouch，堆是运行时按需分配的，
    分配策略导致倾斜

最终调优
  -Xms16g -Xmx16g                      （不变）
  -XX:+UseG1GC                          （换 G1）
  -XX:G1HeapRegionSize=16m              （改大 region）
  -XX:MaxGCPauseMillis=150
  -XX:ParallelGCThreads=16              （32核的一半）
  -XX:ConcGCThreads=8
  -XX:+AlwaysPreTouch                   （关键）
  -XX:+UseTransparentHugePages
  numactl --interleave=all              （内存交织，缓解倾斜）

结果：TPS 恢复到 2450（对比 x86 的 2800，差距 12%）
     Young GC 耗时降到 45ms，Full GC 降到每 6 小时一次
```

::: tip 一句话记住
**ARM 上性能下降的"额外那一半"，通常来自三处：GC 线程数不够、NUMA 没绑、大页没开。** 这三项加起来能解释 30-40% 的性能差异。
:::

```bash
# ══════ 一个可复用的排查顺序 ══════

# 1. 先确认基线（单核性能差异）
sysbench cpu --threads=1 run

# 2. 看 GC
jstat -gcutil <pid> 1000 10

# 3. 看 NUMA 倾斜
numastat -p <pid>

# 4. 看代码缓存
jcmd <pid> Compiler.codecache

# 5. 看线程数与 CPU 使用
top -H -p <pid>

# 6. 看是否有大量 futex/上下文切换
vmstat 1
pidstat -w -p <pid> 1

# 7. 最后才是"平台性能不行"这个结论
```

## 8.6 本章小结

六条要带走：

1. **JVM 参数必须重写，不能从 x86 抄。** 尤其 GC 选择、GC 线程数、代码缓存大小。
2. **代码缓存在 ARM 上需要更大。** 不加大，运行几小时后性能会掉。
3. **容器里 `limits.memory` 必须设，`MaxRAMPercentage` 要留 25% 余量给堆外。**
4. **.NET Framework 应用是硬阻塞**，只有重写或留 Windows 例外区两条路。
5. **Go 是迁移成本最低的**，前提是 `CGO_ENABLED=0` 且 Go 1.19+。
6. **Python 生产环境必须 `--only-binary=:all:`**，杜绝现场编译导致的差异。

下一章系统讲性能：为什么"同样的配置，新平台慢 3 倍"，以及一套从"现象"到"根因"的定位方法。
