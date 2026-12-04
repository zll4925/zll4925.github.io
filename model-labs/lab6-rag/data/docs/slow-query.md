# MySQL 慢查询

## 开启慢日志
slow_query_log=ON，long_query_time=1，slow_query_log_file 指定路径。
用 mysqldumpslow 或 pt-query-digest 聚合分析，按总耗时排序而不是单次耗时。

## 看执行计划
`EXPLAIN` 关注三列：type（出现 ALL 是全表扫描）、rows（预估扫描行数）、Extra
（Using filesort、Using temporary 都是危险信号）。

## 常见原因
索引缺失或失效（对字段做了函数运算、隐式类型转换）、返回大量列、深分页（limit 100000, 20）、
统计信息过期导致选错索引。
