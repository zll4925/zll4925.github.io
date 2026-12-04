# 大量 TIME_WAIT

## 是什么
主动关闭连接的一方会进入 TIME_WAIT，持续 2MSL（通常 60 秒），
目的是确保最后一个 ACK 能被对方收到，并让旧连接的残留包自然消亡。

## 为什么会堆积
短连接且由本机主动关闭。常见于 HTTP 客户端没复用连接、或者服务端 keepalive 比客户端短。

## 排查
`ss -s` 看总数，`ss -tan state time-wait | head` 看对端地址。
`netstat -n | awk '/^tcp/ {++S[$NF]} END {for(a in S) print a, S[a]}'` 统计各状态数量。

## 处理
优先改应用：用连接池、调大 keepalive。其次才是内核参数 tcp_tw_reuse（只对客户端有效）。
