<!-- part: 六、高可用与恢复 -->
# 第 12 章　一次 2 小时 32 分的域控事故复盘

> 这一章是一份逐分钟的事故记录。事故本身不复杂——一台域控的 DNS 配置错了——但它的传播路径、误判过程、以及"为什么每次都觉得快好了、结果又坏了"，是所有 AD 事故都会重演的模式。把它逐分钟拆开，比读十条最佳实践有用。

## 12.1 环境与那一天

### 12.1.1 环境

```text
公司规模：1,800 人，总部 + 2 个分部

AD 环境
  林：corp.example.com（单林单域）
  站点：Shanghai（总部，1200 人）/ Beijing（500 人）/ Guangzhou（250 人）

  域控
    DC01   Shanghai   2008 R2   FSMO 全在这台   GC
    DC02   Shanghai   2016     GC
    DC03   Beijing    2016     GC
    DC04   Guangzhou  2016     GC（兼 RODC 角色，后升级为可写）

  服务
    DNS：AD 集成，四台域控都是 DNS
    DHCP：两台（DC01 上有一台，另一台在独立服务器）
    文件：FS01（Shanghai），FS02（Beijing）
    邮件：Exchange 2016（两台）
    办公：SharePoint + 一堆内部系统（大多走 AD 认证）
```

```text
变更背景
  前一天晚上做了一次"AD 加固"变更：
    - 关掉 SMB1
    - 关掉 NTLMv1
    - 域控的网卡 DNS 配置"统一"为主 DNS 指向 DC01，备用指向自己
    
  变更发起人：一位新来的系统工程师（在指导下完成）
  变更窗口：22:00 - 23:30
  变更验证：验证了"能登录"、"能打开共享"，然后结束
```

::: warn 那个"统一 DNS 配置"是这一天的种子
变更的初衷是"标准化"：所有域控的 DNS 都指向 DC01（第一台，被认为是"标准"），备用指向自己。

问题在于：
- **DC01 自己**的主 DNS 被改成了"DC01"（即指向自己），备用也是自己
- 其它域控的主 DNS 指向 DC01
- 于是整个域的 DNS 解析能力全部依赖 DC01

而 DC01 在第二天上午重启了一次（打补丁）。
:::

## 12.2 时间线

### 12.2.1 08:47 — 第一条报警

```text
08:47  监控告警：DC01 的 DNS 服务无响应（health check 失败）
       同时：Exchange 的"AD 连接"探针报错
       
08:48  值班工程师查看：DC01 正在重启（昨晚的补丁，延迟到今天生效）
       判断：等它起来就好
       
08:52  DC01 起来了。DNS 服务状态"正在运行"
       但监控还是报 DNS 查询失败
```

```text
08:53  值班工程师在 DC01 上手动测：
       nslookup corp.example.com 127.0.0.1
       → 超时
       
       nslookup corp.example.com 10.1.1.12   （DC02 的 IP）
       → 正常返回

       判断：DC01 的 DNS 服务有问题，但 DC02 是好的
       处理：先不管，"反正有 DC02"
```

::: warn 第一个误判
"有 DC02 兜底"这个判断在逻辑上是对的，但漏了一件事：**所有其它域控的主 DNS 都指向 DC01**。

DC02 作为 DNS 服务器是好的，但 DC02 自己要解析域名时，问的是 DC01。所以 DC02 的 DNS 服务能用（对外提供查询），但它自己是个"问不出去"的 DNS。

这个错误很隐蔽：从客户端角度看，DC02 响应正常；从 DC02 自己的角度看，它解析任何外部/内部名字都要超时。
:::

### 12.2.2 09:05 — 用户开始报故障

```text
09:05  服务台开始接到报障，第一批
       - "共享文件夹打不开，提示找不到网络路径"
       - "Outlook 一直提示输入密码"
       - "打印机连不上"

09:08  报障量上升到每小时 40 条（基线是 5 条）
       分布：总部 60%，北京 30%，广州 10%

09:10  二线介入。在总部一台机器上测：
       ping fs01 → 能通
       \\fs01\share → 打不开，报"找不到网络路径"

       判断：SMB 有问题？昨天刚关了 SMB1
       动作：开始回滚 SMB1 设置
```

::: warn 第二个误判：抓到了昨天变更的"尾巴"
事故发生时，人的第一反应是"最近改了什么"。而昨晚确实改了三件事。于是排查方向被锁死在"昨天的变更"上。

**"找不到网络路径"（错误码 0x80070035）的常见原因**，除了 SMB 协议问题，还有一个频率更高但更容易被忽略的：**DNS 解析不到目标主机的 IP**。

`\\fs01\share` 的第一步是解析 `fs01`。如果 DNS 挂了，这一步就失败，报的就是"找不到网络路径"。

那个时刻如果多跑一条 `nslookup fs01`，这个问题 30 秒就能定位。
:::

### 12.2.3 09:22 — 回滚无效

```text
09:22  SMB1 回滚完成（重新启用），测试机重启
       结果：还是打不开

09:26  换思路：在报障的机器上抓包
       看到 DNS 查询 10.1.1.11（DC01）→ 超时 → 重试 → 超时
       然后客户端去问 10.1.1.12（DC02）→ 正常返回

       但客户端"先问 DC01"这件事本身，让每次解析都多花 2 秒
       （DNS 超时默认 1 秒 × 2 次重试）

09:30  结论：DNS 有问题。但不是"DC02 好的就能兜底"，
       而是"客户端都在等 DC01 超时"
```

```text
09:31  在 DC01 上进一步查：
       Get-DnsServerZone  （Server 2012+ 的 cmdlet）
       → 报错："找不到指定的区域"
       
       Get-DnsServerZone 在 DC02 上跑
       → 正常，返回 corp.example.com / _msdcs.corp.example.com 等

       判断：DC01 的 DNS 区域丢失或被删了
```

::: warn 第三个误判：以为区域丢了
`Get-DnsServerZone` 在 DC01 上报错，很自然会以为是"区域被删了"。但实际原因是**DC01 的 DNS 服务无法从 AD 加载区域**——因为 AD 集成区域的加载需要**先解析 DC01 自己的名字**，而 DC01 的 DNS 指向自己、DNS 服务又没起来。

这是一个循环依赖：DNS 服务要起来 → 需要读 AD 集成区域 → 读区域需要先连 AD → 连 AD 需要 DNS 解析 → DNS 服务没起来。

**这个循环依赖在 AD 环境的域控上永久存在。** 打破它的唯一方法是：**每台域控必须有一台"不是自己"的 DNS 服务器作为主 DNS**。
:::

### 12.2.4 09:48 — 找到根因

```text
09:48  在 DC01 上查事件日志（DNS Server 日志）
       事件 4015 / 4013：
         "DNS 服务器无法加载区域 corp.example.com"
         "等待 Active Directory 时超时"
       
       事件 5774 / 5781（Netlogon）：
         "动态注册的 DNS 记录注册失败"

09:52  查 DC01 的网卡配置：
       Get-DnsClientServerAddress -InterfaceAlias "Ethernet0"
       → ServerAddresses: {10.1.1.11, 10.1.1.11}   ← 都是自己！
       
       确认：DC01 的主 DNS 和备用 DNS 都是自己
       
09:55  查其它三台：
       DC02: {10.1.1.11, 10.1.1.12}   ← 主 DNS 是 DC01，备用是自己
       DC03: {10.1.1.11, 10.1.1.13}
       DC04: {10.1.1.11, 10.1.1.14}
       
       全环境的主 DNS 都指向 DC01，而 DC01 指向自己
       → DC01 重启后无法自举
       → 所有 DC 都问 DC01，DC01 答不出来
```

### 12.2.5 10:02 — 修复动作

```text
10:02  在 DC01 上改 DNS 配置：
       主 DNS：10.1.1.12（DC02）
       备用 DNS：10.1.1.11（自己）
       
       重启 DNS 服务
       Restart-Service DNS
       
10:04  DC01 的 DNS 服务起来了
       nslookup corp.example.com 127.0.0.1 → 正常
       
10:06  nslookup fs01 → 正常
       → 说明区域加载成功
```

```text
10:08  但！客户端还是报错。
       在报障机器上测：\\fs01\share 还是打不开
       
       抓包：客户端问 DC01（10.1.1.11），DC01 正常回答。
             但客户端拿到的答案是"旧的"或者"错的"？
       
10:10  检查：DC02 / DC03 / DC04 的 DNS 区域状态
       Get-DnsServerZone -ComputerName DC02
       → corp.example.com 存在，但是 "Paused"（暂停）
       
       原因：区域加载失败时，DNS 服务会把区域标记为暂停，
             即使 DNS 服务恢复了，区域还是暂停状态
```

::: tip 一句话记住
**DNS 服务恢复 ≠ 区域恢复。** AD 集成区域在加载失败后会被标记为 "Paused"，需要显式 `Resume-DnsServerZone` 或者重启服务让它重试。
:::

### 12.2.6 10:15 — 恢复区域

```powershell
# 在每台 DC 上检查并恢复
foreach ($dc in 'DC01','DC02','DC03','DC04') {
    $zones = Get-DnsServerZone -ComputerName $dc -ErrorAction SilentlyContinue
    foreach ($z in $zones) {
        if ($z.IsPaused) {
            "RESUME: $dc / $($z.ZoneName)"
            Resume-DnsServerZone -Name $z.ZoneName -ComputerName $dc
        }
    }
}

# 强制重新注册所有 DC 的 DNS 记录
foreach ($dc in 'DC01','DC02','DC03','DC04') {
    Register-DnsServerResourceRecord -ComputerName $dc -ZoneName "corp.example.com" -Force
    # 或者用 netlogon
    Invoke-Command -ComputerName $dc -ScriptBlock { Restart-Service Netlogon -Force }
}
```

```text
10:18  区域全部恢复，DC 记录重新注册
       
10:20  在测试机上：
       ipconfig /flushdns
       nslookup fs01 → 正常
       \\fs01\share → 打开了！
       
10:22  但仍有零星报障。查：
       - 有些机器还是打不开 → 本地 DNS 缓存是错的（TTL 内的负缓存）
       - 有些机器 Outlook 还是提示密码 → 需要重启 Outlook
       - 有些机器打印机连不上 → 打印后台需重启
```

### 12.2.7 10:30-11:19 — 清理期

```text
10:30  发全员通知：问题已找到并修复，请刷新 DNS 缓存
       附操作指引：
         ipconfig /flushdns
         ipconfig /registerdns
         重启 Outlook / 重新登录

10:45  报障量下降到每小时 15 条
       剩下的主要是：
       - 用户不知道怎么刷 DNS 缓存
       - 部分应用缓存了 AD 连接（SharePoint、内部系统）
       - 三台应用服务器的 Kerberos 票据失效，需要重启服务

11:05  最后一批：广州办公室的一台本地交换机
       的 DNS 配置（指向 DC01）没有更新，导致该网段
       的客户端解析异常
       
11:19  报障归零
       总时长：08:47 → 11:19 = 2 小时 32 分
```

## 12.3 事故的五个层次

### 12.3.1 直接原因

```text
DC01 的 DNS 指向自己，导致重启后无法自举 AD 集成区域
```

### 12.3.2 设计与配置缺陷

```text
① 单点：所有域控的主 DNS 都指向 DC01
   → DC01 出问题，整个域的解析能力下降
   → 正确设计：DC 之间互为 DNS（环形），或者至少主 DNS 不指向 DC01

② 域控 DNS 指向自己
   → 这是一个已知的"必须避免"的配置
   → 微软文档明确写了"不要把自己作为唯一的 DNS"

③ 没有 DNS 的健康监控
   → 有"DNS 服务在跑"的监控，但没有"DNS 能解析关键记录"的监控
```

### 12.3.3 变更管理缺陷

```text
① "统一 DNS 配置"这个变更没有经过设计评审
   → 它看起来是"标准化"，实际上是"制造单点"

② 变更后的验证不充分
   → 验证了"能登录、能打开共享"，但没验证"重启后能否自举"
   → 域控类的变更，验证项必须包含"重启一次"

③ 变更没有回滚文档
   → 出事时不知道"昨晚改了哪些"，只能靠人回忆
```

### 12.3.4 故障响应缺陷

```text
① 第一反应是"最近改了什么"，而不是"现在有什么在失败"
   → 正确的第一条命令是 nslookup / Test-NetConnection，不是回滚

② 误判"有 DC02 兜底"
   → 没有验证"兜底"是否真的有效

③ 恢复 DNS 服务后没有检查区域状态
   → 多做一步 Get-DnsServerZone，能省 10 分钟
```

### 12.3.5 沟通与恢复体验缺陷

```text
① 没有对用户的通知模板
   → 10:30 才发通知，之前 1 小时 43 分用户完全不知道发生了什么

② 让用户自己刷 DNS 缓存
   → 应该用 GPO/脚本批量刷，或者干脆教服务台做

③ 应用层的"最后一公里"没有预案
   → Outlook、SharePoint、打印机，各自有自己的缓存
   → 恢复 AD 之后，这些还要各自恢复
```

## 12.4 事故之后做的七件事

```text
1. 域控 DNS 配置标准化（并写进基线）
   规则：
     - 每台 DC 的主 DNS 指向"另一台 DC"
     - 备用 DNS 指向自己
     - 严禁"主备都指向自己"
     - 严禁"所有 DC 都指向同一台"

   实际配置（4 台 DC）：
     DC01: 主 DC02  备 自己
     DC02: 主 DC03  备 自己
     DC03: 主 DC04  备 自己
     DC04: 主 DC01  备 自己
   → 环形，任何一台挂掉，其它都能自举
```

```text
2. 加三条 DNS 监控（不只是"服务是否在跑"）
   a) 每台 DC 上：nslookup corp.example.com 127.0.0.1 是否成功
   b) 每台 DC 上：Get-DnsServerZone 里所有区域 IsPaused = false
   c) 从每个站点：解析 _ldap._tcp.dc._msdcs.corp.example.com 是否成功
      （这条 SRV 记录的解析成功 = 客户端能定位 DC 的前提）
```

```powershell
# 监控脚本（可挂到 Zabbix/Prometheus 的 check 里）
$fails = @()
foreach ($dc in (Get-ADDomainController -Filter *).Name) {
    # ① 自解析
    $r = Resolve-DnsName "corp.example.com" -Server $dc -ErrorAction SilentlyContinue
    if (-not $r) { $fails += "$dc 自解析失败" }

    # ② 区域暂停
    $z = Get-DnsServerZone -ComputerName $dc -ErrorAction SilentlyContinue |
         Where-Object IsPaused
    if ($z) { $fails += "$dc 区域暂停: $($z.ZoneName -join ',')" }

    # ③ SRV 记录
    $srv = Resolve-DnsName "_ldap._tcp.dc._msdcs.corp.example.com" -Type SRV `
           -Server $dc -ErrorAction SilentlyContinue
    if (-not $srv) { $fails += "$dc SRV 解析失败" }
}
if ($fails) { $fails | ForEach-Object { "CRITICAL: $_" }; exit 2 }
"OK: all DC DNS healthy"
```

```text
3. 变更验证清单（域控类变更必须包含）
   ☐ 重启一台 DC，确认它能起来
   ☐ 重启后，从客户端能正常解析、登录、访问共享
   ☐ 复制正常（repadmin /replsummary）
   ☐ 至少等 30 分钟，确认后台没有异常事件

4. 断网演练（每季度）
   在维护窗口，模拟"DC01 关机 30 分钟"，验证：
   - 客户端能否用其它 DC 登录（观察耗时）
   - 共享能否访问
   - Outlook 是否正常
   → 这类演练会暴露所有"看起来有冗余、实际没有"的地方

5. 用户通知机制
   一个预置的通知模板 + 一个能群发的方式（邮件 + IM + 大屏）
   事故开始 15 分钟内必须发出第一条

6. 服务台的"一级处置脚本"
   给服务台一个一键脚本：
     ipconfig /flushdns
     ipconfig /registerdns
     gpupdate /force
     klist purge
   → 大部分"恢复后的残留问题"这一条就够了

7. 把这次事故写成一页纸，贴进变更流程文档
   → 每次有人要改"域控的 DNS"，都会被这一页拦住
```

## 12.5 从这次事故里能抽出的通用模式

```text
模式一：单点常常伪装成"标准化"
   "所有机器统一指向 X" 听起来专业，实际上是制造单点。
   判断方法：问一句"X 挂了会怎样"，如果答案是"全都不能用"，它就是单点。

模式二：自举依赖是最容易被忽略的故障源
   域控要 DNS，DNS 要域控的 AD，AD 要域控的 DNS……
   凡是有循环依赖的组件，必须有"从外部打破"的入口。
   域控的入口是"指向另一台 DC"，DNS 的入口是"转发器指向上级"。

模式三：服务状态 ≠ 服务可用
   DNS 服务"正在运行"不代表区域加载成功。
   GC 服务"正在运行"不代表能应答。
   AD DS"正在运行"不代表能复制。
   → 监控要测"业务结果"，不是"进程在不在"。

模式四：恢复有"最后一公里"
   核心服务恢复后，每个应用都有自己的缓存、连接池、票据。
   → 恢复清单要包含"每个应用的重新初始化动作"

模式五：事故时长 = 定位时间 + 修复时间 + 传播时间
   这次：
     定位 75 分钟（08:47 - 10:02）
     修复 16 分钟（10:02 - 10:18）
     传播 61 分钟（10:18 - 11:19）
   修复只占 10%，另外 90% 花在"想明白"和"传播到最后一台机器"上。
   → 投入应该按这个比例分配，而不是只盯着"修复要快"
```

::: tip 一句话记住
**事故里最贵的不是修复动作，是"搞清到底发生了什么"。** 所以对 AD 这类基础服务，值得提前把"怎么看"练熟——`nltest`、`repadmin`、`dcdiag`、`nslookup` 这四条命令，要比任何修复步骤都熟。
:::

## 12.6 本章小结

四条要带走：

1. **域控的 DNS 主备都不能指向自己。** 域控之间环形成环，任何一台挂掉其余都能自举。
2. **DNS 服务恢复 ≠ 区域恢复。** AD 集成区域加载失败会变 Paused，要显式 `Resume-DnsServerZone`。
3. **"统一配置"常常是单点制造机。** 问一句"它挂了会怎样"就能识别。
4. **事故时长 90% 在定位和传播，不在修复。** 投资应该按这个比例分配。

第六部分（高可用与恢复）到此结束。下一部分是收尾：速查表，以及从零搭一套最小可用 AD 环境的完整实验。
