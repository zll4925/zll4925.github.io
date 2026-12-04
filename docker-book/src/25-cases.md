# 第二十五章　六个真实故障的排查过程

::: note 本章要回答
六个「看起来是 A，实际是 B」的故障，每个都走了弯路。弯路本身比结论更有价值——它告诉你下次该先排除什么。
:::

## 案例一：磁盘没满，但写不了文件

**现象。**

一个日志采集容器突然开始报错：

```text
Failed to write /var/log/app/current.log: No space left on device
```

但 `df -h` 显示：

```text
Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1       100G   58G   37G  62% /
```

62%，还有 37G 可用。

**误判。**

第一反应是「Docker 的存储目录满了但没统计进去」。查了一圈 `/var/lib/docker`，发现确实有 40G，但加起来还是不到 100G。

**转折。**

有人想起来 `df -i`：

```bash
df -i
# Filesystem      Inodes   IUsed    IFree IUse% Mounted on
# /dev/sda1      6553600 6553600        0  100% /
```

inode 用满了。

**根因。**

那个采集容器把日志按「每条一个文件」的方式存：

```text
/var/log/app/2026-12-03-10-22-41-001.log
/var/log/app/2026-12-03-10-22-41-002.log
...
```

一天产生 80 万个文件。每个文件只有几百字节，但每个都占一个 inode。

**修复。**

改成按小时滚动，单个文件追加。清理历史文件后 inode 降到 30%。

**教训。**

`df -h` 看的是空间，`df -i` 看的是 inode。两者是独立的资源，任何一个耗尽都会报 `No space left on device`。

这类问题在容器里更常见，因为 overlay2 会让 inode 消耗变成普通文件系统的 2 到 3 倍（每个层都存一份元数据）。

## 案例二：证书「还没生效」

**现象。**

一个 alpine 基础的容器调用外部 API，报：

```text
x509: certificate is not yet valid
```

但宿主机上同样的请求是成功的，`openssl s_client` 也能正常握手。

**误判。**

先怀疑证书链不完整、CA 证书过期、SNI 配置错误。换了几个镜像测试，问题依旧。

**转折。**

在容器里看时间：

```bash
docker exec app date
# Thu Dec  3 02:22:41 UTC 2026
```

宿主机上：

```bash
date
# Thu Dec  3 10:22:41 CST 2026
```

差 8 小时。

但时间戳应该是一样的——`date +%s` 在两边都是同一个值。所以不是「时钟错了」，是「时区没配」。

**根因。**

alpine 镜像没有 `tzdata`，`TZ` 环境变量也没设，所以 `date` 按 UTC 显示。

这本来不影响证书校验（证书校验用的是 UTC 时间戳）。但那个应用做了一件事：

```python
now = datetime.now()          # 本地时间，UTC
cert_not_before = ...          # 从证书解析，转成本地时间
if now < cert_not_before:
    raise "not yet valid"
```

它把「本地时间」和「证书时间」做了比较，但两者用了不同的时区基准，导致判断错误。

**修复。**

```bash
docker run -v /etc/localtime:/etc/localtime:ro -e TZ=Asia/Shanghai app
```

**教训。**

「时间戳」和「本地时间」是两回事。容器共享宿主机的时钟（时间戳一致），但时区配置在镜像里。

应用里凡是涉及「时间比较」的地方，都应该用 UTC 或者带时区的对象（`datetime.now(timezone.utc)`），不要用裸的 `datetime.now()`。

## 案例三：容器启动后第一次请求要 5 秒

**现象。**

一个 Node 服务，容器启动很快，但第一个 HTTP 请求要等 5 秒才返回。之后的请求都正常（20ms）。

**误判。**

先怀疑「冷启动」「JIT 预热」「数据库连接池初始化」。加了预热逻辑，没用。

**转折。**

抓包：

```bash
docker run --rm --net container:app nicolaka/netshoot \
  tcpdump -i eth0 -nn 'port 53'
```

看到：

```text
10:22:41.001  IP 172.17.0.2.54321 > 127.0.0.11.53: 12345+ A? api.partner.com.default.svc.cluster.local
10:22:41.402  IP 172.17.0.2.54321 > 127.0.0.11.53: 12345+ A? api.partner.com.svc.cluster.local
10:22:41.803  IP 172.17.0.2.54321 > 127.0.0.11.53: 12345+ A? api.partner.com.cluster.local
10:22:42.204  IP 172.17.0.2.54321 > 127.0.0.11.53: 12345+ A? api.partner.com
```

四次查询，每次间隔 400 毫秒。

**根因。**

`ndots:5` + 三个 search 域（第 13 章讲过）。`api.partner.com` 只有 2 个点，小于 5，所以要依次尝试拼接三个 search 域，全部失败后才查原名。

四次查询 × 400ms（上游 DNS 的响应时间）= 1.6 秒。加上 AAAA 查询，接近 5 秒。

**修复。**

在应用配置里把域名写成 FQDN：

```text
api.partner.com.     ← 末尾加点
```

或者调小 `ndots`：

```yaml
services:
  app:
    dns_opt:
      - ndots:1
```

**教训。**

「第一次请求慢，之后正常」不一定缓存预热。DNS 解析也会被缓存（Node 的 `dns.lookup` 有缓存），第一次慢、之后快，正好符合这个模式。

抓 53 端口的包，能看到真相。

## 案例四：内存没用满，却被 OOM

**现象。**

容器 limit 1GB，监控显示内存使用 700MB，稳定运行。某天开始每天 OOM 一两次。

**误判。**

以为是内存泄漏。dump 了堆，发现 `anon` 稳定在 300MB，没有增长。

**转折。**

看 `memory.stat`：

```bash
cat /sys/fs/cgroup/memory.stat
```

```text
anon 314572800       ← 300MB
file 629145600       ← 600MB
kernel 33554432
```

`file`（page cache）占了 600MB。

**根因。**

这个服务每分钟读一批 CSV 做统计，文件加起来 500MB。读完之后，page cache 一直留在内存里。

平时 `anon` 300MB + `file` 600MB = 900MB，在 1GB 以内。但每分钟读文件的那一瞬间，`anon` 会因为处理逻辑临时涨到 400MB，加上 `file` 的 600MB，瞬间超过 1GB，内核来不及回收就 OOM 了。

**修复。**

两个方向：

- 把 limit 调到 1.5GB，给瞬时峰值留空间
- 读文件时用 `posix_fadvise(POSIX_FADV_DONTNEED)` 主动丢弃缓存

选了第一个，因为改代码有风险。

**教训。**

`memory.current` 包含 page cache，但 page cache 是可回收的。判断真实压力要看 `anon`。

「内存没用满却 OOM」几乎都是「瞬时峰值 + 回收不及时」。

## 案例五：容器重启后日志消失了

**现象。**

一个服务出问题，运维想 `docker logs` 看现场，发现日志只有重启后的几行。之前的全没了。

**误判。**

以为是日志驱动配置问题，改了 `json-file` 的参数，没用。

**转折。**

进容器看：

```bash
docker exec app ls -la /app/logs
# -rw-r--r-- 1 app app 0 Dec  3 10:22 app.log
```

日志文件是空的。但应用明明在写日志。

**根因。**

应用把日志写到了 `/app/logs/app.log`（文件日志），而 `/app` 在容器的可写层里。容器重启（`docker restart`）时，可写层保留，日志还在；但容器**重建**（`docker compose up` 重建容器）时，可写层被丢弃，日志就没了。

而 `docker logs` 读的是 `json-file` 驱动记录的 stdout/stderr，应用没往 stdout 写，所以 `docker logs` 是空的。

**修复。**

改成写 stdout：

```python
logging.basicConfig(stream=sys.stdout, level=logging.INFO)
```

如果必须写文件，挂一个卷：

```yaml
volumes:
  - applogs:/app/logs
```

**教训。**

容器里有两个「日志」概念：

- **stdout/stderr**：被 Docker 捕获，`docker logs` 能看，会随容器删除而消失
- **文件日志**：写在可写层，容器重建就没了；写在卷里才持久

12-Factor 应用的建议是「只写 stdout」，把收集交给平台。

## 案例六：ping 通，但 HTTPS 卡住

**现象。**

容器内访问一个外部 API：

```bash
docker exec app ping -c3 api.partner.com
# 3 packets transmitted, 3 received

docker exec app curl -v https://api.partner.com
# Connected to api.partner.com (203.0.113.5) port 443
# TLS handshake, Client hello (1)
# （卡住 30 秒）
```

**误判。**

先怀疑防火墙、DNS、证书。都排除了。

**转折。**

试小请求和大请求：

```bash
curl -s https://api.partner.com/small    # 正常，200ms
curl -s https://api.partner.com/large    # 卡住
```

小响应正常，大响应卡住——典型的 MTU 问题。

**根因。**

这个容器跑在 overlay 网络上（跨主机部署），overlay 的 MTU 是 1450，但容器的 `eth0` 是 1500。

小响应（几百字节）不受影响。大响应（几 KB）超过 1450，被封装后超过物理网卡的 1500，被丢弃。而 ICMP 的 `Fragmentation Needed` 被云安全组拦了，发送方收不到通知，一直重传。

**修复。**

```bash
docker network create --opt com.docker.network.driver.mtu=1450 app-net
```

或者全局：

```json
{ "mtu": 1450 }
```

**教训。**

「ping 通但大流量不通」永远是 MTU。`ping` 的默认包只有 56 字节，永远不会触发 MTU 限制。

验证方法：`ping -M do -s 1472`（禁止分片，负载 1472 + 28 头 = 1500）。

## 六个案例的共同点

回头看，六个案例都符合同一个模式：

```text
现象指向 A  →  检查 A 没问题  →  真实原因在 B
```

| 案例 | 以为是 | 实际是 |
|---|---|---|
| 一 | 磁盘空间 | inode |
| 二 | 证书链 | 时区 |
| 三 | 冷启动 | DNS search 域 |
| 四 | 内存泄漏 | page cache 瞬时峰值 |
| 五 | 日志驱动 | 写到可写层而非 stdout |
| 六 | 防火墙 | MTU |

每一次弯路，都是因为「用一个熟悉的解释套住了一个陌生的现象」。

避免的方法只有一个：**在形成假设之前，先把「量」拿到。** `df -h` 和 `df -i` 一起看、`date` 和 `date +%s` 一起看、抓包看真实查询、`memory.stat` 看构成。数据不会骗人，解释会。

::: tip 一句话记住
容器故障的排查，80% 的工作是「确认现象到底属于哪一层」——是内核（inode、OOM、MTU）、是配置（时区、DNS）、还是应用（日志写到哪）。层定错了，后面全是弯路。
:::
