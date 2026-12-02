-- Atomically check if a timer is due and, if so, delete it and its index entry.
-- Only the worker whose call deletes it fires the timer.
--
-- KEYS[1]: timer metadata key   ({shard:N}:timer:metadata:<workflow>:<task>)
-- KEYS[2]: the shard's due index ({shard:N}:timer:due, sorted set by wake time)
-- ARGV[1]: current_time (unix timestamp as float)
--
-- Returns: the metadata hash if due (now deleted), nil otherwise

local key = KEYS[1]
local index = KEYS[2]
local current_time = tonumber(ARGV[1])

local metadata = redis.call('HGETALL', key)
if #metadata == 0 then
    -- Already fired by another worker, or removed: drop the stale index entry
    redis.call('ZREM', index, key)
    return nil
end

local wake_time = nil
for i = 1, #metadata, 2 do
    if metadata[i] == 'wake_time' then
        wake_time = tonumber(metadata[i+1])
        break
    end
end

if wake_time == nil then
    redis.call('ZREM', index, key)  -- invalid timer: never due
    return nil
end

if wake_time <= current_time then
    redis.call('DEL', key)
    redis.call('ZREM', index, key)
    return metadata
end

-- Not due yet (rescheduled): make the index agree with the metadata
redis.call('ZADD', index, wake_time, key)
return nil
