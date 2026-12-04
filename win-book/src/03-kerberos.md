<!-- part: 二、认证与定位 -->
# 第 3 章　Kerberos：票据、SPN、约束委派与三个经典报错

> Kerberos 是 AD 认证的全部基础。它不复杂，但它把"复杂"藏在了三个地方：票据的时效、SPN 的唯一性、时间的严格性。这一章拆开这三个地方，以及运维每天会遇到的三个报错。

## 3.1 为什么不是"用户名+密码"

用户输入密码，服务器怎么验证？最简单的方式是：服务器也存一份密码（或哈希），比对。

这个方案在单机上没问题，在域环境下有两个致命缺陷：

```
缺陷 1：每个服务都要存用户的密码哈希
  → 用户改了密码，所有服务都要同步
  → 任何一个服务被拖库，用户密码就泄露了（因为它存了可验证的凭据）

缺陷 2：每次访问都要传密码
  → 内网上几十个服务，每次访问都传一次密码
  → 任何一个环节被抓包，密码就泄露
```

Kerberos 的解法：**用户只和 KDC 认证一次，之后拿"票据"访问其他服务**。票据是加密的、有时效的、只对特定服务有效。

```
用户 ──① 认证──→ KDC（域控）
用户 ←─② TGT ─── KDC
用户 ──③ 请求票据（用 TGT）──→ KDC
用户 ←─④ 服务票据 ─── KDC
用户 ──⑤ 访问（用服务票据）──→ 文件服务器
                   文件服务器用自己的密钥解密票据，验证身份
                   （文件服务器不需要联系 KDC，也不需要知道用户密码）
```

::: tip 一句话记住
Kerberos 的核心是"**用一次认证换一张有时效的通行证**"。通行证只能进指定的门（服务票据），而且过期就作废（默认 10 小时）。
:::

## 3.2 三项凭证、三个时间

### 3.2.1 三个东西

| 名词 | 全称 | 是什么 | 存哪 |
|---|---|---|---|
| **TGT** | Ticket Granting Ticket | 证明"你已认证"的票据 | 内存（LSASS 进程） |
| **Service Ticket** | 服务票据（TGS） | 证明"你可以访问某服务"的票据 | 内存 |
| **Session Key** | 会话密钥 | 你和某服务之间的加密密钥 | 内存 |

```powershell
# ═══ 查看当前会话里的票据 ═══
klist

# 输出示例：
# 当前登录 ID 是 0:0x1a2b3c
#
# 缓存的票据: (0)
#
# #0>     客户端: zhangsan @ CORP.EXAMPLE.COM
#         服务器: krbtgt/CORP.EXAMPLE.COM @ CORP.EXAMPLE.COM
#         Kerberos 票证加密类型: AES-256-CTS-HMAC-SHA1-96
#         票证标志 0x40e10000 -> forwardable forwarded renewable pre_authent name_canonicalize
#         开始时间: 12/3/2026 8:31:02 (本地)
#         结束时间: 12/3/2026 18:31:02 (本地)
#         续订时间: 12/10/2026 8:31:02 (本地)
#         会话密钥类型: AES-256-CTS-HMAC-SHA1-96
#
# #1>     客户端: zhangsan @ CORP.EXAMPLE.COM
#         服务器: cifs/fs01.corp.example.com @ CORP.EXAMPLE.COM
#         ...

# ═══ 清除所有票据（排障常用）═══
klist purge

# ═══ 只看 TGT ═══
klist tgt
```

### 3.2.2 三个时间

```
开始时间  ──────────────────────────  结束时间（默认 +10 小时）
              ↑                              ↑
         登录成功                      票据作废，必须重新认证
                                       
                    ↑ 续订时间（默认 +7 天）
              在这之前，可以"续订"而不需要重新输入密码
```

```powershell
# ═══ 查看/修改票据生命周期 ═══
# 组策略：计算机配置 → Windows 设置 → 安全设置 → 账户策略 → Kerberos 策略
#   "用户票证最长生存时间"     默认 10 小时
#   "用户票证续订最长生存时间"  默认 7 天
#   "服务票证最长生存时间"     默认 10 小时

# 用命令行查看当前域的策略
Get-ADDomain | Select-Object -ExpandProperty DistinguishedName
# 然后看默认域策略里的 Kerberos Policy

# 或者直接读注册表（在域控上）
Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\Kdc" |
  Select-Object "MaxTicketAge", "MaxRenewAge", "MaxServiceAge", "MaxClockSkew"
# MaxTicketAge   : 10    （小时）
# MaxRenewAge    : 7     （天）
# MaxServiceAge  : 600   （分钟）
# MaxClockSkew   : 5     （分钟）← 这个是时间偏差容忍度
```

::: warn 票据过期会引发"看起来像多个系统同时坏"的现象
一个真实的场景：早上 8:30 登录，下午 18:30 票据过期。如果这台机器一直没锁屏、用户也没重新认证，那么 18:30 之后所有 Kerberos 认证的服务都会失败。

用户看到的是：
- 共享盘打不开
- 内部网站要求重新登录
- 打印队列消失
- 数据库连接报错

**但实际上只有一个原因**：票据过期了。解法是 `klist purge` 然后重新认证（或锁屏再登录）。
:::

### 3.2.3 票据的类型加密等级

```powershell
# ═══ 查看域支持的加密类型 ═══
Get-ADDomain | Select-Object -ExpandProperty DistinguishedName
# msDS-SupportedEncryptionTypes 属性

# 查看某个账户支持的加密类型
Get-ADUser zhangsan -Properties msDS-SupportedEncryptionTypes |
  Select-Object Name, msDS-SupportedEncryptionTypes

# 值的位含义：
#   0x1  DES-CBC-CRC
#   0x2  DES-CBC-MD5
#   0x4  RC4-HMAC
#   0x8  AES128-CTS-HMAC-SHA1-96
#   0x10 AES256-CTS-HMAC-SHA1-96
#   0x18 = AES128 + AES256（推荐）
```

::: warn DES 和 RC4 必须禁用
`msDS-SupportedEncryptionTypes = 0` 表示"用默认"，在老系统上可能会协商到 RC4（甚至 DES）。这已经是严重的漏洞。

**标准做法**：
1. 在域控上禁用 RC4 和 DES（注册表 `SupportedEncryptionTypes`）
2. 对每个服务账号，显式设置 `msDS-SupportedEncryptionTypes = 24`（AES128 + AES256）
3. 先排查有没有只支持 RC4 的老系统（老版本 NAS、老 JDK、老打印机）

```powershell
# 找出所有 msDS-SupportedEncryptionTypes 为 0 或含 RC4 的账户
Get-ADUser -Filter {ServicePrincipalName -like "*"} -Properties msDS-SupportedEncryptionTypes, ServicePrincipalName |
  Select-Object Name, msDS-SupportedEncryptionTypes, ServicePrincipalName |
  Where-Object { $_.msDS-SupportedEncryptionTypes -eq 0 -or ($_.msDS-SupportedEncryptionTypes -band 4) }
```
:::

## 3.3 SPN：Kerberos 的"服务地址簿"

### 3.3.1 SPN 是什么

SPN（Service Principal Name）是"某个服务在某个主机上"的唯一标识：

```
格式：<service-class>/<host>:<port>/<service-name>
例：
  HTTP/web01.corp.example.com
  HTTP/web01
  MSSQLSvc/sql01.corp.example.com:1433
  MSSQLSvc/sql01.corp.example.com:1433:PRODINSTANCE
  CIFS/fs01.corp.example.com
  ldap/DC01.corp.example.com
  HOST/web01.corp.example.com        ← 每台机器默认都有
  RestrictedKrbHost/web01            ← 每台机器默认都有
```

```powershell
# ═══ 查某个账户的 SPN ═══
Get-ADUser -Filter {ServicePrincipalName -like "*"} -Properties ServicePrincipalName |
  Select-Object Name, ServicePrincipalName

Get-ADComputer web01 -Properties ServicePrincipalName |
  Select-Object Name, ServicePrincipalName

# ═══ 全林搜索某个 SPN（用 GC，快） ═══
Get-ADObject -Filter {ServicePrincipalName -eq "HTTP/web01.corp.example.com"} `
  -Properties ServicePrincipalName -Server "gc01:3268"
```

### 3.3.2 SPN 的唯一性是硬约束

**同一个 SPN 在林内只能属于一个账户。** 如果重复：

```
事件 ID 11（KDC）：There are multiple accounts with name 
  HTTP/web01.corp.example.com of type DS_SERVICE_PRINCIPAL_NAME.
```

结果：**Kerberos 认证直接失败，客户端静默降级到 NTLM**（如果策略允许的话）。

```powershell
# ═══ 找出重复的 SPN（最常见的 SPN 问题）═══
$all = Get-ADObject -Filter {ServicePrincipalName -ne "$null"} `
  -Properties ServicePrincipalName -Server "gc01:3268"

$spnMap = @{}
foreach ($o in $all) {
    foreach ($spn in $o.ServicePrincipalName) {
        if (-not $spnMap[$spn]) { $spnMap[$spn] = @() }
        $spnMap[$spn] += [pscustomobject]@{
            Account = $o.Name
            DN      = $o.DistinguishedName
            Class   = $o.ObjectClass
        }
    }
}

$spnMap.GetEnumerator() |
  Where-Object { $_.Value.Count -gt 1 } |
  ForEach-Object {
    [pscustomobject]@{
        SPN      = $_.Key
        Count    = $_.Value.Count
        Accounts = ($_.Value.Account -join ' | ')
    }
  } | Sort-Object SPN | Format-Table -AutoSize
```

### 3.3.3 三种典型的 SPN 错误

**错误一：用了短名而不是 FQDN**

```
❌ HTTP/web01
✅ HTTP/web01.corp.example.com

现象：用 FQDN 访问正常，用短名访问走 NTLM
原因：客户端用"你访问时输入的地址"去查 SPN
```

**错误二：端口写错或漏写**

```
MSSQL 的 SPN 必须带实例名（命名实例）：
❌ MSSQLSvc/sql01.corp.example.com
✅ MSSQLSvc/sql01.corp.example.com:PRODINSTANCE
✅ MSSQLSvc/sql01.corp.example.com:1433（默认实例）

现象：SSMS 能连，但应用的 Windows 认证失败
```

**错误三：注册在了错误的账户上**

```
场景：Web 应用池跑在 "svc_web" 账户下
     SPN 却注册在了机器账户 "WEB01$" 上
现象：应用日志报 "目标主体名称不正确"
```

```powershell
# ═══ 注册 SPN 到指定账户 ═══
# 需要该账户的"写入 servicePrincipalName"权限（域管理员或有委派）

# 方式 1：setspn（内置工具）
setspn -S HTTP/web01.corp.example.com corp\svc_web
# -S 会先检查唯一性（推荐），-A 是直接添加（不检查）

# 方式 2：PowerShell
Set-ADUser svc_web -Add @{ServicePrincipalName="HTTP/web01.corp.example.com"}

# ═══ 删除 SPN ═══
setspn -D HTTP/web01.corp.example.com corp\svc_web
Set-ADUser svc_web -Remove @{ServicePrincipalName="HTTP/web01.corp.example.com"}

# ═══ 查某台机器上应该有哪些 SPN（用 HOST 反查）═══
setspn -L web01
```

### 3.3.4 SPN 与委派的关系

SPN 不只是"认证地址"，它还是**委派的授权单位**：

```
约束委派（Constrained Delegation）的配置项是：
  "允许此账户委派到以下服务"
  → 具体填的就是 SPN

所以如果你的应用要"用用户身份访问后端 SQL"，
你需要：
  1. 后端 SQL 的 SPN 已正确注册
  2. 前端服务账户被授权"委派到 MSSQLSvc/sql01:1433"
```

## 3.4 三个经典报错

### 3.4.1 报错一：`KRB_AP_ERR_SKEW` — 时间不同步

```
事件 ID 4（KDC）或客户端错误：
  The Kerberos client received a KRB_AP_ERR_SKEW error 
  from the server. This indicates that the clock on the client 
  is skewed too far out of sync with the server's clock.
```

**原因**：客户端和 KDC 的时间差超过 `MaxClockSkew`（默认 5 分钟）。

```powershell
# ═══ 排查 ═══
# 1. 看本机时间源和偏差
w32tm /query /status
w32tm /query /configuration | Select-String "Type|NtpServer"
w32tm /stripchart /computer:DC01 /samples:5 /dataonly

# 2. 看本机是否被设为"独立时间源"（错误配置）
Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\Parameters" |
  Select-Object Type, NtpServer

# 3. 强制重新同步
w32tm /resync /force
Restart-Service w32time
```

**修复**：确保时间层级正确

```
外部 NTP（pool.ntp.org 或内网授时）
  ↓
PDC 模拟器（唯一应该配成 Type=NTP 的机器）
  ↓
其他域控（Type=NT5DS，从域层级同步）
  ↓
成员服务器（Type=NT5DS）
  ↓
客户端（Type=NT5DS）
```

```powershell
# ═══ 正确的配置（在 PDC 模拟器上）═══
w32tm /config /manualpeerlist:"ntp1.example.com,0x8 ntp2.example.com,0x8" `
  /syncfromflags:manual /reliable:yes /update
Restart-Service w32time
w32tm /resync

# ═══ 其他域控和成员机（默认就是 NT5DS，不用改）═══
w32tm /config /syncfromflags:domhier /reliable:no /update
Restart-Service w32time
```

::: warn 别在虚拟机里让所有机器各自连公网 NTP
这是最常见的错误。所有虚拟机都配 `pool.ntp.org`，结果：
- 每台机器的偏差各不相同（因为连的是不同服务器）
- 域控 A 和域控 B 之间可能差几十秒
- Kerberos 随机失败，看起来像"网络抖动"

**正确做法**：只有 PDC 模拟器连外部 NTP，其他全部 `NT5DS`。
:::

### 3.4.2 报错二：`KRB_AP_ERR_MODIFIED` — 密钥不匹配

```
The Kerberos client received a KRB_AP_ERR_MODIFIED error from 
the server <server>. This indicates that the password used to 
encrypt the kerberos service ticket is different than the one on 
the targeted server.
```

**原因**：服务端解密票据用的密码，和 KDC 加密票据时用的密钥不一致。

**三个典型成因**：

```
成因 1：SPN 注册到了错误的账户
  → 客户端找 KDC 要 HTTP/web01 的票据
  → KDC 说"这个 SPN 属于账户 X"，用 X 的密钥加密
  → 服务实际跑在账户 Y 下，用 Y 的密钥解密 → 失败

成因 2：机器账户密码不同步
  → 计算机账户的密码默认每 30 天自动轮换
  → 如果机器长时间离线，或有人还原了快照
  → 本地存储的机器密码和 AD 里的不一致

成因 3：服务账号密码被改了但服务没重启
  → 服务进程仍在用旧密码解密
```

```powershell
# ═══ 排查 ═══
# 1. 确认 SPN 属于哪个账户
setspn -Q HTTP/web01.corp.example.com
# 输出：CN=svc_web,OU=ServiceAccounts,DC=corp,DC=example,DC=com

# 2. 确认服务实际运行在哪个账户
Get-CimInstance Win32_Service -Filter "Name='W3SVC'" |
  Select-Object Name, StartName

# 3. 如果两个不一致 → SPN 注册错了
# 4. 如果一致 → 查机器账户密码同步
Test-ComputerSecureChannel -Verbose
# 输出 False 表示通道断了

# 修复机器账户密码
Test-ComputerSecureChannel -Repair -Credential (Get-Credential)
# 或者退域重加（粗暴但有效）
Reset-ComputerMachinePassword -Server DC01 -Credential (Get-Credential)
```

### 3.4.3 报错三：`找不到 SPN / 无法找到 KDC`

```
客户端错误：
  The server <server> could not be reached, or the SPN was not found.
  
或：
  Kerberos authentication failed: Cannot find KDC for realm "CORP.EXAMPLE.COM"
```

**原因分两种**：

**情况 A：SPN 不存在（服务没注册）**

```powershell
# 验证
setspn -Q HTTP/app01.corp.example.com
# 如果返回 "No such SPN found" → 确实没注册
```

**情况 B：客户端找不到 KDC（DNS 或网络问题）**

```powershell
# ═══ 验证 DNS 的 SRV 记录 ═══
nslookup -type=SRV _kerberos._tcp.dc._msdcs.corp.example.com

# 应该返回所有域控的 88 端口

# ═══ 验证客户端选到了哪个域控 ═══
nltest /dsgetdc:corp.example.com /force
# 输出：
#            DC: \\DC01.corp.example.com
#       Address: \\10.10.1.10
#      Dom Guid: ...
#      Dom Name: CORP
#    Forest Name: corp.example.com
#   Dc Site Name: Beijing-HQ
# Our Site Name: Beijing-HQ
#         Flags: PDC GC DS LDAP KDC TIMESERV WRITABLE DNS_FOREST CLOSE_SITE

# ═══ 列出所有可用的域控 ═══
nltest /dclist:corp.example.com
```

::: tip 一句话记住
Kerberos 的三个报错对应三根支柱：**SKEW = 时间，MODIFIED = 密钥/SPN，找不到 KDC = DNS**。看到报错先对号入座，比乱查快得多。
:::

## 3.5 委派：让服务"以用户身份"访问后端

### 3.5.1 三种委派

```
场景：用户访问 Web 应用，Web 应用需要以"这个用户"的身份访问后端 SQL
（而不是以"Web 应用自己的身份"）

这就是"双跳"（double hop）问题。
```

| 类型 | 安全性 | 配置难度 | 适用 |
|---|---|---|---|
| **不允许委派**（默认） | 最高 | — | 单跳场景 |
| **非约束委派**（Unconstrained） | ❌ **极危险** | 低 | 不该用 |
| **约束委派**（Constrained） | ✅ 好 | 中 | 推荐 |
| **基于资源的约束委派**（RBCD） | ✅ 最好 | 中 | 推荐（跨域/跨林） |

::: warn 非约束委派 = 域管理员权限
配置了非约束委派的服务账户，**只要任何用户（包括域管理员）访问过它，它就能拿到这个用户的完整 TGT**，然后用这个 TGT 冒充该用户访问任何服务。

这是经典的攻击路径（Printer Bug + Unconstrained Delegation）。检查并清除：

```powershell
# ═══ 找出所有非约束委派的对象 ═══
Get-ADObject -Filter {userAccountControl -band 524288} `
  -Properties userAccountControl, ServicePrincipalName |
  Select-Object Name, DistinguishedName, ServicePrincipalName

# 或者用 LDAP 过滤（更准确）
Get-ADObject -LDAPFilter "(userAccountControl:1.2.840.113556.1.4.803:=524288)" `
  -Properties userAccountControl |
  Select-Object Name, ObjectClass, DistinguishedName
```
:::

### 3.5.2 配置约束委派

```powershell
# ═══ 场景 ═══
# Web 应用运行在 svc_web 账户下
# 需要以用户身份访问 sql01 的默认实例

# 1. 确认目标服务的 SPN 存在
setspn -L sql01
# 应该有：MSSQLSvc/sql01.corp.example.com:1433

# 2. 配置约束委派（使用"仅 Kerberos"协议转换）
Set-ADUser svc_web -TrustedForDelegation $false      # 先关掉非约束
Set-ADObject "CN=svc_web,OU=ServiceAccounts,DC=corp,DC=example,DC=com" `
  -Add @{'msDS-AllowedToDelegateTo'=@(
    'MSSQLSvc/sql01.corp.example.com:1433'
  )}

# 3. 如果要"协议转换"（允许委派给非 Kerberos 服务，如匿名 LDAP）
#    需要额外加 TRUSTED_TO_AUTH_FOR_DELEGATION 标志
Set-ADAccountControl svc_web -TrustedToAuthForDelegation $true

# 4. 验证
Get-ADUser svc_web -Properties msDS-AllowedToDelegateTo, TrustedToAuthForDelegation |
  Select-Object Name, TrustedToAuthForDelegation, msDS-AllowedToDelegateTo
```

### 3.5.3 配置基于资源的约束委派（RBCD）

RBCD 的逻辑反过来：**由被访问的资源（后端服务）决定"谁可以委派到我"**。

```powershell
# ═══ 在 sql01 的计算机账户上配置 ═══
# 允许 svc_web 委派到 sql01

# 1. 拿到 svc_web 的 SID
$svcSid = (Get-ADUser svc_web).SID

# 2. 在 sql01 账户上设置
$sql01 = Get-ADComputer sql01 -Properties msDS-AllowedToActOnBehalfOfOtherIdentity
$acl = New-Object System.DirectoryServices.ActiveDirectoryAccessRule(
    $svcSid,
    "GenericAll",
    "Allow",
    [Guid]"00000000-0000-0000-0000-000000000000"
)

# 用 SDDL 方式更简单（推荐）
$sddl = "O:BAD:(A;;GA;;;$svcSid)"
Set-ADComputer sql01 -PrincipalsAllowedToDelegateToAccount (Get-ADUser svc_web)

# 3. 验证
Get-ADComputer sql01 -Properties PrincipalsAllowedToDelegateToAccount |
  Select-Object Name, PrincipalsAllowedToDelegateToAccount
```

**RBCD 的优势**：
- 不需要域管理员权限（目标资源的管理员就能配）
- 跨域/跨林也能用（约束委派跨林很麻烦）
- 权限边界更清晰（谁拥有资源谁决定）

::: warn RBCD 也有攻击面
如果你能修改某个计算机对象的 `msDS-AllowedToActOnBehalfOfOtherIdentity`，你就能让任意账户委派到它。

所以：**谁能改计算机对象，谁就能拿下那台机器**。这个属性要纳入权限审计。
:::

## 3.6 Kerberos 排障决策树

```
认证失败
│
├─ 1. 是哪些客户端？ （全部 / 部分 / 单个）
│     ├─ 全部 → 查域控（3.4.3）+ DNS（第 4 章）+ 时间（3.4.1）
│     ├─ 部分 → 查站点/DNS 配置，可能选到了不可达的域控
│     └─ 单个 → 查这台机器的：时间、安全通道、票据（klist）
│
├─ 2. 报什么错？
│     ├─ KRB_AP_ERR_SKEW → 时间偏差 > 5 分钟
│     │   w32tm /query /status; w32tm /resync /force
│     ├─ KRB_AP_ERR_MODIFIED → 密钥不匹配
│     │   setspn -Q <spn>; Test-ComputerSecureChannel
│     ├─ 找不到 KDC → DNS 的 SRV 记录
│     │   nslookup -type=SRV _kerberos._tcp.dc._msdcs.<domain>
│     └─ SPN 找不到 → 服务没注册 SPN
│         setspn -Q <spn>
│
├─ 3. 是不是降级到 NTLM 了？
│     看安全日志 4624 的"身份验证程序包"
│     Kerberos → 正常
│     NTLM     → 有问题（Kerberos 失败了）
│
└─ 4. 是双跳问题？
      服务需要以用户身份访问后端，但没配委派
      → 3.5 节
```

```powershell
# ═══ 关键日志位置 ═══
# 客户端：
#   System 日志，事件 ID 4（KDC 客户端错误）
#   Security 日志，4624（登录成功，看 Authentication Package）
#   Security 日志，4768（请求 TGT）、4769（请求服务票据）、4771（预认证失败）

# 域控：
#   System 日志，事件 ID 4（KDC）
#   Directory Service 日志
#   Security 日志，4768/4769/4771

# ═══ 快速查最近的 Kerberos 失败 ═══
Get-WinEvent -FilterHashtable @{
  LogName='Security'; Id=4771; StartTime=(Get-Date).AddHours(-2)
} -ErrorAction SilentlyContinue |
  Select-Object TimeCreated, @{n='Target';e={$_.Properties[0].Value}},
    @{n='FailureCode';e={$_.Properties[4].Value}} |
  Format-Table -AutoSize

# 4771 的 FailureCode 含义：
#   0x18 → 密码错误
#   0x12 → 账户已禁用/过期/锁定
#   0x17 → 密码过期
#   0x25 → 时钟偏差过大
```

## 3.7 一个真实案例：双跳问题

### 3.7.1 现象

```
一个 ASP.NET 应用部署在 IIS 上，使用 Windows 认证。
页面本身能打开（IIS 认证成功），
但页面里访问数据库的那部分报错：

  Login failed for user 'NT AUTHORITY\ANONYMOUS LOGON'
```

### 3.7.2 分析

```
用户 → IIS → SQL Server
 │       │         │
 │       │         └─ 收到的身份是 ANONYMOUS
 │       └─ IIS 已经拿到用户身份（Kerberos，第一跳成功）
 └─ 用户身份

第二跳失败了。IIS 无法把用户身份传递到 SQL Server。
```

### 3.7.3 逐步排查

```powershell
# 1. 确认第一跳是 Kerberos
#    在 IIS 服务器上看安全日志 4624
Get-WinEvent -FilterHashtable @{LogName='Security'; Id=4624; StartTime=(Get-Date).AddHours(-1)} |
  Where-Object { $_.Properties[8].Value -eq 'Kerberos' } |
  Select-Object -First 3 TimeCreated, @{n='User';e={$_.Properties[5].Value}}

# 如果第一跳是 NTLM → 先解决第一跳（通常是 SPN 问题）

# 2. 确认应用池账户
Get-ItemProperty "IIS:\AppPools\MyAppPool" | Select-Object name, processModel

# 3. 检查应用池账户是否被信任委派
Get-ADUser svc_apppool -Properties TrustedForDelegation, msDS-AllowedToDelegateTo

# 4. 检查目标 SQL 的 SPN
setspn -L sql01
```

### 3.7.4 三种解法对比

| 方案 | 安全性 | 复杂度 | 说明 |
|---|---|---|---|
| **约束委派到 SQL** | 好 | 中 | 推荐。限制只能委派到特定服务 |
| **RBCD** | 最好 | 中 | 在 SQL 服务器上配，不需要域管 |
| **改用服务账户连库** | 好 | 低 | 放弃"用户身份"，用应用身份 + 应用层审计 |
| 非约束委派 | ❌ 差 | 低 | 禁用 |

```powershell
# ═══ 推荐方案：约束委派 ═══
$appAcct = "svc_apppool"
$sqlSpn  = "MSSQLSvc/sql01.corp.example.com:1433"

Set-ADUser $appAcct -TrustedToAuthForDelegation $true
Set-ADObject "CN=$appAcct,OU=ServiceAccounts,DC=corp,DC=example,DC=com" `
  -Add @{'msDS-AllowedToDelegateTo'=@($sqlSpn)}

# 验证
Get-ADUser $appAcct -Properties msDS-AllowedToDelegateTo
```

::: tip 一句话记住
**"双跳"问题的本质是：Kerberos 默认不允许把用户身份传递给第三个服务。** 要传，必须显式授权（委派）。没有授权，第二跳就变成匿名。
:::

## 3.8 本章小结

四条要带走：

1. **TGT 有时效（默认 10 小时）**。票据过期会导致"多个系统同时异常"，用户看到的现象和你判断的原因完全不同。学会 `klist` 和 `klist purge`。
2. **SPN 必须唯一且正确**。重复会导致静默降级到 NTLM；注册到错误账户会导致 `KRB_AP_ERR_MODIFIED`。
3. **三个报错对应三根支柱**：SKEW → 时间；MODIFIED → 密钥/SPN；找不到 KDC → DNS。
4. **非约束委派等于域管理员权限**。必须排查并清除，改用约束委派或 RBCD。

下一章讲 AD 的另一根支柱，也是最容易被忽视的那根：**DNS**。为什么说"DNS 错了，AD 就起不来"，以及站点感知是怎么工作的。
