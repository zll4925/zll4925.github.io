# Kubernetes 探针配置

## 三种探针
liveness 失败会重启容器；readiness 失败只是从 Service 摘除；startup 用于慢启动应用，
成功前不执行另外两个。

## 常见错误
把依赖检查写进 liveness：数据库一抖动，所有 Pod 一起重启，雪崩。
initialDelaySeconds 太短：应用还没起来就被判定失败。
timeoutSeconds 默认 1 秒，对 GC 停顿敏感的应用太苛刻。

## 建议
liveness 只检查进程自身是否卡死，不查外部依赖；readiness 可以查依赖；
用 startupProbe 覆盖慢启动，避免为了等启动而把 liveness 的延迟调得很大。
