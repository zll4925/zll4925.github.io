# 第 13 章　WAF：它能挡住什么，挡不住什么

WAF（Web Application Firewall）是安全采购清单上的常客。但很多团队装了之后会有两种极端反应：

```text
反应一：「我们上 WAF 了，安全了」      → 危险
反应二：「WAF 老是误杀，关掉算了」      → 危险
```

真相在中间：**WAF 能挡住 80% 的自动化攻击，挡不住 100% 的针对性攻击。它的价值在于「抬高成本」和「争取时间」，不是「保证安全」。**

## 13.1 三种部署形态

```text
反向代理型   流量经过 WAF 再到应用（Nginx + ModSecurity、Coraza）
云 WAF       改 DNS 指向云厂商（Cloudflare、阿里云 WAF）
内嵌 SDK     在应用里集成检测库（RASP 更接近这个）
```

反向代理型最灵活，也最需要自己调优。云 WAF 省事，但规则是黑盒，误杀了不好排查。

## 13.2 规则怎么工作

主流 WAF 的规则集是 **OWASP CRS**（Core Rule Set），基于 ModSecurity 语法。

一条规则的组成：

```text
SecRule  变量  操作符  动作
```

```apache
# 如果参数里出现 union select，就阻断
SecRule ARGS "@rx (?i)union\s+select" \
    "id:1001,phase:2,deny,status:403,msg:'SQLi attempt'"
```

关键概念：

| 概念 | 含义 |
|---|---|
| **变量** | 检查哪里：`ARGS`（参数）、`HEADERS`、`REQUEST_URI`、`BODY` |
| **操作符** | 怎么判断：`@rx`（正则）、`@pm`（关键词）、`@eq`、`@gt` |
| **动作** | 做什么：`deny`、`pass`、`log`、`chain` |
| **phase** | 什么时候检查：1 请求头、2 请求体、3 响应头、4 响应体 |
| **paranoia level** | 严格程度 1–4，越高越严也越容易误杀 |

CRS 默认 PL1（paranoia level 1），只开最基础的规则。PL2 会加更多，但误杀率明显上升。

## 13.3 为什么规则会被绕过

WAF 靠**模式匹配**，而 HTTP 请求的表示方式极其灵活。同一段语义可以有无穷种写法。

以「union select」为例，规则匹配的是 `union\s+select`。那攻击者可以：

```text
① 换大小写        UNION SELECT / UnIoN SeLeCt
② 换空白          union/**/select  union%09select  union%0aselect
③ 拆关键字        union%20sel%00ect（部分解析器会忽略 NUL）
④ 编码            URL 编码、双重编码、Unicode、Base64
⑤ 换等价语法      用其它 SQL 语法达到同样目的，不含这两个词
⑥ 分块传输        Transfer-Encoding: chunked，规则看不全 body
⑦ 参数污染        ?id=1&id=2，WAF 看第一个，应用看最后一个
⑧ JSON 嵌套       深层嵌套或特殊字符，解析差异
```

这八种里，①②③④ 是「变形绕过」，⑤ 是「语义绕过」，⑥⑦⑧ 是「解析差异绕过」。

**变形绕过靠正则还能补，语义绕过和解析差异绕过是 WAF 的天然短板。**

::: warn 「语义绕过」最致命
如果 WAF 拦 `union select`，攻击者可以用 `UNION ALL SELECT`、可以用 `UNION(SELECT ...)`、可以用 `EXCEPT` / `INTERSECT` 达到类似效果。

你可以把规则写得越来越全，但**SQL 的语法是图灵完备的，等价表达无穷多**。

这就是为什么 WAF 不能替代参数化查询——参数化从语法层面消灭了可能性，WAF 只是在猜。
:::

## 13.4 解析差异：WAF 和应用看到的不一样

这是最容易被利用的一类。

```text
场景：WAF 解析 JSON，应用也解析 JSON
差异：WAF 只看第一层，应用递归解析
→ 把 payload 藏在深层嵌套里
```

```text
场景：WAF 按 Content-Type 决定是否检查 body
攻击者：Content-Type: application/json 但实际发 form 数据
→ WAF 不检查，应用照样解析
```

```text
场景：分块传输
WAF：只看第一个 chunk
应用：拼接所有 chunk
→ payload 放在后面的 chunk
```

**根本原因：WAF 和应用是两个独立的解析器，只要有一处不一致，就有绕过空间。**

这类问题没法靠规则解决，只能靠：

```text
✓ WAF 和应用用同一个解析库（不现实）
✓ 只允许一种 Content-Type，其它直接拒绝
✓ 拒绝分块传输（如果业务允许）
✓ 限制 body 大小和嵌套深度
```

## 13.5 误杀：WAF 的另一个成本

比绕过更常见的问题是**误杀正常请求**。

典型误杀场景：

```text
富文本编辑器提交含 <script> 的内容      → XSS 规则拦截
SQL 关键字出现在正常文本里              → 「select * from」出现在技术文档
文件名含特殊字符                        → 路径穿越规则
JSON 里的 base64 图片                   → 编码检测规则
API 的批量参数                          → 参数数量限制
```

误杀的代价：

```text
① 用户投诉，业务方施压
② 运维把规则调成 detect-only（只记录不拦）
③ 从此 WAF 等于没有
```

第 ③ 步是最常见的结局。**很多公司的 WAF 实际上跑在「只记录」模式，但没人知道。**

### 怎么降低误杀

```text
① 分路径配置     /api/* 用宽松规则，/admin/* 用严格规则
② 白名单         内部 IP、健康检查、监控探针
③ 先观察后拦截   新规则先跑 1 周 detect-only，看日志
④ 排除特定参数    富文本字段单独处理
⑤ 分级           CRS 的 anomaly score 模式：累计分数超阈值才拦
```

第 ⑤ 条是 CRS 的默认模式：不是单条规则命中就拦，而是累计异常分数，超过阈值（默认 5）才拦。这样单个可疑但正常的请求不会被打断。

## 13.6 一个可用的 Nginx + ModSecurity 配置

```nginx
# 加载 ModSecurity
load_module modules/ngx_http_modsecurity_module.so;

http {
    modsecurity on;
    modsecurity_rules_file /etc/nginx/modsec/main.conf;

    server {
        listen 443 ssl;
        server_name example.com;

        # 默认严格
        location / {
            modsecurity_rules '
                SecRuleEngine On
                SecRequestBodyLimit 13107200
                SecRequestBodyNoFilesLimit 131072
            ';
            proxy_pass http://backend;
        }

        # API 放宽（但要确认 API 自己有防护）
        location /api/ {
            modsecurity_rules '
                SecRuleEngine DetectionOnly
            ';
            proxy_pass http://api_backend;
        }

        # 健康检查完全放行
        location = /health {
            modsecurity off;
            return 200 "ok";
        }
    }
}
```

```conf
# /etc/nginx/modsec/main.conf
Include /etc/nginx/modsec/modsecurity.conf
Include /etc/nginx/modsec/crs-setup.conf
Include /etc/nginx/modsec/rules/*.conf

SecRuleEngine On
SecRequestBodyAccess On
SecResponseBodyAccess Off        # 响应体检查开销大，按需开
SecAuditEngine RelevantOnly
SecAuditLog /var/log/modsec_audit.log
SecAuditLogParts ABIJDEFHZ
```

`SecAuditLogParts` 决定审计日志记录哪些部分。`H` 是请求头，`B` 是请求体，`Z` 是最后一条。**出事之后这份日志是唯一的证据。**

## 13.7 调优流程：从检测到拦截

不要一上来就开拦截。按这个顺序：

```text
第 1 周  DetectionOnly + 全量日志
        目标：看有多少请求会命中规则

第 2 周  分析命中日志，分类
        ├─ 真攻击     → 保留规则
        ├─ 误杀       → 加排除规则
        └─ 不确定     → 继续观察

第 3 周  开拦截，但只对高危规则
        目标：把误杀控制在一个可接受的水平

第 4 周  逐步扩大拦截范围
```

分析日志的方法：

```bash
# 按规则 ID 统计命中次数
grep -o "id \"[0-9]*\"" /var/log/modsec_audit.log | sort | uniq -c | sort -rn | head -20

# 看某条规则的命中详情
grep -A5 "id \"942100\"" /var/log/modsec_audit.log | head -50
```

规则 ID 段：

```text
913xxx  Scanner detection
920xxx  Protocol enforcement
930xxx  Local file inclusion
931xxx  Remote file inclusion
932xxx  Remote command execution
933xxx  PHP injection
934xxx  Node.js injection
941xxx  XSS
942xxx  SQL injection
943xxx  Session fixation
944xxx  Java injection
```

知道段位，就能快速判断「这条规则在防什么」。

## 13.8 WAF 的真实定位

```text
✓ 挡住扫描器和脚本小子          → 这是 90% 的攻击量
✓ 挡住已知的 CVE 利用模式
✓ 在漏洞修复前争取时间（虚拟补丁）
✓ 提供攻击日志（用于检测和取证）

✗ 挡住有针对性的手工测试
✗ 替代代码层的修复
✗ 防住业务逻辑漏洞
✗ 防住 0day
```

「虚拟补丁」值得单独说：当 Log4Shell 这类漏洞爆发时，代码修复需要几天，WAF 规则可以在几小时内上线挡住已知的利用方式。

**这是 WAF 最有价值的场景：不是永久防护，是应急窗口。**

## 13.9 什么时候不需要 WAF

坦白说，有些场景 WAF 收益很低：

```text
纯内网系统          攻击面小，且 WAF 会挡内部集成
纯 API（无浏览器）  误杀成本高，且 API 通常有更强的输入校验
已有严格输入校验    参数化 + 白名单，注入面已经很小
```

判断标准：**如果你的应用已经做好了输入校验，WAF 的边际收益就是「挡扫描器」——这部分用限流和 IP 信誉也能做到。**

## 小结

- WAF 挡自动化攻击，挡不住针对性攻击
- 规则靠模式匹配，变形和语义等价能绕过
- 解析差异是最难防的绕过方式
- 误杀是 WAF 最大的实际成本，很多 WAF 最后跑在只记录模式
- 调优顺序：先观察、再分级、最后拦截
- 虚拟补丁是 WAF 最有价值的场景
- WAF 是补充，参数化查询才是根治

下一章讲另一类流量问题：**DDoS——当攻击目标不是漏洞，而是带宽。**
