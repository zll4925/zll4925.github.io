<!-- part: 五、安全与信任 -->
# 第 9 章　证书服务与 PKI：模板、自动注册、LDAPS 与吊销

> 一旦你开始做 LDAPS、802.1X、RADIUS、IPsec、S/MIME、BitLocker 网络解锁，就必须有一套自己的 CA。而一套做错的 CA，会在三五年后变成"所有证书同时过期"的集体事故。这一章从"为什么需要内部 PKI"讲到模板、自动注册、吊销，以及最容易出错的那几个点。

## 9.1 为什么需要内部 CA

### 9.1.1 公网证书解决不了的问题

```text
公网 CA（DigiCert / Let's Encrypt）能做什么
  ✅ 给公网可解析的域名签证书（www.example.com）
  ✅ 浏览器信任（因为根证书预置在系统里）

公网 CA 做不了什么
  ❌ 给内网主机名签证书（dc01.corp.local）
     → 从 2015 起所有公网 CA 都不允许签 internal name
  ❌ 给内部服务签证书，而且数量大（每台服务器、每个用户）
     → 成本不可接受
  ❌ 给设备签证书（802.1X 的机器证书、VPN 的客户端证书）
     → 需要"自动注册"能力，公网 CA 给不了
  ❌ 自定有效期（内部服务常用 5 年，公网 CA 最长 398 天）
  ❌ 定制扩展（比如给证书加"部门"字段做授权判定）
```

::: tip 一句话记住
**公网 CA 解决"外部信任"，内部 CA 解决"内部规模化签发 + 自动注册"。** 两者不冲突，各管一段。
:::

### 9.1.2 一套 CA 的完整层次

```text
                          根 CA（离线）
                     RootCA.corp.example.com
                     有效期 20 年，关机锁在保险柜
                            │
                    签发（一次，只签下级的证书）
                            │
              ┌─────────────┴─────────────┐
              │                           │
    企业从属 CA（Issuing CA）      企业从属 CA（备）
      Issuing-CA01                  Issuing-CA02
      有效期 10 年                  有效期 10 年
              │                           │
              ├── 服务器证书（IIS, LDAPS, RDP）
              ├── 计算机证书（802.1X, IPsec）
              ├── 用户证书（S/MIME, VPN, 智能卡）
              └── 代码签名证书

  根 CA 的作用只有一个：把自己签发的从属 CA 的证书公示出去
  （通过 AD 的 NTAuthCertificates 和 Certificate Trust List）
```

```text
为什么根 CA 要离线
  - 根私钥一旦泄露，攻击者可以签发任意证书，冒充任何内部服务
  - 离线 = 断电、断网、锁进保险柜
  - 只在两种情况下开机：
      ① 签发新的从属 CA
      ② 续订从属 CA

  现实里很多公司的根 CA 一直开着，理由通常是"方便"
  这不是方便，这是把整个 PKI 的信任根挂在一个可远程访问的机器上
```

::: warn 独立根 vs 企业根
- **独立根 CA（Standalone Root）**：不加入域，不依赖 AD，必须手工申请证书。✅ 根 CA 应该用这个。
- **企业根 CA（Enterprise Root）**：加入域，依赖 AD，自动注册。❌ 不要用企业根——根私钥暴露在域内任何有权限的机器上。

正确的做法是"独立根 + 企业从属"，但很多中小企业为了省事直接装企业根。这不是不能用，是"根私钥的安全边界等于整个域的安全边界"。
:::

## 9.2 部署：五步搭一套可用的 PKI

### 9.2.1 装 AD CS

```powershell
# ── 第一步：装角色（从属 CA 上）────────────────────────
Install-WindowsFeature -Name AD-Certificate -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Cert-Authority -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Web-Enrollment -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Online-Cert -IncludeManagementTools
Install-WindowsFeature -Name ADCS-Enterprise-PKI-Online -IncludeManagementTools

# 推荐同时装 NDES（用于网络设备/非域设备的证书注册）
Install-WindowsFeature -Name ADCS-Device-Enrollment -IncludeManagementTools
```

```powershell
# ── 第二步：配企业从属 CA ─────────────────────────────
Install-AdcsCertificationAuthority `
    -CAType EnterpriseSubordinateCA `
    -CryptoProviderName "RSA#Microsoft Software Key Storage Provider" `
    -KeyLength 4096 `
    -HashAlgorithmName SHA256 `
    -ValidityPeriod Years -ValidityPeriodUnits 10 `
    -CACommonName "Corp-Issuing-CA01" `
    -CADistinguishedNameSuffix "CN=Corp-Issuing-CA01,CN=Certification Authorities,CN=Public Key Services,CN=Services,CN=Configuration,DC=corp,DC=example,DC=com" `
    -Force

# 这一步只生成了一个"证书申请文件"，在
#   C:\Corp-Issuing-CA01.corp-Issuing-CA01.req
```

```text
┌──────────────────────────────────────────────────────────────┐
│  第三步：把 .req 拿到根 CA 上签发（根 CA 开机那一刻）           │
└──────────────────────────────────────────────────────────────┘

  在根 CA 上：
    certsrv.msc → 右键 → 所有任务 → 提交一个新的请求
    选中 .req 文件 → 选择"从属证书颁发机构"模板 → 提交
    → 颁发 → 导出为 Base64 编码的 .cer

  回到从属 CA：
    Install-AdcsCertificationAuthority -CAType EnterpriseSubordinateCA `
        -Credential (Get-Credential) `
        -ParentCA "Corp-Root-CA\Corp-Root-CA" `
        -ParentCAMachine "ROOTCA01.corp.example.com" `
        -RequestFile "C:\Corp-Issuing-CA01.corp-Issuing-CA01.req" `
        -Force
    或者直接用 GUI：certreq -submit / 导入 .cer
```

```powershell
# ── 第四步：把根证书和从属 CA 证书发布到 AD ──────────
# 这步做完，域内所有机器自动信任你的 CA
certutil -dspublish -f RootCA.cer RootCA
certutil -dspublish -f IssuingCA.cer SubCA
certutil -dspublish -f IssuingCA.cer NTAuthCA

# 验证
certutil -viewstore -enterprise Root
certutil -viewstore -enterprise CA
certutil -viewstore -enterprise NTAuth

# ── 第五步：配 CRL 发布点 ────────────────────────────
# 默认是 file:/// 和 http://，需要能通过 HTTP 访问
# 配 IIS 虚拟目录指向 C:\Windows\System32\CertSrv\CertEnroll
```

::: warn 第四步的 `NTAuthCA` 是智能卡/证书登录的关键
只发了 `RootCA` 和 `SubCA`，域内机器会"信任"你的 CA（不会报证书链错误），但**不能用证书登录/做智能卡认证**——因为 `NTAuthCertificates` 里没有你的 CA。

要支持"用证书登录 Windows"，必须：
```cmd
certutil -dspublish -f IssuingCA.cer NTAuthCA
```
这条命令把 CA 加到 AD 的 `CN=NTAuthCertificates,CN=Public Key Services,...` 里。忘这一步的现象是：证书申请成功了、安装到个人存储了，登录时提示"没有可用于登录的证书"。
:::

### 9.2.2 CRL 与 CDP/AIA

```text
客户端验证一张证书时会做这些事

  ① 建链：从服务器证书 → 中间 CA → 根 CA
       → AIA（Authority Information Access）扩展里写着"上级证书去哪下载"
  ② 查吊销：这张证书还在不在有效期内、有没有被吊销
       → CDP（CRL Distribution Point）扩展里写着"CRL 去哪下载"

  两者默认都是 HTTP 的 URL
  → 如果 HTTP 服务挂了，客户端会一直等到超时
  → 然后"软失败"（缓存里没有 CRL 就用旧缓存，或者干脆放过）
  → 表现为"证书明明吊销了还能用"
```

```powershell
# 看当前 CA 的 CDP 配置
certutil -getreg CA\CRLPublicationURLs
certutil -getreg CA\CACertPublicationURLs

# 配 CDP（三条都要，1=本地文件，2=HTTP，2=LDAP 可选）
certutil -setreg CA\CRLPublicationURLs `
  "1:%WINDIR%\System32\CertSrv\CertEnroll\%%3%%8%%9.crl\n" `
  "2:http://pki.corp.example.com/CertEnroll/%%3%%8%%9.crl\n" `
  "2:ldap:///CN=%%7%%8,CN=%%9,CN=CDP,CN=Public Key Services,CN=Services,%%6%%10"

# 配 AIA
certutil -setreg CA\CACertPublicationURLs `
  "1:%WINDIR%\System32\CertSrv\CertEnroll\%%1_%%3%%4.crt\n" `
  "2:http://pki.corp.example.com/CertEnroll/%%1_%%3%%4.crt\n" `
  "2:ldap:///CN=%%7,CN=AIA,CN=Public Key Services,CN=Services,%%6%%10"

# 重启服务并重新发布
net stop certsvc && net start certsvc
certutil -CRL
```

```text
CDP 里的变量含义（记住最常用的三段）

  %%3  = CA 名称（不含空格）
  %%4  = CA 名称（含空格已处理）
  %%6  = 域的 DN（DC=corp,DC=example,DC=com）
  %%7  = CA 的 CN
  %%8  = CRL 名称（如 Corp-Issuing-CA01.crl）
  %%9  = CRL 的序号
  %%10 = 配置分区的 DN
```

::: warn CRL 的"有效窗口"是你必须监控的东西
CRL 有有效期（默认 1 周，可配）。**CRL 过期之后，所有依赖吊销检查的服务都会失败**——包括 LDAPS、802.1X、VPN、智能卡登录。

表现：一切正常，一直到某个周一的早上，所有人同时登不进 VPN。原因是一周前 CA 的 CRL 过期了。

两条预防：
1. **配一个 CRL 到期监控**（下面有脚本）
2. **在 CA 的 `CRLPeriod` 之外，额外配 `CRLDeltaPeriod`（增量 CRL）**，让"刷新"变成每小时级
:::

```powershell
# CRL 过期监控（放进监控系统，最差也要每天跑一次）
$ca = "Corp-Issuing-CA01"
$crl = certutil -CAInfo | Select-String "CRL" 
$next = (certutil -CRL 2>$null) # 这会重新发布，慎用

# 更稳妥：直接读注册表里的 NextCRLPublish
$next = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\CertSvc\Configuration\$ca").NextCRLPublish
$days = ($next - (Get-Date)).TotalDays
if ($days -lt 2) {
    Write-EventLog -LogName Application -Source "PKI-Monitor" -EntryType Error -EventId 9001 `
        -Message "CRL for $ca expires in $([math]::Round($days,1)) days"
}
```

## 9.3 证书模板

### 9.3.1 模板是"产品目录"

```text
模板（Certificate Template）= 一张证书的"规格书"
  - 谁能申请（权限）
  - 必须提供什么信息（主体名来源、SAN）
  - 用途是什么（密钥用法、扩展密钥用法）
  - 有效期多长
  - 是否需要审批
  - 是否允许导出私钥

AD 里存的是"模板定义"（在配置分区的 Certificate Templates 容器）
CA 里存的是"已发布的模板"（只有发布了才可申请）
```

```powershell
# 列出所有模板及状态
certutil -Template

# 列出 CA 上已发布的模板
certutil -CATemplates

# 发布一个模板
certutil -SetCATemplates +WebServerCustom

# 取消发布
certutil -SetCATemplates -WebServerCustom
```

### 9.3.2 三个必须改的默认模板

```text
① Web Server（服务器证书，用于 IIS / LDAPS / RDP）
   默认问题：有效期 2 年，主体名要手工填，不支持 SAN 自动
   改进：复制一份 → "Corp-WebServer"
        - Subject Name: 从 AD 信息构建（DNS name）
        - SAN: 包含 DNS name
        - 有效期：1 年（配合自动续订）
        - 密钥用法：Digital Signature, Key Encipherment
        - 扩展密钥用法：Server Authentication
        - 请求处理：允许导出私钥（否则换服务器无法迁移）
        - 颁发要求：无需 CA 经理批准（要自动注册）

② Workstation Authentication（计算机证书，用于 802.1X / IPsec）
   默认问题：有效期 1 年，但自动注册的"续订"默认是"用旧密钥"
   改进：复制一份 → "Corp-Workstation"
        - Subject Name: 从 AD 信息构建
        - 有效期：1 年
        - 允许在续订时使用新密钥

③ User（用户证书，用于 S/MIME / VPN / 智能卡）
   默认问题：有效期 1 年，主体名要手工选
   改进：复制一份 → "Corp-User"
        - Subject Name: 从 AD 信息构建（Common name + Email）
        - 允许导出私钥（如果要做邮件签名备份）
        - 如果用于智能卡：不允许导出
```

::: warn "允许导出私钥"是一个安全决策，不是一个技术开关
- **服务器证书**：必须允许导出，否则服务器硬盘挂了就无法把证书迁到新机器，只能重签（而重签意味着所有客户端要重新信任/重新 pin）
- **用户签名证书**：禁用导出更安全，但用户换电脑就要重签，而且旧邮件解不开
- **智能卡证书**：绝对禁止导出（导出了智能卡就没用了）

这个决策要写进文档，不要靠"当年谁配的"。
:::

### 9.3.3 权限：谁能申请

```text
模板的 ACL 决定谁能申请

  读取（Read）                  ← 必须有，否则看不到模板
  注册（Enroll）                ← 能申请
  自动注册（Autoenroll）        ← 能被组策略自动注册
  写入（Write）                 ← 能改模板（只有管理员）

  最佳实践：
    - 只给"需要的人"Enroll
    - 不要给 Domain Users 全体的 Enroll（除用户证书）
    - 不要给 Authenticated Users 的 Write
```

```powershell
# 复制并改模板（PowerShell 不能直接建模板，要 GUI 或 COM）
# GUI：certsrv.msc → 证书模板 → 右键 → 管理 → 复制模板

# 查模板权限
$tpl = Get-ADObject -SearchBase "CN=Certificate Templates,CN=Public Key Services,CN=Services,$((Get-ADRootDSE).configurationNamingContext)" `
    -Filter { name -eq "Corp-WebServer" }
(Get-Acl "AD:\$($tpl.DistinguishedName)").Access | Select IdentityReference, ActiveDirectoryRights
```

::: do 用 certtmpl.msc 复制的正确姿势
很多人直接右键默认模板 → "复制模板"。这是对的，但漏了一步：**复制出来的模板必须先"发布"到 CA 才能申请**。

顺序：
1. `certtmpl.msc` → 复制模板 → 改名（**不要带空格**）
2. 改属性（主体名、有效期、密钥用法、权限）
3. CA 上 `certsrv.msc` → 证书模板 → 右键 → 新建 → 证书模板 → 选刚建的
4. 验证：`certutil -CATemplates` 里能看到
:::

## 9.4 自动注册

### 9.4.1 三处配置，缺一不可

```text
自动注册的完整链路

  ① 模板权限：对目标主体有 "Autoenroll"
  ② CA 上发布了该模板
  ③ 组策略：Computer Configuration → Policies → Windows Settings
             → Security Settings → Public Key Policies
             → Certificate Services Client - Auto-Enrollment
             配置为 Enabled，勾选：
               ☑ Renew expired certificates, update pending
                 certificates, and remove revoked certificates
               ☑ Update certificates that use certificate templates
  ④ （用户证书）同样的策略在 User Configuration 下也要配
```

```powershell
# 用 GPO 配自动注册（比手工点快）
$gpo = Get-GPO -Name "PKI-AutoEnrollment"
$gpo | New-GPLink -Target "OU=Workstations,DC=corp,DC=example,DC=com"

# 通过注册表策略下发（更可控）
# HKLM\SOFTWARE\Policies\Microsoft\Cryptography\AutoEnrollment
#   AEPolicy = 7  (0x1=续订, 0x2=更新模板, 0x4=删除吊销的)
```

::: warn 自动注册失败时是"静默"的
客户端在后台每 8 小时尝试一次，失败只写事件（Application 日志，`CertificateServicesClient` 源）。没人看事件，就表现为"有些机器有证书，有些没有，说不清为什么"。

必查的两条命令：
```powershell
certutil -pulse                 # 立即触发一次自动注册
Get-WinEvent -LogName Application -MaxEvents 200 |
    Where-Object { $_.ProviderName -match 'CertificateServicesClient' } |
    Select TimeCreated, Id, Message | Format-List
```
:::

### 9.4.2 证书的续订：不要等到过期

```text
续订窗口
  默认在"有效期过了 80%"时开始自动续订
  一张 1 年期的证书，在第 292 天开始续

  这意味着：
  - 如果自动注册没开，证书会在第 365 天过期
  - 有 73 天的窗口可以补救
  - 但没人监控的话，这 73 天白给

  续订的两个坑：
  ① 续订用旧密钥 vs 新密钥
     - 用旧密钥：兼容性好（老的信任关系不用重建）
     - 用新密钥：更安全（密钥轮换）
     - 服务器证书建议新密钥；智能卡必须新密钥
  ② 续订后旧证书不会自动删
     - 个人存储里会堆一堆过期证书
     - 有些应用会"选中第一个证书"，然后选到过期的
```

```powershell
# 找出即将过期的本地计算机证书
$limit = (Get-Date).AddDays(45)
Get-ChildItem Cert:\LocalMachine\My |
    Where-Object { $_.NotAfter -lt $limit } |
    Select Subject, NotAfter, Thumbprint, @{n='Days';e={[int]($_.NotAfter - (Get-Date)).TotalDays}} |
    Sort-Object Days

# 全环境扫描（通过 WSUS/Invoke-Command 或批量）
Invoke-Command -ComputerName (Get-ADComputer -Filter * -SearchBase "OU=Servers,DC=corp,DC=example,DC=com").Name `
    -ScriptBlock {
        Get-ChildItem Cert:\LocalMachine\My |
            Where-Object { $_.NotAfter -lt (Get-Date).AddDays(60) } |
            Select Subject, NotAfter, Thumbprint
    } -ErrorAction SilentlyContinue
```

```text
建议的监控阈值

  90 天前   → 信息级，记一条
  45 天前   → 警告，发邮件
  21 天前   → 严重，打电话
  7 天前    → 事故，走应急流程

  为什么这么早：续订需要时间，如果自动注册坏了，你得有时间修
```

## 9.5 LDAPS：AD 的加密通道

### 9.5.1 为什么必须配 LDAPS

```text
LDAP（389）是明文
  → 密码在网络上裸奔（simple bind）
  → 用户列表、组结构、属性全都能被抓包看到

三个场景强制要求 LDAPS
  ① 应用改密码：AD 只允许通过 636 或 3269 做 unicodePwd 写入
  ② Azure AD Connect / 大部分第三方系统对接
  ③ 安全基线（等保、ISO 27001）明确要求

  636  = LDAPS（域控）
  3269 = Global Catalog over SSL
```

### 9.5.2 给域控发证书

```text
域控的 LDAPS 证书要求

  ✓ 主体名或 SAN 里包含：
       - 域控的 FQDN（dc01.corp.example.com）
       - 域控的短名（dc01）—— 某些老客户端只认这个
       - 域的 FQDN（corp.example.com）—— LDAPS 客户端常连这个
  ✓ 扩展密钥用途：Server Authentication（1.3.6.1.5.5.7.3.1）
  ✓ 密钥用法：Digital Signature, Key Encipherment
  ✓ 证书必须由"域内信任的 CA"签发
  ✓ 私钥必须可访问（NETWORK SERVICE 有读权限）
  ✓ 证书不能过期（废话，但这是 LDAPS 挂掉的第一原因）

  流程：
  1. 在域控上 certlm.msc → 个人 → 申请证书 → 选 Corp-WebServer 模板
  2. 或走自动注册（推荐）
  3. 重启 NTDS 服务（或等它自己捡起）
```

```powershell
# 验证某台域控的 LDAPS 是否可用
$dc = "dc01.corp.example.com"
$tcp = New-Object System.Net.Sockets.TcpClient
$tcp.Connect($dc, 636)
if ($tcp.Connected) { "TCP 636 OK" } else { "TCP 636 FAIL" }
$tcp.Close()

# 用 LDAP 库验证 TLS 握手 + 根 DSE
$entry = New-Object System.DirectoryServices.DirectoryEntry(
    "LDAP://$dc:636/RootDSE", $null, $null,
    [System.DirectoryServices.AuthenticationTypes]::Secure)
$entry.Properties["dnsHostName"]

# 用 ldp.exe 或 ldifde 也能测
ldp.exe → Connection → Connect → Port 636 → 勾选 SSL/TLS
```

::: warn LDAPS 挂掉的五个原因（按频率）
1. **证书过期**——最常见，占一半以上
2. **证书的 SAN 里没有客户端连的那个名字**（客户端连 `corp.example.com`，证书里只有 `dc01.corp.example.com`）
3. 证书不是由"域信任的 CA"签发（自签的、或者根证书没 `certutil -dspublish`）
4. 私钥权限不对（`NETWORK SERVICE` 没有读权限，NTDS 拿不到私钥）
5. 客户端不信任根 CA（客户端不在域内、或者用了自己的信任库如 Java 的 cacerts）

第 5 条特别隐蔽：**Linux/Java 应用连 LDAPS 失败，而 Windows 客户端正常**——因为 Java 用自己的 `cacerts`，不读 Windows 证书存储。要么把根证书导入 Java 的 truststore，要么用 `-Dcom.sun.jndi.ldap.object.disableEndpointIdentification`（不推荐）。
:::

### 9.5.3 强制 LDAPS：先审计再强制

```text
在域控上开 LDAP 诊断日志，看谁在用明文 389

  注册表：
  HKLM\SYSTEM\CurrentControlSet\Services\NTDS\Diagnostics
    16 LDAP Interface Events = 2（或更高）

  日志在：Directory Service 事件日志，事件 ID 2887（汇总）
  
  2887 的内容大致是：
    "During the previous 24 hour period, some clients attempted to
     perform LDAP binds that were either:
     (1) A SASL (Negotiate/Kerberos/NTLM/Digest) bind performed
         over an unprotected connection, or
     (2) A simple bind performed over an unprotected connection.
     ...
     X binds were unprotected simple binds, Y were unprotected SASL binds"
```

```text
《强制 LDAPS 的推荐节奏》

  Week 0   开 2887 统计，把数字记下来
  Week 1-4 每周看一次，找出还在用明文的系统，逐个联系整改
  Week 5   配 Requirement 审计模式（只记不拦）
           dsHeuristics 第 12 位 = 2
  Week 6-8 观察事件 2889（被拒的明文绑定）
  Week 9   改成强制：dsHeuristics 第 12 位 = 3
```

```powershell
# 配 dsHeuristics（第 12 位）
# 1 = 不要求
# 2 = 要求，但只审计（允许明文，记事件 2889）
# 3 = 要求，且拒绝明文
$dn = (Get-ADRootDSE).configurationNamingContext
$obj = Get-ADObject -Identity "CN=Directory Service,CN=Windows NT,CN=Services,$dn" -Properties dsHeuristics
$cur = $obj.dsHeuristics
# 该字段是按位定义的位置字符串，第 12 个字符
$new = $cur.Substring(0,11) + "3" + $cur.Substring(12)
Set-ADObject -Identity $obj.DistinguishedName -Replace @{dsHeuristics = $new}

# 验证
(Get-ADObject "CN=Directory Service,CN=Windows NT,CN=Services,$dn" -Properties dsHeuristics).dsHeuristics
```

::: warn 打开强制之前一定要确认这几类系统
- **老的网络设备**（交换机、防火墙的 AAA 配置，很多只支持 LDAP 389）
- **Java 应用**（truststore 里没导根证书）
- **Linux 的 SSSD / nslcd**（`ldap_uri` 可能写的是 389）
- **老的 NAS / 打印机**（用 LDAP 做地址簿认证）
- **VMware vCenter**（旧版本 default 389）

这些系统一旦被强制拒绝，就是"一群人突然上不了系统"。审计期的价值就在于找出它们。
:::

## 9.6 吊销：CRL 与 OCSP

### 9.6.1 吊销要真的生效，需要三件事

```text
① CA 把证书标记为吊销       ← 管理员操作
② CA 生成新的 CRL 并发布    ← certutil -CRL 或等自动周期
③ 客户端下载到新 CRL        ← 客户端行为（有缓存，有超时）

任何一环断了，吊销就是"看起来吊销了，实际还能用"
```

```powershell
# 吊销一张证书（按序列号）
certutil -revoke <SerialNumber> 1     # 1 = 密钥泄露
# 原因码：0=未指定 1=密钥泄露 2=CA泄露 3=隶属关系改变 4=被取代 5=停止操作

# 重新生成并发布 CRL（立即）
certutil -CRL

# 查当前 CRL 的条目数
certutil -CRL | Select-String "Entries"

# 手工下载并验证一张证书是否被吊销
certutil -URL "C:\path\to\cert.cer"
```

::: tip 一句话记住
**吊销不是"数据库里打个标"，是"发一份新名单，并且客户端拿得到"。** 名单没发布 = 没吊销；客户端拿不到 = 等于没吊销。
:::

### 9.6.2 CRL 的规模问题

```text
CRL 是所有已吊销证书的"完整名单"
  → 每次客户端验证证书都要下载整个 CRL
  → 一个签发了 10 万张证书的 CA，CRL 可能有几 MB
  → 每次 TLS 握手都下几 MB？不现实

两条解法

  ① 增量 CRL（Delta CRL）
     完整 CRL 一周一次，增量每月/每天一次
     客户端已经有完整 CRL 时，只下增量（小得多）

  ② OCSP（在线证书状态协议）
     客户端不问"整份名单"，只问"这张证书吊销了吗"
     → 响应几 KB
     → 但引入一个新的单点（OCSP Responder）
```

```powershell
# 配增量 CRL（推荐）
certutil -setreg CA\CRLDeltaPeriodUnits 1
certutil -setreg CA\CRLDeltaPeriod Hours
certutil -setreg CA\CRLFlags +CRLF_DELTA_CRL_ENABLE
net stop certsvc && net start certsvc

# 配 OCSP（Windows Server 的 OCSP Responder 角色在 2019+ 已不推荐新部署）
# 现代做法：用 NDES + 第三方 OCSP，或者只靠增量 CRL
```

::: warn OCSP Responder 角色已被微软标记为"不推荐"
Windows Server 2019 起，`Online Responder`（OCSP）角色被标注为 deprecated，2025 之后不再推荐新部署。原因是它维护成本高、性能受限。

实际选择：
- 内部 PKI、证书数量 < 5 万 → **增量 CRL 足够**
- 有强合规要求（必须实时吊销检查）→ 用第三方 OCSP 服务或云 PKI
- 别为了"看起来现代"去部署一个已被弃用的角色
:::

## 9.7 一次 PKI 事故：全公司 VPN 同时登不进

```text
时间：周一 08:50
现象：VPN 客户端全部认证失败，报"证书吊销状态未知"
      内部系统（IIS）正常，域登录正常

排查：
  1. VPN 网关日志：CRL 下载失败，connection timeout
  2. 目标 URL：http://pki.corp.example.com/CertEnroll/Corp-Issuing-CA01.crl
  3. nslookup pki.corp.example.com → 解析到 10.20.5.31
  4. ping 10.20.5.31 → 不通
  5. 查资产表：10.20.5.31 是老的 PKI 服务器，三个月前下线了
     新的 PKI 服务器是 10.20.6.40，但 CDP 没改

根因：
  CDP/AIA 的 URL 指向了已下线的旧服务器
  为什么没发现：内部系统的 CRL 有本地缓存（LDAP 的 CDP），
                VPN 网关是唯一只走 HTTP 的系统

修复：
  1. 临时：在 DNS 里把 pki 指向新服务器（10.20.6.40）
  2. 治本：改 CDP/AIA 配置，重新发布 CRL 和 CA 证书
  3. 关键：重新签发所有"包含旧 CDP"的证书
     → 因为 CDP 是写在证书里的扩展，改配置只影响新证书
     → 老证书里还是旧 URL，要等它们过期/续订

教训：
  CRL 服务器的 DNS 记录必须是"稳定的、可重定向的"，
  不能直接绑定某台机器的 IP
```

::: warn CDP 的 URL 必须是"永远不会变"的
这是 PKI 设计里最容易被忽略的一条：**证书里写死的 URL，有效期等于证书有效期。** 一个 5 年期的内部证书，意味着这个 URL 必须稳定 5 年。

正确做法：
- 用一个**专用的、可迁移的 DNS 名**（`pki.corp.example.com`），不要用服务器名
- 这个 DNS 名背后可以换机器（A 记录或负载均衡）
- 或者同时配多个 CDP（HTTP + LDAP），LDAP 那个跟着 AD 走，最稳
:::

## 9.8 本章小结

六条要带走：

1. **根 CA 离线，从属 CA 在线。** 根私钥泄露 = 整个 PKI 归零。
2. **`certutil -dspublish ... NTAuthCA` 是证书登录的前提。** 漏了它，证书装了也用不了。
3. **CRL 过期会让所有依赖吊销检查的服务同时失败。** 必须监控，且要监控未来 45 天。
4. **自动注册要三处都配齐**：模板权限有 Autoenroll、CA 发布了模板、GPO 开了自动注册。失败是静默的。
5. **强制 LDAPS 之前先开 2887 审计一个月。** 老设备、Java 应用、打印机都会在这一步暴露。
6. **CDP/AIA 的 URL 必须用稳定 DNS 名。** 证书里写死的 URL 有效期等于证书有效期。

下一章进入 AD 的整体加固：Tier 模型、特权组、Kerberoasting 与 AS-REP Roasting、LAPS、信任关系与跨林协作。
