<!-- part: 五、方法论 -->
# 第 11 章　兼容性适配中心：把踩过的坑变成资产

> 信创项目里最浪费的事，是第 20 个系统重复第 1 个系统的错误。适配中心就是为了解决这个问题——它不是一个"文档目录"，而是一套**可检索、可执行、可持续更新**的知识与工具集合。

## 11.1 适配中心是什么

### 11.1.1 四个组成部分

```text
┌──────────────────────────────────────────────────────────────┐
│  ① 知识库（Knowledge）                                       │
│     · 踩坑清单（现象 → 根因 → 解决方案）                       │
│     · 兼容性矩阵（哪些组合验证过）                              │
│     · 参数基线（每个组件的推荐配置）                            │
├──────────────────────────────────────────────────────────────┤
│  ② 工具集（Tooling）                                         │
│     · 迁移前扫描脚本（二进制、代码、配置）                      │
│     · 数据一致性验证框架                                       │
│     · 部署模板与启动脚本                                       │
│     · 性能基线采集与对比                                       │
├──────────────────────────────────────────────────────────────┤
│  ③ 环境（Environment）                                       │
│     · 标准化的验证环境（一键部署）                              │
│     · 各组件的参考安装（含所有依赖）                            │
│     · 用于"快速验证某个组合能不能跑"                            │
├──────────────────────────────────────────────────────────────┤
│  ④ 流程（Process）                                           │
│     · 新坑如何入库（谁、什么时候、什么格式）                     │
│     · 如何被检索（关键词、标签、相似度）                        │
│     · 如何定期复核（过期的坑要标记）                            │
└──────────────────────────────────────────────────────────────┘
```

::: tip 一句话记住
**适配中心的价值不在"存了多少条"，在"下一个人能不能 5 分钟内找到"。** 一个 5000 条无法检索的 Word 文档，价值低于 200 条可搜索的 Markdown。
:::

### 11.1.2 反模式：三个失败的样子

```text
❌ 反模式一：Word 文档堆
   命名：信创迁移问题汇总_v3_最终版_真的最终版.docx
   问题：不能检索、不能 diff、多人编辑冲突
   → 三个月后没人看

❌ 反模式二：只有结论没有过程
   条目："达梦的 SORT_BUF_SIZE 要调大"
   问题：调到多少？为什么？什么场景？不知道
   → 下一个人还是要重新踩一遍

❌ 反模式三：只有技术细节没有人
   条目："改 dm.ini"
   问题：谁知道怎么改？改完要重启吗？影响范围？
   → 不可执行
```

## 11.2 知识库：踩坑条目的标准格式

### 11.2.1 一条完整的条目

```markdown
---
id: DM-0042
component: 达梦 DM8
category: 性能
severity: 高
tags: [排序, SORT_BUF_SIZE, 批处理, OLAP]
verified_versions: [DM8 8.1.2.128, DM8 8.1.3.62]
created: 2026-03-15
updated: 2026-06-20
author: 张工
---

# 大批量排序时临时表空间暴涨，批处理耗时增加 6 倍

## 现象

批处理任务（日终结算，处理 400 万行）在 Oracle 上耗时 42 分钟，
迁到达梦后耗时 4 小时 15 分钟。

监控发现：
- 达梦的临时表空间使用量持续增长到 180GB
- 磁盘 IO 持续 100%
- CPU 使用率只有 25%

## 环境

- 达梦 DM8 8.1.2.128（麒麟 V10 SP3，鲲鹏 920）
- 服务器：64 核 / 256GB 内存
- 数据库参数（默认值）：
  - SORT_BUF_SIZE = 8 (MB)
  - HJ_BUF_SIZE = 64 (MB)
  - TEMP_SIZE = 1024 (MB)

## 根因

达梦的 `SORT_BUF_SIZE` 是**每个会话**的排序缓冲区。
默认 8MB 对 OLTP 够用，但批处理需要对 400 万行做排序：

400 万行 × 约 200 字节/行 ≈ 800MB 排序数据
→ 8MB 缓冲区远远不够
→ 排序全部落盘，产生大量临时 IO

相比之下，Oracle 的 `PGA_AGGREGATE_TARGET` 是自动管理的，
会根据实际需要动态分配，所以没暴露这个问题。

## 诊断方法

```sql
-- 查当前参数
SELECT PARA_NAME, PARA_VALUE FROM V$DM_INI
WHERE PARA_NAME IN ('SORT_BUF_SIZE','HJ_BUF_SIZE','TEMP_SIZE');

-- 查临时表空间使用
SELECT * FROM V$TABLESPACE WHERE TYPE$ = 'TEMP';

-- 查排序落盘情况（会话级）
SELECT SESS_ID, SORT_USE_MB, HASH_USE_MB FROM V$SESSIONS;
```

## 解决方案

```sql
-- 方案一：全局调大（适合整体偏 OLAP 的库）
SP_SET_PARA_VALUE(1, 'SORT_BUF_SIZE', 128);
SP_SET_PARA_VALUE(1, 'HJ_BUF_SIZE', 512);

-- 方案二：会话级调大（推荐，只对批处理会话生效）
-- 在批处理存储过程开头加：
EXECUTE IMMEDIATE 'SET SORT_BUF_SIZE = 256';
-- 或者用 hint：/*+ SORT_BUF_SIZE(256) */

-- ⚠️ 注意：全局调大后，N 个并发会话会各占 SORT_BUF_SIZE
--    100 个并发 × 128MB = 12.8GB，要评估内存是否够
```

## 验证

调整后的对比：

| 场景 | 调整前 | 调整后 |
|---|---|---|
| 批处理耗时 | 4h15m | 51m |
| 临时表空间峰值 | 180GB | 6GB |
| 磁盘 IO 均值 | 100% | 35% |

## 适用范围

- 适用：大批量排序、聚合、hash join 的批处理场景
- 不适用：纯 OLTP（调大反而浪费内存）
- 建议：会话级调整，不要全局调大（除非整个库都是 OLAP）

## 相关条目

- DM-0033：达梦的 WORK_MEM 类参数体系
- DM-0051：临时表空间规划
```

::: warn 一条好条目的判据：别人能照着复现
```text
自检清单（写完条目后问自己）

  ☐ 现象的描述，能让别人判断"我遇到的是不是同一个问题"吗？
  ☐ 诊断命令，能在我的环境里直接跑吗？
  ☐ 解决方案，是"可执行的命令/配置"还是"要去问问"？
  ☐ 副作用/适用范围，写了吗？（只写"怎么修"不写"什么时候别修"，会害人）
  ☐ 有没有"验证"这一节？（怎么知道修好了）
```

五条里有任何一条是"否"，这条就需要补充。
:::

### 11.2.2 条目的检索设计

```yaml
# ══════ 用一个简单的 YAML 索引组织所有条目 ══════
# index.yaml
entries:
  - id: DM-0042
    title: 大批量排序时临时表空间暴涨
    component: DM8
    category: 性能
    severity: high
    tags: [排序, SORT_BUF_SIZE, 批处理]
    file: entries/DM-0042.md

  - id: TB-0017
    title: TongWeb 类加载顺序导致日志框架失效
    component: TongWeb
    category: 类加载
    severity: high
    tags: [类加载, log4j, slf4j, WebLogic迁移]
    file: entries/TB-0017.md
```

```python
#!/usr/bin/env python3
"""
adapt-search.py —— 适配中心检索工具
用法：
  python3 adapt-search.py 排序          按关键词搜
  python3 adapt-search.py --component DM8 --severity high
  python3 adapt-search.py --tag 类加载
"""

import os, sys, yaml, argparse, re

ROOT = os.path.dirname(os.path.abspath(__file__))

def load_index():
    return yaml.safe_load(open(os.path.join(ROOT, 'index.yaml'), encoding='utf-8'))['entries']

def match(e, kw=None, component=None, severity=None, tag=None, category=None):
    if component and e['component'] != component: return False
    if severity and e['severity'] != severity: return False
    if category and e['category'] != category: return False
    if tag and tag not in e.get('tags', []): return False
    if kw:
        hay = ' '.join([e['title'], e.get('component',''), ' '.join(e.get('tags',[]))]).lower()
        if kw.lower() not in hay: return False
    return True

def main():
    p = argparse.ArgumentParser()
    p.add_argument('kw', nargs='?')
    p.add_argument('--component')
    p.add_argument('--severity', choices=['high','mid','low'])
    p.add_argument('--tag')
    p.add_argument('--category')
    p.add_argument('--show', help='显示某条目的完整内容')
    a = p.parse_args()

    entries = load_index()

    if a.show:
        for e in entries:
            if e['id'] == a.show:
                print(open(os.path.join(ROOT, e['file']), encoding='utf-8').read())
                return
        print(f"未找到 {a.show}"); sys.exit(1)

    hits = [e for e in entries if match(e, a.kw, a.component, a.severity, a.tag, a.category)]
    print(f"命中 {len(hits)} 条\n")
    for e in hits:
        print(f"[{e['id']}] {e['title']}")
        print(f"    组件: {e['component']}  分类: {e['category']}  严重度: {e['severity']}")
        print(f"    标签: {', '.join(e.get('tags', []))}")
        print()

if __name__ == '__main__':
    main()
```

```bash
# ── 使用示例 ──
$ python3 adapt-search.py 批处理
命中 3 条

[DM-0042] 大批量排序时临时表空间暴涨
    组件: DM8  分类: 性能  严重度: high
    标签: 排序, SORT_BUF_SIZE, 批处理

[DM-0051] 临时表空间规划不足导致导入失败
    组件: DM8  分类: 容量  严重度: mid
    标签: 临时表空间, 批处理, 导入

[APP-0019] Spring Batch 在国产库上分页性能退化
    组件: 应用  分类: 性能  严重度: mid
    标签: 批处理, 分页, 国产库

$ python3 adapt-search.py --component TongWeb --severity high
```

::: do 让检索更聪明一点：加"相似度"
```python
# 简单的 TF-IDF 相似度（不依赖外部库太大）
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
import jieba   # 中文分词

def similar(query, entries, top_k=5):
    docs = [e['title'] + ' ' + ' '.join(e.get('tags', [])) for e in entries]
    seg = lambda s: ' '.join(jieba.cut(s))
    corpus = [seg(d) for d in docs] + [seg(query)]

    vec = TfidfVectorizer()
    m = vec.fit_transform(corpus)
    sims = cosine_similarity(m[-1], m[:-1])[0]

    order = sims.argsort()[::-1][:top_k]
    return [(entries[i], sims[i]) for i in order if sims[i] > 0.1]
```

这样输入"我的批量统计跑得特别慢"，也能找到 DM-0042，即使字面上没有"排序"。
:::

## 11.3 工具集：五件必备的工具

### 11.3.1 迁移前扫描器

```bash
#!/bin/bash
# precheck.sh —— 迁移前环境扫描（在老平台的服务器上跑）
# 输出：一份可读的报告，指出所有高风险项
# 用法：./precheck.sh /opt/app > precheck-report.txt

APP=${1:-/opt/app}

echo "═══════════════ 迁移前扫描报告 ═══════════════"
echo "扫描时间: $(date)"
echo "主机: $(hostname)  架构: $(uname -m)  OS: $(. /etc/os-release; echo $PRETTY_NAME)"
echo ""

echo "─── 1. 二进制架构与指令风险 ───"
find "$APP" -type f \( -perm -u+x -o -name '*.so*' \) 2>/dev/null | while read -r f; do
    ft=$(file -b "$f")
    case "$ft" in
        *ELF*)
            arch=$(echo "$ft" | grep -o -E 'x86-64|ARM aarch64|LoongArch' | head -1)
            glibc=$(objdump -T "$f" 2>/dev/null | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -1)
            avx=$(objdump -d "$f" 2>/dev/null | grep -c -E 'zmm[0-9]' || echo 0)
            printf "  %-50s %-12s %-12s AVX512:%s\n" "$(basename $f)" "$arch" "${glibc:--}" "$avx"
            ;;
    esac
done

echo ""
echo "─── 2. JNI / 原生库调用 ───"
grep -rl --include='*.java' 'System.loadLibrary\|System.load(' "$APP" 2>/dev/null | head -20

echo ""
echo "─── 3. 硬编码的架构路径 ───"
grep -rn -E 'x86_64-linux-gnu|amd64|/usr/lib64' "$APP" --include='*.sh' --include='*.conf' \
     --include='*.xml' --include='*.properties' 2>/dev/null | head -20

echo ""
echo "─── 4. 绕过连接池的数据库访问 ───"
grep -rn --include='*.java' 'DriverManager\.getConnection' "$APP" 2>/dev/null | head -20

echo ""
echo "─── 5. 硬编码的 JNDI 名（缺 java:comp/env/）───"
grep -rn --include='*.java' -E '\.lookup\s*\(\s*"[^j]' "$APP" 2>/dev/null | head -20

echo ""
echo "─── 6. 时区与字符集硬编码 ───"
grep -rn -E 'GMT\+8|UTC\+8|Asia/Shanghai|GBK|ISO-8859' "$APP" \
     --include='*.java' --include='*.properties' --include='*.yml' 2>/dev/null | head -20

echo ""
echo "─── 7. 可能的浮点敏感计算 ───"
grep -rn -E 'Math\.(sin|cos|tan|log|exp|pow)|double\s+\w+\s*=\s*0\.[0-9]{6,}' "$APP" \
     --include='*.java' 2>/dev/null | head -10

echo ""
echo "─── 8. 定时任务 ───"
crontab -l 2>/dev/null
ls -1 /etc/cron.d/ 2>/dev/null

echo ""
echo "─── 9. 系统级依赖包 ───"
if command -v rpm >/dev/null; then
    rpm -qa | grep -E 'glibc|openssl|libstdc|zlib' | sort
elif command -v dpkg >/dev/null; then
    dpkg -l | grep -E 'libc6|libssl|libstdc|zlib' | awk '{print $2, $3}'
fi

echo ""
echo "─── 10. 监听端口与服务 ───"
ss -tlnp 2>/dev/null | head -30

echo ""
echo "═══════════════ 扫描完成 ═══════════════"
```

### 11.3.2 参数基线对比器

```python
#!/usr/bin/env python3
"""
param-diff.py —— 对比两个环境的配置参数
用途：迁移前后对比，找出所有"不一样"的地方
"""

import sys, re, json

def parse_props(path):
    """解析 key=value 格式（properties / env / shell）"""
    d = {}
    for line in open(path, encoding='utf-8', errors='ignore'):
        line = line.strip()
        if not line or line.startswith('#') or line.startswith('!'):
            continue
        if '=' in line:
            k, v = line.split('=', 1)
            d[k.strip()] = v.strip()
    return d

def parse_ini(path):
    """解析 ini 格式（dm.ini 等）"""
    d = {}
    for line in open(path, encoding='utf-8', errors='ignore'):
        line = line.strip()
        if not line or line.startswith('#') or line.startswith('['):
            continue
        m = re.match(r'^([A-Za-z0-9_.]+)\s*=\s*(.*)$', line)
        if m:
            d[m.group(1)] = m.group(2).strip()
    return d

def diff(a, b, name_a, name_b):
    keys = sorted(set(a) | set(b))
    only_a = [k for k in keys if k in a and k not in b]
    only_b = [k for k in keys if k in b and k not in a]
    differ = [k for k in keys if k in a and k in b and a[k] != b[k]]

    print(f"\n═══ {name_a} vs {name_b} ═══")
    if only_a:
        print(f"\n仅在 {name_a}:")
        for k in only_a: print(f"  {k} = {a[k]}")
    if only_b:
        print(f"\n仅在 {name_b}:")
        for k in only_b: print(f"  {k} = {b[k]}")
    if differ:
        print(f"\n值不同（共 {len(differ)} 项）:")
        print(f"  {'参数':<40} {name_a:<20} {name_b:<20}")
        for k in differ:
            print(f"  {k:<40} {a[k]:<20} {b[k]:<20}")

if __name__ == '__main__':
    parser = lambda p: parse_ini(p) if p.endswith('.ini') else parse_props(p)
    a_file, b_file = sys.argv[1], sys.argv[2]
    diff(parser(a_file), parser(b_file), a_file, b_file)
```

```bash
# ── 使用：迁移前后对比全量参数 ──
# 在老环境导出
sysctl -a > old/sysctl.txt
cat /etc/security/limits.conf > old/limits.txt
systemctl show myapp > old/systemd.txt
cat $DM_HOME/dm.ini > old/dm.ini

# 在新环境导出
sysctl -a > new/sysctl.txt
...

# 对比
python3 param-diff.py old/dm.ini new/dm.ini
python3 param-diff.py old/sysctl.txt new/sysctl.txt
```

::: warn 参数对比是发现"隐性差异"最快的办法
```text
一个真实的发现：
  迁移后系统慢 40%，调了两周没找到原因
  最后做了参数 diff，发现：
    vm.swappiness：老环境 1，新环境 60（默认值）
    → 内存稍有压力就开始 swap
    → 而应用的内存刚好在"临界点"

  这个差异在"参数清单"里如果只写了"改了哪些"，
  是发现不了的（因为新环境"什么都没改"）
```

所以：**不要只记录"我改了什么"，要记录"全量参数快照"**，然后做 diff。
:::

### 11.3.3 参考环境一键部署

```bash
#!/bin/bash
# deploy-ref-env.sh —— 在验证环境上一键部署参考环境
# 用法：./deploy-ref-env.sh --profile dm8-tongweb

set -euo pipefail

PROFILE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --profile) PROFILE="$2"; shift 2 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

case "$PROFILE" in
    dm8-tongweb)
        # 达梦 + TongWeb 的最小验证环境
        echo "部署 DM8 + TongWeb 参考环境..."

        # 1. 系统调优
        bash scripts/tune-os.sh

        # 2. 达梦（docker 方式，最快）
        docker run -d --name dm8 \
            -p 5236:5236 \
            -e PAGE_SIZE=16 \
            -e LD_LIBRARY_PATH=/opt/dmdbms/bin \
            -v /data/dm8:/opt/dmdbms/data \
            dm8:8.1.2.128

        # 3. TongWeb（二进制包，需提前下载）
        if [ ! -f packages/TongWeb.tar.gz ]; then
            echo "缺少 packages/TongWeb.tar.gz，请先下载"; exit 1
        fi
        tar xzf packages/TongWeb.tar.gz -C /opt/
        bash /opt/TongWeb/bin/startserver.sh

        # 4. 部署示例应用
        cp apps/demo.war /opt/TongWeb/deploy/
        sleep 10

        echo "完成。"
        echo "  达梦:    jdbc:dm://localhost:5236/SYSDBA  (SYSDBA/SYSDBA)"
        echo "  TongWeb: http://localhost:8080/demo"
        ;;

    *)
        echo "未知 profile: $PROFILE"
        echo "可选: dm8-tongweb"
        exit 1
        ;;
esac
```

## 11.4 流程：怎么让适配中心活着

### 11.4.1 入库流程

```text
什么时候入库

  ✅ 必然入库
     - 任何"现象 → 非直觉根因"的问题
     - 任何"改了参数就好了"的问题（要写清为什么）
     - 任何"自动转换工具做错了"的情况
     - 任何性能退化超过 20% 的情况

  ⚠️ 看情况
     - 环境问题（版本不对、依赖缺失）→ 如果能复用就入库
     - 拼写错误、路径错误 → 不入库

  ❌ 不入库
     - 一次性的运维操作
     - 与应用强相关的业务 bug
```

```text
入库的时机：当场写

  不要"等项目结束再整理"
  → 到那时候细节已经忘了
  → 而且整理 200 条的成本远超"每次花 20 分钟写一条"

  建议：解决问题后的当天，花 20 分钟写完
        宁可粗糙也不要拖延
```

### 11.4.2 复核流程

```text
每季度复核一次

  ☐ 标记"在最新版本上是否仍存在"
     有些坑在新版本已经修了，条目要更新
  ☐ 标记"过时"
     组件已经不用了，条目归档（不要删，可能还有人查）
  ☐ 补充"相关条目"链接
     随着条目增多，交叉引用越来越有价值
  ☐ 统计"被引用次数"
     引用多的说明是高价值条目，值得做工具化
```

```python
#!/usr/bin/env python3
"""
adapt-audit.py —— 适配中心健康度检查
"""
import os, yaml, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
entries = yaml.safe_load(open(os.path.join(ROOT,'index.yaml'), encoding='utf-8'))['entries']

today = datetime.date.today()
STALE_DAYS = 365

stale, no_verify, short = [], [], []

for e in entries:
    updated = e.get('updated') or e.get('created')
    if updated:
        d = datetime.date.fromisoformat(str(updated))
        if (today - d).days > STALE_DAYS:
            stale.append((e['id'], (today - d).days))

    path = os.path.join(ROOT, e['file'])
    if not os.path.exists(path):
        continue
    text = open(path, encoding='utf-8').read()
    if '## 验证' not in text and '## 验证方法' not in text:
        no_verify.append(e['id'])
    if len(text) < 800:
        short.append((e['id'], len(text)))

print(f"总条目: {len(entries)}")
print(f"超过 {STALE_DAYS} 天未更新: {len(stale)}")
for i, d in stale[:10]: print(f"  {i} ({d} 天)")

print(f"\n缺少'验证'章节: {len(no_verify)}")
for i in no_verify[:10]: print(f"  {i}")

print(f"\n内容过短（<800 字符）: {len(short)}")
for i, n in short[:10]: print(f"  {i} ({n} 字符)")
```

### 11.4.3 让它被用起来

```text
三个"被用起来"的机制

① 强制入口
   所有迁移任务的第一步，必须是"在适配中心检索这个技术栈的已知问题"
   在任务模板里加一条 checklist

② 周会分享
   每周例会用 10 分钟分享一条新条目
   → 让团队知道"这里有好东西"

③ 编号引用
   在代码注释、部署文档、故障报告里引用条目编号
     「此处配置参考 ADAPT-DM-0042」
   → 形成"约定俗成"，新人自然会去查
```

::: tip 一句话记住
**适配中心最怕的不是"内容少"，是"没人用"。** 前 20 条靠自觉写，从第 20 条开始必须靠机制。
:::

## 11.5 一个适配中心的成长轨迹

```text
某项目 11 个月的适配中心成长

  第 2 月（首个系统完成）
    条目 27 条
    内容：大多是环境问题（装不上、依赖缺）
    价值：对第二批有用

  第 4 月
    条目 68 条
    内容：开始出现"性能参数"和"类加载"类
    价值：第二批系统的问题一半能在里面查到

  第 7 月
    条目 109 条
    内容：数据库迁移的坑开始沉淀
    工具：precheck.sh / param-diff.py 上线
    价值：第三批系统的评估阶段就能识别风险

  第 11 月
    条目 142 条
    内容：稳定，新增速度放缓（该踩的都踩过了）
    工具：一致性验证框架、参考环境一键部署
    价值：新人上手时间从 2 周降到 3 天

  项目结束后
    这套东西被复用到同集团的其它单位
    → 第二个项目的评估阶段直接缩短 60%
```

## 11.6 本章小结

五条要带走：

1. **适配中心 = 知识库 + 工具集 + 参考环境 + 流程。** 缺一个都会退化成"文档堆"。
2. **条目要能让别人复现**：现象、诊断命令、解决方案、副作用、验证方法，五样齐全。
3. **参数对比用全量快照 diff**，不要只记录"我改了什么"。
4. **入库要当场写，不要等项目结束整理。** 复核要定期，标记过时。
5. **最怕的是没人用**，前 20 条靠自觉，之后必须靠机制（强制入口、周会、编号引用）。

第五部分（方法论）到此结束。下一部分进入高可用与运维：国产栈上的双活与主备、监控体系的变化、以及一次完整的 11 个月迁移复盘。
