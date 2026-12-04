<!-- part: 六、高可用与恢复 -->
# 第 11 章　高可用设计：域控数量、站点冗余、备份与权威恢复

> AD 的高可用不是"多装几台域控"。装几台、放哪、怎么保证它们不同时挂、备份怎么验、删错了怎么还原——这五件事每一件都有明确的答案，但每一件也都有很多人做错。这一章给的是可执行的判断标准。

## 11.1 域控数量：从"三台"说起

### 11.1.1 微软的官方建议与它的逻辑

```text
微软的容量与可用性建议（简化）

  用户数 < 100         → 2 台（至少 2 台，不是 1 台）
  100 ~ 1,000          → 2 台（同站点），异地再来 1 台
  1,000 ~ 10,000       → 每站点 2 台，总量按 1:1000~2000 配
  > 10,000             → 按负载测试结果定

关键不是"总数"，而是"每个用户所在的站点有几台"
```

```text
为什么最少是 2 台（而不是 1 台）

  1 台的问题：
    - 打补丁 = 全公司登不进去（域控重启 5~10 分钟）
    - 硬件故障 = 整个域停摆
    - 没有对比对象：出问题时不知道是"这台的问题"还是"AD 的问题"

  2 台的问题：
    - 打补丁可以滚动（先打 1 台，验证，再打另 1 台）
    - 单台故障时，客户端自动切到另一台（但要考虑站点归属）
    - 可以互为"参照物"

  3 台的好处（为什么很多地方配 3 台）：
    - 滚动维护时，永远有 2 台在线，避免"1 台扛全量"
    - 跨站点投票/仲裁类场景更稳
    - 但 3 台以上就要开始考虑"复制开销"和"管理成本"
```

::: tip 一句话记住
**域控数量的下限是"每个站点 2 台"，上限是"你不介意每天看几台机器的健康状态"。** 中间怎么选，看你的用户分布和维护能力。
:::

### 11.1.2 一个站点几台：三个判断依据

```text
① 登录负载
   域控能扛多少登录？经验值（不含其它工作负载）：
     中等配置（8C/16G）：每秒 100~200 次认证
     但真实瓶颈通常是"DC 启动时的并发"和"早高峰"
   早高峰 8:30-9:00，80% 的用户要在这半小时内登录
   → 简单算法：用户数 × 0.8 / 1800 秒 = 每秒认证数
   → 一个 5000 人的站点：5000 × 0.8 / 1800 ≈ 2.2 次/秒
   → 单台就够，但为了可用性要 2 台

② 站点链路
   分支站点到中心机房的链路如果 < 2Mbps 或者延迟 > 100ms
   → 客户端登录时会判定"慢链路"，可能不去中心 DC
   → 需要在本地放一台（甚至一台 RODC）

③ 维护窗口
   如果团队只能在下班后打补丁，2 台就够（滚动）
   如果要求"业务时间也能打补丁"，要 3 台（永远留 2 台在线）
```

```powershell
# 查每个站点有几台 DC、谁在服务哪个站点
Get-ADDomainController -Filter * |
    Select Name, Site, IPv4Address, IsGlobalCatalog, IsReadOnly, OperatingSystem

# 查客户端实际在用哪台（在客户端上跑）
nltest /dsgetdc:corp.example.com
nltest /dsgetdc:corp.example.com /force   # 强制重新发现

# 输出里的关键行
#   DC: \\DC01.corp.example.com
#   Address: \\10.1.1.11
#   Dom Guid: ...
#   Dom Name: corp.example.com
#   Forest Name: corp.example.com
#   Dc Site Name: Shanghai
#   Our Site Name: Shanghai
#   Flags: GC DS LDAP KDC ...
#   The command completed successfully
```

::: warn "我们有两台 DC，为什么打补丁还是全员掉线"
因为客户端有 **DC 定位缓存**。`DsGetDcName` 会把"用哪台"缓存一段时间（一般 15 分钟~1 小时，或者到下次登录），期间即使那台机器在重启，客户端也不会自动切换，只会重试并超时。

缓解手段：
1. 打补丁前先 `nltest /dsgetdc:... /force` 让测试机重新发现（但推不到所有机器）
2. 用 GPO 配 `NegativeCachePeriod` 和 `PingRetries`（控制重试时长）
3. 更实际的：**让打补丁的时间点避开早高峰**，并接受"打补丁期间部分用户登录慢"
:::

### 11.1.3 虚拟化域控的四条铁律

```text
① 禁止宿主机与域控的时间同步
   Hyper-V / VMware 的"时间同步集成服务"必须关掉
   域控的时间应该来自外部 NTP（或者 PDC 模拟器）
   宿主机时间偏了会带着域控一起偏 → Kerberos 失败

② 禁止快照回滚
   域控的内部状态（USN、RID 池、复制元数据）与 AD 数据库绑定
   回滚 = USN 回退 = USN rollback = 永久性损坏
   → 只能删了重装

③ 禁止克隆
   同一个 DC 的克隆会有相同的 invocationID、相同的 USN
   → 只有 Server 2012+ 的"DC 克隆"（带 DCCloneConfig.xml）
      才是安全的，且有限制
   → 一般情况：不要克隆域控

④ 禁止两台 DC 在同一台宿主机上
   宿主机挂 = 两台一起挂 = 站点失去仲裁
   → 反亲和性（anti-affinity）必须配
```

```powershell
# 关掉 Hyper-V 的时间同步（在域控虚拟机上，宿主机侧）
# Hyper-V 宿主机上：
Disable-VMIntegrationService -VMName "DC01" -Name "Time Synchronization"

# 域控内部的 NTP 配置（PDC 模拟器指外部源）
w32tm /config /manualpeerlist:"ntp.aliyun.com,0x8 ntp.tencent.com,0x8" /syncfromflags:manual /reliable:yes /update

# 其它域控指向 PDC
w32tm /config /syncfromflags:domhier /update

# 重启服务并验证
Restart-Service w32time
w32tm /resync
w32tm /query /status      # 看 Source 和 Last Successful Sync Time
```

::: warn 快照回滚是"最安静的灾难"
回滚之后，域控表面上看一切正常：能启动、能登录、能查用户。问题是它的 USN 倒退了，而其它域控以为"它已经复制过 X 号变更"——于是它后续的变更全部被拒绝复制，且事件日志里只有少数几条 2095 / 1988，很容易被忽略。

等到发现的时候，通常是几天后"某台 DC 上的用户改不了密码"。

**唯一的处理方式是降级（dcpromo /uninstall）再重新提升。** 没有"修复 USN"这个命令。
:::

## 11.2 站点冗余：从"能登录"到"能工作"

### 11.2.1 三个层级的冗余

```text
层级一：认证冗余
  要求：每个站点至少 2 台 DC（或 1 台 DC + 到中心的可用链路）
  验证：断掉本地 DC，客户端能否用中心 DC 登录
  典型故障：能登录，但登录慢 30 秒（在等本地 DC 超时）

层级二：GC 冗余
  要求：每个站点至少 1 台 GC（最好是每台 DC 都是 GC）
  验证：断掉 GC，Outlook / Exchange 查询、跨域组展开是否正常
  典型故障：能登录，但 Outlook 一直提示"正在连接"

层级三：FSMO 冗余
  要求：五个角色分布在不同的 DC，且有明确的接管方案
  验证：手动停掉 PDC 模拟器，看行为（改密码会变慢但不失败）
```

```powershell
# 查每个站点的 DC 与 GC 覆盖
Get-ADDomainController -Filter * |
    Group-Object Site |
    Select @{n='Site';e={$_.Name}},
           @{n='DC数';e={$_.Count}},
           @{n='GC数';e={($_.Group | Where-Object IsGlobalCatalog).Count}},
           @{n='RODC数';e={($_.Group | Where-Object IsReadOnly).Count}}

# 查 FSMO 在哪
netdom query fsmo
# 或
Get-ADForest | Select SchemaMaster, DomainNamingMaster, GlobalCatalogs
Get-ADDomain  | Select PDCEmulator, RIDMaster, InfrastructureMaster
```

### 11.2.2 站点覆盖矩阵

```text
典型的多站点设计（4 个站点，2000 人）

  站点        人数   链路            DC 数   GC   RODC   说明
  ──────────────────────────────────────────────────────────
  上海总部    1200   千兆内网         2      2    0     主站点，全功能
  北京分部     500   100Mbps/5ms      2      2    0     有本地 IT
  广州分部     250   20Mbps/30ms      1      1    1     一台可写 + 一台 RODC
  成都办事处    50   4Mbps/60ms       0      0    1     只有 RODC，写操作回中心

  判断依据：
   - 链路 < 10Mbps 或延迟 > 50ms → 不建议放可写 DC（复制开销大）
   - 站点人数 < 100 且无本地 IT → RODC 足够
   - 站点需要"离线可登录"（断链也要能开机）→ 必须本地有 DC/RODC
```

::: tip 一句话记住
**RODC 解决的是"分支站点无人值守 + 物理不安全"两个问题，不是"省带宽"。** 它只缓存被授权过的用户凭据（Password Replication Policy），所以首次登录仍需连中心——这一点经常被误解为"RODC 不好用"。
:::

### 11.2.3 RODC 的凭据缓存策略

```powershell
# 查看哪些账号被允许缓存在 RODC 上
Get-ADDomainController -Filter { IsReadOnly -eq $true } | ForEach-Object {
    $rodc = $_.Name
    "[$rodc]"
    Get-ADObject -Identity "CN=$rodc,OU=Domain Controllers,$((Get-ADDomain).DistinguishedName)" `
        -Properties msDS-RevealOnDemandGroup, msDS-NeverRevealGroup |
        Select @{n='可缓存';e={$_.'msDS-RevealOnDemandGroup'}},
               @{n='永不缓存';e={$_.'msDS-NeverRevealGroup'}}
}
```

```text
RODC 的凭据缓存三条规则

  ① 默认谁都不缓存（Allowed List 是空的）
  ② 用户第一次在 RODC 站点登录时，RODC 会向中心 DC 请求
     "这个人能被缓存吗"，然后按策略决定
  ③ 被缓存过的人，即使中心链路断了也能登录（这是 RODC 的价值）

  必须放进 "Deny List"（Never Reveal）的：
    - Domain Admins / Enterprise Admins / Schema Admins
    - 所有 Tier 0 账号
    - 服务账号
    - 任何高管的账号（可选，看风险偏好）

  ⚠️ RODC 的机器本身在分支站点，物理上更易被拿走。
     一旦被拿走，缓存的凭据哈希就泄露了。
     → "Deny List 要尽量宽，Allowed List 要尽量窄"
```

::: warn RODC 被偷走之后怎么办
如果确认 RODC 物理失窃：
1. 立刻在中心 `Reset-ADAccountPassword` 重置所有**可能被缓存的**账号
2. 重置 RODC 的 `krbtgt_XXXXX` 账号（每个 RODC 有独立的 krbtgt）
3. 删除 RODC 的计算机账号并重新提升

独立 krbtgt 是 RODC 的设计优势：RODC 泄露不影响其他域的票据。
:::

## 11.3 备份：能恢复才叫备份

### 11.3.1 三种备份

```text
① 系统状态备份（System State）
   包含：AD 数据库（NTDS.dit）、SYSVOL、注册表、COM+ 类注册、证书服务
   大小：约等于 NTDS.dit 的大小 × 1.5（压缩后约 1:3）
   频率：每天
   保留：至少 30 天（要覆盖"错了很久才发现"的场景）

② 整机备份（Bare Metal Recovery）
   包含：整个卷
   用途：域控硬件损坏时快速重建
   频率：每周 + 每次重大变更前

③ 虚拟机快照
   ⚠️ 不是备份！域控快照回滚 = USN rollback
   只能用于"变更前打个点，验证后立即删"
   不能长期保留，不能用来"回滚到三天前"
```

```powershell
# Windows Server Backup（内置，装功能）
Install-WindowsFeature -Name Windows-Server-Backup

# 系统状态备份到网络位置
$policy = New-WBPolicy
$target = New-WBBackupTarget -NetworkPath "\\backup01\AD-Backup\DC01"
Add-WBBackupTarget -Policy $policy -Target $target
Add-WBSystemState -Policy $policy
Set-WBPerformanceConfiguration -Policy $policy -PerformanceSetting AlwaysIncremental
Set-WBSchedule -Policy $policy -At "02:00"
Set-WBPolicy -Policy $policy -Force

# 立即跑一次
Start-WBBackup -Policy $policy -Async
```

::: warn "系统状态备份"在 Server 2016+ 的行为变了
Server 2008 R2 时代，系统状态备份可以选"完整"或"自定义"，包含的内容很多。2012 之后简化了，现在的系统状态备份**只包含 AD 相关的那部分**（NTDS.dit、SYSVOL、注册表、COM+、证书服务）。这实际上是好事——文件更小，恢复更快，但要注意**它不包含 IIS 配置、不包含应用数据**。

另一个变化：`wbadmin` 在 Server 2016+ 被标注为 deprecated（推荐用第三方工具或 Azure Backup）。但它依然可用，且是"不花钱就能测通恢复"的最短路径。
:::

### 11.3.2 备份验证：一定要真的还原一次

```text
备份的四个验证等级（按成本递增）

  L1  文件存在、大小正常、日志无错
      成本：几乎为零
      价值：极低（只能发现"备份任务没跑"）

  L2  能挂载、能读出 NTDS.dit
      成本：几分钟
      价值：低（能发现"文件损坏"）

  L3  在隔离环境做一次权威恢复，域能起来、能登录
      成本：半天
      价值：高
      
  L4  L3 + 业务系统也验证（应用能读到用户、能认证）
      成本：1-2 天
      价值：最高
```

```powershell
# L2 级验证：把备份挂载成 VHD，检查 NTDS.dit
# 1. 用 wbadmin 挂载
wbadmin get versions -backupTarget:\\backup01\AD-Backup\DC01

wbadmin start recovery `
    -version:12/01/2024-02:00 `
    -itemType:Volume `
    -items:C: `
    -recoveryTarget:C:\mount-test `
    -notRestoreAcl

# 2. 检查
Get-Item C:\mount-test\Windows\NTDS\ntds.dit | Select Length, LastWriteTime

# 3. 用 eseutil 检查数据库完整性（需要 Exchange 的 eseutil.exe，或 AD 自带的）
#    AD 安装介质里有 eseutil，也可以从任何一台域控拿
eseutil /mh "C:\mount-test\Windows\NTDS\ntds.dit"
# 关键行：State: Clean Shutdown  ← 必须是这个
```

```text
eseutil /mh 的关键输出

  State: Clean Shutdown           ✅ 可以直接用
  State: Dirty Shutdown           ⚠️ 需要日志重放（日志也在备份里）
  State: Dirty Shutdown + 日志缺失  ❌ 基本废了

  "Dirty Shutdown" 不等于坏。域控关机时如果强杀进程，
  数据库就是 dirty 的，日志里有未提交的事务。
  恢复时会自动重放，只要日志齐全。
```

::: do 每季度做一次"真恢复演练"
在隔离的虚拟网络里（不能连到生产 AD）：

```text
1. 建一台干净的 Server，同版本
2. 恢复到 DSRM（目录服务还原模式）
3. 确认 AD 服务能起来，能用 DSRM 密码登录
4. 检查用户数、组数、GPO 数与生产一致
5. 记下"从零到能登录"的耗时（这就是你的 RTO）
6. 销毁环境
```

不做这一步，你就只有 L1/L2 级别的信心，也就是"备份文件存在"。
:::

### 11.3.3 DSRM 密码：备份能不能用的前提

```text
DSRM（Directory Services Restore Mode）是"离线改 AD 数据库"的唯一入口
  - 每个域控有一个独立的 DSRM 密码
  - 这个密码在提升 DC 时设置，之后可以改
  - 恢复时要用它登录
  - ⚠️ 它不在 AD 里，不在任何组里，忘了就是彻底忘了

  两个必须做的：
  1. 把 DSRM 密码存进密码管理系统（不是 Excel）
  2. 定期同步 DSRM 密码到域账号（这样管理员用域账号也能进）
```

```powershell
# 改 DSRM 密码
$pw = Read-Host -AsSecureString "New DSRM Password"
Set-ADAccountPassword -Identity "krbtgt" -NewPassword $pw -Server "DC01" -Reset

# 或者用 ntdsutil
ntdsutil "set dsrm password" "reset password on server null" q q

# 让 DSRM 密码与某个域账号同步（这样能域认证进 DSRM）
ntdsutil "set dsrm password" "sync from domain account CORP\svc-dsrm" q q

# 检查同步状态
Get-ADDomainController -Filter * | Select Name, @{n='DSRM同步';e={
    (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\NTDS\Parameters" -ErrorAction SilentlyContinue).'DSA Previous Restore Count'
}}
```

::: warn 域控全挂了，DSRM 密码又忘了——这是真的会发生的
最坏场景：唯一的域控硬件损坏，备份是好的，但你不知道 DSRM 密码。

这时候只能：
1. 用第三方工具（如 Windows Password Recovery）离线重置 DSRM
2. 或者放弃这份备份，从更早的备份里找（如果密码换过，早的备份可能是旧密码）

预防措施很简单：**DSRM 密码进密码库，且配置"同步到域账号"**。第二条尤其重要——同步之后，即使密码库丢了，域管理员账号也能进 DSRM。
:::

## 11.4 恢复：非权威 vs 权威

### 11.4.1 两种恢复的本质区别

```text
非权威恢复（Non-Authoritative Restore）
  → 从备份恢复 AD 数据库，然后"跟其它 DC 同步"
  → 备份之后发生的变更会被复制回来
  → 用于：这台 DC 坏了要重建（其它 DC 是好的）

权威恢复（Authoritative Restore）
  → 从备份恢复 AD 数据库，然后"把这份数据强制推给其它 DC"
  → 备份之后发生的变更会被覆盖掉
  → 用于：删错了对象（OU / 用户 / GPO）要找回

  权威恢复的前提：所有其它 DC 都必须认为"这台的数据是最新的"
  实现方式：提升对象的 versionNumber（默认 +100000），
           让其它 DC 在冲突判定时认输
```

```text
删除对象后的三条恢复路径（按代价排序）

  ① AD 回收站（Recycle Bin）        ★ 最优
     前提：已启用（Enable-ADOptionalFeature）
     代价：秒级，对象原样还原（含组成员关系、属性）
     限制：删除时间在 deletedObjectLifetime 内（默认 180 天）

  ② 墓碑恢复（Tombstone Reanimation）
     前提：对象还在 Deleted Objects 容器里，但回收站没开
     代价：分钟级
     限制：只还原"部分属性"（很多属性被清空了），组关系丢失

  ③ 权威恢复（Authoritative Restore）
     前提：有备份，且备份里有这个对象
     代价：小时级，要停机，要重启 DC，要复制全网
     限制：会把"备份之后其它对象的变更"也覆盖掉（范围要精确）
```

::: tip 一句话记住
**回收站 > 墓碑 > 权威恢复。** 启用回收站的成本是"一条命令"，收益是"不用做权威恢复"。这是 AD 里性价比最高的一次配置。
:::

### 11.4.2 回收站恢复的实操

```powershell
# 查被删的对象（需要 Recycle Bin 已启用）
Get-ADObject -Filter { isDeleted -eq $true -and Name -like "*zhangsan*" } `
    -IncludeDeletedObjects -Properties WhenCreated, Deleted, LastKnownParent |
    Select Name, ObjectClass, WhenCreated, LastKnownParent

# 还原
Restore-ADObject -Identity "a1b2c3d4-...-..."

# 还原一个被删的 OU（子对象会一起回来）
Restore-ADObject -Identity "OU=Finance,DC=corp,DC=example,DC=com" -Server DC01

# ⚠️ 还原后它的父容器可能已经不存在了
#    → 用 -TargetPath 指定新的父容器
Restore-ADObject -Identity "<GUID>" -TargetPath "OU=Employees,DC=corp,DC=example,DC=com"
```

::: warn 还原之后必须做的三件事
1. **检查组成员关系**——回收站能还原，但如果组本身也被删了，关系可能断
2. **检查 SID**——如果还原的是"同名重建后的用户"，SID 不同，权限要重新给
3. **检查密码**——还原的用户密码是删除前的密码，如果用户已经改了新密码（在另一个账号上），要通知
:::

### 11.4.3 权威恢复的实操

```text
权威恢复的标准流程（以"误删了 OU=Finance 及其 300 个用户"为例）

  ⚠️ 这不是标准操作，是"最后手段"。每一步都要有备份和回退预案。

  第 1 步：把 DC 重启到 DSRM
      bcdedit /set safeboot dsrepair
      shutdown /r /t 0

  第 2 步：用 DSRM 密码登录，恢复系统状态
      wbadmin get versions
      wbadmin start systemstaterecovery -version:<版本> -authsysvol -quiet

  第 3 步：不要重启！先标记为权威
      ntdsutil
      activate instance ntds
      authoritative restore
      restore subtree "OU=Finance,DC=corp,DC=example,DC=com"
      quit
      quit

      （这一步会给该子树下所有对象的 versionNumber 加 100000）

  第 4 步：重启回正常模式
      bcdedit /deletevalue safeboot
      shutdown /r /t 0

  第 5 步：验证
      - 对象回来了
      - 属性完整（对比备份里的 sample）
      - 其它 DC 上也能看到（等复制）
      - 复制正常（repadmin /replsummary）
```

```powershell
# 自动化版本（谨慎使用，建议先演练）
$ou = "OU=Finance,DC=corp,DC=example,DC=com"

# 1. 进 DSRM
bcdedit /set safeboot dsrepair
Restart-Computer -Force

# 2. 恢复后（DSRM 环境下）
wbadmin start systemstaterecovery -version:12/01/2024-02:00 -authsysvol -quiet

# 3. 标记权威
$ntdsutil = @"
activate instance ntds
authoritative restore
restore subtree "$ou"
quit
quit
"@
$ntdsutil | ntdsutil.exe

# 4. 退出 DSRM
bcdedit /deletevalue safeboot
Restart-Computer -Force
```

::: warn 权威恢复会把"删除动作"也覆盖掉——反过来也成立
如果你在备份之后、误删之前**还改过别的对象的属性**，权威恢复不会回退那些改动（因为范围是 `restore subtree` 指定的子树）。

但如果子树内有"备份之后新增的对象"，权威恢复会**把它们删掉**（因为备份里没有）。所以：
- `restore subtree` 的范围要**尽量小**
- 恢复前先导出当前状态（`csvde` 或 `Get-ADObject` 快照），以便对比
:::

### 11.4.4 一个真实场景：删错了 OU 的第十五分钟

```text
时间线：14:00 误删 OU=Contractors（含 47 个账号）

14:01  发现。第一反应：找回收站
14:02  Get-ADObject -IncludeDeletedObjects 查出 47 个对象都在
14:03  Restore-ADObject 逐个还原
14:05  47 个账号都回来了，但登录失败
         → 原因：账号还在禁用状态（因为删除前的状态就是禁用的）
14:07  检查：这 47 个账号本来就在 12 月到期时被禁用了，是正确的
14:08  检查组成员关系：全部正常
14:10  通知业务方：账号已恢复，但本来就该在 12 月禁用

结论：如果没开回收站，这次要走权威恢复：
      - 停机 2 小时
      - 全网复制一次
      - 风险：备份之后的其他变更会被覆盖
      → 成本差 100 倍
```

::: tip 一句话记住
**回收站是"Ctrl+Z"，权威恢复是"时光机"。** 你能用 Ctrl+Z 的时候，绝不要动时光机。
:::

## 11.5 本章小结

五条要带走：

1. **每个站点至少 2 台 DC。** 一台不是"省成本"，是"打补丁等于全站停摆"。
2. **虚拟化域控四条铁律**：不同步时间、不快照回滚、不克隆、不同宿主机。
3. **RODC 的值在于"离线能登录 + 凭据只在本地缓存"**，不是省带宽。Deny List 要宽。
4. **备份必须做到 L3 验证**（隔离环境真恢复一次）。能挂载不等于能恢复。
5. **回收站 > 墓碑 > 权威恢复。** 一条命令换掉 2 小时停机和一次全网复制。

下一章是一次真实的域控事故复盘：一个 2 小时 32 分的上午，从上不了网到全公司恢复，逐分钟拆。
