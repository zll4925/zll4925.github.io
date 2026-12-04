<!-- part: 七、收尾 -->
# 第 13 章　速查表

> 这一章不是读物，是现场用的。出问题的时候不要从头翻书，直接来这里按"症状"找。

## 13.1 症状 → 命令速查

### 13.1.1 登录类问题

```text
症状：用户登不进电脑，"用户名或密码错误"
  ① 账号被锁了？
       Search-ADAccount -LockedOut | Select Name, SamAccountName, LockedOut
  ② 密码过期了？
       Get-ADUser zhangsan -Properties PasswordExpired, PasswordLastSet |
           Select Name, PasswordExpired, PasswordLastSet
  ③ 账号被禁用了？
       Get-ADUser zhangsan -Properties Enabled | Select Name, Enabled
  ④ 登录时间限制？
       Get-ADUser zhangsan -Properties LogonHours | Select Name, LogonHours
  ⑤ 工作站限制？
       Get-ADUser zhangsan -Properties LogonWorkstations | Select Name, LogonWorkstations
  ⑥ DC 之间密码没同步？（用户在主 DC 改的密码，登录问的是另一台）
       → 等 15 秒再试；或者指定 PDC 验证
       net use \\dc01\ipc$ /user:CORP\zhangsan *
  ⑦ 只从本地缓存验证成功（说明找不到 DC）
       nltest /dsgetdc:corp.example.com
```

```text
症状：能登录，但登录特别慢（1-3 分钟）
  ① 找不到 DC，在等超时
       nltest /dsgetdc:corp.example.com /force
       → 看耗时和返回的 DC 是否在本地站点
  ② 组策略慢
       gpresult /h C:\gp.html /f   然后看 "Group Policy Infrastructure"
  ③ 漫游配置文件/文件夹重定向到慢存储
       Measure-Command { Get-ChildItem \\fs01\profiles\zhangsan -Recurse }
  ④ 登录脚本里有同步等待
       查 GPO 的 Scripts 目录，grep "ping -n" / "timeout"
```

```text
症状：报"当前没有可用的登录服务器"
  ① 客户端能否解析域
       nslookup corp.example.com
       nslookup -type=SRV _ldap._tcp.dc._msdcs.corp.example.com
  ② 客户端 DNS 指向对不对
       Get-DnsClientServerAddress
       → 必须指向域内 DNS，不能是 8.8.8.8
  ③ 网络通不通
       Test-NetConnection dc01.corp.example.com -Port 389
       Test-NetConnection dc01.corp.example.com -Port 88
       Test-NetConnection dc01.corp.example.com -Port 445
  ④ 安全通道是否破了
       Test-ComputerSecureChannel -Verbose
       → False 的话：Reset-ComputerMachinePassword
```

### 13.1.2 复制类问题

```text
症状：某台 DC 上的用户改了密码，另一台 DC 上还是旧密码
  ① 看整体复制摘要
       repadmin /replsummary
       → 看每台的 largest delta 和 fails/total
  ② 看具体伙伴与错误码
       repadmin /showrepl DC01 /csv > C:\repl.csv
  ③ 看最近一次复制的错误
       Get-ADReplicationPartnerMetadata -Target DC01 |
           Select Partner, LastReplicationSuccess, LastReplicationResult,
                  ConsecutiveReplicationFailures
  ④ 强制复制
       repadmin /syncall DC01 /AdeP
       repadmin /replicate DC02 DC01 "DC=corp,DC=example,DC=com"
```

```text
复制错误码速查

  8451  复制操作遇到数据库错误        → 目标 DC 磁盘满/数据库损坏
  8452  对象的版本号（USN）不对        → 常见于 USN rollback
  8524  无法解析 DNS 名称             → 目标 DC 的 DNS/网络问题（最高频）
  8526  无法建立 RPC 连接             → 防火墙 / RPC 端口 / 服务未启动
  8606  源 DC 不可达                  → 网络 / 服务
  8614  源 DC 拒绝复制                → 多半是 tombstone lifetime 过期
  1256  远程系统不可用                → 网络
  1722  RPC 服务器不可用              → RPC 端口范围 / 防火墙
  5     拒绝访问                     → 复制权限 / 安全通道
```

```text
关键事件 ID（Directory Service 日志）

  1311  复制配置信息不一致            ⚠️ 需要人介入
  1383  复制挂起
  1863  复制伙伴不可达
  1988  检测到 lingering object      ❌ 不可逆，需要删对象
  2042  超过 tombstone lifetime 未复制 ❌ 不可逆，唯一解是删了重装
  2095  源 DC 被要求做全量复制
  4013  DNS 等待 AD 就绪超时
```

### 13.1.3 Kerberos 类问题

```text
症状：报 "KRB_AP_ERR_SKEW"（时钟偏差过大）
  → 客户端与 DC 的时间差 > 5 分钟（MaxClockSkew）
  ① 看时间差
       w32tm /stripchart /computer:dc01.corp.example.com /samples:3
  ② 重新同步
       net stop w32time && net start w32time
       w32tm /resync /rediscover
  ③ 查是谁在提供时间
       w32tm /query /status        # 看 Source
       w32tm /query /configuration # 看 NtpServer
  ④ 域控侧：PDC 模拟器必须指向可靠外部源
       w32tm /config /manualpeerlist:"ntp.aliyun.com,0x8" /syncfromflags:manual /reliable:yes /update

症状：报 "KRB_AP_ERR_MODIFIED"（票据解密失败）
  → 服务票据是用"服务账号的旧密码"加密的，或 SPN 重复
  ① 查 SPN 是否重复
       setspn -X -F
  ② 查这个 SPN 归谁
       setspn -Q HTTP/web01.corp.example.com
  ③ 清客户端票据缓存
       klist purge
  ④ 服务侧重新注册 SPN（先删再加，用 -S 防重复）
       setspn -D HTTP/web01.corp.example.com svc-web
       setspn -S HTTP/web01.corp.example.com svc-web

症状：报"找不到 KDC"或"Kerberos 域不正确"
  ① SRV 记录在不在
       nslookup -type=SRV _kerberos._tcp.dc._msdcs.corp.example.com
  ② 客户端 DNS 后缀对不对
       (Get-DnsClientGlobalSetting).SuffixSearchList
  ③ 域功能级别与加密类型是否匹配
       Get-ADUser svc-web -Properties msDS-SupportedEncryptionTypes
       → 24 = AES128+AES256；4 = 只有 RC4；24+4 = 30
```

```text
Kerberos 诊断五连

  klist                         当前票据
  klist purge                   清空票据（登录类问题第一招）
  klist -li 0x3e7 purge         清空计算机账号的票据
  setspn -L svc-web             这个账号有哪些 SPN
  setspn -X -F                  全林查重复 SPN

  nltest /dsgetdc:corp.example.com    找 DC（含站点信息）
  nltest /sc_query:corp.example.com   查安全通道
  nltest /sc_reset:corp.example.com   重置安全通道
```

### 13.1.4 DNS 类问题

```text
症状：域控重启后起不来，或者能起来但客户端解析失败
  ① 域控的 DNS 指向自己了吗？（这是头号原因）
       Get-DnsClientServerAddress -AddressFamily IPv4
       → 主 DNS 必须指向另一台 DC，备用指向自己
  ② 区域是否暂停
       Get-DnsServerZone | Where-Object IsPaused
  ③ 关键 SRV 记录是否完整
       Get-DnsServerResourceRecord -ZoneName "corp.example.com" -RRType Srv |
           Where-Object { $_.HostName -like "*msdcs*" }
  ④ netlogon.dns 是否与 DNS 里的记录一致
       Get-Content C:\Windows\System32\config\netlogon.dns
  ⑤ 重新注册
       Restart-Service Netlogon -Force
       ipconfig /registerdns
```

```text
必须存在的 SRV 记录（这些缺一条都有具体症状）

  _ldap._tcp.dc._msdcs.<domain>            客户端找 DC
  _kerberos._tcp.dc._msdcs.<domain>        找 KDC
  _ldap._tcp.<site>._sites.dc._msdcs.<domain>   站点感知找 DC
  _gc._tcp.<domain>                       找 GC
  _ldap._tcp.gc._msdcs.<forest>           跨林找 GC
  _ldap._tcp.pdc._msdcs.<domain>          找 PDC 模拟器（改密码用）
  _kpasswd._tcp.<domain>                   改密码
  _ldap._tcp.Default-First-Site-Name._sites.<domain>
```

### 13.1.5 组策略类问题

```text
症状：策略配了不生效
  ① 先确认过滤
       gpresult /r
       → 看 "The following GPOs were not applied because of filtering"
  ② 看最终结果与获胜 GPO
       gpresult /h C:\gp.html /f
  ③ 安全筛选对不对
       Get-GPPermission -Name "Baseline" -All | Where Permission -eq 'GpoApply'
  ④ 版本号是否一致（AD vs SYSVOL）
       (Get-GPO -Name "Baseline").ComputerVersion
       Get-Content "\\corp.example.com\SYSVOL\corp.example.com\Policies\{GUID}\GPT.INI"
  ⑤ 客户端强制刷新
       Remove-Item "C:\ProgramData\Microsoft\Group Policy\History\*" -Recurse -Force
       gpupdate /force
  ⑥ 首选项（GPP）不起作用
       → 查 %windir%\debug\UserMode\gppref.log
```

### 13.1.6 域控健康检查（每月跑一次）

```powershell
# ═══════════════════════════════════════════════════════════
#  AD 健康检查脚本（域控上跑，输出一份报告）
# ═══════════════════════════════════════════════════════════
$out = "C:\ADHealth-$(Get-Date -Format yyyyMMdd).txt"
function W($t) { $t | Tee-Object -FilePath $out -Append }

W "═══════ AD 健康检查 $(Get-Date) ═══════"

W "`n[1] 域控清单"
Get-ADDomainController -Filter * |
    Select Name, Site, OperatingSystem, IsGlobalCatalog, IsReadOnly |
    Format-Table -AutoSize | Out-String | W

W "`n[2] FSMO 角色"
netdom query fsmo | W

W "`n[3] 复制摘要"
repadmin /replsummary | W

W "`n[4] 复制失败明细"
$bad = Get-ADReplicationPartnerMetadata -Filter * |
    Where-Object { $_.LastReplicationResult -ne 0 -or $_.ConsecutiveReplicationFailures -gt 0 }
if ($bad) {
    $bad | Select Server, Partner, LastReplicationSuccess, LastReplicationResult,
                    ConsecutiveReplicationFailures | Format-Table -AutoSize | Out-String | W
} else { W "OK: 无复制失败" }

W "`n[5] dcdiag 关键测试"
dcdiag /test:dns /v 2>&1 | Select-String "FAIL|WARN|passed test" | Out-String | W
dcdiag /test:netlogons /test:advertising /test:services 2>&1 | Out-String | W

W "`n[6] DNS 区域状态"
foreach ($dc in (Get-ADDomainController -Filter *).Name) {
    Get-DnsServerZone -ComputerName $dc -ErrorAction SilentlyContinue |
        Where-Object { $_.IsPaused -or $_.ZoneType -eq 'Primary' } |
        Select @{n='DC';e={$dc}}, ZoneName, ZoneType, IsPaused, IsDsIntegrated |
        Format-Table -AutoSize | Out-String | W
}

W "`n[7] 高危组成员"
foreach ($g in 'Domain Admins','Enterprise Admins','Schema Admins',
               'Group Policy Creator Owners','Key Admins','Backup Operators') {
    $m = Get-ADGroupMember $g -ErrorAction SilentlyContinue
    W "  [$g] $($m.Count) 人"
    $m | ForEach-Object { W "    - $($_.SamAccountName)" }
}

W "`n[8] 无预认证账号（应为空）"
Get-ADUser -Filter { DoesNotRequirePreAuth -eq $true } |
    Select SamAccountName | Out-String | W

W "`n[9] 非约束委派（每条都要有理由）"
Get-ADComputer -Filter { TrustedForDelegation -eq $true } |
    Select Name, OperatingSystem | Out-String | W

W "`n[10] 即将过期的计算机证书（60 天内）"
Get-ChildItem Cert:\LocalMachine\My |
    Where-Object { $_.NotAfter -lt (Get-Date).AddDays(60) } |
    Select Subject, NotAfter, @{n='Days';e={[int]($_.NotAfter - (Get-Date)).TotalDays}} |
    Format-Table -AutoSize | Out-String | W

W "`n[11] 时间同步状态"
w32tm /query /status | Out-String | W

W "`n[12] AD 回收站是否启用"
(Get-ADOptionalFeature -Filter { Name -eq 'Recycle Bin Feature' }).EnabledScopes |
    Out-String | W

W "`n═══════ 报告结束 ═══════"
```

## 13.2 端口速查

```text
AD 必需端口

  客户端 → 域控
    53    DNS（UDP/TCP）
    88    Kerberos（UDP/TCP）
    135   RPC Endpoint Mapper（TCP）
    137   NetBIOS Name（UDP，可禁用）
    138   NetBIOS Datagram（UDP，可禁用）
    139   NetBIOS Session（TCP，可禁用）
    389   LDAP（TCP/UDP）
    445   SMB（TCP）
    464   Kerberos 改密码（UDP/TCP）
    636   LDAPS（TCP）
    3268  Global Catalog（TCP）
    3269  Global Catalog over SSL（TCP）

  域控 ↔ 域控
    以上全部 +
    49152-65535  RPC 动态端口（TCP）
    ⚠️ 或者把动态范围收窄：
       netsh int ipv4 set dynamicport tcp start=49152 num=16384

  注意
    - 53/88/389 需要 UDP 和 TCP 都开
    - 464 需要 UDP（改密码用）
    - 135 必须开（否则 RPC 协商不了）
    - 防火墙策略常见错误：只开了 TCP，漏了 UDP
```

## 13.3 关键属性速查

```text
userAccountControl 常用位

  0x0002  ACCOUNTDISABLE                 账号已禁用
  0x0010  LOCKOUT                        已锁定（系统维护）
  0x0020  PASSWD_NOTREQD                 不需要密码（危险）
  0x0040  PASSWD_CANT_CHANGE             用户不能改密码
  0x0080  ENCRYPTED_TEXT_PWD_ALLOWED     明文存储密码（危险）
  0x0100  TEMP_DUPLICATE_ACCOUNT         本地账号
  0x0200  NORMAL_ACCOUNT                 普通账号
  0x0800  INTERDOMAIN_TRUST_ACCOUNT      信任账号
  0x1000  WORKSTATION_TRUST_ACCOUNT      计算机账号
  0x2000  SERVER_TRUST_ACCOUNT           域控账号
  0x10000 DONT_EXPIRE_PASSWORD           密码永不过期
  0x20000 MNS_LOGON_ACCOUNT              MNS 登录
  0x40000 SMART CARD REQUIRED            需要智能卡
  0x80000 TRUSTED_FOR_DELEGATION         非约束委派（危险）
  0x100000 NOT_DELEGATED                 不可委派（安全）
  0x200000 USE_DES_KEY_ONLY              只用 DES（危险）
  0x400000 DONT_REQ_PREAUTH              不需要预认证（危险）
  0x800000 PASSWORD_EXPIRED              密码已过期
  0x1000000 TRUSTED_TO_AUTH_FOR_DELEGATION  协议转换委派

常用组合
  512   = 0x200  正常用户
  514   = 0x202  禁用用户
  66048 = 0x10200  正常用户 + 密码永不过期
  66050 = 0x10202  禁用用户 + 密码永不过期
```

```text
msDS-SupportedEncryptionTypes（加密类型位）

  0x1 = DES-CBC-CRC
  0x2 = DES-CBC-MD5
  0x4 = RC4-HMAC               ← 可被快速爆破（hashcat 13100）
  0x8 = AES128-CTS-HMAC-SHA1-96
  0x10 = AES256-CTS-HMAC-SHA1-96
  0x18 = 24 = AES128 + AES256  ← 目标值

  未设置（空）= 由系统决定，老系统会退回 RC4
  → 显式设成 24，并确认环境不支持 RC4
```

```text
searchFlags（属性索引与复制行为）

  0x1  IS_INDEXED                 建索引（查询快）
  0x2  IS_CONTAINER_INDEXED       容器索引
  0x4  IS_IN_CHAIN_INDEXED        ANC 索引
  0x8  IS_SECURITY_PRIVATE        只对 SYSTEM 可见
  0x10  IS_DELETED                已删除标记
  0x20  IS_COPY                    复制时不带值（用于构造属性）
  0x40  IS_TUPLE_INDEXED           元组索引（用于组成员查询）
  0x80  IS_CONFIDENTIAL            机密（需要控制访问）
  0x100 PRESERVE_ON_DELETE         删除后保留（墓碑）
```

## 13.4 五条最常被问到的"为什么"

```text
① 为什么域控的 DNS 不能指向自己？
   因为 AD 集成区域的加载需要先连 AD，连 AD 需要解析域控自己的名字。
   指向自己 → 循环依赖 → 重启后起不来。
   规则：主 DNS 指向另一台 DC，备用指向自己。

② 为什么改了密码，另一台 DC 上还是旧密码？
   密码变更优先写到 PDC 模拟器，然后靠复制传播（默认 15 秒通知）。
   在传播完成前，如果用户登录被路由到另一台 DC，就会失败。
   → 这就是"刚改完密码登不进"的原因，等 15 秒或重试即可。

③ 为什么用户的账号不断被锁定？
   锁定是"密码错误次数"的累积，任何用旧密码的东西都会触发：
   手机上的邮件客户端、映射的网络驱动器、计划任务、服务账号、
   甚至另一台电脑上的缓存凭据。
   → 用 PDC 上的 4740 事件看"哪台机器锁的"，再定位具体进程。

④ 为什么组策略改了重启也不生效？
   按顺序查：安全筛选（Denied?）→ WMI 筛选（Denied?）→ 更高优先级覆盖
   → 版本号不一致（GPT.INI）→ 本地缓存 → 只在登录时生效的类型。
   90% 的答案是"被更高优先级的 GPO 覆盖了"。

⑤ 为什么域控不能快照回滚？
   回滚会让 USN 倒退，而其它 DC 认为"它已经同步到某个版本"，
   于是它后续的变更被拒绝复制，且几乎无告警。
   → 只能降级重装。没有"修复 USN"这个操作。
```

## 13.5 本章小结

这一章没有"要点"，只有"工具"。三条建议：

1. **把 13.1.6 的健康检查脚本真的跑起来**，每月一次，输出存档。连续跑 6 个月，你对环境的理解会超过任何文档。
2. **把 13.1.1 到 13.1.5 的症状-命令对照打印出来贴在工位**。出事的时候人在压力下想不起命令，一张纸比搜索引擎快。
3. **每一条"这条命令输出应该是什么样"都要在自己环境里验证一次**。同一个命令在不同环境里的输出不同，只有跑过才知道哪一行是关键的。

最后一章是一个完整实验：从零搭一套最小可用的 AD 环境，包含两台域控、DNS、组策略、证书服务、LAPS、回收站、监控。跟着做一遍，这本书的内容就变成手上的技能了。
