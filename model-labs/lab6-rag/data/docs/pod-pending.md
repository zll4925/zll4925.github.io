# Kubernetes Pod 一直 Pending

## 第一步看 Events
`kubectl describe pod <name>` 最下面就是 Events，Pending 的原因几乎都写在那里。
不要一上来就重启，Pending 说明 Pod 根本没被调度或容器没起来，重启没有意义。

## 四类常见原因
1. 资源不足：requests 超过节点可分配量。`kubectl describe node` 看 Allocated resources。
2. 节点选择不匹配：nodeSelector、nodeAffinity 指定了不存在的标签。
3. 污点没有容忍：节点有 taints，Pod 没有对应 tolerations。
4. 存储没就绪：PVC 处于 Pending，因为 StorageClass 不存在或没有可用 PV。

## 快速验证
`kubectl get events --sort-by=.lastTimestamp` 看集群级事件；
`kubectl get pvc` 确认存储状态；`kubectl get nodes -o wide` 确认节点是否 Ready。
