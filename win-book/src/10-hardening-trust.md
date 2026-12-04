<!-- part: 五、安全与信任 -->
# 第 10 章　AD 加固、信任关系与跨林协作

> AD 是"一次拿下就全都有"的目标。攻击者拿到一个普通域账号，能做的事比大多数人想的多得多：枚举全部用户、找出哪个服务账号有 SPN、请求一张票据离线爆破、找到一个配了非约束委派的老服务器。这一章讲清楚攻击链上的每一环，以及对应的加固手段——不是列一堆基线项，而是讲清"为什么这一项能挡住哪一步"。

## 10.1 先理解攻击者的路径

### 10.1.1 五步拿下整个域

```text
典型的 AD 攻击链（不需要 0day，全部用合法协议）

  ① 拿到一个普通域账号
       钓鱼、密码喷洒（Password Spray）、复用泄露口令
       → 只需要一个能登录的账号，不需要管理员
            ↓
  ② 枚举
       LDAP 查询：所有用户、所有组、所有 SPN、所有委派配置
       → 这一步几乎无法阻止，任何域用户都能读 AD
            ↓
  ③ 提权（三选一）
       a) Kerberoasting：找有 SPN 的账号，请求服务票据，离线爆破
       b) AS-REP Roasting：找"不需要预认证"的账号，直接拿哈希爆破
       c) 找配置错误：非约束委派、ACL 可写、LAPS 未部署
            ↓
  ④ 横向
       PtH（Pass-the-Hash）、PtT（Pass-the-Ticket）
       用拿到的凭据登录更多机器，直到找到域管登录过的机器
            ↓
  ⑤ 拿域控
       DCSync（用复制权限直接拉 NTDS.dit 的哈希）
       或者 Golden Ticket（伪造 TGT，永久后门）
```

::: tip 一句话记住
**AD 攻击链上没有一步是"漏洞"，全是"设计如此但配置错了"。** 所以加固不是打补丁，是**缩小每一步的收益**：让枚举看不到关键信息、让票据爆不出来、让哈希用不了、让复制权限不外泄。
:::
### 10.1.2 四类关键攻击，逐个拆

#### ① Kerberoasting

```text
原理
  - 任何域用户都可以为"有 SPN 的账号"请求服务票据（TGS）
  - TGS 的一部分是用服务账号的 NTLM 哈希加密的
  - 拿到 TGS 离线爆破（hashcat -m 13100）

  为什么危险
  - 不需要管理员权限
  - 不需要触发任何"异常"行为
  - 服务账号的口令往往是"永不过期 + 15 位带年份"
  - 爆破速度：一张 RTX 4090 对 RC4 的 TGS 是几十亿/秒

  找谁最容易被爆
  - 有 SPN 的账号
  - 口令很老（2015 年设的）
  - 用 RC4（eTYPE 23）加密的票据 —— 比 AES 快得多
```

```text
防御的四层（按性价比排序）

  1. 服务账号用 gMSA（组托管服务账号）
     120 位随机口令，自动轮换，没人知道口令
     → 即使被爆，也算不出来
  2. 强制 AES（禁用 RC4）
     msDS-SupportedEncryptionTypes 去掉 0x4
     → 爆破速度下降 1~2 个数量级
  3. 服务账号口令 25 位以上
     → 迫使攻击成本高到不可行
  4. 蜜罐 SPN（检测）
     故意创建一个有 SPN、口令极强、从不登录的账号
     任何人请求它的 TGS 都是可疑的 → 告警
```

```text
检测信号

  Windows 事件 4769（请求 Kerberos 服务票据）
  关键筛选：
    - Ticket Encryption Type = 0x17（RC4）而环境应该只有 AES
    - 同一个账号短时间内请求大量不同 SPN 的票据
    - 请求来自非预期的源 IP

  ⚠️ 4769 的量大到淹没一切，必须先过滤 RC4 才有用
```

#### ② AS-REP Roasting

```text
原理
  - 有些账号设了 "Do not require Kerberos preauthentication"
    （userAccountControl 的 0x400000 = DONT_REQ_PREAUTH）
  - 对这类账号发 AS-REQ，服务器会直接返回用账号哈希加密的 AS-REP
  - 不需要任何凭据就能请求 → 离线爆破

  谁能被爆
  - 0x400000 这个位被设置的账号（通常是历史配置残留）
  - 一般不该有任何账号设这个位
```

```powershell
# 找"不需要预认证"的账号（这一条应该是 0 个）
Get-ADUser -Filter { DoesNotRequirePreAuth -eq $true } -Properties DoesNotRequirePreAuth |
    Select SamAccountName, DistinguishedName, Enabled

# 清理
Set-ADAccountControl -Identity zhangsan -DoesNotRequirePreAuth $false
```

::: warn 这个位是"为了兼容某些老应用"留下的，不是正常配置
历史上有些 LDAP 客户端/Kerberos 实现处理不了预认证，管理员就把这个位打开了。今天没有任何正常运行的应用需要它。

**这个查询的结果应该是空的。** 不是空的，就是配置债。
:::

#### ③ 非约束委派（Unconstrained Delegation）

```text
原理
  - 一台配了"非约束委派"的服务器，在用户访问它时，
    会拿到用户的 TGT 并缓存在内存里
  - 攻击者拿下这台服务器 → 提取所有缓存的 TGT
  - 里面有域管的 TGT → 直接变成域管

  判定标志
    userAccountControl 的 0x80000 (TRUSTED_FOR_DELEGATION)
    或 AD 对象的 msDS-AllowedToDelegateTo 为空但 uAC=0x80000

  历史包袱
    2000/2003 时代做 IIS 双跳、SQL 链接服务器，只能用非约束委派
    2008 之后有约束委派，2012 之后有 RBCD
    但很多老系统至今没改
```

```powershell
# 找出所有非约束委派的机器（结果应该极少，每一条都要有解释）
Get-ADComputer -Filter { TrustedForDelegation -eq $true } -Properties TrustedForDelegation |
    Select Name, DistinguishedName, OperatingSystem

# 找出所有非约束委派的用户（应该是 0）
Get-ADUser -Filter { TrustedForDelegation -eq $true } -Properties TrustedForDelegation |
    Select SamAccountName

# 同时看"敏感且不可委派"标记（这是关键的防线）
Get-ADObject -LDAPFilter "(userAccountControl:1.2.840.113556.1.4.803:=1048576)" |
    Select Name, ObjectClass   # 1048576 = NOT_DELEGATED
```

::: tip 一句话记住
**非约束委派 = 把用户的 TGT 借给别人用。** 每一台这样的机器，都等价于"域管只要登录过它，就相当于把域管交给了这台机器的管理员"。
:::

#### ④ DCSync

```text
原理
  - DCSync 不是漏洞，是"复制协议的正常用法"
  - 只要账号有"复制目录更改"权限（DS-Replication-Get-Changes
    + DS-Replication-Get-Changes-All），就能用 DRSUAPI 拉走
    NTDS.dit 里的所有哈希
  - Mimikatz 的 lsadump::dcsync 就是这个

  这是一个"设计如此"的能力：域控之间就靠它复制
  问题在于：除域控和 DC 组之外，不该有任何人拥有这个权限
```

```powershell
# 找出谁有 DCSync 权限（这是最重要的一次审计）
# 权限 GUID：
#   DS-Replication-Get-Changes      = 1131f6aa-9c07-11d1-f79f-00c04fc2dcd2
#   DS-Replication-Get-Changes-All  = 1131f6ad-9c07-11d1-f79f-00c04fc2dcd2

$domainDN = (Get-ADDomain).DistinguishedName
$acl = (Get-Acl "AD:$domainDN").Access
$acl | Where-Object {
    $_.ObjectType -in '1131f6aa-9c07-11d1-f79f-00c04fc2dcd2',
                     '1131f6ad-9c07-11d1-f79f-00c04fc2dcd2'
} | Select IdentityReference, ObjectType, AccessControlType |
    Sort-Object ObjectType, IdentityReference
```

```text
应该只有这些对象有 DCSync 权限
  ✓ Enterprise Domain Controllers（组）
  ✓ Domain Controllers（组）
  ✓ SYSTEM（DC 自己是 SYSTEM 在跑）
  ✓ Administrators（域内置管理员组）

不该出现但经常出现的
  ✗ 某个"备份系统"的服务账号（配成"我需要复制权限来备份"）
  ✗ Exchange 的某些组（历史遗留）
  ✗ 某个早已离职的管理员账号
  ✗ 人工加的某个人（"临时"加，然后忘了撤）

每一次出现非预期对象，都按"已经被拿下的风险"处理。
```

## 10.2 Tier 模型与特权收口

### 10.2.1 三层的本质

```text
Tier 0  身份控制平面
        域控、AD CS（根 CA 与从属 CA）、AD FS、Entra Connect、
        Entra ID 的 Global Admin、备份系统的"AD 恢复"组件
        ★ 关键：管理这些机器的权限 = 域管，不论账号叫什么

Tier 1  企业服务器与业务系统
        文件、SQL、中间件、业务应用、虚拟化平台、监控

Tier 2  用户设备
        办公电脑、笔记本、移动设备

铁律
  Tier 0 的凭据绝不能在 Tier 1/2 上出现（包括登录、缓存、组策略首选项）
  Tier 1 的管理员不能用它在 Tier 2 上有等同的权限
  Tier 2 → 向上的访问必须经过跳板（PAW / Privileged Access Workstation）
```

```text
最容易被违反的三条

  ① 域管账号登录业务服务器去"看个问题"
     → 凭据缓存进 LSASS，攻击者 dump 一下就有了
  ② 域管账号在办公电脑上收邮件/上网
     → 一条钓鱼链接就够
  ③ 同一个管理员账号既管域控又管业务系统
     → 业务系统被拿下，域控就完了
```

### 10.2.2 特权组：从 500 多个组里挑出真重要的

```text
真正的高危组（不是在"内置"里的都高危）

  Tier 0
    Domain Admins
    Enterprise Admins（林根，贯穿全林）
    Schema Admins（能改 schema，改错了全林完蛋）
    Administrators（域控本地的 Administrators）
    Domain Controllers
    Enterprise Read-Only Domain Controllers
    Read-Only Domain Controllers
    Group Policy Creator Owners（能创建 GPO = 能推任意配置到任意 OU）
    Key Admins / Enterprise Key Admins（能改 msDS-KeyCredentialLink → 可注册影子凭据）
    Account Operators（能改很多账号）
    Backup Operators（能备份 SAM/NTDS → 等价域管）
    Print Operators（历史上能加载打印机驱动 = 能加载 DLL）
    Server Operators（能改 DC 上的服务）

  Tier 1
    Remote Desktop Users（在服务器上）
    Hyper-V Administrators
    Backup Operators（业务服务器的）

  ⚠️ AD 里的内置组有 ACL，只要能被"写成员"，就等于能提权
```

```powershell
# 审计所有高危组的成员（季度必做）
$groups = @(
    'Domain Admins','Enterprise Admins','Schema Admins',
    'Administrators','Domain Controllers','Group Policy Creator Owners',
    'Key Admins','Enterprise Key Admins','Account Operators',
    'Backup Operators','Print Operators','Server Operators',
    'Enterprise Read-Only Domain Controllers'
)
foreach ($g in $groups) {
    $m = Get-ADGroupMember -Identity $g -ErrorAction SilentlyContinue
    if ($m) {
        "[$g]"
        $m | ForEach-Object {
            "  {0}  ({1})  lastLogon={2}" -f $_.SamAccountName, $_.ObjectClass,
                (if ($_.ObjectClass -eq 'user') { (Get-ADUser $_.SamAccountName -Properties LastLogonDate).LastLogonDate } else { '-' })
        }
    }
}
```

::: warn "Administrators" 这个组名有歧义
`Get-ADGroupMember -Identity "Administrators"` 查的是**域里的 Builtin\Administrators**（DomainNC 下的 `CN=Administrators,CN=Builtin,DC=...`），不是每台成员机本地的 Administrators。

成员机本地的 Administrators 是通过 **GPO 的"受限组"（Restricted Groups）** 或者 **GPP 的本地用户和组**统一管理的。后者是攻击者最爱找的——因为**GPP 里的 `cpassword` 是可逆的 AES 加密，密钥是公开的**（MS14-025）。
:::

### 10.2.3 LAPS：本地管理员口令的唯一正解

```text
问题：1000 台机器的本地 Administrator 口令如果都一样，
      拿下一台 = 拿下 1000 台

老解法（已废弃）：GPP 里的本地用户和组，写 cpassword
      → 微软 2014 年公开了密钥，等于明文

正解：LAPS（Local Administrator Password Solution）
      每台机器一个随机口令，存在 AD 的 ms-Mcs-AdmPwd 属性里
      只有被授权的人能读
```

```powershell
# Windows LAPS（2023 起内置，Windows Server 2019+/Win10 21H2+ 可通过更新获得）
# 检查扩展
Get-ADObject -SearchBase (Get-ADRootDSE).SchemaNamingContext -Filter { Name -eq "msLAPS-Password" } |
    Select Name, schemaIDGUID

# 扩展 schema（如果是旧版 LAPS，需要运行 LAPS.x64.msi 的 Update-AdmPwdADSchema）
Update-LapsADSchema

# 给 OU 授权（关键：不是给所有人读！）
Set-LapsADReadPasswordPermission -Identity "OU=Workstations,DC=corp,DC=example,DC=com" `
    -AllowedPrincipals "CORP\GG-LAPS-Helpdesk"

Set-LapsADResetPasswordPermission -Identity "OU=Workstations,DC=corp,DC=example,DC=com" `
    -AllowedPrincipals "CORP\GG-LAPS-Helpdesk"
```

```text
LAPS 的三个配置项（GPO 下发，Computer Configuration → Administrative Templates
                   → System → LAPS）

  Password Settings
    Password Length           默认 14，建议 20+
    Password Complexity       大写+小写+数字+特殊 全开
    Password Age (Days)       默认 30，建议 30
    Do not allow password expiration longer than required   ⚠️ 别开

  Backup Directory Settings
    Backup Directory          Active Directory（默认）
    （如果同时用 Entra ID，可以配 "Both"）

  Administrative Templates
    Enable password encryption  ← 重要！加密 msLAPS-EncryptedPassword
                                  防止"能读 AD 所有人"的攻击者直接读口令
```

::: warn LAPS 不是装上就完事，有三件事必须做
1. **扩展 schema**（`Update-LapsADSchema`）——否则属性不存在，策略不生效
2. **给 OU 授权**（`Set-LapsADReadPasswordPermission`）——默认没人能读，策略生效了但拿不到口令
3. **Audit**（`msLAPS-Password` 属性的读操作）——谁查了谁的口令，这是审计要的证据

第三条最容易被忘。等出了事要追溯"谁拿过这台机器的本地管理员口令"，没有审计就答不出来。
:::

### 10.2.4 三个必配的加固项

```text
① 保护特权账号组（Protected Users 组）
   加入该组后：
     - 不能用 NTLM / Digest / CredSSP 认证
     - 不能用 RC4 或 DES 的 Kerberos
     - 不能做非约束委派
     - TGT 生命周期缩短到 4 小时（不可续订）
     - 不能缓存凭据（Credential Manager 里看不到）
   ⚠️ 不能加服务账号！服务账号需要 NTLM/RC4，加了就挂

② 禁止管理员登录的收口（"Deny access" 系列）
   GPO → Computer Configuration → Windows Settings → Security Settings
       → Local Policies → User Rights Assignment
     - "Deny log on locally"       ← 把 Domain Admins 加进去（在所有工作站/成员服务器上）
     - "Deny log on through Remote Desktop Services"
     - "Deny access to this computer from the network"

③ 账户的"敏感且不可委派"标记
   所有 Tier 0 账号 + 所有服务账号：
     - ☑ Account is sensitive and cannot be delegated
     - ☑ This account supports Kerberos AES 128/256 bit encryption
     - ✗ Do not require Kerberos preauthentication
     - ✗ Store password using reversible encryption
     - ✗ Account is trusted for delegation
```

```powershell
# 批量设置账号标记
$tier0 = Get-ADGroupMember "Domain Admins" | Get-ADUser -Properties *
foreach ($u in $tier0) {
    Set-ADAccountControl -Identity $u -AccountNotDelegated $true `
        -UseDESKeyOnly $false -DoesNotRequirePreAuth $false
    Set-ADUser -Identity $u -Replace @{
        'msDS-SupportedEncryptionTypes' = 24   # 8(AES128) + 16(AES256)
    }
}
```

```powershell
# LAPS 审计：谁读过本地管理员口令（安全日志 4662）
Get-WinEvent -FilterHashtable @{
    LogName = 'Security'; Id = 4662;
    StartTime = (Get-Date).AddDays(-7)
} | Where-Object {
    $_.Message -match 'ms-Mcs-AdmPwd|msLAPS-Password'
} | Select TimeCreated, @{n='Who';e={
    ($_.Message -split "`n" | Select-String 'Account Name:').ToString().Split(':')[1].Trim()
}} | Group-Object Who | Sort-Object Count -Descending
```

::: warn 4662 的审计要先开
默认不记 4662 的目录服务访问。要开：
- GPO → Computer Configuration → Policies → Windows Settings → Security Settings
  → Advanced Audit Policy Configuration → DS Access
  → **Audit Directory Service Access** = Success and Failure
- 同时对 `ms-Mcs-AdmPwd` 属性开 SACL（"Everyone: Read" 审计）

不开就是"事后查不到"。
:::

## 10.3 信任关系：什么时候需要，给了什么

### 10.3.1 四种信任

```text
方向    单向 vs 双向    ← 指"认证方向"，不是"数据流方向"
传递    传递 vs 非传递  ← 指"A→B 信任，B→C 信任，A 是否信任 C"
类型
  父/子（Parent-Child）      同一林内，自动，双向，传递
  树根（Tree-Root）          同一林内，自动，双向，传递
  外部（External）           跨林或跨域，手动，单向，非传递
  林（Forest）               跨林，手动，单向或双向，传递（林内）
  领域（Realm）              与非 Windows Kerberos 域，单向或双向，非传递
  快捷（Shortcut）           同一林内跨域，手动，双向，传递
```

```text
信任的作用（只有这一件事）

  A 信任 B  →  A 域里的资源，允许把 B 域的用户"当作可信主体"
              来做访问控制判定

  它不给：
    - 不给任何文件权限（还要在 ACL 里给 B 的用户）
    - 不给任何组策略影响（GPO 不跨信任传播）
    - 不给任何管理员权限
    - 不给 schema 传播（独立林之间）
```

::: tip 一句话记住
**信任只解决"能不能认证"，不解决"能不能访问"。** 建了信任之后，文件服务器上还得给对面域的用户/组加 ACL，否则依然是拒绝访问。
:::

### 10.3.2 五个必须知道的信任细节

```text
① 信任的"传递性"是认证的传递，不是组的外泄
   A → B 有林信任，B → C 有林信任
   如果 A → B 和 B → C 都是"传递的（Forest 类型）"，
   A 里的用户能否访问 C？
   → 不能。林信任的传递不跨第三个林（要显式建 A → C）
   → 只有"同一林内"的信任自动传递

② SID 过滤（SID Filtering）默认在外部/林信任上开启
   → 阻止"用 SIDHistory 冒充对方域里的高权限"
   → 如果关了（为了迁移），就等于允许对方伪造任意 SID
   → 关之前必须确认：双方都是自己控制的可信林

③ Selective Authentication（选择性认证）
   → 建了信任，但用户默认"不能"认证到任何服务器
   → 要逐台服务器给 "Allowed to Authenticate" 权限
   → 适合：与合作方建信任，但只开放一台应用服务器

④ Name Suffix Routing
   → 决定"哪些 UPN 后缀会走这条信任"
   → 加了信任但没配后缀路由 → 用户用 UPN 登录时找不到路

⑤ 信任的 Kerberos 版本：RC4 → AES
   → 双方都必须是 2008+ 且域功能级别够
   → 老的一方拖累整个信任只能用 RC4
```

```powershell
# 查本域的信任
Get-ADTrust -Filter * | Select Name, Direction, TrustType, ForestTransitive,
    SIDFilteringQuarantined, SelectiveAuthentication, IntraForest

# 查信任的详细属性（包括 SID 过滤状态）
netdom trust corp.example.com /domain:partner.example.com /query

# 建一条单向外部信任（partner 信任我们）
New-ADTrust -Name "partner.example.com" -Direction Inbound -TrustType External

# 建林信任
New-ADTrust -Name "partner.example.com" -Direction Bidirectional -TrustType Forest

# 验证信任
Test-ComputerSecureChannel -Server dc01.partner.example.com -Credential (Get-Credential)
nltest /sc_query:partner.example.com
```

::: warn SID 过滤和 SIDHistory 的关系，是迁移事故的来源
域迁移（Quest / ADMT）会给迁移过来的账号加 `sIDHistory`，里面写着"我在老域里的 SID"。这样老域的资源 ACL 不用改就能继续访问。

但**SID 过滤默认会拒绝带 SIDHistory 的票据**。所以：
- 迁移期间必须**临时关闭 SID 过滤**（`netdom trust ... /quarantine:no /enablesidhistory:yes`）
- 迁移完成后**必须关回去**（`netdom trust ... /quarantine:yes`）
- 忘了关回去 = 这个信任上任何人可以伪造 SID = 整个信任变成洞

迁移项目里这条几乎必忘。建议在项目计划里单独列一行"关闭 SID 过滤的最后期限"。
:::

### 10.3.3 跨林协作的三种模式

```text
模式一：独立林 + 林信任（资源林模型）      ★ 推荐用于并购/隔离
  ├─ 各业务有自己的林
  ├─ 用林信任互认
  ├─ 每个林管自己的账号、自己的 schema、自己的策略
  └─ 代价：两边都要维护，用户有两个账号

模式二：同一林 + 子域/树域              ✗ 已不推荐
  ├─ 共享 schema、共享 Enterprise Admins
  ├─ 子域带来的管理开销大于隔离带来的安全收益
  └─ 微软自己的建议：新部署不要用子域

模式三：跨林 + 无信任（只同步，不认证）
  ├─ Azure AD Connect 把两个林同步到同一个 Entra ID 租户
  ├─ 应用统一走 Entra ID（SAML/OIDC）
  └─ 适合：混合云、大量 SaaS
```

::: note 为什么微软现在不推荐子域
子域的主要动机是"权限隔离"和"策略隔离"。但：
- `Enterprise Admins` 贯穿全林，域之间的隔离是弱的
- 域功能级别只能向上升级，历史包袱会一直拖着
- 每多一个域就多一套域控、一套复制拓扑、一套 FSMO 依赖
- 现代做法是用 OU + 委派 + 资源林实现同样效果

结论：**新环境一个林一个域，隔离靠 OU 和资源林，不靠子域。**
:::

## 10.4 检测：从日志里看出攻击

### 10.4.1 必开的审计策略

```text
Advanced Audit Policy Configuration（GPO 下发）

  DS Access
    ☑ Audit Directory Service Access          Success + Failure   （4662）
    ☑ Audit Directory Service Changes         Success             （5136/5137/5138/5139）

  Logon/Logoff
    ☑ Audit Logon                             Success + Failure   （4624/4625）
    ☑ Audit Kerberos Authentication Service   Success + Failure   （4768/4771）
    ☑ Audit Kerberos Service Ticket Operations Success + Failure  （4769/4770）

  Account Management
    ☑ Audit User Account Management           Success + Failure   （4720-4738）
    ☑ Audit Security Group Management         Success + Failure   （4728-4733）
    ☑ Audit Computer Account Management       Success + Failure

  Policy Change
    ☑ Audit Authentication Policy Change      Success             （4739）

  Account Logon
    ☑ Audit Kerberos Authentication Service
    ☑ Audit Credential Validation
```

```text
体积警告：4769（Kerberos 服务票据）在一个 5000 人的域里
每天几十万到上百万条。全量存是存不住的。

务实做法：
  - 域控上只存 7 天，用 WEF（Windows Event Forwarding）汇总到收集器
  - 在收集器上做过滤/聚合，只保留"异常模式"
  - 或者直接上 SIEM，让 SIEM 做聚合
```

### 10.4.2 六条最有价值的检测规则

```text
① Kerberoasting
   4769 且 Ticket Encryption Type = 0x17 (RC4)
   且 环境本应全 AES
   → 告警：单账号 5 分钟内 RC4 票据 > 10

② AS-REP Roasting
   4768 且 Pre-Authentication Type = 0
   → 告警：任何这类事件

③ 密码喷洒
   4625 跨多账号，来自同一源 IP
   → 告警：单 IP 5 分钟内 4625 涉及 > 20 个不同账号

④ DCSync
   4662 且 ObjectType = 1131f6aa-... 或 1131f6ad-...
   且 发起者不是域控机器账号
   → 告警：任何这类事件（这条几乎不会误报）

⑤ 黄金票据
   4769 的 Ticket Options = 0x40810000 且 票据生命周期异常长（>10 小时）
   或 4768 之后没有对应的 4624
   → 需要基线，误报率高，但漏了就完了

⑥ 委派滥用
   4769 的 Transited Services 出现非预期服务
   → 需要基线
```

```powershell
# 一个可直接用的检测脚本（放在域控上，每 15 分钟跑）
$since = (Get-Date).AddMinutes(-15)

# ① RC4 服务票据（Kerberoasting 嫌疑）
Get-WinEvent -FilterHashtable @{
    LogName='Security'; Id=4769; StartTime=$since
} -ErrorAction SilentlyContinue | Where-Object {
    $_.Message -match 'Ticket Encryption Type:\s+0x17'
} | ForEach-Object {
    $acct = if ($_.Message -match 'Account Name:\s+(\S+)') { $Matches[1] }
    [pscustomobject]@{ Time=$_.TimeCreated; Type='Kerberoast-RC4'; Account=$acct }
} | Export-Csv "C:\sec\kerberoast-$(Get-Date -f yyyyMMddHHmm).csv" -NoTypeInformation

# ② DCSync 嫌疑
Get-WinEvent -FilterHashtable @{
    LogName='Security'; Id=4662; StartTime=$since
} -ErrorAction SilentlyContinue | Where-Object {
    $_.Message -match '1131f6aa-9c07-11d1-f79f-00c04fc2dcd2|1131f6ad-9c07-11d1-f79f-00c04fc2dcd2'
} | Where-Object {
    $_.Message -notmatch '\$$'   # 排除机器账号（域控自己复制）
} | ForEach-Object {
    [pscustomobject]@{ Time=$_.TimeCreated; Type='DCSync'; Raw=$_.Message.Substring(0,200) }
}
```

::: warn 检测规则的价值在于"你确认过它能报出来"
写规则容易，验证规则难。做一个**可验证的检测**：

1. 在测试环境用 Rubeus / Mimikatz 真的打一次
2. 确认告警出来了
3. 记下"从攻击到告警"的延迟
4. 每季度复测一次（因为日志配置可能会被改）

没验证过的规则 = 不知道自己有没有报警能力。
:::

## 10.5 一次性加固清单（可直接执行）

```text
【第 1 周：止血】

  ☐ 清空"不需要预认证"的账号
  ☐ 审计 DCSync 权限，移除所有非预期对象
  ☐ 审计 Domain Admins / Enterprise Admins 成员，删除离职/服务账号
  ☐ 部署 LAPS（扩展 schema + 授权 + 策略）
  ☐ 关掉所有非约束委派（除有书面例外的）
  ☐ Domain Admins 加进所有工作站/成员服务器的 "Deny log on locally"

【第 2-4 周：收口】

  ☐ 建 PAW（特权访问工作站），域管只从 PAW 登录
  ☐ 拆分账号：日常账号 / 管理账号 / Tier 0 账号，三套分开
  ☐ 服务账号迁 gMSA（先列出所有有 SPN 的账号）
  ☐ msDS-SupportedEncryptionTypes 统一为 24（AES128 + AES256），关 RC4
  ☐ Protected Users 组保护所有 Tier 0 交互式账号
  ☐ 开全量高级审计 + WEF 汇总

【第 5-8 周：治理】

  ☐ 特权组季度审计流程化（脚本 + 报告 + 签字）
  ☐ SID 过滤全局确认开启
  ☐ 信任关系清单化，每条写明业务理由和到期日
  ☐ 检测规则上线并验证（至少 Kerberoasting / DCSync / 密码喷洒 三条）
  ☐ AD 回收站启用（这是被删对象恢复的唯一手段）
```

```powershell
# 启用 AD 回收站（一次性，不可逆，必须先确认林功能级别 2008R2+）
Get-ADForest | Select ForestMode
Enable-ADOptionalFeature -Identity 'Recycle Bin Feature' -Scope ForestOrConfigurationSet `
    -Target corp.example.com -Confirm:$false

# 验证
Get-ADOptionalFeature -Filter { Name -eq 'Recycle Bin Feature' } | Select EnabledScopes
```

::: tip 一句话记住
**AD 回收站是"删除用户"这种事故的唯一解。** 开了之后，删除的对象在 `Deleted Objects` 容器里保留 `msDS-deletedObjectLifetime` 天（默认等于 tombstone lifetime，180 天），可以原样还原（含组成员关系）。没开就只能靠备份做权威恢复，代价大得多。
:::

## 10.6 本章小结

六条要带走：

1. **AD 攻击链没有 0day，全是配置错误。** 加固的目标是缩小每一步的收益。
2. **Kerberoasting 的解是 gMSA + 禁 RC4。** 不是"换个 15 位口令"。
3. **非约束委派等于把用户 TGT 交出去。** 每台这样的机器都要有书面理由。
4. **DCSync 权限必须审计到零个非预期对象。** 这条几乎不会误报，看到就查。
5. **信任只解决认证，不解决访问。** SID 过滤临时关闭后必须关回去。
6. **回收站 + LAPS + PAW 是最划算的三件事。** 先做这三个，再谈其它基线。

第五部分（安全与信任）到此结束。下一部分进入高可用与恢复：域控数量怎么定、站点怎么冗余、备份怎么做、权威恢复什么时候用，最后是一次 2 小时 32 分的真实事故复盘。
