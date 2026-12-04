<!-- part: 三、域控的部署与复制 -->
# 第 6 章　站点与复制：KCC、桥头服务器与复制故障排查

> AD 的复制不是"广播"，是"拓扑"。KCC（知识一致性检查器）算出一张图，然后按这张图推数据。这张图算错了，数据就慢；通道断了，数据就停。这一章讲怎么读这张图，以及复制断了怎么查。

## 6.1 复制的三个层次

### 6.1.1 站内复制 vs 站间复制

| 维度 | 站内复制（Intra-Site） | 站间复制（Inter-Site） |
|---|---|---|
| 触发方式 | 变更通知（change notification） | 按计划 |
| 延迟 | 秒级（约 15 秒通知 + 复制） | 分钟级（默认 180 分钟 / 15 分钟最小） |
| 传输 | RPC over IP | IP 或 SMTP（SMTP 已不推荐） |
| 压缩 | ❌ 不压缩 | ✅ 压缩（约 10:1） |
| 拓扑 | 环形（ring）+ 优化 | 由站点链接定义 |
| 数据 | 全量复制 | 全量复制（但压缩） |

```powershell
# ═══ 站内复制的通知机制 ═══
# 一台域控改了数据，会在 15 秒内通知它的复制伙伴
# 这个 15 秒可以在注册表里改：
Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\NTDS\Parameters" |
  Select-Object "Replicator notify pause after modify (secs)"
# 默认 15（秒）

# ═══ 站内复制的"环形拓扑" ═══
# 3 台域控：A → B → C → A（环）
# 任何一台改了数据，通过环传到所有其他（最多 2 跳）
```

::: tip 一句话记住
**站内是"秒级、不压缩"，站间是"分钟级、压缩"。** 所以跨站点的"创建用户后立刻去另一个站点查"会查不到——这是设计如此，不是 bug。
:::

### 6.1.2 复制的内容：哪些分区复制到哪

| 分区 | 复制范围 | 复制方式 |
|---|---|---|
| **Schema** | 全林所有域控 | 站内通知 + 站间计划 |
| **Configuration** | 全林所有域控 | 站内通知 + 站间计划 |
| **Domain**（本域） | 本域所有域控 | 站内通知 + 站间计划 |
| **DomainDnsZones** | 本域所有域控 | 同 Domain |
| **ForestDnsZones** | 全林所有域控 | 同 Configuration |
| **GC 的 PAS** | 所有 GC | 通过 GC 复制（特殊的部分属性复制） |

```powershell
# ═══ 查看一个域控的所有复制伙伴 ═══
Get-ADReplicationPartnerMetadata -Target DC01.corp.example.com |
  Select-Object Partition, Partner, LastReplicationSuccess, LastReplicationResult,
    @{n='Interval';e={$_.ReplicationFrequencySec}} |
  Format-Table -AutoSize
```

## 6.2 KCC：拓扑是怎么算出来的

### 6.2.1 KCC 在做什么

```
KCC（Knowledge Consistency Checker）每 15 分钟运行一次，做三件事：

1. 站内：为每台域控生成"入站复制伙伴"
   → 目标是保证任意两台之间最多 3 跳
   → 通常形成环形 + 少量捷径

2. 站间：根据站点链接计算"桥头服务器"
   → 每个站点选 1–2 台域控作为"进出该站点的代表"
   → 站间复制只在桥头之间进行

3. 验证：检查所有分区是否可达
   → 发现不可达时生成事件（1566、1311、1863 等）
```

```powershell
# ═══ 手动触发 KCC（排查复制拓扑问题时用）═══
repadmin /kcc DC01

# ═══ 查看 KCC 算出的连接对象 ═══
Get-ADReplicationConnection -Filter * |
  Select-Object Name,
    @{n='From';e={$_.ReplicateFromDirectoryServer.Split(',')[1] -replace 'CN=',''}},
    @{n='To';e={$_.ReplicateToDirectoryServer}}
```

### 6.2.2 站内拓扑的样子

3 台域控的典型拓扑：

```
     DC01 ──────→ DC02
       ↑             │
       │             ↓
       └────────── DC03

每台有两种伙伴：
  · 入站（Inbound）：谁会复制给我
  · 出站（Outbound）：我会复制给谁

DC01: in←DC03, out→DC02
DC02: in←DC01, out→DC03
DC03: in←DC02, out→DC01
```

**这个环形拓扑的意义**：任何一台改数据，2 跳内所有域控都拿到。**不需要每台之间都连**（全互联等于 N² 条连接）。

### 6.2.3 桥头服务器（Bridgehead）

```
站点 A（北京，3 台域控）          站点 B（上海，2 台域控）
  DC01  DC02  DC03                    DC04  DC05

站间复制只在桥头之间进行：
  DC01 (BH) ←────────────→ DC04 (BH)
                 站点链接

KCC 每个站点选 1 台作为桥头（也可手动指定多台做冗余）
```

```powershell
# ═══ 查看/设置桥头服务器 ═══
# 默认是 KCC 自动选择（首选"第一个成为域控的"）
# 可以手动指定：AD 站点和服务 → 站点 → Servers → NTDS Settings → 属性
#   "桥头服务器"勾选

# PowerShell 查看
Get-ADReplicationSite -Filter * | Select-Object Name
Get-ADDomainController -Filter * | Select-Object Name, Site, IsGlobalCatalog,
  @{n='Bridgehead';e={
    (Get-ADObject -Identity $_.DistinguishedName -Properties bridgeheadTransportList).bridgeheadTransportList
  }}
```

::: warn 桥头服务器是"每个站点"的冗余点
如果一个站点只有 1 台桥头，它挂了 → 这个站点和外界**完全断掉复制**（虽然本地还能认证）。

**建议**：重要站点手动指定 2 台桥头（KCC 也会在检测到故障时自动切换，但有延迟）。

```powershell
# 手动指定桥头（通过 ADSI 或 AD 站点和服务）
# 或者在站点链接上配 "Inter-Site Transport" 的故障转移
```
:::

## 6.3 复制排障：三个命令和四个事件

### 6.3.1 `repadmin /replsummary`：第一眼

```powershell
repadmin /replsummary

# 输出示例：
# Replication Summary Start Time: 2026-12-03 14:22:01
#
# Beginning data collection for replication summary, this may take awhile:
#   .....
#
# Source DSA          largest delta    fails/total %%   error
# DC01                 12m:03s            0 /   5    0
# DC02                 45m:11s            2 /   5   40  (8524) The DSA operation is unable to proceed...
# DC03                 <never>            5 /   5  100  (1256) The remote system is not available...
#
# Destination DSA     largest delta    fails/total %%   error
# DC01                 12m:03s            0 /   5    0
# DC02                 45m:11s            2 /   5   40  (8524) ...
# DC03                 <never>            5 /   5  100  (1256) ...

# 三个关键信息：
# 1. largest delta：最长多久没复制成功（超过 60 分钟就该查了）
# 2. fails/total：失败率
# 3. error code：具体原因
```

```powershell
# ═══ 只看失败的 ═══
repadmin /replsummary /csv | ConvertFrom-Csv |
  Where-Object { [int]$_.'fails/total'.Split('/')[0] -gt 0 } |
  Format-Table
```

### 6.3.2 `repadmin /showrepl`：逐个看

```powershell
repadmin /showrepl DC01 /csv | ConvertFrom-Csv |
  Where-Object { $_.'Last Failure Status' -ne '0' } |
  Select-Object 'Destination DSA', 'Source DSA', 'Naming Context',
    'Number of Failures', 'Last Failure Status', 'Last Failure Time',
    'Last Success Time' |
  Format-Table -AutoSize
```

```
常见的 Last Failure Status：
  8451  复制操作发生错误（网络、DNS）
  8452  目标对象太忙，稍后重试
  8524  目标域控有 DNS 查找错误
  8526  目标域控 RPC 服务不可用（防火墙）
  8606  源域控没有足够的属性（schema 不同步）
  8614  源域控不支持请求的复制类型（版本问题）
  1256  远程系统不可用
  1722  RPC 服务器不可用
```

### 6.3.3 `repadmin /showchanges`：强制检查一致性

```powershell
# ═══ 对比两台域控的差异 ═══
repadmin /showchanges DC01 DC02 "DC=corp,DC=example,DC=com"

# ═══ 强制从指定源复制 ═══
repadmin /replicate DC02 DC01 "DC=corp,DC=example,DC=com"

# ═══ 全林强制同步（谨慎，会突然产生大量流量）═══
repadmin /syncall /AdeP
#   /A 所有分区
#   /d 识别（只在内存里执行，不真的复制）
#   /e 企业级（全林）
#   /P 推模式（从源推出去）
```

### 6.3.4 四个关键事件 ID

```powershell
# ═══ 在 Domain Controller 上查 ═══
$start = (Get-Date).AddHours(-24)
Get-WinEvent -FilterHashtable @{
    LogName='Directory Service';
    Level=2;      # Error
    StartTime=$start
} -MaxEvents 50 | Select-Object TimeCreated, Id, Message | Format-List
```

| 事件 ID | 含义 | 处理 |
|---|---|---|
| **1311** | KCC 无法找到复制伙伴（某分区不可达） | 查站点链接、桥头、网络 |
| **1566** | 复制失败（通用） | 查具体 error code |
| **1863** | 与某伙伴的复制持续失败 | 该伙伴永久不可用，做元数据清理 |
| **1988** | 检测到复制不一致（被"粘滞"的删除） | 用 `repadmin /removelingeringobjects` |
| **2042** | 长时间未复制（tombstone lifetime 内） | 复制已过期，可能需要强制降级/恢复 |
| **2095** | 上次复制后一直没成功 | 同 2042 |

::: warn 2042 和 1988 是最严重的两个
**2042**（Replication has been blocked...）意味着：某台域控超过 **tombstone lifetime（默认 180 天）** 没复制成功。它的数据已经"过期"了，**唯一的修复方式是删除它并重新提升**。

**1988**（Lingering object）意味着：删除操作在某台域控上没生效，那个对象还在。如果它超过 tombstone lifetime，就会变成"僵尸对象"，出现在查询结果里但打不开。

这两个都是**早期不处理、后期只能重装**的问题。所以复制监控必须做到"超过 1 小时没成功就告警"。
:::

## 6.4 复制故障的五类原因

### 6.4.1 原因一：网络/防火墙

```powershell
# ═══ 域控之间必须通的端口 ═══
#   135/TCP   RPC Endpoint Mapper
#   137/UDP   NetBIOS Name
#   138/UDP   NetBIOS Datagram
#   139/TCP   NetBIOS Session
#   445/TCP   SMB
#   88/TCP    Kerberos
#   88/UDP    Kerberos
#   389/TCP   LDAP
#   389/UDP   LDAP
#   464/TCP   Kerberos 密码变更
#   464/UDP   Kerberos 密码变更
#   636/TCP   LDAPS
#   3268/TCP  GC
#   3269/TCP  GC SSL
#   53/TCP    DNS
#   53/UDP    DNS
#   + RPC 动态端口（49152-65535）

# ═══ 测试 ═══
foreach ($p in 53,88,135,138,139,389,445,464,636,3268,3269) {
    $r = Test-NetConnection -ComputerName DC02 -Port $p -InformationLevel Quiet -WarningAction SilentlyContinue
    "{0,5} {1}" -f $p, $(if($r){"OK"}else{"FAIL"})
}

# ═══ 动态端口：必须限制范围 ═══
# 默认 RPC 用 1024-65535（对防火墙极不友好）
# 建议固定范围（在域控和成员的注册表里设）
Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\NTDS\Parameters" |
  Select-Object "TCP/IP Port"
# 设为 49152 后，NTDS 的 RPC 只在这个端口

# 同时设置 RPC 动态端口范围
netsh int ipv4 set dynamicport tcp start=49152 num=16384
netsh int ipv4 set dynamicport udp start=49152 num=16384
```

### 6.4.2 原因二：DNS 解析失败

```powershell
# 8524 错误 = DNS 问题
# ═══ 域控必须能解析对方的 FQDN ═══
Resolve-DnsName DC02.corp.example.com -Server DC01.corp.example.com

# ═══ 也要能解析对方的所有 A 记录（多网卡时容易出错）═══
Resolve-DnsName DC02.corp.example.com -Type A

# ═══ 检查域的 SRV 记录是否包含所有域控 ═══
Resolve-DnsName "_ldap._tcp.dc._msdcs.corp.example.com" -Type SRV

# ═══ 常见问题：DNS 指向了自己但自己挂了 ═══
Get-DnsClientServerAddress -AddressFamily IPv4
# 建议：主 DNS 指向另一台域控，备用指向自己（或 127.0.0.1）
```

### 6.4.3 原因三：时间偏差

```powershell
# 时间偏差 > 5 分钟会导致复制认证失败（Kerberos）
w32tm /monitor /computers:DC01,DC02,DC03

# 输出示例：
# DC02.corp.example.com [[10.10.1.11:123]]:
#     ICMP: 1ms
#     NTP: +0.0000312s offset from DC01
#         RefID: 'DC01' [10.10.1.10]
#         Stratum: 2
#     [OK] 0.0000312s  ← 正常
#
# DC03.corp.example.com [[10.10.1.12:123]]:
#     NTP: +382.51s offset from DC01
#     [WARNING]  ← 偏了 6 分钟！
```

### 6.4.4 原因四：USN 回滚（虚拟化环境的坑）

```
USN（Update Sequence Number）是 AD 每个域控自增的版本号。
复制时比较 USN，决定"谁的数据更新"。

USN 回滚：
  在虚拟机上，如果在域控运行时打快照，
  之后又回滚快照 → 域控的 USN 退回到旧值
  → 其他域控记录里的"已复制到 USN 5000"比它的当前 USN 3000 还大
  → 其他域控会认为"这台机器没有新数据"，【永不复制】
  → 事件 ID 2095 / 13568 / 1988
```

```powershell
# ═══ 检查 USN 回滚 ═══
repadmin /showutdvec DC02 "DC=corp,DC=example,DC=com"
# 或者看：
dcdiag /test:checksecurityerror /v

# 典型错误：
# "The replication of <partition> has been blocked because the 
#  destination has received a USN rollback..."
```

::: warn USN 回滚的处理方式只有三种
1. **如果是快照回滚**：把快照删掉，重新启动原虚拟机（如果原状态还在）
2. **如果是真的回滚了**：从备份恢复，或**强制降级（demote）后重新提升**
3. **如果只是单台出问题**：把它删除、元数据清理、重新部署

**没有"修复 USN"这个操作**。这也是为什么域控虚拟机绝对不能随意快照/回滚。
:::

### 6.4.5 原因五：SYSVOL 复制失败

**注意：SYSVOL 的复制是另一套机制**（DFS-R），和 NTDS 复制独立。

```powershell
# ═══ 查看 SYSVOL 复制状态 ═══
dfsrdiag ReplicationState /member:DC01
# State: 2（正常）
# State: 4（正在复制）

dfsrdiag Backlog /RGName:"Domain System Volume" /RFName:"SYSVOL Share" /SendingMember:DC01 /ReceivingMember:DC02

# ═══ 强制同步 SYSVOL ═══
dfsrdiag SyncNow /RGName:"Domain System Volume" /RFName:"SYSVOL Share" /Partner:DC01 /Time:1

# ═══ 查看 DFS-R 事件 ═══
Get-WinEvent -LogName "DFS Replication" -MaxEvents 30 |
  Select-Object TimeCreated, Id, LevelDisplayName, Message | Format-List
```

关键事件：

| 事件 ID | 含义 |
|---|---|
| 4614 | 收到并暂存（正常） |
| 4604 | 内容集已初始化（正常） |
| 4004 | 复制组已启用 |
| **13508** | 开始复制，等待 |
| **13568** | **文件冲突**（需要处理） |
| 4012 | 复制的文件超过限制（不会复制） |
| 5002 | 复制内容被清理（可能丢文件） |

## 6.5 复制延迟的实际影响

### 6.5.1 "创建用户后立刻在另一台域控登录"会不会失败

```
场景：在 DC01 上创建用户 zhangsan
     立刻在 DC02 上让 zhangsan 登录

同站点：正常情况下 15–30 秒内复制完成
       如果刚好赶上，可能失败（认证时 DC02 还没拿到这个用户）
       
跨站点：默认 180 分钟复制间隔
       → 3 小时内 DC02 完全不知道这个用户
       → 认证必然失败
```

**这就是为什么"新员工第一天登录不了"是经典问题。**

```powershell
# ═══ 解决方案 1：创建后立即触发复制 ═══
$user = New-ADUser -Name "张三" -SamAccountName "zhangsan" `
  -Path "OU=Employees,DC=corp,DC=example,DC=com" `
  -AccountPassword (ConvertTo-SecureString "Init@12345" -AsPlainText -Force) `
  -Enabled $true -PassThru

# 立即同步到所有域控
repadmin /syncall /AdeP
# 或者指定目标
repadmin /replicate DC02 DC01 "DC=corp,DC=example,DC=com"
```

::: tip 生产环境的做法
**不要手工触发复制**——它会产生突发的复制流量，在大环境里可能拖慢所有域控。

正确做法：
1. **在用户所在站点的域控上创建**（选对域控）
2. 或者**提前创建**（入职前一天建好）
3. 或者告知用户"等 5 分钟再登录"

批量化场景（如 HR 系统自动建账号）：让 HR 系统往**用户所在站点的域控**写，而不是总部的域控。
:::

### 6.5.2 密码变更的复制

```
密码变更的特殊规则：
1. 密码改了，先写 PDC 模拟器
2. PDC 立即复制到所有域控（优先，不等计划）
3. 但如果 PDC 不可达 → 写到本域控，然后 replicating 到 PDC
   失败时：改密码看起来成功了，但立即登录失败

经典现象：
  "我刚改了密码，现在登录不进去了"
  → 因为改密码的域控不能联系 PDC
  → 旧密码还在其他域控上有效
  → 新密码只在本地生效
```

```powershell
# ═══ 诊断密码复制问题 ═══
# 1. 确认 PDC 是谁、是否可达
Get-ADDomain | Select-Object PDCEmulator
Test-NetConnection (Get-ADDomain).PDCEmulator -Port 389

# 2. 看密码复制状态
Get-ADUser zhangsan -Properties PasswordLastSet, msDS-UserPasswordExpiryTimeComputed
```

## 6.6 复制监控：必须自动化的部分

### 6.6.1 一个可用的监控脚本

```powershell
# ═══ Test-ADReplicationHealth.ps1 ═══
$ErrorActionPreference = "Continue"
$issues = @()

# 1. replsummary
$summary = repadmin /replsummary /csv | ConvertFrom-Csv
foreach ($row in $summary) {
    $fails = [int]($row.'fails/total'.Split('/')[0])
    if ($fails -gt 0) {
        $issues += [pscustomobject]@{
            Type   = "ReplicationFailure"
            Target = $row.'Source DSA'
            Detail = "$($row.'fails/total') failed, largest delta $($row.'largest delta'), error: $($row.error)"
            Severity = "High"
        }
    }
    # 检查最大延迟
    if ($row.'largest delta' -match '(\d+)d') {
        $issues += [pscustomobject]@{
            Type = "ReplicationDelay"
            Target = $row.'Source DSA'
            Detail = "Delta > 1 day: $($row.'largest delta')"
            Severity = "Critical"
        }
    }
}

# 2. 检查每个域控的每个分区
$dcs = (Get-ADDomainController -Filter *).Name
foreach ($dc in $dcs) {
    $repl = Get-ADReplicationPartnerMetadata -Target $dc -ErrorAction SilentlyContinue
    foreach ($r in $repl) {
        if ($r.LastReplicationResult -ne 0) {
            $issues += [pscustomobject]@{
                Type = "PartnerFailure"
                Target = "$dc <- $($r.Partner)"
                Detail = "Result: $($r.LastReplicationResult), Partition: $($r.Partition)"
                Severity = "High"
            }
        }
        $hours = ((Get-Date) - $r.LastReplicationSuccess).TotalHours
        if ($hours -gt 4) {
            $issues += [pscustomobject]@{
                Type = "StaleReplication"
                Target = "$dc <- $($r.Partner)"
                Detail = "Last success $([math]::Round($hours,1)) hours ago"
                Severity = "Critical"
            }
        }
    }
}

# 3. 检查 SYSVOL
foreach ($dc in $dcs) {
    $state = (dfsrdiag ReplicationState /member:$dc 2>$null | Select-String "State:")
    if ($state -and $state -notmatch "State:\s*2") {
        $issues += [pscustomobject]@{
            Type = "SysvolReplication"
            Target = $dc
            Detail = $state.ToString().Trim()
            Severity = "High"
        }
    }
}

# 4. 检查事件日志
foreach ($dc in $dcs) {
    $evts = Get-WinEvent -ComputerName $dc -FilterHashtable @{
        LogName='Directory Service'; Id=1311,1863,2042,1988,2095;
        StartTime=(Get-Date).AddHours(-24)
    } -ErrorAction SilentlyContinue
    foreach ($e in $evts) {
        $issues += [pscustomobject]@{
            Type = "Event$($e.Id)"
            Target = $dc
            Detail = ($e.Message -split "`n")[0]
            Severity = if ($e.Id -in 2042,1988,2095) { "Critical" } else { "High" }
        }
    }
}

# 输出
if ($issues.Count -eq 0) {
    Write-Host "AD replication healthy." -ForegroundColor Green
    exit 0
} else {
    $issues | Format-Table -AutoSize
    Write-Host ""
    Write-Host "$($issues.Count) issue(s) found." -ForegroundColor Yellow
    exit 1
}
```

### 6.6.2 用 Zabbix / Prometheus 采集

```powershell
# ═══ 输出为 Prometheus 格式（给 node_exporter 的 textfile collector）═══
$dcs = (Get-ADDomainController -Filter *).Name
$lines = @()
foreach ($dc in $dcs) {
    $repl = Get-ADReplicationPartnerMetadata -Target $dc -ErrorAction SilentlyContinue
    foreach ($r in $repl) {
        $partner = ($r.Partner -split ',')[1] -replace 'CN=',''
        $hours = ((Get-Date) - $r.LastReplicationSuccess).TotalHours
        $result = $r.LastReplicationResult
        $lines += "ad_replication_lag_hours{dc=`"$dc`",partner=`"$partner`"} $([math]::Round($hours,2))"
        $lines += "ad_replication_last_result{dc=`"$dc`",partner=`"$partner`"} $result"
    }
}
$lines | Out-File C:\temp\ad_repl.prom -Encoding ASCII

# Prometheus 告警规则
@'
groups:
  - name: ad-replication
    rules:
      - alert: ADReplicationLag
        expr: ad_replication_lag_hours > 4
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "AD 复制延迟 {{ $labels.dc }} <- {{ $labels.partner }} 超过 4 小时"

      - alert: ADReplicationFailure
        expr: ad_replication_last_result != 0
        for: 30m
        labels: { severity: critical }
        annotations:
          summary: "AD 复制失败 {{ $labels.dc }} <- {{ $labels.partner }}，错误码 {{ $value }}"
'@ | Out-File C:\temp\ad_rules.yml -Encoding UTF8
```

## 6.7 一次复制故障的排查实录

### 6.7.1 现象

```
早上 9:30，财务报："我在上海改的密码，北京那边同事用我的账号登不进去"
运维跑 repadmin /replsummary：
  Source DSA  largest delta  fails/total  error
  SH-DC01     2h:15m         5 / 5       (8524)
```

### 6.7.2 排查

```powershell
# 1. 8524 = DNS 查找错误
repadmin /showrepl SH-DC01 | Select-String -Pattern "8524" -Context 3

# 输出：
# Source: BJ-DC01\0ADDC
# ******* 5 CONSECUTIVE FAILURES since 2026-12-03 07:15:22
# Last error: 8524 (0x214c): The DSA operation is unable to proceed 
#             because of a DNS lookup failure

# 2. 在 SH-DC01 上测 DNS
Resolve-DnsName BJ-DC01.corp.example.com
# 失败：DNS request timed out

# 3. 看 SH-DC01 的 DNS 配置
Get-DnsClientServerAddress -AddressFamily IPv4
# 主 DNS：10.20.1.10（自己）
# 备 DNS：（空）

# 4. 测试自己的 DNS 是否正常
Resolve-DnsName BJ-DC01.corp.example.com -Server 10.20.1.10
# 失败

# 5. 看自己的 DNS 服务
Get-Service DNS
# Status: Running

# 6. 看 DNS 区域
Get-DnsServerZone | Select-Object ZoneName, ZoneType, IsDsIntegrated
# 只有 _msdcs.corp.example.com 和 10.20.in-addr.arpa
# ⚠ 缺了 corp.example.com 区域！

# 7. 看 DNS 事件日志
Get-WinEvent -LogName "DNS Server" -MaxEvents 20 |
  Select-Object TimeCreated, Id, Message | Format-List
# 事件 4013 / 4000：DNS 服务器等待 AD 活动目录...
```

### 6.7.3 根因

```
SH-DC01 的 DNS 服务启动时，AD 还没准备好（因为它是域控）。
但 DNS 区域 corp.example.com 是 AD 集成的，需要从 AD 加载。
如果 AD 服务（NTDS）启动失败或延迟，DNS 就加载不出这个区域。

导致：SH-DC01 只能解析自己缓存的内容 + 它自己的域
     （因为它还有 _msdcs 区域，但那个也需要 AD）

进一步：SH-DC01 无法解析 BJ-DC01 → 复制失败 → 数据不一致
       → 但它自己的 DNS 也不能从 AD 拉数据（循环依赖）
```

### 6.7.4 修复

```powershell
# 1. 临时方案：把 SH-DC01 的 DNS 指向 BJ-DC01
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 10.10.1.10,10.20.1.10
ipconfig /flushdns
ipconfig /registerdns

# 2. 重启 DNS 和 NTDS
Restart-Service DNS
Restart-Service NTDS

# 3. 触发 AD 复制
repadmin /replicate SH-DC01 BJ-DC01 "DC=corp,DC=example,DC=com"
repadmin /replicate SH-DC01 BJ-DC01 "DC=DomainDnsZones,DC=corp,DC=example,DC=com"

# 4. 验证 DNS 区域恢复了
Get-DnsServerZone | Select-Object ZoneName, ZoneType, IsDsIntegrated

# 5. 长期修复：DNS 指向改进
# 主 DNS 指向另一站点的域控（不能指向自己）
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" `
  -ServerAddresses 10.10.1.10,10.20.1.11
```

::: warn 域控的 DNS 绝对不能只指向自己
这是 AD 部署的头号错误。域控的 DNS 客户端配置应该是：
```
主 DNS：另一台域控（或同站点的另一台）
备 DNS：自己（127.0.0.1 或自己的 IP）
```

原因：DNS 服务启动时如果需要 AD 数据，而 AD 服务又需要 DNS 解析——**只指向自己会形成自锁**。
:::

## 6.8 本章小结

五条要带走：

1. **站内是秒级不压缩，站间是分钟级压缩**。跨站点的"创建后立刻用"必然失败，这是设计如此。
2. **KCC 每 15 分钟算一次拓扑**。桥头服务器是站点间的单点，重要站点要手动指定 2 台。
3. **`repadmin /replsummary` 是第一眼**。`largest delta` 超过 1 小时就该查了。
4. **2042 和 1988 是不可逆的**。超过 tombstone lifetime 没复制，唯一解法是删除重装。
5. **域控的 DNS 不能只指向自己**。主 DNS 指向另一台，备用指向自己。

第三部分（部署与复制）到此结束。下一部分进入策略与资源：组策略的处理顺序、WMI 筛选、慢启动，以及文件服务的权限模型。
