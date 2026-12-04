# 第 34 章　速查表:值班时可以翻的一页纸

这一章不用读,用来查。建议打印出来贴在显示器旁。

## 一、Linux 按场景速查

| 我要干什么 | 命令 |
|---|---|
| 我在哪 / 有什么 | `pwd`、`ls -lh`、`ls -la` |
| 进目录 / 回家 | `cd /path`、`cd -`、`cd ~` |
| 看文件 | `cat`(小)、`less`(大)、`tail -f`(实时) |
| 搜内容 | `grep -rn "关键字" /path` |
| 找文件 | `find / -name "*.log" -mtime +7` |
| 看磁盘 | `df -h`、`du -sh /*`、`lsof +L1` |
| 看进程 | `ps -ef`、`top`、`top -H -p PID` |
| 看内存 | `free -h`、`vmstat 1` |
| 看端口 | `ss -lntp`、`ss -s` |
| 看服务 | `systemctl status/restart/enable 服务名` |
| 看日志 | `journalctl -u 服务 -n 100 --no-pager` |
| 打包 / 解包 | `tar -czf a.tar.gz dir`、`tar -xzf a.tar.gz` |
| 改权限 | `chmod 644/755`、`chown -R user:group dir` |
| 定时任务 | `crontab -e`(分时日月周) |

## 二、权限数字表

| 数字 | 权限 | 典型用途 |
|---|---|---|
| 644 | rw- r-- r-- | 网页、配置文件 |
| 755 | rwx r-x r-x | 目录、可执行脚本 |
| 600 | rw- --- --- | 私钥、含密码的配置 |
| 700 | rwx --- --- | 个人目录 |
| 777 | rwx rwx rwx | **永远不要用** |

## 三、网络排障:按顺序问四句

```
① 域名解析对吗?      dig +short 域名
② 端口通吗?          nc -zv IP 端口   (超时=防火墙;拒绝=没进程)
③ 服务在听吗?        ss -lntp        (注意 127.0.0.1 与 0.0.0.0 的区别)
④ 应用返回什么?      curl -Iv URL
```

| 现象 | 最可能的原因 |
|---|---|
| 超时 | 安全组 / 防火墙 / 路由 |
| 拒绝连接 | 进程没起,或监听地址不对 |
| 502 | 后端挂了 / 端口错 / 后端崩了 |
| 504 | 后端活着但处理太慢 |
| 499 | 客户端等不了主动断开(通常是后端慢) |
| 证书错误 | 过期 / 证书链不全 / 本机时间不对 |

## 四、常用端口表

| 端口 | 服务 | 端口 | 服务 |
|---|---|---|---|
| 22 | SSH | 3306 | MySQL |
| 80 / 443 | HTTP / HTTPS | 5432 | PostgreSQL |
| 6379 | Redis | 5672 | RabbitMQ |
| 9090 | Prometheus | 3000 | Grafana |
| 9100 | node_exporter | 8080 | 常见应用端口 |
| 2375 / 6443 | Docker API / K8s API | 9200 | Elasticsearch |

## 五、Docker 与 K8s 命令对照

| 想做的事 | Docker | Kubernetes |
|---|---|---|
| 看清单 | `docker ps -a` | `kubectl get pods -n NS` |
| 看详情 | `docker inspect X` | `kubectl describe pod X -n NS` |
| 看日志 | `docker logs -f X` | `kubectl logs -f X -n NS` |
| 进容器 | `docker exec -it X sh` | `kubectl exec -it X -n NS -- sh` |
| 启动 | `docker run -d ...` | `kubectl apply -f x.yaml` |
| 重启 | `docker restart X` | `kubectl delete pod X`(由控制器重建) |
| 看资源 | `docker stats` | `kubectl top pods -n NS` |
| 扩副本 | `docker compose up --scale` | `kubectl scale deploy/X --replicas=5` |
| 回滚 | 重新 run 旧镜像 | `kubectl rollout undo deploy/X` |

## 六、PromQL 六条

```promql
sum(rate(http_requests_total[5m])) by (path)              # QPS
sum(rate(http_requests_total{status=~"5.."}[5m]))
  / sum(rate(http_requests_total[5m]))                    # 错误率
100 - avg by(instance)(rate(node_cpu_seconds_total{mode="idle"}[5m]))*100   # CPU%
(1 - node_memory_MemAvailable_bytes/node_memory_MemTotal_bytes)*100        # 内存%
histogram_quantile(0.99, sum by(le)(rate(dur_bucket[5m])))                 # P99
predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4*3600) < 0 # 4h 后满
```

## 七、K8s 六种"坏状态"对症表

| 状态 | 第一动作 | 常见根因 |
|---|---|---|
| Pending | `describe` 看 Events | 资源不足、污点、PVC 未绑 |
| ImagePullBackOff | `describe` 看拉取错误 | 镜像名错、无 pull secret |
| CrashLoopBackOff | `logs --previous` | 配置错、依赖连不上、启动命令错 |
| Running 0/1 | `describe` 看 probe | readiness 路径错、依赖未就绪 |
| OOMKilled | `describe` 看 limits | 内存不足或泄漏 |
| Service 不通 | `get endpoints` | selector 与 label 不匹配 |

## 八、术语速查

| 术语 | 一句话解释 |
|---|---|
| **SLA** | 对客户的承诺(合同里的可用性) |
| **SLO** | 内部目标(如 99.9%),比 SLA 更严 |
| **SLI** | 实际测量值(如真实成功率) |
| **错误预算** | 100% 减去 SLO,允许"花"的故障时间 |
| **RTO / RPO** | 多久能恢复 / 最多丢多少数据 |
| **Toil** | 重复、手动、可自动化的琐碎劳动 |
| **CMDB** | 记录所有资产与依赖关系的台账 |
| **Runbook** | 某类故障的处置手册 |
| **Postmortem** | 事故复盘(对事不对人) |
| **IaC** | 基础设施即代码 |
| **GitOps** | 用 git 仓库作为集群状态的唯一来源 |
| **金丝雀** | 先放少量流量验证新版本 |
| **爆炸半径** | 一次故障/变更最多影响多大范围 |

## 九、出事时的 30 秒清单

```
1. 现象是什么?自己验证一遍(curl / 看大盘),别信转述
2. 影响多大?多少用户、什么功能、还在扩大吗
3. 最近改了什么?发布、配置、扩缩容、网络、证书
4. 哪一层?接入 / 负载 / 应用 / 缓存 / 数据库
5. 能回滚吗?能 → 立刻回滚,别犹豫
6. 通知相关方:影响 + 已定位 + 预计恢复时间
7. 保留现场:日志、线程栈、内存快照(重启前!)
```

::: tip 最后一句
这张表能帮你"开始",但真正让你变强的,是**每一次故障之后,你把它补进了这张表**。
:::
