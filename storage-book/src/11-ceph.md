# 第 11 章　分布式存储：Ceph 与它的三个心跳

当单机的块存储、NFS 都撑不住时，就轮到分布式存储。它的代表是 Ceph——一个"能力极全、但运维门槛也很高"的系统。

这一章讲 Ceph 的三个接口、CRUSH 的寻址原理，以及运维中最常见的五个故障。

## 11.1 Ceph 的四种角色

```text
        ┌──────────── MON（监视器）────────────┐
        │  3 或 5 个，用 Paxos 维护集群地图      │
        │  集群地图 = OSDMap + MONMap + PGMap   │
        └───────────────────┬───────────────────┘
                            │
        ┌───────────────────┴───────────────────┐
        │              OSD（对象存储守护进程）   │
        │  每块盘一个 OSD，负责数据存储与复制     │
        │  n 个 OSD → 构成一个 PG（归置组）      │
        └───────────────────┬───────────────────┘
                            │
        ┌───────────────────┴───────────────────┐
        │  MDS（元数据服务器）：只有 CephFS 需要 │
        └───────────────────────────────────────┘
```

| 组件 | 数量 | 挂了会怎样 |
|---|---|---|
| MON | 3 或 5（奇数） | 1 个挂了不影响；丢失多数派则集群不可用 |
| OSD | 每盘一个 | 数据重平衡，性能下降 |
| MDS | CephFS 用，2 个（一主一备） | 文件系统不可用 |
| Manager | 2 个 | 不影响数据，只是监控面板不可用 |

## 11.2 三个接口

| 接口 | 协议 | 挂载方式 | 适合 |
|---|---|---|---|
| **RBD（块）** | librbd / iSCSI | `rbd map` | 数据库、虚拟机盘 |
| **CephFS（文件）** | POSIX | `mount -t ceph` | 共享目录 |
| **RGW（对象）** | S3 / Swift | HTTP | 图片、备份 |

**同一个集群同时提供三种接口**，这是 Ceph 最吸引人的地方：一套硬件，三种用法。

## 11.3 CRUSH：数据放在哪，不需要查表

传统的分布式存储有一个"元数据服务器"记录"块 X 在哪台机器"。Ceph 不需要——它用**算法**算出来：

```text
CRUSH(key, 集群地图) → OSD 列表

输入：对象的哈希 + 集群拓扑（host / rack / datacenter）
输出：3 个 OSD（副本数=3 时）
```

| 优势 | 说明 |
|---|---|
| 无元数据瓶颈 | 每次读写自己算地址 |
| 扩缩容只迁移必要数据 | 加一个 OSD，只搬 1/N 的数据 |
| 拓扑感知 | 副本自动分散到不同机柜 |

**代价：如果 OSD 短暂离线（比如网络抖动），CRUSH 会认为它"消失了"，开始重新分布数据——这就是 11.5 节要讲的"心跳"问题的根源。**

## 11.4 PG：Ceph 的性能与恢复单位

```text
Pool（池）→ 被切成若干 PG（归置组）→ 每个 PG 映射到 N 个 OSD

Pool "rbd" 有 128 个 PG，副本 3
→ 每个 PG 有 1 主 2 从，共分布到 3 个 OSD 上
```

| 概念 | 说明 |
|---|---|
| `pg_num` | PG 数量，影响分布均匀度与恢复速度 |
| `size` | 副本数，默认 3 |
| `min_size` | 最少副本数，低于此值拒绝写入（**关键参数**） |
| `pgp_num` | PG 到 OSD 的映射数量，一般等于 `pg_num` |

**`min_size` 是最重要的一个参数：**

```text
size=3, min_size=2
→ 3 个副本丢了 1 个，仍可读写（降级运行）
→ 丢了 2 个，该 PG 的 IO 被阻塞（避免数据不一致）

如果 min_size=1：丢 2 个还能写，但数据会"幻影回滚"
```

**生产上永远不要设 `min_size=1`。**

## 11.5 五个常见故障

### 故障一：OSD 标记为 out 后疯狂重平衡

```bash
ceph -s
# osd: 30 up, 32 in       ← 2 个 out（被踢出）
# pgs: 45 remapped
```

| 原因 | 解决 |
|---|---|
| 网络抖动超过 `osd_heartbeat_grace` | 调大 `down out` 时间 |
| 单个 OSD 磁盘慢导致心跳超时 | 限制 OSD 的 IO，或换盘 |
| 主机负载过高 | 减少 `osd_max_backfills` |

调参（谨慎，会影响故障检测速度）：

```ini
[osd]
osd_heartbeat_grace = 20
osd_heartbeat_interval = 6
mon_osd_down_out_interval = 600    # 10 分钟后才标记 out
```

### 故障二：PG 卡在 `inconsistent` 或 `incomplete`

| 状态 | 含义 |
|---|---|
| `inconsistent` | 副本内容不一致，需要 scrub 修复 |
| `incomplete` | 副本缺失，无法满足 `min_size` |
| `stale` | 主 OSD 长时间未上报 |

```bash
# 查看卡住的 PG
ceph pg dump_stuck

# 对特定 PG 做 scrub / repair
ceph pg scrub 1.2a
ceph pg repair 1.2a
```

**注意：`repair` 会用一个"可信副本"覆盖其他副本，如果选错了源，会把好数据覆盖成坏数据。** 修复前先确认哪个副本是正确的。

### 故障三：写入变慢，`apply` 延迟高

```bash
ceph osd perf
# osd  commit_latency(ms)  apply_latency(ms)
#   12                  1.2              8.5     ← apply 高
```

| `apply` 高的原因 | 解决 |
|---|---|
| OSD 所在盘慢（HDD 随机写） | 拆分 journal/DB 到 SSD |
| BlueStore 的 WAL 与 DB 同盘 | 分离 |
| 大量小 IO | 用 `bluestore_prefer_deferred_size` 调优 |

### 故障四：MON 失去多数派

```bash
ceph -s
# 100% of hosts are down within quorum     ← 集群不可用
```

3 个 MON 中 2 个挂掉，就无法形成多数派，**整个集群连读都做不了**（因为拿不到最新的集群地图）。

| 应对 | 说明 |
|---|---|
| MON 分布在 3 个不同物理机/机架 | 最基本的 |
| 有 MON 恢复预案 | 从备份恢复 MON store 的流程 |
| 不要把 MON 和 OSD 混在一台机器 | 一台挂两个角色，风险叠加 |

### 故障五：容量"看起来还有，但写不进去"

```bash
ceph df
# GLOBAL:
# SIZE   AVAIL   RAW USED  %RAW USED
# 100T   20T     80T       80%
# POOLS:
# NAME   USED   %USED   MAX AVAIL
# rbd    26T    82%     6.1T      ← 池的可用只有 6T
```

**原因：Ceph 有个"full ratio"机制，`%RAW USED > 85%` 时会拒绝写入**，防止数据分布不均导致某几个 OSD 先满。

| 参数 | 默认 | 含义 |
|---|---|---|
| `mon_osd_full_ratio` | 0.95 | 全局满阈值 |
| `mon_osd_backfillfull_ratio` | 0.90 | 停止回填 |
| `mon_osd_nearfull_ratio` | 0.85 | 开始告警 |

**所以 Ceph 的实际可用容量只有 ~80%**，不是 100%。

## 11.6 运维必备的十条命令

```bash
ceph -s                            # 总览
ceph health detail                 # 健康详情（有问题的看这个）
ceph osd tree                      # OSD 拓扑
ceph osd df tree                   # 每个 OSD 的容量与使用率
ceph pg dump_stuck                 # 卡住的 PG
ceph osd perf                      # OSD 延迟排行
ceph df detail                     # 池级容量
ceph osd pool get rbd all          # 池参数
rbd ls -p rbd                      # 列出块设备
ceph daemon osd.12 perf dump       # 单 OSD 的详细指标
```

## 11.7 什么时候不该用 Ceph

| 场景 | 更合适的选择 |
|---|---|
| 只有 3 台机器、10TB | 直接 RAID + NFS |
| 只有对象存储需求 | MinIO |
| 需要极致低延迟（数据库） | 本地 NVMe |
| 没有专职运维 | 云上的托管存储 |

**Ceph 的运维成本很高**：一次 PG 卡住可能要排查一整天，一次重平衡可能影响业务数小时。**没有专人维护，不要上 Ceph。**

::: tip 一句话记住
**Ceph 的三个关键参数决定它的行为：`size`（副本数）、`min_size`（最低可用副本）、`full_ratio`（容量阈值）。** 记住这三个，一半的故障都能定位。
:::

## 11.8 这一章要记住的五件事

1. CRUSH 用算法定位数据，无元数据瓶颈，但对"心跳"很敏感。
2. `min_size` 不要设 1，否则会出现数据回滚。
3. Ceph 实际可用容量约 80%，不是 100%。
4. `apply_latency` 高通常是 BlueStore 的 WAL/DB 与数据同盘。
5. 没有专职运维，不要上 Ceph。
