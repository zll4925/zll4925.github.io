# 内存不足与 OOM

## 判断是否真的内存不足
看 `free -h` 的 available 而不是 free。free 只算完全空闲的内存，
available 才是应用真正能拿到的量（含可回收的 page cache）。

## 找被杀掉的进程
`dmesg -T | grep -i "out of memory"` 能看到 OOM Killer 杀了谁、当时内存多少。
容器里被杀通常是超过了 memory limit，`kubectl describe pod` 的 Last State 会显示 OOMKilled。

## 定位内存去哪了
进程级用 `ps aux --sort=-rss | head`；堆内用 `jmap -histo:live <pid>` 看对象分布；
内核占用用 `slabtop`，常见是 dentry 缓存过大。

## 处理
先确认是泄漏还是正常峰值。泄漏看内存是否随时间单调上升、GC 后不回落。
临时缓解可以调大 limit，但根治要找到持有引用的地方。
