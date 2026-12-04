<!-- part: 四、其他中间件 -->

# 第 15 章　Elasticsearch：分片、堆与查询

> ES 的问题几乎都能归到三件事上：**分片太多或太大**、**堆不够或被 GC 卡住**、**查询写得太贵**。运维要做的判断是：这三件事里是哪一件。

## 15.1 分片：设计决定未来

```text
index（索引）= 多个 primary shard
每个 primary shard 可以有 N 个 replica shard
shard = 一个 Lucene 索引实例（独立的 segment 文件集合）
```

```text
一个 100GB 的索引，5 primary + 1 replica
→ 实际存储 200GB（每个分片都被完整复制一份）
→ 分布在若干节点上
```

### 分片大小的黄金区间

```text
单分片大小：10GB – 50GB
（经验值，官方建议 < 50GB，很多团队用 30GB）

为什么不能太大：
  ① 恢复慢（一个 100GB 分片恢复要几十分钟）
  ② merge 慢（大 segment 合并耗 IO 和 CPU）
  ③ 单分片是一个 Lucene 实例，查询只能单线程用一个核

为什么不能太小：
  ① 每个分片有固定开销（约几十 MB 堆 + 文件句柄）
  ② 分片过多会让集群状态变大，master 压力高
  ③ 1000 个 1GB 的分片，不如 20 个 50GB 的分片
```

**分片数计算公式**：

```text
分片数 = 索引总大小 / 30GB，向上取整
但不超过 数据节点数 × 每节点核数 × 1.5

例：300GB 数据，6 个数据节点，每节点 16 核
  按大小：300 / 30 = 10 个分片
  按上限：6 × 16 × 1.5 = 144
  → 取 10 个分片，1 副本
```

### 分片过多的灾难

```text
一个真实案例：日志系统按天建索引，每天 1 个索引 10 分片
保留 90 天 → 900 个索引 → 9000 个分片（含副本 18000 个）

后果：
① 集群状态（cluster state）有几十 MB，每次变更要广播给所有节点
   → master 每次 publish 要几百毫秒
② master 内存被 cluster state 吃掉几个 GB
③ 每次重启要恢复 18000 个分片，几小时
④ 查询要跨 900 个索引（如果没有路由），协调节点负担极重
```

```bash
# 检查分片数
curl -s 'localhost:9200/_cat/shards' | wc -l
curl -s 'localhost:9200/_cat/indices?v&s=pri:desc' | head -20

# 检查集群状态大小
curl -s 'localhost:9200/_cluster/state' | wc -c

# 单个节点的分片数（官方建议 < 每 GB 堆 20 个分片）
curl -s 'localhost:9200/_cat/allocation?v'
# shards disk.indices disk.used disk.avail disk.total disk.percent host ip node
#    600         50gb      60gb      140gb      200gb           30 host1 1.1.1.1 n1
# 600 分片，堆 16GB → 600/16 = 37.5 个分片/GB 堆 → 超标
```

### 路由：让查询只碰一个分片

```json
// 默认：按 _id 哈希到某个分片
// 查询时必须广播到所有分片

// 用 routing 让同一组数据落在同一分片
PUT /orders/_doc/1?routing=user-123
{ "user": "user-123", "amount": 100 }

// 查询时带 routing，只查一个分片
GET /orders/_search?routing=user-123
{ "query": { "term": { "user": "user-123" } } }
```

```text
效果：查询从"5 个分片并发查"变成"1 个分片查"
延迟能降 3–5 倍（取决于分片数）
```

**代价**：routing 值分布不均会导致数据倾斜（某个分片特别大）。

### 索引模板与 ILM

```json
PUT _index_template/logs-template
{
  "index_patterns": ["logs-*"],
  "template": {
    "settings": {
      "number_of_shards": 3,
      "number_of_replicas": 1,
      "refresh_interval": "30s"
    }
  }
}
```

```json
// ILM：自动滚动、缩减、删除
PUT _ilm/policy/logs-policy
{
  "policy": {
    "phases": {
      "hot": {
        "min_age": "0ms",
        "actions": {
          "rollover": { "max_primary_shard_size": "30gb", "max_age": "1d" }
        }
      },
      "warm": {
        "min_age": "3d",
        "actions": {
          "shrink": { "number_of_shards": 1 },
          "forcemerge": { "max_num_segments": 1 },
          "set_priority": { "priority": 50 }
        }
      },
      "delete": {
        "min_age": "30d",
        "actions": { "delete": {} }
      }
    }
  }
}
```

**ILM 的价值**：`rollover` 让索引大小可控（不会出现一个 500GB 的索引），`shrink` 把旧索引的分片数减到 1（大幅减少分片总数）。

## 15.2 堆：为什么不能超过 31GB

```text
① 不超过物理内存的 50%
   剩下 50% 留给 Lucene 的段文件页缓存
   ES 的读性能严重依赖页缓存命中率

② 不超过 31GB（压缩指针的边界）
   JVM 在堆 < 32GB 时可以用 32 位压缩指针
   对象引用从 8 字节变 4 字节
   → 同样的数据占一半内存
   
   超过 32GB → 关闭压缩指针 → 对象变大一倍
   → 实际可用内存反而变少
```

```yaml
# jvm.options
-Xms16g
-Xmx16g
```

**`-Xms` 和 `-Xmx` 必须相等**，否则堆在 GC 后可能被收缩，然后又要扩，形成抖动。

```bash
# 检查
curl -s 'localhost:9200/_nodes/stats/jvm?pretty' | grep -E 'heap_used|heap_max'
ps -o pid,rss,cmd -p $(pgrep -f elasticsearch) | head -2
```

### 内存锁定

```yaml
# elasticsearch.yml
bootstrap.memory_lock: true
```

```text
作用：阻止 JVM 堆被 swap 到磁盘
不锁的后果：GC 或空闲时堆被换出，下次访问时 major page fault
           → 延迟从几毫秒飙到几百毫秒
```

```bash
# 检查是否生效
curl -s 'localhost:9200/_nodes?filter_path=nodes.*.process.mlockall'
# {"nodes":{"abc":{"process":{"mlockall":true}}}}

# 如果失败（常见于 systemd 限制）
# systemd unit 里要加：
# [Service]
# LimitMEMLOCK=infinity
```

## 15.3 GC：那些“指标正常但很慢”的时刻

```text
ES 使用的 GC 是 G1（7.x+）
G1 的问题是：young GC 频繁，old GC 偶尔发生但很慢

典型症状：
  p99 延迟从 20ms 涨到 3 秒，持续 2–5 秒后恢复
  CPU 没有明显上升
  所有节点同时出现（因为请求是分散的）
```

```bash
# 看 GC 日志
grep -E 'Pause Young|Pause Full' /var/log/elasticsearch/gc.log | tail -20
# [2024-01-01T10:00:00.000+0800] GC(12345) Pause Young (Normal) (G1 Evacuation Pause) 8192M->4096M(16384M) 82.3ms
# [2024-01-01T10:05:00.000+0800] GC(12400) Pause Full (G1 Compaction Pause) 16000M->8000M(16384M) 4123.5ms
#                                                                                                            ↑ 4 秒！
```

**Full GC 4 秒 = 这个节点 4 秒不响应任何请求。**

### 一个被忽略的放大效应

```text
ES 的协调节点（coordinating node）会把查询广播到所有分片，等所有结果回来，再合并

如果分成 5 个分片，分布在 5 个节点
其中一个节点在做 4 秒的 Full GC
→ 那个分片的响应延迟 4 秒
→ 协调节点要等它
→ 整个查询延迟 4 秒
→ 即使其他 4 个分片 10ms 就返回了

**一个节点的 GC 拖垮了整条查询链**
```

**缓解手段**：

```json
// ① 查询时允许部分分片失败（返回部分结果）
GET /logs/_search?allow_partial_search_results=true
// 默认就是 true，但要注意：结果可能不完整

// ② 用 preference 让同一查询固定走同一批分片（有缓存收益，但也会集中压力）
GET /logs/_search?preference=_local

// ③ 减少分片数（分片少了，跨节点等待的概率也低）
```

## 15.4 查询性能：三个最常见的坑

### 坑一：深分页

```json
// 慢：from + size 深分页
GET /logs/_search
{ "from": 10000, "size": 10 }

// 为什么慢：每个分片都要取出 from+size 条，协调节点合并后取第 10000-10010 条
// 5 个分片 → 每个取 10010 条，共 50050 条，只为返回 10 条
```

```json
// 快：search_after（游标）
GET /logs/_search
{
  "size": 10,
  "sort": [{"timestamp": "desc"}, {"_id": "asc"}],
  "search_after": [1700000000000, "abc123"]
}
```

```text
search_after 的限制：
✗ 不能跳页（只能一页一页往后翻）
✓ 适合无限滚动、导出

如果需要跳页且数据量大：
→ 用 scroll（快照，不适合实时）
→ 或者用 ES 之外的方案（ClickHouse 之类）
```

### 坑二：聚合的基数爆炸

```json
// 危险：高基数聚合
GET /logs/_search
{
  "size": 0,
  "aggs": {
    "users": {
      "terms": { "field": "user_id", "size": 100000 }
    }
  }
}
```

```text
user_id 有 1000 万个不同值
→ 每个分片都要构建 1000 万项的 hash 表
→ 堆瞬间爆掉
→ 结果还要在协调节点合并（1000 万项的归并）

这就是"一条查询把集群搞挂"的典型
```

```json
// 缓解一：用 composite aggregation（分页，内存可控）
GET /logs/_search
{
  "size": 0,
  "aggs": {
    "users": {
      "composite": {
        "size": 1000,
        "sources": [{ "u": { "terms": { "field": "user_id" } } }]
      }
    }
  }
}
// 每次返回 1000 个桶 + after_key，循环取

// 缓解二：用 cardinality（估算，不精确）
"aggs": { "unique_users": { "cardinality": { "field": "user_id" } } }
// HyperLogLog++，内存 O(1)，误差约 1-2%

// 缓解三：加 search.max_buckets 硬限制（默认 65536）
```

```json
// 全局限制（防患于未然）
PUT _cluster/settings
{
  "persistent": {
    "search.max_buckets": 20000,
    "search.max_open_scroll_context": 500
  }
}
```

### 坑三：mapping 设计错误

```json
// 错误一：字符串字段默认既 text 又 keyword（双份索引）
// 错误二：用 text 字段做 term 查询（分词后匹配不到）
// 错误三：dynamic mapping 让数值变成 long/float（精度和空间浪费）
// 错误四：每个字段都 doc_values: true（不需要排序/聚合的字段浪费空间）
```

```json
// 好的 mapping
PUT /orders
{
  "mappings": {
    "dynamic": "strict",
    "properties": {
      "order_id":  { "type": "keyword" },
      "user_id":   { "type": "keyword" },
      "amount":    { "type": "scaled_float", "scaling_factor": 100 },
      "status":    { "type": "keyword" },
      "created_at":{ "type": "date" },
      "remark":    {
        "type": "text",
        "fields": { "raw": { "type": "keyword", "ignore_above": 256 } }
      }
    }
  }
}
```

```text
关键点：
① dynamic: strict → 新字段写入直接报错，避免 mapping 爆炸
② 只用 keyword 的字段不要加 text
③ 金额用 scaled_float（存整数，避免浮点误差）
④ text 需要精确匹配时加 .raw 子字段
```

## 15.5 集群健康与故障

```bash
curl -s 'localhost:9200/_cluster/health?pretty'
```

```json
{
  "cluster_name": "prod",
  "status": "yellow",
  "number_of_nodes": 6,
  "number_of_data_nodes": 6,
  "active_primary_shards": 300,
  "active_shards": 550,
  "relocating_shards": 2,
  "initializing_shards": 0,
  "unassigned_shards": 50,
  "delayed_unassigned_shards": 0,
  "number_of_pending_tasks": 3,
  "number_of_in_flight_fetch": 0,
  "task_max_waiting_in_queue_millis": 0,
  "active_shards_percent_as_number": 91.6
}
```

| 状态 | 含义 | 严重性 |
|---|---|---|
| `green` | 所有主分片和副本都分配了 | OK |
| `yellow` | 主分片都分配了，但有副本未分配 | 可用，但无冗余 |
| `red` | **有主分片未分配** | 部分数据不可用 |

### unassigned_shards 的排查

```bash
# 看哪些分片未分配，以及原因
curl -s 'localhost:9200/_cat/shards?v&h=index,shard,prirep,state,node,unassigned.reason' | grep UNASSIGNED

# 详细原因
curl -s 'localhost:9200/_cluster/allocation/explain?pretty'
```

```json
{
  "index": "logs-2024.01.01",
  "shard": 2,
  "primary": true,
  "current_state": "unassigned",
  "unassigned_info": {
    "reason": "NODE_LEFT",
    "at": "2024-01-01T10:00:00",
    "details": "node_left [abc123]"
  },
  "can_allocate": "no",
  "allocate_explanation": "cannot allocate because allocation is not permitted to any of the nodes",
  "node_allocation_decisions": [
    {
      "node_name": "node-3",
      "deciders": [
        { "decider": "disk_threshold", "decision": "NO",
          "explanation": "the node is above the high watermark cluster setting [85%]" }
      ]
    }
  ]
}
```

**`_cluster/allocation/explain` 是 ES 运维最有用的一个 API**——它直接告诉你“为什么分片分配不了”。

### 常见的分配失败原因

```text
① 磁盘水位：node 磁盘使用超过 low（85%）/ high（90%）/ flood（95%）
   → 清理磁盘、调水位阈值、加节点

② 分片数上限：cluster.max_shards_per_node（默认 1000）
   → 加节点，或调大（谨慎）

③ 节点属性不匹配：索引要求 hot/warm 属性，但没有节点有
   → 检查 index.routing.allocation.require.*

④ 主分片丢失，有同 ID 的残留数据
   → 用 allocate_stale_primary 强制分配（数据可能旧）

⑤ 等待 master 处理（pending tasks 积压）
   → 看 _cluster/pending_tasks
```

```json
// 磁盘水位的默认值
PUT _cluster/settings
{
  "persistent": {
    "cluster.routing.allocation.disk.watermark.low": "85%",
    "cluster.routing.allocation.disk.watermark.high": "90%",
    "cluster.routing.allocation.disk.watermark.flood_stage": "95%"
  }
}
```

```text
到 low（85%）：不再往该节点分配新分片
到 high（90%）：尝试把分片迁走
到 flood（95%）：索引被设为 read_only_allow_delete，**只能删不能写**
```

**flood_stage 是最危险的**：整个索引变成只读，业务写入全部失败。

```json
// 解除只读（清理磁盘后）
PUT /_all/_settings
{ "index.blocks.read_only_allow_delete": null }
```

## 15.6 运维速查

```bash
# 集群状态
curl -s 'localhost:9200/_cluster/health?pretty'

# 节点列表与资源
curl -s 'localhost:9200/_cat/nodes?v&h=name,ip,heap.percent,disk.used_percent,cpu,load_1m,node.role'

# 索引列表（按大小排序）
curl -s 'localhost:9200/_cat/indices?v&s=store.size:desc' | head -20

# 分片分布
curl -s 'localhost:9200/_cat/allocation?v'

# 慢查询日志（需要先开启）
PUT /logs/_settings
{ "index.search.slowlog.threshold.query.warn": "2s",
  "index.search.slowlog.threshold.query.info": "500ms",
  "index.search.slowlog.threshold.fetch.warn": "1s" }
# 日志在 /var/log/elasticsearch/<cluster>_index_search_slowlog.log

# 正在跑的查询（超过 5 秒的）
curl -s 'localhost:9200/_tasks?pretty&actions=*search*' | \
  python -c "import sys,json; d=json.load(sys.stdin); [print(t['task']['node'], t['task']['description']) for t in d.get('tasks',{}).values()]"

# 杀掉一个慢查询
curl -X POST 'localhost:9200/_tasks/<task_id>/_cancel'

# 手动触发 force merge（低峰做）
curl -X POST 'localhost:9200/logs-2024.01.01/_forcemerge?max_num_segments=1'

# 重新分配（把未分配的分片强行分配）
curl -X POST 'localhost:9200/_cluster/reroute?retry_failed=true'
```

::: tip 一句话记住
ES 的三个数字：**单分片 10–50GB、堆不超过物理内存一半且不超过 31GB、每 GB 堆不超过 20 个分片。**
三个都守住，90% 的 ES 事故不会发生。
:::

::: warn 小心踩坑
- **`from + size` 深分页会打挂集群**，用 `search_after`。
- **高基数 terms 聚合会 OOM**，用 composite 或 cardinality。
- **`bootstrap.memory_lock` 不开，堆会被 swap**，延迟抖动难以解释。
- **磁盘到 95% 索引变只读**，业务写入全失败。
- **分片数超过 1000/节点** 会导致 master 压力过大，用 ILM 的 shrink 减少旧索引分片。
- **`dynamic: strict` 不做，mapping 会爆炸**（字段数有上限 1000）。
:::

::: note 补充说明
ES 8.x 默认开启安全（TLS + 认证），`curl localhost:9200` 不再直接可用，需要 `-u user:pass --cacert`。同时 8.x 移除了 mapping types（7.x 已经是单 type），升级时要检查旧索引的兼容性。用 `_migration` API（`GET /_migration/deprecated`）可以提前发现不兼容项。
:::

::: do 动手试试
复现一次“深分页”的性能差异：

```bash
# 1. 造 100 万文档
curl -X POST 'localhost:9200/deep-test/_bulk?refresh=true' -H 'Content-Type: application/json' --data-binary @<(python -c "
import json
for i in range(1000000):
    print(json.dumps({'index':{'_id':i}}))
    print(json.dumps({'n':i,'s':'text'+str(i)}))
")

# 2. 对比两种查法的耗时
time curl -s 'localhost:9200/deep-test/_search' -H 'Content-Type: application/json' -d '{"from":100000,"size":10}'

time curl -s 'localhost:9200/deep-test/_search' -H 'Content-Type: application/json' -d '{"size":10,"sort":[{"n":"asc"}],"search_after":[100000]}'

# 3. 观察堆使用变化
curl -s 'localhost:9200/_nodes/stats/jvm?filter_path=nodes.*.jvm.mem.heap_used_in_bytes'
```
:::
