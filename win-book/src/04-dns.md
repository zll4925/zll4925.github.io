<!-- part: 二、认证与定位 -->
# 第 4 章　DNS 与 AD：为什么"DNS 错了，域就起不来"

> 在 AD 里，DNS 不是一个"配套服务"，它是**域控的发现机制**。客户端不知道域控的 IP，它只知道域名，然后通过 DNS 的 SRV 记录问出域控在哪。这条链断了，域控再健康也没人能找到它。这一章讲清 SRV 记录、站点感知和那些"DNS 看起来正常但 AD 就是不行"的情况。

## 4.1 AD 对 DNS 的依赖有多深

### 4.1.1 四类记录，缺一不可

```powershell
# ═══ 一个健康的 AD 域，至少要有这四类 SRV 记录 ═══

# 1. LDAP 服务（找域控）
nslookup -type=SRV _ldap._tcp.dc._msdcs.corp.example.com
# _ldap._tcp.dc._msdcs.corp.example.com  SRV service location:
#           priority       = 0
#           weight         = 100
#           port           = 389
#           svr hostname   = dc01.corp.example.com

# 2. Kerberos KDC（认证）
nslookup -type=SRV _kerberos._tcp.dc._msdcs.corp.example.com
#           port           = 88
#           svr hostname   = dc01.corp.example.com

# 3. 全局编录（跨域查询）
nslookup -type=SRV _gc._tcp.corp.example.com
#           port           = 3268

# 4. 站点内的域控（站点感知）
nslookup -type=SRV _ldap._tcp.Beijing-HQ._sites.dc._msdcs.corp.example.com
```

### 4.1.2 完整的 SRV 记录清单

```powershell
# ═══ 列出所有 AD 相关的 SRV 记录 ═══
$zone = "corp.example.com"
Get-DnsServerResourceRecord -ZoneName $zone -RRType Srv |
  Select-Object HostName,
    @{n='Target';e={$_.RecordData.DomainName}},
    @{n='Port';e={$_.RecordData.Port}},
    @{n='Priority';e={$_.RecordData.Priority}},
    @{n='Weight';e={$_.RecordData.Weight}} |
  Sort-Object HostName | Format-Table -AutoSize
```

需要有的记录（以 `corp.example.com` 为例）：

| 记录 | 用途 | 谁需要 |
|---|---|---|
| `_ldap._tcp.dc._msdcs` | 找域控的 LDAP | 所有客户端 |
| `_ldap._tcp` | 找 LDAP 服务 | 应用（LDAP 绑定） |
| `_kerberos._tcp.dc._msdcs` | 找 KDC | 所有客户端（认证） |
| `_kerberos._udp.dc._msdcs` | Kerberos UDP（密码变更） | 客户端改密码 |
| `_kpasswd._tcp` / `_kpasswd._udp` | 密码修改 | 客户端改密码 |
| `_gc._tcp` | 全局编录 | 跨域查询、Exchange |
| `_ldap._tcp.gc._msdcs` | GC 的 LDAP | 同上 |
| `_ldap._tcp.pdc._msdcs` | PDC 模拟器 | 密码变更、时间源 |
| `_ldap._tcp.<site>._sites.dc._msdcs` | 站点内域控 | 站点感知 |
| `_kerberos._tcp.<site>._sites.dc._msdcs` | 站点内 KDC | 站点感知 |
| `_ldap._tcp.<site>._sites.gc._msdcs` | 站点内 GC | 站点感知 |
| `_ldap._tcp.Default-First-Site-Name._sites.*` | 默认站点 | 兜底 |

::: warn 这些记录是自动生成的，不要手工改
它们由 **Netlogon 服务**在域控启动时写入 `%SystemRoot%\System32\config\netlogon.dns`，然后注册到 DNS。

如果有人手工删了它们，或者 DNS 区域设成了"不允许动态更新"，Netlogon 就注册不上。修复方法是：

```powershell
# 重新注册（在域控上）
nltest /dsregdns
# 或
Restart-Service Netlogon

# 检查文件内容
Get-Content C:\Windows\System32\config\netlogon.dns
```
:::

### 4.1.3 域控启动时到底发生了什么

这是理解"DNS 错了域就起不来"的关键：

```
1. NTDS 启动，加载数据库
2. Netlogon 启动，向 DNS 注册自己的 SRV 记录
3. Netlogon 尝试找到 PDC 模拟器（通过 _ldap._tcp.pdc._msdcs）
4. 如果找不到 → Netlogon 报错，但域控仍能服务
5. 如果 DNS 完全不可用 → Netlogon 启动失败
   → 域控自己都认证不了（因为 KDC 也要用 DNS）
```

```powershell
# ═══ 检查 Netlogon 注册状态 ═══
# 事件日志：System，来源 Netlogon
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='NETLOGON'} -MaxEvents 20 |
  Select-Object TimeCreated, Id, LevelDisplayName, Message | Format-List

# 关键事件 ID：
#   5719 → 找不到域控（"This computer was not able to set up a secure session"）
#   5774 → DNS 注册失败（"The dynamic registration of the DNS record ... failed"）
#   5775 → 同上
#   1129 → NETLOGON 无法联系域控
```

## 4.2 AD 集成的 DNS 区域

### 4.2.1 什么是"AD 集成区域"

普通的 DNS 区域是一个文本文件（`.dns`）。AD 集成的区域，记录存在 **AD 数据库里**（在 `DomainDnsZones` 或 `ForestDnsZones` 分区）。

```
普通区域：
  记录在 dc01 的 C:\Windows\System32\dns\corp.example.com.dns
  → 主从复制靠 zone transfer（AXFR/IXFR）
  → 只有主服务器能写

AD 集成区域：
  记录在 AD 数据库的 DC=DomainDnsZones,DC=corp,DC=example,DC=com
  → 复制走 AD 复制（和用户数据一起）
  → 所有域控都能写（多主）
  → 记录带 ACL（可以精细控制谁能改哪条记录）
```

```powershell
# ═══ 查看区域类型 ═══
Get-DnsServerZone | Select-Object ZoneName, ZoneType, IsDsIntegrated, ReplicationScope

# ZoneType      : Primary
# IsDsIntegrated: True          ← 关键
# ReplicationScope: Domain      ← 复制范围
```

### 4.2.2 复制范围的选择

| ReplicationScope | 存到哪个分区 | 复制范围 | 适用 |
|---|---|---|---|
| `Domain` | `DC=DomainDnsZones,DC=...` | 本域所有域控 | 单域，或每域独立 DNS 区 |
| `Forest` | `DC=ForestDnsZones,DC=...` | 全林所有域控 | 多域共享同一批 DNS 区 |
| `Legacy` | `CN=MicrosoftDNS,DC=DomainDnsZones` | 兼容 2000/2003 | 不要用 |
| `Custom` | 指定的应用分区 | 指定范围 | 大规模环境下减小复制量 |

```powershell
# ═══ 修改复制范围 ═══
Set-DnsServerPrimaryZone -Name "corp.example.com" -ReplicationScope Forest

# ═══ 创建应用分区（大规模环境优化）═══
Add-DnsServerDirectoryPartition -Name "CustomDnsPartition"
Set-DnsServerPrimaryZone -Name "corp.example.com" `
  -ReplicationScope Custom `
  -DirectoryPartitionName "CustomDnsPartition"
```

::: tip 一句话记住
**单域用 Domain 范围，多域共享 DNS 区用 Forest 范围，超过 5 个域考虑 Custom。** 范围选大了会导致每次 DNS 记录变更都全林复制，选小了会导致其他域查不到。
:::

### 4.2.3 动态更新与老化清理

```powershell
# ═══ 查看动态更新设置 ═══
Get-DnsServerPrimaryZone -Name "corp.example.com" |
  Select-Object ZoneName, DynamicUpdate, SecureSecondaries

# DynamicUpdate: Secure  ← 推荐（只允许认证的计算机更新自己的记录）
```

| 设置 | 含义 | 建议 |
|---|---|---|
| `None` | 不允许动态更新 | ❌ 会导致域控注册失败 |
| `NonsecureAndSecure` | 任何客户端都能更新 | ❌ 中毒风险 |
| `Secure` | 只有认证的计算机能更新自己的记录 | ✅ **唯一正确选择** |

**老化清理（Scavenging）** 是必须配的，否则 DNS 记录会无限积累——一台机器换了 IP，旧的 A 记录还在，客户端可能连到旧 IP。

```powershell
# ═══ 配置老化清理 ═══
# 1. 在服务器级别开启
Set-DnsServerScavenging -ScavengingState $true `
  -ScavengingInterval 1.00:00:00 `
  -RefreshInterval 7.00:00:00 `
  -NoRefreshInterval 7.00:00:00 `
  -ApplyOnAllZones

# 2. 在区域级别开启（关键，很多人只做了第 1 步）
Set-DnsServerPrimaryZone -Name "corp.example.com" `
  -ScavengingState $true `
  -ScavengingInterval 1.00:00:00

# ═══ 验证 ═══
Get-DnsServerScavenging
Get-DnsServerPrimaryZone -Name "corp.example.com" | Select-Object ZoneName, ScavengingState, ScavengingInterval

# ═══ 手动触发一次清理（用于验证）═══
Start-DnsServerScavenging -Force -Verbose
```

::: warn Scavenging 的"两个时间"
- `NoRefreshInterval`（默认 7 天）：记录更新后，这段时间内的更新**不重置时间戳**
- `RefreshInterval`（默认 7 天）：这段时间之后，记录可以更新并重置时间戳
- 加上 `ScavengingInterval`（清理频率）

一条记录要在**最后一次更新时间 + NoRefreshInterval + RefreshInterval** 之后才会被清理。所以默认配置下，**至少 14 天**才会清掉过期记录。

这也是为什么"机器改名/换 IP 后，DNS 还解析到旧地址"会持续两周。
:::

## 4.3 客户端如何选择域控

这是 AD 最精妙也最容易出问题的部分。

### 4.3.1 站点感知（Site Awareness）的完整流程

```
客户端启动或需要认证
  │
  ├─ 1. 客户端读取自己的 IP，算出所在子网
  │     （比如 10.10.5.23 → 10.10.0.0/16）
  │
  ├─ 2. 查询 DNS，找到最近的域控（DsGetDcName API）
  │     内部逻辑：
  │       a. 先查 _ldap._tcp.<site>.dc._msdcs（本站点）
  │       b. 如果本站点没有域控 → 查 _ldap._tcp.dc._msdcs（任意站点）
  │       c. 加上"同站点的 GC"、"同站点的 PDC"等条件
  │
  ├─ 3. 返回的结果带一个标记：CLOSE_SITE 或 NOT_CLOSE_SITE
  │
  └─ 4. 客户端连上去认证
```

```powershell
# ═══ 看客户端选到了哪个域控 ═══
nltest /dsgetdc:corp.example.com

# 输出：
#            DC: \\DC01.corp.example.com
#       Address: \\10.10.1.10
#      Dom Guid: 1a2b3c4d-...
#      Dom Name: CORP
#    Forest Name: corp.example.com
#   Dc Site Name: Beijing-HQ       ← 域控的站点
# Our Site Name: Beijing-HQ       ← 客户端的站点
#         Flags: PDC GC DS LDAP KDC TIMESERV WRITABLE DNS_FOREST CLOSE_SITE
#                                                        ↑ 关键：CLOSE_SITE
```

**如果没有 `CLOSE_SITE` 标记**：说明客户端没能找到同站点的域控，正在跨广域网认证。

```powershell
# ═══ 检查客户端的站点归属 ═══
nltest /dsgetsite
# 输出：Beijing-HQ
# 如果输出 Default-First-Site-Name → 说明子网没登记

# ═══ 检查本机 IP 和子网 ═══
ipconfig | Select-String "IPv4"
# 然后去 AD 站点和服务里看这个子网是否存在
```

### 4.3.2 客户端为什么选到了错误的域控

**原因一：子网没有登记**

```powershell
# ═══ 找出所有没登记的子网 ═══
# 先导出所有域控/成员机的 IP（从 DHCP 或 DNS）
# 然后对比 AD 里登记的子网

Get-ADReplicationSubnet -Filter * | Select-Object Name, Site | Sort-Object Name
```

**原因二：DNS 解析返回了错误站点的域控**

如果是"每个站点一个 DNS 服务器"（分开的 DNS），客户端的 DNS 服务器会返回本区域的所有域控——**DNS 不做站点感知**，站点感知是客户端（通过 DsGetDcName）做的。

```
客户端 → DNS 查 _ldap._tcp.dc._msdcs.corp.example.com
       ← 返回 5 台域控（所有站点）
客户端 → DsGetDcName 会进一步筛选：
       1. ping 每台域控测延迟
       2. 优先选同站点的
       3. 同站点有多台时，按 weight 和负载随机
```

**原因三：`Default-First-Site-Name` 里有域控**

如果 `Default-First-Site-Name` 里有一台域控，而客户端又属于这个默认站点（因为子网没登记），它会连到这台——可能就是总部那台。

### 4.3.3 站点链接与开销

```powershell
# ═══ 查看站点链接 ═══
Get-ADReplicationSiteLink -Filter * |
  Select-Object Name,
    @{n='Sites';e={($_.Sites | ForEach-Object {($_ -split ',')[0] -replace 'CN='}) -join ' <-> '}},
    Cost, ReplicationFrequencyInMinutes

# 输出：
# Name                   Sites                          Cost  Freq
# Beijing-To-Shanghai    Beijing-HQ <-> Shanghai-Branch  100   180
```

| 参数 | 含义 | 建议 |
|---|---|---|
| `Cost` | 链接开销，越小越优先 | 同城 10，跨城 100，跨专线 200 |
| `ReplicationFrequencyInMinutes` | 复制间隔 | 同城 15，跨城 15–30 |
| `Inter-SiteTransport` | IP 或 SMTP | **始终用 IP**（SMTP 不能复制某些属性） |

```powershell
# ═══ 修改站点链接开销 ═══
Set-ADReplicationSiteLink -Identity "Beijing-To-Shanghai" -Cost 100

# ═══ 站点链接桥（Site Link Bridge）═══
# 默认所有 IP 传输的站点链接是"桥接"的（可传递）
# 关闭桥接后，只有显式配置的桥才连通
Get-ADReplicationSiteLinkBridge -Filter *
```

::: tip 一句话记住
**站点设计与 DNS 无关，站点感知是客户端行为。** 子网没登记 → 客户端落到默认站点 → 跨广域网认证 → 登录慢 10 倍。这就是"总部的人登录很快、分部的人登录要等 30 秒"的根因。
:::

## 4.4 五个高频 DNS 故障

### 4.4.1 故障一："域找不到"（最常见）

```
现象：新机器加域报错
  "An Active Directory Domain Controller for the domain 
   corp.example.com could not be contacted"
```

```powershell
# ═══ 诊断脚本 ═══
Write-Host "=== 1. 本机 DNS 服务器 ===" -ForegroundColor Cyan
Get-DnsClientServerAddress -AddressFamily IPv4 | Select-Object InterfaceAlias, ServerAddresses

Write-Host "=== 2. 解析域名 ===" -ForegroundColor Cyan
Resolve-DnsName corp.example.com -Type A -ErrorAction SilentlyContinue

Write-Host "=== 3. 解析 SRV 记录 ===" -ForegroundColor Cyan
Resolve-DnsName "_ldap._tcp.dc._msdcs.corp.example.com" -Type SRV -ErrorAction SilentlyContinue

Write-Host "=== 4. 定位域控 ===" -ForegroundColor Cyan
nltest /dsgetdc:corp.example.com

Write-Host "=== 5. 完整 DNS 诊断 ===" -ForegroundColor Cyan
dcdiag /test:dns /v
```

**最常见的两个原因**：

```
原因 1：客户端的 DNS 指向了路由器 / 8.8.8.8
  → 公网 DNS 不知道你的 AD 域
  → 修复：指向域控的 IP

原因 2：DNS 客户端缓存了错误结果
  → 修复：ipconfig /flushdns，然后 ipconfig /registerdns
```

### 4.4.2 故障二：DNS 记录指向"死掉的域控"

```
现象：部分客户端随机地认证失败 / 登录很慢
```

```powershell
# ═══ 找出 DNS 里有记录但实际不可达的域控 ═══
$dcs = (Resolve-DnsName "_ldap._tcp.dc._msdcs.corp.example.com" -Type SRV).NameTarget
foreach ($dc in $dcs) {
    $ip = (Resolve-DnsName $dc -Type A -ErrorAction SilentlyContinue).IPAddress
    $ok = Test-NetConnection -ComputerName $ip -Port 389 -InformationLevel Quiet -WarningAction SilentlyContinue
    [pscustomobject]@{ DC = $dc; IP = $ip; LDAP = if($ok){'UP'}else{'DOWN'} }
}

# 清理方案：
# 1. 如果域控已下线但没做元数据清理 → 做元数据清理（ntdsutil）
# 2. 如果只是 DNS 记录残留 → 手动删除记录 + 触发 scavenging
```

```powershell
# ═══ 域控下线后的正确清理流程（元数据清理）═══
ntdsutil
# metadata cleanup
# connections
# connect to server dc01.corp.example.com
# quit
# select operation target
# list sites
# select site 0
# list servers in site
# select server <死掉的域控的编号>
# quit
# remove selected server
# quit
# quit

# PowerShell 方式（更简单，但要小心）
Remove-ADObject -Identity "CN=DC02,CN=Servers,CN=Beijing-HQ,CN=Sites,CN=Configuration,DC=corp,DC=example,DC=com" -Recursive
```

::: warn 域控下线必须做元数据清理
如果不清理，那个域控的记录会一直存在于：
- Configuration 分区的 Sites/Servers
- DNS 的 SRV 记录
- 复制拓扑里
- FSMO 角色（如果它是某个角色的持有者）

后果：客户端会尝试连它，超时后才换下一个 → 所有认证都变慢 30 秒。
:::

### 4.4.3 故障三：DNS 转发器配置错误

```
现象：内网能解析，但访问外网域名全部失败
```

```powershell
# ═══ 查看转发器 ═══
Get-DnsServerForwarder

# ═══ 查看根提示 ═══
Get-DnsServerRootHint

# ═══ 测试转发 ═══
Resolve-DnsName www.baidu.com -Server 10.10.1.10 -Type A
```

**配置原则**：

```
域控的 DNS 服务器 → 转发器指向：
  · 公网 DNS（114.114.114.114、223.5.5.5）
  · 或公司统一的 DNS 网关
  · ❌ 绝对不要转发到另一个也是 AD DNS 的服务器（会死循环）
```

### 4.4.4 故障四：条件转发与名称解析策略

```powershell
# ═══ 条件转发器（用于跨公司/跨林解析）═══
Add-DnsServerConditionalForwarderZone -Name "partner.com" `
  -MasterServers 10.50.1.10,10.50.1.11

# ═══ 名称解析策略（Windows Server 2016+，用于跨林 EasyTier）═══
Add-DnsServerQueryResolutionPolicy -Name "OldDomainPolicy" `
  -Action ALLOW `
  -FQDN "eq,*.old.local" `
  -ApplyOnRecursion `
  -RecursionScope "OldDomainScope"

Add-DnsServerRecursionScope -Name "OldDomainScope" `
  -Forwarder 10.30.1.10
```

### 4.4.5 故障五：DNSSEC 与过期的委派

```powershell
# ═══ 检查委派是否正常（子域场景）═══
Resolve-DnsName corp.example.com -Type NS -Server 10.10.1.10

# ═══ 检查 DNSSEC（很少用在 AD 内网，但配错了很难查）═══
Get-DnsServerZone | Select-Object ZoneName, IsDsIntegrated,
  @{n='DNSSEC';e={$_.IsSigned}}
```

## 4.5 一个完整的 DNS 排障脚本

把上面的检查整合成一个可以直接用的脚本：

```powershell
# ═══ ADDNS-Diag.ps1 ═══
param(
    [string]$Domain = $env:USERDNSDOMAIN
)

if (-not $Domain) {
    Write-Error "无法获取域名，请用 -Domain 指定"
    exit 1
}

$ErrorActionPreference = "SilentlyContinue"

function Section($t) {
    Write-Host ""
    Write-Host ("=" * 60) -ForegroundColor DarkCyan
    Write-Host "  $t" -ForegroundColor Cyan
    Write-Host ("=" * 60) -ForegroundColor DarkCyan
}

function Check($name, $ok, $detail) {
    $mark = if ($ok) { "[ OK ]" } else { "[FAIL]" }
    $color = if ($ok) { "Green" } else { "Red" }
    Write-Host "$mark $name" -ForegroundColor $color
    if ($detail) { Write-Host "       $detail" -ForegroundColor Gray }
}

# ── 1. DNS 服务器配置 ──
Section "1. DNS 服务器配置"
$dns = Get-DnsClientServerAddress -AddressFamily IPv4 |
    Where-Object { $_.ServerAddresses.Count -gt 0 }
if ($dns) {
    $dns | ForEach-Object {
        Write-Host "  $($_.InterfaceAlias) : $($_.ServerAddresses -join ', ')"
    }
} else {
    Check "DNS 服务器" $false "没有配置任何 DNS 服务器"
}

# ── 2. 域 A 记录 ──
Section "2. 域本身的 A 记录"
$zoneA = Resolve-DnsName $Domain -Type A
if ($zoneA) {
    Check "$Domain 解析" $true ($zoneA.IPAddress -join ', ')
} else {
    Check "$Domain 解析" $false "无法解析域名的 A 记录"
}

# ── 3. 关键 SRV 记录 ──
Section "3. 关键 SRV 记录"
$srvs = @(
    "_ldap._tcp.dc._msdcs.$Domain",
    "_kerberos._tcp.dc._msdcs.$Domain",
    "_kerberos._udp.dc._msdcs.$Domain",
    "_kpasswd._tcp.$Domain",
    "_gc._tcp.$Domain",
    "_ldap._tcp.pdc._msdcs.$Domain"
)
foreach ($s in $srvs) {
    $r = Resolve-DnsName $s -Type SRV
    if ($r) {
        Check $s $true (($r | ForEach-Object { "$($_.NameTarget):$($_.Port)" }) -join ', ')
    } else {
        Check $s $false "记录缺失"
    }
}

# ── 4. 站点归属 ──
Section "4. 客户端站点归属"
$site = (nltest /dsgetsite 2>$null) | Select-Object -First 1
if ($site -eq "Default-First-Site-Name") {
    Check "站点归属" $false "落入了默认站点（子网可能未登记）"
} elseif ($site) {
    Check "站点归属" $true $site
} else {
    Check "站点归属" $false "无法确定"
}

# ── 5. 域控定位 ──
Section "5. 域控定位"
$dcInfo = nltest /dsgetdc:$Domain 2>$null
if ($dcInfo) {
    $dcInfo | ForEach-Object { Write-Host "  $_" }
    $hasClose = ($dcInfo -join " ") -match "CLOSE_SITE"
    Check "同站点域控" $hasClose $(if($hasClose){"CLOSE_SITE"}else{"跨站点（可能变慢）"})
} else {
    Check "域控定位" $false "nltest 失败"
}

# ── 6. 与域控的连通性 ──
Section "6. 域控端口连通性"
$dc = (nltest /dsgetdc:$Domain 2>$null | Select-String "DC:" ) -replace '.*\\\\', '' -replace '\s.*',''
if ($dc) {
    foreach ($p in @(53,88,135,139,389,445,464,636,3268,3269)) {
        $t = Test-NetConnection -ComputerName $dc -Port $p -InformationLevel Quiet -WarningAction SilentlyContinue
        Check "$dc : $p" $t ""
    }
}

# ── 7. 时间偏差 ──
Section "7. 时间偏差（Kerberos 要求 < 5 分钟）"
$status = w32tm /query /status 2>$null
if ($status) {
    $status | Select-String "源|Source"
    $strip = w32tm /stripchart /computer:$dc /samples:1 /dataonly 2>$null
    if ($strip) { $strip | ForEach-Object { Write-Host "  $_" } }
} else {
    Check "时间服务" $false "w32tm 不可用"
}

# ── 8. dcdiag DNS 测试 ──
Section "8. dcdiag /test:dns（需在域控上运行才有完整信息）"
$dd = dcdiag /test:dns 2>$null
if ($dd) {
    $dd | Select-String -Pattern "PASS|FAIL|WARN" | ForEach-Object { Write-Host "  $_" }
} else {
    Write-Host "  跳过（当前主机可能不是域控）" -ForegroundColor Gray
}

Write-Host ""
Write-Host "诊断完成。" -ForegroundColor Cyan
```

::: tip 脚本的用法
把这个脚本保存在管理机上，客户端报"登录慢""加域失败"时，先在客户端跑一遍。它会一次性把 DNS、站点、端口、时间都检查一遍——**80% 的问题能在 10 秒内定位**。
:::

## 4.6 AD 与 DNS 分离部署的陷阱

### 4.6.1 常见的"分离"动机

```
动机 1：DNS 团队和 AD 团队是不同的人
动机 2：公司有统一的 DNS 基础设施（BIND / Infoblox）
动机 3：安全团队要求 DNS 集中管理
```

### 4.6.2 三种分离方案

**方案 A：AD 用集成 DNS，其他域用 BIND（推荐）**

```
AD 域 corp.example.com → AD 集成 DNS（在域控上）
内部其他域           → BIND
外部解析             → BIND 做转发
BIND 对 corp.example.com 做条件转发 → 域控
```

**方案 B：主 DNS 是 BIND，AD 集成区域做"影子区"**

```
BIND 是权威（所有查询走它）
AD 集成区域只在域控上，记录用于客户端定位
BIND 对 _msdcs 和 AD 相关记录做条件转发 → 域控
```

**方案 C：完全放在 BIND（不推荐）**

```
问题：
  · 域控的 SRV 记录需要手工维护（或写脚本同步）
  · 机器加入域时的动态更新会失败（BIND 要配 TSIG/GSS-TSIG）
  · 域控"自己找不到自己"的风险很高
```

::: warn 方案 C 的典型故障
某公司把 AD 的 DNS 放在 BIND 上，配了 GSS-TSIG 动态更新。某天升级 BIND 版本后，TSIG 密钥算法不兼容，导致：
- 新机器加域失败（无法注册 A 记录）
- 域控的 SRV 记录过期（TTL 到了之后 BIND 清理掉了）
- 客户端全部找不到域控

**如果你必须用方案 C，至少要保证**：
1. AD 相关的 SRV 记录用静态配置，不依赖动态注册
2. BIND 上 `_msdcs.corp.example.com` 是一个独立的委派区
3. 有监控检查 SRV 记录是否完整
:::

## 4.7 本章小结

四条要带走：

1. **AD 靠 SRV 记录被发现**。这些记录由 Netlogon 自动注册，不要手工维护，但要知道它们存在。
2. **`Secure` + 动态更新 + 老化清理** 三者必须同时配。缺动态更新 → 注册失败；缺清理 → 旧记录堆积。
3. **站点感知是客户端行为，不是 DNS 行为**。子网必须登记到站点，否则客户端落入默认站点，跨广域网认证。
4. **域控下线必须做元数据清理**。否则残留的 DNS 记录和复制拓扑会让所有认证变慢。

下一章进入域控的部署：**为什么至少要两台、FSMO 五个角色分别是什么意思、只读域控适合什么场景**。
