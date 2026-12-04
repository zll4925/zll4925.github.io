# Redis 内存与淘汰

## 达到上限会怎样
maxmemory 满了之后按 maxmemory-policy 处理。noeviction 会直接返回错误，
allkeys-lru 淘汰最久未使用的 key，volatile-lru 只淘汰设了过期时间的 key。

## 怎么选
纯缓存用 allkeys-lru；如果同一个实例里混了不能丢的数据，必须拆开，
否则淘汰策略会误伤。淘汰是近似 LRU，采样 maxmemory-samples 个 key，不是精确的。

## 大 key 与热 key
大 key 会导致删除时阻塞，用 `redis-cli --bigkeys` 找。
热 key 会打爆单个分片，用 `--hotkeys`（需开启 LFU）找。
