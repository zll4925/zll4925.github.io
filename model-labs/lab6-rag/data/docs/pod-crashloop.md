# Pod 处于 CrashLoopBackOff

## 和 Pending 的区别
Pending 是没被调度或容器没创建；CrashLoopBackOff 是容器起来了但反复退出。
看到 BackOff 说明 kubelet 在退避重试，间隔从 10 秒指数增长到 5 分钟。

## 排查
`kubectl logs <pod> --previous` 看上一次崩溃前的日志，这是最关键的一步。
`kubectl describe pod` 看 Last State 的 Exit Code：137 是 OOMKilled 或被 SIGKILL，
1 是应用自己退出，127 是命令找不到。

## 常见原因
启动命令写错、配置文件缺失、依赖服务连不上、健康检查太激进导致被反复杀掉、
资源 limit 太小导致 OOM。
