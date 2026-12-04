# Nginx 配置与调优

## 常用指令
worker_processes auto 跟随 CPU 核数；worker_connections 决定单进程并发；
keepalive_timeout 控制长连接复用；client_max_body_size 限制上传大小。

## upstream 配置
配多个后端时用 least_conn 或 ip_hash；加 max_fails 和 fail_timeout 做被动健康检查；
keepalive 32 让 Nginx 与上游保持长连接，能显著降低 TIME_WAIT。

## 排查
`nginx -t` 校验配置；`nginx -s reload` 平滑加载；error.log 里 upstream 相关行最关键。
