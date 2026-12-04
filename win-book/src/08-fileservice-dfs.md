<!-- part: 四、策略与资源 -->
# 第 8 章　文件服务与 DFS：权限、配额、命名空间与复制

> 文件服务器是 AD 环境里故障最少但抱怨最多的服务。它不会宕机，但它会让人登不进去、看不到文件夹、复制冲突、变成 2TB 的垃圾场。这一章讲清 NTFS 权限的叠加规则、共享权限与 NTFS 权限的与运算、访问枚举、配额与文件屏蔽、DFS 命名空间与复制的选型。

## 8.1 权限模型：两套权限的与运算

### 8.1.1 共享权限 × NTFS 权限

```text
一个用户访问 \\fs01\finance\报表\Q2.xlsx 时，要过两道关

  网络访问
     ↓
  ① 共享权限（Share Permission）      \\fs01\finance
       只有三档：Full Control / Change / Read
       只作用于网络访问（从本机访问完全忽略）
     ↓ （与运算 AND）
  ② NTFS 权限（Security Descriptor）   D:\Shares\finance\报表\Q2.xlsx
       细粒度：14 项基本/高级权限
       本地访问和网络访问都生效
     ↓
  最终有效权限 = ① ∩ ②，取最严格的
```

```text
经典组合（微软推荐）

  共享权限：Authenticated Users = Full Control   ← 放开
  NTFS 权限：靠 ACL 精细控制                    ← 收紧

  原因：
  - 共享权限只有三档，做不到"能读能写不能删"
  - 共享权限数量一多，排查复杂度翻倍
  - 两层都严格时，出问题不知道是哪个拦的

  反例（很多人这么干）：
  共享权限 = Read，NTFS = Modify
  → 用户写不进去，以为是 NTFS 问题，查半天
```

::: tip 一句话记住
**共享权限放开，NTFS 收紧。** 共享权限是"门锁"，NTFS 是"抽屉锁"——门锁只留三档，抽屉锁做精细管理。
:::

### 8.1.2 NTFS 权限的叠加规则

```text
规则一：用户的所有组权限是"并集"（累加）
  张三 ∈ [财务组: 读] [财务经理组: 修改]
  → 张三最终 = 读 + 修改 = 修改

规则二：显式 Deny 覆盖一切
  张三 ∈ [财务组: 完全控制] [实习生组: 拒绝写入]
  → 张三最终 = 不能写（Deny 赢）

规则三：继承 > 显式，但显式可以覆盖继承
  父文件夹给了 Modify，子文件夹上显式给了 Read
  → 子文件夹是 Read

规则四：文件权限 > 文件夹权限
  文件上显式设的权限，优先于从文件夹继承来的
```

```text
14 项基本 NTFS 权限（简写）

  完全控制 Full Control
  修改     Modify
  读取和执行 Read & Execute
  列出文件夹内容 List Folder Contents   ← 只对文件夹，且不影响文件
  读取     Read
  写入     Write

高级权限（组成上面六个的原子）
  Traverse folder / Execute file
  List folder / Read data
  Read attributes
  Read extended attributes
  Create files / Write data
  Create folders / Append data
  Write attributes
  Write extended attributes
  Delete subfolders and files
  Delete
  Read permissions
  Change permissions
  Take ownership
  Synchronize
```

### 8.1.3 特殊身份：CREATOR OWNER 与 OWNER RIGHTS

```text
CREATOR OWNER
  - 不是给"创建者"的静态 ACL，是动态替换
  - 文件被创建时，CREATOR OWNER 这个 ACE 里的权限
    会"投影"到实际创建者身上（仅限继承场景）
  - 只对文件夹有效（文件没有子项可继承）

OWNER RIGHTS
  - 所有者天然有 READ_CONTROL（读权限）和 WRITE_DAC（改权限）
  - OWNER RIGHTS 这个 SID 用来把所有者权限限制得更严
  - 典型用法：禁止所有者给自己加权限（防提权）
```

::: warn 一个常见的权限事故
`D:\Shares\finance` 的 ACL 上给了 `CREATOR OWNER = 完全控制，仅适用于"子文件夹和文件"`。结果财务部同事建的每一个 Excel，自己都能完全控制——包括删除、改权限。有人误删了一个共享报表，恢复时发现连备份都没权限读（因为备份账户不在 ACL 里）。

正确做法：**CREATOR OWNER 一般只保留 Read，不保留 Full Control**。需要作者能改，用"部门组 Modify"实现，不用 CREATOR OWNER。
:::

### 8.1.4 有效权限的工具

```powershell
# 图标界面：文件夹属性 → 安全 → 高级 → 有效权限（选用户）

# PowerShell：icacls 是唯一能直接查有效权限的
icacls "D:\Shares\finance" /test

# 查某个用户对某条路径的实际权限（要遍历，比较慢）
$path = "D:\Shares\finance\报表"
$user = "CORP\zhangsan"
(Get-Acl $path).Access | Where-Object {
    $_.IdentityReference -match "zhangsan|财务|Domain Users|Authenticated Users"
} | Select IdentityReference, FileSystemRights, AccessControlType, IsInherited

# 递归导出整个共享的 ACL（审计用）
Get-ChildItem "D:\Shares" -Recurse -Directory | ForEach-Object {
    $acl = Get-Acl $_.FullName
    foreach ($ace in $acl.Access) {
        [pscustomobject]@{
            Path = $_.FullName
            Identity = $ace.IdentityReference
            Rights = $ace.FileSystemRights
            Type = $ace.AccessControlType
            Inherited = $ace.IsInherited
        }
    }
} | Export-Csv D:\acl-audit.csv -NoTypeInformation -Encoding UTF8
```

::: do 用 `Get-Acl` 找"Everyone 完全控制"
```powershell
Get-ChildItem "D:\Shares" -Recurse -Directory -ErrorAction SilentlyContinue |
  ForEach-Object {
    $p = $_.FullName
    (Get-Acl $p).Access |
      Where-Object { $_.IdentityReference -eq 'Everyone' -and
                     $_.FileSystemRights -match 'FullControl' } |
      Select @{n='Path';e={$p}}, IdentityReference, FileSystemRights
  }
```

这是最该定期跑的一次审计。`Everyone: FullControl` 出现在任何业务共享上，都是一个等着发生的勒索软件事件。
:::

## 8.2 共享配置的几个关键选项

### 8.2.1 访问型枚举与 ABE

```text
Access-Based Enumeration（ABE，访问型枚举）

  关闭时：用户能看到自己没有权限的文件夹，点进去报"拒绝访问"
  开启后：没有读取权限的文件夹根本不显示

  利：用户体验好，也少泄露目录结构（安全加分）
  弊：用户会以为"文件夹没了"，会来问"我的共享去哪了"
      排查时也容易误判
```

```powershell
# 开启 ABE
Set-SmbShare -Name "finance" -FolderEnumerationMode AccessBased

# 查现有设置
Get-SmbShare | Select Name, Path, FolderEnumerationMode

# 批量开启
Get-SmbShare | Where-Object { $_.Path -like 'D:\Shares\*' } |
    Set-SmbShare -FolderEnumerationMode AccessBased
```

### 8.2.2 SMB 版本与加密

```powershell
# 查看/设置 SMB 服务端支持的版本
Get-SmbServerConfiguration | Select EnableSMB1Protocol, EnableSMB2Protocol,
    EncryptData, RequireSecuritySignature

# 关掉 SMB1（必须做，WannaCry 就是走 SMB1）
Set-SmbServerConfiguration -EnableSMB1Protocol $false -Force

# 要求签名（防中间人篡改）
Set-SmbServerConfiguration -RequireSecuritySignature $true -Force

# 要求加密（SMB3，性能有开销，内部高敏共享才开）
Set-SmbServerConfiguration -EncryptData $true -Force

# 客户端侧
Set-SmbClientConfiguration -RequireSecuritySignature $true -Force
Set-SmbClientConfiguration -EnableInsecureGuestLogons $false -Force
```

```text
SMB 版本对照

  SMB 1.0   Windows 2000/XP/2003       ❌ 必须禁用（WannaCry/NotPetya）
  SMB 2.0   Vista/2008                 较老
  SMB 2.1   Win7/2008R2                大文件优化
  SMB 3.0   Win8/2012                  加密、多通道、SMB Direct
  SMB 3.1.1 Win10/2016+                预认证完整性、AES-128-GCM
```

::: warn 关掉 SMB1 之前必须先查
```powershell
# 客户端侧：谁还在用 SMB1
Get-SmbClientConfiguration | Select EnableSMB1Protocol
Get-WindowsOptionalFeature -Online -FeatureName SMB1Protocol

# 服务端侧：审计谁在用 SMB1 连过来
Get-WinEvent -LogName 'Microsoft-Windows-SMBServer/Audit' -MaxEvents 200 |
    Where-Object { $_.Id -eq 3000 } | Select TimeCreated, Message
```

老式 MFP 扫描仪、NAS、某些 ERP 客户端、Windows XP 时代的工业设备，都可能只支持 SMB1。直接关会导致这些业务中断。正确顺序是**先审计一个月，再关**。
:::

### 8.2.3 共享权限的正确配法

```powershell
# 新建共享（推荐方式：NTFS 先配好，再建共享）
New-Item -ItemType Directory -Path "D:\Shares\finance" -Force

# NTFS：Domain Admins 完全控制，财务组修改，其他人无权
$acl = Get-Acl "D:\Shares\finance"
$acl.SetAccessRuleProtection($true, $false)   # 断开继承，不复制
$acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
    "CORP\Domain Admins", "FullControl", "ContainerInherit,ObjectInherit", "None", "Allow")))
$acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
    "CORP\GG-Finance-RW", "Modify", "ContainerInherit,ObjectInherit", "None", "Allow")))
$acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
    "CORP\GG-Finance-RO", "ReadAndExecute", "ContainerInherit,ObjectInherit", "None", "Allow")))
Set-Acl "D:\Shares\finance" $acl

# 共享：Authenticated Users 完全控制（靠 NTFS 收口）
New-SmbShare -Name "finance" -Path "D:\Shares\finance" `
    -FullAccess "CORP\Domain Admins" `
    -ChangeAccess "Authenticated Users" `
    -FolderEnumerationMode AccessBased
```

```text
共享权限三档的实际含义

  Read    读文件、列目录、执行程序
  Change  读 + 写 + 删（含删除、改）
  Full    以上 + 改权限（Change Permissions / Take Ownership）

  ⚠️ Change 已经包含删除。想"能删不能改权限"，共享层做不到，
     必须靠 NTFS。
```

## 8.3 配额与文件屏蔽

### 8.3.1 FSRM：不是原生功能，要装

```powershell
# FSRM 是"文件服务器资源管理器"，需要单独安装角色服务
Install-WindowsFeature -Name FS-Resource-Manager -IncludeManagementTools
```

### 8.3.2 配额模板

```text
配额分两种

  硬配额（Hard Quota）
    → 超过就写不进，用户报错
    → 适合：用户家目录、部门共享的硬上限

  软配额（Soft Quota）
    → 只记录、可发通知，不阻止
    → 适合：先观察再决定
```

```powershell
# 建一个 10GB 的硬配额模板
New-FsrmQuotaTemplate -Name "HomeDir-10GB" -Size 10GB -SoftLimit:$false `
    -Threshold @(
        (New-FsrmQuotaThreshold -Percentage 85 -Action (New-FsrmAction -Type Event -EventType Warning -Body "85% used")),
        (New-FsrmQuotaThreshold -Percentage 95 -Action (New-FsrmAction -Type Email -MailTo "it-ops@corp.example.com" -Subject "Quota 95%" -Body "Server: [Source File Path]"))
    )

# 应用到目录
New-FsrmQuota -Path "D:\Home\zhangsan" -Template "HomeDir-10GB"

# 自动应用到新建的用户目录（自动应用配额）
New-FsrmAutoQuota -Path "D:\Home" -Template "HomeDir-10GB"
```

::: tip 一句话记住
**"自动应用配额"才是配额的正常用法。** 手动给每个目录建配额，用户一多就不可维护。开 `New-FsrmAutoQuota`，所有子目录自动套模板。
:::

### 8.3.3 文件屏蔽（File Screening）

```text
文件屏蔽的价值
  - 阻止在共享上存 .mp3 / .mp4 / .iso（省空间）
  - 阻止存 .exe / .msi / .bat（防恶意软件横向传播）
  - 阻止存 .pst（Outlook 归档文件，最容易撑爆配额）

  两种模式
    主动屏蔽（Active Screening）  → 直接拒绝写入
    被动屏蔽（Passive Screening） → 允许写，但记事件
```

```powershell
# 文件组：定义"哪些扩展名算一类"
New-FsrmFileGroup -Name "Blocked-Media" -IncludePattern @("*.mp3","*.mp4","*.avi","*.iso","*.mkv")

# 屏蔽模板
New-FsrmFileScreenTemplate -Name "No-Media" -IncludeGroup "Blocked-Media" -Active

# 应用
New-FsrmFileScreen -Path "D:\Shares" -Template "No-Media"

# 例外（某个子目录允许）
New-FsrmFileScreenException -Path "D:\Shares\marketing\视频素材" -IncludeGroup "Blocked-Media"
```

::: warn .pst 屏蔽是最容易出事的
很多公司会屏蔽 `*.pst`。但 Outlook 的"归档"功能对某些用户是刚需，屏蔽之后他们的 Outlook 直接报错，一通电话就上来了。

上屏蔽之前先做两件事：
1. 用 `被动模式` 跑两周，看实际有多少人写 .pst、导出的报告给业务确认
2. 给一个明确的替代方案（在线归档 / 邮件系统侧的容量扩容）
:::

## 8.4 DFS 命名空间

### 8.4.1 两种 DFS，完全不同

```text
DFS 命名空间（DFS-N）
  → 只是一个"名字到 UNC 路径的映射表"
  → 解决"告诉用户 \\fs01\finance，但 fs01 要下线了"的问题
  → 不含任何数据、不复制、不做负载均衡（除引用多目标）

DFS 复制（DFS-R）
  → 真正的多主复制引擎
  → 解决"两个办公室各有一份共享，要自动同步"的问题
  → 与命名空间可以完全独立使用
```

::: warn 这是 AD 领域最容易被混为一谈的一组概念
`\\corp.example.com\dfs\finance` 这个路径**看起来像负载均衡**，实际上 DFS-N 只会把客户端引到一个目标（默认按站点亲和，取 Active 的第一个）。它不是负载均衡器，不会分担 IO。

真要做负载均衡，要配"引用顺序"和"目标优先级"，或者干脆上多台文件服务器 + 复制 + 手动分流。
:::

### 8.4.2 命名空间模式：域模式 vs 独立模式

| 维度 | 域模式（Domain-based） | 独立模式（Standalone） |
|---|---|---|
| 路径 | `\\corp.example.com\dfs\xxx` | `\\fs01\dfs\xxx` |
| 元数据存哪 | AD（`CN=Dfs-Configuration`） | 服务器注册表 |
| 多台命名空间服务器 | ✅ 支持（容错） | ❌ 单台 |
| 需要 AD | ✅ | ❌（工作组也能用） |
| 故障切换 | ✅ 自动 | ❌ |
| 适用 | 有域的环境，99% 的场景 | 工作组、DMZ 隔离区 |

```powershell
# 装 DFS 组件
Install-WindowsFeature -Name FS-DFS-Namespace, FS-DFS-Replication -IncludeManagementTools

# 建域模式命名空间
New-DfsnRoot -Path "\\corp.example.com\dfs" -Type DomainV2 `
    -TargetPath "\\fs01\dfs-root" -Description "企业共享根"

# 加文件夹
New-DfsnFolder -Path "\\corp.example.com\dfs\finance" -TargetPath "\\fs01\finance"
New-DfsnFolder -Path "\\corp.example.com\dfs\hr" -TargetPath "\\fs01\hr"

# 给一个文件夹加第二个目标（不同站点）
New-DfsnFolderTarget -Path "\\corp.example.com\dfs\finance" -TargetPath "\\sh-fs01\finance"
```

::: note V1 和 V2 的区别，现在只需要记 V2
- **V1（DomainV1）**：2000 时代的格式，元数据存在 `CN=Dfs-Configuration,CN=System`，**不支持超过 5000 个文件夹**，不支持 ABE，不支持访问型枚举。已淘汰。
- **V2（DomainV2）**：2008 引入，元数据也在 AD 但用不同的属性结构，支持 ABE、支持大数量（数万文件夹）、支持引用顺序。**新建一律用 DomainV2。**

建了 V1 之后想升 V2，只能删了重建——所以别"图省事"选 V1。
:::

### 8.4.3 目标选择顺序：站点感知

```text
客户端访问 \\corp.example.com\dfs\finance 时，选目标的顺序

  1. 同站点的目标         ← 最重要
  2. 同站点的目标（但 Target Priority 不同，数字小的优先，默认 0）
  3. 按 Site Link 的 Cost 从低到高，选下一个站点
  4. 如果都没有 → 随机选一个 Active 的

  "Active/Alternative" 状态：
    - Active      → 参与分配
    - Alternative → 只在所有 Active 都不可用时用
```

```powershell
# 设置引用顺序与目标状态
Set-DfsnFolderTarget -Path "\\corp.example.com\dfs\finance" `
    -TargetPath "\\fs01\finance" -TargetPriority 0 -State Online

Set-DfsnFolderTarget -Path "\\corp.example.com\dfs\finance" `
    -TargetPath "\\sh-fs01\finance" -TargetPriority 100 -State Online

# 客户端缓存多久重算一次（默认 300 秒）
Set-DfsnRoot -Path "\\corp.example.com\dfs" -EnableAccessBasedEnumeration $true
```

::: warn 客户端有缓存，"切了目标"不会立刻生效
DFS 客户端会把"什么路径对应哪个服务器"缓存在本机，默认约 5 分钟（`DfsCacheTimeout`）。故障切换时，用户在缓存过期前还是会往旧的、挂掉的服务器连。

想强制刷新：
```cmd
dfsutil /pktflush
dfsutil /PurgeMupCache
```
这两个命令在现场救急时很有用——比让用户"注销重登录"快。
:::

## 8.5 DFS-R：复制引擎的真相

### 8.5.1 它不是"同步盘"

```text
DFS-R 的工作方式

  ① 检测变更          USN Journal（NTFS 变更日志）+ RDC 哈希
  ② 暂存（Staging）   变更文件先复制到 Staging 目录
  ③ 计算差异          RDC（Remote Differential Compression）
                      只传"变化了的块"，不是整个文件
  ④ 传输              走 RPC（动态端口）
  ⑤ 落地             应用到目标
  ⑥ 冲突处理          比你想象的复杂（见 8.5.3）
```

```text
DFS-R 的关键参数

  Staging 目录      D:\System Volume Information\DFSR\Staging
  Staging 大小      默认 4GB，可调（大文件多要调大）
  Conflict and Deleted 目录
                    存放冲突文件和被删文件
  复制节奏          默认由 Schedule 决定（新建时是全时复制）
```

```powershell
# 查 Staging 使用情况（快满时会大量事件 4202/4204 告警）
Get-DfsrMembership -GroupName "RG-Finance" |
    Select ComputerName, ContentPath, StagingPath, StagingPathQuotaInMB

# 调 Staging 大小
Set-DfsrMembership -GroupName "RG-Finance" -ComputerName FS01 -StagingPathQuotaInMB 32768 -Force
```

::: warn Staging 满了会怎样
Staging 满了之后，DFS-R **不会停止复制**，但会退化成"直接读源文件传输"，性能急剧下降，尤其在大文件上。同时事件日志会大量报 4202（Staging 空间不足）。

规则：**Staging 至少是"单个最大文件 × 数量的一个安全余量"，经验值是复制内容的 1~2%，但单个大文件场景要单算。** 一个 500GB 的共享里有几个 20GB 的 CAD 文件，4GB 的 Staging 显然不够。
:::

### 8.5.2 复制拓扑

```text
三种拓扑

  中心辐射（Hub and Spoke）     ★ 推荐
      SH-FS01 ──── BJ-FS01
         │
      GZ-FS01
    → 只在中心间建双向，辐条只跟中心双向
    → n 个站点 = 2(n-1) 条连接，扩展性好
    → 缺点是中心挂了，辐条之间不能互通

  全网状（Full Mesh）
      任意两点都连
    → n(n-1)/2 条连接，n=10 就是 45 条
    → 只适合小规模（≤4 个点）

  自定义（Custom）
    → 手工指定，灵活但难维护
```

```powershell
# 建复制组（拓扑由 New-DfsReplicationGroup + Add-DfsrConnection 决定）
New-DfsReplicationGroup -GroupName "RG-Finance" -Description "财务共享双向复制"

# 加成员
Add-DfsrMember -GroupName "RG-Finance" -ComputerName "SH-FS01","BJ-FS01","GZ-FS01"

# 加连接（注意：连接是单向的，双向要建两条）
Add-DfsrConnection -GroupName "RG-Finance" -SourceComputerName "SH-FS01" -DestinationComputerName "BJ-FS01"
Add-DfsrConnection -GroupName "RG-Finance" -SourceComputerName "BJ-FS01" -DestinationComputerName "SH-FS01"

# 配成员（内容路径、Staging）
Set-DfsrMembership -GroupName "RG-Finance" -ComputerName "SH-FS01" `
    -FolderName "finance" -ContentPath "D:\Shares\finance" -PrimaryMember $true -Force
```

::: tip 一句话记住
**连接是有向的。** `Add-DfsrConnection A → B` 只建 A 到 B 的方向。双向复制要建两条。这个设计让人困惑，但好处是可以做"单向汇集"（各分支汇总到中心，中心不回推）。
:::

### 8.5.3 冲突处理：谁赢

```text
两个成员同时修改了同一个文件 → DFS-R 怎么决定？

  规则一：最后写入者赢？其实是"最后被复制到的赢"，即
          根据文件的版本号（GVSN）和时钟判定

  规则二：输的那一份不会丢，进 ConflictAndDeleted 目录
          \\fs01\D$\System Volume Information\DFSR\ConflictAndDeleted\
          默认保留 60 天（ConflictAndDeletedQuotaInMB = 4GB）

  规则三：目录被"重命名 vs 删除"冲突时，
          被删的进入 ConflictAndDeleted，重命名生效
```

```powershell
# 查冲突文件
$c = "D:\System Volume Information\DFSR\ConflictAndDeleted"
Get-ChildItem $c -Recurse -File -ErrorAction SilentlyContinue |
    Select FullName, Length, CreationTime

# 相关事件
Get-WinEvent -LogName 'DFS Replication' -MaxEvents 500 |
    Where-Object { $_.Id -in 4412, 4604, 4614, 4412 } |
    Select TimeCreated, Id, Message
```

::: warn 多主复制不适合做"业务数据的主存储"
DFS-R 是**多主复制**，没有"主节点"概念，没有文件锁的全局仲裁。两个站点同时编辑一个文件，必然有一方进 ConflictAndDeleted。

所以：
- ✅ 适合：文档共享、软件分发、只读的参考资料
- ⚠️ 勉强：部门共享，但用户要知道"不要跨站点协作同一个文件"
- ❌ 不适合：数据库文件（.mdf / .ldf）、Access（.mdb）、任何需要文件锁的东西

把 SQL Server 的 MDF 放进 DFS-R 目录，是所有"新奇故障"里最经典的一种——表现为数据库损坏，且找不到原因。
:::

### 8.5.4 DFS-R 的健康检查

```powershell
# 1. 复制积压（backlog）——最重要的一项
Get-DfsrBacklog -GroupName "RG-Finance" -SourceComputerName SH-FS01 -DestinationComputerName BJ-FS01 -Verbose

# 2. 复制状态摘要
Get-DfsrState -ComputerName BJ-FS01 | Select ReplicationGroupName, Inbound, UpdateState

# 3. 成员与连接
Get-DfsrMembership -GroupName "RG-Finance" | Format-Table
Get-DfsrConnection -GroupName "RG-Finance" | Format-Table

# 4. 复制统计（吞吐、文件数）
Get-DfsrReplicatedFolderInfo -GroupName "RG-Finance"

# 5. 强制复制（选一个方向）
Sync-DfsReplicationGroup -GroupName "RG-Finance" -SourceComputerName SH-FS01 `
    -DestinationComputerName BJ-FS01 -DurationInMinutes 60
```

```text
backlog 怎么读

  Get-DfsrBacklog 返回"源上还有多少个变更没有传到目标"
  → 数字持续增长 = 复制跟不上（带宽不够 / 文件太多 / 大文件多）
  → 数字突然归零但没传新文件 = 复制通道断了（连接故障）

  正常状态：几十到几百，且能回落
  异常状态：几千以上且不回落
```

::: tip 一句话记住
**DFS-R 排查只看三个数：backlog 大不大、方向和连接、最近一次错误码。** 其它指标都是辅助。
:::

## 8.6 一次真实的文件服务事故：Staging 撑爆与权限漂移

```text
背景：3 个站点的财务共享，RS-Finance 复制组，中心 SH-FS01 对 BJ / GZ 双向

现象：
  - 上海同事建的凭证扫描件，广州同事 2 天后才看到
  - 事件日志里 4202（Staging space）警告逐渐增多

排查：
  1. Get-DfsrBacklog SH→GZ → 12,400 个变更未复制（正常应 <500）
  2. Staging 目录占满 4GB（配额 4096MB）
  3. 单个 PDF 平均 12 MB，一次扫描导入 3,000 个 → 36 GB

根因：
  Staging 是按"文件个数×块哈希"占空间，不是按文件大小
  默认 4GB 在"小文件海量"场景下够用，在大文件批量导入时不够

修复：
  1. 临时：Staging 调到 32GB，加一块盘
  2. 治本：把扫描件的临时导入区从复制目录里挪出来，
          先导到非复制区，压缩/合并成 PDF/A 之后再放回复制目录
  3. 加监控：Staging 使用率 > 80% 告警
```

```powershell
# Staging 使用率监控（Prometheus textfile 格式）
$m = Get-DfsrMembership -GroupName "RG-Finance"
$lines = foreach ($x in $m) {
    $used = (Get-ChildItem "$($x.StagingPath)" -Recurse -File -ErrorAction SilentlyContinue |
             Measure-Object Length -Sum).Sum
    $pct = if ($x.StagingPathQuotaInMB -gt 0) {
        [math]::Round($used / 1MB / $x.StagingPathQuotaInMB * 100, 2)
    } else { 0 }
    "dfs_staging_used_percent{server=`"$($x.ComputerName)`"} $pct"
}
$lines | Set-Content C:\metrics\dfs_staging.prom
```

::: warn 这条事故的教训不是"Staging 要调大"
真正的教训是：**任何"共享目录"都要区分"工作区"和"归档区"。** 用户直接往里丢 3000 个 12MB 的扫描件，任何复制引擎都会卡。治理手段是：

1. 扫描件走专门的"收件箱"（不复制），定期批量处理
2. 复制目录里限制单文件大小（FSRM 文件屏蔽可以按大小）
3. 把"跨站点可见的时延"写进 SLA 并告知业务
:::

## 8.7 本章小结

五条要带走：

1. **共享权限只有三档，放开它，用 NTFS 收口。** 两层都严格，出问题不知道是哪个拦的。
2. **显式 Deny 覆盖一切，组权限取并集。** CREATOR OWNER 别给完全控制。
3. **DFS-N 是名字映射，不是负载均衡。** 客户端有 5 分钟缓存，切换要 `dfsutil /pktflush`。
4. **DFS-R 是多主复制，有冲突，会丢一侧。** 别把数据库、Access 文件放进去。
5. **DFS-R 健康只看 backlog 和 Staging 使用率。** backlog 涨而不落 = 复制通道病，Staging 满 = 容量病。

第四部分到此结束。下一部分进入安全与信任：证书服务与 PKI、LDAPS、AD 加固、信任关系与跨林协作。
