<!-- part: 二、Redis -->

# 第 5 章　主从与哨兵：切换为什么总是不成功

> 主从复制的配置只有一行 `replicaof`，但“主挂了能自动切过去”这件事，涉及的判断、选主、通知、客户端重连，每一环都能出问题。

## 5.1 复制的三个阶段

```text
从库启动 → REPLICAOF host port
   ↓
① 建立连接，发送 PING / AUTH / REPLCONF
   ↓
② 全量同步（首次或无法增量时）
   主库 BGSAVE → 发 RDB → 从库加载 RDB → 主库发送这期间的写命令
   ↓
③ 增量同步（command stream）
   主库持续把写命令发给从库
```

### 全量同步的细节

```text
主库视角：
  1. fork 子进程做 BGSAVE
  2. 子进程写 RDB，主库同时把新的写命令存入 repl buffer
  3. RDB 完成，发给从库（磁盘模式：读文件发送；无盘模式：直接 socket）
  4. 从库加载 RDB（这段时间从库不响应，除非配置 replica-serve-stale-data）
  5. 主库把 buffer 里的命令补发
  6. 进入增量同步

从库视角：
  1. 收到 RDB，先清空自己的数据（FLUSHALL）
  2. 加载 RDB
  3. 回放 buffer
```

**第 1 步是很多人忽略的：全量同步会清空从库数据。** 如果从库上存了别的东西（有些团队会往从库写临时数据），全量同步后全没了。

## 5.2 PSYNC：增量同步的协商

```text
从库重连 → PSYNC <replid> <offset>
                     ↓            ↓
              上次的主库 ID    上次的复制偏移

主库判断：
  ① replid 匹配 && offset 在 backlog 范围内
     → +CONTINUE，只发 offset 之后的命令   ← 增量，快
  ② 否则
     → +FULLRESYNC <replid> <offset>，开始全量  ← 慢
```

**所以增量同步能否成功，取决于两个条件：**

```text
条件一：主库的 replid 没变（主库没重启、没被切）
条件二：offset 还在 repl-backlog 范围内
```

### 条件二的计算

```conf
repl-backlog-size 256mb
```

```text
backlog 可容纳的时长 = repl-backlog-size / 主库写入速率
```

```bash
# 估算主库写入速率
redis-cli info stats | grep instantaneous_input_kbps
# instantaneous_input_kbps:1250.00        ← 1.25 MB/s

# 256MB / 1.25MB/s ≈ 205 秒
```

**如果从库断连超过 205 秒，一定全量同步。**

### 条件一：为什么主库重启会全量

```text
主库重启后，replid 会变化（新实例生成新 ID）
从库带着旧 replid 请求 → 不匹配 → 全量
```

**Redis 4.0+ 的 replid2 机制可以避免这个**：

```text
主库 A 有 replid r1
从库 B 从 A 同步，记住 r1
A 挂了，哨兵提升 B 为主
B 生成新 replid r2，但保留 r1 作为 replid2
从库 C 带着 r1 请求 → B 发现 r1 == 自己的 replid2 → 可以增量！
```

这个机制叫 **partial resync after failover**，能显著减少切换后的全量同步。

## 5.3 主从延迟：那个被误解的指标

```bash
redis-cli -h slave info replication
```

```text
role:slave
master_host:10.0.0.1
master_port:6379
master_link_status:up
master_last_io_seconds_ago:0
master_sync_in_progress:0
slave_repl_offset:184925603
slave_priority:100
slave_read_only:1
connected_slaves:0
master_replid:8f3c...
master_replid2:0000000000000000000000000000000000000000
master_repl_offset:184925603        ← 从库看到的主库 offset
second_repl_offset:-1
repl_backlog_active:0
repl_backlog_size:268435456
repl_backlog_first_byte_offset:184925604
repl_backlog_histlen:0
```

### 延迟怎么算

```text
延迟(字节) = master_repl_offset - slave_repl_offset
```

**注意**：在从库上，`master_repl_offset` 是“从库认为主库到了哪里”（通过心跳得知），`slave_repl_offset` 是“从库自己处理到了哪里”。所以差值就是在途的字节数。

```bash
# 换算成时间，需要知道主库写入速率
delay_bytes=$((master_offset - slave_offset))
rate_bytes_per_sec=$(redis-cli -h master info stats | grep instantaneous_input_kbps | cut -d: -f2 | awk '{print $1*1024}')
delay_sec=$(echo "scale=2; $delay_bytes / $rate_bytes_per_sec" | bc)
```

### 什么时候延迟会涨

| 原因 | 表现 | 处理 |
|---|---|---|
| 网络带宽不足 | 两者差值持续增长 | 提升带宽 / 压缩 / 减少从库数 |
| 从库磁盘慢 | 从库 CPU 不高但 offset 追不上 | 换 SSD / 减少从库上的读压力 |
| 从库在做 BGSAVE | 周期性 offset 停滞 | 错开从库的 save 时间 |
| 主库有大 key 写入 | 单个命令传输久 | 拆分大 key |
| 从库有慢命令 | 从库单线程被占 | 从库只读，禁止 `KEYS` 等 |

### 从库的 `replica-serve-stale-data`

```conf
replica-serve-stale-data yes     # 默认
```

**断连时从库还继续服务（返回旧数据）**。设为 `no` 则返回 `SYNC with master in progress` 错误。

**选择**：

- 读服务（能接受旧数据）→ `yes`
- 强一致读（不能接受旧数据）→ `no`，但断连时从库不可用

## 5.4 哨兵：它到底在做什么

### 三个职责

```text
① 监控：每秒 PING 所有主从 + 其他哨兵
② 通知：发现故障时通过 Pub/Sub 通知
③ 自动故障转移：主库挂了，选一个从库提升为主
```

### 三个判断：主观、客观、仲裁

```text
主观下线（SDOWN）
  单个哨兵认为主库挂了：down-after-milliseconds 内没回复 PING

客观下线（ODOWN）
  足够多的哨兵都认为主库挂了：quorum 个哨兵报告 SDOWN

仲裁与选主
  由 leader 哨兵执行：
  ① 过滤：排除断连超过 down-after-milliseconds*10 的、priority=0 的
  ② 排序：priority 高的优先，相同则 repl_offset 大的优先
  ③ 提升：SLAVEOF NO ONE
  ④ 通知其他从库：SLAVEOF <new master>
  ⑤ 通知客户端：通过 Sentinel 的 Pub/Sub 发 +switch-master
```

### 配置里的三个陷阱

```conf
# sentinel.conf
sentinel monitor mymaster 10.0.0.1 6379 2
sentinel down-after-milliseconds mymaster 30000
sentinel failover-timeout mymaster 180000
sentinel parallel-syncs mymaster 1
```

**陷阱一：`quorum` 不是“过半”**

```conf
sentinel monitor mymaster 10.0.0.1 6379 2
```

这个 `2` 是 **quorum**（判定客观下线需要的票数），不是“多数派”。

**真正的多数派要求**：failover 需要 leader 哨兵获得 `majority = (sentinel总数 / 2) + 1` 票。

```text
3 个哨兵，quorum=2：
  2 个认为挂了 → ODOWN
  选举 leader 需要 (3/2)+1 = 2 票
  → 恰好能工作

2 个哨兵，quorum=1：
  1 个认为挂了 → ODOWN
  选举 leader 需要 (2/2)+1 = 2 票
  → 如果另一个哨兵也挂了，无法 failover

5 个哨兵，quorum=3：
  需要 3 票 ODOWN，3 票选 leader
```

**部署要求：哨兵必须是奇数，且 ≥ 3 个，部署在不同物理机上。**

**陷阱二：`down-after-milliseconds` 太短会误判**

```text
30 秒是个常见值。但如果主库在做 BGSAVE（fork 阻塞 200ms）或者网络抖动 2 秒，
PING 超时就会触发 SDOWN。
```

不过 SDOWN 只是“一个哨兵认为挂了”，要 ODOWN 需要 quorum 个哨兵都认为。**所以真正的误判需要多数哨兵同时超时**——这往往是网络分区，不是主库真挂。

**陷阱三：`failover-timeout` 与客户端超时不匹配**

```text
failover-timeout 180000（3 分钟）
但客户端连接超时设的是 30 秒

→ 主库挂了，客户端 30 秒就报错，
  sentinel 3 分钟后才完成切换
  → 中间 2.5 分钟业务全挂
```

**正确做法**：`failover-timeout` 不应该设这么长。它主要控制“重试的间隔”，不是“整体超时”。

```conf
sentinel failover-timeout mymaster 60000     # 1 分钟更合理
sentinel parallel-syncs mymaster 1            # 一次只让一个从库同步，避免全部不可用
```

## 5.5 客户端怎么知道切换了

这是最容易被忽略的一环：**Redis 切换了，但客户端还在连老主库。**

### 三种方案

| 方案 | 原理 | 优点 | 缺点 |
|---|---|---|---|
| 哨兵感知 | 客户端订阅 `+switch-master` 频道 | 秒级感知 | 需要客户端支持 |
| VIP 漂移 | keepalived 把 VIP 挂到新主 | 客户端无感 | 需要额外组件，ARP 问题 |
| 代理层 | 前面放 Twemproxy / Codis / ProxySQL | 客户端简单 | 多一跳，代理本身要高可用 |

### 哨兵感知的实现

```bash
# 订阅切换事件
redis-cli -p 26379 subscribe +switch-master
# 收到消息：
# pmessage
# +switch-master
# mymaster 10.0.0.1 6379 10.0.0.2 6379
# 格式：<master-name> <old-ip> <old-port> <new-ip> <new-port>
```

Python 客户端示例（redis-py 的 Sentinel 支持）：

```python
from redis.sentinel import Sentinel

sentinel = Sentinel(
    [('10.0.0.11', 26379), ('10.0.0.12', 26379), ('10.0.0.13', 26379)],
    socket_timeout=0.5,
    sentinel_kwargs={'password': 'sentinel-pass'}
)

# 每次都从 sentinel 获取当前 master（内部有缓存 + 事件更新）
master = sentinel.master_for('mymaster', socket_timeout=0.5, password='redis-pass')
master.set('k', 'v')

# 读从库
slave = sentinel.slave_for('mymaster', socket_timeout=0.5, password='redis-pass')
slave.get('k')
```

**关键点：`socket_timeout=0.5` 要短**。切换时老连接会一直 hang，短超时能快速失败并重取地址。

### 切换期间的客户端行为

```text
T+0     主库挂
T+30s   哨兵判定 ODOWN
T+31s   开始选主、提升从库
T+33s   新主就绪，+switch-master 事件
T+35s   客户端收到事件，重新连接
```

**这 35 秒里，写请求全部失败。** 如果你的业务不能接受 35 秒的写不可用，需要考虑：

1. 缩短 `down-after-milliseconds`（比如 10 秒）——但误判风险上升
2. 客户端降级（写请求排队重试、消息队列缓冲）
3. 上 Cluster（分片故障只影响 1/N）

## 5.6 一个真实的切换失败案例

### 现象

```text
21:03  主库所在物理机网络故障
21:04  哨兵开始报 SDOWN
21:05  三个哨兵都报 SDOWN → ODOWN
21:06  开始 failover
21:09  日志显示 "failover-abort-not-elected"
21:12  仍然没有完成切换
21:20  人工介入，手工提升
```

### 排查过程

```bash
# 1. 看哨兵日志
grep -E 'SDOWN|ODOWN|elected|failover' /var/log/redis/sentinel.log

# 输出：
# 21:06:11 +try-failover master mymaster 10.0.0.1 6379
# 21:06:11 +vote-for-leader 3a4b... 1
# 21:07:11 #failover-abort-not-elected master mymaster 10.0.0.1 6379
```

`not-elected` 意思是：**没有哨兵获得多数票**。

```bash
# 2. 看哨兵数量
redis-cli -p 26379 sentinel master mymaster
# num-other-sentinels:2      ← 一共 3 个哨兵

# 3. 看其他哨兵的状态
redis-cli -p 26379 sentinel sentinels mymaster
# 显示每个哨兵的 flags
# flags=master,o_down 的哨兵不参与投票？
# flags=s_down 的哨兵可以投票
```

### 根因

第三个哨兵（`10.0.0.13`）和另外两个不在同一个网络段，它的 `sentinel.conf` 里配的 `mymaster` 地址还是**老 IP**（半年前迁移过一次，只改了两个哨兵的配置）。

```text
哨兵 A（10.0.0.11）：认为主库 10.0.0.1 挂了
哨兵 B（10.0.0.12）：认为主库 10.0.0.1 挂了
哨兵 C（10.0.0.13）：连的是 10.0.0.9（老地址），认为"主库正常"
                    → 不投票，还反过来认为 A、B 有问题
```

三票里只有两票同意，但 leader 选举需要 `(3/2)+1 = 2` —— 有 2 票应该够。**问题在于哨兵 A 和 B 的投票相互冲突**：Redis 哨兵的选举采用 **Raft 风格的 epoch 投票**，A 先发起投票给自己，B 在同一 epoch 里可能已经投给了自己，导致双方都拿不到 2 票。

**真正的原因是配置漂移**：3 个哨兵的配置不一致。

### 修复

```bash
# 1. 统一配置：用 sentinel reset 让哨兵重新发现
redis-cli -h 10.0.0.11 -p 26379 sentinel reset mymaster
redis-cli -h 10.0.0.12 -p 26379 sentinel reset mymaster
redis-cli -h 10.0.0.13 -p 26379 sentinel reset mymaster

# 2. 校验三个哨兵看到的一致
for h in 10.0.0.11 10.0.0.12 10.0.0.13; do
  echo "=== $h"
  redis-cli -h $h -p 26379 sentinel master mymaster | paste - - | grep -E 'ip|port|num-slaves|num-other-sentinels'
done

# 3. 每次变更后用这个脚本做一致性检查（必做！）
```

### 一致性检查脚本

```bash
#!/bin/bash
# /usr/local/bin/sentinel-consistency.sh
SENTINELS="10.0.0.11 10.0.0.12 10.0.0.13"
MASTER_NAME=${1:-mymaster}

for h in $SENTINELS; do
  info=$(redis-cli -h "$h" -p 26379 -t 2 sentinel master "$MASTER_NAME" 2>/dev/null)
  if [ -z "$info" ]; then
    echo "FAIL  $h 无法连接"
    continue
  fi
  ip=$(echo "$info" | grep -A1 '^ip$' | tail -1)
  port=$(echo "$info" | grep -A1 '^port$' | tail -1)
  slaves=$(echo "$info" | grep -A1 '^num-slaves$' | tail -1)
  others=$(echo "$info" | grep -A1 '^num-other-sentinels$' | tail -1)
  flags=$(echo "$info" | grep -A1 '^flags$' | tail -1)
  echo "$h  主库=$ip:$port  从库=$slaves  其他哨兵=$others  flags=$flags"
done

echo "--- 期望：三个哨兵的主库地址一致，num-other-sentinels 都等于 $(( $(echo $SENTINELS | wc -w) - 1 ))"
```

**这个脚本应该每天跑，或者至少每次变更后跑。**

::: warn 小心踩坑
**哨兵配置会自己修改自己。** `sentinel.conf` 在 failover 后会被哨兵改写（写入新的主库地址、新的 epoch）。所以：

1. 不能把 `sentinel.conf` 放在只读文件系统或 Git 里覆盖部署
2. 必须由 Redis 进程有写权限
3. 用配置管理工具时要小心“回滚覆盖”
:::

## 5.7 哨兵的局限：什么时候该上 Cluster

| 场景 | 哨兵够吗 | 原因 |
|---|---|---|
| 单机内存 < 64GB，能装下 | 够 | 一主两从，读扩展 |
| 需要 > 64GB | **不够** | 单实例 fork 时间不可接受 |
| 写入 QPS > 10 万 | **不够** | 单线程瓶颈 |
| 需要读写分离且读远多于写 | 够 | 加从库 |
| 不能接受 30 秒写不可用 | **不够** | 哨兵切换有固定延迟 |

**判断标准就一句：内存能不能装进一台机器。** 装不下就得上 Cluster 或代理分片。

::: tip 一句话记住
哨兵不复杂，复杂的是**“几个哨兵的配置是否一致”**。
`failover-abort-not-elected` 这个错误 90% 是配置漂移，不是选举算法有问题。
:::

::: note 补充说明
Redis 6.0 之后官方推荐的方向是 Cluster，但哨兵并没有被废弃。对于“单机内存装得下、写入 QPS 不高、只需要主从+读扩展”的场景，哨兵+一主两从仍然是运维成本最低的方案。Cluster 的代价是：客户端必须支持 MOVED/ASK 重定向、跨 slot 操作受限、运维复杂度显著上升。
:::

::: do 动手试试
搭一个最小哨兵环境，跑一次故障转移：

```bash
# 环境：一主两从三哨兵，用不同端口模拟
mkdir -p /tmp/rt/{6379,6380,6381,26379,26380,26381}

# 主库
redis-server --port 6379 --daemonize yes --dir /tmp/rt/6379 --logfile /tmp/rt/6379/log
# 从库
redis-server --port 6380 --daemonize yes --replicaof 127.0.0.1 6379 --dir /tmp/rt/6380
redis-server --port 6381 --daemonize yes --replicaof 127.0.0.1 6379 --dir /tmp/rt/6381

# 哨兵（每个端口一个配置文件）
for p in 26379 26380 26381; do
  cat > /tmp/rt/$p/sentinel.conf <<EOF
port $p
daemonize yes
sentinel monitor mymaster 127.0.0.1 6379 2
sentinel down-after-milliseconds mymaster 5000
sentinel failover-timeout mymaster 20000
logfile /tmp/rt/$p/log
EOF
  redis-server /tmp/rt/$p/sentinel.conf --sentinel
done

# 观察事件流
redis-cli -p 26379 subscribe +switch-master +sdown +odown +failover-state-*

# 另一个终端杀掉主库
redis-cli -p 6379 shutdown nosave

# 观察：多久后完成切换？新主是谁？
redis-cli -p 26379 sentinel get-master-addr-by-name mymaster

# 把老主库拉回来，看它是否被降级为从库
redis-server --port 6379 --daemonize yes --dir /tmp/rt/6379
sleep 5
redis-cli -p 6379 info replication | head -3
# role:slave            ← 哨兵自动把它变成了从库
```
:::
