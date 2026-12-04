<!-- part: 七、收尾 -->
# 第 14 章　从零搭一套最小可用的 AD 环境（实验）

> 这一章是一个可以照着做一遍的完整实验。目标不是"装个 AD"，而是搭出一套**包含所有关键机制**的最小环境：两台域控、站点间复制、组策略分层、LAPS、证书服务、AD 回收站、监控。做完之后，这本书里的每一个概念你都在自己的环境里见过。

## 14.1 实验环境规划

### 14.1.1 硬件/虚拟机需求

```text
总共 4 台虚拟机 + 1 台客户端

  角色            名称       IP              配置         说明
  ─────────────────────────────────────────────────────────────
  域控 1         DC01       192.168.10.11   2C/4G/60G    Shanghai 站点，FSMO 全在此
  域控 2         DC02       192.168.10.12   2C/4G/60G    Shanghai 站点，DNS 备份
  分支域控       DC03       192.168.20.13   2C/4G/60G    Beijing 站点，验证复制
  证书服务       PKI01      192.168.10.20   2C/4G/60G    Enterprise Sub CA
  客户端         WIN11-01   192.168.10.30   2C/4G/60G    验证组策略与认证

  操作系统
    DC01 / DC02 / DC03 / PKI01  → Windows Server 2022 (Standard, 桌面体验)
    WIN11-01                    → Windows 11 企业版

  网络
    两个网段模拟两个站点：192.168.10.0/24（Shanghai）、192.168.20.0/24（Beijing）
    如果只有一台物理机，用两个虚拟交换机，DC03 接第二个交换机，
    并通过虚拟机路由器打通（或者干脆先跳过站点，全放一个网段）
```

::: note 如果资源不够
最小可跑版本：**1 台域控 + 1 台客户端**。跳过站点、跳过证书服务，其它（组策略、LAPS、回收站、监控）都能做。

但**至少要有 2 台域控**，否则复制、FSMO 转移、权威恢复这三章的内容验证不了。2 台域控各 4G 内存，一台笔记本（16G）够了。
:::

### 14.1.2 命名规划

```text
域名：corp.lab
  ⚠️ 不要用 .local（与 mDNS 冲突，Apple 设备解析异常）
  ✅ 用 .lab / .test / .internal，或者你拥有的公网域名的子域

NetBIOS 名：CORP

OU 结构（这是实验的核心，第 1 章的落地）
  corp.lab
  ├─ OU=Employees
  │    ├─ OU=Shanghai
  │    ├─ OU=Beijing
  │    └─ OU=Contractors        ← 用于测试不同的策略
  ├─ OU=Servers
  │    ├─ OU=Member
  │    └─ OU=Tier0              ← 域控以外的 Tier 0（PKI）
  ├─ OU=Workstations
  │    ├─ OU=Shanghai
  │    └─ OU=Beijing
  ├─ OU=Groups
  │    ├─ OU=Security
  │    └─ OU=Distribution
  ├─ OU=ServiceAccounts
  └─ OU=Disabled                ← 离职账号统一搬这里

组规划（AGDLP 落地）
  GG-Finance-RW        全局组，财务部员工
  GG-Finance-RO        全局组，只读人员
  DL-FS01-Finance-RW   域本地组，授予共享的修改权限
  → 用户 → GG（全局组）→ DL（域本地组）→ 权限
```

## 14.2 第一步：装第一台域控

### 14.2.1 系统准备

```powershell
# ── 在 DC01 上，配静态 IP 与主机名 ──────────────────────
New-NetIPAddress -InterfaceAlias "Ethernet" -IPAddress 192.168.10.11 `
    -PrefixLength 24 -DefaultGateway 192.168.10.1
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 127.0.0.1

Rename-Computer -NewName "DC01" -Restart

# ── 装 AD DS 角色 ──────────────────────────────────────
Install-WindowsFeature -Name AD-Domain-Services -IncludeManagementTools

# 验证
Get-WindowsFeature AD-Domain-Services
```

::: warn 第一台域控的 DNS 只能指向自己（这是例外）
12 章说过"域控的 DNS 不能指向自己"。但**第一台域控在提升之前，没有别人可指**，所以它指向 127.0.0.1 是唯一的正确做法。

正确做法是：**提升完成后，立刻再建第二台域控，然后把第一台的 DNS 改成"主指第二台、备指自己"。**

这个顺序很多人搞错：先建了两台，然后忘了改第一台的 DNS，于是第一台一直是"只指自己"，埋下 12 章那个事故的种子。
:::

### 14.2.2 提升为林的第一台域控

```powershell
# ── 安装新林 ──────────────────────────────────────────
$dsrmPwd = ConvertTo-SecureString "P@ssw0rd-DSRM-2024!" -AsPlainText -Force

Install-ADDSForest `
    -DomainName "corp.lab" `
    -DomainNetbiosName "CORP" `
    -ForestMode "WinThreshold" `
    -DomainMode "WinThreshold" `
    -InstallDns:$true `
    -SafeModeAdministratorPassword $dsrmPwd `
    -CreateDnsDelegation:$false `
    -DatabasePath "C:\Windows\NTDS" `
    -LogPath "C:\Windows\NTDS" `
    -SysvolPath "C:\Windows\SYSVOL" `
    -NoRebootOnCompletion:$false `
    -Force:$true
```

```text
⚠️ DSRM 密码：立刻存进密码库
   后面做权威恢复要用它。忘了只能离线重置。
   本实验用：P@ssw0rd-DSRM-2024!
   生产环境必须随机生成并存入密码管理工具

⚠️ 这个命令会重启机器，重启后就是域控了
```

### 14.2.3 提升后的第一轮验证

```powershell
# ── 基础状态 ──────────────────────────────────────────
Get-ADDomain | Select DNSRoot, NetBIOSName, DomainMode, PDCEmulator
Get-ADForest | Select Name, ForestMode, SchemaMaster, DomainNamingMaster
Get-ADDomainController -Filter * | Select Name, Site, IsGlobalCatalog

# ── DNS 区域 ──────────────────────────────────────────
Get-DnsServerZone | Select ZoneName, ZoneType, IsDsIntegrated, IsPaused
# 应该看到：
#   corp.lab           Primary  True  False
#   _msdcs.corp.lab    Primary  True  False
#   0.in-addr.arpa / 127.in-addr.arpa / 255.in-addr.arpa（反向区，稍后建 10.168.192）

# ── SRV 记录（客户端定位 DC 的关键）────────────────────
Resolve-DnsName "_ldap._tcp.dc._msdcs.corp.lab" -Type SRV
Resolve-DnsName "_kerberos._tcp.dc._msdcs.corp.lab" -Type SRV

# ── 服务状态 ──────────────────────────────────────────
Get-Service ADWS, DNS, KDC, Netlogon, NTDS, W32Time |
    Select Name, Status, StartType

# ── 自检 ──────────────────────────────────────────────
dcdiag /test:dns
dcdiag /test:netlogons /test:advertising /test:services /test:machineaccount
```

::: do 反向解析区必须建
很多"AD 装了但复制/加域慢"的问题源于**没有反向解析区**。域控启动时会做 PTR 查询，反向区不存在就会等超时。

```powershell
Add-DnsServerPrimaryZone -NetworkId "192.168.10.0/24" -ReplicationScope "Domain"
Add-DnsServerPrimaryZone -NetworkId "192.168.20.0/24" -ReplicationScope "Domain"
```

建完之后 `Resolve-DnsName 192.168.10.11` 应该返回 `dc01.corp.lab`。
:::

## 14.3 第二步：DNS 的正确配法

### 14.3.1 建标准的 DNS 结构

```powershell
# ── 域内 DNS 的转发器：把公网查询转出去 ────────────────
# 配在"能出公网"的 DNS 服务器上（DC01）
Set-DnsServerForwarder -IPAddress 223.5.5.5,119.29.29.29 -EnableReordering

# ⚠️ 但 DC02 上不能也配同样的转发器后指向自己，
#    要形成"DC02 → DC01 → 公网"的链

# ── 条件转发器：如果有另一个内部域 ────────────────────
Add-DnsServerConditionalForwarderZone -Name "partner.lab" `
    -MasterServers 192.168.30.11

# ── 检查 AD 集成区域的复制范围 ────────────────────────
Get-DnsServerZone | Where-Object IsDsIntegrated |
    Select ZoneName, ReplicationScope
# corp.lab          → Domain（同域所有 DC）
# _msdcs.corp.lab   → Forest（全林所有 DC）  ← 必须，客户端找 GC 要用
```

::: warn `_msdcs` 的复制范围必须是 Forest
`_msdcs.corp.lab` 这个区域包含"全林的 GC、KDC、PDC 定位记录"。如果它的 ReplicationScope 是 Domain（而不是 Forest），那么其它域的客户端就找不到本域的 GC。

单域环境看不出区别，多域环境会表现为"跨域查询 GC 失败"。

```powershell
Set-DnsServerPrimaryZone -Name "_msdcs.corp.lab" -ReplicationScope "Forest"
```
:::

### 14.3.2 验证 DNS 完整性

```powershell
# AD 的 DNS 记录清单（netlogon.dns 是"应该有什么"的基准）
Get-Content C:\Windows\System32\config\netlogon.dns

# 逐条验证（这个函数把 netlogon.dns 里的每条记录解析一遍）
function Test-AdDnsRecords {
    $zone = "corp.lab"
    $lines = Get-Content C:\Windows\System32\config\netlogon.dns |
             Where-Object { $_ -match '^\S+\s+\d+\s+IN\s+(SRV|A|CNAME)' }
    $fail = 0
    foreach ($l in $lines) {
        $parts = $l -split '\s+'
        $name = $parts[0]
        $type = $parts[3]
        $r = Resolve-DnsName $name -Type $type -ErrorAction SilentlyContinue
        if (-not $r) {
            "MISSING: $l"
            $fail++
        }
    }
    "总计 $($lines.Count) 条，失败 $fail 条"
}
Test-AdDnsRecords
```

## 14.4 第三步：第二台域控与复制验证

### 14.4.1 提升 DC02

```powershell
# ── 在 DC02 上 ────────────────────────────────────────
New-NetIPAddress -InterfaceAlias "Ethernet" -IPAddress 192.168.10.12 `
    -PrefixLength 24 -DefaultGateway 192.168.10.1
# ⚠️ 主 DNS 指向 DC01（不是自己！）
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 192.168.10.11,127.0.0.1
Rename-Computer -NewName "DC02" -Restart

Install-WindowsFeature -Name AD-Domain-Services -IncludeManagementTools

# 加入域（提升时会自动，但先确认网络与 DNS 通）
Test-NetConnection dc01.corp.lab -Port 389
Test-NetConnection dc01.corp.lab -Port 88

# 提升为额外域控
$dsrmPwd = ConvertTo-SecureString "P@ssw0rd-DSRM-2024!" -AsPlainText -Force
Install-ADDSDomainController `
    -DomainName "corp.lab" `
    -InstallDns:$true `
    -SiteName "Shanghai" `
    -Credential (Get-Credential CORP\Administrator) `
    -SafeModeAdministratorPassword $dsrmPwd `
    -DatabasePath "C:\Windows\NTDS" `
    -LogPath "C:\Windows\NTDS" `
    -SysvolPath "C:\Windows\SYSVOL" `
    -Force:$true
```

```powershell
# ── 提升完成后：改 DC01 的 DNS（第 12 章的坑）──────────
# 在 DC01 上：
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 192.168.10.12,127.0.0.1
# 主指 DC02，备指自己 → 环形成环，任何一台挂掉都能自举

# ⚠️ 改完要清 DNS 缓存并重启 Netlogon
ipconfig /flushdns
Restart-Service Netlogon -Force
Restart-Service DNS
```

::: tip 这一步是整个实验里最重要的一步
"DC01 主指 DC02、DC02 主指 DC01、各自备用指自己"——这个环形配置让任何一台单独重启都能自举。

做完之后，**故意重启 DC01，验证客户端还能正常解析和登录**。这个验证做过了，你就再也不会犯第 12 章那个错。
:::

### 14.4.2 验证复制

```powershell
# ── 复制摘要 ──────────────────────────────────────────
repadmin /replsummary

# 期望输出（关键行）
#   Source DSA        largest delta    fails/total
#   DC01              14m:22s             0 /   5
#   DC02              15m:03s             0 /   5
# → fails 必须是 0，delta 应该 < 1 小时

# ── 复制伙伴明细 ──────────────────────────────────────
repadmin /showrepl DC01

# ── 强制同步 ──────────────────────────────────────────
repadmin /syncall DC01 /AdeP
#   /A 所有分区  /d 识别 DN  /e 企业级（跨站点）  /P 推

# ── PowerShell 视角 ───────────────────────────────────
Get-ADReplicationPartnerMetadata -Target DC01 |
    Select Partner, LastReplicationSuccess, LastReplicationResult,
           ConsecutiveReplicationFailures, ReplicationNeighborFailureCount

# ── 看某个对象在两个 DC 上的 USN ──────────────────────
repadmin /showchanges DC02 "CN=Users,DC=corp,DC=lab" /statistics
```

::: do 做一个"复制延迟"的实测
```powershell
# 在 DC01 上建一个用户
New-ADUser -Name "ReplTest" -SamAccountName "repltest" -Enabled $false `
    -Path "OU=Employees,DC=corp,DC=lab"

# 立刻在 DC02 上查（应该查不到，站内通知约 15 秒）
Get-ADUser repltest -Server DC02 -ErrorAction SilentlyContinue

# 计时
$sw = [Diagnostics.Stopwatch]::StartNew()
do {
    Start-Sleep -Milliseconds 500
    $u = Get-ADUser repltest -Server DC02 -ErrorAction SilentlyContinue
} while (-not $u -and $sw.Elapsed.TotalSeconds -lt 120)
"复制耗时: $([math]::Round($sw.Elapsed.TotalSeconds,1)) 秒"
```

站内复制应该在 15~30 秒内。如果超过 60 秒，说明通知机制有问题（Netlogon / KCC / 防火墙）。
:::

### 14.4.3 加第三台域控到另一个站点

```powershell
# ── 先在 AD 里建站点和子网 ────────────────────────────
# 在 DC01 上：
New-ADReplicationSite -Name "Beijing"
New-ADReplicationSubnet -Name "192.168.20.0/24" -Site "Beijing"

# 建站点链接（如果默认的 DEFAULTIPSITELINK 不够用）
New-ADReplicationSiteLink -Name "Shanghai-Beijing" `
    -SitesIncluded "Shanghai","Beijing" `
    -Cost 100 -ReplicationFrequencyInMinutes 15

# ── 在 DC03 上提升（指定站点）─────────────────────────
# IP: 192.168.20.13，网关 192.168.20.1
# DNS: 192.168.10.11（先指向 DC01，提升后再改）
Install-ADDSDomainController `
    -DomainName "corp.lab" `
    -InstallDns:$true `
    -SiteName "Beijing" `
    -Credential (Get-Credential CORP\Administrator) `
    -SafeModeAdministratorPassword $dsrmPwd `
    -Force:$true
```

```powershell
# ── 验证站点归属 ──────────────────────────────────────
Get-ADDomainController -Filter * | Select Name, Site, IPv4Address

# ── 验证客户端站点感知（在 DC03 上跑，模拟 Beijing 客户端）──
nltest /dsgetdc:corp.lab
#   Dc Site Name: Beijing
#   Our Site Name: Beijing
#   Flags: ... CLOSE_SITE ...
# → 有 CLOSE_SITE 说明找到了本地 DC

# ── 验证站间复制（默认 180 分钟，这里配了 15 分钟）─────
repadmin /showrepl DC03
Get-ADReplicationConnection -Filter * |
    Select ReplicateFromDirectoryServer, ReplicationFrequencyInMinutes
```

::: warn 站间复制默认 3 小时
新建站点链接时，`ReplicationFrequencyInMinutes` 默认是 180（3 小时）。实验里改成 15 分钟便于观察，但**生产环境不要改**——站间复制压缩 + 全量传输，3 小时是为带宽考虑的。

如果真的需要更快（比如跨站点的高频变更），用 **change notification over inter-site**（`Options` 属性加 `0x1` + `0x40`），而不是缩短计划间隔。
:::

## 14.5 第四步：OU 与组结构

### 14.5.1 批量建 OU

```powershell
$domainDN = "DC=corp,DC=lab"
$ous = @(
    "OU=Employees,$domainDN",
    "OU=Employees,OU=Shanghai,$domainDN",       # 注意顺序：子在前
    "OU=Employees,OU=Beijing,$domainDN",
    "OU=Contractors,$domainDN",
    "OU=Servers,$domainDN",
    "OU=Member,OU=Servers,$domainDN",
    "OU=Tier0,OU=Servers,$domainDN",
    "OU=Workstations,$domainDN",
    "OU=Shanghai,OU=Workstations,$domainDN",
    "OU=Beijing,OU=Workstations,$domainDN",
    "OU=Groups,$domainDN",
    "OU=Security,OU=Groups,$domainDN",
    "OU=Distribution,OU=Groups,$domainDN",
    "OU=ServiceAccounts,$domainDN",
    "OU=Disabled,$domainDN"
)

# 按"父在前"的顺序建
foreach ($o in $ous | Sort-Object { ($_ -split ',').Count }) {
    try {
        New-ADOrganizationalUnit -Path ($o.Substring($o.IndexOf(',')+1)) `
            -Name (($o -split ',')[0] -replace 'OU=','') -ErrorAction Stop
        "OK  $o"
    } catch { "SKIP $o : $($_.Exception.Message)" }
}
```

```text
建完后应该是这样

corp.lab
├─ Employees
│   ├─ Shanghai
│   └─ Beijing
├─ Contractors
├─ Servers
│   ├─ Member
│   └─ Tier0
├─ Workstations
│   ├─ Shanghai
│   └─ Beijing
├─ Groups
│   ├─ Security
│   └─ Distribution
├─ ServiceAccounts
└─ Disabled
```

::: warn 不要把所有东西都塞在默认容器里
`CN=Users` 和 `CN=Computers` 是默认容器，**不是 OU**，不能链接 GPO。新加的机器默认落在 `CN=Computers`，新加的用户默认落在 `CN=Users`——这两个地方挂不了策略。

正确做法：
1. 把 `CN=Computers` 上 `ms-DS-MachineAccountQuota` 改成 0（禁止普通用户加机器）
2. 用 GPO 配 **redircmp** 和 **redirusr**，把默认位置改到 OU

```cmd
redircmp "OU=Workstations,DC=corp,DC=lab"
redirusr "OU=Employees,DC=corp,DC=lab"
```
:::

### 14.5.2 建组

```powershell
# ── 全局组（放人）────────────────────────────────────
$ggs = @(
    @{Name='GG-Finance-RW'; Desc='财务部读写'},
    @{Name='GG-Finance-RO'; Desc='财务部只读'},
    @{Name='GG-IT-Admins';  Desc='IT 管理员'},
    @{Name='GG-Contractors';Desc='外包人员'}
)
foreach ($g in $ggs) {
    New-ADGroup -Name $g.Name -GroupScope Global -GroupCategory Security `
        -Path "OU=Security,OU=Groups,DC=corp,DC=lab" -Description $g.Desc
}

# ── 域本地组（放权限）────────────────────────────────
$dls = @(
    @{Name='DL-FS01-Finance-RW'; Desc='FS01 财务共享读写'},
    @{Name='DL-FS01-Finance-RO'; Desc='FS01 财务共享只读'},
    @{Name='DL-GPO-Apply-Contractors'; Desc='外包策略应用'}
)
foreach ($g in $dls) {
    New-ADGroup -Name $g.Name -GroupScope DomainLocal -GroupCategory Security `
        -Path "OU=Security,OU=Groups,DC=corp,DC=lab" -Description $g.Desc
}

# ── AGDLP 嵌套：GG 进 DL ──────────────────────────────
Add-ADGroupMember -Identity "DL-FS01-Finance-RW" -Members "GG-Finance-RW"
Add-ADGroupMember -Identity "DL-FS01-Finance-RO" -Members "GG-Finance-RO"

# 验证嵌套
Get-ADGroupMember -Identity "DL-FS01-Finance-RW" | Select Name, ObjectClass
```

::: tip 为什么是 AGDLP
- **A**ccount（用户）进 **G**lobal Group（全局组）：全局组可以放"同一域内"的同类人
- **G**lobal Group 进 **D**omain **L**ocal Group：域本地组可以在"本域内"授权
- 域本地组 **P**ermission（权限）：ACL 里只写 DL

好处：
1. 权限永远绑在 DL 上，人员变动只改 GG 的成员，不用碰 ACL
2. 跨域时 GG 可以放进其它域的 DL（因为 GG 是全局可见的）
3. 审计时"谁能访问 X" 只需要看 DL 的成员，而 DL 的成员是 GG，GG 的成员是人
:::
## 14.6 第五步：组策略基线

### 14.6.1 建三个层级的 GPO

```text
设计（对应第 7 章的 LSDOU）

  域根      [GPO-Domain-Baseline]        密码策略、Kerberos 策略、审计策略
   OU=Servers     [GPO-Server-Baseline]   服务器安全基线、RDP 限制
   OU=Workstations [GPO-WS-Baseline]      客户端基线、电源管理
   OU=Contractors [GPO-Contractors]       外包限制（无 USB、无控制面板）
   OU=Workstations [GPO-Allow-Logon]      限制谁能登录工作站（Enforced）
```

```powershell
# ── 建 GPO 并链接 ─────────────────────────────────────
$gpos = @(
    @{Name='GPO-Domain-Baseline';     Target='DC=corp,DC=lab'},
    @{Name='GPO-Server-Baseline';     Target='OU=Servers,DC=corp,DC=lab'},
    @{Name='GPO-WS-Baseline';         Target='OU=Workstations,DC=corp,DC=lab'},
    @{Name='GPO-Contractors';         Target='OU=Contractors,DC=corp,DC=lab'}
)
foreach ($g in $gpos) {
    $gpo = New-GPO -Name $g.Name -Comment "Lab baseline"
    New-GPLink -Name $g.Name -Target $g.Target -LinkEnabled Yes
    "OK $($g.Name) -> $($g.Target)"
}

# ── 改 Link Order（数字小的优先级高）───────────────────
$wsLink = (Get-GPInheritance -Target "OU=Workstations,DC=corp,DC=lab").GpoLinks |
          Where-Object DisplayName -eq 'GPO-WS-Baseline'
Set-GPLink -Name 'GPO-WS-Baseline' -Target 'OU=Workstations,DC=corp,DC=lab' `
    -Order 1 -Enforced Yes
```

### 14.6.2 配密码策略（域级，唯一生效位置）

```powershell
# ⚠️ 密码策略只认域根，写在 GPO-Domain-Baseline 上
#    用 secedit 导出/导入，或用 ADSI 直接改
$gpo = Get-GPO -Name "GPO-Domain-Baseline"
$gpoId = $gpo.Id

# 导出当前安全策略模板
secedit /export /cfg C:\secpol-before.inf /quiet

# 编辑关键项（用 PowerShell 直接改 inf）
$inf = Get-Content C:\secpol-before.inf
$inf = $inf -replace '^MinimumPasswordLength\s*=.*', 'MinimumPasswordLength = 14'
$inf = $inf -replace '^PasswordComplexity\s*=.*', 'PasswordComplexity = 1'
$inf = $inf -replace '^MaximumPasswordAge\s*=.*', 'MaximumPasswordAge = 90'
$inf = $inf -replace '^MinimumPasswordAge\s*=.*', 'MinimumPasswordAge = 1'
$inf = $inf -replace '^PasswordHistorySize\s*=.*', 'PasswordHistorySize = 24'
$inf = $inf -replace '^LockoutBadCount\s*=.*', 'LockoutBadCount = 5'
$inf = $inf -replace '^ResetLockoutCount\s*=.*', 'ResetLockoutCount = 30'
$inf = $inf -replace '^LockoutDuration\s*=.*', 'LockoutDuration = 30'
$inf | Set-Content C:\secpol-after.inf

# 把策略导进 GPO 的 SYSVOL（这是 GPO 安全设置的实际存储方式）
# 更简单的方式：在 GPMC 里编辑 GPO → 计算机配置 → Windows 设置 → 安全设置
#              → 账户策略 → 密码策略，直接改（推荐新手用 GUI）
```

```text
本实验的策略值（可改为你公司的基线）

  密码长度最小值          14
  密码必须符合复杂性要求  已启用
  密码最长使用期限        90 天
  密码最短使用期限        1 天
  强制密码历史            24 个
  账户锁定阈值            5 次
  账户锁定时间            30 分钟
  重置账户锁定计数器      30 分钟
```

::: warn 密码策略改了之后，账号不会立刻过期
`MaximumPasswordAge` 改成 90 天，只影响"下次改密码时算出的到期日"。已经存在的账号的 `pwdLastSet` 不变，所以会按"上次改密码时间 + 90 天"计算——如果某人的密码是 200 天前设的，改完策略他立刻变成"已过期"。

- 用 `Get-ADUser -Filter * -Properties PasswordLastSet` 提前找出会立即过期的账号
- 或者给一个过渡期（比如先设 180 天，一个月后再收到 90 天）
:::

### 14.6.3 配审计策略

```powershell
# 用 auditpol 在 GPO 里配（Advanced Audit Policy）
# GPO 路径：Computer Configuration → Windows Settings → Security Settings
#          → Advanced Audit Policy Configuration

# 快速验证当前审计状态
auditpol /get /category:*

# 关键项（实验必须开的）
auditpol /set /subcategory:"Logon" /success:enable /failure:enable
auditpol /set /subcategory:"Kerberos Authentication Service" /success:enable /failure:enable
auditpol /set /subcategory:"Kerberos Service Ticket Operations" /success:enable /failure:enable
auditpol /set /subcategory:"User Account Management" /success:enable /failure:enable
auditpol /set /subcategory:"Security Group Management" /success:enable /failure:enable
auditpol /set /subcategory:"Directory Service Access" /success:enable /failure:enable
auditpol /set /subcategory:"Directory Service Changes" /success:enable
```

### 14.6.4 验证组策略生效

```powershell
# ── 在一台客户端上 ────────────────────────────────────
# 先把客户端加入域（下一节做），然后：
gpupdate /force
gpresult /r

# 期望看到
#   Applied Group Policy Objects
#   ---------------------------
#       GPO-WS-Baseline
#       GPO-Domain-Baseline
#       Default Domain Policy

# ── 看具体某条设置的最终值 ────────────────────────────
gpresult /h C:\gp.html /f
# 打开 HTML，找 "Computer Details → Administrative Templates"

# ── 如果某条没生效，看 Denied 原因 ────────────────────
gpresult /r /v | Select-String "Denied"
```

::: do 做一个"优先级实测"
1. 在 `GPO-Domain-Baseline` 里设"屏幕保护超时 = 900 秒"
2. 在 `GPO-WS-Baseline` 里设"屏幕保护超时 = 300 秒"
3. `gpupdate /force` 后看客户端实际值 → 应该是 300（下层覆盖上层）
4. 现在给 `GPO-Domain-Baseline` 的链接加 **Enforced**
5. 再刷 → 应该是 900（Enforced 穿透）

这个实验做完，LSDOU 和 Enforced 就永远不会记错了。
:::

## 14.7 第六步：客户端加域与认证验证

### 14.7.1 加域

```powershell
# ── 在 WIN11-01 上 ────────────────────────────────────
# DNS 必须指向域控（否则加域报"找不到域"）
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 192.168.10.11,192.168.10.12

Add-Computer -DomainName "corp.lab" -Credential (Get-Credential CORP\Administrator) `
    -OUPath "OU=Shanghai,OU=Workstations,DC=corp,DC=lab" -Restart

# 或图形界面：sysdm.cpl → 更改 → 域 → 输入 corp.lab
```

```powershell
# ── 加域后验证 ────────────────────────────────────────
whoami /fqdn                          # 应该是 WIN11-01$@corp.lab
nltest /dsgetdc:corp.lab              # 找到的 DC 与站点
klist                                 # 应该有一张 krbtgt 的 TGT
Test-ComputerSecureChannel            # True
Get-ADComputer WIN11-01 -Properties OperatingSystem, LastLogonDate

# ── Kerberos 票据检查 ─────────────────────────────────
klist
# 期望输出
#   Cached Tickets: (1)
#   #0>     Client: WIN11-01$ @ CORP.LAB
#           Server: krbtgt/CORP.LAB @ CORP.LAB
#           KerbTicket Encryption Type: AES-256-CTS-HMAC-SHA1-96
#           Ticket Flags 0x40e10000 -> forwardable renewable initial pre_authent
#           Start Time: ...  End Time: ...  Renew Time: ...
#           Session Key Type: AES-256-CTS-HMAC-SHA1-96

# ⚠️ 如果 Encryption Type 显示 RC4-HMAC (0x17)，
#    说明 AES 没配好，去看 msDS-SupportedEncryptionTypes
```

### 14.7.2 验证 SPN 与 Kerberos 认证

```powershell
# ── 给一个服务注册 SPN（模拟 IIS）──────────────────────
# 先建一个服务账号
New-ADUser -Name "svc-web" -SamAccountName "svc-web" `
    -Path "OU=ServiceAccounts,DC=corp,DC=lab" `
    -AccountPassword (ConvertTo-SecureString "P@ssw0rd-Svc-2024!" -AsPlainText -Force) `
    -PasswordNeverExpires $true -Enabled $true

# 注册 SPN
setspn -S HTTP/web01.corp.lab svc-web
setspn -L svc-web

# ⚠️ 查重复 SPN（这会导致 KRB_AP_ERR_MODIFIED）
setspn -X -F

# ── 请求服务票据（验证 Kerberos 链路）─────────────────
# 在客户端上
$cred = Get-Credential CORP\svc-web
# 用一个简单的 LDAP 绑定来触发 Kerberos
$entry = New-Object System.DirectoryServices.DirectoryEntry(
    "LDAP://dc01.corp.lab", "CORP\svc-web", "P@ssw0rd-Svc-2024!")
$entry.Name

# 看票据
klist
# 应该多出一张 ldap/dc01.corp.lab 的服务票据
```

::: warn 实验里最值得做的一次"故意打错"
```powershell
# 1. 把 svc-web 的 SPN 删掉，但应用还在用这个账号
setspn -D HTTP/web01.corp.lab svc-web
# 2. 重启 IIS（或在客户端访问）
# 3. 客户端会收到 KRB_AP_ERR_MODIFIED 或回退到 NTLM
#    → 在事件日志里看到 4771（Kerberos 预认证失败）或 4624 的 Logon Type 3 用 NTLM
```

这个实验让你亲手体验"SPN 丢了会怎样"。生产环境里这类问题 90% 的表现是"某台服务器突然要输密码"。
:::

## 14.8 第七步：LAPS 与回收站

### 14.8.1 部署 LAPS

```powershell
# ── 扩展 schema（在架构主机上，只做一次）──────────────
Get-ADForest | Select SchemaMaster
Update-LapsADSchema -Verbose

# 验证
Get-ADObject -SearchBase (Get-ADRootDSE).SchemaNamingContext `
    -Filter { Name -eq 'msLAPS-Password' } | Select Name, schemaIDGUID

# ── 给 OU 授权（谁能读口令）──────────────────────────
Set-LapsADReadPasswordPermission `
    -Identity "OU=Workstations,DC=corp,DC=lab" `
    -AllowedPrincipals "CORP\Domain Admins"

Set-LapsADResetPasswordPermission `
    -Identity "OU=Workstations,DC=corp,DC=lab" `
    -AllowedPrincipals "CORP\Domain Admins"

# ── 配 GPO ───────────────────────────────────────────
$gpo = New-GPO -Name "GPO-LAPS"
New-GPLink -Name "GPO-LAPS" -Target "OU=Workstations,DC=corp,DC=lab"

# 策略项（工作站在本地管理，不在域内也可以）
# Computer Configuration → Administrative Templates → System → LAPS
#   Enable Local Admin Password Management = Enabled
#   Password Settings:
#     Password Length = 20
#     Password Complexity = Large letters + small letters + numbers + specials
#     Password Age (Days) = 30
#   Backup Directory Settings:
#     Backup Directory = Active Directory
#   Administrative Templates:
#     Enable password encryption = Enabled   ← 重要
```

```powershell
# ── 验证 LAPS 是否工作 ───────────────────────────────
# 在客户端上（组策略刷新生效后）
Get-LapsLocalAccount | Select AccountName, PasswordLastSet, PasswordExpirationTime
# 期望：Administrator  密码上次设置时间 = 最近  过期时间 = 30 天后

# 在域控上（管理员权限）
Get-LapsADPassword -Identity WIN11-01 -AsPlainText
# 期望：返回 ComputerName / Account / Password / PasswordUpdateTime / ExpirationTime

# 审计：谁读过口令（安全日志 4662）
Get-WinEvent -FilterHashtable @{LogName='Security'; Id=4662; StartTime=(Get-Date).AddHours(-1)} |
    Where-Object { $_.Message -match 'msLAPS-Password' } |
    Select TimeCreated, Message | Format-List
```

::: warn 扩展 schema 之前先备份
`Update-LapsADSchema` 会修改 AD 架构。虽然它可以回滚（`Update-LapsADSchema -Rollback`），但操作前：
- 确认 `Schema Admins` 组里只有必要的人
- 记录当前 schema 版本：`Get-ADObject (Get-ADRootDSE).schemaNamingContext -Properties objectVersion`
- 最好在维护窗口做（架构变更会触发全林复制）
:::

### 14.8.2 启用回收站

```powershell
# ⚠️ 检查林功能级别（必须 2008 R2 以上）
Get-ADForest | Select ForestMode

# ⚠️ 不可逆！启用后不能关闭
Enable-ADOptionalFeature -Identity 'Recycle Bin Feature' `
    -Scope ForestOrConfigurationSet -Target corp.lab -Confirm:$false

# 验证
Get-ADOptionalFeature -Filter { Name -eq 'Recycle Bin Feature' } |
    Select Name, EnabledScopes

# ── 实测：删一个人再还原 ─────────────────────────────
$u = New-ADUser -Name "TestDel" -SamAccountName "testdel" -Path "OU=Contractors,DC=corp,DC=lab" -PassThru
$guid = $u.ObjectGUID.Guid

Remove-ADObject -Identity $guid -Confirm:$false

# 立刻能查到（isDeleted = true）
Get-ADObject -Filter { isDeleted -eq $true -and Name -eq 'TestDel' } `
    -IncludeDeletedObjects -Properties WhenCreated, LastKnownParent |
    Select Name, WhenCreated, LastKnownParent

# 还原
Restore-ADObject -Identity $guid

# 验证
Get-ADUser TestDel | Select Name, Enabled, DistinguishedName
```

::: tip 回收站是"一天内能学会、一辈子受用"的东西
这个 5 分钟的实验，价值等于"省下一次 2 小时的权威恢复"。生产环境的第一天就应该开。
:::

## 14.9 第八步：证书服务（LDAPS）

### 14.9.1 装从属 CA

```powershell
# ── PKI01 上 ─────────────────────────────────────────
# IP: 192.168.10.20，DNS: 192.168.10.11,192.168.10.12
# 加入域，放在 OU=Tier0

Install-WindowsFeature -Name AD-Certificate -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Cert-Authority -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Web-Enrollment -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Online-Cert -IncludeManagementTools

# ⚠️ 实验简化：直接装企业根 CA（生产必须用"独立根 + 企业从属"）
Install-AdcsCertificationAuthority `
    -CAType EnterpriseRootCA `
    -CryptoProviderName "RSA#Microsoft Software Key Storage Provider" `
    -KeyLength 2048 `
    -HashAlgorithmName SHA256 `
    -ValidityPeriod Years -ValidityPeriodUnits 10 `
    -CACommonName "Corp-Lab-RootCA" `
    -CADistinguishedNameSuffix "CN=Corp-Lab-RootCA,CN=Certification Authorities,CN=Public Key Services,CN=Services,CN=Configuration,DC=corp,DC=lab" `
    -Force
```

```text
⚠️ 实验里用企业根是为了省事（跳过"根离线签发"的步骤）
   这个环境绝不能连到生产网络
   生产环境请回到第 9 章的五步流程
```

### 14.9.2 给域控发证书并启用 LDAPS

```powershell
# ── 复制 Web Server 模板，改名为 Corp-DC-Auth ─────────
# GUI：certsrv.msc → 证书模板 → 管理 → 右键 Web Server → 复制模板
#   - 常规：模板显示名称 = Corp-DC-Auth
#   - 主体名称：
#       从 Active Directory 信息构建  ☑
#       主体名称格式 = 完全可分辨名称（CN=...） 或 DNS 名
#       包含电子邮件名  ☐
#   - 扩展：
#       应用策略 = 服务器身份验证
#   - 请求处理：
#       允许导出私钥  ☑
#   - 颁发要求：
#       CA 证书管理器批准  ☐（要自动注册）
#   - 安全：
#       Domain Controllers = 读取 + 注册 + 自动注册
#       Domain Computers   = 读取

# ── 发布到 CA ────────────────────────────────────────
certutil -SetCATemplates +Corp-DC-Auth

# 验证
certutil -CATemplates | Select-String "Corp-DC-Auth"
```

```powershell
# ── 自动注册（GPO）──────────────────────────────────
$gpo = New-GPO -Name "GPO-Cert-AutoEnroll"
New-GPLink -Name "GPO-Cert-AutoEnroll" -Target "OU=Servers,DC=corp,DC=lab"
# 也链接到 Domain Controllers OU
New-GPLink -Name "GPO-Cert-AutoEnroll" -Target "OU=Domain Controllers,DC=corp,DC=lab"

# 策略：Computer Configuration → Policies → Windows Settings →
#       Security Settings → Public Key Policies →
#       Certificate Services Client - Auto-Enrollment
#   配置模型 = 已启用
#   ☑ 续订过期证书、更新待处理的证书，并删除吊销的证书
#   ☑ 更新使用证书模板的证书
```

```powershell
# ── 在 DC01 上验证 ──────────────────────────────────
certutil -pulse
Get-ChildItem Cert:\LocalMachine\My | Select Subject, NotAfter, Thumbprint
# 期望：CN=DC01.corp.lab（或者你配的主体名格式）
# 且 SAN 里包含 dc01.corp.lab

# ── 验证 LDAPS ──────────────────────────────────────
$tcp = New-Object System.Net.Sockets.TcpClient
$tcp.Connect("dc01.corp.lab", 636); "TCP 636: $($tcp.Connected)"; $tcp.Close()

# 用 LDAP 客户端测试 TLS
$de = New-Object System.DirectoryServices.DirectoryEntry(
    "LDAP://dc01.corp.lab:636/RootDSE", $null, $null,
    [System.DirectoryServices.AuthenticationTypes]::Secure)
"rootDSE: $($de.Properties['dnsHostName'])"

# ── 用 openssl 验证证书链（如果装了）─────────────────
# openssl s_client -connect dc01.corp.lab:636 -showcerts
```

::: warn LDAPS 不通的五个原因（按频率）
1. 证书过期
2. 证书 SAN 里没有客户端连的名字（客户端连 `corp.lab`，证书里只有 `dc01.corp.lab`）
3. 证书不是域信任的 CA 签发
4. 私钥权限不对（`NETWORK SERVICE` 读不到）
5. 客户端不信任根 CA（尤其 Java 应用）

诊断顺序：先在**域控自己**上测（排除网络），再在**域内客户端**上测（排除信任），最后在**域外/Java 客户端**上测（确认信任库）。
:::

## 14.10 第九步：监控与演练

### 14.10.1 部署健康检查（每日自动跑）

```powershell
# ── 在 DC01 上建一个计划任务 ─────────────────────────
$script = @'
$out = "C:\ADHealth\$(Get-Date -Format yyyyMMdd-HHmm).txt"
New-Item -ItemType Directory -Path C:\ADHealth -Force | Out-Null
function W($t) { $t | Tee-Object -FilePath $out -Append }

W "AD Health $(Get-Date)"
W "=== Replication ==="
repadmin /replsummary | W
W "=== FSMO ==="
netdom query fsmo | W
W "=== DCDIAG ==="
dcdiag /test:dns /q 2>&1 | Select-String "FAIL|passed" | Out-String | W
W "=== DNS Zones ==="
Get-DnsServerZone | Select ZoneName,IsPaused | Format-Table | Out-String | W
W "=== Expiring Certs (<60d) ==="
Get-ChildItem Cert:\LocalMachine\My | Where { $_.NotAfter -lt (Get-Date).AddDays(60) } |
    Select Subject,NotAfter | Format-Table | Out-String | W
'@
$script | Set-Content C:\ADHealth.ps1 -Encoding UTF8

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File C:\ADHealth.ps1"
$trigger = New-ScheduledTaskTrigger -Daily -At 07:00
Register-ScheduledTask -TaskName "AD-Health-Check" -Action $action -Trigger $trigger `
    -RunLevel Highest -User "SYSTEM"
```

### 14.10.2 断网演练：验证冗余是真的

```text
这是整个实验里最有价值的一步。

演练一：停掉 DC01（模拟主机故障）
  在 DC01 上：shutdown /r /t 0
  然后在客户端上：
    - 能否登录？（用缓存凭据，还是找 DC02）
    - nltest /dsgetdc:corp.lab 多久返回？
    - 打开共享、Outlook 是否正常？
  记录耗时 → 这就是你的实际故障恢复体验

演练二：停掉 DC01 的 DNS 服务（模拟单点）
  Stop-Service DNS -Force
  在客户端上：
    - nslookup corp.lab 是否还通？（应该走 DC02）
    - 如果客户端主 DNS 是 DC01，每次解析会慢 2 秒
  → 这解释了第 12 章的事故现象

演练三：改错一台 DC 的 DNS，看它能否自举
  在 DC02 上：
    Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 192.168.10.12
  （只指自己）
    Restart-Service DNS
    nslookup corp.lab 127.0.0.1   → 大概率失败
  → 亲眼看一次"循环依赖"，以后就不会忘

演练四：验证回收站
  删一个 OU，看子对象是否一起进回收站
  Restore-ADObject 还原，看组成员关系是否恢复

演练五：验证权威恢复（进阶，可选）
  1. 记录当前 OU=Contractors 下的对象数
  2. 做一次系统状态备份
  3. 删掉整个 OU
  4. 进 DSRM，恢复系统状态，标记权威恢复
  5. 重启，验证对象回来了
  ⚠️ 这个演练会真的覆盖数据，只在实验环境做
```

::: tip 断网演练的产出是什么
不是"验证了冗余存在"，而是三件具体的东西：
1. **故障时用户的真实体验**（登不进？慢多少？哪些应用挂？）
2. **你的操作时间**（从发现问题到确认是哪台挂的，几分钟）
3. **一堆没预料到的问题**（比如某个应用硬编码了 DC01 的 IP）

第三点最有价值。每做一次演练，就能挖出几个"原来这里是单点"。
:::

## 14.11 实验检查清单

```text
做完以下 20 项，这套环境就算"能用"了

【AD 基础】
  ☐ 两台域控，分属两个站点
  ☐ FSMO 五角色分布合理（至少 PDC 与 RID 不在同一台）
  ☐ 每台 DC 的主 DNS 指向另一台，备 DNS 指向自己
  ☐ _msdcs 区域 ReplicationScope = Forest
  ☐ 反向解析区已建
  ☐ 全局编录（GC）每台都是

【复制】
  ☐ repadmin /replsummary 全 0 失败
  ☐ 站内复制 < 30 秒（实测）
  ☐ 站间复制按计划（实测确认）
  ☐ dcdiag /test:replications 通过

【结构】
  ☐ OU 树符合设计（Employees / Servers / Workstations / Groups / Disabled）
  ☐ redirusr / redircmp 已指向正确 OU
  ☐ AGDLP 组结构已建
  ☐ ms-DS-MachineAccountQuota = 0

【策略】
  ☐ 域级密码策略已配（14 位 / 90 天 / 历史 24）
  ☐ 至少 4 个 GPO，分层链接
  ☐ Enforced 与 Block Inheritance 各实测过一次
  ☐ 高级审计策略已开

【安全与恢复】
  ☐ LAPS 已部署，能在域控上读到客户端本地管理员口令
  ☐ AD 回收站已启用，实测还原过一次
  ☐ 系统状态备份跑通一次，eseutil 检查为 Clean Shutdown

【证书】
  ☐ CA 已安装，Web Server 模板已复制并发布
  ☐ 域控已通过自动注册拿到证书
  ☐ LDAPS（636）可用

【监控】
  ☐ 健康检查脚本每日跑，输出归档
  ☐ 做过至少一次断网演练，记录了用户影响
```

## 14.12 本章小结

五条要带走：

1. **第一台域控 DNS 只能指向自己，这是唯一例外；第二台建好后立刻改成"主指对方、备指自己"。**
2. **两台域控 + 两个站点 + 一次断网演练，比读十章都有效。**
3. **LAPS 和回收站是两件"5 分钟配置、一辈子受用"的事。** 先做这两个。
4. **证书服务的价值不在"签证书"，在"让 LDAPS 和 802.1X 能用"。** 配完一定要用 636 端口实测。
5. **断网演练的产出不是"验证"，是"挖出没预料到的单点"。** 每做一次都会有一批收获。

---

## 全书结束

```text
这本书从"域控一挂，全公司都登不上电脑"开始，到这里结束。

回过头看，AD 的所有问题几乎都能归到四句话：

  ① DNS 错了，域就起不来        —— 所以第 4 章和第 12 章都在讲 DNS
  ② 时间偏了，认证就失败        —— 所以时间同步是一条铁律
  ③ 复制断了，数据就不一致      —— 所以 repadmin 要会用
  ④ 权限给多了，就等于没给      —— 所以 Tier 模型和 DCSync 审计是重点

AD 不是一个服务，是一套认证基础设施。
它的每个组件都不复杂，复杂的是它们之间的依赖顺序。
把这四句话记住，遇到新问题的时候，往这四个方向想，基本都能收敛。
```

```text
下一步可以往哪走

  横向
    - 《Linux 与云原生运维手册》：AD 之外的另一半世界
    - 《网络安全与边界防御》：AD 只是内网的一部分
    - 《混沌工程与演练体系》：把断网演练做成常态

  纵向
    - Entra ID（云上的"另一个 AD"）：混合身份、条件访问、PIM
    - AD CS 的深入：OCSP、NDES、智能卡、证书模板的 ACL
    - AD 安全攻防：BloodHound、Rubeus、Mimikatz 与对应的检测

  实践
    - 在真实环境做一次完整的 AD 健康评估（用第 13 章的脚本）
    - 建立特权访问管理流程（PAW + PAM）
    - 把季度断网演练写进运维日历
```
