# Timer System Documentation

## Overview

The Gleitzeit timer system provides reliable, auditable time-based task scheduling with sub-second precision. Tasks schedule timers with the `timer/v1` protocol handler (sleeps), and the RetryWorker schedules retry delays the same way; the TimerWorker fires them when due.

## Architecture

### Metadata + due index

1. **Timer created** → metadata hash `{shard:N}:timer:metadata:<workflow>:<task>`
   (the source of truth) and an entry in the shard's due index
   `{shard:N}:timer:due` (sorted set, score = wake time) - written in one
   transaction (same shard = same hash slot); see `core/timers.py`
2. **TimerWorker** → every second asks each shard's index for due entries
   (`ZRANGEBYSCORE -inf now`); cost depends on the number of due timers, not
   on the size of Redis
3. **Timer due** → the Lua script re-checks the metadata, deletes metadata and
   index entry atomically, and the timer fires (exactly once with several workers)
4. **Task completes** (sleep) or is re-queued (retry)

No TTLs: nothing expires on its own. The index can never lose a timer - the
metadata stays authoritative: the Lua script repairs stale index entries, and
every 5 minutes (and at startup) metadata without an index entry is re-indexed,
so a lost entry only delays a timer.

(Until 0.0.8 the worker SCANned the whole keyspace every second, once per
shard - two idle timer workers used ~30% CPU each on a Redis with 27k keys.)

### Key Components

#### 1. Timer Handler (`timer/v1`)

Protocol handler for timer tasks. It returns `SCHEDULED` with a wake time; the
TaskExecutionWorker then stores the timer (`schedule_timer` in `core/timers.py`).

**Methods:**
- `timer/sleep` - Sleep for a specified duration (`duration`, seconds)
- `timer/wait_until` - Wait until a point in time (`timestamp`: ISO 8601 string or Unix timestamp)
- `timer/schedule` - accepts `interval` (`max_runs`, `start_time`), but currently
  fires only once (after the first interval); recurring runs are not implemented

**Example Task:**
```yaml
- name: wait_5_seconds
  type: timer
  method: timer/sleep
  params:
    duration: 5  # seconds
```

#### 2. TimerWorker

Worker that fires due timers (from the per-shard due indexes).

**Configuration:**
```yaml
- worker_type: timer
  worker_class: gleitzeit.workers.timer_worker.TimerWorker
  count: 2  # Horizontally scalable
  max_concurrent: 10
  batch_size: 10
  block_timeout: 1000
```

**Behavior:**
- Reads every shard's due index every second (re-indexes orphaned metadata every 5 min)
- Fires timers where `wake_time <= current_time`
- Uses Lua script for atomic deletion (prevents duplicate firing)
- Logs every timer fired with full details

#### 3. Lua Script (Atomic Deletion)

`get_and_delete_timer_if_expired.lua` ensures multiple TimerWorkers don't fire the same timer.

**How it works** (KEYS: the metadata key and the shard's due index):
1. Check if timer metadata exists - if not (already fired), remove the stale index entry and return nil
2. Parse `wake_time` from metadata (missing: remove the index entry, return nil)
3. If `wake_time <= current_time`, atomically delete metadata and index entry and return the metadata
4. Otherwise (rescheduled), update the index entry to the metadata's wake time and return nil

This allows horizontal scaling of TimerWorkers without coordination overhead.

## Data Flow

### 1. Timer Creation

When a task executes a timer method:

```python
# TaskExecutionWorker stores the timer: metadata hash + due-index entry
# (+ pending set) in one transaction
await schedule_timer(self.redis, workflow_id, task_id, wake_time, {
    b"workflow_id": workflow_id.encode(),
    b"task_id": task_id.encode(),
    b"shard": str(shard).encode(),
    b"wake_time": str(wake_time).encode(),
    b"timer_type": b"sleep",  # or "wait_until", "schedule"; the RetryWorker uses "retry"
    b"created_at": datetime.utcnow().isoformat().encode()
})

# Publish timer created event (audit trail)
await self.event_store.store_event(
    event_type=EventType.TIMER_CREATED,
    workflow_id=workflow_id,
    task_id=task_id,
    level=EventLevel.INFO,
    data={
        'timer_type': 'sleep',
        'wake_time': wake_time,
        'duration_seconds': duration_seconds
    }
)
```

**Redis Keys:**
- Metadata: `{shard:N}:timer:metadata:{workflow_id}:{task_id}`
- Due index: `{shard:N}:timer:due` (member = metadata key, score = wake time)
- Pending set: `{shard:N}:timer:pending:{workflow_id}`

### 2. Finding Due Timers

TimerWorker checks every 1 second:

```python
async def _timer_scan_loop(self):
    while self._running:
        current_time = time.time()
        await self._scan_all_shards_for_expired_timers(current_time)
        await asyncio.sleep(1.0)  # 1 second scan interval
```

For each shard:
1. Due timers from the index: `ZRANGEBYSCORE {shard:N}:timer:due -inf <now> LIMIT 0 100`
2. For each, try to fire it with the Lua script (KEYS: metadata, index)
3. If the script returns metadata, fire the timer; a failed firing puts the
   metadata and index entry back (up to 5 attempts)

### 3. Timer Firing

When a timer expires:

```python
# Use Lua script for atomic check-and-delete
result = await self.redis.evalsha(
    self.lua_script_sha,
    2,
    key,      # {shard:N}:timer:metadata:<workflow>:<task>
    index,    # {shard:N}:timer:due
    str(current_time).encode()
)

if result:
    # Timer was expired and deleted atomically
    metadata = parse_lua_result(result)
    await self._fire_timer(metadata)
```

**For sleep timers:**
- Mark task as completed
- Remove from pending set
- Publish `TIMER_FIRED` event

**For retry timers:**
- Re-queue the exact task message that failed (resolved parameters and inputs)
  to the `task:ready` stream - unless the workflow has finished meanwhile
- Remove from pending set
- Publish `TIMER_FIRED` event

### 4. Audit Trail

Every timer creates a complete event trail:

```
1. timer:created (EventLevel.INFO)
   - timer_type, wake_time, duration_seconds

2. timer:fired (EventLevel.IMPORTANT)
   - timer_type, wake_time, fired_at, scheduled_at

3. task:completed (EventLevel.CRITICAL)
   - task completion details
```

## Timer Types

### Sleep Timers

Created by `timer/sleep` method for workflow delays.

**Example:**
```yaml
tasks:
  - name: step1
    type: python
    params:
      code: |
        result = {"processed": True}

  - name: wait_30s
    type: timer
    method: timer/sleep
    params:
      duration: 30
    depends_on: [step1]

  - name: step2
    type: python
    params:
      code: |
        result = {"notified": True}
    depends_on: [wait_30s]
```

**Completion:** Timer task completes when wake_time is reached.

### Retry Timers

Created by RetryWorker for automatic task retry with exponential backoff.

**Retry Policy Example:**
```yaml
tasks:
  - name: flaky_api_call
    type: http
    method: http/get
    params:
      url: https://api.example.com/data
    retry:
      max_attempts: 5      # 1 run + up to 4 retries
      delay: 1.0           # base delay
      multiplier: 2.0
      max_delay: 60.0
```

**Behavior:**
1. Task fails with a transient error (network error, timeout, HTTP 5xx, lost
   attempt - other errors fail at once, see [retry_mechanism.md](retry_mechanism.md))
2. RetryWorker calculates delay: exponential with full jitter,
   `min(random(0, delay * multiplier ^ attempt), max_delay)`
3. Creates retry timer with calculated delay
4. When timer fires, task is re-queued for execution

**Completion:** Timer fires and task is re-executed (timer doesn't "complete", it re-queues).

## Performance Characteristics

### Timing Precision

- **Scan interval:** 1 second
- **Expected latency:** 0-1 seconds beyond scheduled time
- **Typical accuracy:** >95% (within 1 second of target)

**Example:**
```
Timer scheduled: 10:00:00.000
Wake time:       10:00:05.000 (5 seconds)
Actual fire:     10:00:05.472 (5.472 seconds)
Latency:         472ms
Accuracy:        94.6%
```

### Scalability

**Horizontal scaling:**
- Multiple TimerWorkers can run concurrently
- Lua script ensures atomic deletion (no duplicate firing)
- Each worker reads all shards' due indexes

**Recommended configuration:**
- **Small deployments:** 1-2 TimerWorkers
- **Medium deployments:** 2-4 TimerWorkers
- **Large deployments:** 4+ TimerWorkers

**Sharding:**
- Timers are sharded by workflow_id
- Each worker reads all shards (no shard assignment needed)
- Lua script prevents race conditions across workers

### Resource Usage

**Redis operations per cycle (every second):**
- ZRANGEBYSCORE: 1 per shard (16), independent of the number of keys in Redis
- EVALSHA: 1 per due timer
- Safety-net re-index: one SCAN of the timer metadata every 5 minutes

**Memory:**
- Each timer: ~200 bytes metadata
- 10,000 timers: ~2 MB
- Metadata is deleted immediately after firing

## Monitoring and Observability

### Metrics

TimerWorker logs key metrics:

```python
logger.info(f"Fired {fired_count} timers (total: {self.timers_fired})")
```

**Per-timer logs:**
```
Firing sleep timer for task {task_id} (wake_time={wake_time})
Timer task {task_id} marked as completed and event emitted
```

### Event Timeline

Query event timeline for timer audit:

```bash
redis-cli XRANGE "{shard:N}:events:{workflow_id}" - +
```

**Example output:**
```
timer:created - {"timer_type": "sleep", "wake_time": 1761988546.413899, "duration_seconds": 5.0}
timer:fired   - {"timer_type": "sleep", "wake_time": 1761988546.413899, "fired_at": 1761988546.886867}
```

### Health Checks

**Check if TimerWorker is running:**
```bash
gleitzeit ps | grep timer
```

**Check pending timers:**
```bash
redis-cli SMEMBERS "{shard:N}:timer:pending:{workflow_id}"
```

**Check timer metadata:**
```bash
redis-cli HGETALL "{shard:N}:timer:metadata:{workflow_id}:{task_id}"
```

**Check Lua script loaded:**
```bash
redis-cli SCRIPT EXISTS <sha>
```

## Error Handling

### Timer Creation Failures

If timer creation fails:
1. Task fails with error
2. RetryWorker schedules a retry if the error is transient (e.g. a Redis
   connection error); invalid parameters fail the task at once
3. Event published: `task:failed` with error details

### Timer Firing Failures

If timer firing fails:
1. Error logged by TimerWorker
2. Worker error event published
3. The Lua script already deleted the metadata, so the worker writes metadata and
   index entry back (with a `fire_attempts` counter) and tries again on the next
   cycle; after 5 failed attempts the timer is dropped

### Cleanup and Recovery

- Index entries whose metadata is gone are removed by the Lua script.
- Metadata without an index entry is re-indexed at worker start and every 5 minutes.
- Retry timers of a workflow that has finished are dropped when they fire.
- The ReconciliationWorker does not touch timers.

**Manual cleanup:**
```bash
# Delete stuck timer metadata
redis-cli DEL "{shard:N}:timer:metadata:{workflow_id}:{task_id}"

# Remove from pending set
redis-cli SREM "{shard:N}:timer:pending:{workflow_id}" "{task_id}"
```

## Best Practices

### Timer Duration Guidelines

- **Minimum duration:** 1 second (sub-second not recommended)
- **Maximum duration:** No hard limit, but use signals for long-running waits
- **Typical use cases:**
  - API rate limiting: 1-60 seconds
  - Retry delays: 1-300 seconds
  - Workflow orchestration delays: 5-3600 seconds
  - Long polling intervals: Use signals instead

### When to Use Signals vs Timers

**Use timers when:**
- You know the exact delay duration
- Delay is deterministic (e.g., rate limiting)
- Retry after failure with backoff

**Use signals when:**
- Waiting for external event (webhook, message queue)
- Duration is unknown or indefinite
- Event-driven workflows

**Example - Timer:**
```yaml
# Wait exactly 60 seconds between API calls
- name: rate_limit_wait
  type: timer
  method: timer/sleep
  params:
    duration: 60
```

**Example - Signal:**
```yaml
# Wait for webhook callback (indefinite)
- name: wait_for_payment
  type: signal
  method: signal/wait
  params:
    signal_name: payment_confirmed
    timeout: 3600  # Max 1 hour
```

### Configuration Tuning

**Scan interval:**
Default 1 second is optimal for most use cases. Lower values increase CPU/Redis load.

**Worker count:**
Start with 2 workers for redundancy. Scale up if timer firing latency increases.

**Monitoring alerts:**
- Alert if no timers fired in last 5 minutes (worker may be stuck)
- Alert if timer firing latency > 5 seconds
- Alert if pending timer count grows unbounded

## Migration from Old System

The timer system was refactored in v0.0.7 to remove the bucket-based
architecture; in 0.0.8 the keyspace scan was replaced by the per-shard due index.

### Key Changes

**Removed:**
- Time bucketing (60-second buckets)
- Registry keys with TTL
- TimeAdvanceWorker
- `time_advance` events

**Added:**
- Direct metadata scanning (0.0.7), replaced by the due index `{shard:N}:timer:due` (0.0.8)
- Lua script for atomic deletion
- EventLevel.INFO for timer:created events
- 1-second scan granularity

### Breaking Changes

**None.** The timer API remains the same:
```yaml
type: timer
method: timer/sleep
params:
  duration: <seconds>
```

Existing workflows continue to work without modification. Timers created by 0.0.7
are indexed when the TimerWorker starts.

### Performance Improvements

- **60x faster:** 1-second vs 60-second granularity
- **More reliable:** No silent failures from TTL expiration
- **Simpler:** No bucket calculations or registry management
- **More scalable:** Horizontal scaling without coordination

## Troubleshooting

### Timer not firing

**Check timer metadata exists:**
```bash
redis-cli EXISTS "{shard:N}:timer:metadata:{workflow_id}:{task_id}"
```

**Check wake_time:**
```bash
redis-cli HGET "{shard:N}:timer:metadata:{workflow_id}:{task_id}" wake_time
```

**Check TimerWorker logs:**
```bash
tail -f logs/worker_timer_*.log
```

### Timer fires late

**Expected latency:** 0-1 seconds due to scan interval

**If latency > 2 seconds:**
- Check TimerWorker CPU usage
- Check Redis latency: `redis-cli --latency`
- Scale up TimerWorker count
- Check system clock drift

### Duplicate timer firing

**Should not happen** - Lua script prevents this.

**If it occurs:**
1. Check Lua script SHA matches
2. Check for Redis connection issues
3. Review TimerWorker logs for errors

### Memory leak from timer metadata

**Check pending timers:**
```bash
redis-cli ZCARD "{shard:N}:timer:due"                    # timers of one shard
redis-cli ZRANGE "{shard:N}:timer:due" 0 10 WITHSCORES   # earliest wake times
```

**If growing unbounded:**
- Check a TimerWorker is running (`gleitzeit ps`)
- Check for stuck workflows
- Manually clean up old timers:
```bash
# Get all timer metadata
redis-cli SCAN 0 MATCH "{shard:*}:timer:metadata:*" | while read key; do
  wake_time=$(redis-cli HGET "$key" wake_time)
  current_time=$(date +%s)
  if (( wake_time < current_time - 86400 )); then
    echo "Deleting old timer: $key"
    redis-cli DEL "$key"
  fi
done
```

## Examples

### Simple delay

```yaml
name: delayed_notification
tasks:
  - name: process
    type: python
    params:
      code: |
        result = {"processed": True}

  - name: wait
    type: timer
    method: timer/sleep
    params:
      duration: 300  # 5 minutes
    depends_on: [process]

  - name: notify
    type: http
    method: http/post
    params:
      url: https://api.example.com/notify
    depends_on: [wait]
```

### Rate limiting

```yaml
name: api_batch_with_rate_limit
tasks:
  - name: call_1
    type: http
    method: http/post
    params:
      url: https://api.example.com/batch/1

  - name: wait_1
    type: timer
    method: timer/sleep
    params:
      duration: 2  # 2 seconds between calls
    depends_on: [call_1]

  - name: call_2
    type: http
    method: http/post
    params:
      url: https://api.example.com/batch/2
    depends_on: [wait_1]

  - name: wait_2
    type: timer
    method: timer/sleep
    params:
      duration: 2
    depends_on: [call_2]

  - name: call_3
    type: http
    method: http/post
    params:
      url: https://api.example.com/batch/3
    depends_on: [wait_2]
```

### Exponential backoff retry

```yaml
name: resilient_api_call
tasks:
  - name: api_call
    type: http
    method: http/get
    params:
      url: https://flaky-api.example.com/data
      timeout: 30
    retry:
      max_attempts: 5
      delay: 1.0              # Start with 1 second
      multiplier: 2.0         # Double each time
      max_delay: 60.0         # Cap at 60 seconds
```

**Retry schedule** (for transient errors such as timeouts or HTTP 5xx; delays
are randomized between 0 and the value shown - full jitter):
1. Attempt 1 fails → wait up to 1s
2. Attempt 2 fails → wait up to 2s
3. Attempt 3 fails → wait up to 4s
4. Attempt 4 fails → wait up to 8s
5. Attempt 5 fails → task fails permanently

### Parallel timers with dependencies

```yaml
name: parallel_delays
tasks:
  - name: start
    type: python
    params:
      code: |
        result = {"step": "initialize"}

  - name: wait_short
    type: timer
    method: timer/sleep
    params:
      duration: 5
    depends_on: [start]

  - name: wait_long
    type: timer
    method: timer/sleep
    params:
      duration: 30
    depends_on: [start]

  - name: after_short
    type: python
    params:
      code: |
        result = {"step": "handle_short"}
    depends_on: [wait_short]

  - name: after_long
    type: python
    params:
      code: |
        result = {"step": "handle_long"}
    depends_on: [wait_long]

  - name: combine
    type: python
    params:
      code: |
        result = {"step": "combine_results"}
    depends_on: [after_short, after_long]  # Waits for both
```

## API Reference

### Timer Protocol Handler

**Protocol:** `timer/v1`

**Methods:**

#### `timer/sleep`

Pause workflow execution for a specified duration.

**Parameters:**
- `duration` (float, required): Sleep duration in seconds

**Returns:**
- When the timer fires, the task's result is
  `{"timer_fired": true, "timer_type": "sleep", "fired_at": "<ISO time>"}`
  (a `duration` of 0 or less completes at once with `{"slept": 0, "actual_duration": 0}`)

**Example:**
```yaml
type: timer
method: timer/sleep
params:
  duration: 10.5  # 10.5 seconds
```

### Event Types

#### `timer:created`

Published when a timer is scheduled.

**Level:** `EventLevel.INFO`

**Data:**
```json
{
  "timer_type": "sleep|retry",
  "wake_time": 1761988546.413899,
  "duration_seconds": 5.0
}
```

#### `timer:fired`

Published when a timer expires and fires.

**Level:** `EventLevel.IMPORTANT`

**Data:**
```json
{
  "timer_type": "sleep|retry",
  "wake_time": 1761988546.413899,
  "fired_at": 1761988546.886867,
  "scheduled_at": "2025-11-01T09:15:41.414059"
}
```

### Redis Keys

#### Timer Metadata

**Key:** `{shard:N}:timer:metadata:{workflow_id}:{task_id}`

**Type:** Hash

**Fields:**
- `workflow_id`: Workflow UUID
- `task_id`: Task UUID
- `shard`: Shard number (0-15)
- `wake_time`: Unix timestamp (float)
- `timer_type`: "sleep" or "retry"
- `created_at`: ISO 8601 timestamp
- `retry_attempt`: (retry timers only) Attempt number
- `last_error`: (retry timers only) Error message
- `task_payload`: (retry timers only) The task message to re-queue
- `fire_attempts`: (only after a failed firing) Number of failed attempts

**Lifecycle:** Created on timer creation, deleted atomically on firing

#### Due Index

**Key:** `{shard:N}:timer:due`

**Type:** Sorted set (member = metadata key, score = wake time)

**Lifecycle:** Entry written together with the metadata, removed atomically on firing

#### Pending Set

**Key:** `{shard:N}:timer:pending:{workflow_id}`

**Type:** Set

**Members:** Task IDs with pending timers

**Lifecycle:** Task ID added on timer creation, removed on firing/cleanup

## Architecture Decisions

### Why a Due Index?

**Alternatives considered:**
1. **Direct scanning of the metadata keys** - the 0.0.7 design: a SCAN of the
   whole keyspace every second, once per shard; its cost grew with the size of
   Redis (two idle timer workers used ~30% CPU each)
2. **Pub/Sub notifications** - No persistence, can lose timers on worker restart
3. **Time buckets** - Original design, too coarse (60s granularity), and timers
   were lost when its secondary keys expired

**Why metadata + per-shard sorted set:**
- Finding due timers costs one ZRANGEBYSCORE per shard, independent of the keyspace
- Full auditability (metadata always in Redis, the source of truth)
- Easy to debug (just check metadata keys and the index)
- Metadata and index entry share a hash slot, so they are written atomically (also in Redis Cluster)
- A lost index entry only delays a timer (re-index every 5 minutes)

### Why Lua Script?

Atomic deletion prevents duplicate firing when scaling horizontally.

**Without Lua:**
```python
metadata = await redis.hgetall(key)
if metadata['wake_time'] <= current_time:
    await redis.delete(key)  # Race condition!
    await fire_timer(metadata)
```

**Problem:** Two workers could both read metadata, both delete, both fire.

**With Lua:**
```lua
local metadata = redis.call('HGETALL', key)
if wake_time <= current_time then   -- wake_time parsed from metadata
    redis.call('DEL', key)          -- Atomic!
    redis.call('ZREM', index, key)
    return metadata
end
```

**Benefit:** Single atomic operation, only one worker gets metadata.

### Why 1-Second Scan Interval?

**Trade-offs:**
- **Faster (0.1s):** Higher CPU/Redis load, minimal benefit
- **Slower (5s):** Lower load, but 0-5s latency unacceptable for short timers
- **1 second:** Sweet spot - low overhead, acceptable latency

Each cycle costs 16 ZRANGEBYSCORE calls (one per shard) plus one script call
per due timer, regardless of how many keys Redis holds.

## See Also

- [Signal Send and Broadcast](SIGNAL_SEND_BROADCAST.md) - For event-driven workflows
- [Retry Mechanism](retry_mechanism.md) - For automatic retry policies
- [Event Timeline](features/event_timeline.md) - For audit trail queries
- [Architecture Overview](ARCHITECTURE_OVERVIEW.md) - For the workers
