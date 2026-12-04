# 日志切割与轮转

## 为什么需要切割
单个日志文件无限增长会占满磁盘，也会让 grep 变慢。logrotate 按天或按大小切分，并保留最近 N 份。

## 配置要点
`/etc/logrotate.d/app` 里配 daily、rotate 7、compress、copytruncate 或 create。
copytruncate 适合不支持重新打开文件的程序，但会有极短的丢日志窗口。
用 create 更干净，配合应用的 HUP 信号重新打开文件。

## 常见问题
切割后磁盘没释放：因为进程还持有旧文件的句柄，`lsof +L1` 能看到。
轮转没生效：检查 cron 是否在跑，`logrotate -d` 可以 dry-run 看决策过程。
