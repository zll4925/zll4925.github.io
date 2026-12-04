<!-- part: 四、应用与中间件层 -->
# 第 7 章　中间件替换：Tomcat/WebLogic 到 TongWeb/BES

> 中间件替换看起来最"标准化"——大家都是 Servlet 容器，都是 J2EE 规范。但真正上线之后出问题的，几乎全是规范之外的东西：类加载顺序、JNDI 命名、会话复制的时序、连接池的默认行为、还有管理控制台的运维脚本。这一章逐条拆。

## 7.1 中间件替换的五个层次

```text
① 规范层（应该一致）
   Servlet / JSP / JMS / JPA / JTA 规范版本
   → 只要版本对得上，理论上没问题
   → 这是最容易通过的一层，也是最不重要的

② 部署层（包装方式）
   WAR / EAR / 展开目录
   context path、部署描述符、外部配置
   → 差异不大，但配置项名称、位置全变

③ 容器行为层（差异最大）
   类加载顺序、JNDI 树、连接池、会话管理、
   线程池、超时、错误页、静态资源处理
   → 90% 的"迁过去跑不起来"在这里

④ 运维层（最容易被忽略）
   启动脚本、停止方式、日志格式、管理接口、监控埋点
   → 迁移后运维脚本全要重写

⑤ 高可用层
   集群、会话复制、负载均衡集成、故障转移
   → 最复杂，也最容易在压力下暴露问题
```

::: tip 一句话记住
**中间件替换的工作量分布是：规范层 5%、部署层 10%、容器行为层 50%、运维层 20%、高可用层 15%。** 而在项目计划里，往往只给了"部署层"的时间。
:::

## 7.2 类加载：第一号杀手

### 7.2.1 两种策略

```text
父优先（Parent First）—— WebLogic / WebSphere 默认
  类加载器请求顺序：Bootstrap → 服务器 lib → 应用的 WEB-INF/lib
  → 服务器自带的 jar 先被找到
  → 应用里打的同名 jar 被"遮蔽"

子优先（Child First）—— Tomcat / Jetty 默认
  类加载器请求顺序：Bootstrap → 应用的 WEB-INF/lib → 服务器 lib
  → 应用里打的 jar 先被找到
  → 服务器自带的被"遮蔽"
```

```text
为什么这个差异是致命的

  场景：应用依赖 jackson 2.15，服务器自带 jackson 2.9

  WebLogic（父优先）
    → 用 2.9，应用里打的 2.15 被忽略
    → 如果应用用了 2.15 的新 API，报 NoSuchMethodError

  Tomcat/TongWeb（子优先）
    → 用 2.15，服务器自带 2.9 被忽略
    → 服务器内部若依赖 2.9 的某个私有行为，可能出错

  两种都不"对"，取决于服务器和应用的耦合程度
  → 迁移时必须显式指定策略，不能靠默认
```

```bash
# ── 迁移前：盘点应用里的关键 jar ──
cd /opt/app/WEB-INF/lib
ls -1 *.jar | sed 's/-[0-9].*//' | sort -u > /tmp/app-libs.txt

# ── 盘点服务器自带的 jar ──
ls -1 /opt/tongweb/lib/*.jar | xargs -n1 basename | sed 's/-[0-9].*//' | sort -u > /tmp/srv-libs.txt

# ── 交集就是"会被遮蔽"的候选 ──
comm -12 /tmp/app-libs.txt /tmp/srv-libs.txt
```

```text
典型会撞车的 jar（几乎必然重合）

  log4j / log4j2 / slf4j / logback     ← 日志，最容易撞
  jackson-databind / jackson-core      ← JSON
  gson
  commons-lang3 / commons-io
  guava
  bcprov-jdk15on                       ← 加密
  netty                                ← 如果服务器用了
  json-lib / fastjson
  xerces / xalan                       ← XML 解析
```

::: warn 日志 jar 撞车是"看起来正常"的那种坏
```text
症状：应用能跑，但日志行为异常
  - 日志不输出（被服务器自带的 logback 配置接管了）
  - 日志重复输出（两个实现同时生效）
  - 日志级别改了没反应（改的是应用里那个，生效的是服务器那个）
  - NoSuchMethodError: org.slf4j.LoggerFactory.getLogger

这类问题最麻烦的是"不报错"，
应用照常运行，只是日志系统悄悄变成了另一个。
真出事故时才发现"日志没打"。
```

诊断方法：应用启动后立刻查"实际加载的是哪个 jar"
```java
// 在应用的启动类里加一段诊断
Class<?> c = Class.forName("org.slf4j.LoggerFactory");
System.out.println("LoggerFactory from: " +
    c.getProtectionDomain().getCodeSource().getLocation());

// 或者对所有关键类批量检查
String[] keys = {"org.slf4j.LoggerFactory", "com.fasterxml.jackson.databind.ObjectMapper",
                 "org.apache.commons.lang3.StringUtils"};
for (String k : keys) {
    try {
        Class<?> cl = Class.forName(k);
        System.out.println(k + " -> " + cl.getProtectionDomain().getCodeSource().getLocation());
    } catch (ClassNotFoundException e) {
        System.out.println(k + " -> NOT FOUND");
    }
}
```
:::

### 7.2.2 在 TongWeb 里配类加载策略

```text
TongWeb 的类加载配置（按版本不同，位置略有差异）

  方式一：应用级配置（推荐）
    在应用的 WEB-INF/ 下放 tongweb-web.xml（或通过控制台配置）
    指定 delegate = false（子优先）或 true（父优先）

  方式二：全局配置
    conf/server.xml 或 conf/tongweb.conf 里指定默认策略

  方式三：控制台
    应用管理 → 部署 → 类加载策略 → 选择"应用优先"或"容器优先"
```

```xml
<!-- WEB-INF/tongweb-web.xml 示例（具体标签名以实际版本文档为准） -->
<?xml version="1.0" encoding="UTF-8"?>
<tongweb-web>
    <class-loader delegate="false" />   <!-- false = 应用优先 -->
</tongweb-web>
```

```text
实践建议

  ① 先在测试环境用"应用优先"（子优先）
     因为 Tomcat 系的应用通常按这个假设写的
     
  ② 如果服务器组件报错（比如它内部的某个库版本不对）
     → 改用"容器优先"，然后把应用需要的 jar 移到服务器 lib 目录
     → 但这是"污染服务器"，多应用共存时会互相影响

  ③ 精确控制：用"过滤名单"
     很多中间件支持配置"哪些包必须从服务器加载"
     这是最稳的方案
```

## 7.3 JNDI 与数据源

### 7.3.1 JNDI 树的差异

```text
WebLogic 的 JNDI 结构
  java:comp/env/jdbc/myDS          ← 应用内的资源引用
  jdbc/myDS                        ← 全局 JNDI 名（旧式）
  weblogic.jdbc.dataSource.myDS

Tomcat/TongWeb 的 JNDI 结构
  java:comp/env/jdbc/myDS          ← 标准路径，一样
  java:comp/env/（没有 jdbc/ 前缀也行，取决于配置）

关键点
  ✅ java:comp/env/jdbc/xxx 是标准路径，两边都能用
  ⚠️ 但"资源引用"（resource-ref）的配置位置不同
     web.xml 里的 <resource-ref>
     + 服务器端的数据源定义
     两者必须"名字对上"
```

```xml
<!-- web.xml 里的资源引用（标准 J2EE） -->
<resource-ref>
    <res-ref-name>jdbc/myDS</res-ref-name>
    <res-type>javax.sql.DataSource</res-type>
    <res-auth>Container</res-auth>
</resource-ref>
```

```java
// 代码里这样取
Context ctx = new InitialContext();
DataSource ds = (DataSource) ctx.lookup("java:comp/env/jdbc/myDS");
// 这个路径在 WebLogic 和 TongWeb 上都能用（只要两边都配了同名数据源）
```

::: warn 硬编码的 JNDI 名是迁移的隐性成本
```java
// 很多老代码是这样写的
DataSource ds = (DataSource) ctx.lookup("jdbc/myDS");     // 少了 java:comp/env/
// 或者
DataSource ds = (DataSource) ctx.lookup("myDS");           // 直接用短名
```

这类代码在 WebLogic 上能跑（因为 WebLogic 对短名做了兼容），在 TongWeb 上可能找不到。

迁移前扫描：
```bash
grep -rn --include='*.java' --include='*.xml' --include='*.properties' \
    -E 'lookup\s*\(\s*"' . | grep -v 'java:comp/env'
grep -rn --include='*.properties' -E '^jndi|datasource.*name' .
```
:::

### 7.3.2 连接池的行为差异

```text
连接池的六个关键参数，每个中间件的默认值都不同

  参数               WebLogic 默认    Tomcat 默认    TongWeb 默认
  ─────────────────────────────────────────────────────────────
  初始连接数         0~1              10             视版本
  最大连接数         15               100            视版本
  最小空闲           0~15             10             视版本
  获取连接超时       30s              -1（无限）     视版本
  空闲检测           有（可配）        无（需要配 validationQuery）
  连接测试 SQL       无（用 API）     validationQuery（必须配）

  ⚠️ 前三个参数直接影响性能和稳定性
     默认值差 10 倍，迁移后要么打爆数据库，要么应用不断拿不到连接
```

```xml
<!-- Tomcat/TongWeb 的 context.xml 数据源定义 -->
<Context>
    <Resource name="jdbc/myDS"
              auth="Container"
              type="javax.sql.DataSource"
              driverClassName="dm.jdbc.driver.DmDriver"
              url="jdbc:dm://dm-host:5236/APPDB"
              username="APP"
              password="xxx"
              maxTotal="50"
              maxIdle="20"
              minIdle="10"
              maxWaitMillis="10000"
              testOnBorrow="true"
              testWhileIdle="true"
              validationQuery="SELECT 1 FROM DUAL"
              timeBetweenEvictionRunsMillis="60000"
              minEvictableIdleTimeMillis="300000" />
</Context>
```

::: warn `validationQuery` 在国产数据库上没配 = 空闲连接被静默杀掉
```text
现象：应用白天正常，每天早上第一批请求超时
原因：
  数据库或防火墙在夜间清掉了空闲连接
  连接池不知道，仍然从池里拿"死连接"去用
  第一次请求失败，重试才成功

解决：
  validationQuery = "SELECT 1 FROM DUAL"     ← Oracle / 达梦
  validationQuery = "SELECT 1"                ← PostgreSQL / 金仓 / MySQL
  testWhileIdle = true
  timeBetweenEvictionRunsMillis = 60000
```

达梦的 DUAL 表存在，但要确认版本；有的版本推荐 `SELECT 1`。
:::

### 7.3.3 驱动替换

```text
Oracle JDBC 驱动 → 国产库驱动

  达梦      dm.jdbc.driver.DmDriver        dmjdbc8.jar / DmJdbcDriver18.jar
  金仓      com.kingbase8.Driver           kingbase8-8.x.jar
  OceanBase com.oceanbase.jdbc.Driver      oceanbase-client.jar
  GaussDB   org.postgresql.Driver（或专用驱动）
  TiDB      com.mysql.cj.jdbc.Driver       mysql-connector-java

URL 格式
  Oracle:    jdbc:oracle:thin:@//host:1521/ORCL
  达梦:      jdbc:dm://host:5236/APPDB
  金仓:      jdbc:kingbase8://host:54321/APPDB
  OceanBase: jdbc:oceanbase://host:2881/APPDB
  GaussDB:   jdbc:postgresql://host:8000/APPDB

⚠️ 注意：JDK 版本与驱动版本的匹配
   达梦的 DmJdbcDriver18.jar 要求 JDK 8+
   如果用 JDK 7，要用 DmJdbcDriver17.jar
```

```java
// 驱动类名变化会导致的隐性错误
// 老代码里可能有硬编码：
Class.forName("oracle.jdbc.driver.OracleDriver");

// 迁移后要改：
Class.forName("dm.jdbc.driver.DmDriver");

// 或者（推荐）删掉这行，让 DriverManager 通过 SPI 自动加载
// jar 包里的 META-INF/services/java.sql.Driver 会声明驱动类
```

## 7.4 Session 与会话复制

### 7.4.1 四种会话策略

```text
① 粘性会话（Session Affinity / Sticky Session）
   负载均衡把同一用户的请求始终导到同一台服务器
   → 简单，不需要复制
   → 缺点：服务器挂了，会话丢失
   → 适合：内部系统，可接受重新登录

② 会话复制（Session Replication）
   每台服务器把会话复制到其它节点
   → 服务器挂了，会话还在
   → 缺点：节点多了，复制流量爆炸（N×N）
   → 适合：3-5 个节点

③ 会话共享存储（外部 Session Store）
   会话存到 Redis / 数据库
   → 无状态应用，任意节点可处理
   → 缺点：引入外部依赖，有网络开销
   → 适合：云原生、容器化

④ 无状态（Token / JWT）
   不在服务端存会话
   → 最好，但需要改应用架构
   → 适合：新系统
```

```text
迁移场景下的问题

  WebLogic 上的会话复制配置方式
    → 在 weblogic.xml 里配 <session-descriptor>
    → 或者在控制台配 replication groups

  TongWeb 上的配置方式
    → 完全不同的配置项和界面

  ⚠️ 迁过去之后，会话复制的"时序"可能不同
     导致：故障转移时会话丢失、或者会话数据不一致
```

```xml
<!-- Tomcat 系的会话复制配置（集群模式） -->
<!-- 在 server.xml 的 <Engine> 里加 -->
<Cluster className="org.apache.catalina.ha.tcp.SimpleTcpCluster"
         channelSendOptions="8">
    <Manager className="org.apache.catalina.ha.session.DeltaManager"
             expireSessionsOnShutdown="false"
             notifyListenersOnReplication="true"/>
    <Channel className="org.apache.catalina.tribes.group.GroupChannel">
        <Membership className="org.apache.catalina.tribes.membership.McastService"
                    address="228.0.0.4"
                    port="45564"
                    frequency="500"
                    dropTime="3000"/>
        <Receiver className="org.apache.catalina.tribes.transport.nio.NioReceiver"
                  address="auto"
                  port="4000"
                  autoBind="100"
                  selectorTimeout="5000"
                  maxThreads="6"/>
        <Sender className="org.apache.catalina.tribes.transport.ReplicationTransmitter">
            <Transport className="org.apache.catalina.tribes.transport.nio.PooledParallelSender"/>
        </Sender>
    </Channel>
    <Valve className="org.apache.catalina.ha.tcp.ReplicationValve"
           filter=""/>
    <Deployer className="org.apache.catalina.ha.deploy.FarmWarDeployer"
              tempDir="/tmp/war-temp/"
              deployDir="/tmp/war-deploy/"
              watchDir="/tmp/war-listen/"
              watchEnabled="false"/>
</Cluster>
```

::: warn 组播在信创环境里经常不通
Tomcat 的会话复制默认用**组播（Multicast）**做节点发现（地址 228.0.0.4）。

信创环境里的常见阻碍：
1. 交换机默认关闭组播
2. 云环境的 VPC 不支持组播
3. 防火墙策略里没有放行 IGMP

替代方案：改用 **Static Membership（静态成员）**
```xml
<Membership className="org.apache.catalina.tribes.membership.StaticMembership">
    <Member className="org.apache.catalina.tribes.membership.StaticMember"
            host="10.1.1.21" port="4000" domain="cluster" uniqueId="{0,0,0,0,0,0,0,0,0,0,0,0,0,0,1,1}"/>
    <Member className="org.apache.catalina.tribes.membership.StaticMember"
            host="10.1.1.22" port="4000" domain="cluster" uniqueId="{0,0,0,0,0,0,0,0,0,0,0,0,0,0,1,2}"/>
</Membership>
```
静态成员更可控，适合信创环境的网络条件。
:::

### 7.4.2 更推荐的做法：会话外置

```xml
<!-- 用 Spring Session + Redis，让应用无状态 -->
<dependency>
    <groupId>org.springframework.session</groupId>
    <artifactId>spring-session-data-redis</artifactId>
</dependency>
```

```yaml
# application.yml
spring:
  session:
    store-type: redis
    timeout: 30m
    redis:
      namespace: app:session
  redis:
    host: redis-host
    port: 6379
    password: xxx
    lettuce:
      pool:
        max-active: 50
        max-idle: 20
        min-idle: 5
```

::: tip 一句话记住
**迁移到信创环境是"顺手把会话外置"的最好时机。** 会话复制在 3 台以上节点时就很脆弱，而 Redis 会话在国产环境下（Redis 本身跨架构无障碍）反而更稳。
:::

## 7.5 运维层的重写

### 7.5.1 启动与停止

```bash
# ══════ WebLogic ══════
# 启动
nohup ./startWebLogic.sh > /dev/null 2>&1 &
# 停止
./stopWebLogic.sh
# 或者用 wlst
java weblogic.WLST stopServer.py

# ══════ Tomcat ══════
./bin/startup.sh
./bin/shutdown.sh

# ══════ TongWeb ══════
# 以实际版本的脚本名为准，通常是：
./bin/startserver.sh
./bin/stopserver.sh
# 或者有专门的命令行工具
./bin/twctl start
./bin/twctl stop
```

```text
运维脚本重写清单

  ☐ 启动/停止/重启脚本
  ☐ 状态检查（进程在不在、端口通不通、健康检查接口）
  ☐ 日志路径与格式（tail 的路径变了）
  ☐ 日志切割（logrotate 配置）
  ☐ 管理控制台的 URL、端口、默认账号
  ☐ 应用的部署/卸载命令
  ☐ 配置文件的备份/恢复
  ☐ 集群管理（节点增删、会话清理）
```

::: warn 默认管理账号是等保必查项
```text
几乎所有的中间件、数据库都带默认管理账号：
  TongWeb / BES / Tomcat manager
  达梦 SYSDBA / 金仓 SYSTEM / OceanBase root

迁移后如果没改默认口令，等保/密评检查一定扣分，
而且是"高危项"，要整改。

迁移检查清单里必须有一项：
  ☐ 所有组件的默认账号口令已修改，并纳入密码管理
```
:::

### 7.5.2 日志格式

```properties
# ══════ Tomcat/TongWeb 的访问日志格式（server.xml 的 AccessLogValve）══════
<Valve className="org.apache.catalina.valves.AccessLogValve"
       directory="logs"
       prefix="access_log"
       suffix=".txt"
       pattern="%{X-Forwarded-For}i %h %l %u %t &quot;%r&quot; %s %b %D"
       resolveHosts="false"/>
```

```text
pattern 里的关键占位符
  %h    远程主机
  %u    认证用户
  %t    时间
  %r    请求行（方法 + URL + 协议）
  %s    状态码
  %b    响应字节数
  %D    处理耗时（微秒）  ← 这个在 WebLogic 上的名字不同
  %T    处理耗时（秒）
```

```text
⚠️ 日志格式变了，日志分析脚本就不能用

迁移前盘点所有消费日志的东西：
  - Prometheus 的 nginx/tomcat exporter（可能有正则）
  - ELK / 日志平台的 grok 规则
  - 自研的日志分析脚本
  - 告警规则（基于日志内容）

每一项都要跟着改，这是迁移里最容易漏的一类工作。
```

## 7.6 一次真实的中间件迁移事故：连接池打爆数据库

```text
背景：应用从 WebLogic 迁到 TongWeb
      3 个应用节点，每个节点配了数据源

上线当天下午：数据库连接数达到上限，应用全部报"获取连接超时"

排查
  1. 查数据库侧
     达梦的 MAX_SESSIONS 是 1500
     实际连接数 1500（打满）

  2. 算一下期望值
     3 个应用节点 × 最大连接数 50 = 150
     加上数据库自身的后台连接，也就 200 左右
     → 为什么会有 1500？

  3. 查应用的连接池配置
     TongWeb 上的 maxTotal 配的是 50（对的）
     但是……

  4. 查应用代码
     发现应用里有 3 处代码自己 new 了连接：
       Connection c = DriverManager.getConnection(url, user, pwd);
     这些连接不走连接池，用完没 close（依赖 GC 回收）
     → 在 WebLogic 上，DriverManager 返回的是 WebLogic 包装过的连接，
       会被 WebLogic 的"连接泄漏检测"回收
     → 在 TongWeb 上，DriverManager 返回真实连接，泄漏就是泄漏

根因
  应用里有绕过连接池的代码，靠 WebLogic 的兜底机制掩盖了
  这类代码在代码审查里看不出来（因为它"能跑"）

修复
  1. 找到所有 DriverManager.getConnection 调用（3 处）
  2. 改成从 DataSource 取连接，try-with-resources 释放
  3. 开启连接池的泄漏检测（removeAbandoned）
```

```bash
# ── 迁移前必做：扫代码里所有绕过连接池的写法 ──
grep -rn --include='*.java' -E 'DriverManager\.getConnection' .

# ── 扫所有没有 close 的 Connection（粗筛，需要人工确认）──
grep -rn --include='*.java' -B2 -A5 'getConnection()' . | \
    grep -v 'try\s*(' | grep -v 'finally'
```

```xml
<!-- 开启连接池的泄漏检测（Tomcat 系） -->
<Resource name="jdbc/myDS"
          ...
          removeAbandonedOnBorrow="true"
          removeAbandonedOnMaintenance="true"
          removeAbandonedTimeout="300"
          logAbandoned="true" />
```

::: warn 迁移会暴露所有"靠老平台兜底"的代码
```text
这一类问题的共同特征：
  在老平台上"能跑"，因为老平台有某种兜底机制
  在新平台上"跑不了"，因为新平台更"诚实"

典型清单
  ☐ DriverManager 直连（靠 WebLogic 的连接泄漏回收）
  ☐ 静态变量持有大对象（靠 WebLogic 的类卸载）
  ☐ 线程池自己 new（靠 WebLogic 的线程管理）
  ☐ 文件句柄不关（靠 GC 的 finalizer）
  ☐ 事务不提交（靠 WebLogic 的自动提交）

迁移前扫描这些模式，比上线后救火便宜得多。
```
:::

## 7.7 本章小结

六条要带走：

1. **类加载顺序是头号杀手。** WebLogic 父优先，Tomcat 系子优先，必须显式配。
2. **日志 jar 撞车是"不报错"的坏。** 启动时打印关键类的加载来源。
3. **`validationQuery` 不配，空闲连接被静默杀掉。** 表现为每天早上第一批请求超时。
4. **会话复制在信创环境里要改静态成员**，组播经常不通。更好的方案是会话外置到 Redis。
5. **运维脚本、日志格式、日志分析规则全要跟着改。** 这是最容易被漏的工作量。
6. **迁移会暴露所有"靠老平台兜底"的代码。** `DriverManager.getConnection` 是最典型的一个。

下一章讲语言运行时的适配：Java、.NET、Go、Python 在国产平台上的具体调优项，以及 JVM 参数在新平台上必须改的地方。
