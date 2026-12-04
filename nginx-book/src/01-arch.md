<!-- part: 第一部分　地基：一个请求怎么被接住 -->
# 第 1 章　一个请求的一生：master、worker 与事件驱动

`ps aux | grep nginx` 会看到至少两个进程：一个 master，几个 worker。

很多人对这两个进程的理解停在「master 管配置，worker 干活」。这句话没错，但漏掉了关键的部分：**master 不管请求**，它连监听套接字都只是创建好然后传给 worker；**worker 之间不通信**，它们抢同一个监听队列。

这两点决定了 Nginx 的大部分行为，包括为什么 reload 能做到不丢连接、为什么 `limit_req` 的计数在多个 worker 之间是共享的（其实是通过共享内存）、为什么 `worker_processes` 不是越大越好。

## 1.1 两个进程，各干一件事

```text
master 进程
├── 读配置、校验配置
├── 创建监听套接字（listen 的端口）
├── fork 出 worker，把监听 fd 继承下去
├── 接收信号：HUP（重载）、USR1（重开日志）、USR2（升级二进制）、QUIT（优雅退出）
└── 监控 worker，worker 异常退出时重新拉起

worker 进程
├── 从监听套接字 accept 连接
├── 跑事件循环（epoll）
├── 处理请求、访问上游、写日志
└── 接收信号：QUIT（优雅退出）、TERM（立即退出）
```

master 本身不 accept，也不碰任何请求。所以：

- **改配置不需要重启进程**，只要让 master 重新读一遍，再换一批 worker。
- **worker 崩了不会导致服务不可用**，master 会立刻补一个。
- **master 挂了服务还在**（已有 worker 继续跑），但之后就没人补 worker 了——这是为什么 master 要交给 systemd 托管。

::: warn 别用 kill -9 杀 master
`kill -9` master 之后，worker 变成孤儿进程继续服务，看起来一切正常，直到某个 worker 因为超时或崩溃退出，才发现没人补。这时候再想起重，`nginx` 命令会报 `Address already in use`——端口还被孤儿 worker 占着。
:::

## 1.2 为什么 4 个 worker 能扛一万并发

答案不是「Nginx 用了多线程」，恰恰相反：**Nginx 是单线程的，每个 worker 一个线程**。

它靠的是「一个线程处理很多连接」，而不是「一个连接一个线程」。

```text
Apache prefork 模型（每连接一进程）：
  1 万连接 → 1 万个进程 → 每个进程 ~10MB 栈 + 上下文切换
  → 内存 100GB，CPU 全花在切换上

Nginx 事件驱动模型（每 worker 一进程）：
  1 万连接 → 4 个 worker → 每个 worker 维护 2500 个连接的状态
  → 内存几 MB，CPU 只在真的有数据时才工作
```

关键在于「等待」这件事。一个请求的大部分时间在等：等客户端发完请求体、等上游返回、等磁盘读到文件。传统模型里，线程在等的时候**阻塞**住了，只能靠操作系统切换给别的线程。Nginx 把这部分改成：**注册一个回调，然后去处理别的连接**。

所以 `worker_connections 1024` 的真实含义是「一个 worker 同时能记住 1024 个连接的状态」，而不是「能同时处理 1024 个请求」。同一时刻真正在跑 CPU 的，仍然只有一个。

## 1.3 epoll 到底做了什么

用一个比喻：你在餐厅当服务员，管 20 张桌。

**select/poll 的做法**：每隔一会儿，挨个桌子问「你要点菜吗」。20 张桌还好，2000 张桌就疯了——大部分桌子没需求，但你每次都要问一遍。这就是 O(n)。

**epoll 的做法**：给每张桌一个呼叫按钮，谁按了谁亮灯。你只需要看灯板上有哪几盏亮着。这就是 O(1)（准确地说是 O(就绪的数量)）。

```text
epoll 的三个动作：
epoll_create()              建一块灯板
epoll_ctl(ADD, fd, EPOLLIN) 给某个 fd 装一个按钮，关心「可读」
epoll_wait()                阻塞，直到有灯亮，返回亮的那些 fd
```

Nginx 的 worker 主循环就是：

```c
for ( ;; ) {
    events = epoll_wait(epfd, revents, 512, timeout);   // 等事件
    for (i = 0; i < events; i++) {
        revents[i].handler(revents[i].data);            // 分发处理
    }
    process_timers();                                   // 处理超时
}
```

一次 `epoll_wait` 返回 512 个就绪事件，处理完再等下一批。整个过程没有阻塞，也没有线程切换。

::: note 为什么 worker 数等于 CPU 核数
一个 worker 在同一时刻只能用一个核（单线程）。开 8 个 worker 跑在 4 核上，只会多出 4 个进程抢 CPU，还多出 4 份连接状态的内存。

`worker_processes auto;` 就是取 CPU 核数，这是绝大多数场景的最优解。只有当 worker 会阻塞时（比如大量同步读磁盘、或者用了会阻塞的第三方模块），才考虑开到核数的 1.5–2 倍。
:::

## 1.4 一个请求在 worker 里的完整路径

把上面的东西串起来，一个 `GET /api/users?id=1` 大致这样走：

```text
① epoll_wait 返回：监听 fd 可读（有新连接）
② accept() 拿到客户端 fd，注册到 epoll（关心 EPOLLIN）
③ epoll_wait 返回：客户端 fd 可读
④ recv() 读请求行 + 头部，解析成 ngx_http_request_t
⑤ 匹配 server（按 Host / 端口）
⑥ 执行 11 个阶段：
     POST_READ → SERVER_REWRITE → FIND_CONFIG（选 location）
     → REWRITE → POST_REWRITE → PREACCESS → ACCESS
     → POST_ACCESS → PRECONTENT → CONTENT
⑦ CONTENT 阶段：proxy 模块建立到上游的连接
     注册上游 fd 到 epoll，然后「让出」——去处理别的连接
⑧ 上游可读：epoll_wait 返回，读响应、写回客户端
     如果客户端写得慢，写缓冲满 → 注册 EPOLLOUT，继续让出
⑨ LOG 阶段：写 access.log（带缓冲，不是每次都落盘）
⑩ 连接关闭或进 keepalive 池
```

注意第 ⑦ 步的「让出」。这是 Nginx 和同步模型最大的区别：**它不等上游**。等上游的那段时间，这个 worker 在服务别的几百个连接。

也正因为这样，Nginx 里任何「阻塞」都是灾难——一个 worker 阻塞 1 秒，它手上那 2500 个连接全都卡住 1 秒。

## 1.5 这套架构的三个代价

事件驱动不是免费的，它换来了三个必须接受的限制。

**代价一：任何阻塞调用都会放大成灾难。**

在 `location` 里调一个同步的外部服务（比如老的 `auth_request` 指向一个慢接口，或者 Lua 里做了阻塞 IO），阻塞的不是一个请求，是这个 worker 上的所有连接。这就是为什么 Nginx 的第三方模块规范里，反复强调「不要阻塞」。

**代价二：CPU 密集的操作会拖垮整个 worker。**

gzip 压缩是 CPU 密集的。一个 1MB 的 JSON 压缩要几毫秒，这期间 worker 完全没法处理别的连接。`gzip_comp_level` 从 6 调到 9，压缩率可能只提升 2%，CPU 却翻倍——这是最常见的一种「优化变慢」。

**代价三：多 worker 之间的状态必须靠共享内存。**

`limit_req` 的计数、`proxy_cache` 的索引、`stub_status` 的统计，都要跨 worker 共享。Nginx 用 `shared memory zone` 实现：

```nginx
limit_req_zone $binary_remote_addr zone=api:10m rate=10r/s;
proxy_cache_path /var/cache/nginx levels=1:2 keys_zone=assets:50m;
```

`zone=api:10m` 就是「开一块 10MB 的共享内存」。这块内存是**固定大小**的，满了就按 LRU 淘汰——这也是为什么缓存 zone 设小了会导致命中率莫名其妙地低。

::: tip 一个诊断技巧
怀疑 worker 被阻塞了，看 `stub_status` 里的 `active` 和 `reading/writing/waiting` 三个数：

```nginx
location = /basic_status {
    stub_status;
    allow 127.0.0.1;
    deny all;
}
```

```text
Active connections: 291
server accepts handled requests
 16630948 16630948 31070465
Reading: 6 Writing: 179 Waiting: 106
```

`Waiting` 是「连接活着但没数据」的数量（keepalive 空闲连接），`Writing` 是「正在往回写」的数量。如果 `Writing` 长期很高而 QPS 很低，多半是慢客户端或者上游返回太慢；如果 `Reading` 长期很高，说明请求头都收不完——通常是慢速攻击或网络问题。
:::

---

下一章讲配置模型。理解了「配置是一棵树 + 就近覆盖 + 数组整体替换」，后面所有「为什么不生效」的问题都会少一半。
