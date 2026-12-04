# DNS 解析失败

## 分层排查
`dig +trace example.com` 从根域开始逐级查，能看出是哪一级断了。
`dig @8.8.8.8 example.com` 换一个 DNS 服务器对比，判断是本机 DNS 的问题还是权威服务器的问题。

## 本机配置
检查 `/etc/resolv.conf` 里的 nameserver 是否可达，search domain 是否合理。
Kubernetes 里默认 ndots:5，短域名会先尝试 5 个 search 后缀，每次都超时的话
一个请求可能卡 5 秒——这是最隐蔽的 DNS 性能问题。

## 内网域名
内网域名必须走内网 DNS。如果 resolv.conf 里第一个是公网 DNS，内网域名永远解析失败。
反过来，公网域名走了内网 DNS 也可能查不到。

## 缓解
K8s 集群规模大时部署 NodeLocal DNSCache，把 DNS 查询收敛到节点本地。
