<!-- part: 三、域控的部署与复制 -->
# 第 5 章　域控部署、FSMO、只读域控与全局编录

> 域控部署看起来很简单：装角色、提升。但几个关键决策会决定这套 AD 未来三年的稳定性：装几台、放在哪、是不是 GC、要不要 RODC、FSMO 在谁身上。这一章逐个讲。

## 5.1 装几台：从"两台"说起

### 5.1.1 为什么至少两台

```
一台域控：
  · 它挂了，整个域不可用（只能用缓存凭据）
  · 升级、重启、打补丁 = 全公司停机
  · 备份恢复期间 = 全公司停机

两台域控：
  · 一台维护时另一台能服务
  · 但注意：不是"主备"，是"双活"（两台都在服务）
```

### 5.1.2 域控数量的经验公式

```
按用户数：
  < 500 人     → 2 台
  500–2000     → 2–3 台
  2000–10000   → 每 2000–3000 人一台，至少 2 台
  > 10000      → 按站点分布，每个站点至少 1 台（或 RODC）

按站点：
  每个有终端用户的站点 → 至少 1 台（否则跨广域网认证）
  · 如果站点 < 50 人，可以用 RODC
  · 如果站点没有可信的物理安全，用 RODC

按负载：
  一台域控能承受的 LDAP 查询量约 5000–10000 次/秒（视硬件）
  超过时增加域控，或用 RODC 分担读
```

::: warn "多装几台"不是免费的
每台域控都：
- 存全量域数据（10 万用户约 3–5 GB）
- 参与复制（增加复制流量和复杂度）
- 需要独立备份、监控、打补丁
- 增加"某台出问题"的概率

**2–4 台是绝大多数公司的甜点区。** 超过 6 台就要认真评估收益了。
:::

### 5.1.3 虚拟机还是物理机

| 维度 | 虚拟机 | 物理机 |
|---|---|---|
| 成本 | 低 | 高 |
| 恢复速度 | 快（快照/克隆） | 慢 |
| 时间同步 | ⚠️ 需关闭宿主机的同步 | 正常 |
| USN 回滚风险 | ⚠️ **有** | 无 |
| 性能 | 通常够用 | 更好 |
| 适用 | 中小规模，2–4 台 | 大规模、单点关键的 PDC |

::: warn 虚拟化域控的四个铁律
1. **必须关闭宿主机的时间同步集成**（Hyper-V 的"时间同步"集成服务）。否则域控时间会跟着宿主机跳，破坏 Kerberos。
2. **不能用快照回滚来"恢复"域控**。会导致 USN 回滚，其他域控拒绝复制，甚至把整个域的复制搞坏。
3. **不能克隆域控**（除非用 Hyper-V 的"域控克隆"功能，且源域控支持）。
4. **同一台宿主机上不要放两台域控**。宿主机挂了，两台一起挂——这就是第 0 章那个事故。
:::

## 5.2 部署一个新域控

### 5.2.1 前置检查

```powershell
# ═══ 1. 系统版本和补丁 ═══
(Get-CimInstance Win32_OperatingSystem) | Select-Object Caption, Version, BuildNumber

# ═══ 2. 主机名和 IP（静态，不要 DHCP）═══
Get-NetIPConfiguration | Select-Object InterfaceAlias, IPv4Address, IPv4DefaultGateway

# ═══ 3. DNS 指向现有域控（关键！）═══
# 新域控在提升前，必须能解析域
Resolve-DnsName corp.example.com
nltest /dsgetdc:corp.example.com

# ═══ 4. 时间同步 ═══
w32tm /query /status
w32tm /resync

# ═══ 5. 磁盘空间 ═══
# NTDS 数据库：用户数 × 50 KB 估算
# SYSVOL：至少 5 GB
# 日志：至少 2 GB
Get-PSDrive C | Select-Object Name, @{n='FreeGB';e={[math]::Round($_.Free/1GB,1)}}

# ═══ 6. 防病毒排除项 ═══
# 必须排除（否则会出现复制问题和性能问题）：
#   C:\Windows\NTDS
#   C:\Windows\SYSVOL
#   C:\Windows\System32\ntfrs.exe
```

### 5.2.2 部署步骤

```powershell
# ═══ 1. 安装 AD DS 角色 ═══
Install-WindowsFeature -Name AD-Domain-Services -IncludeManagementTools

# 如果同时要装 DNS
Install-WindowsFeature -Name DNS -IncludeManagementTools

# ═══ 2. 提升为额外域控（推荐用无人值守方式）═══
$safeModePwd = ConvertTo-SecureString "YourDSRMPassword!" -AsPlainText -Force

Install-ADDSDomainController `
  -DomainName "corp.example.com" `
  -Credential (Get-Credential "CORP\Administrator") `
  -SiteName "Beijing-HQ" `
  -InstallDns `
  -SafeModeAdministratorPassword $safeModePwd `
  -DatabasePath "C:\Windows\NTDS" `
  -LogPath "C:\Windows\NTDS" `
  -SysvolPath "C:\Windows\SYSVOL" `
  -NoRebootOnCompletion:$false `
  -Force

# 系统会自动重启
```

::: warn DSRM 密码是最后的救命通道
DSRM（Directory Services Restore Mode）密码在提升时设置，之后几乎不会用到——直到你需要做权威恢复或修复数据库时。

**必须做两件事**：
1. 记录到一个安全的地方（密码管理器 / 保险柜），不要只存在某个人脑子里
2. 知道怎么改它：

```powershell
# 修改 DSRM 密码
$pwd = ConvertTo-SecureString "NewDSRM!" -AsPlainText -Force
Set-ADAccountPassword -Identity krbtgt -NewPassword $pwd -Server DC01
# 注意：DSRM 密码存在 SAM 里，用 ntdsutil 改更准确：
ntdsutil
# set dsrm password
# reset password on server null
# <输入密码>
# q
# q
```
:::

### 5.2.3 提升后的验证清单

```powershell
# ═══ 1. 域控列表 ═══
Get-ADDomainController -Filter * |
  Select-Object Name, Site, OperatingSystem, IsGlobalCatalog, IsReadOnly, Enabled

# ═══ 2. DNS 注册是否成功 ═══
Resolve-DnsName "_ldap._tcp.dc._msdcs.corp.example.com" -Type SRV
# 应该包含新域控

# ═══ 3. Netlogon 是否成功注册 ═══
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='NETLOGON'; Id=5719,5774} -MaxEvents 5
# 有 5719/5774 说明有问题

# ═══ 4. 复制是否正常 ═══
repadmin /replsummary
repadmin /showrepl -csv | ConvertFrom-Csv |
  Where-Object { [int]$_.'Number of Failures' -gt 0 } |
  Select-Object 'Destination DSA', 'Source DSA', 'Naming Context', 'Number of Failures'

# ═══ 5. SYSVOL 是否复制完成 ═══
# 必须看到 "SYSVOL shared is ready"
Get-WinEvent -LogName "DFS Replication" -MaxEvents 20 |
  Where-Object { $_.Message -match "SYSVOL|initial replication" } |
  Select-Object TimeCreated, Id, Message

# 或者直接看共享
net share SYSVOL
dfsrdiag ReplicationState /member:<新域控>

# ═══ 6. 全局编录和 time service ═══
Get-ADDomainController -Identity NEWDC01 |
  Select-Object Name, IsGlobalCatalog, OperationMasterRoles

# ═══ 7. dcdiag 全面检查 ═══
dcdiag /v /c /d /e /s:NEWDC01 | Out-File C:\temp\dcdiag-newdc.txt
Select-String -Path C:\temp\dcdiag-newdc.txt -Pattern "failed|error" -CaseSensitive:$false
```

::: tip 一句话记住
**新域控部署完，等 `SYSVOL shared is ready` 才能算完成。** 在此之前，如果主域控挂了，新域控无法提供组策略，客户端会报"组策略处理失败"。
:::

## 5.3 FSMO：五个"不能多主"的角色

### 5.3.1 为什么需要 FSMO

AD 大部分操作是多主的（任何域控都能改），但有五个操作**必须只有一个域控负责**，否则会冲突。这五个就是 FSMO（Flexible Single Master Operations）。

```
林级（全林只有一个）：
  · Schema Master        架构主机
  · Domain Naming Master 域命名主机

域级（每个域各有一个）：
  · PDC Emulator         PDC 模拟器
  · RID Master           RID 主机
  · Infrastructure Master 基础结构主机
```

```powershell
# ═══ 查看 FSMO 角色持有者 ═══
netdom query fsmo
# 或
Get-ADForest | Select-Object SchemaMaster, DomainNamingMaster
Get-ADDomain | Select-Object PDCEmulator, RIDMaster, InfrastructureMaster

# ═══ 查看某台域控是否持有角色 ═══
Get-ADDomainController -Filter * |
  Select-Object Name, OperationMasterRoles
```

### 5.3.2 五个角色分别管什么

**Schema Master**：唯一能修改 Schema 的域控。

```
影响：一年用不到一次（除非装 Exchange/Skype/SCCM）
故障时：不影响日常认证，但无法扩展 Schema
注意：只在需要改 Schema 时才重要
```

**Domain Naming Master**：唯一能添加/删除域和林信任的域控。

```
影响：建新域、删域、建林信任时用
故障时：不影响日常，但无法建新域
注意：必须是一台 GC（全局编录）
```

**PDC Emulator**：最重要的角色。

```
职责：
1. 密码变更的"权威"：密码改了先写 PDC，其他域控从这里复制
   → PDC 不可用 = 改密码后立即登录失败（复制延迟）
2. 账户锁定计数：锁定状态以 PDC 为准
   → PDC 不可用 = 账户锁定行为不一致
3. 时间源：全林的权威时间源
   → PDC 时间错 = Kerberos 全面失败
4. 组策略的"新特性"：某些 GPO 功能（如 GPO 的"上次修改"）优先读 PDC
5. 兼容老系统：NT4 时代的 API 请求

故障影响：最大。密码、锁定、时间三个都受影响。
```

::: warn PDC 模拟器是最应该配最好的机器
如果只能给一台域控加资源（CPU、内存、SSD），给 PDC。因为它承担了密码变更、账户锁定、时间同步三个高频且关键的功能。
:::

**RID Master**：分配 RID 池。

```
RID 是什么：SID 的最后一段
  S-1-5-21-<域SID>-<RID>
  例：S-1-5-21-3623811015-3361044348-30300820-1013

每个域控有一个 RID 池（默认 500 个）
用完了要向 RID Master 申请新的
如果 RID Master 不可用：
  · 域控继续用剩余的池
  · 池用完后就【无法创建新对象】
  · 报错："The RID master is unavailable"
```

**Infrastructure Master**：维护跨域的引用（如"域 A 的用户是域 B 的组的成员"）。

```
关键规则：
  · 在多域环境里，Infrastructure Master 不能是 GC
  · 在单域环境里，所有域控都是 GC，这个角色实际无作用
  → 所以单域环境不用管它
```

```powershell
# ═══ 检查 Infrastructure Master 是否是 GC（多域环境下的错误配置）═══
$im = (Get-ADDomain).InfrastructureMaster
Get-ADDomainController -Identity $im | Select-Object Name, IsGlobalCatalog
# 多域环境：IsGlobalCatalog 应该是 False
```

### 5.3.3 FSMO 放置原则

```
推荐布局（单域，3 台域控）：

DC01（总部，最强）：Schema Master + Domain Naming Master + RID Master + Infrastructure Master
DC02（总部）：    PDC Emulator
DC03（分部）：    无 FSMO

理由：
· 把 PDC 单独放，避免它和其他角色争资源
· 其他四个角色负载很低，放一起没关系
· 必须有文档记录，且监控每个角色的持有者
```

::: warn 单域环境下的一种常见错误
"把五个角色分散到五台域控，这样风险分散。"

这反而增加了复杂度：五个角色都可能因为某台机器故障而需要转移，而且转移过程有风险。**实力不足时，集中放置 + 好的监控 + 明确的转移流程，比分散更安全。**
:::

### 5.3.4 转移（Graceful）vs 抢占（Seize）

**转移（Transfer）**：原持有者还在，正常交接。

```powershell
# ═══ 转移单个角色（推荐用 PowerShell）═══
Move-ADDirectoryServerOperationMasterRole -Identity DC02 `
  -OperationMasterRole PDCEmulator

# ═══ 转移多个角色 ═══
Move-ADDirectoryServerOperationMasterRole -Identity DC02 `
  -OperationMasterRole SchemaMaster, DomainNamingMaster, RIDMaster, InfrastructureMaster

# ═══ 交互式转移（会提示确认）═══
Move-ADDirectoryServerOperationMasterRole -Identity DC02 `
  -OperationMasterRole PDCEmulator -Confirm
```

**抢占（Seize）**：原持有者已经不可用，强制拿走。

```powershell
# ═══ 抢占（危险！只有在原持有者永久不可用时才做）═══
Move-ADDirectoryServerOperationMasterRole -Identity DC02 `
  -OperationMasterRole PDCEmulator -Force

# -Force 参数就是"抢占"语义
```

::: warn 抢占后必须做的事
1. **绝对不要**把原来的域控再上线上来（它的 FSMO 记录还是"我是持有者"，会造成双主冲突）
2. 如果必须上线，先做元数据清理，或者重装
3. 抢占后立即做一次完整复制检查 `repadmin /syncall /AdeP`
4. 记录下来：什么时候、为什么抢占、谁批准的

**抢占 RID Master 是最危险的**：可能导致 SID 重复。抢占后要检查所有域控的 RID 池状态：

```powershell
# 检查 RID 池
dcdiag /test:ridmanager /v
# 或
Get-ADDomain | Select-Object RIDMaster
```

:::

### 5.3.5 FSMO 故障的影响矩阵

| 角色 | 挂了会怎样 | 紧急程度 | 可以撑多久 |
|---|---|---|---|
| Schema Master | 无法改 Schema | 低 | 无限（除非要装新产品） |
| Domain Naming Master | 无法建/删域、无法建林信任 | 低 | 无限 |
| **PDC Emulator** | 密码变更延迟、锁定不一致、时间源失效 | **高** | 几小时（视密码变更频率） |
| RID Master | 各域控用完 500 个 RID 后无法建新对象 | 中 | 几天（视对象创建频率） |
| Infrastructure Master | 跨域组引用不更新 | 低（单域无影响） | 无限 |

```powershell
# ═══ 检查 RID 池剩余量（提前预警）═══
dcdiag /test:ridmanager /v | Select-String "available RID"

# 或更精确：
Get-ADDomainController -Filter * | ForEach-Object {
    $dc = $_.Name
    # 每个域控的 RID 池状态在注册表里不好读，用 dcdiag
    dcdiag /s:$dc /test:ridmanager /v |
      Select-String "RID Pool"
}
```

## 5.4 全局编录（GC）

### 5.4.1 GC 什么时候必须

```
必须部署 GC 的场景：
1. 多域环境（跨域查询、UPN 登录、组成员解析）
2. 使用 Exchange（必须 GC）
3. 应用需要"全林搜索"
4. 使用 UPN 登录（zhangsan@corp.example.com 这种格式）

单域环境：
  · 所有域控默认都是 GC
  · 不用特别考虑
  · 但注意：GC 端口 3268/3269 会额外消耗资源
```

```powershell
# ═══ 查看/设置 GC ═══
Get-ADDomainController -Filter * | Select-Object Name, IsGlobalCatalog

# 设置
Set-ADDomainController -Identity DC03 -IsGlobalCatalog $true
# 或
$dc = Get-ADDomainController -Identity DC03
$dc | Set-ADObject -Replace @{options=$dc.options -bor 1}
```

::: warn 不要把所有域控都设为 GC（多域环境）
在多域环境里，如果所有域控都是 GC：
- **Infrastructure Master 会失效**（它会以为自己能看到所有数据，不更新引用）
- 组成员解析会出错

**正确做法**：至少留一台不是 GC 的域控，把 Infrastructure Master 放在它身上。
:::

### 5.4.2 GC 端口

```
389  → LDAP（本域数据）
636  → LDAPS（本域数据，加密）
3268 → GC LDAP（全林部分属性）
3269 → GC LDAPS（全林部分属性，加密）
```

```powershell
# ═══ 测试 GC 查询 ═══
# 连 3268 端口查询，能查到全林对象
$root = New-Object System.DirectoryServices.DirectoryEntry("GC://dc01:3268/DC=corp,DC=example,DC=com")
$searcher = New-Object System.DirectoryServices.DirectorySearcher($root)
$searcher.Filter = "(objectClass=user)"
$searcher.PageSize = 100
($searcher.FindAll()).Count
```

## 5.5 只读域控（RODC）

### 5.5.1 RODC 是什么

RODC 是一个"只读副本"：它存全量数据，但**不接受写操作**，写入请求会被转发到可写域控。

```
RODC 的特性：
1. 只读（除了它自己的"可复制读写分区"，如 DNS 的某些记录）
2. 不缓存其他用户的密码（默认只缓存它自己"授权"的那些）
3. 可以部署在没有物理安全的地方（被盗也无法提权）
4. 可以"密码复制策略"（Password Replication Policy）控制它缓存谁的凭据
```

### 5.5.2 RODC 适合什么场景

| 场景 | 适合 RODC 吗 | 理由 |
|---|---|---|
| 分公司，物理安全差 | ✅ 适合 | 被盗也无法用它的数据攻击域 |
| 分公司，只有几个人 | ✅ 适合 | 成本低（不必给完整域控） |
| 分支机构，网络不稳定 | ✅ 适合 | 本地缓存认证 |
| 数据中心内的域控 | ❌ 不适合 | 不需要，且有性能损失 |
| 需要支持写操作的应用 | ❌ 不适合 | 写入要转发，延迟大 |
| 需要 FSMO 角色 | ❌ 不能 | RODC 无法持有 FSMO |

::: warn RODC 最大的坑：密码复制策略
RODC 不缓存所有用户的密码，只缓存"密码复制策略"允许的那些。

```powershell
# ═══ 查看 RODC 的密码复制策略 ═══
Get-ADDomainControllerPasswordReplicationPolicy -Identity RODC01 -Allowed
Get-ADDomainControllerPasswordReplicationPolicy -Identity RODC01 -Denied

# 默认：
#   Allowed: Allowed RODC Password Replication Group（空组）
#   Denied:  Denied RODC Password Replication Group
#            （包含 Domain Admins、Enterprise Admins、krbtgt 等高危账户）
```

**如果某个用户从来没被允许缓存，他去分公司出差时，认证会转发到总部的可写域控**——跨广域网，慢，而且如果 VPN 不通就登不进去。

正确做法：把分公司的常用员工加入"Allowed RODC Password Replication Group"。
:::

### 5.5.3 部署 RODC

```powershell
# ═══ 前置：在主域控上预创建 RODC 账户 ═══
# 必须做，否则 RODC 提升时会找不到授权

Add-ADDSReadOnlyDomainControllerAccount `
  -DomainControllerAccountName "RODC01" `
  -DomainName "corp.example.com" `
  -SiteName "Shanghai-Branch" `
  -DelegatedAdministratorAccountName "CORP\sh_admin" `
  -Credential (Get-Credential "CORP\Administrator") `
  -AllowPasswordReplicationAccountName @("CORP\Shanghai-Users","CORP\Allowed RODC Password Replication Group") `
  -DenyPasswordReplicationAccountName @("CORP\Denied RODC Password Replication Group")

# ═══ 在 RODC 机器上提升 ═══
Install-ADDSReadOnlyDomainControllerAccount ... # 用图形界面或：
Install-ADDSDomainController `
  -DomainName "corp.example.com" `
  -SiteName "Shanghai-Branch" `
  -ReadOnlyReplica `
  -Credential (Get-Credential "CORP\Administrator") `
  -InstallDns `
  -SafeModeAdministratorPassword $safeModePwd
```

### 5.5.4 RODC 的运维差异

```powershell
# ═══ 1. RODC 上的操作会被转发 ═══
# 在 RODC 上创建用户 → 实际在可写域控上创建
# 如果 RODC 和可写域控之间的网络断了 → 创建失败

# ═══ 2. 密码缓存状态 ═══
# 查某个用户是否被 RODC 缓存
Get-ADDomainControllerPasswordReplicationPolicyUsage -Identity RODC01 `
  -RevealedAccounts

# ═══ 3. 预填充缓存（用户出差前手动缓存密码）═══
# 让用户在 RODC 上登录一次即可

# ═══ 4. RODC 的凭据被泄露后的处理 ═══
# RODC 可以被"重置密码"，只影响它缓存过的账户
# 在 ADUC 里找到 RODC 计算机对象 → 右键 → 重置账户密码
```

## 5.6 域控的日常维护

### 5.6.1 补丁策略

```
域控补丁的原则：
1. 不要在所有域控上同时打补丁
2. 先在"非 PDC、非 FSMO"的域控上打
3. 观察 24–48 小时，确认无异常
4. 再打 PDC 和其他角色持有者
5. 最后打 Schema Master

补丁窗口的选择：
· 避开密码变更高峰（早 8–9 点、晚 6–7 点）
· 避开备份窗口
· 避开业务高峰

必须测试的补丁类型：
· 影响 LSASS 的（可能导致认证失败）
· 影响 NTDS 的（可能导致复制问题）
· 影响 Netlogon 的（这是经典事故源，如 CVE-2020-1472）
```

```powershell
# ═══ 查看已安装的补丁 ═══
Get-HotFix | Sort-Object InstalledOn -Descending | Select-Object -First 10

# ═══ 查看是否有待重启的补丁 ═══
# 检查注册表
Test-Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired"
# 或
Get-WindowsUpdate -IsInstalled | Where-Object { $_.RebootRequired }
```

### 5.6.2 备份

```powershell
# ═══ 系统状态备份（包含 NTDS、SYSVOL、注册表、证书服务）═══
# 需要安装 Windows Server Backup 功能
Install-WindowsFeature Windows-Server-Backup

# 备份到专门的卷（不能备份到系统卷）
wbadmin start systemstatebackup -backuptarget:E: -quiet

# ═══ 验证备份是否可恢复 ═══
wbadmin get versions -backuptarget:E:

# ═══ 从备份恢复（进入 DSRM）═══
# 1. 重启，按 F8，选"目录服务还原模式"
# 2. 用 DSRM 密码登录
# 3. 执行恢复
wbadmin start systemstaterecovery -version:12/03/2026-02:00 -authsysvol -quiet
```

::: tip 备份不是"做了就行"，要验证
**每季度做一次恢复演练**，哪怕只是恢复到一台测试虚拟机：
1. 从备份恢复 NTDS
2. 启动到 DSRM
3. 检查数据库完整性 `ntdsutil → files → info`
4. 验证能作为域控启动

没有验证的备份，等于没有备份。
:::

### 5.6.3 监控什么

```powershell
# ═══ 域控必监控的 10 个指标 ═══

# 1. 复制状态（最主要）
repadmin /replsummary

# 2. 磁盘空间（第 0 章那个事故的原因）
Get-PSDrive C | Select-Object @{n='FreeGB';e={[math]::Round($_.Free/1GB,1)}}

# 3. NTDS 数据库大小和碎片
Get-Item C:\Windows\NTDS\ntds.dit | Select-Object Length

# 4. LSASS 内存（泄漏会拖慢认证）
Get-Process lsass | Select-Object WorkingSet64

# 5. 时间偏差
w32tm /stripchart /computer:<PDC> /samples:1 /dataonly

# 6. DNS 客户端事件（5719/5774）
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='NETLOGON'; Id=5719,5774} -MaxEvents 1

# 7. Kerberos 失败率
(Get-WinEvent -FilterHashtable @{LogName='Security'; Id=4771; StartTime=(Get-Date).AddHours(-1)}).Count

# 8. LDAP 查询延迟
#    性能计数器：NTDS → LDAP Search Time

# 9. 连接数
(Get-NetTCPConnection -LocalPort 389 -State Established).Count

# 10. SYSVOL 复制延迟
dfsrdiag ReplicationState /member:<DC>
```

## 5.7 一个真实的部署错误

### 5.7.1 情况

某公司在两个城市各部署了域控：北京 2 台、上海 1 台。上海只有 1 台。

某天上海机房的网络设备故障，上海那台域控离线 4 小时。期间：

```
· 上海 200 个员工：新登录失败（缓存用完了）
· 已登录的人：访问共享盘失败
· 上海的分公司经理："我们整个办公室瘫痪了"
```

### 5.7.2 复盘

```
问题不在"上海只有 1 台域控"，而在：
1. 上海没有自己的 DNS（指向北京的域控）
   → 上海域控挂了，上海的客户端连 DNS 都查不到
2. 缓存凭据只设了 5 次
   → 用户很快用完
3. 没有"降级方案"（比如临时 DNS、临时只读域控）
```

### 5.7.3 改进

```powershell
# 1. 上海增加第二台域控（或至少一台 RODC）
# 2. 上海域控上装 DNS 角色，客户端 DNS 指向本地
Install-WindowsFeature DNS -IncludeManagementTools

# 3. 提高缓存凭据次数（从 5 到 10）
#    组策略：计算机配置 → 策略 → Windows 设置 → 安全设置
#             → 本地策略 → 安全选项
#             → "交互式登录: 可缓存的以前的登录次数" = 10

# 4. 增加"域控不可用"的告警
```

## 5.8 本章小结

五条要带走：

1. **至少两台，但不要超过 4–6 台**。虚拟机部署要遵守四条铁律（关时间同步、不回滚快照、不克隆、不同宿主机）。
2. **PDC 模拟器是最重要的 FSMO 角色**（密码、锁定、时间），资源应该给最好的机器。
3. **抢占 FSMO 后绝不能让原持有者再上线**，必须先元数据清理或重装。
4. **多域环境里至少留一台非 GC 的域控**，Infrastructure Master 放在它身上。
5. **RODC 的密码复制策略必须配**，否则出差的人登不进去。

下一章讲复制：KCC 怎么算拓扑、桥头服务器是什么、复制断了怎么查。
