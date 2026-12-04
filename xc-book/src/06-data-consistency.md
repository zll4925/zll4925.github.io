<!-- part: 三、数据层 -->
# 第 6 章　数据一致性验证：迁移之后怎么证明数据是对的

> "数据迁完了"和"数据迁对了"之间，隔着一套可执行的验证。这一章给出一套从"行数校验"到"逐字段指纹比对"到"业务逻辑回归"的完整方法，以及一套可以直接跑的脚本。目标是把"我觉得没问题"变成"这是我的比对报告，差异为零"。

## 6.1 验证的五个层次

```text
层次一：行数（Row Count）
  成本：极低
  能发现：漏表、漏分区、大批量丢数据
  发现不了：字段错位、精度丢失、NULL 变空串

层次二：聚合校验（Aggregate）
  每张表每个字段的 SUM / MIN / MAX / COUNT / COUNT(DISTINCT)
  成本：低
  能发现：字段精度截断、编码转换错误、取值范围变化
  发现不了：单行级别的错位（错误相互抵消）

层次三：指纹校验（Checksum / Hash）
  对排序后的数据做 hash
  成本：中（要对全表排序）
  能发现：任意单行差异
  发现不了：hash 碰撞（概率极低，可接受）

层次四：逐行比对（Row-by-row）
  成本：高（要导数据到中间层比对）
  能发现：具体哪一行哪一列的差异
  建议：对关键表做，不要对全库做

层次五：业务逻辑回归
  用同一批业务场景，在两边跑，比对输出
  成本：最高
  能发现：存储过程逻辑错误、浮点差异、时区问题
  这是唯一能证明"业务正确"的层次
```

::: tip 一句话记住
**层次一到四验证的是"数据搬对了"，层次五验证的是"系统还是那个系统"。** 前四层用脚本跑，第五层必须有业务人员参与。
:::

## 6.2 层次一与二：快速体检

### 6.2.1 行数校验

```sql
-- ══════ 在源库生成行数快照 ══════
-- Oracle：用动态 SQL 遍历所有表
SET SERVEROUTPUT ON
DECLARE
    v_cnt NUMBER;
BEGIN
    FOR t IN (SELECT table_name FROM user_tables ORDER BY table_name) LOOP
        EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM "' || t.table_name || '"' INTO v_cnt;
        DBMS_OUTPUT.PUT_LINE(t.table_name || ',' || v_cnt);
    END LOOP;
END;
/
```

```bash
# ══════ 或者在 shell 里做（更通用）══════
# 生成 COUNT 语句
sqlplus -s user/pass@orcl <<'EOF' > /tmp/oracle_tables.txt
SET HEADING OFF FEEDBACK OFF PAGESIZE 0
SELECT 'SELECT ''' || table_name || ''',''''COUNT(*)'''' FROM "' || table_name || '";'
FROM   user_tables ORDER BY table_name;
EOF

# 执行并输出 CSV
while read -r stmt; do
    [ -z "$stmt" ] && continue
    echo "SET HEADING OFF FEEDBACK OFF;
          $stmt
          EXIT;" | sqlplus -s user/pass@orcl | tr -d ' \n' | sed 's/$/\n/'
done < /tmp/oracle_tables.txt > /tmp/oracle_counts.csv
```

```python
# ══════ 比对行数（Python，通用）══════
import csv

def load_counts(path):
    with open(path, encoding='utf-8') as f:
        return {r[0].strip().upper(): int(r[1]) for r in csv.reader(f) if len(r) >= 2}

src = load_counts('/tmp/oracle_counts.csv')
dst = load_counts('/tmp/dm_counts.csv')

print(f"源表数: {len(src)}, 目标表数: {len(dst)}")

only_src = set(src) - set(dst)
only_dst = set(dst) - set(src)
if only_src: print(f"❌ 目标缺失表: {sorted(only_src)}")
if only_dst: print(f"⚠️  目标多出表: {sorted(only_dst)}")

mismatch = 0
for t in sorted(set(src) & set(dst)):
    if src[t] != dst[t]:
        diff = dst[t] - src[t]
        print(f"❌ {t}: 源 {src[t]} → 目标 {dst[t]}  (差 {diff:+,})")
        mismatch += 1

print(f"\n行数不一致的表: {mismatch}")
```

::: warn 行数一致不代表数据对
最典型的情况：迁移时字符集转换导致某列的值被替换（`?`），行数完全一样，但数据全废。

所以行数校验只是**第一道筛子**，用来快速排除"漏表"这类低级错误。真正的验证在层次三。
:::

### 6.2.2 聚合校验

```sql
-- ══════ 生成聚合校验 SQL（自动遍历所有表的数值列）══════

-- Oracle 侧：先生成 SQL
SELECT 'SELECT ''' || table_name || ''' AS tbl, '''
       || column_name || ''' AS col, COUNT(*) AS cnt, '
       || 'COUNT("' || column_name || '") AS nn, '
       || 'MIN("' || column_name || '") AS mn, '
       || 'MAX("' || column_name || '") AS mx, '
       || 'SUM("' || column_name || '") AS sm FROM "' || table_name || '"'
       || ' UNION ALL'
FROM   user_tab_columns
WHERE  data_type IN ('NUMBER','BINARY_FLOAT','BINARY_DOUBLE')
ORDER  BY table_name, column_id;
```

```python
# ══════ 更实用的方式：直接用 Python 驱动两边，对比聚合 ══════
# 依赖：pip install oracledb dmPython（或对应驱动）

import oracledb
import dmPython
import json
import hashlib
from decimal import Decimal

TABLES = ['ORDERS', 'CUSTOMERS', 'ORDER_ITEMS']   # 按需配置

def get_columns(cur, table, numeric_only=False):
    """取表的列名与类型"""
    cur.execute("""
        SELECT column_name, data_type, data_length,
               data_precision, data_scale
        FROM   user_tab_columns
        WHERE  table_name = :t
        ORDER  BY column_id
    """, t=table)
    return cur.fetchall()

def aggregate(cur, table, dialect='oracle'):
    """对一张表做聚合校验，返回 dict"""
    cols = get_columns(cur, table)
    parts = []
    for c in cols:
        name = c[0]
        dtype = c[1]
        q = f'"{name}"' if dialect == 'oracle' else f'`{name}`'
        if dtype in ('NUMBER', 'BINARY_FLOAT', 'BINARY_DOUBLE', 'NUMERIC', 'DECIMAL', 'INT', 'BIGINT'):
            parts.append(f"SUM({q})")
            parts.append(f"MIN({q})")
            parts.append(f"MAX({q})")
        parts.append(f"COUNT({q})")
    sql = f'SELECT COUNT(*), ' + ', '.join(parts) + f' FROM "{table}"' if dialect=='oracle' \
          else f'SELECT COUNT(*), ' + ', '.join(parts) + f' FROM `{table}`'
    cur.execute(sql)
    return cur.fetchone(), cols

def to_canonical(v, scale=None):
    """把值转成可比对的规范形式"""
    if v is None:
        return None
    if isinstance(v, (Decimal, float, int)):
        # 数值统一转成字符串，保留 6 位小数（可按需调整）
        return format(Decimal(str(v)).normalize(), 'f')
    if hasattr(v, 'isoformat'):
        # 日期时间统一到秒
        return v.isoformat()[:19]
    if isinstance(v, bytes):
        return hashlib.md5(v).hexdigest()
    return str(v)

src_conn = oracledb.connect(user='app', password='xxx', dsn='orcl')
dst_conn = dmPython.connect(user='APP', password='xxx', server='dm-host', port=5236)

sc, dc = src_conn.cursor(), dst_conn.cursor()

report = []
for t in TABLES:
    s_row, s_cols = aggregate(sc, t, 'oracle')
    d_row, d_cols = aggregate(dc, t, 'dm')

    if s_row[0] != d_row[0]:
        report.append({'table': t, 'issue': '行数不一致', 'src': s_row[0], 'dst': d_row[0]})
        continue

    # 展开列名
    labels = []
    for c in s_cols:
        if c[1] in ('NUMBER','BINARY_FLOAT','BINARY_DOUBLE','NUMERIC','DECIMAL','INT','BIGINT'):
            labels += [f'{c[0]}.SUM', f'{c[0]}.MIN', f'{c[0]}.MAX']
        labels.append(f'{c[0]}.COUNT')

    for i, label in enumerate(labels, start=1):
        sv = to_canonical(s_row[i])
        dv = to_canonical(d_row[i])
        if sv != dv:
            # 数值允许相对误差 1e-9
            try:
                fs, fd = Decimal(sv or '0'), Decimal(dv or '0')
                if fs != 0 and abs((fs - fd) / fs) <= Decimal('1e-9'):
                    continue
                if fs == 0 and fd == 0:
                    continue
            except Exception:
                pass
            report.append({'table': t, 'col': label, 'src': sv, 'dst': dv})

print(json.dumps(report, ensure_ascii=False, indent=2))
print(f"\n差异项: {len(report)}")
```

## 6.3 层次三：指纹校验

### 6.3.1 全表指纹

```sql
-- ══════ 思路：把所有行按主键排序，拼接成字符串，取 hash ══════

-- Oracle
SELECT COUNT(*) AS cnt,
       SUM(LENGTH(line)) AS total_len,
       ORA_HASH(
           LISTAGG(line, '|') WITHIN GROUP (ORDER BY sort_key),
           4294967295
       ) AS fingerprint
FROM (
    SELECT id AS sort_key,
           id || '~' || NVL(name,'\\N') || '~' ||
           NVL(TO_CHAR(amount,'FM9999999990.000000'),'\\N') || '~' ||
           NVL(TO_CHAR(created_at,'YYYY-MM-DD HH24:MI:SS'),'\\N') AS line
    FROM   orders
);
```

```text
⚠️ LISTAGG 有两个硬限制
  ① 结果最长 4000 字节（VARCHAR2 限制）
     → 大表会直接报 ORA-01489
  ② 内存消耗大

所以全表 LISTAGG 指纹只适合小表（< 几千行）。

大表的正确做法：分块做。
```

```sql
-- ══════ 分块指纹（按主键范围切块，每块算一个 hash）══════
SELECT FLOOR(id / 100000) AS chunk_no,
       COUNT(*)           AS cnt,
       ORA_HASH(
           LISTAGG(line, '|') WITHIN GROUP (ORDER BY id),
           4294967295
       ) AS chunk_hash
FROM (
    SELECT id,
           id || '~' || NVL(name,'\\N') || '~' ||
           NVL(TO_CHAR(amount,'FM9999999990.000000'),'\\N') AS line
    FROM   orders
)
GROUP BY FLOOR(id / 100000)
ORDER BY chunk_no;
```

```sql
-- 达梦的对应写法（LISTAGG 支持，但有差异）
SELECT FLOOR(id / 100000) AS chunk_no,
       COUNT(*) AS cnt,
       HASH(
           LISTAGG(line, '|') WITHIN GROUP (ORDER BY id)
       ) AS chunk_hash
FROM (
    SELECT id,
           CAST(id AS VARCHAR) || '~' || NVL(name,'\N') || '~' ||
           NVL(CAST(amount AS VARCHAR),'\N') AS line
    FROM orders
)
GROUP BY FLOOR(id / 100000)
ORDER BY chunk_no;
```

::: warn Oracle 的 `\N` 转义注意事项
在 Oracle 里，`'\N'` 是一个字符（反斜杠 + N），不需要转义。
但在某些迁移工具和 SQL 编辑器里，`\` 会被当成转义符。

保险做法：用不可能出现在数据里的字符串作为 NULL 标记，比如 `'<<NULL>>'`。
并且在两边用完全相同的标记。
:::

### 6.3.2 更实用的方案：用 Python 流式计算

```python
#!/usr/bin/env python3
"""
table-fingerprint.py —— 流式全表指纹比对
不依赖数据库的 LISTAGG，内存占用恒定，适合任意大的表
用法：python3 table-fingerprint.py ORDERS
"""

import sys
import hashlib
import oracledb
import dmPython

BATCH = 50000          # 每批读取行数
NULL_MARK = '<<NULL>>'

def canon(v):
    if v is None:
        return NULL_MARK
    if hasattr(v, 'isoformat'):
        return v.isoformat()[:19]        # 日期统一到秒
    if isinstance(v, bytes):
        return hashlib.md5(v).hexdigest()
    s = str(v)
    # 数值：去掉末尾多余的 0，但保留至少一位小数
    try:
        from decimal import Decimal
        d = Decimal(s)
        return format(d.normalize(), 'f')
    except Exception:
        return s

def fingerprint(conn, table, cols, key_col, dialect):
    cur = conn.cursor()
    q = lambda c: f'"{c}"' if dialect == 'oracle' else f'`{c}`'
    collist = ', '.join(q(c) for c in cols)
    sql = (f'SELECT {collist} FROM {q(table)} '
           f'ORDER BY {q(key_col)}')

    h = hashlib.sha256()
    n = 0
    if dialect == 'oracle':
        cur.arraysize = BATCH
        cur.prefetchrows = BATCH
    cur.execute(sql)
    while True:
        rows = cur.fetchmany(BATCH)
        if not rows:
            break
        for r in rows:
            line = '|'.join(canon(v) for v in r) + '\n'
            h.update(line.encode('utf-8'))
            n += 1
    return n, h.hexdigest()

def main():
    table = sys.argv[1] if len(sys.argv) > 1 else 'ORDERS'

    # 列与主键在配置里维护
    CFG = {
        'ORDERS': {
            'cols': ['ID', 'CUSTOMER_ID', 'AMOUNT', 'STATUS', 'CREATED_AT'],
            'key':  'ID',
        },
        'CUSTOMERS': {
            'cols': ['ID', 'NAME', 'PHONE', 'CREATED_AT'],
            'key':  'ID',
        },
    }
    cfg = CFG[table]

    src = oracledb.connect(user='app', password='xxx', dsn='orcl')
    dst = dmPython.connect(user='APP', password='xxx', server='dm-host', port=5236)

    ns, hs = fingerprint(src, table, cfg['cols'], cfg['key'], 'oracle')
    nd, hd = fingerprint(dst, table, cfg['cols'], cfg['key'], 'dm')

    ok = (ns == nd and hs == hd)
    print(f"{table}: 源 {ns} 行 {hs[:16]} | 目标 {nd} 行 {hd[:16]} | {'✅ 一致' if ok else '❌ 不一致'}")
    return 0 if ok else 1

if __name__ == '__main__':
    sys.exit(main())
```

::: do 指纹不一致时，怎么定位到具体行
```text
方法：二分法缩小范围（按主键区间）

  1. 整表指纹不一致
  2. 按主键区间 [0, N/2) 和 [N/2, N) 分别算指纹
     必有一个区间不一致（或两个都不一致）
  3. 对不一致的区间继续二分
  4. 直到区间内只有 1 行 → 就是它

  log2(1000万) ≈ 24 次二分
  每次比对一个小范围，几秒钟
  → 5 分钟内能定位到具体的行

这个方法比"导出全表再 diff"快几个数量级。
```

实现上，把 `fingerprint()` 的 SQL 加上 `WHERE key_col BETWEEN ? AND ?` 即可。
:::

## 6.4 层次四：逐行比对（关键表）

```python
#!/usr/bin/env python3
"""
row-diff.py —— 对关键表做逐行比对，输出具体差异
适用于：核心业务表、金额表、状态表
不适用于：日志表、临时表（用指纹就够）
"""

import oracledb
import dmPython

def fetch_map(conn, sql, key_idx=0, dialect='oracle'):
    cur = conn.cursor()
    cur.execute(sql)
    cols = [d[0].upper() for d in cur.description]
    out = {}
    for r in cur:
        out[r[key_idx]] = dict(zip(cols, r))
    return out

def norm(v):
    if v is None:
        return None
    if hasattr(v, 'isoformat'):
        return v.isoformat()[:19]
    from decimal import Decimal
    try:
        return format(Decimal(str(v)).normalize(), 'f')
    except Exception:
        return str(v)

TABLE  = 'ACCOUNT_BALANCE'
KEY    = 'ACCOUNT_NO'
COLS   = ['ACCOUNT_NO', 'BALANCE', 'FROZEN', 'LAST_TXN_TIME', 'STATUS']

src = oracledb.connect(user='app', password='xxx', dsn='orcl')
dst = dmPython.connect(user='APP', password='xxx', server='dm-host', port=5236)

a = fetch_map(src, f"SELECT {','.join(COLS)} FROM {TABLE}", dialect='oracle')
b = fetch_map(dst, f"SELECT {','.join(COLS)} FROM {TABLE}", dialect='dm')

only_a = set(a) - set(b)
only_b = set(b) - set(a)
if only_a: print(f"❌ 仅源库有 {len(only_a)} 行: {list(only_a)[:10]}")
if only_b: print(f"❌ 仅目标有 {len(only_b)} 行: {list(only_b)[:10]}")

diffs = []
for k in sorted(set(a) & set(b)):
    for c in COLS:
        va, vb = norm(a[k].get(c)), norm(b[k].get(c))
        if va != vb:
            # 金额类允许 1e-6 的绝对误差
            try:
                from decimal import Decimal
                fa, fb = Decimal(va or '0'), Decimal(vb or '0')
                if abs(fa - fb) <= Decimal('1e-6'):
                    continue
            except Exception:
                pass
            diffs.append((k, c, va, vb))

for d in diffs[:100]:
    print(f"DIFF key={d[0]} col={d[1]}: 源={d[2]!r} 目标={d[3]!r}")
print(f"\n差异总数: {len(diffs)}")
```

::: warn 逐行比对的内存问题
上面的代码把整表读进内存（字典）。一张 1000 万行的表，每行 5 个字段，大约占 3-5 GB 内存。

大表要改成**流式比对**（两边同时按主键排序，双指针扫描）：

```python
ca, cb = src.cursor(), dst.cursor()
ca.execute(f"SELECT {cols} FROM {TABLE} ORDER BY {KEY}")
cb.execute(f"SELECT {cols} FROM {TABLE} ORDER BY {KEY}")

ra, rb = ca.fetchone(), cb.fetchone()
while ra or rb:
    if ra is None:
        print(f"仅目标有: {rb[0]}"); rb = cb.fetchone(); continue
    if rb is None:
        print(f"仅源库有: {ra[0]}"); ra = ca.fetchone(); continue
    if ra[0] < rb[0]:
        print(f"仅源库有: {ra[0]}"); ra = ca.fetchone()
    elif ra[0] > rb[0]:
        print(f"仅目标有: {rb[0]}"); rb = cb.fetchone()
    else:
        if tuple(map(norm, ra)) != tuple(map(norm, rb)):
            print(f"值不同: {ra[0]}")
        ra, rb = ca.fetchone(), cb.fetchone()
```
内存占用恒定，适合任意大的表。
:::

## 6.5 层次五：业务逻辑回归

### 6.5.1 三类业务用例

```text
① 查询类
   同一组查询条件，两个库返回的结果集必须一致
   覆盖：简单查询、多表连接、聚合、分页、排序

② 计算类
   涉及存储过程、函数、触发器的业务动作
   覆盖：余额计算、积分累计、状态流转

③ 批处理类
   夜间批处理、月结、报表生成
   覆盖：全量重算、增量处理、异常数据

每一类都记录：
  输入（参数 + 数据快照）
  期望输出（从老系统采集）
  实际输出（在新系统上跑）
  判定规则（完全一致 / 允许误差）
```

### 6.5.2 一个可执行的用例框架

```python
#!/usr/bin/env python3
"""
biz-regression.py —— 业务逻辑回归框架
用法：python3 biz-regression.py cases.yaml
"""

import yaml
import oracledb
import dmPython
import json
from decimal import Decimal

def run_case(conn, case, dialect):
    """执行一个用例，返回结果集（list of tuples）"""
    cur = conn.cursor()
    params = case.get('params', {})
    sql = case['sql']

    # 参数占位符转换（Oracle 用 :name，达梦用 ? 或同名）
    if dialect == 'dm':
        for k in params:
            sql = sql.replace(f':{k}', '?')
        cur.execute(sql, list(params.values()))
    else:
        cur.execute(sql, params)

    return [tuple(r) for r in cur.fetchall()]

def norm_tuple(t):
    out = []
    for v in t:
        if v is None:
            out.append(None)
        elif hasattr(v, 'isoformat'):
            out.append(v.isoformat()[:19])
        else:
            try:
                out.append(format(Decimal(str(v)).normalize(), 'f'))
            except Exception:
                out.append(str(v))
    return tuple(out)

def main(case_file):
    cases = yaml.safe_load(open(case_file, encoding='utf-8'))
    src = oracledb.connect(user='app', password='xxx', dsn='orcl')
    dst = dmPython.connect(user='APP', password='xxx', server='dm-host', port=5236)

    passed = failed = 0
    for c in cases:
        name = c['name']
        try:
            a = [norm_tuple(t) for t in run_case(src, c, 'oracle')]
            b = [norm_tuple(t) for t in run_case(dst, c, 'dm')]

            if c.get('ordered', True):
                ok = a == b
            else:
                ok = sorted(a, key=str) == sorted(b, key=str)

            if ok:
                print(f"✅ {name}  ({len(a)} 行)")
                passed += 1
            else:
                print(f"❌ {name}  源 {len(a)} 行 / 目标 {len(b)} 行")
                for i, (ra, rb) in enumerate(zip(a, b)):
                    if ra != rb:
                        print(f"   首个差异在第 {i+1} 行:")
                        print(f"     源:   {ra}")
                        print(f"     目标: {rb}")
                        break
                failed += 1
        except Exception as e:
            print(f"❌ {name}  异常: {e}")
            failed += 1

    print(f"\n通过 {passed} / 失败 {failed}")
    return 0 if failed == 0 else 1
```

```yaml
# cases.yaml 示例
- name: 订单金额汇总_按客户
  sql: |
    SELECT customer_id, COUNT(*) AS cnt, SUM(amount) AS total
    FROM   orders
    WHERE  created_at >= :start_dt AND created_at < :end_dt
    GROUP  BY customer_id
    ORDER  BY customer_id
  params:
    start_dt: "2024-01-01 00:00:00"
    end_dt:   "2024-07-01 00:00:00"
  ordered: true

- name: 余额计算_指定账户
  sql: |
    SELECT account_no, balance, frozen, status
    FROM   account_balance
    WHERE  account_no IN ('A0001','A0002','A0003')
    ORDER  BY account_no
  ordered: true

- name: 报表_月度收入
  sql: |
    SELECT TO_CHAR(created_at,'YYYY-MM') AS ym,
           SUM(amount) AS total
    FROM   orders
    WHERE  status = 'PAID'
    GROUP  BY TO_CHAR(created_at,'YYYY-MM')
    ORDER  BY ym
  ordered: true
```

### 6.5.3 精度容忍度矩阵

```text
不同业务场景，对"差异"的容忍度不同

  ┌──────────────────┬────────────┬────────────────────────────┐
  │ 场景             │ 容忍度     │ 说明                       │
  ├──────────────────┼────────────┼────────────────────────────┤
  │ 金额（分）       │ 0          │ 必须完全一致               │
  │ 金额（元，汇总） │ 1e-6       │ 浮点累加允许末位差异       │
  │ 计数（COUNT）    │ 0          │ 必须完全一致               │
  │ 时间戳（秒）     │ 0          │ 必须完全一致               │
  │ 时间戳（毫秒）   │ 1ms        │ 不同平台时钟精度不同       │
  │ 比率/百分比      │ 1e-9       │ 相对误差                   │
  │ 经纬度           │ 1e-7 度    │ 约 1cm                     │
  │ 浮点测量值       │ 1e-9 相对  │ 传感器、科学计算           │
  │ 文本             │ 0          │ 逐字节一致（含空格）       │
  │ 二进制           │ 0          │ MD5 一致                   │
  └──────────────────┴────────────┴────────────────────────────┘

⚠️ 这张矩阵必须在项目开始时就定，并且由业务方签字。
   等到出了差异再讨论"这个算不算问题"，会拖垮项目。
```

::: tip 一句话记住
**精度容忍度是业务决策，不是技术决策。** 技术人员能做的是"量化差异有多大"，"这个差异能不能接受"必须由业务方回答。
:::

## 6.6 一套完整的验证流水线

```bash
#!/bin/bash
# verify-pipeline.sh —— 数据迁移验证流水线
# 输出：一份 HTML 报告 + 一份 JSON 明细

set -e
DATE=$(date +%Y%m%d-%H%M)
OUT="/data/verify/$DATE"
mkdir -p "$OUT"

echo "[1/5] 行数校验..."
python3 scripts/count-check.py \
    --src-config src.yml --dst-config dst.yml \
    --out "$OUT/01-counts.json"

echo "[2/5] 聚合校验..."
python3 scripts/agg-check.py \
    --src-config src.yml --dst-config dst.yml \
    --tables tables.txt \
    --out "$OUT/02-aggregates.json"

echo "[3/5] 指纹校验..."
> "$OUT/03-fingerprints.txt"
while read -r t; do
    python3 scripts/table-fingerprint.py "$t" >> "$OUT/03-fingerprints.txt" || true
done < tables.txt

echo "[4/5] 关键表逐行比对..."
python3 scripts/row-diff.py \
    --table ACCOUNT_BALANCE \
    --out "$OUT/04-rowdiff-account.json"

echo "[5/5] 业务逻辑回归..."
python3 scripts/biz-regression.py cases.yaml > "$OUT/05-biz.txt" || true

echo "生成报告..."
python3 scripts/gen-report.py --dir "$OUT" --out "$OUT/report.html"

echo "完成：$OUT/report.html"
```

```python
# gen-report.py 核心逻辑：把各步骤结果汇总成一个 HTML
import json, os, sys, html

def load(path):
    try:
        return json.load(open(path, encoding='utf-8'))
    except Exception:
        return None

def main():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument('--dir', required=True)
    p.add_argument('--out', required=True)
    a = p.parse_args()

    counts = load(os.path.join(a.dir, '01-counts.json')) or {}
    aggs   = load(os.path.join(a.dir, '02-aggregates.json')) or []
    fps    = open(os.path.join(a.dir, '03-fingerprints.txt'), encoding='utf-8').read() \
             if os.path.exists(os.path.join(a.dir,'03-fingerprints.txt')) else ''

    total_issues = len(aggs) + (0 if '❌' not in fps else fps.count('❌'))

    rows = []
    rows.append(f"<h2>总览</h2><p>差异项总数：<b>{total_issues}</b></p>")
    rows.append("<h2>聚合差异明细</h2>")
    if aggs:
        rows.append("<table border=1 cellpadding=6><tr><th>表</th><th>列</th><th>源</th><th>目标</th></tr>")
        for x in aggs:
            rows.append(f"<tr><td>{html.escape(str(x.get('table','')))}</td>"
                        f"<td>{html.escape(str(x.get('col','')))}</td>"
                        f"<td>{html.escape(str(x.get('src','')))}</td>"
                        f"<td>{html.escape(str(x.get('dst','')))}</td></tr>")
        rows.append("</table>")
    else:
        rows.append("<p>✅ 无差异</p>")

    rows.append("<h2>指纹校验</h2><pre>" + html.escape(fps) + "</pre>")

    htmlout = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>数据迁移验证报告</title>
<style>body{{font:14px/1.7 -apple-system,sans-serif;max-width:1100px;margin:40px auto;padding:0 20px}}
table{{border-collapse:collapse;width:100%}}th{{background:#f0f0f0}}pre{{background:#f7f7f7;padding:12px;overflow:auto}}</style>
</head><body><h1>数据迁移验证报告</h1>{"".join(rows)}</body></html>"""
    open(a.out, 'w', encoding='utf-8').write(htmlout)

if __name__ == '__main__':
    main()
```

## 6.7 一次真实的事故：差异被"容忍"掉了

```text
背景：某银行系统 Oracle → OceanBase
      迁移后的验证报告显示"差异 0 项"

上线三个月后：监管报送的数据与账务系统对不上
差异金额：约 3.7 万元（在 40 亿的交易总额里）

排查
  1. 发现差异集中在"跨零点交易"的日期归属上
  2. 定位到一个存储过程：
     Oracle 版用 TRUNC(SYSDATE) 取当天零点
     迁移后的版本用了 CAST(SYSDATE AS DATE)
     而 OceanBase 的 DATE 与 Oracle 语义不同
  3. 为什么验证没发现？
     → 验证用例的测试数据里没有跨零点的交易
     → 用例作者没意识到"时间边界"是一个测试维度

根因不是技术，是测试设计
  验证用例覆盖了"正常数据"，没覆盖"边界数据"

整改
  1. 用例库增加"边界数据"专项：
     零点前后 1 秒、月末最后一天、闰年、时区切换日、
     NULL、空串、单条、零条、超大批量
  2. 存储过程迁移后的验证必须包含"边界用例"
  3. 建立"迁移后 6 个月内的数据对账机制"
```

::: warn 验证用例最难的部分不是"跑"，是"想到"
```text
边界数据清单（每个系统都要过一遍）

  时间边界
    ☐ 零点前后（00:00:00 / 23:59:59）
    ☐ 月末最后一天（28/29/30/31）
    ☐ 闰年 2 月 29 日
    ☐ 年末（12-31 → 01-01）
    ☐ 夏令时切换日（如果业务跨时区）
    ☐ 未来时间 / 1900 年前的时间

  数值边界
    ☐ 0、负数、极大值、极小值
    ☐ 刚好等于阈值（> vs >=）
    ☐ 精度边界（比如小数第 3 位）

  字符串边界
    ☐ NULL、空串、全空格
    ☐ 超长字符串（超过列定义）
    ☐ 中文、emoji、生僻字
    ☐ 特殊字符（引号、反斜杠、换行）

  集合边界
    ☐ 0 行、1 行、10 万行
    ☐ 全表都是同一个值（测试 COUNT DISTINCT）
    ☐ 全是 NULL
```
:::

## 6.8 本章小结

六条要带走：

1. **验证五个层次：行数、聚合、指纹、逐行、业务回归。** 前三层自动化，第四层选关键表，第五层必须有业务方。
2. **行数一致完全不能说明数据对。** 字符集问题可以让行数一模一样而数据全废。
3. **指纹比对用二分法定位具体行。** 比导出全表 diff 快几个数量级。
4. **逐行比对大表要流式（双指针扫描）**，不要整表读进内存。
5. **精度容忍度矩阵要在项目开始就定，业务方签字。**
6. **验证难的不是"跑"，是"想到边界"。** 边界数据清单要作为用例设计的检查项。

第三部分（数据层）到此结束。下一部分进入应用层：中间件替换、语言运行时适配、以及性能为什么会在新平台上慢 3 倍。
