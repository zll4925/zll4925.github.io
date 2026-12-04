# 磁盘空间告警处理

## 现象
监控提示某个挂载点使用率超过 90%，应用开始写日志失败，甚至无法创建临时文件。

## 排查顺序
1. 用 `df -h` 确认是哪个挂载点满了，注意区分根分区和数据分区。
2. 用 `du -sh /* 2>/dev/null | sort -rh | head` 逐层定位大目录。
3. 常见元凶：应用日志未轮转、Docker 的 overlay2 目录、数据库 binlog、core dump 文件。
4. 如果 df 显示满但 du 加起来对不上，用 `lsof +L1` 找已删除但仍被进程占用的文件。

## 处理
日志用 `truncate -s 0` 清空而不是 rm，rm 不会释放 inode。配置 logrotate 做每日轮转并保留 7 天。
Docker 场景执行 `docker system prune -a` 前先确认没有需要保留的镜像。

## 预防
给磁盘使用率配 85% 预警、92% 告警；日志统一走 logrotate；容器日志配 max-size。
