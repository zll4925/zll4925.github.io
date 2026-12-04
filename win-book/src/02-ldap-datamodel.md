<!-- part: 一、AD 的地基 -->
# 第 2 章　LDAP 与目录数据模型：DN、属性、Schema、GC

> 你在 ADUC 里看到的是"一个用户"，在 AD 的眼里是"一个带 200 个属性的 LDAP 对象，存在某个命名上下文里，DN 是它的全路径"。理解这个差别，才能解释为什么"改个显示名称这么慢"、"为什么查 10 万用户会超时"、"为什么 GC 和域控不一样"。

## 2.1 AD 数据库的三个物理事实

### 2.1.1 事实一：AD 是一个文件

```
%SystemRoot%\NTDS\ntds.dit
```

这是 AD 的数据库，一个 ESE（Extensible Storage Engine）数据库，和 Exchange 用的是同一个引擎。

```powershell
# ═══ 查看数据库文件 ═══
Get-Item C:\Windows\NTDS\ntds.dit | Select-Object Name, Length, LastWriteTime

# 典型大小（粗略）：
#   1 万用户  → 约 500 MB
#   10 万用户 → 约 3–5 GB
#   100 万用户 → 约 30–50 GB

# ═══ 查看数据库和日志的位置 ═══
Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\NTDS\Parameters" |
  Select-Object "DSA Database file", "Database log files path", "Working directory"
```

::: warn 不要直接复制 ntds.dit 做备份
`ntds.dit` 在运行时是打开且缓存中的，直接复制得到的是**损坏的文件**。正确方式是：
- Windows Server Backup（VSS 快照）
- `ntdsutil` 的 IFM（Install From Media）快照
- 域控内置的"系统状态备份"

后面第 11 章会讲每种方式的适用场景。
:::

### 2.1.2 事实二：数据分成四个命名上下文（Naming Context）

AD 数据库里不是一个"大表"，而是四个逻辑分区：

| 分区 | 内容 | 复制范围 |
|---|---|---|
| **Domain**（`DC=corp,DC=example,DC=com`） | 用户、组、计算机、OU、GPO 链接 | 本域的所有域控 |
| **Configuration**（`CN=Configuration,DC=...`） | 站点、子网、复制拓扑、服务配置 | 林内所有域控 |
| **Schema**（`CN=Schema,CN=Configuration,...`） | 所有对象类和属性的定义 | 林内所有域控 |
| **DomainDnsZones**（`DC=DomainDnsZones,DC=...`） | AD 集成的 DNS 区域（正向） | 本域所有域控（或按应用分区） |
| **ForestDnsZones**（`DC=ForestDnsZones,...`） | 林范围的 DNS 区域 | 林内所有域控 |

```powershell
# ═══ 列出所有命名上下文 ═══
Get-ADRootDSE | Select-Object namingContexts, configurationNamingContext, schemaNamingContext, defaultNamingContext, rootDomainNamingContext

# 输出示例：
# defaultNamingContext      : DC=corp,DC=example,DC=com
# schemaNamingContext       : CN=Schema,CN=Configuration,DC=corp,DC=example,DC=com
# configurationNamingContext: CN=Configuration,DC=corp,DC=example,DC=com
# rootDomainNamingContext   : DC=corp,DC=example,DC=com
# namingContexts            : {DC=corp,DC=example,DC=com, CN=Configuration,...,
#                              DC=DomainDnsZones,DC=corp,DC=example,DC=com,
#                              DC=ForestDnsZones,DC=corp,DC=example,DC=com}
```

**为什么这个区分重要**：

- 你在配置 NC 里加了一个站点，**整个林**的域控都会复制这个变化（哪怕对它们没有用）
- 你在 schema 里加了一个属性，**全林的数据库都会变**（而且不可逆）
- 你在 domain 分区里加了 10 万用户，**只有本域的域控**要复制

**所以"域小了复制快"这个说法是对的，因为 domain 分区小。**

### 2.1.3 事实三：全局编录（GC）只存"部分属性"

全局编录是域控上的一个特殊角色，它存放：

```
本域对象的全部属性
+
其他所有域对象的【部分属性】（Partial Attribute Set, PAS）
+
林范围的配置信息
```

哪些属性进 PAS？**通常是那些"查询时可能需要用到的、但不是经常变化的"属性**，比如：

```
sAMAccountName, userPrincipalName, mail, displayName,
telephoneNumber, department, manager, memberOf（部分）
```

```powershell
# ═══ 查看哪些属性在 PAS 里 ═══
$schemaNC = (Get-ADRootDSE).schemaNamingContext
Get-ADObject -SearchBase $schemaNC -LDAPFilter "(isMemberOfPartialAttributeSet=TRUE)" `
  -Properties lDAPDisplayName |
  Select-Object -ExpandProperty lDAPDisplayName | Sort-Object

# 大概有 200 多个属性（Schema 总共有 1200+ 属性）
```

::: warn GC 的"部分属性"是很多查询慢的根因
如果一个跨域查询用了一个不在 PAS 里的属性做筛选，GC 会说"我不认识这个属性"——**不会跨域去找**。

```powershell
# 这个查询在 GC 上执行时：
# 如果 department 在 PAS 里 → 返回全林结果
# 如果不在 → 只返回本域结果，其他域的对象被忽略

Get-ADUser -Filter "department -eq 'R&D'" -Server "dc01:3268"
```

典型现象："在总部查上海分公司的用户，只能查到一半。"原因往往是筛选属性不在 PAS 里。
:::

## 2.2 DN：目录对象的唯一地址

### 2.2.1 DN 的构成

```
CN=张三,OU=R&D,OU=Employees,OU=Users,DC=corp,DC=example,DC=com
 │        │      │           │        │           │
 │        │      │           │        └─ 域组件（Domain Component）
 │        │      │           └─ 组织单位
 │        │      └─ 组织单位
 │        └─ 组织单位
 └─ 通用名（Common Name）
```

**读法：从右到左，从大到小。** DN 的顺序不能变，它同时也是树结构。

```powershell
# ═══ 查一个用户的 DN ═══
Get-ADUser zhangsan | Select-Object -ExpandProperty DistinguishedName

# ═══ 用 DN 直接定位对象（最快的方式）═══
Get-ADObject -Identity "CN=张三,OU=R&D,OU=Employees,OU=Users,DC=corp,DC=example,DC=com"
```

### 2.2.2 五种 RDN 前缀

| 前缀（RDN） | 用于 | 例子 |
|---|---|---|
| `CN=` | 用户、组、计算机、打印机、OU | `CN=张三` |
| `OU=` | 组织单位 | `OU=R&D` |
| `DC=` | 域组件 | `DC=corp` |
| `CN=Users,CN=Builtin` | 内置容器 | — |
| `CN=ForeignSecurityPrincipals` | 外部安全主体（信任域的用户） | — |

### 2.2.3 DN 里那些特殊字符

DN 里如果有逗号、等号、加号、反斜杠、引号、尖括号、分号、井号，必须转义：

```powershell
# ═══ DN 转义规则 ═══
# 在 DN 的值中，以下字符需要转义（加反斜杠）：
#   ,  +  "  \  <  >  ;  #
# 以及在值的开头或结尾的空格

# 错误示例：用户名叫 "张三,张三"
# CN=张三,张三,OU=Users,DC=corp,DC=example,DC=com
# → 会被解析成 4 段，找不到对象

# 正确写法：
# CN=张三\,张三,OU=Users,DC=corp,DC=example,DC=com
```

在 PowerShell 里拼接 DN 时，一定要转义：

```powershell
# ═══ 安全的 DN 拼接函数 ═══
function ConvertTo-EscapedDN {
    param([string]$Name)
    # 转义 , + " \ < > ; = 和前后空格
    $escaped = $Name -replace '([,+"\\<>;=])', '\$1'
    $escaped = $escaped -replace '^(\s)', '\ $1' -replace '(\s)$', '$1\'
    return $escaped
}

# 用于新建对象
$ou = "OU=Users,DC=corp,DC=example,DC=com"
$dn = "CN=$(ConvertTo-EscapedDN '张三,张三'),$ou"
```

::: warn 不要在 DN 里用空格和特殊字符做名字
DN 是"基础设施地址"，会被硬编码在脚本、应用配置和 SSO 里。用中文已经足够麻烦，如果再带逗号、括号、空格，会遇到各种解析错误。

**规范**：
- 用户 `CN` 用中文全名（可接受，因为一般不含特殊字符）
- `sAMAccountName` 用英文（`zhangsan`），这是登录名
- OU / 组的 `Name` 用英文，`DisplayName` 用中文
- 绝对不要在 Name 里用 `,` `(` `)` 空格
:::

## 2.3 Schema：AD 的"表结构"

### 2.3.1 Schema 里有什么

```
Schema 定义：
  classSchema  → 对象类（user、group、computer、organizationalUnit ...）
  attributeSchema → 属性（cn、mail、telephoneNumber ...）

每个 classSchema 定义：
  mustContain   → 必须有的属性
  mayContain    → 可以有的属性
  possSuperiors → 可以放在哪些父对象下（比如 user 不能放在 group 下）
  subClassOf    → 继承自哪个类
```

```powershell
# ═══ 查看 user 类的定义 ═══
$schemaNC = (Get-ADRootDSE).schemaNamingContext
Get-ADObject -Identity "CN=User,$schemaNC" -Properties mustContain, mayContain, possSuperiors, subClassOf |
  Format-List Name, subClassOf, mustContain, possSuperiors

# mayContain 通常有 200+ 个属性
```

### 2.3.2 Schema 扩展：什么时候需要

| 需求 | 是否需要扩展 Schema |
|---|---|
| 增加"员工编号"字段 | ❌ 用 `extensionAttribute1–15` 或 `employeeID` |
| 增加"成本中心" | ❌ 用 `extensionAttribute` 或 `department` |
| 增加"多值标签" | ❌ 用 `extensionAttribute` + 多个值 |
| 需要新建一种对象类型（如"设备"） | ✅ 扩展 |
| 需要新的索引（按某属性快速查） | ✅ 扩展（给属性加 `searchFlags`） |
| 需要新属性进 GC | ✅ 扩展（`isMemberOfPartialAttributeSet`） |

**规则：能不用 extensionAttribute 之外的自定义属性，就别动 Schema。**

15 个 `extensionAttribute` 通常够用（如果有 Exchange，其中几个可能已被占用）：

```powershell
# ═══ 检查 extensionAttribute 的使用情况 ═══
Get-ADUser -Filter * -Properties extensionAttribute1,extensionAttribute2,extensionAttribute3 `
  -ResultSetSize 1000 |
  Where-Object { $_.extensionAttribute1 -or $_.extensionAttribute2 } |
  Select-Object Name, extensionAttribute1, extensionAttribute2 -First 5
```

### 2.3.3 Schema 扩展的危险

::: warn Schema 修改是不可逆的
`schemaUpdateAllowed` 在 AD 里**只有一次机会**：

```powershell
# 开启 Schema 可写（必须在 Schema Master 上做）
# 方法 1：注册表
#   HKLM\SYSTEM\CurrentControlSet\Services\NTDS\Parameters
#   Schema Update Allowed = 1 (DWORD)
# 方法 2：把这个键加入 "Schema Admins" 组的可写范围

# 修改后关闭
#   Schema Update Allowed = 0

# ⚠ 关键：一旦某个属性和对象类被加入 Schema，就【永远】不能删除
#    只能标记为 "deactivated"，但定义仍在数据库里
```

**所以**：
1. 扩展前必须在测试环境完整演练（包括 AD LDS 的模拟）
2. 必须先在测试环境验证对 Exchange、SCCM、SCOM 等"依赖 Schema"的产品没有副作用
3. 必须有 Schema Master 的系统状态备份
4. 一旦扩展，所有域控都要收到这个变化（全林复制），**升级期间不要做别的事**
:::

```powershell
# ═══ 安全的扩展流程 ═══
# 1. 确认 Schema Master 是谁
(Get-ADForest).SchemaMaster

# 2. 备份（在 Schema Master 上）
wbadmin start systemstatebackup -backuptarget:E: -quiet

# 3. 在测试林里先做一次
# 4. 生产环境：开启可写 → 导入 LDIF → 关闭可写
ldifde -i -f new-attributes.ldf -v -j C:\logs

# 5. 验证所有域控都复制到了
repadmin /showrepl /csv | ConvertFrom-Csv |
  Where-Object { $_.'Naming Context' -like '*Schema*' -and $_.'Number of Failures' -gt 0 }
```

## 2.4 属性：每个对象 200 个字段

### 2.4.1 关键属性速查

| 属性 | 含义 | 什么时候用 |
|---|---|---|
| `sAMAccountName` | 登录名（Windows 2000 前的格式） | 登录、应用认证、**永远不要改** |
| `userPrincipalName` | UPN，形如 `zhangsan@example.com` | 现代登录、Office 365 同步 |
| `distinguishedName` | DN | 定位对象 |
| `objectGUID` | 全局唯一 ID（不可变） | **外部系统引用用户时应该用这个** |
| `objectSid` | 安全标识符 | 权限控制 |
| `displayName` | 显示名 | 界面展示 |
| `mail` | 邮件地址 | Exchange、邮件通知 |
| `memberOf` | 所属组（**计算属性，只读**） | 查权限 |
| `member` | 组成员（在组对象上） | 改组 |
| `userAccountControl` | 账户标志位 | 启用/禁用、密码永不过期等 |
| `pwdLastSet` | 密码最后设置时间 | 密码过期策略 |
| `lastLogonTimestamp` | 最后登录时间（**复制**） | 清理不活跃账号 |
| `lastLogon` | 最后登录时间（**不复制**） | 精确判断，需逐台域控查 |
| `whenCreated` / `whenChanged` | 创建/修改时间 | 审计 |
| `servicePrincipalName` | SPN | **Kerberos 认证必需** |
| `extensionAttribute1–15` | 自定义扩展 | 业务字段 |

```powershell
# ═══ 查看一个用户的所有属性 ═══
Get-ADUser zhangsan -Properties * | Format-List *

# ═══ 只看常用的几个 ═══
Get-ADUser zhangsan -Properties sAMAccountName, userPrincipalName, mail,
  displayName, pwdLastSet, lastLogonTimestamp, whenCreated, memberOf |
  Select-Object * | Format-List
```

### 2.4.2 `lastLogon` vs `lastLogonTimestamp`：清理账号时最容易错的地方

```
lastLogon
  · 只在用户登录的那台域控上更新
  · 【不复制】到其他域控
  · 精确到秒，但必须逐台查询取最大值

lastLogonTimestamp
  · 会复制到所有域控
  · 【有延迟】默认 9–14 天更新一次（AD 的"复制抖动"设计）
  · 适合"清理 90 天未登录账号"这种粗粒度判断
```

::: warn 用 `lastLogonTimestamp` 清理账号，一定要留余量
因为它最长大致两周才更新一次，如果你按"90 天未登录就禁用"，实际可能是 76 天未登录的账号被误禁用。

**安全做法**：用 120 天阈值（至少留 30 天余量），或者用 `lastLogon` 逐台查精确值。

```powershell
# ═══ 精确判断：逐台域控查 lastLogon，取最大值 ═══
$dcs = (Get-ADDomainController -Filter *).Name
$result = @{}
foreach ($dc in $dcs) {
    Get-ADUser -Filter * -Properties lastLogon -Server $dc -ResultSetSize 5000 |
      ForEach-Object {
        $t = if ($_.lastLogon) { [DateTime]::FromFileTime($_.lastLogon) } else { $null }
        if ($t -and (-not $result[$_.SamAccountName] -or $t -gt $result[$_.SamAccountName])) {
            $result[$_.SamAccountName] = $t
        }
      }
}
$result.GetEnumerator() |
  Where-Object { $_.Value -lt (Get-Date).AddDays(-120) -or $null -eq $_.Value } |
  Sort-Object Value |
  Export-Csv C:\temp\inactive-users.csv -NoTypeInformation -Encoding UTF8
```
:::

### 2.4.3 索引：查询性能的关键

AD 对常用属性建了索引，但**自定义属性默认没有索引**。这在数据量大时会致命：

```powershell
# ═══ 查一个未索引的属性（会全表扫）═══
Measure-Command {
  Get-ADUser -Filter "extensionAttribute5 -eq 'value'" -ResultSetSize 100
}
# 10 万用户的域上：可能 30 秒以上

# ═══ 查一个已索引的属性（走索引）═══
Measure-Command {
  Get-ADUser -Filter "mail -eq 'zhangsan@example.com'"
}
# 通常 < 100 ms
```

```powershell
# ═══ 查看某个属性是否已索引 ═══
$schemaNC = (Get-ADRootDSE).schemaNamingContext
Get-ADObject -Identity "CN=extensionAttribute5,$schemaNC" -Properties searchFlags |
  Select-Object Name, searchFlags

# searchFlags 位含义：
#   1   → 索引（INDEXED）
#   2   → 加进容器索引
#   4   → 加入 ANR（Ambiguous Name Resolution）
#   8   → 保留
#   16  → 属性在 GC 中被复制（isMemberOfPartialAttributeSet 的底层标志）
#   128 → 值在墓碑中保留
```

```powershell
# ═══ 给属性加索引（需要 Schema 可写权限，全林复制）═══
# 危险操作，但比加新属性安全
Set-ADObject -Identity "CN=extensionAttribute5,CN=Schema,CN=Configuration,DC=corp,DC=example,DC=com" `
  -Replace @{searchFlags=1}

# 索引会在所有域控上重建，期间 CPU 和 IO 会上升
# 建议在低峰期做，并监控 NTDS 的 "LDAP Searches/sec"
```

## 2.5 LDAP 查询：AD 的"SQL"

### 2.5.1 三种过滤语法

```
PowerShell -Filter（推荐，速度快）
  Get-ADUser -Filter "department -eq 'R&D' -and enabled -eq \$true"

PowerShell -LDAPFilter（原生 LDAP，最灵活）
  Get-ADUser -LDAPFilter "(&(department=R&D)(!userAccountControl:1.2.840.113556.1.4.803:=2))"

-LDAPFilter 的位运算（查"已禁用"）
  userAccountControl:1.2.840.113556.1.4.803:=2
```

**为什么推荐 `-Filter`**：它会走 AD 的优化路径，比 `-LDAPFilter` 快（尤其配合 `-Properties` 时）。但有些复杂条件只能用 LDAP 语法。

### 2.5.2 常用查询模板

```powershell
# ═══ 1. 已禁用的用户 ═══
Get-ADUser -Filter 'Enabled -eq $false' -Properties LastLogonDate |
  Select-Object Name, SamAccountName, LastLogonDate |
  Sort-Object LastLogonDate

# ═══ 2. 密码永不过期的用户（安全隐患）═══
Get-ADUser -Filter 'PasswordNeverExpires -eq $true' -Properties PasswordNeverExpires |
  Select-Object Name, SamAccountName

# ═══ 3. 超过 X 天没改密码的 ═══
$days = 365
Get-ADUser -Filter * -Properties PasswordLastSet |
  Where-Object { $_.PasswordLastSet -lt (Get-Date).AddDays(-$days) -and $_.PasswordLastSet } |
  Select-Object Name, SamAccountName, PasswordLastSet

# ═══ 4. 空密码或可逆加密（严重风险）═══
Get-ADUser -Filter 'userAccountControl -band 32' -Properties userAccountControl

# ═══ 5. 谁有 Domain Admin 权限（含嵌套组）═══
Get-ADGroupMember -Identity "Domain Admins" -Recursive |
  Select-Object Name, SamAccountName, objectClass, distinguishedName

# ═══ 6. 查找长期不活跃的计算机（90 天）═══
Get-ADComputer -Filter 'LastLogonDate -lt $((Get-Date).AddDays(-90))' `
  -Properties LastLogonDate, OperatingSystem |
  Select-Object Name, OperatingSystem, LastLogonDate |
  Sort-Object LastLogonDate

# ═══ 7. 查找重复的 sAMAccountName（跨域/迁移后常见）═══
Get-ADUser -Filter * -Properties sAMAccountName |
  Group-Object sAMAccountName | Where-Object Count -gt 1

# ═══ 8. 查找没有 manager 的用户（HR 数据同步问题）═══
Get-ADUser -Filter 'manager -notlike "*"' -Properties manager |
  Select-Object Name, department
```

### 2.5.3 分页：查大量结果的必修课

AD 对单次查询返回的结果数有限制（默认 1000 条，`MaxPageSize`）。

```powershell
# ═══ 问题：只返回 1000 条 ═══
(Get-ADUser -Filter *).Count
# 1000  ← 明明有 8000 个用户

# ═══ 解决 1：-ResultSetSize $null（PowerShell 自动分页）═══
(Get-ADUser -Filter * -ResultSetSize $null).Count
# 8000

# ═══ 解决 2：用 -Properties 一次只取需要的属性（更快）═══
Get-ADUser -Filter * -ResultSetSize $null `
  -Properties mail, department, LastLogonDate |
  Select-Object Name, mail, department, LastLogonDate |
  Export-Csv C:\temp\users.csv -NoTypeInformation -Encoding UTF8

# ═══ 解决 3：直接和 LDAP 层打交道，自己控分页 ═══
$searcher = New-Object System.DirectoryServices.DirectorySearcher
$searcher.SearchRoot = New-Object System.DirectoryServices.DirectoryEntry("LDAP://DC=corp,DC=example,DC=com")
$searcher.PageSize = 500          # 每页 500 条
$searcher.Filter = "(objectClass=user)"
$searcher.PropertiesToLoad.AddRange(@("sAMAccountName","mail","lastLogonTimestamp")) |
  Out-Null

# 分页遍历
$count = 0
$results = $searcher.FindAll()
foreach ($r in $results) { $count++ }
Write-Host "Total: $count"
```

::: warn `-ResultSetSize $null` 不是万能药
它在**本地**把结果全部拉回来，如果对象有 10 万个，PowerShell 会占用大量内存（每个 ADUser 对象约 10 KB，加起来 1 GB）。

正确做法：
- 数据量 < 5 万：`-ResultSetSize $null` 可以
- 数据量 > 5 万：用 `DirectorySearcher` 分页，边取边处理
- 更好的做法：**在服务端做筛选**，不要全量拉回来在 PowerShell 里 `Where-Object`
:::

## 2.6 多值属性与字节属性

### 2.6.1 多值属性

```powershell
# ═══ 多值属性的读写 ═══
# proxyAddresses 是一个多值属性
Get-ADUser zhangsan -Properties proxyAddresses |
  Select-Object -ExpandProperty proxyAddresses

# 输出：
# SMTP:zhangsan@example.com
# smtp:zhangsan@corp.example.com
# （大写 SMTP 是主地址，小写是别名）

# ═══ 追加一个值（不是覆盖）═══
Set-ADUser zhangsan -Add @{proxyAddresses="smtp:z.san@example.com"}

# ═══ 删除一个值 ═══
Set-ADUser zhangsan -Remove @{proxyAddresses="smtp:z.san@example.com"}

# ═══ 清空所有值 ═══
Set-ADUser zhangsan -Clear proxyAddresses
```

### 2.6.2 字节属性（如 `thumbnailPhoto`、`objectSid`）

```powershell
# ═══ 读写字节属性 ═══
# 上传头像
$photo = [System.IO.File]::ReadAllBytes("C:\temp\avatar.jpg")
Set-ADUser zhangsan -Replace @{thumbnailPhoto=$photo}

# 导出头像
$u = Get-ADUser zhangsan -Properties thumbnailPhoto
if ($u.thumbnailPhoto) {
  [System.IO.File]::WriteAllBytes("C:\temp\out.jpg", $u.thumbnailPhoto)
}

# ═══ objectSid 的转换 ═══
$u = Get-ADUser zhangsan -Properties objectSid
$u.objectSid.Value            # 原始字节数组
$u.SID                        # SID 字符串（PowerShell 5.1+ 有）
```

## 2.7 一个真实的性能问题

### 2.7.1 现象

某公司的"员工通讯录"应用，查询"所有研发部员工的姓名和电话"，响应时间从 200ms 涨到 **45 秒**。

### 2.7.2 排查

```powershell
# ═══ 1. 复现查询 ═══
Measure-Command {
  Get-ADUser -Filter "department -eq 'R&D'" -Properties telephoneNumber |
    Select-Object Name, telephoneNumber
}
# TotalSeconds: 44.8

# ═══ 2. 看 AD 服务端的耗时（在域控上）═══
# 性能监视器 → NTDS → LDAP Searches/sec, LDAP Search Time
# 发现：LDAP Search Time 飙升到 40 秒+

# ═══ 3. 确认 department 是否索引 ═══
$schemaNC = (Get-ADRootDSE).schemaNamingContext
Get-ADObject "CN=department,$schemaNC" -Properties searchFlags |
  Select-Object Name, searchFlags
# searchFlags: 1  ← 已索引！

# ═══ 4. 那问题在哪？看返回的对象数量 ═══
(Get-ADUser -Filter "department -eq 'R&D'" -ResultSetSize $null).Count
# 4200 个用户
```

### 2.7.3 根因与修复

```
根因：不是 AD 慢，是管道慢。
  4200 个对象 × 每个对象拉回 40+ 个默认属性
  → PowerShell 序列化开销巨大
  → 应用用一个老旧的 System.DirectoryServices 查询，没设 PageSize
    也没限制返回属性

修复：
1. 应用侧：只请求需要的 3 个属性（Name, telephoneNumber, mail）
2. 应用侧：用 DirectorySearcher.PropertiesToLoad 显式指定
3. 应用侧：对结果做缓存（通讯录变化不频繁，缓存 5 分钟）
```

```csharp
// ═══ 应用侧的正确写法（C#）═══
using (var searcher = new DirectorySearcher(entry))
{
    searcher.Filter = "(&(objectClass=user)(department=R&D))";
    searcher.PropertiesToLoad.AddRange(new[] {
        "displayName", "telephoneNumber", "mail"
    });
    searcher.PageSize = 500;
    searcher.SizeLimit = 0;

    using (var results = searcher.FindAll())
    {
        foreach (SearchResult r in results) { /* ... */ }
    }
}
// 同样的查询：45 秒 → 2.3 秒
```

::: tip 一句话记住
**AD 查询慢，八成不是 AD 慢，是"拉回来的东西太多"**。永远显式指定 `-Properties` / `PropertiesToLoad`，永远不要用 `-Properties *` 做列表查询。
:::

## 2.8 本章小结

四条要带走：

1. **AD 数据库分成四个命名上下文**。Schema 和 Configuration 是全林复制，Domain 是域内复制。理解这个决定了"为什么建域能减小复制范围"。
2. **GC 只存部分属性**。跨域查询如果用到不在 PAS 里的属性，结果会静默缺失——这是"查不全"的常见原因。
3. **`lastLogon` 不复制、`lastLogonTimestamp` 有延迟**。清理账号要用前者取精确值，或给后者留足余量。
4. **查询慢通常是取值太多**。显式指定属性、分页、必要时加索引。

下一章进入 AD 最核心也最难的机制：**Kerberos**。为什么"票据"会过期、SPN 配错了会报什么错、约束委派到底安不安全。
