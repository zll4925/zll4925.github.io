<!-- part: 一、AD 的地基 -->
# 第 1 章　AD 的逻辑结构：域、树、林、OU 到底怎么划

> 几乎所有 AD 的长期问题，追到最后都是结构设计问题：OU 划错了导致组策略没法加、域建多了导致跨域认证慢、站点没划导致登录要跨广域网。这一章讲这四个边界的设计原则，以及那些"看起来合理但三年后会爆炸"的选择。

## 1.1 四个边界各自的职责

先明确四个概念各自**解决什么问题**，这决定了它们该怎么划。

| 概念 | 是……的边界 | 划它的依据 |
|---|---|---|
| **林（Forest）** | 安全边界 | 谁和谁需要互相完全信任 |
| **域（Domain）** | 复制边界 + 认证边界 | 哪些对象需要一起复制、一起认证 |
| **站点（Site）** | 网络边界 | 哪些位置之间是广域网连接 |
| **OU（Organizational Unit）** | 管理边界 | 谁负责管理哪些对象、哪些策略作用于它们 |

::: warn 最常见的错误：按组织架构划 OU
"我们有研发部、销售部、财务部，所以建三个 OU。"

这看起来自然，但三年后你会遇到：研发部拆成了三个部门、销售部和市场部合并、有人同时在两个部门。**每次组织调整，你都要移动几十个账号，还要重新绑策略**。

OU 应该按**管理需求**划，不是按人划。
:::

## 1.2 林：安全边界

### 1.2.1 一个林意味着什么

林内有**自动的双向信任**，这意味着：

```
· 林内任何域的用户，都可以被授权访问林内任何域的资源
· 林内的 Enterprise Admins 和 Schema Admins 对整个林有控制权
· 林内共享同一个 Schema 和 Configuration 分区
· 林内的所有域控通过 GC 互相查询
```

**关键点：林内没有强隔离。** 如果有人告诉你"我们建了两个域做隔离"，那他要的不是域，是林。

### 1.2.2 什么时候需要新林

只有三种情况需要建新林：

```
1. 需要完全的管理隔离
   例：研发域和生产域必须有不同的人管理，
       且研发域的admin绝对不能碰生产

2. 公司合并，且双方都不愿意让对方的人进自己的林
   例：收购后过渡期，两套 AD 并存，用林信任（Forest Trust）打通

3. 合规要求（数据不能出某个边界）
   例：某些行业的隔离区、涉密网
```

**除此之外，都应该建在一个林里。** 多林的成本极高：两套账号、两套组策略、两套备份、两套监控、跨林查询慢、信任关系脆弱。

### 1.2.3 林功能级别

```powershell
# ═══ 查看当前林/域功能级别 ═══
Get-ADForest | Select-Object Name, ForestMode, DomainNamingMaster, SchemaMaster
Get-ADDomain | Select-Object Name, DomainMode, PDCEmulator, InfrastructureMaster

# 输出示例：
# ForestMode : Windows2016Forest
# DomainMode : Windows2016Domain
```

| 功能级别 | 关键能力 | 现实建议 |
|---|---|---|
| 2008 R2 | 回收站、托管服务账号（gMSA）的前置 | 太老，尽快升级 |
| 2012 R2 | 更细的 Kerberos 策略 | 仍在大量使用 |
| 2016 | PAM（特权访问管理）、时间同步改进 | **推荐的最低目标** |
| 2025 | 最新的安全特性 | 视业务而定 |

```powershell
# ═══ 升级功能级别（不可逆，务必先备份）═══
# 前置检查：所有域控都必须是目标版本
Get-ADDomainController -Filter * | Select-Object Name, OperatingSystem

# 升级域功能级别
Set-ADDomainMode -Identity example.com -DomainMode Windows2016Domain

# 升级林功能级别（必须在所有域都升级后）
Set-ADForestMode -Identity example.com -ForestMode Windows2016Forest
```

::: warn 功能级别只能升不能降
一旦升到 2016，就再也不能加 2012 R2 的域控了。升级前必须确认：**所有域控、所有只读域控、所有 AD LDS 实例都已经是 2016 或更高**。

如果有机房里一台被遗忘的 2012 R2 域控，升级后它会立刻停止复制，而且报错很难懂（`The functional level of the forest is incompatible`）。
:::

## 1.3 域：复制边界

### 1.3.1 域边界意味着什么

```
域内：所有域控互相复制全量的域分区数据（用户、组、计算机、OU、GPO 链接）
域间：只复制 Schema、Configuration、GC 部分
```

所以：

- 一个域里有 10 万个用户，每个域控都存这 10 万个用户
- 两个域各 5 万用户，各自域控只存自己的 5 万（外加 GC 里的部分属性）

### 1.3.2 什么时候需要新域

| 情况 | 该建新域吗 | 理由 |
|---|---|---|
| 分公司，独立 IT 团队 | ❌ 不 | 用 OU + 委派就能实现管理分离 |
| 分公司，网络经常断 | ⚠️ 看情况 | 可考虑只读域控（RODC），不必建新域 |
| 用户数超 10 万，复制压力大 | ✅ 应该 | 分域可以减小复制范围 |
| 需要不同的密码策略 | ❌ 不 | 用**细粒度密码策略**（PSO） |
| 需要不同的账户锁定策略 | ❌ 不 | 同上 |
| 存在不同命名空间（如子公司域名） | ✅ 可以 | 但要评估是否能用 UPN 后缀代替 |
| 需要不同 Schema 扩展 | ✅ 必须 | Schema 是林级的，无法按域区分 |

**最容易被误解的一条：密码策略不需要新域。** Windows Server 2008 起就有细粒度密码策略（Fine-Grained Password Policy）：

```powershell
# ═══ 创建一个只对"特权账号"生效的密码策略 ═══
New-ADFineGrainedPasswordPolicy -Name "Tier0-Privileged-Policy" `
  -Precedence 1 `
  -MinPasswordLength 20 `
  -PasswordHistoryCount 24 `
  -MaxPasswordAge "60.00:00:00" `
  -MinPasswordAge "1.00:00:00" `
  -LockoutThreshold 3 `
  -LockoutDuration "00:30:00" `
  -LockoutObservationWindow "00:30:00" `
  -ComplexityEnabled $true `
  -ReversibleEncryptionEnabled $false

# 应用到组
Add-ADFineGrainedPasswordPolicySubject -Identity "Tier0-Privileged-Policy" `
  -Subjects "Tier0-Admins"

# 查看某个用户最终生效的策略
Get-ADUserResultantPasswordPolicy -Identity zhangsan
```

**Precedence 越小优先级越高。** 一个用户可以同时受多个 PSO 影响，取 Precedence 最小的那个。

### 1.3.3 域的命名

```
❌ 常见错误：用外网域名作为 AD 域名
   公司域名是 example.com，AD 域也建 example.com
   → 结果：所有加入域的机器都把 example.com 当成自己人
   → 访问 www.example.com 时先问域控，域控不知道，超时后才走公网 DNS
   → 内部网站打不开、慢、或者解析到错误的 IP

✅ 正确做法：
   AD 域名：corp.example.com 或 example.local 或 example.internal
   外网域名：example.com
   用户的 UPN 后缀：@example.com（这样登录名和邮箱一致）
```

```powershell
# ═══ 添加 UPN 后缀（让用户的登录名和邮箱一致）═══
# 在 AD 域和信任关系 → 属性 → UPN 后缀，或：
Set-ADForest -Identity corp.example.com -UPNSuffixes @{Add="example.com"}

# 然后给用户设置 UPN
Set-ADUser -Identity zhangsan -UserPrincipalName "zhangsan@example.com"
```

::: tip 一句话记住
**AD 域名 ≠ 公司域名**。AD 域名要避开公网解析路径，用户的 UPN 后缀才应该是公司域名。这两件事在 AD 里可以分开设置，很多人不知道。
:::

## 1.4 OU：管理边界（最需要仔细设计的一层）

### 1.4.1 OU 的三个职责

```
1. 委派（Delegation）
   "销售部的 IT 管理员可以重置销售部员工的密码，但不能碰其他人"

2. 组策略作用域（GPO Linking）
   "所有服务器都要应用安全基线策略"

3. 组织（Organization）
   让人在 ADUC 里能找到东西（这是最次要的）
```

**优先级：委派 > 组策略 > 组织。** 如果组织需求和管理需求冲突，管理需求优先。

### 1.4.2 三种常见的 OU 设计模式

**模式一：按对象类型（推荐起点）**

```
corp.example.com
├─ OU=Users
│   ├─ OU=Employees
│   ├─ OU=Contractors
│   └─ OU=ServiceAccounts
├─ OU=Computers
│   ├─ OU=Workstations
│   ├─ OU=Servers
│   └─ OU=Test (计算机对象被创建时默认落这里)
├─ OU=Groups
│   ├─ OU=SecurityGroups
│   └─ OU=DistributionGroups
├─ OU=ServiceAccounts
├─ OU=AdminAccounts
│   └─ OU=Tier0 / Tier1 / Tier2
└─ OU=Disabled
    ├─ OU=Users
    └─ OU=Computers
```

优点：简单，策略好绑定（所有服务器一个策略），新人容易理解。
缺点：部门级委派不好做（委派要按部门）。

**模式二：按部门（常见但有问题）**

```
corp.example.com
├─ OU=R&D
│   ├─ OU=Users
│   └─ OU=Computers
├─ OU=Sales
├─ OU=Finance
└─ OU=HR
```

优点：委派天然清晰。
缺点：组织调整时大量移动对象；跨部门共用设备无处安放；策略容易重复。

**模式三：混合（推荐给 200 人以上）**

```
corp.example.com
├─ OU=Users
│   ├─ OU=Departments
│   │   ├─ OU=R&D
│   │   ├─ OU=Sales
│   │   └─ OU=Finance
│   ├─ OU=Contractors
│   └─ OU=ServiceAccounts
├─ OU=Computers
│   ├─ OU=Servers
│   │   ├─ OU=WebServers
│   │   ├─ OU=DatabaseServers
│   │   └─ OU=Infrastructure
│   ├─ OU=Workstations
│   │   ├─ OU=Office
│   │   ├─ OU=Engineering
│   │   └─ OU=Kiosk
│   └─ OU=Staging
├─ OU=AdminAccounts
│   ├─ OU=Tier0
│   ├─ OU=Tier1
│   └─ OU=Tier2
└─ OU=Disabled
```

**关键设计**：部门和对象类型分开——用户按部门分（便于委派），计算机按用途分（便于策略）。

### 1.4.3 三个必须遵守的规则

**规则一：管理员账号必须单独放在一个 OU**

```powershell
# ═══ 建立分层管理结构（Tier 模型）═══
# Tier 0：域控、CA、AD 管理账号
# Tier 1：成员服务器
# Tier 2：工作站

New-ADOrganizationalUnit -Name "AdminAccounts" -Path "DC=corp,DC=example,DC=com"
New-ADOrganizationalUnit -Name "Tier0" -Path "OU=AdminAccounts,DC=corp,DC=example,DC=com"
New-ADOrganizationalUnit -Name "Tier1" -Path "OU=AdminAccounts,DC=corp,DC=example,DC=com"
New-ADOrganizationalUnit -Name "Tier2" -Path "OU=AdminAccounts,DC=corp,DC=example,DC=com"

# 设置只有 Tier0 管理员能改这个 OU
# （实际通过 ACL 做，见 7.8 节）
```

原因：管理员账号如果和普通账号放在同一个 OU，一个作用于"所有用户"的组策略可能会影响管理员账号（比如限制登录时间、限制主机访问）——**结果是你把自己锁在外面**。

**规则二：服务账号单独放，且不做交互式登录**

```powershell
# ═══ 服务账号的标准配置 ═══
$svc = New-ADUser -Name "svc_sqlagent" `
  -SamAccountName "svc_sqlagent" `
  -UserPrincipalName "svc_sqlagent@corp.example.com" `
  -Path "OU=ServiceAccounts,DC=corp,DC=example,DC=com" `
  -AccountPassword (Read-Host -AsSecureString "Password") `
  -Enabled $true `
  -PasswordNeverExpires $true `
  -CannotChangePassword $true

# 禁止交互式登录（即使密码泄露也不能用来登录桌面）
Set-ADUser -Identity svc_sqlagent `
  -Replace @{'userAccountControl' = 66048}   # 'NORMAL_ACCOUNT','DONT_EXPIRE_PASSWORD'

# 更好的做法：用组托管服务账号（gMSA），密码由 AD 自动管理
```

**优先用 gMSA**（Group Managed Service Account）：密码由 AD 自动轮换（默认 30 天），不落盘为明文，不需要人知道。

```powershell
# ═══ 创建 gMSA ═══
# 1. 在林中创建 KDS 根密钥（只需一次）
Add-KdsRootKey -EffectiveTime ((Get-Date).AddHours(-10))

# 2. 创建 gMSA
New-ADServiceAccount -Name "gMSA_SqlAgent" `
  -DNSHostName "gMSA_SqlAgent.corp.example.com" `
  -PrincipalsAllowedToRetrieveManagedPassword "SQL-Servers"

# 3. 在目标服务器上安装
Install-ADServiceAccount -Identity "gMSA_SqlAgent"
Test-ADServiceAccount -Identity "gMSA_SqlAgent"

# 4. 配置服务使用 gMSA
#    登录身份填：corp\gMSA_SqlAgent$
#    密码留空
```

**规则三：申请计算机对象的重定向**

新加域的机器默认把计算机对象放在 `CN=Computers`（一个容器，不是 OU），**容器不能应用组策略**。

```powershell
# ═══ 重定向计算机对象创建位置 ═══
$ou = "OU=Staging,OU=Computers,DC=corp,DC=example,DC=com"
redircmp $ou

# ═══ 重定向用户对象创建位置 ═══
# （脚本创建的用户默认放 CN=Users）
$ouUsers = "OU=Employees,OU=Users,DC=corp,DC=example,DC=com"
redirusr $ouUsers

# 验证
Get-ADDomain | Select-Object ComputersContainer, UsersContainer
```

::: warn `redircmp` 背后的机制
它实际上修改了域对象的 `wellKnownObjects` 属性。如果有人在 ADSI 编辑器里改错了这个属性，会导致**所有新加入域的机器都落在奇怪的地方**，而且新机器加域可能失败。
:::

### 1.4.4 OU 设计的五个坑

```
坑 1：把 GPO 绑在域根（Domain Root）
   后果：所有对象都受影响，包括域控、管理员账号
   正确：绑在具体的 OU 上，只覆盖需要的范围

坑 2：OU 层级超过 4 层
   后果：GPO 应用顺序复杂、排查困难、ACL 继承混乱
   正确：层级控制在 3 层以内

坑 3：用 OU 表达动态关系
   后果："所有需要使用 VPN 的用户"做不出来（OU 是静态的）
   正确：用组（Group）表达动态关系，OU 表达静态结构

坑 4：忘记把 OU 加入"阻止继承"
   后果：上级 OU 的策略意外影响下级
   正确：谨慎使用"阻止继承"，它会让排查变难；优先用"强制"和 WMI 筛选

坑 5：OU 名称用中文
   后果：部分老工具、脚本、PS 命令会显示乱码
   正确：OU 用英文（DisplayName 可以用中文）
```

```powershell
# ═══ 给 OU 设置中文显示名（区分 Name 和 DisplayName）═══
New-ADOrganizationalUnit -Name "R&D" `
  -DisplayName "研发部" `
  -Path "OU=Departments,OU=Users,DC=corp,DC=example,DC=com"
```

::: tip 一句话记住
**OU 的 Name 用英文，DisplayName 用中文。** Name 是 DN 的一部分（会出现在所有脚本里），DisplayName 只给人看。
:::

## 1.5 站点：网络边界（详见第 6 章）

站点（Site）不在"逻辑结构"里，但和结构设计强相关，这里先建立概念。

```
站点 = 一组网络连通性良好（快速、便宜）的 IP 子网

作用：
1. 控制复制拓扑（站点间的复制可以压缩、可以按计划）
2. 控制客户端的域控选择（优先选同站点的域控）
3. 控制组策略的跨站点读取行为
```

```powershell
# ═══ 查看站点和子网 ═══
Get-ADReplicationSite -Filter *
Get-ADReplicationSubnet -Filter * | Select-Object Name, Site

# 创建站点和子网
New-ADReplicationSite -Name "Beijing-Office"
New-ADReplicationSubnet -Name "10.10.0.0/16" -Site "Beijing-Office"
New-ADReplicationSubnet -Name "10.11.0.0/16" -Site "Beijing-Office"
```

**关键规则：每个子网都必须属于某个站点。** 如果一个客户端所在子网没有归属任何站点，它会落到 `Default-First-Site-Name`，然后被分配到一个随机的域控——可能是几百公里外的那个。

```powershell
# ═══ 找出没有归属的子网 ═══
# 对比：所有 IP 网段 vs 已登记的 AD 子网
Get-ADReplicationSubnet -Filter * | Select-Object -ExpandProperty Name
```

## 1.6 一个完整的设计示例

### 1.6.1 场景

```
公司：800 人，2 个办公地点（北京总部 600 人，上海分部 200 人）
IT 团队：总部 6 人（含 2 个 AD 管理员），上海 1 人
需求：
  · 上海 IT 能重置上海员工的密码
  · 服务器要统一安全基线
  · 研发部有 20 台 Linux 服务器要加域（用于 SSO）
  · 有 30 个外包人员
  · 已有一个老 AD 域（old.local，200 人），要求一年内迁移完
```

### 1.6.2 设计

```
林：corp.example.com（单林，不建新林）

域：corp.example.com（单域）
    理由：800 人不需要分域；密码策略用 PSO；委派用 OU

站点：
  Beijing-HQ    10.10.0.0/16（域控 2 台）
  Shanghai-Br   10.20.0.0/16（域控 1 台，或 RODC）
  Default-First-Site-Name（保留，但要监控有无意外落入）

OU：
corp.example.com
├─ OU=Users
│   ├─ OU=Employees
│   │   ├─ OU=R&D          ← 委派给研发部 IT
│   │   ├─ OU=Sales        ← 委派给销售部行政
│   │   ├─ OU=Finance
│   │   ├─ OU=HR
│   │   └─ OU=General
│   ├─ OU=Contractors      ← 更严格的策略（登录时间、主机限制）
│   ├─ OU=ServiceAccounts
│   └─ OU=Migration        ← 从 old.local 迁移来的账号暂存区
├─ OU=Computers
│   ├─ OU=Servers
│   │   ├─ OU=DomainControllers  ← 单独，避免误应用策略
│   │   ├─ OU=WebServers
│   │   ├─ OU=DatabaseServers
│   │   └─ OU=LinuxServers       ← 加域的 Linux 机器
│   ├─ OU=Workstations
│   │   ├─ OU=Office
│   │   ├─ OU=Engineering
│   │   └─ OU=Kiosk              ← 公共终端，策略最严
│   └─ OU=Staging            ← redircmp 指向这里
├─ OU=Groups
│   ├─ OU=SecurityGroups
│   └─ OU=DistributionGroups
├─ OU=AdminAccounts
│   ├─ OU=Tier0              ← 域/CA 管理员
│   ├─ OU=Tier1              ← 服务器管理员
│   └─ OU=Tier2              ← 工作站管理员
├─ OU=Disabled
└─ OU=Quarantine             ← 异常账号（自动化系统的隔离区）
```

### 1.6.3 关键决策的理由

| 决策 | 理由 |
|---|---|
| 单林单域 | 800 人不需要分域；上海 IT 用 OU 委派解决 |
| 上海不建独立域 | 建域后要复制全量数据、独立备份、独立监控，成本远超收益 |
| 上海域控用 RODC 还是普通域控 | 看上海 IT 的信任度：如果是自己人，用普通域控（能写）；如果是第三方，用 RODC |
| 研发部独立 OU | 有特殊策略（允许安装开发工具、本地管理员权限） |
| Linux 服务器单独 OU | 只需要应用"域成员基线"，不需要 Windows 特有的策略 |
| 外包人员单独 OU | 更严格的策略：登录时间限制、只能登录指定主机、无 USB 权限 |
| 老域用林信任过渡 | `old.local` 建林信任，然后用 ADMT 迁移账号 |

```powershell
# ═══ 建立这个结构（脚本化，避免手点出错）═══
$domain = "DC=corp,DC=example,DC=com"
$ous = @(
  "Users",
  "Users\Employees",
  "Users\Employees\R&D",
  "Users\Employees\Sales",
  "Users\Employees\Finance",
  "Users\Employees\HR",
  "Users\Employees\General",
  "Users\Contractors",
  "Users\ServiceAccounts",
  "Users\Migration",
  "Computers",
  "Computers\Servers",
  "Computers\Servers\DomainControllers",
  "Computers\Servers\WebServers",
  "Computers\Servers\DatabaseServers",
  "Computers\Servers\LinuxServers",
  "Computers\Workstations",
  "Computers\Workstations\Office",
  "Computers\Workstations\Engineering",
  "Computers\Workstations\Kiosk",
  "Computers\Staging",
  "Groups",
  "Groups\SecurityGroups",
  "Groups\DistributionGroups",
  "AdminAccounts",
  "AdminAccounts\Tier0",
  "AdminAccounts\Tier1",
  "AdminAccounts\Tier2",
  "Disabled",
  "Quarantine"
)

foreach ($o in $ous) {
  $dn = "OU=" + ($o -replace '\\', ',OU=') + "," + $domain
  if (-not (Get-ADOrganizationalUnit -Filter "DistinguishedName -eq '$dn'" -ErrorAction SilentlyContinue)) {
    $parent = if ($o.Contains('\')) {
      "OU=" + ($o.Substring(0, $o.LastIndexOf('\')) -replace '\\', ',OU=') + "," + $domain
    } else { $domain }
    $name = ($o -split '\\')[-1]
    New-ADOrganizationalUnit -Name $name -Path $parent
    Write-Host "Created $dn"
  } else {
    Write-Host "Exists  $dn"
  }
}
```

## 1.7 结构变更的危险操作

### 1.7.1 移动 OU 或对象

```powershell
# ═══ 移动一个 OU（危险！）═══
Move-ADObject -Identity "OU=OldDept,DC=corp,DC=example,DC=com" `
  -TargetPath "OU=Archive,DC=corp,DC=example,DC=com"

# 会发生什么：
# 1. OU 下所有对象的 DN 都变了
# 2. 任何硬编码 DN 的脚本/应用会失败
# 3. GPO 链接会跟着 OU 走（因为链接存在 OU 对象上）
# 4. 但如果有应用/脚本按 DN 直接引用对象，会断
```

::: warn 移动 OU 前必须做的事
1. **搜索所有硬编码 DN 的地方**：脚本、应用配置、SSO 配置、LDAP 查询基
2. **检查 GPO 链接**：`Get-GPInheritance -Target "OU=OldDept,..."`
3. **检查委派**：`(Get-Acl "AD:\OU=OldDept,...").Access`
4. **选低峰期做**，并准备回滚（记录原 DN）
:::

```powershell
# ═══ 移动前：找出所有引用这个 OU 的 GPO ═══
Get-GPO -All | ForEach-Object {
  $g = $_
  $xml = Get-GPOReport -Guid $g.Id -ReportType Xml
  if ($xml -match "OldDept") {
    [pscustomobject]@{ GPO = $g.DisplayName; Id = $g.Id }
  }
}
```

### 1.7.2 删除 OU

```powershell
# ═══ 删除 OU 需要两步（默认保护）═══
# 1. 开启 AD 回收站后，默认会阻止删除非空 OU
Remove-ADOrganizationalUnit -Identity "OU=Test,DC=corp,DC=example,DC=com"
# Remove-ADOrganizationalUnit :  Access is denied

# 2. 必须先清空（或确认真的删除子对象）
Remove-ADOrganizationalUnit -Identity "OU=Test,DC=corp,DC=example,DC=com" `
  -Recursive -Confirm:$false
```

**开启 AD 回收站**（Recycle Bin）是必须的：

```powershell
# ═══ 开启 AD 回收站（不可逆，但必须开）═══
Enable-ADOptionalFeature -Identity 'Recycle Bin Feature' `
  -Scope ForestOrConfigurationSet `
  -Target "corp.example.com"

# 恢复被删除的对象
Get-ADObject -Filter 'isDeleted -eq $true -and name -like "*zhangsan*"' `
  -IncludeDeletedObjects | Restore-ADObject

# 恢复一整棵 OU 树
Get-ADObject -Filter 'isDeleted -eq $true -and -not (isRecycled -eq $true)' `
  -IncludeDeletedObjects -SearchBase "DC=corp,DC=example,DC=com" |
  Restore-ADObject
```

::: tip 一句话记住
**开启回收站之前，删除 OU 是不可逆的**（只能从备份做权威恢复）。开启之后，对象保留 180 天，可以原样恢复。这是接手任何 AD 的第一件事。
:::

## 1.8 本章小结

四条要带走：

1. **林是安全边界，域是复制边界，站点是网络边界，OU 是管理边界。** 划之前先想清楚要控制什么。
2. **能用一个林就别用两个**。多林的成本（两套账号、策略、备份、监控）远超收益。密码策略不同不需要新域，用 PSO。
3. **OU 按管理需求划，不按组织架构划**。管理员账号单独 OU、服务账号单独 OU、计算机对象重定向到专门的 OU。
4. **接手任何 AD 的第一件事：开回收站。** 否则一次误删就是一次灾难。

下一章深入 AD 的数据模型：DN 是什么、Schema 能不能改、全局编录里到底存了什么、为什么查询 10 万用户会很慢。
