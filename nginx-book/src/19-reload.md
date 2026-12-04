<!-- part: 第五部分　可用性：改配置和挂机器时怎么办 -->
# 第 19 章　reload：在途请求去哪了

```bash
nginx -s reload
```

这条命令背后的过程，比大多数人想的复杂：

```text
① master 收到 HUP 信号
② master 检查新配置（语法、路径）
③ 检查通过 → fork 新的 worker（用新配置）
④ 向旧 worker 发 QUIT 信号
⑤ 旧 worker：停止 accept 新连接，但继续处理已建立的连接
⑥ 旧 worker 把在途请求处理完 → 退出
```

关键在第 ⑤ 步：**旧 worker 不会立刻死，它会把手上的活干完。**

所以答案是：**reload 不会断开已经建立的连接**。

但这句话有三个前提。

## 19.1 前提一：旧 worker 能退出

如果旧 worker 上有长连接（WebSocket、SSE、gRPC stream），它会一直不退出——因为它要等这些连接结束。

结果是：旧 worker 永远活着，占着内存，用着旧配置。

```text
$ ps aux | grep 'nginx: worker'
nginx  1234  ... nginx: worker process          ← 旧，还在服务 WebSocket
nginx  1235  ... nginx: worker process is shutting down
```

`is shutting down` 是旧 worker 的标记。如果它挂了几个小时还在，说明有长连接没断。

解决办法：

```nginx
worker_shutdown_timeout 30s;
```

超时后强制关闭。代价是这些连接会被中断——所以要在业务低峰期 reload，或者让客户端有重连机制。

## 19.2 前提二：没有共享状态被破坏

`limit_req` 的计数存在共享内存 zone 里。reload 时，**zone 的内容会被保留**（因为 zone 是按名字复用的）。

但如果改了 zone 的大小或者名字：

```nginx
# 改前
limit_req_zone $binary_remote_addr zone=api:10m rate=10r/s;

# 改后
limit_req_zone $binary_remote_addr zone=api:20m rate=10r/s;
```

新 zone 会重新分配，旧计数丢失——限流会「重置」，短时间内可能放过一批本该被拦的请求。

同理，`proxy_cache_path` 的 `keys_zone` 改了，缓存索引会重建（磁盘上的缓存文件还在，但 Nginx 找不到它们，等于全部 MISS）。

## 19.3 前提三：新旧配置不会打架

reload 期间，新旧 worker **同时存在**，同时监听同一个端口。

```text
时刻 T：旧 worker × 4 + 新 worker × 4 = 8 个进程
内存：翻倍（短暂）
连接：旧 worker 继续 accept 吗？不，QUIT 之后不再 accept
```

所以新连接都进新 worker，旧连接留在旧 worker。这个过渡是平滑的。

但有两种情况会出问题：

**情况一：端口变了。**

```nginx
# 改前
listen 80;

# 改后
listen 8080;
```

新 worker 监听 8080，旧 worker 还占着 80。两个端口同时服务，直到旧 worker 退出。

如果旧 worker 因为长连接不退出，80 端口会一直开着——这可能不是你想要的。

**情况二：`listen ... ssl` 的证书换了。**

新 worker 用新证书，旧 worker 用旧证书。在旧 worker 上的长连接继续用旧证书，新连接用新证书。这是正确行为，但会让「证书过期告警」延迟消失。

## 19.4 reload 的代价：内存峰值

```text
reload 前：4 个 worker，占用 400MB
reload 中：8 个 worker，占用 800MB
reload 后：4 个 worker，回落到 400MB
```

如果机器内存紧张，这个峰值会导致 OOM。

对策：

1. 确保 `worker_shutdown_timeout` 有值，旧 worker 能及时退出。
2. 内存吃紧时，先 `nginx -s quit`（完全停止）再启动——但这会有秒级中断。
3. 用 `worker_processes` 少一点，减少峰值。

## 19.5 二进制升级：USR2 + WINCH + QUIT

换 Nginx 版本（不停机）：

```bash
# ① 把新二进制放到 sbin 目录（先备份旧的）
cp /usr/local/nginx/sbin/nginx /usr/local/nginx/sbin/nginx.old
cp nginx-new /usr/local/nginx/sbin/nginx

# ② 发 USR2，启动新 master
kill -USR2 $(cat /var/run/nginx.pid)

# 现在有两个 master：旧的（pid 文件里）和新的（nginx.pid.oldbin）
# 新 master 会启动自己的 worker，用新二进制

# ③ 如果一切正常，让旧 master 停掉它的 worker
kill -WINCH $(cat /var/run/nginx.pid.oldbin)

# ④ 观察一段时间，确认新版本没问题，再让旧 master 退出
kill -QUIT $(cat /var/run/nginx.pid.oldbin)
```

如果新版本有问题，回滚：

```bash
# 让旧 master 重新启动 worker
kill -HUP $(cat /var/run/nginx.pid.oldbin)
# 停掉新 master
kill -QUIT $(cat /var/run/nginx.pid)
# 恢复 pid 文件
mv /var/run/nginx.pid.oldbin /var/run/nginx.pid
```

这套流程是 Nginx 官方文档里的「Live Upgrade」，步骤多但每一步都可回退。

::: warn 容器里不要做二进制升级
容器的原则是「不可变基础设施」：换版本就换镜像、重启 Pod。

在容器里做 `USR2` 升级，新 master 起来的进程不受容器运行时管理，重启容器就丢了。而且镜像里的二进制和运行中的不一致，排查问题时会产生巨大困惑。
:::

## 19.6 reload 风暴

Kubernetes 的 ingress-nginx 有一个著名问题：**每次 Ingress 资源变化都会触发一次 reload**。

一个集群有 200 个 Ingress，一次批量发布改了 50 个，就会触发 50 次 reload。每次 reload 都要 fork 新 worker、旧 worker 退出——CPU 和内存剧烈波动，请求延迟抖动。

缓解手段：

- **ingress-nginx 的 `--watch-ingress-without-class`、`--sync-period`** 控制同步频率。
- **合并变更**：发布时一次性 apply，而不是逐个改。
- **用 Gateway API 或者分片**：把 Ingress 分散到多个 controller 实例。
- **`--enable-dynamic-certificates`**：证书变更不触发 reload。

监控指标是 `nginx_ingress_controller_success` 和 `nginx_ingress_controller_reload_success`，如果 reload 次数随时间线性增长，就是风暴。

## 19.7 用实验验证

`nginx-labs/lab8-reload/` 模拟了 reload 的优雅退出过程：

```bash
python lab8-reload/reload.py
```

它模拟：

- 4 个 worker，每个持有若干在途请求（耗时为指数分布）
- 触发 reload：新 worker 上线，旧 worker 停止接新连接
- 统计：在途请求的完成率、旧 worker 的存活时间、服务中断窗口

三个场景：

1. **没有长连接**：旧 worker 在最长请求完成后退出，零中断。
2. **有 5% 的长连接（WebSocket）**：旧 worker 卡住，需要 `worker_shutdown_timeout` 强制回收，这部分连接被中断。
3. **`worker_shutdown_timeout` 设得太短（1s）**：正在处理的请求被切断，出现 502。

::: tip reload 的安全检查清单
```bash
# 1. 先测语法
nginx -t

# 2. 看实际生效的配置差异
diff <(nginx -T) <(nginx -T -c /etc/nginx/nginx.conf.new)

# 3. 记录 reload 前的 worker 数和内存
ps aux | grep 'nginx: worker' | wc -l

# 4. reload
nginx -s reload

# 5. 观察 30 秒
watch -n1 "ps aux | grep 'nginx: worker' | wc -l"
# 应该看到进程数先翻倍再回落

# 6. 检查 error.log
tail -50 /var/log/nginx/error.log
```
:::

---

下一章讲健康检查与 DNS。这里有一个反直觉的事实：**Nginx 只在启动时解析一次域名**，之后 DNS 变了它也不知道。
