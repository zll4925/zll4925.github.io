<!-- part: 三、数据层 -->
# 第 5 章　数据库迁移：从 Oracle 到达梦/金仓/OceanBase

> 数据库迁移是信创项目里技术含量最高、也最容易出事的环节。它不是"导数据"，而是"把二十年积累的 SQL 方言、存储过程、触发器、索引设计、执行计划特征，翻译成另一套语法和另一套优化器能理解的东西"。这一章按"结构 → 数据 → 逻辑 → 性能"四步拆开讲。

## 5.1 迁移的四个阶段

```text
阶段一：结构迁移（Schema）
  表、索引、约束、序列、视图、同义词、分区
  产出：能在新库建起来的 DDL

  工具：达梦的 DTS、金仓的 KDTS、OceanBase 的 OMS
  原则：先"能建起来"，再"建得好"

阶段二：数据迁移（Data）
  全量 + 增量
  要点：字符集、时区、精度、NULL 语义

  工具：同上，或 DataX / Kettle / 自研
  原则：迁移不是难点，"证明迁对了"才是

阶段三：逻辑迁移（Logic）
  存储过程、函数、触发器、包、定时任务
  这是工作量最大、最需要人工的部分

  工具：只能辅助（语法转换），必须人工审
  原则：逐条对照，不要相信自动转换

阶段四：性能调优（Performance）
  索引重设计、执行计划对比、参数调优
  这一阶段的时间经常被严重低估
```

::: tip 一句话记住
**前两个阶段的进度可以用"百分比"报，后两个阶段不能。** "存储过程 80% 转换完成"这句话没有意义——剩余的 20% 可能包含最复杂的业务逻辑。
:::

## 5.2 阶段一：结构迁移

### 5.2.1 数据类型映射

```text
Oracle → 国产库 的数据类型映射（以达梦为主，其它库类似）

  Oracle              达梦 DM8             注意事项
  ──────────────────────────────────────────────────────────
  NUMBER(p,s)         NUMERIC(p,s)         p 最大 38
  NUMBER              DECIMAL(38,?)        ⚠️ 不指定精度会丢精度
  NUMBER(*,0)         BIGINT / DECIMAL     看实际取值
  VARCHAR2(n)         VARCHAR(n)           n 是字节还是字符？
                                            ⚠️ Oracle 默认 BYTE，达梦默认字符
  NVARCHAR2(n)        NVARCHAR(n)
  CHAR(n)             CHAR(n)              固定长度，尾部空格语义不同
  CLOB                CLOB / TEXT
  BLOB                BLOB / IMAGE
  DATE                TIMESTAMP            ⚠️ Oracle 的 DATE 含时分秒！
  TIMESTAMP           TIMESTAMP
  RAW(n)              VARBINARY(n)
  ROWID               ROWID                部分场景不可移植
  XMLTYPE             XMLTYPE（需确认版本）
```

::: warn 三个最致命的映射问题
```text
① Oracle 的 DATE 有秒级精度
   Oracle 的 DATE 类型包含 年-月-日 时:分:秒
   很多开发者以为是"只有日期"，在代码里按 date 处理
   迁到达梦的 DATE（只有日期）后，时分秒全丢
   → 报表按小时统计的全部错

   正确做法：Oracle DATE → 达梦 TIMESTAMP(0)
   ⚠️ 自动转换工具常常把它转成 DATE，必须人工检查

② VARCHAR2 的长度语义
   Oracle 默认 VARCHAR2(10) = 10 字节（BYTE）
   达梦/金仓默认 = 10 字符（CHAR）
   → 中文字符在 UTF-8 下占 3 字节
   → Oracle 上 varchar2(10) 只能存 3 个汉字
   → 达梦上能存 10 个汉字
   这个方向是"变宽"，通常不出错，但索引长度会变

   反过来，如果原库建表时写的是 VARCHAR2(10 CHAR)，语义是字符；
   某些转换工具按字符转换，看起来对，但原库实际是字节语义
   → 需要查 USER_TAB_COLUMNS 的 CHAR_USED 字段确认

③ NUMBER 不指定精度
   Oracle 的 NUMBER（无精度）可以存任意精度
   达梦的 NUMERIC 如果不指定，默认精度可能不够
   → 大数会被截断
   → 必须逐列确认最大值的实际位数
```

```sql
-- ══════ 在 Oracle 上导出列定义（含字节/字符语义）══════
SELECT table_name, column_name, data_type,
       data_length, data_precision, data_scale, char_used,
       nullable, data_default
FROM   user_tab_columns
WHERE  table_name IN ('ORDERS','CUSTOMERS','ORDER_ITEMS')
ORDER  BY table_name, column_id;

-- char_used: 'B' = BYTE, 'C' = CHAR
-- ⚠️ 这个字段决定了 VARCHAR2 的长度语义

-- ══════ 查 NUMBER 列的实际最大值（决定精度）══════
SELECT MAX(LENGTH(TO_CHAR(amount))) AS max_digits,
       MAX(amount)                  AS max_val,
       MIN(amount)                  AS min_val
FROM   orders;
```

### 5.2.2 索引与约束

```sql
-- ══════ 导出索引定义 ══════
SELECT i.index_name, i.table_name, i.uniqueness, i.index_type,
       c.column_name, c.column_position, c.descend
FROM   user_indexes i
JOIN   user_ind_columns c ON i.index_name = c.index_name
WHERE  i.table_name IN ('ORDERS','CUSTOMERS')
ORDER  BY i.index_name, c.column_position;
```

```text
索引迁移的五个注意点

  ① 函数索引
     Oracle: CREATE INDEX idx ON t(UPPER(name));
     达梦:   语法类似，但支持的函数集不同
     → 逐条验证函数是否支持

  ② 位图索引
     Oracle 有 BITMAP 索引（适合低基数列）
     达梦：部分版本支持，OceanBase 不支持
     → 不相同时改普通索引，或用其它方式

  ③ 反向键索引
     Oracle: CREATE INDEX ... REVERSE
     用于避免序列递增导致的热块竞争
     国产库多数不支持
     → 用 HASH 分区或调整序列策略替代

  ④ 不可见索引
     Oracle 11g+ 的 INVISIBLE 索引（用于灰度测试索引）
     国产库支持情况不一
     → 用"创建后先不启用"的方式模拟

  ⑤ 约束
     主键、唯一、外键、CHECK 都要迁
     ⚠️ 外键在大数据量导入时是性能杀手
     → 迁移期间先禁用，导完再启用（见 5.3.3）
```

### 5.2.3 分区表

```sql
-- ══════ Oracle 分区 → 国产库分区 ══════

-- Oracle 范围分区
CREATE TABLE orders (
    order_id    NUMBER,
    order_date  DATE,
    amount      NUMBER(12,2)
)
PARTITION BY RANGE (order_date) (
    PARTITION p202401 VALUES LESS THAN (TO_DATE('2024-02-01','YYYY-MM-DD')),
    PARTITION p202402 VALUES LESS THAN (TO_DATE('2024-03-01','YYYY-MM-DD'))
);

-- 达梦的对应写法
CREATE TABLE orders (
    order_id    BIGINT,
    order_date  TIMESTAMP,
    amount      NUMERIC(12,2)
)
PARTITION BY RANGE (order_date) (
    PARTITION p202401 VALUES LESS THAN (TO_DATE('2024-02-01','YYYY-MM-DD')),
    PARTITION p202402 VALUES LESS THAN (TO_DATE('2024-03-01','YYYY-MM-DD'))
);

-- 语义接近，但：
--   ① 分区键的类型必须精确匹配（DATE vs TIMESTAMP 会导致隐式转换）
--   ② 自动分区（INTERVAL）语法不同
--   ③ 分区裁剪（partition pruning）的触发条件不同
```

::: warn 分区裁剪失效是迁移后最常见的性能问题
```text
Oracle 上这条 SQL 只扫一个分区（秒级）：
  SELECT * FROM orders WHERE order_date >= DATE '2024-02-01'
                             AND order_date <  DATE '2024-03-01';

迁到达梦后，如果 order_date 被转成了 VARCHAR 或者
分区键的类型不匹配，就会变成全表扫描（几十秒）。

诊断方法：看执行计划里有没有 "PARTITION RANGE" / "分区扫描"
  Oracle:  EXPLAIN PLAN FOR ...;  SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY);
  达梦:    EXPLAIN SELECT ...;
  OceanBase: EXPLAIN SELECT ...;
```
:::

## 5.3 阶段二：数据迁移

### 5.3.1 四个"数据不对"的来源

```text
① 字符集
   源库：AL32UTF8 / ZHS16GBK
   目标库：UTF-8 / GBK
   ⚠️ 如果源库是 GBK 而目标库是 UTF-8：
      某些在 GBK 里合法但在 UTF-8 里是非法序列的字节，
      迁移时会变成 "?" 或报错
   ⚠️ 如果源库是 UTF-8 而目标库是 GBK：
      生僻字/emoji 会丢

② 时区
   Oracle 有 DATE（无时区）和 TIMESTAMP WITH TIME ZONE
   目标库的时区参数（达梦的 TIME_ZONE、金仓的 timezone）
   ⚠️ 如果两边时区不同，所有时间数据的"实际含义"都错了
      表现为：报表数据差 8 小时

③ NULL 与空串
   已述（第 1 章）：Oracle 的 '' = NULL
   ⚠️ 迁移时如果工具把 '' 转成 ''（空串），目标库里的
      行数、去重结果、COUNT 结果全部变化

④ 数值精度
   NUMBER(38,10) → NUMERIC(18,6) 之类的隐式降精度
   ⚠️ 迁移工具如果按"目标库默认精度"建表，会截断
```

```sql
-- ══════ 迁移前：在源库盘点这四类风险 ══════

-- ① 字符集
SELECT * FROM nls_database_parameters WHERE parameter LIKE '%CHARACTERSET%';

-- ② 时区
SELECT dbtimezone, sessiontimezone FROM dual;

-- ③ 空串（Oracle 里无法直接查，但可以通过函数索引间接暴露）
--    实际做法：在应用层统计，或者迁移后做差异比对

-- ④ 各列的实际最大精度
SELECT table_name, column_name, data_precision, data_scale
FROM   user_tab_columns
WHERE  data_type = 'NUMBER' AND data_precision IS NULL;
-- data_precision 为 NULL 的 NUMBER 列最危险（无精度限制）
```

### 5.3.2 迁移工具的选择

```text
三类工具

① 数据库厂商自带
   达梦 DTS（DM Data Transfer Service）
   金仓 KDTS
   OceanBase OMS（OceanBase Migration Service）
   GaussDB 的 UGO / DRS
   
   优点：对自家库支持最好，能自动转换存储过程
   缺点：对源库的兼容性有边界（Oracle 版本、特殊类型）

② 通用 ETL
   DataX（阿里开源，支持多种源/目标）
   Kettle（Pentaho）
   Sqoop（已停止维护）
   
   优点：灵活，能定制转换逻辑
   缺点：不处理存储过程，只做数据搬运

③ 自研
   用 JDBC 读、批量写
   
   优点：完全可控
   缺点：要自己处理类型转换、大字段、断点续传
```

::: note 全量 + 增量的标准做法
```text
如果有停机窗口（推荐）
  1. 停业务
  2. 全量导出 → 导入
  3. 校验（第 6 章）
  4. 切换，启业务

如果需要不停机
  1. 全量导出并导入（此时源库仍在写）
  2. 开启增量同步（基于 SCN / LSN / binlog）
  3. 追平延迟（观察延迟指标归零并稳定）
  4. 短暂停写（分钟级），等最后一批增量同步完
  5. 校验，切换

  ②③ 阶段是难点：
    - Oracle 的增量捕获需要 LogMiner 或 OGG
    - 国产迁移工具通常内置了这部分
    - 关键指标："同步延迟"必须能实时看到
```
:::

### 5.3.3 导入性能：四个提速手段

```sql
-- ══════ ① 禁用约束和索引（导完再建）══════
-- Oracle
ALTER TABLE orders DISABLE CONSTRAINT fk_customer;
ALTER INDEX idx_order_date UNUSABLE;

-- 达梦
ALTER TABLE orders DISABLE CONSTRAINT fk_customer;
-- 或者直接删除索引，导完重建

-- ══════ ② 大批量提交 ══════
-- 每 10000 行提交一次（而不是每行）
-- JDBC: setAutoCommit(false) + 每 10000 行 commit

-- ══════ ③ 并行导入 ══════
-- 达梦的 dmfldr（类似 Oracle 的 sqlldr）
dmfldr userid=SYSDBA/SYSDBA@localhost:5236 \
       control=/tmp/orders.ctl \
       LOG=/tmp/orders.log \
       DIRECT=TRUE PARALLEL=TRUE

-- ══════ ④ 关闭归档和日志 ══════
-- 迁移期间可以临时关闭（仅限可重建的库）
-- 达梦：修改 dm.ini 的 RLOG_APPEND_LOGIC = 0
-- OceanBase：调整 minor/major freeze 参数
```

```text
导入性能的经验值

  Oracle sqlldr DIRECT 模式   每小时 50~200 GB
  达梦 dmfldr DIRECT 模式     每小时 30~100 GB
  DataX（批量 5000 行/批）    每小时 10~30 GB
  JDBC 逐行 insert           每小时 1~3 GB  ← 千万别用

  ⚠️ 这些数字强依赖硬件、表结构、索引数量
     实际做之前先用 1% 的数据试跑，估算总时长
```

## 5.4 阶段三：存储过程迁移

### 5.4.1 为什么自动转换不可信

```sql
-- ══════ 一个自动转换会出错的例子 ══════

-- Oracle 原版
CREATE OR REPLACE PROCEDURE calc_bonus(p_emp_id IN NUMBER) IS
    v_salary NUMBER;
    v_years  NUMBER;
BEGIN
    SELECT salary, MONTHS_BETWEEN(SYSDATE, hire_date)/12
      INTO v_salary, v_years
      FROM employees WHERE emp_id = p_emp_id;

    IF v_years >= 5 THEN
        UPDATE employees SET bonus = v_salary * 0.2 WHERE emp_id = p_emp_id;
    ELSIF v_years >= 2 THEN
        UPDATE employees SET bonus = v_salary * 0.1 WHERE emp_id = p_emp_id;
    ELSE
        UPDATE employees SET bonus = 0 WHERE emp_id = p_emp_id;
    END IF;

    COMMIT;
END;
```

```sql
-- ══════ 自动转换工具可能生成这样的结果（有坑）══════

CREATE OR REPLACE PROCEDURE calc_bonus(p_emp_id IN INT) AS
    v_salary NUMERIC(10,2);
    v_years  NUMERIC(10,2);
BEGIN
    SELECT salary, MONTHS_BETWEEN(SYSDATE, hire_date)/12
      INTO v_salary, v_years
      FROM employees WHERE emp_id = p_emp_id;    -- ⚠️ 坑1
    ...
```

```text
自动转换的四个典型问题

  ① MONTHS_BETWEEN 的语义不同
     Oracle: 返回带小数的月数（按 31 天/月 的近似算法）
     达梦:   函数同名，但算法不同（可能按实际天数）
     → "工作 5 年"的判断在边界上会不一致

  ② SELECT INTO 未找到行时的行为
     Oracle: 抛 NO_DATA_FOUND 异常
     达梦:   可能不抛，v_salary 保持 NULL
     → 后续计算变成 NULL 传播，不报错但结果为 NULL

  ③ 异常处理块
     Oracle 的 WHEN OTHERS THEN 包含所有异常
     目标库的异常码体系不同
     → 需要逐条映射

  ④ COMMIT 在存储过程里
     Oracle 允许在过程里 COMMIT
     某些国产库（或某些兼容模式）不建议/不允许
     → 事务边界要重新设计（应该由调用方控制）
```

::: tip 一句话记住
**存储过程迁移的唯一可靠方法是"逐条人工审 + 逐条跑用例验证"。** 自动转换只用来省去 70% 的机械劳动，剩下的 30% 是全部的风险所在。
:::

### 5.4.2 逐条审查的清单

```text
存储过程审查清单（每条都要过一遍）

  ☐ 用到的所有函数，是否在目标库存在？语义是否一致？
     高危函数：MONTHS_BETWEEN / ADD_MONTHS / LAST_DAY /
               NEXT_DAY / TRUNC(date) / ROUND(date) /
               TO_CHAR(带格式) / TO_DATE(带格式) /
               NVL vs COALESCE / DECODE vs CASE

  ☐ 隐式类型转换
     Oracle 的 '123' = 123 为真（隐式转换）
     目标库可能报错，或按不同规则转换

  ☐ 空值处理
     Oracle 的 '' = NULL；其它库可能不是
     聚合函数对 NULL 的处理（COUNT(*) vs COUNT(col)）

  ☐ 异常处理
     NO_DATA_FOUND / TOO_MANY_ROWS / DUP_VAL_ON_INDEX
     目标库的异常名和错误码

  ☐ 游标
     显式游标、游标 FOR 循环、REF CURSOR
     OPEN/FETCH/CLOSE 的语法差异

  ☐ 动态 SQL
     EXECUTE IMMEDIATE
     目标库的执行权限和注入风险

  ☐ 事务控制
     COMMIT / ROLLBACK / SAVEPOINT 的位置
     是否应该由调用方控制

  ☐ 自治事务
     PRAGMA AUTONOMOUS_TRANSACTION
     目标库的支持情况

  ☐ 包（PACKAGE）
     Oracle 的包（规范 + 体）→ 目标库可能不支持
     → 拆成独立的存储过程 + 命名前缀
```

### 5.4.3 用对拍验证存储过程

```sql
-- ══════ 对拍方法 ══════
-- 准备：同一份输入数据，在两个库上各跑一遍，比较输出

-- ① 在 Oracle 上跑，结果落地
CREATE TABLE bonus_result_oracle AS
SELECT emp_id, salary, bonus FROM employees;

-- ② 在达梦上跑同样的过程，结果落地
CREATE TABLE bonus_result_dm AS
SELECT emp_id, salary, bonus FROM employees;

-- ③ 导出两份结果，用脚本比对
```

```bash
# ── 用 Python 做逐行比对 ──
python3 - <<'PY'
import csv

def load(path, key='EMP_ID'):
    with open(path, encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    return {r[key]: r for r in rows}

a = load('bonus_oracle.csv')
b = load('bonus_dm.csv')

print(f"Oracle 行数: {len(a)}, 达梦行数: {len(b)}")
print(f"仅 Oracle 有: {len(set(a) - set(b))}")
print(f"仅达梦有:     {len(set(b) - set(a))}")

diff = 0
for k in sorted(set(a) & set(b)):
    for col in a[k]:
        if col == 'EMP_ID':
            continue
        va, vb = a[k][col], b[k][col]
        if va != vb:
            # 数值类型允许相对误差
            try:
                fa, fb = float(va or 0), float(vb or 0)
                if abs(fa - fb) <= max(1e-9, abs(fa) * 1e-9):
                    continue
            except ValueError:
                pass
            print(f"DIFF {k}.{col}: oracle={va!r} dm={vb!r}")
            diff += 1
            if diff > 50:
                print("... 差异过多，停止输出")
                break
    if diff > 50:
        break

print(f"总差异: {diff}")
PY
```

## 5.5 阶段四：性能调优

### 5.5.1 执行计划的读法差异

```sql
-- ══════ Oracle ══════
EXPLAIN PLAN FOR
SELECT * FROM orders WHERE customer_id = 100 AND order_date > SYSDATE - 30;
SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY);

-- ══════ 达梦 ══════
EXPLAIN
SELECT * FROM orders WHERE customer_id = 100 AND order_date > SYSDATE - 30;
-- 输出是树形结构，看 "SCAN" / "INDEX" / "HASH JOIN" 等算子

-- ══════ OceanBase ══════
EXPLAIN
SELECT * FROM orders WHERE customer_id = 100 AND order_date > SYSDATE - 30;
-- 输出里有关键标记：
--   TABLE SCAN / TABLE GET / INDEX SCAN
--   DISTRIBUTED / PX COORDINATOR / PX PARTITION ITERATOR
--   GI（全局索引）

-- ══════ 金仓（PG 系）══════
EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT)
SELECT * FROM orders WHERE customer_id = 100 AND order_date > now() - interval '30 days';
```

```text
执行计划里最该关注的五件事

  ① 扫描方式
     TABLE SCAN（全表）vs INDEX SCAN（索引）
     → 有索引却走全表 = 索引失效，要查原因

  ② 连接方式
     NESTED LOOP / HASH JOIN / MERGE JOIN
     → 大表连接用 NESTED LOOP = 灾难

  ③ 估算行数 vs 实际行数
     差异大（比如估 100 行动 100 万行）= 统计信息不准
     → 更新统计信息

  ④ 排序/临时表
     SORT / TEMP TABLE 出现 = 内存不够，要调 work_mem 类参数

  ⑤ 分布式算子（分布式库）
     跨节点传输的量是关键指标
```

### 5.5.2 参数调优：三个最重要的

```sql
-- ══════ 达梦 ══════
-- ① 排序/哈希用的内存（影响大查询）
--    dm.ini 里的 SORT_BUF_SIZE / HJ_BUF_SIZE / HAGR_BUF_SIZE
--    默认值偏小（适合 OLTP），大查询会大量落盘

-- 查当前值
SELECT PARA_NAME, PARA_VALUE FROM V$DM_INI
WHERE  PARA_NAME IN ('SORT_BUF_SIZE','HJ_BUF_SIZE','HAGR_BUF_SIZE','MEMORY_POOL');

-- 典型调整（按服务器内存 128G 举例）
--  OLTP 型：SORT_BUF_SIZE = 32（MB）
--  OLAP 型：SORT_BUF_SIZE = 256，HJ_BUF_SIZE = 512

-- ② 缓冲区
--    BUFFER（数据缓冲区）、MAX_BUFFER、BUFFER_POOLS
--    一般设为物理内存的 60-70%

-- ③ 并行度
--    PARALLEL_POLICY（0=关闭，1=自动，2=手动）
--    大查询多的系统开 1，线程数由 PARALLEL_THRD_NUM 控制
```

```sql
-- ══════ PostgreSQL / 金仓系 ══════
-- 三个最关键参数
work_mem = 64MB                  -- 每个排序/哈希操作的内存
maintenance_work_mem = 1GB       -- 建索引/VACUUM 用的内存
shared_buffers = 16GB            -- 共享缓冲（物理内存的 25%）

-- 查当前值
SHOW work_mem;
SELECT name, setting, unit FROM pg_settings
WHERE  name IN ('work_mem','maintenance_work_mem','shared_buffers','effective_cache_size');
```

::: warn `work_mem` 是"每个操作"而不是"总共"
```text
PostgreSQL/金仓的 work_mem = 每个排序/哈希节点可用的内存

一个复杂查询可能有 5 个排序节点 × 200 个并发连接
→ 5 × 200 × 64MB = 64GB（远超服务器内存）

结果：OOM 或系统开始 swapping

正确做法：
  ① 全局设一个保守值（如 16MB）
  ② 对特定的大查询用 SET LOCAL work_mem = '256MB'
  ③ 监控 pg_stat_statements 里的 temp_blks_written
     （临时文件写入量，说明 work_mem 不够）
```

达梦的 SORT_BUF_SIZE 是"全局共享"，语义不同，不要照搬经验值。
:::

### 5.5.3 Oracle 的 hint 怎么办

```sql
-- Oracle 里到处是 hint
SELECT /*+ INDEX(orders idx_order_date) */ * FROM orders WHERE ...;
SELECT /*+ PARALLEL(o, 8) */ * FROM orders o;

-- 国产库的 hint 体系不同
-- 达梦:  /*+ INDEX(orders idx_order_date) */  —— 部分兼容
-- 金仓:  PG 没有 Oracle 风格的 hint（需要 pg_hint_plan 扩展）
-- OceanBase: 有 outline 机制，语法是 OB 自己的
```

```text
hint 的处理策略（按优先级）

  ① 先删掉所有 hint，看默认执行计划是否可接受
     很多时候统计信息准了，不需要 hint

  ② 只保留必要的 hint（那些"稳定器"性质的）
     比如"这条 SQL 必须走某个索引"，防止执行计划突变

  ③ 用目标库的等价机制
     金仓: pg_hint_plan 扩展
     OceanBase: CREATE OUTLINE
     达梦: hint 语法

  ④ 用"改写 SQL"替代 hint
     最稳的方式。比如把子查询改成 JOIN，
     或者把 OR 改成 UNION ALL
```

```sql
-- OceanBase 的 outline 示例
CREATE OUTLINE ol_order_date ON
  'SELECT * FROM orders WHERE customer_id = ? AND order_date > ?'
  USING HINT /*+ INDEX(orders idx_order_date) */;

-- 查看已创建的 outline
SELECT * FROM DBA_OB_OUTLINES;
```

## 5.6 一次真实的数据库迁移事故：日期类型

```text
背景：财务系统 Oracle 11g → 达梦 DM8
      迁移工具自动转换了 87 张表

上线后第一周：月度报表的"按小时分布"全是 0 点

排查
  1. 查源表结构
     DESC trans_log;
     -- trans_time  DATE
  2. 查目标表结构
     DESC trans_log;   -- 在达梦上
     -- trans_time  DATE    ← 达梦的 DATE 只有日期！
  3. 查一条数据
     Oracle:  2024-06-15 14:32:11
     达梦:    2024-06-15 00:00:00    ← 时分秒丢了
  4. 确认：迁移工具把 Oracle 的 DATE 转成了达梦的 DATE

根因
  Oracle 的 DATE = 日期 + 时间（秒级精度）
  达梦的 DATE = 日期（没有时间）
  达梦的 TIMESTAMP = 日期 + 时间
  
  迁移工具按"名字相同"映射，是错的。

影响范围
  87 张表里有 34 张含 DATE 列，共 156 个列
  涉及 8 个报表、3 个业务功能

修复
  1. ALTER TABLE ... MODIFY trans_time TIMESTAMP;（逐表逐列）
  2. 从源库重新导这批列的数据
  3. 验证 156 个列的分布正确
  耗时 6 天

预防措施（写进项目规范）
  ☐ Oracle DATE 一律映射为 TIMESTAMP(0)
  ☐ 迁移工具的类型映射表必须人工审一遍
  ☐ 迁移后抽查每类字段的"值分布"（不只是"有没有值"）
```

::: warn 类型映射表的审核方法
```text
不要看"列名"，要看"数据分布"

对每个字段，在源库和目标库各跑一次：
  SELECT MIN(col), MAX(col), COUNT(*), COUNT(DISTINCT col),
         COUNT(CASE WHEN col IS NULL THEN 1 END), AVG(LENGTH(TO_CHAR(col)))
  FROM t;

如果 MAX(col) 在源库是 '2024-06-15 14:32:11'，目标库是 '2024-06-15'，
一眼就能看出精度丢了。

第 6 章会把这个做成自动化的。
```
:::

## 5.7 本章小结

六条要带走：

1. **迁移分四阶段：结构、数据、逻辑、性能。** 后两阶段的进度不能按百分比报。
2. **Oracle 的 `DATE` 含时分秒，`NUMBER` 无精度可存任意位数。** 这两个映射必须人工确认。
3. **存储过程的自动转换只能省 70% 劳动，剩下 30% 是全部风险。** 逐条人工审 + 用例验证。
4. **迁移后必查分区裁剪是否还生效。** 这是最常见的性能退化。
5. **hint 优先删，其次用目标库等价机制，最后才改写 SQL。**
6. **验证要看"值分布"而不是"有没有值"。** 精度丢失从行数上看不出来。

下一章专门讲验证：怎么用可执行的脚本证明"数据迁移是对的"，包括逐字段比对、行数校验、业务逻辑回归、精度容忍度矩阵。
