# 第 34 章　数据栈工程化:特征库、向量库与血缘

<!-- part: 第八部分 · 数据与治理 -->

第 30 章讲 MLOps 的三根支柱:实验管理、模型注册、流水线。这一章讲第四根,也是最容易被遗忘的那根:**数据本身怎么管。**

一个真实场景:模型上线半年,效果慢慢掉了。你去查原因:

```text
"是不是数据变了?"
  → 打开训练脚本,发现读的是 s3://data/features/v3/
  → 这个 v3 是谁生成的?什么时候?用的什么 SQL?
  → 没人知道。生成脚本被删了。原始数据也被覆盖了。

"那我用现在的数据重训一遍看看?"
  → 重训出来的模型,和线上那个完全不同
  → 因为线上那个用的数据,已经不存在了
```

**这就是数据栈要解决的问题:让每一个"数据快照"都能被找到、被解释、被复现。**

## 34.1 三件东西,三种职责

```text
特征库(Feature Store)
  解决:训练和推理用的特征不一致
  关键:同一个特征定义,两边都能取

向量库(Vector DB)
  解决:RAG 和语义检索
  关键:大规模近邻搜索 + 元数据过滤

数据血缘(Lineage)
  解决:"这个模型用的是哪份数据"
  关键:每一份数据都能追溯到源头
```

三者经常被混为一谈,但它们的失败模式完全不同。

## 34.2 训练-推理偏移:特征库要解决的真问题

### 问题长什么样

```python
# 训练时(pandas,离线)
df["avg_order_7d"] = df.groupby("user_id")["amount"].transform(
    lambda s: s.rolling("7D").mean())

# 推理时(线上服务,实时)
# 服务端只有"当前这一笔订单",算不出 7 天滚动均值
# 于是工程师写了一个"近似版本":
avg_order_7d = last_7d_amount_sum / max(last_7d_order_count, 1)
```

两个实现的差别:

```text
离线:  滚动窗口,按时间戳精确切分,含当天
线上:  用计数器维护,可能有延迟,口径不同
       → 同一个用户,离线算出 235.7,线上算出 241.2
```

**训练-推理偏移(training-serving skew)就是这么产生的。** 它是模型上线后效果打折的头号原因。

```text
症状:离线 AUC 0.85,线上 0.72
排查顺序:
  ① 是不是标签延迟导致的? → 查标签时间对齐
  ② 是不是流量分布不同?   → 对比特征分布
  ③ 是不是特征算错了?     → 逐特征对比离线/线上值  ← 90% 是这里
```

### 特征库怎么解决

核心思路:**特征的"定义"只写一次,离线和线上都从这份定义生成。**

```python
# 用 Feast 定义一个特征
from feast import Entity, FeatureView, Field, FileSource
from feast.types import Float32, Int64
from datetime import timedelta

user = Entity(name="user_id", join_keys=["user_id"])

order_source = FileSource(
    path="s3://data/orders.parquet",
    timestamp_field="event_timestamp",
)

user_stats = FeatureView(
    name="user_order_stats",
    entities=[user],
    ttl=timedelta(days=30),
    schema=[
        Field(name="avg_order_7d", dtype=Float32),
        Field(name="order_count_30d", dtype=Int64),
    ],
    source=order_source,
)
```

```python
# 训练时:拿历史特征
from feast import FeatureStore

store = FeatureStore(repo_path="./feature_repo")

training_df = store.get_historical_features(
    entity_df=entity_df,                      # 含 user_id + event_timestamp
    features=["user_order_stats:avg_order_7d",
              "user_order_stats:order_count_30d"],
).to_df()

# 推理时:拿最新特征(同一个定义!)
online = store.get_online_features(
    features=["user_order_stats:avg_order_7d",
              "user_order_stats:order_count_30d"],
    entity_rows=[{"user_id": 12345}],
).to_dict()
```

**关键在 `get_historical_features` 的时间语义:它按 `event_timestamp` 取"那个时间点之前最新"的特征值,而不是拿今天的最新值。** 这一条就防住了第 5 章讲的时间泄漏里最难防的一种——**标签泄漏**。

举个具体例子说明它挡掉了什么:

```python
# 朴素写法(有严重泄漏)
# 用"今天算出来的用户等级"拼到"3 个月前的样本"上
df = samples.merge(user_level_today, on="user_id")
# 问题:3 个月前这个用户还是普通会员,现在才升到 VIP。
#       模型学到了"VIP 用户更容易下单",而这个信息当时根本不存在。

# point-in-time 写法
# 按每个样本的事件时间,取"那一刻"的等级
df = store.get_historical_features(
    entity_df=samples[["user_id", "event_timestamp"]],
    features=["user_level:level"],
).to_df()
# 拿到的是"3 个月前那一刻"的真实等级
```

**这个 bug 的危害在于:离线指标会变得极好,线下完全看不出来。** AUC 从 0.72 涨到 0.91,你以为是特征好,其实是在作弊。上线后立刻打回原形——因为线上拿不到"未来的"等级。

这里还有一个更隐蔽的变体,几乎每个团队都踩过:

```text
特征里包含"用户历史累计"这类聚合量,比如 total_orders

朴素计算:在今天的全量数据上 groupby user_id sum()
    → 2024 年的样本里,也包含 2025 年的订单量
    → 严重泄漏

正确计算:对每个样本的时间点,只聚合该时间点之前的数据
    → 这就是 point-in-time 聚合
```

```sql
-- 正确的 point-in-time 聚合(窗口函数)
SELECT
    s.user_id,
    s.event_timestamp,
    COALESCE(SUM(o.amount) FILTER (
        WHERE o.event_timestamp <= s.event_timestamp
    ), 0) AS total_orders_pt
FROM samples s
LEFT JOIN orders o
    ON s.user_id = o.user_id
   AND o.event_timestamp <= s.event_timestamp   -- 关键:只算过去的
GROUP BY s.user_id, s.event_timestamp;
```

**这就是特征库存在的真正理由。** 不是"方便复用",而是"**用工程手段强制 point-in-time 正确**"。手写 SQL 每次都要记得加这个条件,迟早有一次会忘;特征库把它做进了 API 里。

::: warn
**特征库最容易犯的三个错:**

1. **只上"在线存储",不管"时间点正确性"。** 很多人以为特征库就是 Redis 缓存。实际上核心价值是 `get_historical_features` 的 point-in-time join——它在训练集里重建"当时能看到的特征"。只做缓存的话,用 Redis 就够了,不需要特征库。

2. **TTL 设得太长。** TTL 定义"特征的有效期"。如果设 90 天,而用户 100 天没下单,online 查询会返回一个 100 天前的值——这个值在训练时根本不存在(训练时空值会被填默认值)。**TTL 必须和训练时的"空值处理"一致。**

3. **实体定义不一致。** 训练用 `user_id`,推理用 `uid`,join 不上,静默返回 None,再被填成 0。**整个特征列全是 0,模型照样跑,只是不准。**
:::

### 什么时候需要特征库

诚实地说,**大部分团队不需要**。

```text
不需要:
  · 特征少于 50 个
  · 只有离线训练,没有实时推理
  · 一个模型,不是多模型共享特征

需要:
  · 多个模型复用同一批特征(否则每个模型都要重写一遍)
  · 实时推理,且特征需要窗口聚合(7天/30天)
  · 特征数量超过 200,需要发现和治理
  · 有合规要求,必须证明"训练时用了什么特征"
```

**一个中间方案值得提一下:如果只需要"防泄漏"这一个能力,不用上完整特征库。**

```python
# 一个 50 行的工具函数,就能强制所有训练集走 point-in-time
def pit_join(samples, events, on, time_col, aggs, window=None):
    """
    samples: 样本表,必须有 event_timestamp
    events:  事件表(订单、点击、登录)
    aggs:    聚合规则,如 {"amount": ["sum", "mean", "count"]}
    """
    import pandas as pd

    out = []
    for _, s in samples.iterrows():
        e = events[
            (events[on] == s[on]) &
            (events[time_col] <= s["event_timestamp"])     # 只看过去
        ]
        if window:
            e = e[e[time_col] > s["event_timestamp"] - window]

        row = {on: s[on], "event_timestamp": s["event_timestamp"]}
        for col, funcs in aggs.items():
            for f in funcs:
                row[f"{col}_{f}"] = getattr(e[col], f)() if len(e) else 0.0
        out.append(row)

    return pd.DataFrame(out)
```

这段代码慢(逐样本循环),但它把"只看过去"这件事**写死在流程里**,不依赖写 SQL 的人记不记得。数据量小的时候,这个方案比部署一套特征库划算得多。

## 34.3 向量库:选型和三个必知参数

RAG 需要它,语义检索需要它。市场上有十几种产品,但关键的差别只有几个维度:**规模、过滤能力、运维成本。**

| 产品 | 类型 | 千万级以下 | 十亿级 | 元数据过滤 | 运维成本 |
|---|---|---|---|---|---|
| **FAISS** | 库 | 极快 | 快 | 弱(要自己实现) | 需自建服务 |
| **Qdrant** | 服务 | 快 | 快 | 强 | 中 |
| **Milvus** | 服务 | 中 | 极快 | 强 | 高(依赖多) |
| **pgvector** | PG 扩展 | 快 | 慢 | 强(SQL) | 极低 |
| **Chroma** | 库/服务 | 快 | 不支持 | 中 | 极低 |
| **Elasticsearch** | 搜索引擎 | 快 | 快 | 极强 | 中 |

**选型决策:**

```text
已有 PostgreSQL,数据量 < 1000 万
  → pgvector。零新增组件,维护成本最低,SQL 过滤最灵活

独立服务,1000 万 ~ 1 亿
  → Qdrant。性能好,运维简单,过滤能力强

1 亿以上,有条件上 K8s
  → Milvus。为规模而生,但组件多(etcd/minio/pulsar)

只需要离线批量检索(不像服务)
  → FAISS。零依赖,一行 import,最快
```

### 三个必知参数

```python
from qdrant_client import QdrantClient, models

client = QdrantClient(host="localhost", port=6333)
client.create_collection(
    collection_name="docs",
    vectors_config=models.VectorParams(
        size=1024,                          # ① 维度:必须和 embedding 模型一致
        distance=models.Distance.COSINE,    # ② 距离:归一化后用 COSINE 或 DOT
    ),
    hnsw_config=models.HnswConfigDiff(
        m=16,                               # ③ 每个节点的连接数
        ef_construct=200,                   # 建索引时的候选数
    ),
)
```

**这三个参数的实际影响:**

```text
① size:写错了直接报错,不算坑。但如果换了 embedding 模型没重建库,
  那就是"能跑但召回完全错误"——最危险的一类 bug。

② distance:COSINE 要求向量已归一化,或库内部会归一化。
   如果你已经 L2 归一化过,用 DOT 更快(省一次计算)。
   ⚠ 用 EUCLID 配归一化向量,排序是对的但数值区间不同,
     阈值判断会全错。

③ m / ef_construct:
   m=16    默认,内存和召回平衡
   m=32    召回略高,内存 ×2
   ef_construct=200   建索引慢但召回高;100 也行
   ⚠ 查询时的 ef_search 才是运行时旋钮,默认 often 太小
```

```python
# 查询时显式指定 ef_search,这是召回率的直接旋钮
results = client.search(
    collection_name="docs",
    query_vector=q,
    limit=10,
    search_params=models.SearchParams(hnsw_ef=128),   # 默认可能只有 64
    query_filter=models.Filter(                        # 元数据过滤
        must=[models.FieldCondition(
            key="tenant_id", match=models.MatchValue(value="acme"))]
    ),
)
```

::: warn
**向量库最大的坑:过滤 + 向量搜索的"召回塌陷"。**

```text
场景:1000 万条向量,按 tenant_id 过滤后只剩 5000 条

朴素做法:先做 ANN 搜索取 top-1000,再过滤
  → top-1000 里可能只有 5 条属于这个 tenant
  → 结果少了,召回崩了

正确做法:带过滤的 ANN 搜索(filter-aware HNSW)
  → 在搜索时就沿着"只含该 tenant 的图节点"走
  → Qdrant / Milvus 支持;pgvector 的 ivfflat 不支持,
     要用 hnsw 并按 tenant 分区表
```

**如果你的过滤条件很强(过滤后剩 <1%),必须用支持 filter-aware 的库,或者给每个大租户单独建 collection。**
:::

## 34.4 数据血缘:让每一份数据都能被追问

血缘要回答四个问题:

```text
① 这个模型是用哪份数据训的?
② 这份数据是从哪些原始表算出来的?
③ 中间用了什么 SQL / 什么参数?
④ 如果某张源表出错,会影响哪些模型?
```

最后一条(影响面分析)是血缘最大的价值——**上游出问题时,能立刻知道该召回哪些模型。**

```python
# 用代码记录血缘,最简单也最可靠
from dataclasses import dataclass, field
from datetime import datetime
import json, hashlib

@dataclass
class DataNode:
    name: str
    kind: str                    # table / file / query / model
    uri: str
    hash: str = ""
    parents: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def fingerprint(self):
        """内容指纹:自己和所有上游的组合"""
        raw = (self.uri + self.hash +
               "".join(p.fingerprint() for p in self.parents))
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def build_lineage():
    raw = DataNode("orders_raw", "table", "warehouse.orders", hash="a1b2")
    user = DataNode("user_daily", "table", "warehouse.user_daily",
                    hash="c3d4", parents=[raw])
    feat = DataNode("features_v3", "file", "s3://feat/v3/",
                    hash="e5f6", parents=[user],
                    meta={"sql": "sql/features_v3.sql",
                          "params": {"window": "30d"}})
    model = DataNode("clf_v7", "model", "registry:/clf/v7",
                     hash="7a8b", parents=[feat])
    return [raw, user, feat, model]
```

更成熟的方案:**用 dbt 或 OpenLineage 自动采集**。只要你的 SQL 都跑在 dbt 里,血缘是自动生成的,不用手工维护。

```yaml
# dbt 的 schema.yml:声明数据契约
models:
  - name: features_v3
    description: "用户 30 天行为特征,供 clf 模型使用"
    columns:
      - name: user_id
        tests: [not_null, unique]
      - name: avg_order_7d
        tests:
          - not_null
          - dbt_utils.accepted_range: {min_value: 0}
    meta:
      owner: "data-team"
      used_by: ["clf_v7", "rank_v3"]
```

**`used_by` 这个字段是关键**:它让"某特征变更 → 通知所有消费者"变成可能。

::: tip
**一句话记住**:血缘的价值不在"记录",在"**影响面分析**"。**能回答"改这个会不会搞坏别的模型",才算真的有了血缘。**
:::

## 34.5 一个能落地的最小数据栈

不用一上来就上全套。按需长:

```text
阶段一(1~3 人团队):
  · 数据留在 Parquet + 对象存储
  · 用 DuckDB 直接查
  · 用 git 管理 SQL
  · 每个数据集目录里放一个 README.md 写清楚来源和口径
  → 这就够用了,别上平台

阶段二(多人协作,特征复用):
  · 加 dbt(做血缘和测试)
  · 加特征库(Feast 或自建 Redis + 离线表)
  · 数据版本用 DVC 或 lakeFS

阶段三(规模化):
  · 湖仓(Iceberg / Delta Lake)做统一存储
  · 调度编排(Airflow / Dagster)
  · 平台化特征库 + 血缘
```

**"每个数据集目录里放一个 README.md"这条,是最低成本最高回报的做法。** 它比任何平台都便宜,而且比平台更容易被真正维护。

```markdown
# features_v3

## 来源
- 上游:warehouse.user_daily(2026-11-20 快照)
- 生成脚本:sql/features_v3.sql(commit 4a2b1c)

## 口径
- avg_order_7d:过去 7×24 小时(按 event_timestamp)已完成订单金额均值
- 空值处理:无订单记 0.0
- TTL:30 天

## 已知问题
- 2026-11-15 之前的口径含退款单,之后剔除

## 使用方
- clf_v7(风控分类)
- rank_v3(排序)
```

## 34.6 数据版本化:三种做法,成本差 10 倍

"能不能回到上周二的数据"——这个能力听起来基础,但真做到的团队不多。三种主流做法:

| 做法 | 原理 | 成本 | 适用 |
|---|---|---|---|
| **全量快照** | 每次生成一份新副本 | 存储 ×N | 小数据(<100GB) |
| **增量 + 时间旅行** | 只存变更,按时间戳查询 | 存储 ×1.2 | 湖仓表(Iceberg/Delta) |
| **内容哈希引用** | 数据不可变,按 hash 引用 | 存储 ×1.1 | 大文件、模型权重 |

```python
# 湖仓的时间旅行:一行就能查历史版本
spark.sql("""
    SELECT * FROM features_v3
    VERSION AS OF '2026-11-15'         -- 或 TIMESTAMP AS OF ...
""")
```

**"内容哈希引用"这个思路值得多说一句**,它和 git 是一个思想:

```text
数据不覆盖,每次处理产出新文件,文件名带内容哈希
  features/3f2a8b1c.parquet
  features/9d4e0f2a.parquet

下游只记 hash,不记"最新版"
  model_v7 用的就是 3f2a8b1c.parquet

好处:
  · 天然可复现,永远能找回
  · 内容相同的文件自动去重(省存储)
  · 不需要版本号管理(没有"到底是 v3 还是 v3.1"的争论)
```

::: warn
**数据版本化最大的坑:只版本化了数据,没版本化"代码"。**

```text
你有:features_v3.parquet(2026-11-20)
你没有:生成它的 SQL 的 2026-11-20 版本
→ 数据能找回,但"这份数据是怎么来的"找不回
→ 想改一个小地方重跑,做不到
```

**正确的复现单元是"数据 + 代码 + 参数"三者一起。** dbt 的做法是把这个三元组绑在一个 git commit 上:每次运行记录 `commit_hash`,数据标签也用 `commit_hash` 作为一部分。
:::

## 34.7 本章小结

```text
1. 训练-推理偏移是上线后掉点的头号原因,90% 出在特征计算不一致。
   特征库的核心价值是"同一个定义,两边都取"。

2. 特征库真正的杀手功能是 point-in-time join:
   按 event_timestamp 取"当时能看到的值",防未来信息泄漏。
   TTL 必须和训练时的空值处理一致。

3. 向量库选型看规模和已有技术栈。1000 万以下优先 pgvector,
   别新增组件。

4. 强过滤条件下的召回塌陷是向量库最大的坑。
   要用 filter-aware 的 ANN,或按租户分 collection。

5. 血缘的价值在影响面分析,不在记录。
   dbt + OpenLineage 能自动采集,别手工维护。

6. 小团队不需要数据栈,一个 README.md 就够。
   按需长,别为未来的规模做设计。
```

接下来的两章是上线前的最后两道关:安全合规的红线,和经济账。它们通常不产生"亮点",但漏掉任何一条都可能让整个项目停摆。
