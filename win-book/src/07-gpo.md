<!-- part: 四、策略与资源 -->
# 第 7 章　组策略：处理顺序、WMI 筛选、慢启动与冲突

> 组策略是 AD 里最容易"配了不生效"的东西。原因几乎从来不是策略写错了，而是**你算错了它该在哪一层生效**、或者**它被更高优先级的策略覆盖了**、或者**它根本没被处理到**。这一章把这三件事的判定顺序讲清楚。

## 7.1 组策略到底是什么

### 7.1.1 两个部分：容器 + 文件

组策略对象（GPO）不是一个东西，是**两份数据**，必须同时存在才有效：

| 组成 | 存在哪 | 内容 | 复制方式 |
|---|---|---|---|
| GPO 容器 | AD 数据库（`CN=Policies,CN=System,<domain>`） | 版本号、链接关系、`gPCFileSysPath` | 走 AD 复制 |
| GPT（模板文件） | SYSVOL（`\\<domain>\SYSVOL\<domain>\Policies\{GUID}\`） | `GPT.INI`、`Machine\`、`User\`、`ADM` | 走 DFS-R 复制 |

```text
一个 GPO 的两半
├─ AD 里：CN={31B2F340-016D-11D2-945F-00C04FB984F9},CN=Policies,CN=System,DC=corp,DC=example,DC=com
│    ├─ versionNumber       ← AD 侧的版本号（用户部分 / 计算机部分各 16 位）
│    ├─ gPCFileSysPath      ← 指向 SYSVOL 的 UNC 路径
│    └─ gPCWQLFilter        ← WMI 筛选器
└─ SYSVOL 里：\\corp.example.com\SYSVOL\corp.example.com\Policies\{31B2F340-...}\
     ├─ GPT.INI            ← 文件侧的版本号，必须与 AD 侧一致
     ├─ Machine\Registry.pol
     ├─ User\Registry.pol
     └─ Machine\Scripts\...
```

::: warn 这个不一致是"策略显示改了但客户端没变"的头号原因
如果 AD 侧 `versionNumber` 已经变了，但 `GPT.INI` 里的版本号没变（或者反过来），客户端会认为"没更新"，于是**跳过下载**。检查方法：

```powershell
# AD 侧版本号
Get-GPO -Name "Baseline-Security" | Select-Object DisplayName, GpoStatus,
    @{n='AD版本';e={$_.ComputerVersion}}, @{n='AD用户版本';e={$_.UserVersion}}

# SYSVOL 侧版本号
$g = Get-GPO -Name "Baseline-Security"
Get-Content "\\corp.example.com\SYSVOL\corp.example.com\Policies\{$($g.Id)}\GPT.INI"
```

两者必须对得上（`Version=` 的高 16 位是计算机、低 16 位是用户）。对不上就是 SYSVOL 复制滞后或损坏。
:::

### 7.1.2 为什么"组策略慢"

组策略处理是**同步的**，而且发生在登录/开机的最早期。用户看到的"开机卡 3 分钟"，很多时候就是组策略在等一个超时：

```text
一台机器开机的顺序（简化）
1. BIOS / 引导
2. 内核加载、服务启动（并行）
3. 网络栈就绪 ← 组策略必须等到这一步
4. ⏳ 计算机组策略处理（同步，阻塞登录界面出现）
      ├─ 找 DC（DsGetDcName）——超时 6 秒起，最长可到 60 秒
      ├─ 读 SYSVOL（SMB）——慢链路/丢包时最慢
      ├─ 应用软件安装（.msi）——可能几分钟
      └─ 启动脚本——同步等待完成
5. 出现 Ctrl+Alt+Del 登录界面
6. 用户登录
7. ⏳ 用户组策略处理（同步，阻塞桌面出现）
      ├─ 驱动器映射
      ├─ 文件夹重定向
      └─ 登录脚本
8. 桌面出现
```

::: tip 一句话记住
**组策略是登录路上的收费站，不是后台任务。** 任何让它变慢的东西——找不到 DC、SYSVOL 带宽不足、软件安装包太大、脚本里有 `ping -n 60`——都会直接变成用户在门口排队的时间。
:::

## 7.2 处理顺序：LSDOU 与优先级

### 7.2.1 五层顺序

组策略按 **Local → Site → Domain → OU（自上而下）** 的顺序处理，后处理的覆盖先处理的：

```text
LSDOU 处理顺序与优先级

  L  Local（本地策略）            ← 最先处理，优先级最低
  S  Site（站点链接的 GPO）        ← 很少用，一般不用
  D  Domain（域根链接的 GPO）      ← 域级基线放这里
  O  OU（组织单位，从父到子）      ← 主体，越深优先级越高
     ├─ OU=Employees
     └─ OU=Finance（更深的，优先级更高）

优先级：OU 越深 > 越靠后 > 越晚处理 = 越优先
```

```text
同一层级内的多条 GPO：

  OU=Finance 链接了三个 GPO
  ├─ [1] Baseline-Security      ← Link Order 1，最后处理 → 优先级最高
  ├─ [2] Finance-Applications   ← Link Order 2
  └─ [3] Finance-Drive-Maps     ← Link Order 3，最先处理 → 优先级最低
```

**Link Order 数字越小，优先级越高。** 这个方向很多人记反，记住"数字小 = 先算出来的结论被后面的盖掉，所以数字小的反而是最终值"。

### 7.2.2 三个覆盖开关

每一层上都有三个复选框，它们能推翻上面的顺序：

| 开关 | 位置 | 作用 | 谁能设 |
|---|---|---|---|
| **Block Inheritance**（阻止继承） | OU 上 | 让这个 OU 不再接收上层的 GPO | 对该 OU 有链接权限的人 |
| **Enforced**（强制） | GPO 链接上 | 这个 GPO 不会被下面的 Block 挡住，且优先级提到最高 | 需要链接权限 + 不能是被 Block 的那一方 |
| **Loopback**（环回处理） | GPO 的计算机配置里 | 用用户对象所在 OU 的策略替代计算机所在 OU 的用户策略 | 配在计算机上 |

```text
Block 与 Enforced 的对抗

  域根 ──[GPO-A: Enforced]────────────┐  ← 强制，穿透
   │                                   │
   └─ OU=Servers                       │
        │                              │
        └─ OU=DMZ ──[Block Inheritance]─┘  ← 想挡住上面所有
             │
             └─ 结果：GPO-A 依然生效（Enforced 赢了 Block）

  如果 GPO-A 没有 Enforced：
  域根 ──[GPO-A]──────────────────────→ 被 Block 挡住，不生效
```

::: warn Enforced 不能对抗 Enforced
两个都设了 Enforced 的 GPO 冲突时，回到正常顺序（上层输给下层，或者看 Link Order）。这就是为什么**域根上不要随手加 Enforced**——它会把整个域的层次结构压平，后面没人能覆盖。
:::

### 7.2.3 冲突的真正判定规则

同一个设置项被多个 GPO 配置时，判定按这个顺序：

1. **Enforced 的赢过没 Enforced 的**
2. 都 Enforced 或都没 Enforced → **后处理的赢**（OU 深 > 浅，Link Order 小 > 大）
3. 同层同序 → **最后写入的赢**（实际上看 `versionNumber`）

不是"最后一个 GPO"赢，是"最后一个**处理**的 GPO"赢。这两者只有在一条链路上才等价。

### 7.2.4 管理模板 vs 首选项：一个例外

**组策略首选项（GPP，Group Policy Preferences）** 不走上面这套"覆盖"逻辑，它走的是**"最后写入者赢 + 可设置动作"**：

| 动作 | 行为 |
|---|---|
| Create | 不存在才建 |
| Replace | 删除重建 |
| Update | 存在则改，不存在则建（默认） |
| Delete | 删除 |

```text
管理模板（Administrative Templates）：同一项，高层覆盖低层，只留一个值
首选项（Preferences）：同一项，按顺序执行动作，最后一个 Update/Replace 生效

⚠️ 陷阱：两个 GPO 都用首选项 Update 同一个注册表值
   → 结果取决于处理顺序，且每次刷新都会重写一遍
   → 排查时 gpresult 看到的"获胜 GPO"可能和实际不符
```

::: tip 一句话记住
**管理模板是"声明式"的——最终只有一个值；首选项是"命令式"的——按顺序执行动作。** 混用两者配同一项，就会出现"gpresult 说这个 GPO 赢，但实际值是另一个 GPO 的"。
:::

## 7.3 处理范围：谁会被处理到

组策略能不能落到一台机器上，要过五道门：

```text
一台机器上某条 GPO 是否生效的判定链

① 链接存在吗？        GPO 必须链接到 Site/Domain/OU 上
      ↓ 是
② 安全筛选通过吗？    GPO 的 ACL 里，计算机/用户要有 Apply group policy
      ↓ 是
③ WMI 筛选通过吗？    gPCWQLFilter 的 WQL 查询返回 True
      ↓ 是
④ 被 Block 挡了吗？   OU 上没设 Block，或者 GPO 设了 Enforced
      ↓ 是
⑤ 回环覆盖了吗？      Loopback 的 Merge/Replace 是否改变了结果
      ↓
   生效
```

### 7.3.1 安全筛选（Security Filtering）

默认 GPO 的 ACL 里 `Authenticated Users` 有 `Apply group policy`。常见的两种改法：

```text
场景一：只对某个组生效
  → 从 ACL 移除 Authenticated Users 的 Apply
  → 添加 "GG-GPO-Baseline-Apply" 组，给 Apply
  ⚠️ 必须同时给 Authenticated Users 或 Domain Computers "Read"，
     否则计算机读不到 GPO 本体，一样不生效

场景二：对某个组排除（Deny）
  → 在 Delegation 里加该组，Deny "Apply group policy"
  ⚠️ Deny 优先级最高，且会被 gpresult 显示为 "Denied (Security)"
```

```powershell
# 查看谁被安全筛选掉了
Get-GPPermission -Name "Baseline-Security" -All |
    Where-Object { $_.Permission -eq 'GpoApply' } |
    Select-Object Trustee, Permission, Inherited
```

::: warn 删掉 Authenticated Users 的 Read 是最常见的"配了不生效"
`Apply group policy` 依赖 `Read`。只给自定义组 Apply 却不给任何主体 Read，客户端连 GPO 都下载不下来。正确做法是：**Authenticated Users 保留 Read，去掉 Apply**，再给目标组 Apply。
:::

### 7.3.2 WMI 筛选（WMI Filter）

WMI 筛选是一个 WQL 查询，在**目标机器上本地执行**，返回非空集合即通过：

```text
常用 WMI 筛选

按操作系统版本（只对 Win10/11 生效）：
SELECT * FROM Win32_OperatingSystem WHERE Version LIKE "10.%" AND ProductType = "1"

按机型（只对笔记本生效）：
SELECT * FROM Win32_Battery WHERE BatteryStatus <> 0

按内存（只对 ≥8G 的机器生效）：
SELECT * FROM Win32_ComputerSystem WHERE TotalPhysicalMemory >= 8589934592

按 OU 以外的方式区分（比如按机箱类型）：
SELECT * FROM Win32_SystemEnclosure WHERE ChassisTypes = "10"
  （10 = Notebook）
```

```powershell
# 建一个 WMI 筛选器
$f = New-GPO WmiFilter -Name "Win10-Only"
$f.WmiFilter = "SELECT * FROM Win32_OperatingSystem WHERE Version LIKE '10.%'"
Set-GPO -Name "Baseline-Security" -WmiFilter "Win10-Only"
```

::: warn WMI 筛选有性能代价，且失败是静默的
- 每个 GPO 的 WMI 筛选都要在客户端**本地查一次 WMI**，慢机器上单次可能几百毫秒到几秒
- 查询写错（比如属性名拼错）→ 返回空集合 → **静默判定为不通过**，`gpresult` 只写 `Filtering: Denied (WMI Filter)`
- 一个 OU 上几十个 GPO 各带 WMI 筛选 → 开机时间线性增长
- 优先用**安全筛选 + OU 结构**做区分，WMI 筛选只在真的没法用结构表达时用（比如按硬件型号）
:::
## 7.4 刷新机制：什么时候生效

### 7.4.1 四个刷新触发点

```text
组策略刷新的四个时刻

① 计算机开机         计算机配置处理一次
② 用户登录           用户配置处理一次
③ 后台刷新           默认 90 分钟 ±0~30 分钟随机抖动
                      （域控自己：5 分钟）
④ 手动触发           gpupdate /force
```

```powershell
# 手动刷新
gpupdate /force            # 计算机 + 用户，全部重装
gpupdate /target:computer  # 只刷计算机
gpupdate /target:user      # 只刷用户
gpupdate /boot             # 刷完后重启
gpupdate /logoff           # 刷完后注销（软件安装类需要）
```

::: warn 后台刷新刷不动的东西
后台 90 分钟刷新**只重算策略，不重跑脚本，不重装软件**。这几类必须开机或登录才生效：

| 类型 | 后台刷新是否生效 |
|---|---|
| 安全设置（密码策略、审核策略） | ❌ 需要重启/重新登录（部分需要重启） |
| 软件安装（.msi，已分配/已发布） | ❌ 需要开机或登录 |
| 启动脚本 / 登录脚本 | ❌ 只在对应时机跑 |
| 文件夹重定向 | ❌ 需要重新登录 |
| 注册表策略（管理模板） | ✅ 生效 |
| 驱动器映射（首选项） | ✅ 生效（后台刷新时会重映射） |
| 打印机部署（首选项） | ✅ 生效 |

所以"我改了密码策略，`gpupdate /force` 了怎么还不生效"——因为密码策略是**域级**的，且只在登录/改密时读取。参见 7.7 节。
:::

### 7.4.2 刷新间隔的配置

```text
刷新间隔由两个策略控制（计算机配置 → 管理模板 → 系统 → 组策略）：

  "Set Group Policy refresh interval for computers"
    → 默认 90 分钟，抖动范围 0~30 分钟
  "Set Group Policy refresh interval for domain controllers"
    → 默认 5 分钟
  "Turn off background refresh of Group Policy"
    → 开启后只在开机/登录时处理（笔记本漫游场景常用）
```

::: note 笔记本 + VPN 场景的常见配置
远程办公的笔记本，如果后台刷新时 VPN 没连上，每个 GPO 都要等一次超时（默认几次重试，累计可能 30 秒~2 分钟），用户感觉"电脑卡"。常见做法：

- 开 `Turn off background refresh`（只在开机/登录时处理）
- 或把刷新间隔拉长到 240 分钟
- 或配 `Slow network` 检测阈值，让组策略识别"这是慢链路"并跳过非关键项
:::

## 7.5 慢启动：一份完整的排查路径

"开机慢"在 AD 环境里是一个专门的课题，微软叫它 **Slow Boot / Slow Logon**。它在组策略层面有十来个已知成因，按影响概率排序：

### 7.5.1 十大成因

| # | 成因 | 典型现象 | 判定方法 |
|---|---|---|---|
| 1 | 找不到域控（DNS 错） | 登录卡 30~60 秒，最后用缓存凭据 | `nltest /dsgetdc:corp.example.com` |
| 2 | SYSVOL 访问慢 | 卡在 "Applying Group Policy" | `net use \\corp.example.com\SYSVOL` 计时 |
| 3 | 软件安装 GPO 包太大 | 每次开机都慢，第一次特别慢 | 事件 1500/1509 |
| 4 | 启动脚本里有同步等待 | 稳定慢 N 秒 | 审查脚本里的 `ping -n`/`timeout`/`sleep` |
| 5 | 驱动器映射指向不可达的共享 | 登录卡 15~45 秒 | GPP 驱动器映射的"先连接后映射" |
| 6 | WMI 筛选过多 | 开机投入时间线性增长 | 统计 OU 链上的 WMI 筛选数量 |
| 7 | 打印机部署指向离线打印服务器 | 登录卡 | 事件 1112 |
| 8 | 漫游配置文件/文件夹重定向到慢存储 | 登录卡很久 | 计时 `\\fileserver\profiles` |
| 9 | 客户端侧扩展（CSE）第三方注册过多 | 每个 CSE 都要跑 | 看 `winlogon` 的 `GPExtensions` |
| 10 | 等待网络就绪（`Always wait for the network at startup`） | 开机固定多等 30 秒 | 该策略是否开启 |

### 7.5.2 定位方法：事件日志

```text
关键事件（客户端"应用程序和服务日志 → Microsoft → Windows → GroupPolicy → Operational"）

  4001  开始处理计算机策略
  5016  处理完成，附带每个 CSE 的耗时
  5312  列出本次处理的 GPO 及耗时（最有价值）

关键事件（System 日志）
  6005/6006  事件日志服务启停 —— 开机时间的可靠锚点
  7001       依赖服务启动
  5719       无法联系域控（Netlogon）
  1129       Group Policy 因无网络连接而延迟
```

```powershell
# 找出最近一次开机，各阶段的耗时
$boot = Get-WinEvent -FilterHashtable @{LogName='System'; Id=6005} -MaxEvents 1
$logon = Get-WinEvent -FilterHashtable @{LogName='Security'; Id=4624} -MaxEvents 5 |
         Where-Object { $_.Properties[8].Value -eq 2 -or $_.Properties[8].Value -eq 11 }
"Boot at: $($boot.TimeCreated)"

# 组策略各 GPO 的耗时（事件 5312 的解析）
Get-WinEvent -LogName 'Microsoft-Windows-GroupPolicy/Operational' -MaxEvents 200 |
    Where-Object { $_.Id -eq 5312 } |
    Select-Object TimeCreated, Message | Format-List
```

::: do 用 xperf 抓一次开机的完整时间线
```powershell
# 需要 Windows ADK 的 WPT（Windows Performance Toolkit）
xperf -on base+latency+winlogon
# 重启
xperf -d C:\boot.etl
xbootmgr -trace boot -traceFlags base+latency+winlogon -resultPath C:\boot
```
然后在 WPA 里看 `Services` / `Winlogon` / `Group Policy` 三个 provider。真正的慢启动现场，十次有八次能在这里一眼看出来是哪一段。
:::

### 7.5.3 一个真实的慢启动优化案例

```text
现象：财务部 60 台机器，开机到登录界面平均 4 分 20 秒
     其他部门平均 55 秒

排查：
  gpresult /h 导出，看 "Group Policy Infrastructure" 段
  → OU=Finance 链上 11 个 GPO，其中 4 个带 WMI 筛选
  → 其中一个 GPO 的 WMI 筛选是：
      SELECT * FROM Win32_Product WHERE Name LIKE "%Office%"
    （Win32_Product 每次查询都会触发 MSI 重新配置！单次 40~90 秒）

修复：
  换成 Win32_InstalledWin32Program 或直接读注册表
  → 开机时间从 4:20 降到 1:10
```

::: warn `Win32_Product` 是 WMI 筛选里的地雷
`SELECT * FROM Win32_Product WHERE ...` 会触发 **MSI 的一致性检查（consistency check）**，对每个已安装的 MSI 包重新校验一遍。在一台装了 Office 的机器上，这一个查询就可能吃掉一分钟以上，而且会在应用程序日志里留下大量 MSI 事件。

替代方案：
- `Win32_InstalledWin32Program`（Windows 8+）
- 直接查注册表 `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall`
- 或者干脆用安全筛选组代替 WMI 筛选
:::

## 7.6 排查工具：gpresult 的正确用法

### 7.6.1 三个视角

```powershell
# 视角一：本机的最终结果（用户 + 计算机）
gpresult /r

# 视角二：HTML 报告，包含每个 GPO 的获胜/失败明细
gpresult /h C:\gp.html /f

# 视角三：指定用户/计算机（在客户端上跑，可以查别人）
gpresult /r /user CORP\zhangsan /scope:user

# 视角四：RSOP（结果集策略），能看每条设置的最终值来源
gpresult /scope:computer /v
```

```text
gpresult /r 的输出结构（精简版）

COMPUTER SETTINGS
    CN=PC-001,OU=Finance,OU=Employees,DC=corp,DC=example,DC=com
    Last time Group Policy was applied: 2024/6/12 8:31:05
    Group Policy was applied from:      DC01.corp.example.com
    Group Policy slow link threshold:   500 kbps
    Applied Group Policy Objects
    -------------------------------
        Baseline-Security          ← 生效
        Finance-Applications
        Default Domain Policy       ← 生效

    The following GPOs were not applied because of filtering
    --------------------------------------------------------
        Legacy-Win7-Settings            Denied (Security)
        Test-Experimental               Denied (WMI Filter)
    The computer is a part of the following security groups
    ------------------------------------------------------
        Domain Computers
```

### 7.6.2 读 "Denied" 的原因

| gpresult 输出 | 真实原因 |
|---|---|
| `Denied (Security)` | 安全筛选 ACL 里没有 Apply |
| `Denied (WMI Filter)` | WMI 查询返回空 |
| `Denied (Not applicable)` | 该 GPO 的用户/计算机配置都是空，或者版本没变 |
| `Denied (Empty)` | GPO 本体是空的 |
| `Denied (Loopback)` | 回环处理模式排除了 |
| 完全没出现 | 链接不存在，或者在 Block 后面被挡了 |

::: tip 一句话记住
**`gpresult /r` 里"没出现"和"Denied"是两种病。** 没出现 = 链路/链接的问题；Denied = 过滤的问题。先分这一刀，再往下查。
:::

### 7.6.3 看不到的问题：GPO 版本比对了但内容没下载

如果 `gpresult` 显示 GPO 生效，但设置没变，往这几个方向查：

```powershell
# 1. 版本号对不对
Get-GPO -Name "Baseline-Security" | Select ComputerVersion, UserVersion
Get-Content "\\corp.example.com\SYSVOL\corp.example.com\Policies\{$((Get-GPO 'Baseline-Security').Id)}\GPT.INI"

# 2. 注册表策略文件在不在、时间戳对不对
Get-Item "\\corp.example.com\SYSVOL\corp.example.com\Policies\{$((Get-GPO 'Baseline-Security').Id)}\Machine\Registry.pol" |
    Select LastWriteTime, Length

# 3. 客户端本地缓存在哪
#    C:\ProgramData\Microsoft\Group Policy\History\<GUID>\<version>\
Get-ChildItem "C:\ProgramData\Microsoft\Group Policy\History" -Recurse | Select FullName

# 4. 强制重新下载（删本地缓存）
Remove-Item "C:\ProgramData\Microsoft\Group Policy\History\*" -Recurse -Force
gpupdate /force
```

::: warn `gpresult` 会骗人的两个场景
1. **首选项（GPP）**：`gpresult` 的 "Applied GPOs" 只反映管理模板的胜负。首选项的实际执行结果要开 **Group Policy Preferences 的跟踪日志**（GPO 里启用 `Computer Configuration → Policies → Administrative Templates → System → Group Policy → Logging and tracing → Turn on logging`），日志在 `%windir%\debug\UserMode\gppref.log`。
2. **登录后立刻跑 `gpresult`**：后台刷新可能还在跑，拿到的是一份中间态。
:::

## 7.7 组策略里的几个经典坑

### 7.7.1 密码策略只在域级生效

```text
🏆 最经典的误解：把密码策略链接到 OU 上，以为只对那个 OU 生效

事实：
  - "Password Policy" 这一项（长度、复杂度、有效期、历史）
    只认域根上链接的 Default Domain Policy
  - 你把它链接到 OU=Finance 上，OU 里的机器/用户依然按域级策略走
  - 想在 OU 级别用不同的密码策略 → 必须用
    "Fine-Grained Password Policy"（PSO，Password Settings Object）

例外：
  账户锁定策略（Account Lockout）和 Kerberos 策略
  在 Server 2008+ 的域功能级别下，也是域级唯一
```

```powershell
# 细粒度密码策略（PSO），可以按用户/组下发不同的密码规则
New-ADFineGrainedPasswordPolicy -Name "PSO-Admins" `
    -Precedence 10 `
    -MinPasswordLength 20 `
    -PasswordHistoryCount 24 `
    -LockoutThreshold 3 `
    -LockoutDuration "00:30:00" `
    -MaxPasswordAge "60.00:00:00" `
    -ComplexityEnabled $true

Add-ADFineGrainedPasswordPolicySubject -Identity "PSO-Admins" -Subjects "GG-Tier0-Admins"

# 验证某个用户最终用的是哪条策略
Get-ADUserResultantPasswordPolicy -Identity zhangsan
```

::: tip 一句话记住
**域级策略是"宪法"，OU 级只能管"行政"。** 密码、锁定、Kerberos 这三类属于宪法，改它们必须改域根，或者用 PSO 做例外。
:::

### 7.7.2 组策略的默认刷新和"改了没反应"

```text
场景：改了一条管理模板策略，`gpupdate /force` 显示成功，机器上还是旧值

排查顺序（按命中率排）：
  1. 看是不是"用户配置"改的，但你只刷了计算机 → gpupdate /target:user
  2. 看是不是被更高优先级的 GPO 覆盖 → gpresult /h 看"获胜 GPO"
  3. 看是不是 WMI 筛选/安全筛选 → gpresult 里的 Denied
  4. 看 SYSVOL 是否复制到位 → GPT.INI 版本号
  5. 看是不是首选项，需要看 gppref.log
  6. 看客户端 CSE 是否被禁 → 注册表
     HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\GPExtensions
```

### 7.7.3 软件安装 GPO 的三个陷阱

```text
陷阱一：用"已发布（Published）"装给用户，但用户没有安装权限
  → 控制面板里的"从网络安装程序"看不到
  → 因为软件安装需要"读取"共享 + 域用户默认有权限，但 NTFS 上可能没有

陷阱二：.msi 放在 DFS 命名空间里
  → 组策略软件安装不支持 \\corp\dfs\... 这类访问路径
  → 必须用直接的 UNC：\\fileserver01\apps$\...

陷阱三：升级安装时直接覆盖同一个 GPO
  → 已经装过的机器会重复安装/回滚
  → 正确做法：新建一个 GPO，链接时排在上面，配"升级"选项
```

### 7.7.4 组策略与"计算机名为中文"的坑

```text
现象：计算机名是中文（比如"财务-01"）的机器，组策略处理失败
原因：部分 CSE 在拼 UNC 路径时不转义非 ASCII，导致 SYSVOL 路径取不到
解决：AD 里的计算机名一律用纯 ASCII（字母+数字+连字符），
      中文描述写在 Description 字段
```

::: warn 这条不是都市传说
微软的命名建议里明确写了：计算机名、用户名、OU 名、组名**都建议纯 ASCII**。中文名在 AD 里能存（UTF-8），但在 SMB 路径、Kerberos SPN、证书主体名、命令行参数传递这几处都会出问题。要显示中文，用 `displayName` / `Description`。
:::

## 7.8 组策略的版本控制与变更管理

### 7.8.1 备份与还原

```powershell
# 备份整个域的 GPO
$bk = "D:\GPO-Backup\$(Get-Date -Format yyyyMMdd-HHmm)"
New-Item -ItemType Directory -Path $bk -Force | Out-Null
Backup-GPO -All -Path $bk -Comment "Before Q3 security baseline change"

# 备份单个
Backup-GPO -Name "Baseline-Security" -Path $bk

# 还原（会覆盖现有 GPO）
Restore-GPO -Name "Baseline-Security" -Path "$bk\{GUID}"

# 从备份导入成新 GPO（推荐，不动原来的）
Import-GPO -BackupGpoName "Baseline-Security" -Path $bk -TargetName "Baseline-Security-v2" -CreateIfNeeded

# 导出成 XML 便于 diff
Get-GPOReport -Name "Baseline-Security" -ReportType Xml -Path C:\gpo-before.xml
```

### 7.8.2 版本比对

```powershell
# 把两个 GPO 的 XML 报告转成可 diff 的扁平结构
function Get-GpoFlat($xmlPath) {
    [xml]$x = Get-Content $xmlPath
    $ns = @{g='http://www.microsoft.com/GroupPolicy/Settings'}
    $x.SelectNodes('//g:Policy', $ns) | ForEach-Object {
        [pscustomobject]@{
            Name  = $_.name
            State = $_.state
            Path  = $_.'#text'
        }
    }
}
$before = Get-GpoFlat C:\gpo-before.xml
$after  = Get-GpoFlat C:\gpo-after.xml
Compare-Object $before $after -Property Name, State | Format-Table
```

::: do 给组策略上 Git
GPO 的 XML 报告非常适合放进版本控制。做法：

```powershell
# 每晚导出全量 GPO 报告到 Git 仓库
$repo = "D:\gpo-repo"
Get-GPO -All | ForEach-Object {
    Get-GPOReport -Guid $_.Id -ReportType Xml -Path "$repo\$($_.DisplayName).xml"
}
cd $repo
git add -A
git commit -m "GPO snapshot $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
git push
```

这样"上周谁改了这条策略"就不是靠记忆，而是 `git log -p`。审计要证据的时候，这个仓库比事件日志管用。
:::

## 7.9 本章小结

五条要带走：

1. **GPO 是两半：AD 容器 + SYSVOL 文件**。`versionNumber` 和 `GPT.INI` 对不上，客户端就跳过下载。
2. **LSDOU，越深越优先，Link Order 数字小的赢**。Enforced 能穿透 Block，但 Enforced 对 Enforced 无效。
3. **管理模板是声明式，首选项是命令式**。后者按顺序执行动作，`gpresult` 的"获胜 GPO"对它不准。
4. **密码、锁定、Kerberos 策略只认域根**。OU 级要差异化只能上 PSO。
5. **慢启动先查 `Win32_Product` 和 WMI 筛选数量**。这一个查询能吃掉一分钟。

下一章进入文件服务：NTFS 权限与共享权限的叠加、访问枚举、配额、DFS 命名空间与复制。
