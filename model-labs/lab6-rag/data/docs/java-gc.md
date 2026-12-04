# Java GC 问题

## 现象
接口周期性变慢、CPU 出现规律性尖刺、日志里有 Full GC 记录。
`jstat -gcutil <pid> 1000` 能看到各区使用率和 GC 次数、耗时。

## 判断
Young GC 频繁但耗时短是正常的；Full GC 频繁且每次几百毫秒就要处理。
老年代持续增长、Full GC 后不回落，基本可以判定内存泄漏。

## 定位
`jmap -histo:live <pid>` 看对象分布；`jmap -dump:live,format=b,file=heap.hprof <pid>`
导出堆，用 MAT 或 VisualVM 分析支配树，找持有大量对象的引用链。
