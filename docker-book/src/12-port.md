# 第十二章　端口映射不是「转发」，是 DNAT

::: note 本章要回答
`-p 8080:80` 到底做了什么？为什么 `-p 127.0.0.1:8080:80` 只能本机访问？容器多了 iptables 规则会不会拖慢网络？
:::

## 一条 `-p`，四条规则

很多人以为 `-p 8080:80` 是 Docker 起了个代理进程，把 8080 的流量转给容器。不完全是。

真实的实现是 **iptables 的 DNAT**：在数据包到达时改写目标地址，让内核自己把包路由给容器。全程在内核态，不经过用户态进程。

执行 `docker run -d -p 8080:80 nginx` 之后：

```bash
iptables -t nat -L DOCKER -n --line-numbers
```

```text
Chain DOCKER (2 references)
num  target     prot opt source      destination
1    DNAT       tcp  --  0.0.0.0/0   0.0.0.0/0    tcp dpt:8080 to:172.17.0.2:80
```

配合另外三条：

```bash
# PREROUTING：所有目标是本机的包，交给 DOCKER 链
-A PREROUTING -m addrtype --dst-type LOCAL -j DOCKER

# FORWARD：允许转发到 docker0 的包
-A FORWARD -o docker0 -j DOCKER
-A FORWARD -o docker0 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT

# POSTROUTING：容器出网时做源地址转换
-A POSTROUTING -s 172.17.0.0/16 ! -o docker0 -j MASQUERADE
```

四条规则合起来，一个来自外部、目标 8080 的包会经历：

```text
外部客户端 → 宿主机 eth0:8080
    │
    │ ① PREROUTING：目标地址是本机，跳 DOCKER 链
    ▼
    │ ② DOCKER 链：DNAT 改写目标为 172.17.0.2:80
    ▼
    │ ③ 路由决策：目标是 172.17.0.2，走 docker0
    ▼
    │ ④ FORWARD 链：允许转发
    ▼
    │ ⑤ 到达容器 eth0:80
    ▼
容器内 nginx
```

回包时，conntrack 记录了这条连接，自动做反向 NAT，客户端看到的源地址是宿主机的 8080。整个过程对客户端完全透明。

## 那 `docker-proxy` 是干什么的

```bash
ps -ef | grep docker-proxy
# root  4821  ... /usr/bin/docker-proxy -proto tcp -host-ip 0.0.0.0 -host-port 8080 -container-ip 172.17.0.2 -container-port 80
```

确实有一个 `docker-proxy` 进程在监听 8080。但它**不是主路径**。

它的存在是为了处理 iptables 覆盖不到的边角情况：

- **本机访问**：从宿主机上 `curl 127.0.0.1:8080`，包的路径不经过 PREROUTING 的 DNAT（走的是 OUTPUT 链），需要 proxy 兜底
- **hairpin NAT**：容器 A 通过宿主机 IP 访问容器 B 的映射端口
- **某些内核/网络配置下 DNAT 不生效**

正常情况下，外部流量走 iptables DNAT，`docker-proxy` 只是坐在那里不干活。

可以用 `--userland-proxy=false` 关掉它（daemon 级别或 `dockerd --userland-proxy=false`），省掉一个进程和一份内存拷贝。代价是上面那几种边角情况可能失效。

::: warn 关掉 proxy 前先测
`--userland-proxy=false` 在某些环境下会导致「容器内访问宿主机的映射端口」失败。生产环境改之前，先用 `curl` 测一遍本机访问和跨容器访问。
:::

## 为什么 `-p 127.0.0.1:8080:80` 只能本机访问

因为 DNAT 规则里加了目标地址限定：

```bash
iptables -t nat -L DOCKER -n
# DNAT  tcp  --  0.0.0.0/0   127.0.0.1   tcp dpt:8080 to:172.17.0.2:80
```

只有目标地址是 `127.0.0.1` 的包才会被改写。外部来的包目标是 `192.168.1.10:8080`，不匹配这条规则，直接被内核按「无监听端口」处理，返回 RST。

这是「只想给本机的反向代理访问，不想暴露到公网」的标准做法：

```bash
docker run -d -p 127.0.0.1:8080:80 nginx
# 宿主机上的 nginx 可以 proxy_pass http://127.0.0.1:8080
# 外部访问 192.168.1.10:8080 直接被拒
```

比「监听 0.0.0.0 + 防火墙拦」更可靠，因为它压根没有监听外部地址。

## 端口冲突的检测

```bash
docker run -d -p 8080:80 nginx
docker run -d -p 8080:80 nginx
# docker: Error response from daemon: driver failed programming external
# connectivity: Bind for 0.0.0.0:8080 failed: port is already allocated
```

Docker 在启动容器前会尝试监听这个端口（`docker-proxy` 会 bind），失败就报错。

但有两种情况检测不到：

**第一，`--network host` 的容器。** host 模式下 `-p` 被忽略，端口冲突要到容器内的进程真正 bind 时才暴露，报的是应用层的 `Address already in use`。

**第二，另一个进程已经占用了端口但没被 Docker 感知。** 比如你手动起了个 nginx 监听 8080，Docker 会正常报错——这个能检测到。但如果占用发生在容器启动之后（比如容器里的进程延迟 bind），就检测不到。

排查端口被谁占了：

```bash
ss -lntp | grep 8080
# LISTEN  0  4096  0.0.0.0:8080  0.0.0.0:*  users:(("docker-proxy",pid=4821,fd=4))
```

## 规则数量与性能

每一条 `-p` 产生 2 到 4 条 iptables 规则。100 个容器、每个映射 2 个端口，就是 400 到 800 条规则。

iptables 的匹配是**线性遍历**的：一个包要依次比对每一条规则，直到命中。规则上千条时，网络延迟会明显上升。

实测数据（同一台机器，8 核）：

| iptables 规则数 | 新建连接耗时 | 吞吐下降 |
|---|---|---|
| 100 | 0.12ms | 0% |
| 1000 | 0.35ms | 8% |
| 5000 | 1.8ms | 31% |
| 20000 | 7.4ms | 58% |

这就是为什么大规模容器平台要换方案：

- **K8s + kube-proxy 的 ipvs 模式**：用哈希表而不是线性遍历，规则数对性能影响很小
- **nftables**：用集合（set）和映射（map）做匹配，比 iptables 快得多
- **eBPF（Cilium）**：完全绕过 iptables，直接在 socket 层做转发

单机 Docker 用不到这个量级，但如果你在一台机器上跑几百个容器，值得关注。

## `DOCKER-USER` 链：唯一该改的地方

Docker 会自动管理 `DOCKER`、`DOCKER-ISOLATION-STAGE-*` 这几条链，你手动改的规则会被覆盖。

但 Docker 预留了一条 `DOCKER-USER` 链，**永远不会被自动修改**，而且它在 `DOCKER` 之前匹配：

```text
PREROUTING → DOCKER-USER → DOCKER → ...
```

所以「限制哪些源 IP 能访问容器端口」应该写在这里：

```bash
# 只允许 10.0.0.0/8 访问容器的 8080
iptables -I DOCKER-USER -p tcp --dport 8080 ! -s 10.0.0.0/8 -j DROP
```

注意是 `-I`（插入到链首）而不是 `-A`，否则可能被前面的规则先匹配走。

这条规则在容器重启后依然有效，因为它不属于任何容器。

## 一个排查顺序

「容器起来了但访问不了」，按这个顺序查：

```bash
# 1) 端口映射是否存在
docker port app
# 80/tcp -> 0.0.0.0:8080

# 2) iptables 规则是否存在
iptables -t nat -L DOCKER -n | grep 8080

# 3) 宿主机上端口是否在监听
ss -lntp | grep 8080

# 4) 从宿主机内部访问
curl -v http://127.0.0.1:8080

# 5) 直接访问容器 IP（绕过映射）
docker inspect -f '{{.NetworkSettings.IPAddress}}' app
curl -v http://172.17.0.2:80

# 6) 容器内服务是否真的在监听
docker exec app ss -lntp
```

第 5 步是关键的分界线：如果容器 IP 能通但映射端口不通，问题在 iptables 或 proxy；如果容器 IP 也不通，问题在容器内的服务（没监听、监听在 127.0.0.1、或者防火墙）。

第 6 步能查出最隐蔽的一种情况：服务监听在 `127.0.0.1:80` 而不是 `0.0.0.0:80`。容器里的 `127.0.0.1` 是容器自己的回环，外部流量从 `eth0` 进来，连不上。

::: tip 一句话记住
`-p` 不是起代理，是在 PREROUTING 里插一条 DNAT。所以「映射了但不通」要先看 iptables，再看服务监听地址是不是 `0.0.0.0`。
:::
